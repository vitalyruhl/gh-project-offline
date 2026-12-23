# SPDX-License-Identifier: GPL-3.0-only

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from gh_project_offline import view

URL = "https://github.com/users/example/projects/3/views/2"
BASE = "users/example/projectsV2/3"
REPO = "example/sample"


def draft(key, seq, effort):
    return {
        "id": key, "content_type": "DraftIssue",
        "content": {"title": f"Plan {key}", "body": "Caf\u00e9 draft token=hidden"},
        "fields": [
            {"id": 1, "value": seq},
            {"id": 2, "value": {"name": {"raw": effort}}},
            {"id": 3, "value": {"name": "High"}},
            {"id": 4, "value": {"name": "Ready"}},
        ],
    }


class ViewTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = Path(tmp).resolve() / "private"
        self.items = [draft(1, "10", "XS"), draft(2, 2, "S"), draft(3, None, "M")]
        self.calls = []
        self.enterContext(patch.object(view.shutil, "which", return_value="gh"))
        self.run_gh = self.enterContext(patch.object(view.subprocess, "run", self.fake))

    def fake(self, argv, **kwargs):
        self.assertEqual(argv[:6], ["gh", "api", "--hostname", "github.com", "--method", "GET"])
        self.assertNotIn("GH_DEBUG", kwargs["env"])
        path = argv[6]
        self.calls.append(path)
        fields = [{"id": i, "name": name.title()} for i, name in enumerate(("Sequence", "Effort", "Priority", "Status"), 1)]
        if path == BASE:
            result = {"node_id": "project", "number": 3, "owner": {"login": "Example"}}
        elif path == f"{BASE}/fields?per_page=100":
            result = [fields[:2], fields[2:]]
        elif path == f"{BASE}/views/2/items?per_page=100&fields=1,2,3,4":
            result = [{"items": self.items[:1]}, {"items": self.items[1:]}]
        elif path == "repos/example/sample/issues/7":
            result = {"number": 7, "title": "Linked", "body": "Linked discussion",
                      "repository_url": "https://api.github.com/repos/example/sample", "comments": 2}
        elif path == "repos/example/sample/issues/7/comments?per_page=100":
            result = [[{"id": 20, "body": "Review"}], [{"id": 21, "body": "Final comment"}]]
        else:
            self.fail(path)
        self.assertEqual(argv[7:], ["--paginate", "--slurp"] if isinstance(result, list) else [])
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(result).encode())

    def cli(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["view", "--cache", str(self.folder), *args]):
            with redirect_stdout(output):
                view.main()
        return json.loads(output.getvalue())

    def refresh(self):
        return self.cli("refresh", URL, "--project-id", "project", "--repo", REPO)

    def test_numeric_order_and_compact_offline_filters(self):
        self.assertEqual(self.refresh()["added"], 3)
        self.calls.clear()
        before = (self.folder / "view.sqlite3").read_bytes()
        result = self.cli("find", "--effort", "XS,S", "--priority", "High", "--status", "ready",
                          "--text", "CAF\u00c9")
        self.assertEqual([x["id"] for x in result["items"]], ["2", "1"])
        self.assertNotIn("body", result["items"][0])
        self.assertFalse(result["stale"])
        card = self.cli("find", "--sequence", "2", "--excerpt")["items"][0]
        self.assertIn("[redacted]", card["excerpt"])
        self.assertNotIn(b"hidden", before)
        self.assertEqual(self.cli("find", "--text", "plan 3")["matches"], 1)
        self.assertEqual(self.cli("find", "--item", "2")["matches"], 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(before, (self.folder / "view.sqlite3").read_bytes())

    def test_linked_bodies_and_conversation_comments(self):
        for kind in ("Issue", "PullRequest"):
            self.items = [{"id": 5, "content_type": kind,
                           "content": {"repository": {"full_name": REPO}, "number": 7}}]
            self.refresh()
            self.assertEqual(self.cli("find", "--text", "discussion")["matches"], 1)
            row = self.cli("find", "--text", "final", "--excerpt")["items"][0]
            self.assertEqual((row["source"], row["type"], row["excerpt"]),
                             ("example/sample#7", kind, "Final comment"))

    def test_stale_and_removed_cards(self):
        with patch.object(view.db, "utc_now", return_value="2020-01-01T00:00:00+00:00"):
            self.refresh()
        self.assertTrue(self.cli("find")["stale"])
        self.items.pop()
        self.items[0]["content"]["title"] = "New"
        report = self.refresh()
        self.assertEqual((report["changed"], report["removed"]), (1, 1))
        self.assertEqual(self.cli("find", "--item", "3")["matches"], 0)
        self.items.clear()
        self.refresh()
        self.assertEqual(self.cli("find")["matches"], 0)

    def test_failure_retains_complete_snapshot(self):
        self.refresh()
        self.items.append(self.items[0])
        with self.assertRaises(ValueError):
            view.refresh(self.folder, URL, "project", [REPO])
        self.items.pop()
        with patch.object(view.db, "set_cache_meta", side_effect=sqlite3.Error):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.refresh()
        self.assertEqual(self.cli("find")["matches"], 3)

    def test_identity_and_boundaries(self):
        with self.assertRaises(ValueError):
            view.refresh(self.folder, URL, "other", [REPO])
        self.assertEqual(self.calls, [BASE])
        self.refresh()
        with self.assertRaises(ValueError):
            view.refresh(self.folder, URL, "project", ["another/scope"])
        self.items = [{"id": 4, "content_type": "Issue",
                       "content": {"repository": {"full_name": "other/repo"}, "number": 1}}]
        with self.assertRaises(ValueError):
            view.refresh(self.folder, URL, "project", [REPO])
        self.assertEqual(self.cli("find")["matches"], 3)

    def test_no_implicit_creation_or_refresh(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.cli("find")
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.calls, [])
        self.folder.mkdir()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.refresh()
        self.assertFalse(list(self.folder.iterdir()))
