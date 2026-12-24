# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
"""
The PC and another device on the same activities, through a server that judges what a push leaves
(activitytrack/activitytrack#199).
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from activitytrack.net import NetworkError
from activitytrack.store import Store
from activitytrack.sync import SyncEngine
from activitytrack.work import PAUSE, SUSPEND, TRAVEL, WORK, StartRequest, Work

from .fake_server import FakeServer

MIN = 60_000
START = 10_000 * MIN


class Device:
    """A copy with its commands and its sync, on the clock of the test."""

    def __init__(self, test, name):
        self.test = test
        self.store = Store(Path(test.dir.name) / f"{name}.sqlite3")
        test.addCleanup(self.store.close)
        self.work = Work(self.store, clock=lambda: test.now, zone="Europe/Rome")
        # called once, after the next request reached the server
        self.meanwhile = None

    def send(self, method, path, body=None):
        reply = self.test.server.send(method, path, body)
        if self.meanwhile is not None:
            f, self.meanwhile = self.meanwhile, None
            f(path)
        return reply

    def sync(self):
        return SyncEngine(self.store, self, clock=lambda: self.test.now).sync()

    def shown(self, uid):
        """(status, mode, [(kind, start, end)] in minutes from START) of an activity."""
        e = self.store.get("entry", uid)
        return e["status"], e.get("mode"), [
            (s["kind"], (s["startUtcMs"] - START) // MIN, s.get("endUtcMs") and (s["endUtcMs"] - START) // MIN)
            for s in self.work.segments(uid)]


class DevicesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.now = START
        self.server = FakeServer(now=lambda: self.now)
        self.server.rules = True
        self.phone, self.pc = Device(self, "phone"), Device(self, "pc")

    def later(self, minutes=10):
        self.now += minutes * MIN

    def running(self):
        """An activity at work, known to both."""
        uid = self.phone.work.start(StartRequest(activity="Rete", client="Acme"))
        self.phone.sync()
        self.pc.sync()
        self.later()
        return uid

    def on_server(self, uid):
        f = self.server.records[("entry", uid)]["fields"]
        return f["status"], f.get("mode")

    def agree(self, uid):
        """Both copies synced, nothing left to push, the same activity on both."""
        for d in (self.pc, self.phone, self.pc):
            self.assertEqual(d.sync().errors, [])
        for d in (self.pc, self.phone):
            self.assertFalse(d.store.has_pending())
            self.assertEqual(d.store.errors(), [])
        self.assertEqual(self.pc.shown(uid), self.phone.shown(uid))
        self.assertIsNone(self.server.broken(uid))
        return self.pc.shown(uid)

    # D1: a command sends only what it changes

    def test_a_suspend_of_an_activity_closed_elsewhere_does_not_reopen_it(self):
        a = self.running()
        self.phone.work.stop(a)
        self.phone.sync()
        self.later()
        self.pc.work.start(StartRequest(activity="Altro", client="Acme", others={a: SUSPEND}))
        change = next(c for c in map(self.pc.store.change, self.pc.store.pending(10)) if c["uid"] == a)
        self.assertEqual(sorted(change["fields"]), ["mode", "updatedUtcMs"])
        self.pc.sync()
        self.assertEqual(self.on_server(a), ("CLOSED", None))
        self.assertEqual(self.agree(a)[0], "CLOSED")

    def test_a_close_made_before_the_suspend_of_the_pc_arrives_after_it_and_holds(self):
        a = self.running()
        self.phone.work.stop(a)
        self.later()
        self.pc.work.suspend(a)
        self.pc.sync()
        self.assertEqual(self.phone.sync().errors, [])
        self.assertEqual(self.agree(a)[0], "CLOSED")

    def test_an_unchanged_field_is_not_a_change(self):
        a = self.running()
        store = self.pc.store
        self.assertTrue(store.write("entry", a, {"activity": "Rete", "notes": None}, self.now))
        self.assertFalse(store.has_pending())
        self.pc.work.edit(a, activity=" Rete ", client="Acme", locality="")
        self.assertFalse(store.has_pending())
        # back to the server's value over a change not pushed yet: a change
        store.write("entry", a, {"activity": "Altra"}, self.now)
        store.write("entry", a, {"activity": "Rete"}, self.now + 1)
        self.assertEqual(store.change(store.pending(1)[0])["times"], {"activity": self.now + 1})
        # a new record goes whole
        store.write("tag", "t", {"name": "x", "archived": None}, self.now)
        self.assertEqual(store.change(store.pending(5)[1])["fields"], {"name": "x", "archived": None})

    # D2, C1: what the server refuses is put together here, not sent again for ever

    def test_a_stop_after_a_switch_made_elsewhere(self):
        a = self.running()
        self.pc.work.switch(a, PAUSE)
        self.pc.sync()
        self.later()
        self.phone.work.stop(a)
        self.assertEqual(self.phone.sync().errors, [])
        status, mode, segments = self.agree(a)
        self.assertEqual((status, mode), ("CLOSED", None))
        self.assertEqual(segments, [(WORK, 0, 20), (PAUSE, 10, 20)])
        self.assertTrue(self.pc.store.get("entry", a)["needsReview"])

    def test_a_pause_of_an_activity_closed_elsewhere(self):
        a = self.running()
        self.phone.work.stop(a)
        self.phone.sync()
        self.later()
        self.pc.work.switch(a, PAUSE)
        self.assertEqual(self.pc.sync().errors, [])
        # the closing wins, at its time
        self.assertEqual(self.agree(a), ("CLOSED", None, [(WORK, 0, 10)]))

    def test_the_work_gone_on_after_the_closing_elsewhere_is_kept(self):
        a = self.running()
        self.pc.work.suspend(a)
        self.agree(a)
        self.phone.work.stop(a)
        self.phone.sync()
        self.later()
        self.pc.work.resume(a, TRAVEL)
        self.later(30)
        self.assertEqual(self.pc.sync().errors, [])
        self.assertEqual(self.agree(a), ("CLOSED", None, [(WORK, 0, 10), (TRAVEL, 20, 50)]))
        self.assertTrue(self.pc.store.get("entry", a)["needsReview"])

    def test_two_switches(self):
        a = self.running()
        self.phone.work.switch(a, PAUSE)
        self.phone.sync()
        self.later()
        self.pc.work.switch(a, TRAVEL)
        self.assertEqual(self.pc.sync().errors, [])
        status, mode, segments = self.agree(a)
        self.assertEqual((status, mode), ("RUNNING", TRAVEL))
        self.assertEqual([s for s in segments if s[2] is None], [(TRAVEL, 20, None)])
        self.assertIn((PAUSE, 10, 20), segments)

    def test_a_plan_added_while_it_started(self):
        t = self.phone.work.save_todo(None, "Rack", client="Acme")
        self.agree(t)
        self.phone.work.add_segment(t, self.now + 60 * MIN, self.now + 90 * MIN, WORK, planned=True)
        self.phone.sync()
        self.later()
        self.pc.work.start_todo(t)
        self.assertEqual(self.pc.sync().errors, [])
        self.assertEqual(self.agree(t), ("RUNNING", WORK, [(WORK, 10, None)]))
        self.assertFalse(self.pc.store.get("entry", t).get("needsReview"))

    # D7: a delete of a record whose push is in the air

    def test_a_start_while_the_first_push_of_the_to_do_travels(self):
        t = self.pc.work.save_todo(None, "Rack", client="Acme",
                                   planned=[(self.now + 60 * MIN, self.now + 90 * MIN, WORK)])

        def started(_path):
            self.later()
            self.pc.work.start_todo(t)
        self.pc.meanwhile = started
        self.assertEqual(self.pc.sync().errors, [])
        self.assertEqual(self.agree(t), ("RUNNING", WORK, [(WORK, 10, None)]))

    def test_a_start_older_than_what_the_server_has_is_said_again(self):
        t = self.phone.work.save_todo(None, "Rack", client="Acme")
        self.agree(t)
        self.later()
        self.pc.work.start_todo(t)
        self.later()
        # the status written again there, later than the start waiting here
        self.server.put("entry", t, {"status": "TODO"}, at=self.now)
        self.later()
        self.assertEqual(self.pc.sync().errors, [])
        self.assertEqual(self.agree(t), ("RUNNING", WORK, [(WORK, 10, None)]))

    def test_a_segment_removed_after_the_answer_to_its_push_got_lost(self):
        a = self.pc.work.start(StartRequest(client="Acme", start_ms=self.now - 90 * MIN, end_ms=self.now - 80 * MIN))
        self.pc.work.add_segment(a, self.now - 60 * MIN, self.now - 50 * MIN, WORK)

        def lost(_path):
            raise NetworkError("reset")
        self.pc.meanwhile = lost
        with self.assertRaises(NetworkError):
            self.pc.sync()
        self.pc.work.remove_segment(self.pc.work.segments(a)[-1]["uid"])
        self.assertEqual(self.agree(a)[2], [(WORK, -90, -80)])

    def test_a_refused_record_deleted_leaves_no_error(self):
        self.server.refuse.add("tag")
        self.pc.store.write("tag", "t", {"name": "x"}, self.now)
        self.pc.sync()
        self.assertEqual(len(self.pc.store.errors()), 1)
        self.pc.store.delete("tag", "t", self.now)
        self.assertFalse(self.pc.store.has_pending())
        self.assertEqual(self.pc.store.errors(), [])

    # C6: an activity assigned to someone else while it was worked on here

    def test_the_work_on_a_reassigned_to_do_is_kept(self):
        t = self.pc.work.save_todo(None, "Rack", client="Acme", refs="INC1",
                                   planned=[(self.now + 60 * MIN, self.now + 90 * MIN, WORK)])
        self.pc.sync()
        self.pc.work.start_todo(t)
        self.later()
        segments = [u for (k, u) in self.server.records if k == "segment"]
        for type_, uid in [("segment", u) for u in segments] + [("entry", t)]:
            del self.server.records[(type_, uid)]
            self.server.leave(type_, uid)
        self.pc.sync()
        self.assertIsNone(self.pc.store.get("entry", t))
        (e,) = self.pc.work.running()
        self.assertNotEqual(e["uid"], t)
        self.assertEqual((e["activity"], self.pc.work.name("client", e["clientUid"])), ("Rack", "Acme"))
        self.assertEqual(self.agree(e["uid"]), ("RUNNING", WORK, [(WORK, 0, None)]))
        self.assertEqual([(r["value"], r["entryUid"]) for r in self.pc.store.all("externalRef")], [("INC1", e["uid"])])
        # the old one is forgotten: nothing of it is pushed again
        self.assertNotIn(("entry", t), self.server.records)

    def test_a_reassigned_to_do_without_work_here_goes(self):
        t = self.pc.work.save_todo(None, "Rack", client="Acme")
        self.pc.sync()
        self.pc.work.save_todo(t, "Rack 2", refs="INC2",
                               planned=[(self.now + 60 * MIN, self.now + 90 * MIN, WORK)])
        self.pc.store.gone("entry", t, self.now)
        self.assertEqual(self.pc.store.all("entry"), [])
        self.assertFalse(self.pc.store.has_pending())

    # D13: a push's answer older than what another process pulled

    def test_an_older_answer_does_not_undo_a_newer_pull(self):
        a = self.running()
        other = Store(self.pc.store.path)
        self.addCleanup(other.close)
        self.pc.work.edit(a, notes="da qui")

        def other_process(_path):
            self.server.put("entry", a, {"activity": "Più nuova"}, at=self.now + 1)
            r = self.server.records[("entry", a)]
            other.pulled({"type": "entry", "uid": a, "rev": r["rev"], "fields": dict(r["fields"])})
            other.set_state("cursor", self.server.rev)
        self.pc.meanwhile = other_process
        self.pc.sync()
        self.assertEqual(self.pc.store.get("entry", a)["activity"], "Più nuova")
        self.assertEqual(self.pc.store.get("entry", a)["notes"], "da qui")

    # C2, D14: a server restored from a backup

    def backup(self):
        return json.dumps([[list(k), r] for k, r in self.server.records.items()]), self.server.rev

    def restore(self, saved):
        self.server.records = {tuple(k): r for k, r in json.loads(saved[0])}
        self.server.rev = saved[1]

    def test_a_restored_server_gets_what_it_lacks_and_loses_nothing(self):
        from activitytrack.sync import Runner
        a = self.running()
        self.server.put("company", "central", {"name": "Centrale"}, central=True)
        self.pc.sync()
        saved = self.backup()
        self.pc.work.stop(a)
        b = self.pc.work.start(StartRequest(activity="Dopo il backup", client="Beta"))
        self.pc.sync()
        past = StartRequest(client="Beta", start_ms=self.now - 90 * MIN, end_ms=self.now - 80 * MIN)
        doomed = self.pc.work.start(past)
        self.pc.sync()
        self.restore(saved)
        self.server.put("tag", "new", {"name": "dal web"})
        self.later()
        # typed before the PC knows
        self.pc.work.edit(a, notes="scritta dopo")
        pc = self.pc

        class Session:
            store, account = pc.store, object()

            def http(self):
                return pc
        asked = len(self.server.requests)
        self.assertEqual(Runner(Session()).run(full=False), ("ok", ""))
        self.assertEqual([p.split("?")[0] for _m, p, _b in self.server.requests[asked:]][:3],
                         ["sync/head", "sync/pull", "sync/pull"])
        self.assertEqual(self.pc.store.get("tag", "new")["name"], "dal web")
        self.assertFalse(self.pc.store.has_pending())
        self.assertEqual(self.pc.store.errors(), [])
        self.assertEqual(self.agree(a)[0], "CLOSED")
        self.assertEqual(self.server.records[("entry", a)]["fields"]["notes"], "scritta dopo")
        self.assertEqual(self.agree(b), ("RUNNING", WORK, [(WORK, 10, None)]))
        self.assertIn(("entry", doomed), self.server.records)
        self.assertFalse(any(r["deleted"] for r in self.server.records.values()))
        # the central master data are not this user's to send
        self.assertNotIn("company", {c["type"] for _m, _p, body in self.server.requests[asked:] if body
                                     for c in body["changes"]})
        # and it is over
        self.assertEqual(Runner(Session()).run(full=False), ("idle", ""))

    def test_a_restored_server_emptied_and_a_pull_cut_in_two(self):
        a = self.running()
        self.server.records, self.server.rev = {}, 0

        def cut(_path):
            self.pc.meanwhile = lost

        def lost(_path):
            raise NetworkError("cut")
        self.pc.meanwhile = cut
        with self.assertRaises(NetworkError):
            self.pc.sync()
        self.assertTrue(self.pc.store.restoring())
        self.pc.sync()
        self.assertEqual(self.on_server(a), ("RUNNING", WORK))
        self.assertFalse(self.pc.store.restoring())

    def test_a_delete_of_a_record_the_server_lacks_holds(self):
        self.server.put("tag", "t", {"name": "x"})
        self.pc.sync()
        del self.server.records[("tag", "t")]
        self.pc.store.delete("tag", "t", self.now)
        self.pc.sync()
        self.assertIsNone(self.pc.store.get("tag", "t"))
        self.assertFalse(self.pc.store.has_pending())

    # P5: a record that cannot be kept is an error, not a stop

    def test_a_record_that_cannot_be_kept(self):
        self.server.put("tag", "bad", {"name": "x"})
        self.server.put("tag", "good", {"name": "y"})
        self.server.records[("tag", "bad")]["rev"] = "2x"
        wire = self.server.wire
        self.server._pull = lambda cursor, limit: {
            "serverTime": 1, "cursor": self.server.rev, "more": False, "gone": [],
            "records": [wire(k) for k in self.server.records]}
        result = self.pc.sync()
        self.assertEqual(len(result.errors), 1)
        self.assertEqual([r["name"] for r in self.pc.store.all("tag")], ["y"])
        self.assertEqual([(r["uid"], r["error"]) for r in self.pc.store.errors()], [("bad", "unreadable")])
        self.server.records[("tag", "bad")]["rev"] = 5
        self.assertEqual(self.pc.sync().errors, [])
        self.assertEqual(self.pc.store.errors(), [])

    # a commit that fails leaves nothing open

    def test_a_failed_commit_is_undone(self):
        store = self.pc.store
        real = store.db

        class Failing:
            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, sql, *args):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("disk full")
                return real.execute(sql, *args)
        store._local.db = Failing()
        with self.assertRaises(sqlite3.OperationalError):
            store.write("tag", "t", {"name": "x"}, 1)
        store._local.db = real
        self.assertFalse(real.in_transaction)
        store.write("tag", "u", {"name": "y"}, 1)
        with sqlite3.connect(store.path) as db:
            self.assertEqual(db.execute("SELECT uid FROM pending").fetchall(), [("u",)])
        db.close()
