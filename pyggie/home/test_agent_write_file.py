"""Regression tests for Agent Mode file-writing argument validation."""
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import shutil

from django.test import SimpleTestCase

from . import agent


class AgentWriteFileTests(SimpleTestCase):
    def setUp(self):
        self.workspace = Path("/tmp/clankr-agent-write-file-test")
        self.run = SimpleNamespace(chat_id=987654321)

    def test_missing_path_returns_actionable_error_instead_of_keyerror(self):
        with mock.patch.object(agent, "workspace", return_value=self.workspace):
            result = agent.execute("write_file", {"content": "hello"}, self.run)
        self.assertIn("missing a valid 'path'", result)

    def test_missing_content_returns_actionable_error(self):
        with mock.patch.object(agent, "workspace", return_value=self.workspace):
            result = agent.execute("write_file", {"path": "notes.txt"}, self.run)
        self.assertIn("missing valid text 'content'", result)

    def test_empty_and_non_string_paths_are_rejected(self):
        with mock.patch.object(agent, "workspace", return_value=self.workspace):
            for path in ("", "   ", None, 42):
                with self.subTest(path=path):
                    result = agent.execute("write_file", {"path": path, "content": "x"}, self.run)
                    self.assertIn("missing a valid 'path'", result)

    def test_relative_path_writes_nested_file(self):
        with mock.patch.object(agent, "workspace", return_value=self.workspace):
            try:
                result = agent.execute("write_file", {
                    "path": "reports/summary.md", "content": "# Done"
                }, self.run)
                self.assertEqual(result, "wrote reports/summary.md (6 chars)")
                self.assertEqual((self.workspace / "reports" / "summary.md").read_text(), "# Done")
            finally:
                shutil.rmtree(self.workspace, ignore_errors=True)

    def test_path_escape_is_rejected(self):
        with mock.patch.object(agent, "workspace", return_value=self.workspace):
            result = agent.execute("write_file", {"path": "../outside.txt", "content": "x"}, self.run)
        self.assertIn("path escapes workspace", result)
