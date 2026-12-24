# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
"""A server in memory with the protocol's rules (SYNC.md §3–§6), for the engine's tests."""

import json
from urllib.parse import parse_qs, urlsplit

from activitytrack.net import Reply

# what the server refuses a new `entry` without ("invalid")
NEW_ENTRY_FIELDS = ("status", "zoneId", "createdUtcMs")


class FakeServer:
    def __init__(self, now=lambda: 1_000_000):
        self.now = now
        self.rev = 0
        # (type, uid) -> {"rev", "deleted", "fields", "clock"}
        self.records = {}
        self.gone = []
        self.refuse = set()
        self.status = None
        # the error code a refusal carries (426 says app_too_old unless told otherwise)
        self.error = None
        self.requests = []
        # the signed update manifest the server relays in sync/head (absent: an older server)
        self.update = ...
        # judge the activities a push leaves (SYNC.md §1.1), as the real server
        self.rules = False

    def put(self, type_, uid, fields, at=0, central=False):
        """A change made on the server (the web, another phone)."""
        r = self.records.setdefault((type_, uid), {"deleted": False, "fields": {}, "clock": {}, "central": central})
        r["fields"].update(fields)
        r["clock"].update({k: at for k in fields})
        self.rev += 1
        r["rev"] = self.rev

    def leave(self, type_, uid):
        self.rev += 1
        self.gone.append((self.rev, type_, uid))

    def wire(self, key):
        r = self.records[key]
        out = {"type": key[0], "uid": key[1], "rev": r["rev"], "deleted": r["deleted"], "central": r["central"]}
        if not r["deleted"]:
            out["fields"] = dict(r["fields"])
        return out

    def send(self, method, path, body=None):
        self.requests.append((method, path, json.loads(body) if body else None))
        if self.status is not None:
            if self.error or self.status == 426:
                return Reply(self.status, json.dumps({"error": self.error or "app_too_old"}))
            return Reply(self.status, "{}")
        u = urlsplit(path)
        if u.path == "sync/head":
            head = {"rev": self.rev, "serverTime": self.now(), "filesMaxMb": 25}
            if self.update is not ...:
                head["update"] = self.update
            return self._ok(head)
        if u.path == "sync/pull":
            q = parse_qs(u.query)
            if int(q["cursor"][0]) > self.rev:
                # restored from a backup
                return Reply(409, json.dumps({"error": "cursor_ahead", "rev": self.rev}))
            return self._ok(self._pull(int(q["cursor"][0]), int(q["limit"][0])))
        if u.path == "sync/push":
            return self._ok(self._judged(json.loads(body)) if self.rules else self._push(json.loads(body)))
        return Reply(404, "{}")

    def _ok(self, answer):
        return Reply(200, json.dumps(answer))

    def _pull(self, cursor, limit):
        batch = [(r["rev"], ("r", k)) for k, r in self.records.items() if r["rev"] > cursor]
        batch += [(rev, ("g", t, u)) for rev, t, u in self.gone if rev > cursor]
        batch.sort()
        more = len(batch) > limit
        batch = batch[:limit]
        return {
            "serverTime": self.now(),
            "cursor": batch[-1][0] if more else max(self.rev, cursor),
            "more": more,
            "records": [self.wire(x[1]) for _, x in batch if x[0] == "r"],
            "gone": [{"type": x[1], "uid": x[2]} for _, x in batch if x[0] == "g"],
        }

    def broken(self, uid):
        """The rule the activity breaks, or None."""
        e = self.records.get(("entry", uid))
        if e is None or e["deleted"]:
            return None
        f = e["fields"]
        segs = [r["fields"] for (t, _u), r in self.records.items()
                if t == "segment" and not r["deleted"] and r["fields"].get("entryUid") == uid]
        opened = [s["kind"] for s in segs if s.get("endUtcMs") is None and not s.get("planned")]
        if f["status"] != "TODO" and any(s.get("planned") for s in segs):
            return "planned_not_todo"
        if len(opened) > 1:
            return "open_segments"
        if f["status"] == "CLOSED" and opened:
            return "closed_open_segment"
        if f["status"] == "TODO" and any(not s.get("planned") for s in segs):
            return "todo_real_segments"
        return "mode_mismatch" if f.get("mode") != (opened[0] if opened else None) else None

    def _judged(self, body):
        """The push without the changes of the activities it would leave broken, those refused."""
        before, rev = json.dumps([[list(k), r] for k, r in self.records.items()]), self.rev

        def activity(c):
            if c["type"] == "entry":
                return c["uid"]
            known = self.records.get(("segment", c["uid"]), {}).get("fields", {})
            return c.get("fields", {}).get("entryUid") or known.get("entryUid") if c["type"] == "segment" else None
        owners = [activity(c) for c in body["changes"]]
        answer = self._push(body)
        # a segment of an activity this user cannot see is refused too
        bad = {u: self.broken(u) if ("entry", u) in self.records else "entryUid" for u in set(owners) if u}
        bad = {u: rule for u, rule in bad.items() if rule}
        if not bad:
            return answer
        self.records = {tuple(k): r for k, r in json.loads(before)}
        self.rev = rev
        fine = [c for c, u in zip(body["changes"], owners) if u not in bad]
        results = iter(self._push({"changes": fine})["results"])
        return {"serverTime": self.now(), "results": [
            {"uid": c["uid"], "status": "error", "error": "invalid", "detail": bad[u]} if u in bad else next(results)
            for c, u in zip(body["changes"], owners)]}

    def _push(self, body):
        results = []
        for c in body["changes"]:
            key = (c["type"], c["uid"])
            if c["type"] in self.refuse:
                results.append({"uid": c["uid"], "status": "error", "error": "permission", "detail": "locked"})
                continue
            r = self.records.get(key)
            if c["op"] == "delete":
                if r is None:
                    results.append({"uid": c["uid"], "status": "applied", "record": None})
                    continue
                r.update(deleted=True, fields={}, clock={})
                self.rev += 1
                r["rev"] = self.rev
                results.append({"uid": c["uid"], "status": "applied", "record": self.wire(key)})
                continue
            if r is not None and r["deleted"]:
                results.append({"uid": c["uid"], "status": "conflict", "record": self.wire(key)})
                continue
            if r is None:
                # a new activity must come whole, as the real server checks it (a partial one is a
                # change to a record it does not have)
                missing = [k for k in NEW_ENTRY_FIELDS if c["type"] == "entry" and c["fields"].get(k) is None]
                if missing:
                    results.append({"uid": c["uid"], "status": "error", "error": "invalid",
                                    "detail": ", ".join(missing)})
                    continue
                r = self.records[key] = {"deleted": False, "fields": {}, "clock": {}, "central": False}
            refused = False
            for k, v in c["fields"].items():
                t = c["times"][k]
                if t > r["clock"].get(k, -1):
                    r["fields"][k] = v
                    r["clock"][k] = t
                else:
                    refused = True
            self.rev += 1
            r["rev"] = self.rev
            results.append({"uid": c["uid"], "status": "conflict" if refused else "applied", "record": self.wire(key)})
        return {"serverTime": self.now(), "results": results}
