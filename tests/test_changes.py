# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
"""The commands change what they are told and nothing else (activitytrack/activitytrack#199)."""

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from activitytrack import app as app_module
from activitytrack import timegrid
from activitytrack.store import Store
from activitytrack.work import RUNNING, TRAVEL, WORK, StartRequest, Work, WorkError

MIN = 60_000
ROME = ZoneInfo("Europe/Rome")
GHOST = "11111111-2222-4333-8444-555555555555"


def at(h, m=0, day=11, month=11):
    return int(datetime(2026, month, day, h, m, tzinfo=ROME).timestamp() * 1000)


class ChangesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "d.sqlite3")
        self.addCleanup(self.store.close)
        self.now = at(12)
        self.work = Work(self.store, clock=lambda: self.now, zone="Europe/Rome")
        for type_, uid, fields in (("company", "acme", {"name": "Acme"}), ("company", "beta", {"name": "Beta"}),
                                   ("client", "lib", {"name": "Biblioteca", "companyUid": "acme"}),
                                   ("client", "bar", {"name": "Bar", "companyUid": "beta"}),
                                   ("role", "dev", {"name": "Tecnico"}), ("tag", "t1", {"name": "Urgente"})):
            self.store.pulled({"type": type_, "uid": uid, "rev": 1, "fields": fields})

    def pushed(self):
        """All that waits becomes what the server has."""
        for row in self.store.pending(100):
            c = self.store.change(row)
            old = self.store.there(c["type"], c["uid"])
            self.store.pushed(row, {"status": "applied", "record": {
                "type": c["type"], "uid": c["uid"], "rev": 2, "deleted": c["op"] == "delete",
                "fields": dict(old, **c.get("fields", {}))}})

    def changed(self, uid):
        """The fields that wait to be sent of a record."""
        row = next((r for r in self.store.pending(100) if r["uid"] == uid), None)
        return {} if row is None else self.store.change(row)["fields"]

    def refused(self, code, f, *args, **kw):
        with self.assertRaises(WorkError) as err:
            f(*args, **kw)
        self.assertEqual(err.exception.code, code)

    def segments(self, uid):
        return [(s["startUtcMs"], s.get("endUtcMs")) for s in self.work.segments(uid)]

    # D5, D9: a detail left out stays as it is

    def todo(self):
        uid = self.work.save_todo(None, "Rack", client="lib", role="dev", notes="nota", locality="Trento",
                                  tags=["t1"], due_date=date(2026, 11, 20), due_min=600, plan_date=date(2026, 11, 12),
                                  plan_min=540, duration_min=30, priority=3)
        self.pushed()
        return uid

    def test_a_to_do_keeps_what_is_not_given(self):
        uid = self.todo()
        self.now += MIN
        self.work.save_todo(uid, priority=4)
        self.assertEqual(self.changed(uid), {"priority": 4, "updatedUtcMs": self.now})
        self.work.save_todo(uid, client="bar")
        self.assertEqual(self.changed(uid)["companyUid"], "beta")
        self.work.save_todo(uid, notes="", tags=[], role=None, due_date=None)
        e = self.work.entry(uid)
        self.assertEqual((e["notes"], e["tags"], e["roleUid"], e["dueDate"], e["dueTimeMin"], e["locality"]),
                         (None, [], None, None, None, "Trento"))
        self.refused("title_required", self.work.save_todo, uid, " ")
        self.refused("title_required", self.work.save_todo, None)

    def test_a_save_that_changes_nothing_sends_nothing(self):
        uid = self.todo()
        self.work.save_todo(uid, "Rack", client="Biblioteca", notes=" nota ", priority=3)
        self.assertFalse(self.store.has_pending())

    def test_a_segment_keeps_what_is_not_given(self):
        uid = self.work.start(StartRequest(client="lib", start_ms=at(9), end_ms=at(10)))
        self.pushed()
        seg = self.work.segments(uid)[0]["uid"]
        # ended later elsewhere, while the window was open
        self.store.write("segment", seg, {"endUtcMs": at(11)}, self.now)
        self.pushed()
        self.work.edit_segment(seg, kind=TRAVEL)
        self.assertEqual(self.changed(seg), {"kind": TRAVEL})
        self.work.edit_segment(seg, start_ms=at(9, 30))
        self.assertEqual(self.segments(uid), [(at(9, 30), at(11))])

    def test_an_absence_keeps_what_is_not_given(self):
        uid = self.work.add_absence(date(2026, 11, 12), start_min=600, end_min=660, absence_kind="LEAVE",
                                    company="acme")
        self.pushed()
        before = self.segments(uid)
        self.work.save_absence(uid, notes="visita")
        self.assertEqual(self.segments(uid), before)
        self.assertEqual({c["uid"] for c in map(self.store.change, self.store.pending(9))}, {uid})
        e = self.work.entry(uid)
        self.assertEqual((e["absenceKind"], e["companyUid"], e["notes"]), ("LEAVE", "acme", "visita"))

    def test_a_start_leaves_what_the_form_showed(self):
        uid = self.todo()
        shown = self.work.entry(uid)
        # changed elsewhere, while the form was open
        self.store.write("entry", uid, {"notes": "nota nuova", "clientUid": "bar", "companyUid": "beta"}, self.now)
        self.pushed()
        self.work.start(StartRequest(todo=uid, shown=shown, company="acme", client="lib", role="dev", activity="Rack 2",
                                     notes="nota", locality="Trento", tags=["t1"]))
        e = self.work.entry(uid)
        self.assertEqual((e["status"], e["activity"], e["notes"], e["clientUid"], e["companyUid"]),
                         (RUNNING, "Rack 2", "nota nuova", "bar", "beta"))

    # D6: a client deleted elsewhere

    def test_a_deleted_client_keeps_its_name_and_makes_no_new_one(self):
        uid = self.todo()
        self.store.pulled({"type": "client", "uid": "lib", "rev": 9, "deleted": True})
        self.assertIsNone(self.store.get("client", "lib"))
        self.assertEqual(self.work.name("client", "lib"), "Biblioteca")
        self.work.save_todo(uid, client="lib", notes="altra")
        self.assertEqual(self.changed(uid).get("clientUid"), None)
        self.work.start(StartRequest(todo=uid, client="lib", company="acme"))
        self.work.edit(uid, client="lib", activity="z")
        self.assertEqual(self.work.entry(uid)["clientUid"], "lib")
        self.assertEqual([c["name"] for c in self.store.all("client")], ["Bar"])

    def test_the_uid_of_a_client_not_here_is_not_a_name(self):
        self.refused("not_found", self.work.start, StartRequest(client=GHOST))
        self.assertEqual(len(self.store.all("client")), 2)

    # D10

    def test_a_time_just_past_midnight_is_of_yesterday(self):
        def typed(text, *now):
            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls(2026, 11, *now, tzinfo=tz)
            with mock.patch.object(app_module, "datetime", Clock):
                t = datetime.fromtimestamp(app_module.parse_when(text) / 1000)
            return t.day, t.hour, t.minute
        self.assertEqual(typed("23:50", 12, 0, 10), (11, 23, 50))
        self.assertEqual(typed("9:30", 12, 10, 0), (12, 9, 30))
        # an end may lie ahead
        self.assertEqual(typed("18:00", 12, 10, 0), (12, 18, 0))
        self.assertEqual(typed("12/11 23:50", 12, 0, 10), (12, 23, 50))

    # D11

    def test_recording_the_past_leaves_the_return_trip(self):
        uid = self.work.start(StartRequest(client="lib", start_ms=at(9), end_ms=at(10)))
        self.store.write("segment", "back", {"entryUid": uid, "kind": TRAVEL, "startUtcMs": at(12, 30),
                                             "endUtcMs": at(13), "planned": False}, self.now)
        self.work.start(StartRequest(client="bar", start_ms=at(8), end_ms=at(8, 30)))
        self.assertEqual(self.segments(uid), [(at(9), at(10)), (at(12, 30), at(13))])
        # one that goes on now does take its place
        self.work.start(StartRequest(client="bar"))
        self.assertEqual(self.segments(uid), [(at(9), at(10))])

    # D15

    def test_an_absence_without_a_schedule_takes_the_whole_day(self):
        uid = self.work.add_absence(date(2026, 11, 14), date(2026, 11, 15))
        self.assertEqual(self.segments(uid), [(at(0, 0, 14), at(23, 59, 14)), (at(0, 0, 15), at(23, 59, 15))])
        # with one, a day without hours is still not a working day
        self.store.pulled({"type": "workSchedule", "uid": "w", "rev": 1,
                           "fields": {"dayOfWeek": 1, "startMin": 540, "endMin": 780}})
        self.refused("no_working_days", self.work.add_absence, date(2026, 11, 14))

    def test_an_absence_in_the_hour_the_clocks_skip(self):
        # 29 March 2026: 2:00 becomes 3:00
        self.refused("no_working_days", self.work.add_absence, date(2026, 3, 29), start_min=150, end_min=180)
        uid = self.work.add_absence(date(2026, 3, 29), start_min=60, end_min=240)
        ((start, end),) = self.segments(uid)
        self.assertEqual(end - start, 120 * MIN)

    # D17

    def test_the_cells_on_the_days_the_clock_changes(self):
        for month, day in ((3, 29), (10, 25)):
            segs = [{"uid": "a", "startUtcMs": at(9, 0, day, month), "endUtcMs": at(10, 0, day, month)},
                    {"uid": "b", "startUtcMs": at(23, 0, day, month), "endUtcMs": at(24 - 1, 59, day, month) + MIN}]
            self.assertEqual(timegrid.busy_minutes(segs, date(2026, month, day), ROME, at(12, 0, 1, 12)),
                             [(540, 600), (1380, 1440)])

    # D18

    def test_a_to_do_takes_no_real_segment(self):
        uid = self.todo()
        self.refused("illegal", self.work.add_segment, uid, at(9), at(10), WORK)
        self.assertEqual(self.segments(uid), [])
