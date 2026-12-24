# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
"""
The device token, out of the database: in the system's secret store
(Secret Service — KWallet, GNOME Keyring — on Linux, Credential Manager
on Windows) through `keyring`; without one, a file readable only by the
user, and the settings say so. A store that waits for the user (a prompt
to unlock it that nobody answers) is waited for WAIT_S only.
"""

import logging
import os
import threading
from pathlib import Path

log = logging.getLogger(__name__)

SERVICE = "ActivityTrack"
# the name before the library (0.9.3-alfa1 … 0.9.4-beta1): read, then moved
OLD_SERVICE = "ActivityTrack Desktop"


# how long an answer of the secret store is waited for: the sync, or the window, would hang for ever
WAIT_S = 30


class _Call(threading.Thread):
    """A call to the secret store in a thread of its own, which may outlive the wait for it."""

    def __init__(self, f, *args):
        super().__init__(daemon=True)
        self.f, self.args = f, args
        self.value = self.error = None
        self.start()

    def run(self):
        try:
            self.value = self.f(*self.args)
        except Exception as e:
            self.error = e

    def answer(self):
        self.join(WAIT_S)
        if self.is_alive():
            raise TimeoutError("no answer (a prompt to unlock it?)")
        if self.error is not None:
            raise self.error
        return self.value


def _keyring():
    try:
        import keyring
        from keyring.backends import fail
    except ImportError:
        return None
    try:
        backend = keyring.get_keyring()
    except Exception:
        return None
    # the "fail" and "null" backends store nothing
    if isinstance(backend, fail.Keyring) or getattr(backend, "priority", 1) <= 0:
        return None
    return keyring


class Vault:
    def __init__(self, folder, use_keyring=True):
        self.file = Path(folder) / "token"
        self.keyring = _keyring() if use_keyring else None
        # the reads not answered yet, by device: the next get() waits for the same one, not for another prompt
        self._reads = {}

    @property
    def secure(self):
        """The token is in the system's secret store, not in a file."""
        # a file left by a put() the secret store refused
        return self.keyring is not None and not self.file.exists()

    def get(self, device_id):
        if self.keyring is not None:
            try:
                read = self._reads.get(device_id) or self._reads.setdefault(device_id, _Call(self._read, device_id))
                try:
                    token = read.answer()
                finally:
                    if not read.is_alive():
                        self._reads.pop(device_id, None)
                if token:
                    return token
            except Exception as e:
                # a secret store that fails now (locked, D-Bus gone): the file is tried, nothing changes
                log.warning("keyring: cannot read the token: %s", e)
        try:
            name, _, token = self.file.read_text(encoding="utf-8").partition("\n")
        except OSError:
            return None
        return token.strip() if name == device_id else None

    def _read(self, device_id):
        token = self.keyring.get_password(SERVICE, device_id)
        if token:
            return token
        token = self.keyring.get_password(OLD_SERVICE, device_id)
        if token:
            # stored by the desktop before the library: under the shared name from now on
            self.keyring.set_password(SERVICE, device_id, token)
            self.keyring.delete_password(OLD_SERVICE, device_id)
        return token

    def put(self, device_id, token):
        if self.keyring is not None:
            try:
                _Call(self.keyring.set_password, SERVICE, device_id, token).answer()
                self.file.unlink(missing_ok=True)
                return
            except Exception as e:
                # this token goes to the file; the next put() tries the secret store again
                log.warning("keyring: cannot store the token, kept in a file: %s", e)
        self.file.parent.mkdir(parents=True, exist_ok=True)
        # not through a link put in its place
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.file, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"{device_id}\n{token}\n")

    def forget(self, device_id):
        if self.keyring is not None:
            try:
                _Call(self.keyring.delete_password, SERVICE, device_id).answer()
            except Exception as e:
                # nothing stored there is no news
                errors = getattr(self.keyring, "errors", None)
                if errors is None or not isinstance(e, errors.PasswordDeleteError):
                    log.warning("keyring: cannot delete the token: %s", e)
        self.file.unlink(missing_ok=True)
