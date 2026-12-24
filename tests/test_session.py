# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Flavio Visentin <flavio-activitytrack@infraconsulting.it>
import sqlite3
import tempfile
import unittest
from unittest import mock

from activitytrack import session as session_module
from activitytrack.pairing import Account, PairLink
from activitytrack.session import Session
from activitytrack.sync import Runner, SyncRevoked, no_token

from .fake_server import FakeServer


def account(server="https://at.example.com", username="anna", device="d1"):
    return Account(server=server, pin=None, device_id=device, username=username, name="Anna", profile="user", org="X")


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.s = Session(self.dir.name, use_keyring=False)

    def tearDown(self):
        self.s.store.close()
        self.dir.cleanup()

    def paired(self, acc, token="tok"):
        with mock.patch.object(session_module, "pair", return_value=(acc, token)):
            return self.s.pair(PairLink(acc.server, "code", None))

    def test_pairing_keeps_account_and_token(self):
        self.assertIsNone(self.s.http())
        self.paired(account())
        self.assertEqual(self.s.account.username, "anna")
        self.assertEqual(self.s.http().token, "tok")
        self.assertEqual(self.s.http().base, "/api/v1/")

    def test_pairing_again_with_the_same_user_keeps_the_copy(self):
        self.paired(account())
        self.s.store.write("todo", "t1", {"title": "x"}, now_ms=1)
        self.s.store.set_state("revoked", True)
        self.paired(account(device="d2"), token="tok2")
        self.assertIsNotNone(self.s.store.get("todo", "t1"))
        self.assertFalse(self.s.store.get_state("revoked"))
        self.assertEqual(self.s.http().token, "tok2")
        self.assertIsNone(self.s.vault.get("d1"))

    def test_another_server_or_user_starts_empty(self):
        self.paired(account())
        self.s.store.write("todo", "t1", {"title": "x"}, now_ms=1)
        self.paired(account(username="bruno", device="d2"))
        self.assertIsNone(self.s.store.get("todo", "t1"))

    def test_unpairing_forgets_the_server_not_the_data(self):
        self.paired(account())
        self.s.store.write("todo", "t1", {"title": "x"}, now_ms=1)
        self.s.unpair()
        self.assertIsNone(self.s.account)
        self.assertIsNone(self.s.http())
        self.assertIsNone(self.s.vault.get("d1"))
        self.assertIsNotNone(self.s.store.get("todo", "t1"))

    # activitytrack/activitytrack#199, D4: what was not pushed yet survives an unpair

    def test_unpaired_and_paired_again_with_the_same_user_keeps_the_copy(self):
        self.paired(account())
        self.s.store.write("todo", "t1", {"title": "x"}, now_ms=1)
        self.s.unpair()
        self.paired(account(device="d2"))
        self.assertTrue(self.s.store.has_pending())
        self.s.unpair()
        self.paired(account(username="bruno", device="d3"))
        self.assertIsNone(self.s.store.get("todo", "t1"))
        self.assertFalse(self.s.store.has_pending())

    def test_what_was_typed_before_the_first_pairing_stays(self):
        self.s.store.write("todo", "t1", {"title": "x"}, now_ms=1)
        self.paired(account())
        self.assertTrue(self.s.store.has_pending())

    def test_a_copy_of_an_unknown_server_does_not_mix(self):
        # unpaired by a version that did not note whose copy it was
        self.s.store.pulled({"type": "todo", "uid": "t1", "rev": 3, "fields": {"title": "x"}})
        self.paired(account())
        self.assertIsNone(self.s.store.get("todo", "t1"))


class RunTest(SessionTest):
    """The sync of a session: D3 and D12."""

    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        self.runner = Runner(self.s)

    def test_a_token_that_cannot_be_read_is_said(self):
        self.assertEqual(self.runner.run(), ("unpaired", ""))
        self.paired(account())
        self.s.vault.forget("d1")
        state, detail = self.runner.run()
        self.assertEqual((state, detail), ("failed", no_token()))
        self.assertEqual(self.runner.refresh_update(), no_token())

    def test_nothing_escapes(self):
        self.paired(account())
        for error in (sqlite3.OperationalError("disk full"), SyncRevoked()):
            with self.subTest(error=error), mock.patch.object(self.s, "http", side_effect=error), \
                    self.assertLogs("activitytrack.sync", "ERROR"):
                state, detail = self.runner.run()
                self.assertEqual(state, "failed")
                self.assertIn(type(error).__name__, detail)

    def test_paired_with_another_user_while_a_sync_runs(self):
        self.paired(account())
        other = FakeServer()
        self.server.put("tag", "anna", {"name": "di Anna"})
        other.put("tag", "bruno", {"name": "di Bruno"})
        test = self

        class Http:
            """The server of who is paired when it is made; the first pull finds the PC paired anew."""
            def __init__(self):
                self.server = other if test.s.account.username == "bruno" else test.server

            def send(self, method, path, body=None):
                reply = self.server.send(method, path, body)
                if self.server is test.server and path.startswith("sync/pull"):
                    test.paired(account(username="bruno", device="d2"))
                    test.s.store.write("tag", "mine", {"name": "scritta ora"}, 1)
                return reply
        with mock.patch.object(self.s, "http", side_effect=Http):
            self.assertEqual(self.runner.run(), ("ok", ""))
        self.assertEqual(sorted(r["name"] for r in self.s.store.all("tag")), ["di Bruno", "scritta ora"])
        self.assertEqual(self.s.store.cursor, other.rev)
        self.assertNotIn(("tag", "mine"), self.server.records)
        self.assertIn(("tag", "mine"), other.records)

    def test_unpaired_while_a_sync_runs(self):
        self.paired(account())
        self.server.put("tag", "anna", {"name": "di Anna"})
        test = self

        class Http:
            def send(self, method, path, body=None):
                test.s.unpair()
                return test.server.send(method, path, body)
        with mock.patch.object(self.s, "http", side_effect=[Http(), None]):
            self.assertEqual(self.runner.run(), ("unpaired", ""))
        self.assertEqual(self.s.store.all("tag"), [])
