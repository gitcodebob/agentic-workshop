"""Run with python3 -m unittest discover -s tests from the checkout."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/foreman-start/scripts"))
import foreman


class Cleanup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        repo = base / "repo"
        self.worker = base / "worker"
        repo.mkdir()
        self.enterContext(contextlib.chdir(repo))
        self.git("init", "--template=", "-b", "trunk")
        Path(".gitignore").write_text("cache/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-m", "base")
        self.git("worktree", "add", "-b", "feature", str(self.worker))
        self.git("-C", str(self.worker), "commit", "--allow-empty", "-m", "work")
        self.git("merge", "--no-ff", "feature", "-m", "merge")
        self.git("remote", "add", "origin", str(repo))
        self.todo = base / "TODO.md"
        self.todo.write_text("<!-- foreman\nown workspace: wks_owner (never archive)\n"
                             "default branch: trunk · max parallel: 2\ntracker: none\n-->\n"
                             "- [ ] AB-1 Work ← running: wks_worker / agent abc123 / profile\n")
        self.pr = dict(number=9, baseRefName="trunk", state="MERGED", headRefName="feature",
                       headRefOid=self.git("rev-parse", "feature"), mergeCommit=dict(oid=self.git("rev-parse", "HEAD")))
        self.spaces = [dict(workspaceId="wks_owner", cwd=str(repo)),
                       dict(workspaceId="wks_worker", cwd=str(self.worker), isolation="worktree")]
        self.agents = [dict(id="parent", workspaceId="wks_owner"),
                       dict(id="abc123", workspaceId="wks_worker", status="idle", cwd=str(self.worker),
                            labels={"paseo.parent-agent-id": "parent"})]
        self.calls = []
        self.denied = False
        real = foreman.run

        def run(cmd, **kwargs):
            if cmd[0] == "git":
                return real(cmd, **kwargs)
            if cmd[:3] == ["gh", "pr", "view"]:
                return 0, json.dumps(self.pr), ""
            if cmd[:3] == ["paseo", "workspace", "ls"]:
                return 0, json.dumps(self.spaces), ""
            if cmd[:3] == ["paseo", "agent", "ls"]:
                return 0, json.dumps(self.agents), ""
            self.assertEqual(cmd, ["paseo", "workspace", "archive", "wks_worker"])
            self.calls.append(cmd)
            if self.denied:
                return 1, "", "Paseo warning\nDo not discard"
            self.git("worktree", "remove", str(self.worker))
            return 0, "ok", ""
        self.enterContext(patch.object(foreman, "run", run))

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=t@example.org",
                                        "-c", "commit.gpgsign=false", *args], stderr=subprocess.PIPE, text=True).strip()

    def cli(self, *args):
        with patch.object(sys, "argv", ["foreman.py", *args]), contextlib.redirect_stdout(io.StringIO()) as buf:
            foreman.main()
        return buf.getvalue()

    def done(self, *extra):
        return self.cli("state", "done", str(self.todo), "AB-1", "--pr", "9", "--no-ticket", *extra)

    def test_immediate(self):
        (self.worker / "cache").mkdir()
        (self.worker / "cache/data").write_text("disposable")
        self.assertIn("ARCHIVED", self.done())
        self.assertFalse(self.worker.exists())
        self.assertNotIn(str(self.worker), self.git("worktree", "list"))
        self.assertIn("[x] AB-1 Work — PR #9", self.todo.read_text())
        self.cli("cleanup", str(self.todo))
        self.assertEqual(len(self.calls), 1)

    def test_denial_then_retry(self):
        self.denied = True
        self.assertIn("Paseo warning\nDo not discard", self.done())
        self.assertIn("[x]", self.todo.read_text())
        self.denied = False
        self.agents[1]["status"] = "running"
        self.cli("cleanup", str(self.todo))
        self.assertEqual(len(self.calls), 1)
        self.agents[1]["status"] = "idle"
        self.assertIn("ARCHIVED", self.cli("cleanup", str(self.todo)))
        self.assertNotIn("wks_worker", self.todo.read_text())

    def test_invalid_merge(self):
        for key, value in [("state", "OPEN"), ("baseRefName", "other"), ("mergeCommit", {"oid": "f"*40})]:
            with patch.dict(self.pr, {key: value}), self.assertRaises(SystemExit):
                self.done()
            self.assertIn("[ ]", self.todo.read_text())
            self.assertFalse(self.calls)

    def test_keep_worker(self):
        with contextlib.chdir(self.worker):
            self.cli("keep", "preserve notes")
        self.assertIn("KEPT", self.done())
        self.cli("cleanup", str(self.todo))
        self.assertFalse(self.calls)

    def test_keep_foreman(self):
        self.done("--keep")
        self.cli("cleanup", str(self.todo))
        self.assertFalse(self.calls)

    def test_wrong_workspace_or_work_remains(self):
        original = self.todo.read_text()
        for target, key, value in [
            (self.spaces[1], "cwd", str(Path.cwd())), (self.spaces[1], "isolation", "local"),
            (self.agents[1], "id", "other"), (self.agents[1], "status", "running"),
            (self.agents[1], "backgroundWork", {"count": 1}), (self.agents[1], "labels", {}),
            (self.pr, "headRefOid", "b"*40), (self.pr, "headRefName", "other"),
        ]:
            with self.subTest(key=key), patch.dict(target, {key: value}):
                self.todo.write_text(original)
                self.assertIn("KEPT", self.done())
                self.assertFalse(self.calls)
        for file in ("notes", ".gitignore"):
            self.todo.write_text(original)
            path = self.worker / file
            path.write_text("work")
            self.assertIn("KEPT", self.done())
            self.assertFalse(self.calls)
            path.unlink()

    def test_own_workspace(self):
        self.todo.write_text(self.todo.read_text().replace("wks_worker", "wks_owner"))
        self.done()
        self.assertFalse(self.calls)

    def test_shared_assignment(self):
        with self.todo.open("a") as f:
            f.write("- [ ] AB-2 More ← running: wks_worker / agent abc123 / profile\n")
        self.assertIn("KEPT", self.done())
        self.assertFalse(self.calls)
        self.assertNotIn("cleanup", self.todo.read_text())
        self.cli("state", "done", str(self.todo), "AB-2", "--pr", "9")
        self.assertEqual(len(self.calls), 1)

    def test_self_managed_item(self):
        self.cli("state", "unmark", str(self.todo), "AB-1")
        self.done()
        self.assertIn("[x]", self.todo.read_text())
        self.assertNotIn("cleanup", self.todo.read_text())
        self.assertFalse(self.calls)

    def test_retry_rechecks_merge_and_local_changes_without_moving_ticket(self):
        (self.worker / "notes").write_text("local")
        with patch.object(foreman, "move_item_ticket") as move:
            self.done()
            (self.worker / "notes").unlink()
            self.pr["state"] = "OPEN"
            self.assertIn("KEPT", self.cli("cleanup", str(self.todo)))
            self.assertFalse(self.calls)
            self.pr["state"] = "MERGED"
            self.assertIn("ARCHIVED", self.cli("cleanup", str(self.todo)))
            move.assert_called_once()

    def test_locked_worktree(self):
        self.git("worktree", "lock", str(self.worker))
        self.assertIn("KEPT", self.done())
        self.assertFalse(self.calls)

    def test_last_item_controls_shared_workspace(self):
        with self.todo.open("a") as f:
            f.write("- [ ] AB-2 More ← running: wks_worker / agent abc123 / profile\n")
        self.done()
        self.cli("state", "done", str(self.todo), "AB-2", "--pr", "9", "--keep")
        self.cli("cleanup", str(self.todo))
        self.assertFalse(self.calls)
