"""Run from this directory with python -m unittest test_progress."""
import copy
import json
import os
import unittest
from unittest.mock import patch

# Import the actual schema without contacting Telegram, running timers or opening a live DB.
with patch.dict(os.environ, DB_PATH=":memory:", BOT_TOKEN="", ADMIN_IDS=""), patch("threading.Thread.start"):
    import server as app


def hero(floor=0, level=1):
    return dict(v=1, cls="knight", level=level, xp=0, room=floor+1, maxCleared=floor,
                st=dict(wins=floor, losses=0, bosses=floor//50, kills=floor),
                inv=[], skills={}, gold=40, starsMig=1)


class Progress(unittest.TestCase):
    def setUp(self):
        self.uid = 7000000000 + self._testMethodName.__hash__() % 100000000
        self.user = {"id": self.uid, "first_name": "Test"}
        self.now = 1800000000
        for mock in (patch.object(app.time, "time", return_value=self.now),
                     patch.object(app, "NODE", None), patch.object(app, "ADMIN_IDS", set()),
                     patch.object(app, "tg"), patch.object(app, "_tell"), patch.object(app, "_ref_ping"),
                     patch.object(app.threading.Thread, "start")):
            mock.start()
            self.addCleanup(mock.stop)
        app.ensure_player(self.user)
        app.db.execute("UPDATE players SET first_seen=? WHERE id=?", (self.now - 10**6, self.uid))
        self.key = f"pace:{self.uid}"

    def put(self, sv, **kw):
        return app.save_put(self.user, dict(save=copy.deepcopy(sv), ts=self.now*1000, **kw))[1]

    def seed(self, sv, permits=10, bank=10):
        app.db.execute("INSERT INTO saves(uid, data, score, ts) VALUES(?,?,?,?)",
                       (self.uid, json.dumps(sv), 1, self.now*1000))
        app._kv_set(self.key, json.dumps(dict(k=permits, t=self.now, b=bank, ub=0, skip_id=0)))
        app._ftk_put(self.uid, dict(n=permits, u=0, c=0))
        app._ftk_seen(self.uid, sv["maxCleared"], 0)

    def test_mid_fight(self):
        old = hero(5207, 300)
        self.seed(old)
        self.assertTrue(app.fight_go(self.user, {})[1]["ok"])
        self.assertTrue(self.put(old)["ok"])
        self.assertTrue(self.put(old)["ok"])
        self.assertEqual(json.loads(app._kv_get(self.key))["pb"], 1)
        self.assertTrue(self.put(hero(5208, 300))["ok"])
        self.assertEqual(json.loads(app._kv_get(self.key))["pb"], 0)
        self.assertFalse(self.put(hero(5209, 300))["ok"])
        self.assertEqual(app._save_of(self.uid)["maxCleared"], 5208)

    def test_batched_permits(self):
        self.seed(hero(100, 50))
        app._ftk_put(self.uid, dict(n=21))
        self.assertTrue(self.put(hero(110, 50))["ok"])
        self.assertEqual(json.loads(app._kv_get(self.key))["pb"], 1)

    def test_skips_once_even_in_same_second(self):
        self.seed(hero(100, 50), bank=0)
        app.db.execute("UPDATE players SET skips=10 WHERE id=?", (self.uid,))
        for i in range(10):
            self.assertTrue(app.stars_skip(self.user, {"n": str(i)})[1]["ok"])
            self.assertTrue(app.fight_go(self.user, {})[1]["ok"])
            if i == 4:
                self.assertTrue(self.put(hero(105, 50))["ok"])
        self.assertTrue(self.put(hero(110, 50))["ok"])
        self.assertTrue(app.stars_skip(self.user, {"n": "9"})[1]["again"])
        self.assertFalse(self.put(hero(111, 50))["ok"])

    def test_refusal_does_not_consume_or_duplicate_credit(self):
        old = hero(100, 50)
        self.seed(old)
        app.fight_go(self.user, {})
        original = app._kv_get(self.key)
        new = hero(101, 50)
        for _ in range(2):
            self.assertFalse(self.put(dict(new, gold=10**11))["ok"])
            self.assertEqual(app._kv_get(self.key), original)
            self.assertFalse(app._kv_get(f"eco:{self.uid}"))
        self.assertTrue(self.put(new)["ok"])

    def test_score_uses_only_saved_counters(self):
        first = hero(1)
        self.assertTrue(self.put(first, score=10**14)["ok"])
        self.assertEqual(app.save_get(self.user)[1]["score"], 1001001)
        self.assertEqual(app.submit_score(self.user, dict(room=4, wins=99, kills=1234, level=200))[1]["room"], 1)
        self.assertTrue(self.put(hero(2))["ok"])
        row = app.db.execute("SELECT room, level, wins, kills FROM players WHERE id=?", (self.uid,)).fetchone()
        self.assertEqual(row, (2, 1, 2, 2))

    def test_farm_wins_do_not_buy_floors(self):
        old = hero(1)
        old["st"]["wins"] = 20
        self.assertTrue(self.put(old)["ok"])
        self.assertFalse(self.put(dict(old, maxCleared=10))["ok"])

    def test_early_xp_and_migration(self):
        self.assertTrue(self.put(hero())["ok"])
        app._kv_set(f"eco:{self.uid}", json.dumps(dict(t=self.now, bx=320, bl=0)))
        self.assertTrue(self.put(hero(level=5))["ok"])
        self.assertFalse(self.put(hero(level=20))["ok"])
        self.assertFalse(self.put(dict(hero(level=5), starsMig=0, gold=10**12))["ok"])

    def test_wipe_fractional_ms_and_stale_generation(self):
        marker = self.now*1000 + 0.125
        app._kv_set(f"wipe:{self.uid}", marker)
        self.assertTrue(self.put(dict(hero(), gen=marker))["ok"])
        self.assertEqual(self.put(hero())["wipe"], marker)

    def test_ghost_consumes_permit(self):
        self.seed(hero(100, 50))
        other = self.uid + 100000000
        app.ensure_player({"id": other})
        tag = str(other)
        app.db.execute("UPDATE players SET dtag=? WHERE id=?", (tag, other))
        app.db.execute("INSERT INTO ghost_offers(uid,gid,room,ts) VALUES(?,?,?,?)", (self.uid, other, 101, self.now))
        result = {"win": 0, "from": {"name": "Test"}, "to": {}}
        with patch.object(app, "_fight", return_value=(result, None)):
            self.assertTrue(app.ghost_fight(self.user, {"tag": tag})[1]["ok"])
        self.assertEqual(app._ftk(self.uid)["n"], 11)
        self.assertTrue(self.put(hero(101, 50))["ok"])

    def test_duplicate_record_triggers_referral_once(self):
        app.db.execute("UPDATE players SET ref_by=1 WHERE id=?", (self.uid,))
        self.assertTrue(self.put(hero(9))["ok"])
        app._ref_ping.reset_mock()
        self.assertTrue(self.put(hero(10))["ok"])
        self.assertTrue(self.put(hero(10))["ok"])
        app.submit_score(self.user, {"room": 10})
        app._ref_ping.assert_called_once()


    def test_massacre_message_scope(self):
        chat = -self.uid
        msg = {"chat": {"type": "supergroup", "id": chat}, "from": {"id": self.uid},
               "message_id": 8, "date": self.now, "text": "test"}
        for m in (msg, msg, dict(msg, message_id=6, text="", photo=True),
                  dict(msg, message_id=9, sender_chat=msg["chat"]),
                  dict(msg, message_id=10, is_from_offline=True),
                  dict(msg, message_id=11, text="", new_chat_members=[{}]),
                  dict(msg, message_id=12, chat=dict(msg["chat"], type="private")),
                  dict(msg, message_id=13, **{"from": {"id": self.uid, "is_bot": True}})):
            app.mb_count_message(m)
        g = {"chat_id": chat, "conds": {"min_messages": 3}}
        self.assertIn("2 из 3", app.mb_progress_check(g, self.uid))
        self.assertIn("0 из 3", app.mb_progress_check(g, self.uid+1))
        self.assertIn("0 из 3", app.mb_progress_check(dict(g, chat_id=chat-1), self.uid))
        self.assertFalse(app.mb_progress_check(dict(g, conds={}), self.uid))

    @patch.object(app, "mb_bot_admin", return_value=True)
    @patch.object(app, "mb_in_chat", return_value=True)
    @patch.object(app, "mb_price", return_value=0)
    @patch.object(app, "tg_try", return_value={"ok": True, "result": {"status": "member", "message_id": 12}})
    def test_massacre_create_and_join(self, *_):
        chat = -self.uid
        body = dict(chat=chat, prize="Кубок", min_messages=2, min_floor=3)
        for bad in (-1, 0.1, True, "x"):
            self.assertEqual(app.mb_new(self.user, dict(body, min_floor=bad))[0], 400)
        code, result = app.mb_new(self.user, body)
        self.assertEqual(code, 200, result)
        join = dict(gid=result["gid"], min_floor=0, min_messages=0, room=9999)
        g = app._mb_row(join["gid"])
        self.assertEqual(g["conds"]["min_messages"], 2)
        self.assertEqual(g["conds"]["message_period"], "all")
        self.assertEqual(g["conds"]["min_floor"], 3)
        self.assertEqual(len(app._mb_conds_text(g["conds"])), 2)
        self.assertEqual(app.mb_join(self.user, join)[0], 403)
        for mid in (1, 2):
            app.mb_count_message({"chat": {"id": chat, "type": "group"}, "from": {"id": self.uid},
                                  "message_id": mid, "date": self.now, "text": True})
        self.assertTrue(self.put(hero(2))["ok"])
        self.assertEqual(app.mb_join(self.user, join)[0], 403)
        self.assertTrue(self.put(hero(3))["ok"])
        self.assertEqual(app.mb_join(self.user, join)[0], 200)
        self.assertEqual(app._mb_count(join["gid"]), 1)
        code, result = app.mb_new(self.user, dict(chat=chat-1, prize="Кубок"))
        self.assertEqual(code, 200)
        self.assertEqual(app.mb_join(self.user, result)[0], 200)

    @patch.object(app, "mb_bot_admin", return_value=True)
    @patch.object(app, "mb_in_chat", return_value=True)
    @patch.object(app, "mb_price", return_value=0)
    @patch.object(app, "tg_try", return_value={"ok": True, "result": {"status": "member", "message_id": 12}})
    def test_massacre_registration_period(self, *_):
        chat = -self.uid
        body = dict(chat=chat, prize="Кубок", min_messages=2, message_period="registration")
        self.assertEqual(app.mb_new(self.user, dict(body, message_period="unknown"))[0], 400)
        code, result = app.mb_new(self.user, body)
        self.assertEqual(code, 200, result)
        g = app._mb_row(result["gid"])
        self.assertIn("с начала регистрации", app._mb_conds_text(g["conds"])[0])
        join = dict(gid=result["gid"], message_period="all")
        msg = {"chat": {"type": "group", "id": chat}, "from": {"id": self.uid}, "text": True}
        # Delayed old delivery, earlier message in the same second and duplicate.
        for mid, ts in [(10, self.now-60), (11, self.now), (13, self.now), (13, self.now)]:
            app.mb_count_message(dict(msg, message_id=mid, date=ts))
        self.assertFalse(app.mb_progress_check(dict(g, conds={"min_messages": 3}), self.uid))
        code, failure = app.mb_join(self.user, join)
        self.assertEqual(code, 403)
        self.assertIn("1 из 2", failure["reason"])
        app.time.time.return_value = self.now + 3
        app.mb_count_message(dict(msg, message_id=14, date=self.now+2))
        self.assertEqual(app.mb_join(self.user, join)[0], 200)
        later = dict(g, created=self.now+3, post_mid=15)
        self.assertIn("0 из 2", app.mb_progress_check(later, self.uid))
