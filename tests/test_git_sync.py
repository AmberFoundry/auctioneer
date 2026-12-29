"""Unit and E2E git tests for the standalone `GIT` component (`tools/git_sync.py`)."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import git_sync  # noqa: E402


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=check,
    )


def _run_git_sync(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = git_sync.main(argv)
    return rc, json.loads(buf.getvalue())


class TestGitSync(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="auctioneer-gitsync-"))
        self.origin = self.root / "origin.git"
        self.work = self.root / "work"
        self.other = self.root / "other"
        self.scratch = self.root / "scratch"
        for d in (self.origin, self.work, self.other, self.scratch):
            d.mkdir(parents=True, exist_ok=True)

        _git(self.origin, "init", "--bare", "-b", "main")
        _git(self.work, "init", "-b", "main")
        _git(self.work, "config", "user.name", "Worker Bot")
        _git(self.work, "config", "user.email", "worker@example.com")
        _git(self.work, "remote", "add", "origin", str(self.origin))

        (self.work / "registry" / "lots" / "audi-q5-2021-2024").mkdir(parents=True, exist_ok=True)
        (self.work / "BOARD.md").write_text("# Board v1\n", encoding="utf-8", newline="\n")
        (self.work / "shared.txt").write_text("line1\n", encoding="utf-8", newline="\n")
        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "0-10000001.md").write_text("lot1 v1\n", encoding="utf-8", newline="\n")
        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "0-20000002.md").write_text("lot2 v1\n", encoding="utf-8", newline="\n")

        _git(self.work, "add", ".")
        _git(self.work, "commit", "-m", "Initial seed")
        _git(self.work, "push", "-u", "origin", "main")

        _git(self.other, "clone", str(self.origin), ".")
        _git(self.other, "config", "user.name", "Other Actor")
        _git(self.other, "config", "user.email", "other@example.com")

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_status_reports_branch_cleanliness_staged_and_ahead_behind(self) -> None:
        rc, out = _run_git_sync(["status", "--repo-root", str(self.work)])
        self.assertEqual(rc, git_sync.EXIT_OK)
        self.assertEqual(out["branch"], "main")
        self.assertTrue(out["clean"])
        self.assertEqual(out["dirty_files"], [])
        self.assertEqual(out["staged_files"], [])
        self.assertEqual(out["ahead"], 0)
        self.assertEqual(out["behind"], 0)
        self.assertTrue(out["head_sha"])

        # Advance origin via other clone and dirty work
        (self.other / "BOARD.md").write_text("# Board v2\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "BOARD.md")
        _git(self.other, "commit", "-m", "Remote update")
        _git(self.other, "push", "origin", "main")
        _git(self.work, "fetch", "origin")

        (self.work / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        (self.work / "shared.txt").write_text("staged change\n", encoding="utf-8")
        _git(self.work, "add", "shared.txt")

        rc2, out2 = _run_git_sync(["--repo-root", str(self.work), "status"])
        self.assertEqual(rc2, git_sync.EXIT_OK)
        self.assertFalse(out2["clean"])
        self.assertEqual(out2["dirty_files"], ["shared.txt", "untracked.txt"])
        self.assertEqual(out2["staged_files"], ["shared.txt"])
        self.assertEqual(out2["behind"], 1)

    def test_sync_clean_tree_fast_forward_rebase_and_branch_switch(self) -> None:
        # 1) Remote pushes a commit; work is on a stray branch `lot/stray` -> sync switches to main & fast-forwards!
        _git(self.work, "checkout", "-b", "lot/stray")
        (self.other / "remote_only.txt").write_text("from remote\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "remote_only.txt")
        _git(self.other, "commit", "-m", "Remote commit 1")
        _git(self.other, "push", "origin", "main")

        rc, out = _run_git_sync(["sync", "--repo-root", str(self.work)])
        self.assertEqual(rc, git_sync.EXIT_OK, out)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["branch"], "main")
        self.assertTrue(out["rebased"])
        self.assertEqual(out["behind_before"], 1)
        self.assertTrue((self.work / "remote_only.txt").is_file())

        # 2) Non-conflicting local commit + remote commit -> rebase cleanly
        (self.work / "local_only.txt").write_text("local\n", encoding="utf-8", newline="\n")
        _git(self.work, "add", "local_only.txt")
        _git(self.work, "commit", "-m", "Local commit")

        (self.other / "remote_only2.txt").write_text("remote 2\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "remote_only2.txt")
        _git(self.other, "commit", "-m", "Remote commit 2")
        _git(self.other, "push", "origin", "main")

        rc2, out2 = _run_git_sync(["sync", "--repo-root", str(self.work)])
        self.assertEqual(rc2, git_sync.EXIT_OK, out2)
        self.assertTrue(out2["rebased"])
        self.assertEqual(out2["behind_before"], 1)
        self.assertTrue((self.work / "local_only.txt").is_file())
        self.assertTrue((self.work / "remote_only2.txt").is_file())

        # 3) Non-main branch flag rejected with EXIT_ERROR (1)
        rc_bad, out_bad = _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "lot/123"])
        self.assertEqual(rc_bad, git_sync.EXIT_ERROR)
        self.assertEqual(out_bad["status"], "error")

    def test_sync_dirty_tree_returns_exit_dirty_without_autostash(self) -> None:
        (self.other / "BOARD.md").write_text("# Board remote\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "BOARD.md")
        _git(self.other, "commit", "-m", "Remote update")
        _git(self.other, "push", "origin", "main")

        head_before = _git(self.work, "rev-parse", "HEAD").stdout.strip()
        (self.work / "shared.txt").write_text("dirty local edit\n", encoding="utf-8", newline="\n")

        rc, out = _run_git_sync(["sync", "--repo-root", str(self.work)])
        self.assertEqual(rc, git_sync.EXIT_DIRTY)
        self.assertEqual(out["status"], "dirty")
        self.assertEqual(out["dirty_files"], ["shared.txt"])
        # Verify HEAD did not move, stash list is empty, and dirty file untouched
        self.assertEqual(_git(self.work, "rev-parse", "HEAD").stdout.strip(), head_before)
        self.assertEqual(_git(self.work, "stash", "list").stdout.strip(), "")
        self.assertEqual((self.work / "shared.txt").read_text(encoding="utf-8"), "dirty local edit\n")

    def test_sync_merge_conflict_aborts_cleanly_and_leaves_no_rebase_merge(self) -> None:
        # Both sides modify shared.txt differently
        (self.work / "shared.txt").write_text("local conflicting content\n", encoding="utf-8", newline="\n")
        _git(self.work, "add", "shared.txt")
        _git(self.work, "commit", "-m", "Local conflicting change")

        (self.other / "shared.txt").write_text("remote conflicting content\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "shared.txt")
        _git(self.other, "commit", "-m", "Remote conflicting change")
        _git(self.other, "push", "origin", "main")

        rc, out = _run_git_sync(["sync", "--repo-root", str(self.work)])
        self.assertEqual(rc, git_sync.EXIT_CONFLICT)
        self.assertEqual(out["status"], "conflict")
        self.assertTrue(out["aborted"])
        self.assertFalse((self.work / ".git" / "rebase-merge").exists())
        self.assertFalse((self.work / ".git" / "rebase-apply").exists())
        self.assertEqual(_git(self.work, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual((self.work / "shared.txt").read_text(encoding="utf-8"), "local conflicting content\n")

    def test_publish_targeted_add_excludes_unrelated_dirty_registry_file(self) -> None:
        target_lot = "registry/lots/audi-q5-2021-2024/0-10000001.md"
        unrelated_lot = "registry/lots/audi-q5-2021-2024/0-20000002.md"

        (self.work / target_lot).write_text("lot1 v2\n", encoding="utf-8", newline="\n")
        (self.work / "BOARD.md").write_text("# Board v2\n", encoding="utf-8", newline="\n")
        # Unrelated dirty files in registry/ (one modified tracked, one untracked)
        (self.work / unrelated_lot).write_text("lot2 UNRELATED DIRTY\n", encoding="utf-8", newline="\n")
        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "untracked.md").write_text("scratch\n", encoding="utf-8", newline="\n")

        rep_path = self.scratch / "pub_report.json"
        rep_path.write_text(json.dumps({
            "modified_files": [target_lot, "BOARD.md"],
            "commit_subject": "Snapshot audi-q5 2026-12-28T10:00Z: 1 lots",
            "commit_body": "All: 1 -> passed: 1",
        }), encoding="utf-8")

        rc, out = _run_git_sync([
            "publish",
            "--repo-root", str(self.work),
            "--from-report", str(rep_path),
        ])
        self.assertEqual(rc, git_sync.EXIT_OK, out)
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["committed"])
        self.assertTrue(out["pushed"])
        self.assertEqual(out["retries"], 0)
        self.assertEqual(out["staged_files"], sorted([target_lot, "BOARD.md"]))

        # Verify committed files in HEAD contain ONLY target_lot and BOARD.md (NEVER unrelated_lot / untracked.md!)
        committed_files = sorted(_git(self.work, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").stdout.splitlines())
        self.assertEqual(committed_files, sorted([target_lot, "BOARD.md"]))
        self.assertNotIn(unrelated_lot, committed_files)

        # Verify unrelated dirty files remain untouched in working tree
        dirty_after = _git(self.work, "status", "--porcelain").stdout
        self.assertIn(unrelated_lot, dirty_after)
        self.assertIn("untracked.md", dirty_after)

        # Also test --files + --no-push + empty no-op commit
        (self.work / "shared.txt").write_text("line2\n", encoding="utf-8", newline="\n")
        rc2, out2 = _run_git_sync([
            "publish",
            "--repo-root", str(self.work),
            "--files", "shared.txt",
            "--message", "Direct file update",
            "--no-push",
        ])
        self.assertEqual(rc2, git_sync.EXIT_OK, out2)
        self.assertTrue(out2["committed"])
        self.assertFalse(out2["pushed"])
        self.assertEqual(out2["staged_files"], ["shared.txt"])

        # Re-publishing unchanged file is a clean no-op
        rc3, out3 = _run_git_sync([
            "publish",
            "--repo-root", str(self.work),
            "--files", "shared.txt",
            "--message", "No-op",
            "--no-push",
        ])
        self.assertEqual(rc3, git_sync.EXIT_OK, out3)
        self.assertFalse(out3["committed"])
        self.assertFalse(out3["pushed"])
        self.assertEqual(out3["staged_files"], [])

    def test_publish_rejects_extra_staged_directory_traversal_and_non_main_branch(self) -> None:
        # 1) Pre-existing unrelated staged file in git index -> EXIT_ERROR (1)
        (self.work / "shared.txt").write_text("pre-staged unrelated\n", encoding="utf-8")
        _git(self.work, "add", "shared.txt")
        (self.work / "BOARD.md").write_text("# Board edit\n", encoding="utf-8")

        rc_idx, out_idx = _run_git_sync([
            "publish", "--repo-root", str(self.work),
            "--files", "BOARD.md", "--message", "Should fail", "--no-push",
        ])
        self.assertEqual(rc_idx, git_sync.EXIT_ERROR)
        self.assertEqual(out_idx["extra_staged_files"], ["shared.txt"])
        _git(self.work, "reset", "-q", "HEAD", "--", "shared.txt")
        _git(self.work, "checkout", "--", "shared.txt")

        # 2) Broad directory, dot, traversal, wildcard, absolute path -> EXIT_ERROR (1)
        for bad_path in ("registry/", "registry", ".", "./", "../outside.txt", "registry/*", "/abs/file.md"):
            with self.subTest(bad_path=bad_path):
                rc_p, out_p = _run_git_sync([
                    "publish", "--repo-root", str(self.work),
                    "--files", bad_path, "--message", "Bad path", "--no-push",
                ])
                self.assertEqual(rc_p, git_sync.EXIT_ERROR)
                self.assertEqual(out_p["status"], "error")

        # 3) Missing commit subject on real diff -> EXIT_ERROR (1) and leaves git index clean!
        rc_msg, out_msg = _run_git_sync([
            "publish", "--repo-root", str(self.work),
            "--files", "BOARD.md", "--no-push",
        ])
        self.assertEqual(rc_msg, git_sync.EXIT_ERROR)
        self.assertEqual(_git(self.work, "diff", "--cached", "--name-only").stdout.strip(), "")

        # 4) Non-main branch -> EXIT_ERROR (1)
        _git(self.work, "checkout", "-b", "lot/forbidden")
        rc_br, out_br = _run_git_sync([
            "publish", "--repo-root", str(self.work),
            "--files", "BOARD.md", "--message", "Forbidden branch", "--no-push",
        ])
        self.assertEqual(rc_br, git_sync.EXIT_ERROR)
        self.assertIn("main", out_br["reason"])

    def test_publish_concurrent_push_non_conflicting_retries_and_succeeds(self) -> None:
        # Other clone pushes a non-overlapping file concurrently to origin/main
        (self.other / "registry" / "lots" / "audi-q5-2021-2024" / "0-20000002.md").write_text(
            "lot2 owner decision\n", encoding="utf-8", newline="\n"
        )
        _git(self.other, "add", "registry/lots/audi-q5-2021-2024/0-20000002.md")
        _git(self.other, "commit", "-m", "Owner decision on lot2")
        _git(self.other, "push", "origin", "main")

        # Local work modifies lot1 (does NOT know about other's push yet!)
        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "0-10000001.md").write_text(
            "lot1 monitor update\n", encoding="utf-8", newline="\n"
        )
        rc, out = _run_git_sync([
            "publish", "--repo-root", str(self.work),
            "--files", "registry/lots/audi-q5-2021-2024/0-10000001.md",
            "--message", "Monitor update lot1",
        ])
        self.assertEqual(rc, git_sync.EXIT_OK, out)
        self.assertTrue(out["committed"])
        self.assertTrue(out["pushed"])
        self.assertEqual(out["retries"], 1)

        # Verify BOTH commits are present in origin/main!
        _git(self.other, "pull", "--ff-only", "origin", "main")
        log_subjects = _git(self.other, "log", "-n", "3", "--pretty=%s").stdout.splitlines()
        self.assertIn("Monitor update lot1", log_subjects)
        self.assertIn("Owner decision on lot2", log_subjects)
        self.assertEqual(
            (self.other / "registry" / "lots" / "audi-q5-2021-2024" / "0-10000001.md").read_text(encoding="utf-8"),
            "lot1 monitor update\n",
        )
        self.assertEqual(
            (self.other / "registry" / "lots" / "audi-q5-2021-2024" / "0-20000002.md").read_text(encoding="utf-8"),
            "lot2 owner decision\n",
        )

    def test_publish_concurrent_push_conflict_aborts_cleanly_with_exit_conflict(self) -> None:
        # Other clone modifies shared.txt and pushes first
        (self.other / "shared.txt").write_text("remote winner\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "shared.txt")
        _git(self.other, "commit", "-m", "Remote edit shared.txt")
        _git(self.other, "push", "origin", "main")

        # Local work modifies the SAME line of shared.txt and calls publish
        (self.work / "shared.txt").write_text("local conflicting edit\n", encoding="utf-8", newline="\n")
        rc, out = _run_git_sync([
            "publish", "--repo-root", str(self.work),
            "--files", "shared.txt",
            "--message", "Local edit shared.txt",
        ])
        self.assertEqual(rc, git_sync.EXIT_CONFLICT, out)
        self.assertEqual(out["status"], "conflict")
        self.assertTrue(out["committed"])
        self.assertFalse(out["pushed"])
        self.assertTrue(out["aborted"])
        self.assertFalse((self.work / ".git" / "rebase-merge").exists())
        self.assertFalse((self.work / ".git" / "rebase-apply").exists())
        self.assertEqual(_git(self.work, "status", "--porcelain").stdout.strip(), "")


class TestToolsArchitectureInvariants(unittest.TestCase):
    """AST-level checks verifying single GIT boundary, zero write_board, and decoupled HISTORY."""

    TOOLS_DIR = REPO_ROOT / "tools"

    @staticmethod
    def _parse_ast(path: Path) -> ast.AST:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    @staticmethod
    def _imported_top_modules(tree: ast.AST) -> set[str]:
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        return mods

    @staticmethod
    def _has_git_command_invocation(tree: ast.AST) -> bool:
        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
                first = node.elts[0]
                if isinstance(first, ast.Constant) and first.value == "git":
                    return True
        return False

    def test_domain_tools_never_import_subprocess_or_invoke_git(self) -> None:
        no_subprocess_tools = (
            "monitor.py",
            "history.py",
            "triage.py",
            "scoring.py",
            "registry.py",
            "domain_rules.py",
            "vin_validator.py",
        )
        for fname in no_subprocess_tools:
            path = self.TOOLS_DIR / fname
            tree = self._parse_ast(path)
            imported = self._imported_top_modules(tree)
            self.assertNotIn("subprocess", imported, f"{fname} must not import subprocess")
            self.assertFalse(self._has_git_command_invocation(tree), f"{fname} must not invoke git")

        # Across ALL tools/*.py, git_sync.py is the ONLY module invoking git,
        # and only git_sync.py + thumbs.py (for ffmpeg/cwebp) may import subprocess.
        for path in sorted(self.TOOLS_DIR.glob("*.py")):
            tree = self._parse_ast(path)
            imported = self._imported_top_modules(tree)
            if path.name not in ("git_sync.py", "thumbs.py"):
                self.assertNotIn("subprocess", imported, f"{path.name} must not import subprocess")
            if path.name != "git_sync.py":
                self.assertFalse(
                    self._has_git_command_invocation(tree),
                    f"Only tools/git_sync.py may invoke git (found in {path.name})",
                )

    def test_no_write_board_or_render_board_in_tools(self) -> None:
        for path in sorted(self.TOOLS_DIR.glob("*.py")):
            tree = self._parse_ast(path)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertNotIn(node.name, ("write_board", "render_board"), f"Forbidden def in {path.name}")
                elif isinstance(node, ast.Name):
                    self.assertNotIn(node.id, ("write_board", "render_board"), f"Forbidden ref in {path.name}")
                elif isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, ("write_board", "render_board"), f"Forbidden attr in {path.name}")

    def test_history_is_decoupled_from_monitor_and_searches(self) -> None:
        path = self.TOOLS_DIR / "history.py"
        tree = self._parse_ast(path)
        imported = self._imported_top_modules(tree)
        self.assertNotIn("monitor", imported)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                self.assertNotIn(
                    node.attr,
                    ("load_searches", "evaluate_lot_against_search"),
                    f"history.py must not call {node.attr}",
                )
            elif isinstance(node, ast.Name):
                self.assertNotIn(
                    node.id,
                    ("load_searches", "evaluate_lot_against_search"),
                    f"history.py must not reference {node.id}",
                )


if __name__ == "__main__":
    unittest.main()
