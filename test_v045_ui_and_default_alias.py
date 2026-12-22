"""Unit tests for v0.4.5: default bucket alias persistence & unclaimed connection resolution."""

from __future__ import annotations

import unittest
from unittest import mock

import server


class TestDefaultBucketAliasResolution(unittest.TestCase):
    def test_rotating_gemini_session_matches_default_bucket_alias(self) -> None:
        aliases = {"default:gemini": {"account": "deancyla", "task": ""}}
        rec = server.ClientSessionInfo(
            client_id="sess:new_session_abc123",
            label="Session new_sess (74.125.2.*)",
            is_named=False,
            ip_group="74.125.2.*",
            last_ip="74.125.2.99",
            user_agent="Google",
            client_info="Gemini",
            is_local=False,
        )
        with mock.patch.object(server, "_load_client_aliases", return_value=aliases):
            acc, task, assigned = server._effective_account_for(rec)
        self.assertTrue(assigned)
        self.assertEqual(acc, "deancyla")
        self.assertEqual(task, "")

    def test_exact_client_alias_overrides_default_bucket(self) -> None:
        aliases = {
            "default:gemini": {"account": "deancyla", "task": ""},
            "sess:special_1": {"account": "work_acc", "task": "review"},
        }
        rec = server.ClientSessionInfo(
            client_id="sess:special_1",
            label="Session special (74.125.2.*)",
            is_named=False,
            ip_group="74.125.2.*",
            last_ip="74.125.2.10",
            user_agent="Google",
            client_info="Gemini",
            is_local=False,
        )
        with mock.patch.object(server, "_load_client_aliases", return_value=aliases):
            acc, task, assigned = server._effective_account_for(rec)
        self.assertTrue(assigned)
        self.assertEqual(acc, "work_acc")
        self.assertEqual(task, "review")

    def test_localhost_client_does_not_inherit_remote_default_bucket(self) -> None:
        aliases = {"default:gemini": {"account": "deancyla", "task": ""}}
        rec = server.ClientSessionInfo(
            client_id="net:localhost",
            label="MCP (localhost)",
            is_named=False,
            ip_group="localhost",
            last_ip="127.0.0.1",
            user_agent="",
            client_info="",
            is_local=True,
        )
        with mock.patch.object(server, "_load_client_aliases", return_value=aliases):
            acc, task, assigned = server._effective_account_for(rec)
        self.assertFalse(assigned)
        self.assertEqual(acc, "")


if __name__ == "__main__":
    unittest.main()
