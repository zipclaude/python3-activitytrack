# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
"""
Two devices at work on the same activity: the server refuses a push that would leave it against the model
(server docs/SYNC.md §1.1, the `detail`s of RULES), and would refuse it for ever, as the changes stay
pending. After the pull this copy has both sides, and puts them together as the server does with the ones
it can settle by itself: CLOSED wins over a segment left open, the latest of two open segments stays open,
the plan goes once the activity started. An activity whose times changed for this is marked to check
(`needsReview`); what results is pushed (activitytrack/activitytrack#199).
"""

from . import model
from .model import CLOSED, PAUSE, RUNNING, TODO

# the rules across an activity and its segments
RULES = ("planned_not_todo", "open_segments", "closed_open_segment", "todo_real_segments", "mode_mismatch")


def refused(store):
    """{uid: the rule} of the activities whose changes the server refused for one of RULES."""
    out = {}
    for r in store.errors():
        if r["detail"] not in RULES:
            continue
        uid = r["uid"] if r["type"] == "entry" else (
            store.get(r["type"], r["uid"]) or store.there(r["type"], r["uid"])).get("entryUid")
        if uid:
            out.setdefault(uid, r["detail"])
    return out


def reconcile(store, now_ms):
    """Puts the refused activities right; True when it changed something, to push."""
    with store.transaction():
        return any([_settle(store, uid, rule, now_ms) for uid, rule in refused(store).items()])


def _settle(store, uid, rule, now_ms):
    e = store.get("entry", uid)
    if e is None or e.get("kind") == model.ABSENCE:
        return False
    before = store.db.total_changes
    segments = sorted((s for s in store.all("segment") if s.get("entryUid") == uid),
                      key=lambda s: s.get("startUtcMs") or 0)
    status, closed, real = e.get("status"), e.get("closedUtcMs"), model.real(segments)
    there = store.there("entry", uid)
    if rule == "closed_open_segment" and there.get("status") == CLOSED:
        # the closing elsewhere is later than the status waiting here
        status, closed = CLOSED, there.get("closedUtcMs")
    opened = [s for s in real if s.get("endUtcMs") is None]
    if status == TODO and real:
        # worked on here, put back among the to-dos there: the work stays
        status = RUNNING if opened else CLOSED
    if status != TODO:
        for s in model.planned_segments(segments):
            store.delete("segment", s["uid"], now_ms)
    fields = {"status": status, "mode": None}
    if status == CLOSED:
        fields["closedUtcMs"] = closed = closed or now_ms
        for s in opened:
            _ended_there(store, real, s, now_ms)
            # work gone on here after the closing keeps what it recorded; a pause does not
            late = s["startUtcMs"] >= closed and s.get("kind") != PAUSE
            _close(store, s, now_ms if late else closed, now_ms)
            fields["needsReview"] = True
    elif opened:
        for s, after in zip(opened, opened[1:]):
            _close(store, s, after["startUtcMs"], now_ms)
            fields["needsReview"] = True
        fields["mode"] = opened[-1].get("kind")
    store.write("entry", uid, fields, now_ms)
    # one that waited here with this value lost to a later one on the server: it is said again
    store.renew("entry", uid, ("status", "mode", "closedUtcMs"), now_ms)
    if store.db.total_changes == before:
        return False
    store.write("entry", uid, {"updatedUtcMs": now_ms}, now_ms)
    return True


def _close(store, seg, at, now_ms):
    if seg["startUtcMs"] < at:
        store.write("segment", seg["uid"], {"endUtcMs": at}, now_ms)
    else:
        store.delete("segment", seg["uid"], now_ms)


def _ended_there(store, real, opened, now_ms):
    """The segment this copy ended to open [opened] had ended earlier on the server: that end holds."""
    for s in real:
        if s.get("endUtcMs") != opened["startUtcMs"]:
            continue
        there = store.there("segment", s["uid"]).get("endUtcMs")
        if there is not None and there < s["endUtcMs"]:
            store.write("segment", s["uid"], {"endUtcMs": max(there, s["startUtcMs"])}, now_ms)
