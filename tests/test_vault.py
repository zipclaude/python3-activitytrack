# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from activitytrack import vault
from activitytrack.vault import Vault


class VaultFileTest(unittest.TestCase):
    """Without a secret store: a file only the user reads."""

    def test_a_token_in_a_private_file(self):
        with tempfile.TemporaryDirectory() as d:
            v = Vault(Path(d) / "sub", use_keyring=False)
            self.assertFalse(v.secure)
            self.assertIsNone(v.get("dev1"))
            v.put("dev1", "secret-token")
            self.assertEqual(v.get("dev1"), "secret-token")
            self.assertIsNone(v.get("dev2"))
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(v.file.stat().st_mode), 0o600)
            v.forget("dev1")
            self.assertIsNone(v.get("dev1"))

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "POSIX")
    def test_not_written_through_a_link(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "elsewhere"
            target.write_text("keep")
            v = Vault(Path(d) / "sub", use_keyring=False)
            v.file.parent.mkdir()
            v.file.symlink_to(target)
            with self.assertRaises(OSError):
                v.put("dev1", "secret-token")
            self.assertEqual(target.read_text(), "keep")


class KeyringTest(unittest.TestCase):
    """A secret store that asks to be unlocked, and nobody answers (activitytrack/activitytrack#199, D3)."""

    def test_an_answer_that_does_not_come_is_not_waited_for_ever(self):
        unlocked = threading.Event()
        asked = []

        class Keyring:
            def get_password(self, _service, device_id):
                asked.append(device_id)
                unlocked.wait(30)
                return "tok"
        with tempfile.TemporaryDirectory() as d, mock.patch.object(vault, "WAIT_S", 0.05):
            v = Vault(d, use_keyring=False)
            v.keyring = Keyring()
            with self.assertLogs("activitytrack.vault", "WARNING"):
                self.assertIsNone(v.get("dev1"))
                self.assertIsNone(v.get("dev1"))
            # one prompt, however many times it is asked
            self.assertEqual(asked, ["dev1"])
            read = v._reads["dev1"]
            unlocked.set()
            read.join(30)
            self.assertEqual(v.get("dev1"), "tok")
