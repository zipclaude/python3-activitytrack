# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
"""
Activities on the desktop, with the rules of the activity model 1.0 (app docs/ACTIVITY-MODEL.md §3;
the app's port is EntryStateMachine.kt and EntryRepository.kt, the web's server web/ops.py). Every
change is a local write of synced records (store.py), which the sync pushes: the phone and the web
see it as any other device's work.

An activity is TODO, RUNNING (with at most one open segment, its `mode`), or CLOSED; an absence is
CLOSED with ABSENCE segments; any of them may be deleted (in the bin) and restored. The commands are
start / start_todo, switch, resume, suspend, stop, tick, untick, reopen, complete, uncomplete, delete, restore
(perform names them);
pure rules (displayed state, plan, rounding) are in model.py.
"""

import functools
import os
import re
import threading
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import model, texts, timegrid
from .model import (  # noqa: F401  (re-exported: the vocabulary is imported from here)
    ABSENCE, ABSENCE_KINDS, ACTIVITY, CLOSED, DEFAULT_QUANTA, FUTURE_CLOSE_MS, PAUSE, RUNNING, TODO, TRAVEL, WORK,
)
from .policy import Policy
from .sync import now_ms

# commands besides the kind to be in (WORK, TRAVEL, PAUSE)
SUSPEND, STOP, TICK = "SUSPEND", "STOP", "TICK"
# segments recorded as they happen, or typed afterwards
TRACKED, MANUAL = "TRACKED", "MANUAL"
MAX_DURATION_MIN = 24 * 60

# the instants of a command (the kinds are WORK, TRAVEL, PAUSE)
_START, _SWITCH = "START", "SWITCH"


class _Same:
    """The default of a detail that may be left out when changing a record: as it is now."""

    def __repr__(self):
        return "SAME"


SAME = _Same()


class WorkError(Exception):
    """A command the rules refuse; [code] names why (the interface words it)."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def system_zone():
    """The system's IANA time zone when it names one (TZ, /etc/localtime); None elsewhere (Windows)."""
    tz = os.environ.get("TZ", "").lstrip(":")
    if tz and "/" in tz:
        return tz
    try:
        target = str(Path("/etc/localtime").resolve())
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return None


def local_zone():
    """The system's IANA time zone, else UTC (the interface passes Qt's, which knows Windows too)."""
    return system_zone() or "UTC"


def new_uid():
    return str(uuid.uuid4())


# external references, as ExternalRefClassifier.kt
_URL = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://\S+$")
_UUID = re.compile(r"^\{?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}?$")
_TICKET = re.compile(r"^#?([A-Za-z][A-Za-z0-9_]*[-_ ]?)?[0-9]+$")


def ref_kind(value):
    v = value.strip()
    if _URL.match(v):
        return "URL"
    if _UUID.match(v):
        return "UUID"
    if _TICKET.match(v):
        return "TICKET"
    return "OTHER"


def transition(status, mode, cmd):
    """
    The state machine (§3): (next status, next mode, close the open segment, kind to open).
    [mode] is the kind of the open segment, None when there is none. [cmd] is the kind to be in
    (WORK, TRAVEL, PAUSE: start from TODO, switch, resume or reopen, by the state), SUSPEND, STOP or
    TICK. Raises WorkError("illegal") for a command the state refuses.
    """
    if cmd in (WORK, TRAVEL, PAUSE):
        if status == RUNNING and mode is not None:
            if mode == cmd:
                raise WorkError("illegal", f"{cmd} in {status}/{mode}")
            return RUNNING, cmd, True, cmd
        # from TODO (start), RUNNING without an open segment (resume), CLOSED (reopen): never a pause
        if status in (TODO, RUNNING, CLOSED) and cmd != PAUSE:
            return RUNNING, cmd, False, cmd
    elif cmd == SUSPEND:
        if status == RUNNING and mode is not None:
            return RUNNING, None, True, None
    elif cmd == STOP:
        if status == RUNNING:
            return CLOSED, None, mode is not None, None
    elif cmd == TICK:
        if status == TODO:
            return CLOSED, None, False, None
    raise WorkError("illegal", f"{cmd} in {status}/{mode}")


def atomic(method):
    """A command writes all its records or none."""
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.store.transaction():
            return method(self, *args, **kwargs)
    return wrapped


@dataclass
class StartRequest:
    """
    A new activity, or the start of a TODO one ([todo]). company, client and role are a record's uid
    or a name typed freely (a new personal record when the policy allows it).
    """
    activity: str = ""
    client: str | None = None
    company: str | None = None
    role: str | None = None
    locality: str = ""
    notes: str = ""
    tags: list = field(default_factory=list)
    mode: str = WORK
    # the TODO activity to start (its details stay unless given here)
    todo: str | None = None
    # a past start, or a finished activity (start and end)
    start_ms: int | None = None
    end_ms: int | None = None
    # what to do with the activities running: {uid: STOP or SUSPEND}; absent = left running
    others: dict = field(default_factory=dict)
    # the TODO activity as the form that asks showed it: what is still as there was not changed by the user,
    # and is left as it is now
    shown: dict | None = None


class Work:
    """
    The commands and readings of the activities. [round_stored]: the action buttons store rounded
    instants (§4.2, setting roundStoredTimes, default off); None reads it from the policy. [quanta]:
    the quantum in minutes of each kind of segment, DEFAULT_QUANTA unless given. [notices] collects what
    the interface should tell the user after a command (texts.NOTICES): ("end_moved", uid) when the end in
    the future of an activity, another or this one, moved back to the start of this one (§4.1);
    ("return_removed", uid) or ("segment_removed", uid) when a segment of [uid] that lay wholly ahead (a
    TRAVEL one: a declared return trip) went instead (activitytrack/activitytrack#179).
    """

    def __init__(self, store, policy=None, clock=now_ms, zone=None, round_stored=None, quanta=None):
        self.store = store
        self.policy = policy or Policy()
        self.clock = clock
        self.zone = zone or local_zone()
        self.round_stored = round_stored
        self.quanta = dict(DEFAULT_QUANTA, **(quanta or {}))
        self.notices = []
        # (the store's state, the segments by activity): see _segments_by_entry
        self._segments = None

    def take_notices(self):
        """The pending notices of the commands as the user's words (texts.notice_text), in order and
        without repeats, and forget them: the interface calls it after a command and shows what comes."""
        out = []
        for code, uid in self.notices:
            entry = self.store.get("entry", uid) or {}
            title = (entry.get("activity") or "").strip() or (entry.get("externalKey") or "").strip() or uid[:8]
            text = texts.notice_text(code, title)
            if text not in out:
                out.append(text)
        self.notices = []
        return out

    @property
    def tz(self):
        return model.tz_of(self.zone)

    # ---- reading ----

    def entries(self, deleted=False):
        """The activities: the live ones, [deleted] True the bin's, None all."""
        out = self.store.all("entry")
        if deleted is None:
            return out
        return [e for e in out if (e.get("deletedUtcMs") is not None) == deleted]

    def entry(self, uid):
        e = self.store.get("entry", uid)
        if e is None:
            raise WorkError("not_found", uid)
        return e

    def segments(self, entry_uid):
        """Every segment of an activity, the planned ones too (`planned`), by time."""
        return [dict(s) for s in self._segments_by_entry().get(entry_uid, ())]

    def _segments_by_entry(self):
        """Every segment grouped by activity and sorted by time, read again only when the store has changed.

        A list asks for the segments of each of its activities, several times each (the state, the totals,
        the last boundary): reading the whole table at each call made a Home of a few hundred rows parse
        tens of thousands of JSON texts (#24). The store's state is told by SQLite: `data_version` moves
        when another connection commits, `total_changes` when this thread's own does anything; neither
        tells a rollback, which the store counts."""
        db = self.store.db
        stamp = (threading.get_ident(), db.execute("PRAGMA data_version").fetchone()[0], db.total_changes,
                 self.store.rollbacks)
        cached = self._segments
        if cached is None or cached[0] != stamp:
            index = defaultdict(list)
            for s in self.store.all("segment"):
                index[s.get("entryUid")].append(s)
            for segs in index.values():
                segs.sort(key=lambda s: (s.get("startUtcMs") or 0, s.get("endUtcMs") or 2 ** 62))
            cached = self._segments = (stamp, index)
        return cached[1]

    def real_segments(self, entry_uid):
        return model.real(self.segments(entry_uid))

    def display(self, e, missing_required=False, now=None):
        """(state, since) of an activity, as model.display."""
        return model.display(e, self.segments(e["uid"]), now if now is not None else self.clock(), self.zone,
                             missing_required)

    def busy(self, day, skip=None):
        """The minutes of a day taken by the activities, for the time grid's hatched cells."""
        live = {e["uid"] for e in self.entries()}
        segs = [s for s in self.store.all("segment") if s.get("entryUid") in live and not model.is_planned(s)]
        return timegrid.busy_minutes(segs, day, self.tz, self.clock(), skip)

    def open_segment(self, entry_uid):
        return model.open_of(self.segments(entry_uid))

    def todo_list(self):
        """The TODO activities (not deleted)."""
        return [e for e in self.entries() if e.get("kind") != ABSENCE and e.get("status") == TODO]

    def running(self):
        """The running activities, those at work first, then the suspended ones; the latest moved first."""
        out = [e for e in self.entries() if e.get("status") == RUNNING and e.get("kind") != ABSENCE]
        opened = {e["uid"]: self.open_segment(e["uid"]) is not None for e in out}
        return sorted(out, key=lambda e: (not opened[e["uid"]], -self.last_boundary(e["uid"])))

    def last_boundary(self, entry_uid):
        segs = self.real_segments(entry_uid)
        return max((max(s.get("startUtcMs") or 0, s.get("endUtcMs") or 0) for s in segs), default=0)

    def totals(self, entry_uid, now=None):
        """Milliseconds of work, travel, pause and absence; an open segment counts until [now]; planned never."""
        now = now or self.clock()
        out = {WORK: 0, TRAVEL: 0, PAUSE: 0, ABSENCE: 0}
        for s in self.real_segments(entry_uid):
            end = s.get("endUtcMs") or now
            out[s.get("kind", WORK)] = out.get(s.get("kind", WORK), 0) + max(0, end - s["startUtcMs"])
        return out

    def masters(self, type_, company=None):
        """The live, not archived records of a master type, in their order; clients of [company] only."""
        rows = [r for r in self.store.all(type_) if not r.get("archived")]
        if company is not None and type_ == "client":
            rows = [r for r in rows if r.get("companyUid") == company]
        return sorted(rows, key=lambda r: (r.get("position") is None, r.get("position") or 0,
                                           (r.get("name") or r.get("text") or "").lower()))

    def name(self, type_, uid):
        """The name of a record, also of a company, client or role deleted elsewhere (Store.last_known)."""
        r = self.store.last_known(type_, uid) if uid else None
        return (r.get("name") or r.get("text") or "") if r else ""

    def label(self, e):
        """"Client · description", as the app's Home cards."""
        who = self.name("client", e.get("clientUid")) or self.name("company", e.get("companyUid"))
        what = (e.get("activity") or "").strip()
        return " · ".join(x for x in (who, what) if x) or "—"

    # ---- master data typed freely ----

    def resolve(self, type_, value, company=None):
        """
        The uid of [value]: a record's uid, or a name matched without case
        among the live records (clients of the same company first); an
        unknown name becomes a personal record when the policy allows it.
        """
        if not value:
            return None
        value = value.strip()
        if not value:
            return None
        if self.store.last_known(type_, value) is not None:
            return value
        if _UUID.match(value):
            # the uid of a record that is no longer here, never a name to create one with
            raise WorkError("not_found", value)
        key = value.casefold()
        found = [r for r in self.store.all(type_) if (r.get("name") or "").strip().casefold() == key]
        if type_ == "client" and company is not None:
            found.sort(key=lambda r: r.get("companyUid") != company)
        live = [r for r in found if not r.get("archived")] or found
        if live:
            return live[0]["uid"]
        if not self.policy.master_free:
            raise WorkError("master_locked", type_)
        uid = new_uid()
        fields = {"name": value, "archived": False}
        if type_ == "client":
            fields["companyUid"] = company
        self.store.write(type_, uid, fields, self.clock())
        return uid

    # ---- writing ----

    def _touch(self, uid, fields, at=None):
        """Changes the activity; nothing at all when [fields] are as they were (Store.write sends only what changes)."""
        old = self.store.get("entry", uid)
        if old is not None and all(old.get(k) == v for k, v in fields.items()):
            return
        fields = dict(fields, updatedUtcMs=at or self.clock())
        self.store.write("entry", uid, fields, self.clock())

    def _segment(self, entry_uid, kind, start, end=None, source=TRACKED, planned=False, extra=None):
        f = {"entryUid": entry_uid, "kind": kind, "startUtcMs": start, "zoneId": self.zone, "source": source,
             "planned": planned}
        if end is not None:
            f["endUtcMs"] = end
        f.update(extra or {})
        uid = new_uid()
        self.store.write("segment", uid, f, self.clock())
        return uid

    def _min_ms(self):
        return max(0, self.policy.behaviour("minDurationSec", 60)) * 1000

    def check_required(self, values):
        """values: {field: filled}; the first field the policy requires and is empty."""
        for name, filled in values.items():
            if not filled and self.policy.field(name).required:
                raise WorkError("required", name)

    def _live(self, uid):
        """The activity, which must not be in the bin."""
        e = self.entry(uid)
        if e.get("deletedUtcMs") is not None:
            raise WorkError("illegal", "deleted")
        return e

    def _client_company(self, company, client):
        """(company uid, client uid) once the client's company agrees with the company."""
        if client is not None:
            client_company = (self.store.last_known("client", client) or {}).get("companyUid")
            if company is not None and client_company is not None and client_company != company:
                raise WorkError("client_company_mismatch")
            company = client_company or company
        return company, client

    def _tags(self, names):
        """Tag names; without free tags only those of the master data."""
        known = {(t.get("name") or "").casefold(): t.get("name") for t in self.store.all("tag")}
        out = []
        for n in names:
            n = n.strip()
            if not n:
                continue
            if n.casefold() in known:
                n = known[n.casefold()]
            elif not self.policy.setting("tagsFreeText", True):
                raise WorkError("tag_not_allowed", n)
            if n not in out:
                out.append(n)
        return out

    # ---- instants: typed, or those of the action buttons, rounded when set (§4.1, §4.2) ----

    def _editable(self):
        if not self.policy.setting("editableTimes", True):
            raise WorkError("times_locked")

    def rounding(self):
        """The action buttons store rounded instants: the setting, effective only with editable times."""
        on = self.round_stored if self.round_stored is not None else self.policy.setting("roundStoredTimes", False)
        return bool(on) and self.policy.setting("editableTimes", True)

    def _floor(self, uid, now):
        """The latest start or end of the activity's segments that is not in the future (a start is never
        put ahead to follow an end in the future: that end moves back instead, §4.1)."""
        best = 0
        for s in self.real_segments(uid):
            for t in (s.get("startUtcMs"), s.get("endUtcMs")):
                if t is not None and t <= now:
                    best = max(best, t)
        return best

    def _close_limit(self, now):
        """How far a closing instant may go: up to FUTURE_CLOSE_MS after now with editable times (§4.1)."""
        return model.close_limit(now) if self.policy.setting("editableTimes", True) else now

    def _check_close(self, end_ms, now):
        """The one check of a closing instant against the future (§4.1): beyond the limit it is refused."""
        if end_ms is not None and end_ms > self._close_limit(now):
            raise WorkError("future_time")

    def _instant(self, uid, now, at, exact, op, old_kind=None, new_kind=None, seg=None):
        """
        The instant of a command: [at] typed (clamped between the latest boundary and now, an error
        when [exact] and it does not fit), else now, rounded for the action buttons when set. A stop
        may lie up to FUTURE_CLOSE_MS after now when times are editable, never beyond it (refused when
        typed, capped when rounded). What closes [seg], the open segment, is never before its start,
        even when that start lies ahead (a switch rounded to the nearest, §4.2).
        """
        floor = self._floor(uid, now)
        if seg is not None and op in (_SWITCH, STOP, SUSPEND):
            floor = max(floor, seg["startUtcMs"])
        upper = self._close_limit(now) if op == STOP else now
        if at is not None:
            if op == STOP:
                self._check_close(at, now)
            if exact:
                if at > upper:
                    raise WorkError("future_time")
                if at < floor:
                    raise WorkError("before_segment")
                return at
            return max(min(at, upper), floor)
        when = now
        if self.rounding():
            tz, q = self.tz, self.quanta
            if op == _START:
                when = model.round_down(now, q[new_kind], tz, floor)
            elif op == _SWITCH:
                when = model.round_switch(now, min(q[old_kind], q[new_kind]), tz,
                                          seg["startUtcMs"] if seg is not None else floor)
            elif op == STOP and old_kind is not None:
                when = model.round_up(now, q[old_kind], tz, self._close_limit(now))
        return max(when, floor)

    def _new_instant(self, now, kind):
        """The instant of a start with nothing before it: now, rounded down when set."""
        return model.round_down(now, self.quanta[kind], self.tz) if self.rounding() else now

    def _trim_future_ends(self, when, now):
        """
        An activity starts (or resumes, or reopens) before the end in the future of an earlier one: that
        end moves back to the start, with a notice (§4.1). A segment not begun yet that the start comes at
        or before (a declared return trip) goes instead, with a notice of its own
        (activitytrack/activitytrack#179); one already begun never does, as in the app's FutureClose.
        Absences are in the future by nature and are left alone.
        """
        live = {e["uid"] for e in self.entries()}
        for s in self.store.all("segment"):
            end = s.get("endUtcMs")
            if (s.get("entryUid") not in live or end is None or end <= now or when >= end
                    or s.get("kind") == ABSENCE or model.is_planned(s)):
                continue
            start = s.get("startUtcMs") or 0
            if start >= now and when <= start:
                self.store.delete("segment", s["uid"], now)
                self.notices.append(("return_removed" if s.get("kind") == TRAVEL else "segment_removed",
                                     s["entryUid"]))
            # only a real overlap: a segment that started (in the past) after [when] keeps its end; one begun
            # at [when] itself (a rounded start) ends now, or the work done would be cut to nothing
            elif start <= when:
                self.store.write("segment", s["uid"], {"endUtcMs": now if when == start else when}, now)
                self.notices.append(("end_moved", s["entryUid"]))

    # ---- commands ----

    def _make_room(self, others, when):
        """
        The activities running, as the user chose (STOP, SUSPEND), or suspended without concurrent
        activities: a working, travelling or paused one alike (§3: suspend is allowed from a pause).
        """
        for e in self.running():
            cmd = others.get(e["uid"])
            if cmd is None and not self.policy.feature("concurrentEntries") and self.open_segment(e["uid"]):
                cmd = SUSPEND
            if cmd == STOP:
                self.stop(e["uid"], at=when)
            elif cmd is not None:
                self.suspend(e["uid"], at=when)

    def _step(self, uid, cmd, at=None, exact=False, source=TRACKED, others=True):
        """One command of the state machine; (the status after it, the instant). [others]: it may touch the other
        activities, suspend them or move a future end back; not for one already over when it is recorded."""
        e = self._live(uid)
        if e.get("kind") == ABSENCE:
            raise WorkError("illegal", f"{cmd} in an absence")
        seg = self.open_segment(uid)
        old_kind = seg.get("kind") if seg is not None else None
        status, mode, close, open_kind = transition(e.get("status"), old_kind, cmd)
        if open_kind == TRAVEL and not self.policy.feature("travel"):
            raise WorkError("feature", "travel")
        now = self.clock()
        if cmd == TICK:
            when = now
        else:
            op = cmd if cmd in (STOP, SUSPEND) else _SWITCH if close else _START
            when = self._instant(uid, now, at, exact, op, old_kind, open_kind, seg)
        if e.get("status") == TODO:
            # the plan has served: the real segment replaces the planned ones
            for s in self.segments(uid):
                if model.is_planned(s):
                    self.store.delete("segment", s["uid"], now)
        if close:
            if when <= seg["startUtcMs"] and seg["startUtcMs"] > now:
                # it has not begun (a switch rounded ahead): closed where it starts it would be nothing
                self.store.delete("segment", seg["uid"], now)
            else:
                self.store.write("segment", seg["uid"], {"endUtcMs": max(when, seg["startUtcMs"])}, now)
        if open_kind is not None:
            if when < now and any(s.get("startUtcMs") == when and (s.get("endUtcMs") or 0) > now
                                  for s in model.real(self.segments(uid))):
                # on the start of its own segment that ends ahead: that work stays; typed it is refused (as the
                # app does), rounded this begins now
                if at is not None and exact:
                    raise WorkError("before_segment")
                when = now
            if others:
                self._trim_future_ends(when, now)
            self._segment(uid, open_kind, when, source=source)
        fields = {"status": status, "mode": mode}
        if status == CLOSED:
            fields["closedUtcMs"] = now
        elif e.get("status") == CLOSED:
            # leaving CLOSED (reopen) clears the closing time and a declared completion (§2.4)
            fields["closedUtcMs"] = None
            fields["completedUtcMs"] = None
        self._touch(uid, fields, at=min(when, now))
        # without concurrent activities what goes back to work or travel suspends the others,
        # as a new start does (app issue #132)
        if others and mode in (WORK, TRAVEL) and not self.policy.feature("concurrentEntries"):
            for other in self.running():
                if other["uid"] != uid and self.open_segment(other["uid"]) is not None:
                    self.suspend(other["uid"], at=when)
        return status, when

    def _check_start(self, kind):
        p = self.policy
        if not p.feature("entries"):
            raise WorkError("feature", "entries")
        if kind == PAUSE:
            raise WorkError("illegal", "start in PAUSE")
        if kind == TRAVEL and not p.feature("travel"):
            raise WorkError("feature", "travel")

    @atomic
    def start(self, req):
        """
        A new activity, RUNNING; with a start and an end in the past, CLOSED ("Passata"). With
        [req].todo the TODO activity starts instead.
        """
        self._check_start(req.mode)
        if req.todo:
            return self._start_from(req)
        if self.policy.planned_only:
            raise WorkError("planned_only")
        now = self.clock()
        start = req.start_ms
        if start is not None and start > now:
            raise WorkError("future_time")
        if req.end_ms is not None:
            if req.end_ms <= (start or now):
                raise WorkError("invalid_range")
            if req.end_ms - (start or now) < self._min_ms():
                raise WorkError("too_short")
        company = self.resolve("company", req.company)
        client = self.resolve("client", req.client, company)
        if client is None and req.mode != TRAVEL:
            raise WorkError("client_required")
        company, client = self._client_company(company, client)
        role = self.resolve("role", req.role)
        self.check_required({"role": role is not None, "locality": bool(req.locality.strip()),
                             "notes": bool(req.notes.strip()), "tags": bool(req.tags)})
        tags = self._tags(req.tags)
        when = start if start is not None else self._new_instant(now, req.mode)
        # an activity already over when it is recorded does not interrupt what is running now, nor moves an
        # end or a return trip that lies ahead
        past = req.end_ms is not None and req.end_ms <= now
        if not past:
            self._make_room(req.others, when)
            self._trim_future_ends(when, now)
        uid = new_uid()
        self.store.write("entry", uid, {
            "kind": ACTIVITY, "status": RUNNING, "mode": req.mode, "zoneId": self.zone,
            "activity": req.activity.strip() or None, "companyUid": company, "clientUid": client, "roleUid": role,
            "locality": req.locality.strip() or None, "notes": req.notes.strip() or None,
            "tags": tags, "needsReview": False, "priority": 0,
            "plannedEndUtcMs": req.end_ms if req.end_ms is not None and req.end_ms > now else None,
            "createdUtcMs": now, "updatedUtcMs": now,
        }, now)
        self._segment(uid, req.mode, when, source=MANUAL if start is not None else TRACKED)
        if past:
            self._step(uid, STOP, at=req.end_ms, exact=True)
        return uid

    def _start_from(self, req):
        """The TODO activity [req].todo starts; what the request names replaces its details."""
        e = self._live(req.todo)
        if e.get("status") != TODO or e.get("kind") == ABSENCE:
            raise WorkError("illegal", f"start in {e.get('status')}")
        now = self.clock()
        if req.start_ms is not None and req.start_ms > now:
            raise WorkError("future_time")
        f = {}
        company = self.resolve("company", req.company) if req.company else None
        client = self.resolve("client", req.client, company or e.get("companyUid")) if req.client else None
        if req.shown and (company or req.shown.get("companyUid"), client) == (
                req.shown.get("companyUid"), req.shown.get("clientUid")):
            company = client = None
        company, client = company or e.get("companyUid"), client or e.get("clientUid")
        if client is None and req.mode != TRAVEL:
            raise WorkError("client_required")
        f["companyUid"], f["clientUid"] = self._client_company(company, client)
        if req.role:
            f["roleUid"] = self.resolve("role", req.role)
        shown = req.shown or {}
        for key, value in (("activity", req.activity), ("locality", req.locality), ("notes", req.notes)):
            if value.strip() and value.strip() != (shown.get(key) or "").strip():
                f[key] = value.strip()
        if req.tags:
            f["tags"] = self._tags(req.tags)
        if req.end_ms is not None and req.end_ms > now:
            f["plannedEndUtcMs"] = req.end_ms
        self.check_required({"role": bool(f.get("roleUid", e.get("roleUid"))),
                             "locality": bool(f.get("locality", e.get("locality"))),
                             "notes": bool(f.get("notes", e.get("notes"))),
                             "tags": bool(f.get("tags", e.get("tags")))})
        when = req.start_ms if req.start_ms is not None else self._new_instant(now, req.mode)
        # as for a new activity: one already over does not interrupt what is running now
        past = req.end_ms is not None and req.end_ms <= now
        if not past:
            self._make_room(req.others, when)
        self._touch(req.todo, f)
        self._step(req.todo, req.mode, at=req.start_ms, source=MANUAL if req.start_ms is not None else TRACKED,
                   others=not past)
        if req.end_ms is not None and req.end_ms <= now:
            self._step(req.todo, STOP, at=req.end_ms, exact=True)
        return req.todo

    @atomic
    def start_todo(self, uid, kind=WORK, at=None, exact=False):
        """TODO -> RUNNING: the planned segments go, [kind] (WORK or TRAVEL) opens."""
        self._check_start(kind)
        if self.entry(uid).get("status") != TODO:
            raise WorkError("illegal", "start")
        self._step(uid, kind, at, exact, source=MANUAL if at is not None else TRACKED)
        return uid

    @atomic
    def switch(self, uid, kind, at=None, exact=False):
        """RUNNING with an open segment of another kind: close it and open [kind] at one instant."""
        if self.open_segment(uid) is None:
            raise WorkError("illegal", "switch")
        return self._step(uid, kind, at, exact)[0]

    @atomic
    def resume(self, uid, kind=WORK, at=None, exact=False):
        """RUNNING without an open segment: open [kind] (WORK or TRAVEL)."""
        if self.entry(uid).get("status") != RUNNING or self.open_segment(uid) is not None:
            raise WorkError("illegal", "resume")
        return self._step(uid, kind, at, exact)[0]

    @atomic
    def suspend(self, uid, at=None, exact=False):
        """Internal, no button: close the open segment; what happens to the others when one starts."""
        return self._step(uid, SUSPEND, at, exact)[0]

    @atomic
    def stop(self, uid, at=None, exact=False, return_trip=False):
        """
        RUNNING -> CLOSED: the open segment ends at [at] (up to FUTURE_CLOSE_MS, 24 hours, after now with
        editable times), `closedUtcMs` is now. With [return_trip] the return travel is added (§3.2, see
        return_trip_offered).
        """
        outbound = None
        if return_trip:
            self._editable()
            outbound = self._outbound(uid)
            if outbound is None:
                raise WorkError("illegal", "no return trip")
        status, when = self._step(uid, STOP, at, exact)
        if outbound is not None:
            extra = {k: outbound[k] for k in ("kmEstimated", "kmDeclared") if outbound.get(k) is not None}
            # no location samples on the desktop: the return has none
            self._segment(uid, TRAVEL, when, when + outbound["endUtcMs"] - outbound["startUtcMs"], source=MANUAL,
                          extra=extra)
        return status

    @atomic
    def tick(self, uid):
        """TODO -> CLOSED, a task ticked off: the planned segments go."""
        return self._step(uid, TICK)[0]

    @atomic
    def untick(self, uid):
        """A task ticked off (CLOSED, no real segment) is TODO again (the library's own rule, §3 has none)."""
        e = self._live(uid)
        if e.get("kind") == ABSENCE or e.get("status") != CLOSED or self.real_segments(uid):
            raise WorkError("illegal", "untick")
        self._touch(uid, {"status": TODO, "mode": None, "closedUtcMs": None, "completedUtcMs": None})

    @atomic
    def complete(self, uid):
        """
        "Completa" (§2.4, §3, activitytrack/activitytrack#189): a closed activity of travel only, shown
        incomplete, is declared complete now (model.can_complete). A required field left empty still keeps
        it incomplete.
        """
        e = self._live(uid)
        if not model.can_complete(e, self.segments(uid)):
            raise WorkError("illegal", "complete")
        self._touch(uid, {"completedUtcMs": self.clock()})

    @atomic
    def uncomplete(self, uid):
        """"Annulla completamento": the declared completion goes (model.can_uncomplete)."""
        e = self._live(uid)
        if not model.can_uncomplete(e):
            raise WorkError("illegal", "uncomplete")
        self._touch(uid, {"completedUtcMs": None})

    @atomic
    def reopen(self, uid, kind=WORK, at=None, exact=False):
        """CLOSED -> RUNNING: [kind] opens at [at]; the gap stays a gap. The interface asks first."""
        self._check_start(kind)
        if self.entry(uid).get("status") != CLOSED:
            raise WorkError("illegal", "reopen")
        return self._step(uid, kind, at, exact, source=MANUAL if at is not None else TRACKED)[0]

    @atomic
    def delete(self, uid):
        """Into the bin (restorable): `deletedUtcMs` is now."""
        e = self._live(uid)
        if e.get("kind") != ABSENCE and e.get("status") == TODO:
            # ignoreTodos maps to delete/restore (§7)
            if not (self.policy.feature("deleteTodos") or self.policy.feature("ignoreTodos")):
                raise WorkError("feature", "deleteTodos")
        elif not self.policy.feature("deleteEntries"):
            raise WorkError("feature", "deleteEntries")
        self._touch(uid, {"deletedUtcMs": self.clock()})

    @atomic
    def restore(self, uid):
        if self.entry(uid).get("deletedUtcMs") is None:
            raise WorkError("illegal", "restore")
        self._touch(uid, {"deletedUtcMs": None})

    # ---- the choices of the travel and stop sheets (§3, §3.2) ----

    def asks_completion(self, uid):
        """Travel is asked from work: the interface asks "Hai completato l'attività lavorativa?"."""
        seg = self.open_segment(uid)
        return self.entry(uid).get("status") == RUNNING and seg is not None and seg.get("kind") == WORK

    @atomic
    def travel_from_work(self, uid, completed, at=None):
        """
        The answer to that question: yes closes the activity at the instant and starts a new anonymous
        one travelling from the same instant; no switches to TRAVEL in the same activity. The uid of
        the activity travelling is returned.
        """
        self._check_start(TRAVEL)
        if not self.asks_completion(uid):
            raise WorkError("illegal", "travel from work")
        if not completed:
            self.switch(uid, TRAVEL, at)
            return uid
        # the new anonymous activity is a start like any other
        if self.policy.planned_only:
            raise WorkError("planned_only")
        now = self.clock()
        when = self._instant(uid, now, at, False, _SWITCH, WORK, TRAVEL, self.open_segment(uid))
        self._step(uid, STOP, at=when)
        new = new_uid()
        self.store.write("entry", new, {
            "kind": ACTIVITY, "status": RUNNING, "mode": TRAVEL, "zoneId": self.zone, "needsReview": False,
            "priority": 0, "createdUtcMs": now, "updatedUtcMs": now,
        }, now)
        self._segment(new, TRAVEL, when)
        return new

    def _outbound(self, uid):
        """
        The outbound travel of §3.2: the last TRAVEL segment before the first WORK segment that follows
        a travel, when no TRAVEL comes after the last WORK segment; else None.
        """
        segs = [s for s in self.real_segments(uid) if s.get("kind") in (WORK, TRAVEL)]
        kinds = [s["kind"] for s in segs]
        if TRAVEL not in kinds or WORK not in kinds:
            return None
        work_after = [i for i, k in enumerate(kinds) if k == WORK and i > kinds.index(TRAVEL)]
        if not work_after:
            return None
        last_work = max(i for i, k in enumerate(kinds) if k == WORK)
        if any(k == TRAVEL and i > last_work for i, k in enumerate(kinds)):
            return None
        out = [s for i, s in enumerate(segs) if i < work_after[0] and s["kind"] == TRAVEL]
        return out[-1] if out and out[-1].get("endUtcMs") is not None else None

    def return_trip_offered(self, uid):
        """On stop the interface offers the return trip (§3.2): a TRAVEL segment, later a WORK one, no TRAVEL after."""
        return self.entry(uid).get("status") == RUNNING and self._outbound(uid) is not None

    def return_trip_addable(self, uid):
        """The third choice (stop and add the return trip) needs editable times."""
        return self.return_trip_offered(uid) and bool(self.policy.setting("editableTimes", True))

    def resume_kind(self, uid):
        """"Riprendi" from a pause: the kind of the last WORK or TRAVEL segment starting before it (WORK when none)."""
        pause = self.open_segment(uid)
        limit = pause["startUtcMs"] if pause is not None and pause.get("kind") == PAUSE else None
        for s in reversed(self.real_segments(uid)):
            if s.get("kind") in (WORK, TRAVEL) and (limit is None or s["startUtcMs"] < limit):
                return s["kind"]
        return WORK

    @atomic
    def travel_back(self, uid, at=None):
        """Choice 1 of the stop sheet, "Avvia viaggio di ritorno": TRAVEL now, the activity keeps running."""
        if self.open_segment(uid) is None:
            return self.resume(uid, TRAVEL, at)
        return self.switch(uid, TRAVEL, at)

    @atomic
    def perform(self, uid, verb, kind=WORK, at=None, exact=False):
        """
        One of the actions of texts.entry_actions by name: start, switch, resume, reopen (opening [kind]),
        stop, tick, untick, complete, uncomplete, delete, restore. The questions of §3 (travel from work, the
        return trip) are the interface's: it calls travel_from_work, travel_back or stop(return_trip=) after asking.
        """
        if verb == "start":
            return self.start_todo(uid, kind, at, exact)
        if verb == "switch":
            return self.switch(uid, kind, at, exact)
        if verb == "resume":
            return self.resume(uid, kind, at, exact)
        if verb == "reopen":
            return self.reopen(uid, kind, at, exact)
        if verb == "stop":
            return self.stop(uid, at, exact)
        if verb in ("tick", "untick", "complete", "uncomplete", "delete", "restore"):
            return getattr(self, verb)(uid)
        raise WorkError("illegal", verb)

    # ---- details ----

    @atomic
    def edit(self, uid, *, activity=None, client=None, company=None, role=None, locality=None, notes=None,
             tags=None):
        """Changes the details given (None = unchanged; "" clears a text)."""
        e = self._live(uid)
        f = {}
        if activity is not None:
            f["activity"] = activity.strip() or None
        if company is not None:
            f["companyUid"] = self.resolve("company", company)
        if client is not None:
            comp = f.get("companyUid", e.get("companyUid"))
            f["clientUid"] = self.resolve("client", client, comp)
            if f["clientUid"]:
                known = self.store.last_known("client", f["clientUid"]) or {}
                f["companyUid"] = known.get("companyUid") or comp
        if role is not None:
            f["roleUid"] = self.resolve("role", role)
        if locality is not None:
            f["locality"] = locality.strip() or None
        if notes is not None:
            f["notes"] = notes.strip() or None
        if tags is not None:
            f["tags"] = self._tags(tags)
        if f:
            self._touch(uid, f)

    # ---- TODO activities: plan, due date, priority ----

    @atomic
    def save_todo(self, uid, activity=SAME, *, company=SAME, client=SAME, role=SAME, notes=SAME, locality=SAME,
                  tags=SAME, due_date=SAME, due_min=None, plan_date=SAME, plan_min=None, duration_min=None,
                  priority=SAME, planned=None, refs=None):
        """
        Creates ([uid] None) or changes a TODO activity; returns its uid. A detail left out stays as it is
        (empty in a new one); due_min goes with due_date, plan_min and duration_min with plan_date. [planned]:
        [(start ms, end ms, kind)] planned segments, replacing the ones it has (None leaves them). company,
        client and role are a record's uid or a name typed freely, as for the activities. [refs]: one external
        reference a line (the `externalRef` records, replaced; None leaves them).
        """
        existing = self._live(uid) if uid else None
        if existing is not None and (existing.get("status") != TODO or existing.get("kind") == ABSENCE):
            raise WorkError("illegal", "save_todo")
        old = existing or {}
        if activity is not SAME or existing is None:
            activity = "" if activity is SAME else (activity or "").strip()
            if not activity:
                raise WorkError("title_required")
        if due_date is SAME:
            due_date, due_min = model.day_of(old.get("dueDate")), old.get("dueTimeMin")
        if plan_date is SAME:
            if (plan_min, duration_min) != (None, None):
                raise WorkError("plan_day_required")
            plan_date = model.day_of(old.get("planDate"))
            plan_min, duration_min = old.get("planStartMin"), old.get("durationMin")
        if plan_date is None and plan_min is not None:
            raise WorkError("plan_day_required")
        if duration_min is not None and plan_min is None:
            raise WorkError("plan_time_required")
        if plan_min is not None and not 0 <= plan_min < 1440:
            raise WorkError("invalid_time")
        if duration_min is not None and not 1 <= duration_min <= MAX_DURATION_MIN:
            raise WorkError("invalid_range")
        priority = (old.get("priority") if priority is SAME else priority) or 0
        if priority not in model.PRIORITIES:
            raise WorkError("invalid_priority")
        if plan_date is not None and not self.policy.feature("planning"):
            if existing is None or existing.get("planDate") != plan_date.isoformat():
                raise WorkError("feature", "planning")
        company_uid, client_uid = old.get("companyUid"), old.get("clientUid")
        if company is not SAME or client is not SAME:
            company_uid = company_uid if company is SAME else self.resolve("company", company)
            client_uid = client_uid if client is SAME else self.resolve("client", client, company_uid)
            if company is SAME and client_uid is not None:
                # the client brings its own company
                company_uid = (self.store.last_known("client", client_uid) or {}).get("companyUid") or company_uid
            company_uid, client_uid = self._client_company(company_uid, client_uid)
        self.check_required({"todoPriority": priority > 0, "todoDue": due_date is not None,
                             "todoPlan": plan_date is not None})
        now = self.clock()
        fields = {
            "companyUid": company_uid, "clientUid": client_uid,
            "dueDate": due_date.isoformat() if due_date else None, "dueTimeMin": due_min if due_date else None,
            "planDate": plan_date.isoformat() if plan_date else None,
            "planStartMin": plan_min if plan_date else None, "durationMin": duration_min if plan_date else None,
            "priority": priority,
        }
        if activity is not SAME:
            fields["activity"] = activity
        for key, value in (("notes", notes), ("locality", locality)):
            if value is not SAME or existing is None:
                fields[key] = None if value is SAME else (value or "").strip() or None
        if role is not SAME or existing is None:
            fields["roleUid"] = None if role is SAME else self.resolve("role", role)
        if tags is not SAME or existing is None:
            fields["tags"] = [] if tags is SAME else self._tags(tags)
        if uid is None:
            uid = new_uid()
            fields.update(kind=ACTIVITY, status=TODO, mode=None, zoneId=self.zone, needsReview=False,
                          createdUtcMs=now)
        self._touch(uid, fields)
        if planned is not None:
            for s in self.segments(uid):
                if model.is_planned(s):
                    self.store.delete("segment", s["uid"], now)
            for start, end, kind in planned:
                if end <= start:
                    raise WorkError("invalid_range")
                self._segment(uid, kind, start, end, source=MANUAL, planned=True)
        if refs is not None:
            for r in self.store.all("externalRef"):
                if r.get("entryUid") == uid:
                    self.store.delete("externalRef", r["uid"], now)
            for line in refs.splitlines():
                if line.strip():
                    self.store.write("externalRef", new_uid(),
                                     {"entryUid": uid, "kind": ref_kind(line), "value": line.strip()}, now)
        return uid

    @atomic
    def postpone(self, uid, minutes=None, now=None):
        """The plan later by the setting planSnoozeMin (or [minutes]); an activity without plan is left as it is."""
        if not self.policy.feature("planning"):
            raise WorkError("feature", "planning")
        e = self._live(uid)
        minutes = minutes or self.policy.setting("planSnoozeMin", 15)
        moved = model.postponed(e, minutes, now or model.from_ms(self.clock(), self.tz), self.tz)
        if moved is not None:
            self._touch(uid, moved)
        return moved

    # ---- absences (§3.1) ----

    def _windows(self, type_):
        return [(r.get("dayOfWeek"), r.get("startMin"), r.get("endMin")) for r in self.store.all(type_)
                if r.get("dayOfWeek") is not None and r.get("startMin") is not None and r.get("endMin") is not None]

    def _days_off(self):
        days = (model.day_of(d.get("date")) for d in self.store.all("dayOff"))
        return {d for d in days if d is not None}

    @atomic
    def save_absence(self, uid, first=SAME, last=None, *, company=SAME, absence_kind=SAME, notes=SAME,
                     start_min=None, end_min=None):
        """
        Creates ([uid] None) or changes an absence from [first] to [last] (dates; default the same day);
        returns its uid. company None = every company. With start_min and end_min one segment a day;
        without, one per working window of each working day (days without schedule and days off
        skipped; without any schedule, the whole day). Changing it: what is left out stays as it is, new days
        or times replace its segments.
        """
        existing = self._live(uid) if uid else None
        if existing is not None and existing.get("kind") != ABSENCE:
            raise WorkError("illegal", "save_absence")
        if absence_kind is not SAME and absence_kind not in ABSENCE_KINDS:
            raise WorkError("illegal", absence_kind)
        spans = None
        if first is not SAME or existing is None:
            spans = self._absence_spans(first, last or first, start_min, end_min)
        now = self.clock()
        fields = {}
        if company is not SAME or existing is None:
            fields["companyUid"] = None if company is SAME else self.resolve("company", company)
        if absence_kind is not SAME or existing is None:
            fields["absenceKind"] = ABSENCE if absence_kind is SAME else absence_kind
        if notes is not SAME or existing is None:
            fields["notes"] = None if notes is SAME else notes.strip() or None
        if uid is None:
            uid = new_uid()
            fields.update(kind=ABSENCE, status=CLOSED, mode=None, zoneId=self.zone, needsReview=False, priority=0,
                          closedUtcMs=now, createdUtcMs=now)
        elif spans is not None:
            for s in self.segments(uid):
                self.store.delete("segment", s["uid"], now)
        self._touch(uid, fields)
        for start, end in spans or ():
            self._segment(uid, ABSENCE, start, end, source=MANUAL)
        return uid

    def _absence_spans(self, first, last, start_min, end_min):
        if (start_min is None) != (end_min is None):
            raise WorkError("invalid_time")
        if start_min is not None and not 0 <= start_min < end_min <= 1440:
            raise WorkError("invalid_range")
        if last < first:
            raise WorkError("invalid_range")
        spans = model.absence_segments(first, last, self.tz, self._windows("workSchedule"),
                                       self._windows("lunchBreak"), self._days_off(), start_min, end_min)
        if not spans:
            raise WorkError("no_working_days")
        return spans

    def add_absence(self, first, last=None, **kw):
        return self.save_absence(None, first, last, **kw)

    def absent_all_day(self, day):
        """An absence for the whole [day] (a date), from the day-start reminder."""
        return self.save_absence(None, day)

    # ---- times (policy editableTimes) ----

    def overlapping(self, entry_uid):
        segs = self.real_segments(entry_uid)
        return any(a.get("endUtcMs") is None or a["endUtcMs"] > b["startUtcMs"] for a, b in zip(segs, segs[1:]))

    def _review(self, entry_uid):
        """The "to check" mark follows the segments (server SYNC.md §11)."""
        e = self.entry(entry_uid)
        over = self.overlapping(entry_uid)
        if bool(e.get("needsReview")) != over:
            self._touch(entry_uid, {"needsReview": over})

    def _is_last(self, seg):
        """The segment is the last real one of its activity: its end may lie up to FUTURE_CLOSE_MS ahead (§4.1)."""
        real = self.real_segments(seg["entryUid"])
        return bool(real) and real[-1]["uid"] == seg["uid"]

    def _check_times(self, e, seg, start_ms, end_ms, planned):
        """
        The times of a segment of [e] against the future and the length (planned and absence ones may lie
        ahead). An instant left as it was is not refused for lying ahead: a switch rounded to the nearest
        stores one (§4.2, activitytrack/activitytrack#179).
        """
        now = self.clock()
        if not (planned or e.get("kind") == ABSENCE):
            if start_ms > now and (seg is None or start_ms != seg.get("startUtcMs")):
                raise WorkError("future_time")
            if end_ms is not None and end_ms > now and (seg is None or end_ms != seg.get("endUtcMs")):
                if not (seg is None or self._is_last(seg)):
                    raise WorkError("future_time")
                self._check_close(end_ms, now)
        if end_ms is not None and end_ms - start_ms < self._min_ms():
            raise WorkError("too_short" if end_ms > start_ms else "invalid_range")

    @staticmethod
    def _kind_fits(e, kind, planned):
        """ABSENCE segments belong to absences, never planned; an absence has no other kind."""
        if (kind == ABSENCE) != (e.get("kind") == ABSENCE) or (planned and kind == ABSENCE):
            raise WorkError("illegal", f"{kind} segment in {e.get('kind')}")

    @atomic
    def edit_segment(self, seg_uid, start_ms=SAME, end_ms=SAME, kind=SAME):
        """Changes the times or the kind given; what is left out, or is as it was, stays as it is now."""
        self._editable()
        seg = self.store.get("segment", seg_uid)
        if seg is None:
            raise WorkError("not_found", seg_uid)
        start_ms = seg["startUtcMs"] if start_ms is SAME else start_ms
        end_ms = seg.get("endUtcMs") if end_ms is SAME else end_ms
        kind = seg.get("kind") if kind is SAME else kind
        if (start_ms, end_ms, kind) == (seg["startUtcMs"], seg.get("endUtcMs"), seg.get("kind")):
            return
        e = self._live(seg["entryUid"])
        planned = model.is_planned(seg)
        if (seg.get("endUtcMs") is None) != (end_ms is None) or (end_ms is None and kind != seg.get("kind")):
            # the running segment stays running, of the entry's mode
            raise WorkError("illegal", "running segment")
        self._kind_fits(e, kind, planned)
        self._check_times(e, seg, start_ms, end_ms, planned)
        self.store.write("segment", seg_uid, {"startUtcMs": start_ms, "endUtcMs": end_ms, "kind": kind,
                                              "source": MANUAL}, self.clock())
        self._review(seg["entryUid"])

    @atomic
    def add_segment(self, entry_uid, start_ms, end_ms, kind, planned=False):
        """A finished segment; [planned] only in a TODO activity, which may lie ahead."""
        self._editable()
        e = self._live(entry_uid)
        if planned and (e.get("status") != TODO or e.get("kind") == ABSENCE):
            raise WorkError("illegal", "planned segment")
        if not planned and e.get("status") == TODO:
            # it has a plan only: starting it, or ticking it off, comes first
            raise WorkError("illegal", "segment of a TODO")
        self._kind_fits(e, kind, planned)
        self._check_times(e, None, start_ms, end_ms, planned)
        self._segment(entry_uid, kind, start_ms, end_ms, source=MANUAL, planned=planned)
        self._review(entry_uid)

    @atomic
    def remove_segment(self, seg_uid):
        self._editable()
        seg = self.store.get("segment", seg_uid)
        if seg is None:
            raise WorkError("not_found", seg_uid)
        if seg.get("endUtcMs") is None:
            raise WorkError("illegal", "running segment")
        self.store.delete("segment", seg_uid, self.clock())
        self._review(seg["entryUid"])

    # ---- answers to reminders ----

    @atomic
    def go_on(self, uid):
        """"No, continua" at the planned end: the end is forgotten, on every device."""
        self._live(uid)
        self._touch(uid, {"plannedEndUtcMs": None})
