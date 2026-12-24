# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
"""
One sync with ActivityTrack Web (server docs/SYNC.md §5, §7, §12; app
data/sync/SyncEngine.kt): push what changed here, pull what changed there,
a few rounds while either moves. The desktop has no data of its own before
pairing, so the first sync is just a pull from cursor 0. Network calls
happen between transactions, never inside one. Attachment files are not
transferred (docs/DESIGN.md §1).
"""

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import wire
from .i18n import _
from .net import NetworkError
from .reconcile import reconcile

BATCH = 500
MAX_ROUNDS = 50
# what a record that is not one raises when it is kept (a wrong type, no number where one is expected)
_NOT_A_RECORD = (ValueError, TypeError, AttributeError, KeyError, sqlite3.InterfaceError, sqlite3.ProgrammingError)

log = logging.getLogger(__name__)


class SyncRevoked(Exception):
    """401: the server revoked this desktop; the sync stops until it is paired again."""


class SyncIncompatible(Exception):
    """
    426, or an `upgrade_required` answer: the server does not speak this schema; [code] says which side
    (or what) to update. upgrade_required (ACTIVITY-MODEL.md §6) is what a server of schema 3 answers to
    a client of an older one: "Aggiorna l'app per sincronizzare".
    """

    def __init__(self, code):
        super().__init__(code)
        self.code = code

    @classmethod
    def of(cls, body):
        try:
            code = json.loads(body).get("error")
        except (ValueError, AttributeError):
            code = None
        return cls(code if code in wire.INCOMPATIBLE_CODES else wire.APP_TOO_OLD)


class SyncFailed(Exception):
    pass


class CursorAhead(SyncFailed):
    """409 `cursor_ahead` to a pull: the server was restored from a backup older than this copy (SYNC.md §5)."""


class SyncSuperseded(Exception):
    """The PC was paired again, or unpaired, while this sync ran: nothing of it is kept from there on."""


def _error_code(body):
    try:
        code = json.loads(body).get("error")
    except (ValueError, AttributeError, TypeError):
        return None
    return code if isinstance(code, str) else None


@dataclass
class Result:
    pushed: int = 0
    pulled: int = 0
    errors: list = field(default_factory=list)
    # what to tell the user (Store.notices: a change to a ghost of the realignment, not applied)
    notices: list = field(default_factory=list)


@dataclass
class Pulled:
    records: int = 0
    # the pull left changes to push at once (work kept from a reassigned activity, a server restored)
    again: bool = False


def now_ms():
    return int(time.time() * 1000)


class SyncEngine:
    def __init__(self, store, http, clock=now_ms, pairing=...):
        """[pairing]: the pairing [http] speaks for (state "pairing", read before making it); default the present."""
        self.store = store
        self.http = http
        self.clock = clock
        self.pairing = store.get_state("pairing") if pairing is ... else pairing
        # a restored server is answered once a sync
        self._restored = False

    @contextmanager
    def _writing(self):
        """A transaction of the pairing this sync belongs to: the answers of another account's server never mix."""
        with self.store.transaction():
            if self.store.get_state("pairing") != self.pairing:
                raise SyncSuperseded()
            yield

    def head(self):
        """sync/head: the server's revision, to decide whether a pull is worth it."""
        return self._call("GET", "sync/head")

    def sync(self, behind=False):
        """
        [behind]: sync/head gave a revision lower than the cursor (a server restored from a backup): the pull
        that finds it out comes before any push.
        """
        result = Result()
        try:
            with self._writing():
                # what an older process sharing the folder wrote after the store migration
                legacy = self.store.legacy_pending()
                if behind:
                    self.store.forget_revs()
            if behind or self.store.restoring():
                result.pulled += self._pull(result.errors, result.notices).records
            for _round in range(3):
                # the realignment after the store migration (store.py): the changes not pushed yet take
                # this sync's time, so they win over the fields the server's migration stamped; those of the
                # records the migration made from scratch wait for the pull (Store.held), which keeps them
                # (pushed in the next round) or drops them (Store.realigned, issue #21)
                with self._writing():
                    self.store.restamp(self.clock())
                refused = []
                out = self._push(refused)
                with self._writing():
                    self.store.restamped()
                came = self._pull(result.errors, result.notices)
                with self._writing():
                    settled = reconcile(self.store, self.clock())
                result.pushed += out
                result.pulled += came.records
                # only refused changes left: another round would send them again
                if not self.store.has_pending() or not (out or came.records or came.again or settled):
                    break
            result.errors = legacy + refused + result.errors
        except SyncRevoked:
            self._finished("revoked")
            raise
        except SyncIncompatible as e:
            self._finished(f"incompatible: {e.code}")
            raise
        except (SyncFailed, NetworkError) as e:
            self._finished(str(e) or "error")
            raise
        self._finished(result.errors[0] if result.errors else None, ok=True)
        return result

    def set_state(self, key, value):
        with self._writing():
            self.store.set_state(key, value)

    def _finished(self, error, ok=False):
        with self._writing():
            if ok:
                self.store.set_state("last_sync", self.clock())
            self.store.set_state("last_error", error)

    def _call(self, method, path, body=None):
        reply = self.http.send(method, path, json.dumps(body) if body is not None else None)
        if reply.status == 401:
            raise SyncRevoked()
        if reply.status == 426:
            raise SyncIncompatible.of(reply.body)
        if reply.status != 200:
            # whatever the status, the server names this refusal
            if _error_code(reply.body) == wire.UPGRADE_REQUIRED:
                raise SyncIncompatible(wire.UPGRADE_REQUIRED)
            if reply.status == 409 and _error_code(reply.body) == wire.CURSOR_AHEAD:
                raise CursorAhead(f"HTTP {reply.status} on {path}")
            raise SyncFailed(f"HTTP {reply.status} on {path}")
        try:
            answer = json.loads(reply.body)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise SyncFailed(f"bad answer on {path}")
        server_time = answer.get("serverTime")
        if isinstance(server_time, int):
            # the server's clock minus ours, for the reminders and the "now" of commands
            with self._writing():
                self.store.set_state("offset", server_time - self.clock())
        return answer

    def _push(self, errors):
        """The changes accepted; [errors] gets those refused, once each however many times they were sent."""
        taken = 0
        for _round in range(MAX_ROUNDS):
            with self._writing():
                batch = self.store.pending(BATCH)
                self.store.sending(batch)
            if not batch:
                errors.clear()
                return taken
            body = {"deviceTime": self.clock(), "changes": [self.store.change(r) for r in batch]}
            answer = self._call("POST", "sync/push", body)
            results = answer.get("results")
            if not isinstance(results, list):
                raise SyncFailed("push answer without results")
            if len(results) != len(batch):
                raise SyncFailed(f"push answer: {len(results)} results for {len(batch)} changes")
            with self._writing():
                failed = [e for e in (self._answered(r, a) for r, a in zip(batch, results)) if e]
            errors[:] = failed
            taken += len(batch) - len(failed)
            # only errors left: they stay for the next sync
            if len(failed) == len(batch):
                return taken
        return taken

    def _answered(self, row, result):
        try:
            return self.store.pushed(row, result)
        except _NOT_A_RECORD as e:
            # the change stays pending, the others go on
            log.warning("%s %s: the answer to its push cannot be kept: %s", row["type"], row["uid"], e)
            return self.store.unreadable({"type": row["type"], "uid": row["uid"]}, e)

    def _pull(self, errors, notices=None):
        """What came, as Pulled."""
        out = Pulled()
        for _round in range(MAX_ROUNDS * 20):
            try:
                answer = self._call("GET", f"sync/pull?cursor={self.store.cursor}&limit={BATCH}")
            except CursorAhead:
                if self._restored:
                    raise
                self._restored = True
                log.warning("the server was restored from a backup: this copy is compared and sent whole")
                with self._writing():
                    self.store.restored(self.clock())
                out.again = True
                continue
            cursor = answer.get("cursor")
            if not isinstance(cursor, int):
                raise SyncFailed("pull answer without cursor")
            records = answer.get("records") or []
            with self._writing():
                for r in records:
                    if isinstance(r, dict) and r.get("type") and r.get("uid"):
                        try:
                            self.store.pulled(r)
                        except _NOT_A_RECORD as e:
                            # one record that cannot be kept is an error to show, never a stop
                            log.warning("%s %s: cannot be kept: %s", r["type"], r["uid"], e)
                            errors.append(self.store.unreadable(r, e))
                # the activities first: what hangs from one kept here (Store.gone) goes with it
                gone = [g for g in answer.get("gone") or [] if isinstance(g, dict) and g.get("type") and g.get("uid")]
                for g in sorted(gone, key=lambda g: g["type"] != "entry"):
                    if self.store.gone(g["type"], g["uid"], self.clock()):
                        out.again = True
                self.store.set_state("cursor", cursor)
            out.records += len(records)
            if answer.get("more") is not True:
                with self._writing():
                    # a pull from 0 after the store migration is over: what the server lacks goes
                    dropped = self.store.realigned(self.clock())
                    self.store.settled()
                if notices is not None:
                    notices += dropped
                return out
        return out


def no_token():
    """Paired, but the token cannot be had: said as a failure, or the sync would stop without a word."""
    return _("il token di accesso non si legge dal portachiavi del sistema: sbloccalo; se non basta, associa di "
             "nuovo il PC.")


POLICY_EVERY_S = 300
# what refresh_update() answers besides "" and an error text
UNPAIRED, REVOKED, INCOMPATIBLE = "unpaired", "revoked", "incompatible"
# a manifest is a few kilobytes: more is not one
MAX_UPDATE = 1024 * 1024


class Runner:
    """
    One run of the sync as every interface does it: a check of sync/head
    unless [full] (a pull only when the server moved), the push and the
    pull, then the user's policy (server SYNC.md §8; asked again every 5
    minutes, as a policy change does not move the revision). The outcome
    is a state — ok, idle, offline, failed, revoked, incompatible,
    unpaired — and a detail; revoked and incompatible stay in the store.
    """

    def __init__(self, session):
        self.session = session
        self._policy_at = 0

    def run(self, full=True):
        """One run; never raises, or the caller's thread would end and the sync with it, unsaid."""
        try:
            for _try in range(3):
                try:
                    return self._run(full)
                except SyncSuperseded:
                    # paired again meanwhile: from the start, with the new account
                    full = True
            return "failed", ""
        except Exception as e:
            log.exception("sync")
            return "failed", f"{type(e).__name__}: {e}"

    def _run(self, full):
        store = self.session.store
        # before the account and its token are read
        pairing = store.get_state("pairing")
        try:
            http = self.session.http()
        except NetworkError as e:
            # the account's address is refused (http:// without --dev): no network to wait for
            return "failed", str(e)
        if http is None:
            if self.session.account is None:
                return "unpaired", ""
            return "failed", no_token()
        engine = SyncEngine(store, http, pairing=pairing)
        head = None
        cursor = store.cursor
        try:
            if not full and not store.has_pending() and not store.realigning():
                head = engine.head()
                self.update(head, engine)
                if head.get("rev") == cursor:
                    engine.set_state("incompatible", None)
                    changed = self.policy(http, force=False, engine=engine)
                    return ("ok" if changed else "idle"), ""
            # the server tells here of a new version (docs/SYNC.md §12.4): the head is asked once a run
            if head is None:
                head = engine.head()
                self.update(head, engine)
            rev = head.get("rev")
            result = engine.sync(behind=isinstance(rev, int) and rev < cursor)
            engine.set_state("incompatible", None)
            self.policy(http, force=True, engine=engine)
            return "ok", (result.errors[0] if result.errors else "")
        except SyncRevoked:
            engine.set_state("revoked", True)
            return "revoked", ""
        except SyncIncompatible as e:
            engine.set_state("incompatible", e.code)
            return "incompatible", e.code
        except NetworkError as e:
            return "offline", str(e)
        except SyncFailed as e:
            return "failed", str(e)

    def update(self, head, engine=None):
        """The update manifest the server relays in sync/head, kept as it came (checked against the
        pin when used); a server that has none (or an old one) leaves nothing."""
        if "update" not in head:
            return
        text = head["update"]
        if not isinstance(text, str) or len(text) > MAX_UPDATE:
            text = None
        (engine or self.session.store).set_state("update.manifest", text)

    def refresh_update(self):
        """Asks the server for its manifest now ("Check now"): "" when asked; UNPAIRED, REVOKED or
        INCOMPATIBLE + ":" + the code of the server (wire.INCOMPATIBLE_CODES) when the server
        refuses; else the text of what went wrong (the network)."""
        try:
            pairing = self.session.store.get_state("pairing")
            http = self.session.http()
            if http is None:
                return UNPAIRED if self.session.account is None else no_token()
            engine = SyncEngine(self.session.store, http, pairing=pairing)
            self.update(engine.head(), engine)
        except SyncSuperseded:
            return UNPAIRED
        except SyncRevoked:
            self.session.store.set_state("revoked", True)
            return REVOKED
        except SyncIncompatible as e:
            self.session.store.set_state("incompatible", e.code)
            return f"{INCOMPATIBLE}:{e.code}"
        except (SyncFailed, NetworkError) as e:
            return str(e) or "offline"
        return ""

    def policy(self, http, force=True, engine=None):
        """The user's policy; True when it changed. A text that is no policy keeps the last one."""
        from .policy import Policy
        now = time.monotonic()
        if not force and now - self._policy_at < POLICY_EVERY_S:
            return False
        self._policy_at = now
        reply = http.send("GET", "policy")
        if reply.status != 200:
            return False
        try:
            text = json.loads(reply.body).get("policy")
        except (ValueError, AttributeError):
            return False
        if text is not None and Policy.parse(text) is None:
            return False
        store = self.session.store
        if text == store.get_state("policy"):
            return False
        (engine or store).set_state("policy", text)
        return True
