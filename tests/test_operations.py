"""Host-side tests. No connection to a database, storage service or provider."""

import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from tools import monitor, recovery


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(recovery, "ROOT", root))
        self.name = "20261222T000000Z-01234567"
        path = root / self.name
        path.mkdir(mode=0o700)
        self.file = path / "fixture"
        self.file.write_bytes(Path(__file__).read_bytes())
        self.file.chmod(0o600)
        self.index = path / "manifest.json"
        self.index.write_text(json.dumps({"files": recovery.inventory(path)}))
        self.index.chmod(0o600)
        self.sha = recovery.digest(self.index)
        self.assertEqual(recovery.verify(self.name, self.sha)[0], path)
        self.container = stack.enter_context(patch.object(recovery, "isolated"))

    def reject(self):
        with self.assertRaises((ValueError, FileNotFoundError)):
            recovery.rehearse(self.name, self.sha)
        self.container.assert_not_called()

    def test_file_modified_or_missing(self):
        self.file.write_bytes(b"")
        self.reject()
        self.file.unlink()
        self.reject()

    def test_manifest_changed(self):
        self.index.write_text("{}")
        self.reject()

    def test_reject_path_escape(self):
        self.name = "../" + self.name
        self.reject()

    def test_extra_file_or_symbolic_link(self):
        extra = self.file.with_name("extra")
        extra.touch(mode=0o600)
        self.reject()
        extra.unlink()
        extra.symlink_to(self.file)
        self.reject()

    def test_reject_public_read_permissions(self):
        self.file.chmod(0o644)
        self.reject()


class MonitorTest(unittest.TestCase):
    def test_unstructured_lines_are_not_exposed_or_counted(self):
        summary = monitor.requests("private\ngeo_request {\ngeo_request {}\n")
        self.assertEqual(summary["requests"], 0)
        self.assertIsNone(summary["p95_headers_ms"])
        self.assertNotIn("private", str(summary))
