"""
When one phone goes dark, the other one hears about it.

Rob's subscription expired on 2026-12-21, in the middle of a ladder, and the app
said nothing to anybody. Separately, a week of pushes to Mike was accepted and
never shown, because they went out with a zero time-to-live.
"""

import importlib
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from api.nagger import LOCAL

NOON = datetime.now(LOCAL).replace(hour=12, minute=0, second=0, microsecond=0)


def utc(d):
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


class TestReach(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["KAK_DB"] = str(Path(self.tmp.name) / "t.sqlite3")
        from api import db as _db
        importlib.reload(_db)
        from api import push as _push
        importlib.reload(_push)
        from api import alerts as _alerts
        importlib.reload(_alerts)
        self.db, self.push, self.alerts = _db, _push, _alerts
        self.con = _db.connect()
        self.old = NOON - timedelta(days=30)
        for uid, name in (("mike", "Mike"), ("rob", "Rob")):
            _db.add_user(self.con, uid, name)
            self.subscribe(uid)
            self.shown(uid, self.old)
        self.pushed = []
        self.accept = True

        def fake_send(con, user_id, payload):
            self.pushed.append((user_id, payload))
            return (1, 0, []) if self.accept else (0, 1, ["nope"])
        patch = mock.patch.object(_push, "send_to_user", fake_send)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def subscribe(self, uid, at=None):
        self.con.execute(
            "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, created_at) "
            "VALUES (?,?,'k','a',?)", (uid, f"https://push/{uid}", utc(at or self.old)))
        self.con.commit()

    def shown(self, uid, at):
        self.con.execute(
            "INSERT INTO push_receipts (user_id, event_id, stage, at) VALUES (?,'e','shown',?)",
            (uid, utc(at)))
        self.con.commit()

    def accepted(self, uid, days_ago):
        self.con.execute(
            "INSERT INTO nags (user_id, event_id, level, sent_at, ok) VALUES (?,'e',0,?,1)",
            (uid, utc(NOON - timedelta(days=days_ago))))
        self.con.commit()

    def lose(self, uid):
        self.db.drop_subscription(self.con, f"https://push/{uid}")

    def tick(self, now=NOON, **kw):
        # Rows are stamped by db.now(), so move that clock with the tick.
        with mock.patch.object(self.db, "now", lambda: utc(now)):
            return self.alerts.warn_unreachable(self.con, now, **kw)

    def test_quiet_when_both_phones_work(self):
        self.assertEqual(self.tick(), [])

    def test_a_dropped_subscription_tells_the_other_person(self):
        self.lose("rob")
        self.tick()
        self.assertEqual([u for u, _ in self.pushed], ["mike"])
        payload = self.pushed[0][1]
        self.assertIn("Rob", payload["title"])
        # Not a show: no GOT 'EM button to press.
        self.assertEqual(payload["actions"], [])

    def test_it_works_the_other_way_round(self):
        self.lose("mike")
        self.tick()
        self.assertEqual([u for u, _ in self.pushed], ["rob"])

    def test_it_says_it_once_then_waits(self):
        self.lose("rob")
        self.tick()
        self.tick(NOON + timedelta(minutes=15))
        self.tick(NOON + timedelta(days=2))
        self.assertEqual(len(self.pushed), 1)
        self.tick(NOON + timedelta(days=3, minutes=15))
        self.assertEqual(len(self.pushed), 2)

    def test_a_failed_warning_is_tried_again(self):
        self.lose("rob")
        self.accept = False
        self.tick()
        self.accept = True
        self.tick(NOON + timedelta(minutes=15))
        self.assertEqual(len(self.pushed), 2)

    def test_recovering_then_losing_it_again_is_news(self):
        self.lose("rob")
        self.tick()
        self.subscribe("rob", NOON)
        self.assertEqual(self.tick(NOON + timedelta(minutes=15)), [])
        self.lose("rob")
        self.tick(NOON + timedelta(minutes=30))
        self.assertEqual(len(self.pushed), 2)

    def test_not_in_the_middle_of_the_night(self):
        self.lose("rob")
        self.assertEqual(self.tick(NOON.replace(hour=3)), [])
        self.assertEqual(len(self.tick(NOON.replace(hour=9))), 1)

    def test_someone_who_never_set_it_up_has_not_lost_anything(self):
        self.db.add_user(self.con, "new", "New")
        self.assertEqual(self.db.unreachable(self.con), [])

    def test_accepted_for_days_but_never_shown_is_unreachable(self):
        for d in (3, 2, 1):
            self.accepted("mike", d)
        self.assertEqual([(d["id"], d["reason"]) for d in self.db.unreachable(self.con)],
                         [("mike", "silent")])

    def test_one_bad_day_is_not(self):
        for _ in range(10):
            self.accepted("mike", 1)
        self.assertEqual(self.db.unreachable(self.con), [])

    def test_showing_one_or_resubscribing_clears_it(self):
        for d in (3, 2, 1):
            self.accepted("mike", d)
            self.accepted("rob", d)
        self.shown("mike", NOON - timedelta(hours=1))
        self.lose("rob")
        self.subscribe("rob", NOON - timedelta(hours=1))
        self.assertEqual(self.db.unreachable(self.con), [])

    def test_dry_run_changes_nothing(self):
        self.lose("rob")
        self.assertEqual(len(self.tick(dry_run=True)), 1)
        self.assertEqual(self.pushed, [])
        self.assertFalse(self.db.get_setting(self.con, "dark_since:rob"))

    def test_a_loss_during_the_tick_is_reported_in_that_tick(self):
        """The 410 arrives while sending a show alert. Don't wait 15 minutes."""
        self.con.execute(
            """INSERT INTO events (id, venue, city, starts_at, tier, first_seen_at, last_seen_at)
               VALUES ('s1','Cap City','Austin, TX',?,1,?,?)""",
            ((NOON + timedelta(days=60)).isoformat(), utc(NOON), utc(NOON)))
        self.con.commit()
        real = self.push.send_to_user

        def dies(con, uid, payload):
            if uid == "rob":
                self.lose("rob")
                return 0, 1, ["410"]
            return real(con, uid, payload)
        with mock.patch.object(self.push, "send_to_user", dies):
            out = self.alerts.run_nags(self.con, NOON)
        self.assertIn(("mike", "reach:rob"), [(r["user"], r["event"]) for r in out])


class TestPushesSurviveASleepingPhone(unittest.TestCase):

    def test_sends_carry_a_time_to_live(self):
        """pywebpush defaults to ttl=0: deliver this instant or throw it away."""
        from api import push
        calls = []
        fake = types.SimpleNamespace(WebPushException=type("W", (Exception,), {}),
                                     webpush=lambda **kw: calls.append(kw))
        sub = {"endpoint": "https://push/x", "p256dh": "k", "auth": "a"}
        with mock.patch.dict(sys.modules, {"pywebpush": fake}), \
             mock.patch.object(push, "ensure_vapid", lambda con: ("p", "q")), \
             mock.patch.object(push.db, "subscriptions_for", lambda con, u: [sub]), \
             mock.patch.object(push.db, "mark_subscription_ok", lambda con, e: None):
            self.assertEqual(push.send_to_user(None, "mike", {})[0], 1)
        self.assertGreaterEqual(calls[0]["ttl"], 3600)
        self.assertEqual(calls[0]["headers"]["Urgency"], "high")


if __name__ == "__main__":
    unittest.main()
