# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
"""
Who this desktop is paired with, its local copy and its token: what the
interface and the sync share. Qt-free, so the tests need no display.
"""

import os
import uuid
from pathlib import Path

from .net import Http
from .pairing import Account, pair
from .store import Store
from .vault import Vault


class Session:
    def __init__(self, folder, allow_http=False, use_keyring=True, zone=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            self.folder.chmod(0o700)
        # http:// servers only for development (--dev)
        self.allow_http = allow_http
        # [zone]: the interface's IANA zone, for a store migration (Store); None: the system's
        self.store = Store(self.folder / "activitytrack.sqlite3", zone=zone)
        self.vault = Vault(self.folder, use_keyring=use_keyring)

    @property
    def account(self):
        text = self.store.get_state("account")
        return Account.from_json(text) if text else None

    def http(self):
        account = self.account
        if account is None:
            return None
        token = self.vault.get(account.device_id)
        if not token:
            return None
        return Http(account.server, account.pin, token, allow_http=self.allow_http)

    def pair(self, link):
        """
        Pairs with [link]'s server. The copy, with the changes not pushed yet, stays for the same server and
        user, also after an unpair, and at the first pairing (what was typed before it leaves with the first
        sync); another server or user starts from an empty one.
        """
        account, token = pair(link, allow_http=self.allow_http)
        old = self.account
        if old is not None:
            self.vault.forget(old.device_id)
        self.vault.put(account.device_id, token)
        with self.store.transaction():
            if not self._same_copy(old, account):
                self.store.reset()
            self.store.set_state("account", account.to_json())
            self._paired_anew()
        return account

    def _same_copy(self, old, account):
        """Whether the local copy is of [account]'s server and user."""
        last = [old.server, old.username] if old is not None else self.store.get_state("last_account")
        if last is None:
            # never paired: nothing here comes from a server
            return self.store.cursor == 0 and self.store.db.execute("SELECT 1 FROM record LIMIT 1").fetchone() is None
        return last == [account.server, account.username]

    def _paired_anew(self):
        """A sync that is running belongs to the pairing before: it stops writing (sync.SyncSuperseded)."""
        self.store.set_state("pairing", str(uuid.uuid4()))
        self.store.set_state("revoked", False)
        self.store.set_state("incompatible", None)

    def unpair(self):
        """Forgets the server; the local copy stays until the pairing with another server or user."""
        account = self.account
        if account is not None:
            self.vault.forget(account.device_id)
        with self.store.transaction():
            if account is not None:
                self.store.set_state("last_account", [account.server, account.username])
            self.store.set_state("account", None)
            self._paired_anew()
