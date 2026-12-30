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


class TestOwnershipMapAndGlob(unittest.TestCase):
    """Unit tests for custom glob matching, ownership.json integrity, and Variant A/B rules."""

    def test_glob_match_single_star_does_not_cross_slash_and_double_star_does(self) -> None:
        self.assertTrue(git_sync.glob_match("tests/test_board*.py", "tests/test_board.py"))
        self.assertTrue(git_sync.glob_match("tests/test_board*.py", "tests/test_board_contract.py"))
        self.assertFalse(git_sync.glob_match("tests/test_board*.py", "tests/sub/test_board.py"))
        self.assertFalse(git_sync.glob_match("docs/*", "docs/thumbs/a.webp"))
        self.assertTrue(git_sync.glob_match("docs/**", "docs/board.js"))
        self.assertTrue(git_sync.glob_match("docs/**", "docs/thumbs/a.webp"))
        self.assertTrue(git_sync.glob_match("docs/thumbs/**", "docs/thumbs/0-1.webp"))
        self.assertTrue(git_sync.glob_match("docs/thumbs/**", "docs/thumbs/nested/0-1.webp"))
        self.assertTrue(git_sync.glob_match("**", "any/deep/file.txt"))

    def test_repo_ownership_json_precedence_and_modes(self) -> None:
        rules, src = git_sync.load_ownership_map(REPO_ROOT, ref=None, allow_working_tree_fallback=True)
        self.assertEqual(src, "working_tree")

        # Precedence: docs/thumbs/** -> core+direct BEFORE docs/** -> board
        r_thumb = git_sync.match_ownership_rule(rules, "docs/thumbs/0-123.webp")
        self.assertEqual((r_thumb["zone"], r_thumb["direct"], r_thumb["contract"]), ("core", True, False))

        r_contract = git_sync.match_ownership_rule(rules, "docs/CONTRACT.md")
        self.assertEqual((r_contract["zone"], r_contract["contract"]), ("board", True))

        r_board = git_sync.match_ownership_rule(rules, "docs/board.js")
        self.assertEqual((r_board["zone"], r_board["direct"], r_board["contract"]), ("board", False, False))

        r_apply = git_sync.match_ownership_rule(rules, ".github/workflows/apply_decision.yml")
        self.assertEqual((r_apply["zone"], r_apply["contract"]), ("core", True))

        r_pages = git_sync.match_ownership_rule(rules, ".github/workflows/pages.yml")
        self.assertEqual((r_pages["zone"], r_pages["contract"]), ("board", False))

        r_ci = git_sync.match_ownership_rule(rules, ".github/workflows/ci.yml")
        self.assertEqual((r_ci["zone"], r_ci["contract"]), ("core", False))

        r_adr = git_sync.match_ownership_rule(rules, "decisions/001-ownership-and-pr-workflow.md")
        self.assertEqual((r_adr["zone"], r_adr["contract"]), ("shared", False))

        r_unknown = git_sync.match_ownership_rule(rules, "brand_new_dir/unlisted.py")
        self.assertEqual((r_unknown["zone"], r_unknown["direct"], r_unknown["contract"]), ("core", False, False))

        # Active Variant B allows own-zone non-contract code on main, rejects contract:true on main
        ev_b_ok = git_sync.evaluate_zone_files(
            rules, zone="core", is_main=True, cross_zone=False,
            files_with_source=[("tools/history.py", "requested")], workflow_mode="B",
        )
        self.assertTrue(ev_b_ok["ok"])

        ev_b_contract = git_sync.evaluate_zone_files(
            rules, zone="core", is_main=True, cross_zone=False,
            files_with_source=[("schemas/lot.schema.json", "requested")], workflow_mode="B",
        )
        self.assertFalse(ev_b_contract["ok"])
        self.assertEqual(ev_b_contract["violations"][0]["rule"], "pr_required")

        # Future Variant A switch rejects non-direct code on main with pr_required
        ev_a = git_sync.evaluate_zone_files(
            rules, zone="core", is_main=True, cross_zone=False,
            files_with_source=[("tools/history.py", "requested")], workflow_mode="A",
        )
        self.assertFalse(ev_a["ok"])
        self.assertEqual(ev_a["violations"][0]["rule"], "pr_required")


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

        for rel_dir in (
            ".github/workflows",
            "registry/lots/audi-q5-2021-2024",
            "docs/thumbs",
            "tools",
            "schemas",
            "handoffs/to-core",
            "handoffs/to-board",
        ):
            (self.work / rel_dir).mkdir(parents=True, exist_ok=True)

        shutil.copy2(REPO_ROOT / ".github" / "ownership.json", self.work / ".github" / "ownership.json")
        (self.work / ".github" / "workflows" / "apply_decision.yml").write_text("name: apply\n", encoding="utf-8", newline="\n")
        (self.work / "BOARD.md").write_text("# Board v1\n", encoding="utf-8", newline="\n")
        (self.work / "CHANGELOG.md").write_text("# Changelog v1\n", encoding="utf-8", newline="\n")
        (self.work / "shared.txt").write_text("line1\n", encoding="utf-8", newline="\n")
        (self.work / "tools" / "history.py").write_text("# history v1\n", encoding="utf-8", newline="\n")
        (self.work / "docs" / "board.js").write_text("// board v1\n", encoding="utf-8", newline="\n")
        (self.work / "docs" / "CONTRACT.md").write_text("# contract v1\n", encoding="utf-8", newline="\n")
        (self.work / "schemas" / "lot.schema.json").write_text("{}\n", encoding="utf-8", newline="\n")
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

    # ------------------------------------------------------------------
    # Existing core GIT invariants on `main`
    # ------------------------------------------------------------------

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

        # 3) Disallowed branch name rejected with EXIT_ERROR (1)
        for bad_br in ("lot/123", "feature/foo", "core/", "core/a..b"):
            rc_bad, out_bad = _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", bad_br])
            self.assertEqual(rc_bad, git_sync.EXIT_ERROR, bad_br)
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
        self.assertEqual(_git(self.work, "rev-parse", "HEAD").stdout.strip(), head_before)
        self.assertEqual(_git(self.work, "stash", "list").stdout.strip(), "")
        self.assertEqual((self.work / "shared.txt").read_text(encoding="utf-8"), "dirty local edit\n")

    def test_sync_merge_conflict_aborts_cleanly_and_leaves_no_rebase_merge(self) -> None:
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
        (self.work / "CHANGELOG.md").write_text("# Changelog v2\n", encoding="utf-8", newline="\n")
        (self.work / unrelated_lot).write_text("lot2 UNRELATED DIRTY\n", encoding="utf-8", newline="\n")
        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "untracked.md").write_text("scratch\n", encoding="utf-8", newline="\n")

        rep_path = self.scratch / "pub_report.json"
        rep_path.write_text(json.dumps({
            "modified_files": [target_lot, "CHANGELOG.md"],
            "commit_subject": "Snapshot audi-q5 2026-12-28T10:00Z: 1 lots",
            "commit_body": "All: 1 -> passed: 1",
        }), encoding="utf-8")

        rc, out = _run_git_sync([
            "publish", "--zone", "core",
            "--repo-root", str(self.work),
            "--from-report", str(rep_path),
        ])
        self.assertEqual(rc, git_sync.EXIT_OK, out)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["map_source"], "remote")
        self.assertFalse(out["requires_review"])
        self.assertTrue(out["committed"])
        self.assertTrue(out["pushed"])
        self.assertEqual(out["retries"], 0)
        self.assertEqual(out["staged_files"], sorted([target_lot, "CHANGELOG.md"]))

        committed_files = sorted(_git(self.work, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").stdout.splitlines())
        self.assertEqual(committed_files, sorted([target_lot, "CHANGELOG.md"]))
        self.assertNotIn(unrelated_lot, committed_files)

        dirty_after = _git(self.work, "status", "--porcelain").stdout
        self.assertIn(unrelated_lot, dirty_after)
        self.assertIn("untracked.md", dirty_after)

        # Also test --files + --no-push + empty no-op commit
        (self.work / "shared.txt").write_text("line2\n", encoding="utf-8", newline="\n")
        rc2, out2 = _run_git_sync([
            "publish", "--zone", "core",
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
            "publish", "--zone", "core",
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
        (self.work / "CHANGELOG.md").write_text("# Changelog edit\n", encoding="utf-8")

        rc_idx, out_idx = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "CHANGELOG.md", "--message", "Should fail", "--no-push",
        ])
        self.assertEqual(rc_idx, git_sync.EXIT_ERROR)
        self.assertEqual(out_idx["extra_staged_files"], ["shared.txt"])
        _git(self.work, "reset", "-q", "HEAD", "--", "shared.txt")
        _git(self.work, "checkout", "--", "shared.txt")

        # 2) Broad directory, dot, traversal, wildcard, absolute path -> EXIT_ERROR (1)
        for bad_path in ("registry/", "registry", ".", "./", "../outside.txt", "registry/*", "/abs/file.md"):
            with self.subTest(bad_path=bad_path):
                rc_p, out_p = _run_git_sync([
                    "publish", "--zone", "core", "--repo-root", str(self.work),
                    "--files", bad_path, "--message", "Bad path", "--no-push",
                ])
                self.assertEqual(rc_p, git_sync.EXIT_ERROR)
                self.assertEqual(out_p["status"], "error")

        # 3) Missing commit subject on real diff -> EXIT_ERROR (1) and leaves git index clean!
        rc_msg, out_msg = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "CHANGELOG.md", "--no-push",
        ])
        self.assertEqual(rc_msg, git_sync.EXIT_ERROR)
        self.assertEqual(_git(self.work, "diff", "--cached", "--name-only").stdout.strip(), "")

        # 4) Disallowed branch -> EXIT_ERROR (1)
        _git(self.work, "checkout", "-b", "lot/forbidden")
        rc_br, out_br = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "CHANGELOG.md", "--message", "Forbidden branch", "--no-push",
        ])
        self.assertEqual(rc_br, git_sync.EXIT_ERROR)
        self.assertIn("main", out_br["reason"])

    def test_publish_concurrent_push_non_conflicting_retries_and_succeeds(self) -> None:
        (self.other / "registry" / "lots" / "audi-q5-2021-2024" / "0-20000002.md").write_text(
            "lot2 owner decision\n", encoding="utf-8", newline="\n"
        )
        _git(self.other, "add", "registry/lots/audi-q5-2021-2024/0-20000002.md")
        _git(self.other, "commit", "-m", "Owner decision on lot2")
        _git(self.other, "push", "origin", "main")

        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "0-10000001.md").write_text(
            "lot1 monitor update\n", encoding="utf-8", newline="\n"
        )
        rc, out = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "registry/lots/audi-q5-2021-2024/0-10000001.md",
            "--message", "Monitor update lot1",
        ])
        self.assertEqual(rc, git_sync.EXIT_OK, out)
        self.assertTrue(out["committed"])
        self.assertTrue(out["pushed"])
        self.assertEqual(out["retries"], 1)

        _git(self.other, "pull", "--ff-only", "origin", "main")
        log_subjects = _git(self.other, "log", "-n", "3", "--pretty=%s").stdout.splitlines()
        self.assertIn("Monitor update lot1", log_subjects)
        self.assertIn("Owner decision on lot2", log_subjects)

    def test_publish_concurrent_push_conflict_aborts_cleanly_with_exit_conflict(self) -> None:
        (self.other / "shared.txt").write_text("remote winner\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "shared.txt")
        _git(self.other, "commit", "-m", "Remote edit shared.txt")
        _git(self.other, "push", "origin", "main")

        (self.work / "shared.txt").write_text("local conflicting edit\n", encoding="utf-8", newline="\n")
        rc, out = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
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

    # ------------------------------------------------------------------
    # Ownership zones, Variant B rules, PR branches, check-zone, --no-renames
    # ------------------------------------------------------------------

    def test_publish_requires_zone_argument(self) -> None:
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            with self.assertRaises(SystemExit) as cm:
                git_sync.main(["publish", "--repo-root", str(self.work), "--files", "shared.txt", "--message", "x"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("--zone", err_buf.getvalue())

    def test_variant_b_main_allows_own_and_shared_code_and_blocks_foreign_and_contract(self) -> None:
        # 1) Own-zone code on main (core -> tools/history.py) -> OK in Variant B
        (self.work / "tools" / "history.py").write_text("# history v2\n", encoding="utf-8", newline="\n")
        rc1, out1 = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "tools/history.py", "--message", "Core local code update",
        ])
        self.assertEqual(rc1, git_sync.EXIT_OK, out1)
        self.assertFalse(out1["requires_review"])

        # 2) Own-zone code on main (board -> docs/board.js) -> OK in Variant B
        (self.work / "docs" / "board.js").write_text("// board v2\n", encoding="utf-8", newline="\n")
        rc2, out2 = _run_git_sync([
            "publish", "--zone", "board", "--repo-root", str(self.work),
            "--files", "docs/board.js", "--message", "Board local code update",
        ])
        self.assertEqual(rc2, git_sync.EXIT_OK, out2)
        self.assertFalse(out2["requires_review"])

        # 3) board -> handoffs/to-core/x.md on main -> OK
        (self.work / "handoffs" / "to-core" / "001.md").write_text("request\n", encoding="utf-8", newline="\n")
        rc3, out3 = _run_git_sync([
            "publish", "--zone", "board", "--repo-root", str(self.work),
            "--files", "handoffs/to-core/001.md", "--message", "Handoff to core",
        ])
        self.assertEqual(rc3, git_sync.EXIT_OK, out3)

        # 4) docs/thumbs/x.webp -> core on main OK
        (self.work / "docs" / "thumbs" / "0-1.webp").write_bytes(b"RIFFxxxxWEBP")
        rc4, out4 = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "docs/thumbs/0-1.webp", "--message", "Add thumb",
        ])
        self.assertEqual(rc4, git_sync.EXIT_OK, out4)

        # 5) Unknown new file -> falls back to core (core on main OK; board rejected)
        (self.work / "misc_new.txt").write_text("new\n", encoding="utf-8", newline="\n")
        rc_unk_b, out_unk_b = _run_git_sync([
            "publish", "--zone", "board", "--repo-root", str(self.work),
            "--files", "misc_new.txt", "--message", "Board touching unknown",
        ])
        self.assertEqual(rc_unk_b, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out_unk_b["violations"][0]["owner"], "core")
        self.assertEqual(out_unk_b["violations"][0]["rule"], "foreign_zone")
        self.assertEqual(_git(self.work, "diff", "--cached", "--name-only").stdout.strip(), "")

        rc_unk_c, out_unk_c = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "misc_new.txt", "--message", "Core adding unknown",
        ])
        self.assertEqual(rc_unk_c, git_sync.EXIT_OK, out_unk_c)

        # 6) Foreign file on main -> EXIT 4 (foreign_zone), index untouched, no commit
        head_before = _git(self.work, "rev-parse", "HEAD").stdout.strip()
        (self.work / "docs" / "board.js").write_text("// core rogue edit\n", encoding="utf-8", newline="\n")
        rc_for, out_for = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "docs/board.js", "--message", "Rogue edit",
        ])
        self.assertEqual(rc_for, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out_for["status"], "zone_violation")
        self.assertEqual(out_for["violations"][0]["rule"], "foreign_zone")
        self.assertEqual(out_for["violations"][0]["source"], "requested")
        self.assertEqual(_git(self.work, "rev-parse", "HEAD").stdout.strip(), head_before)
        self.assertEqual(_git(self.work, "diff", "--cached", "--name-only").stdout.strip(), "")
        _git(self.work, "checkout", "--", "docs/board.js")

        # 7) contract: true files on main -> EXIT 4 (pr_required) for own zone / shared!
        for contract_file, caller_zone in (
            ("schemas/lot.schema.json", "core"),
            (".github/workflows/apply_decision.yml", "core"),
            (".github/ownership.json", "core"),
            ("docs/CONTRACT.md", "board"),
        ):
            with self.subTest(contract_file=contract_file, caller_zone=caller_zone):
                orig = (self.work / contract_file).read_text(encoding="utf-8")
                (self.work / contract_file).write_text(orig + "\n", encoding="utf-8", newline="\n")
                rc_c, out_c = _run_git_sync([
                    "publish", "--zone", caller_zone, "--repo-root", str(self.work),
                    "--files", contract_file, "--message", "Direct contract edit",
                ])
                self.assertEqual(rc_c, git_sync.EXIT_ZONE_VIOLATION)
                self.assertEqual(out_c["violations"][0]["rule"], "pr_required")
                self.assertEqual(_git(self.work, "diff", "--cached", "--name-only").stdout.strip(), "")
                (self.work / contract_file).write_text(orig, encoding="utf-8", newline="\n")

        # 8) --cross-zone on main -> EXIT 1 (argument/policy error, never bypasses check)
        rc_cz, out_cz = _run_git_sync([
            "publish", "--zone", "core", "--cross-zone", "--repo-root", str(self.work),
            "--files", "docs/board.js", "--message", "Bad cross-zone on main",
        ])
        self.assertEqual(rc_cz, git_sync.EXIT_ERROR)
        self.assertIn("--cross-zone", out_cz["reason"])

    def test_feature_branch_zone_rules_cross_zone_contract_and_branch_guards(self) -> None:
        # Sync creates new branch core/feat from origin/main
        rc_s, out_s = _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "core/feat"])
        self.assertEqual(rc_s, git_sync.EXIT_OK, out_s)
        self.assertTrue(out_s["created"])
        self.assertEqual(_git(self.work, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "core/feat")

        # 1) Calling publish WITHOUT --branch while on core/feat defaults to main -> EXIT 1, index clean
        (self.work / "tools" / "history.py").write_text("# branch edit\n", encoding="utf-8", newline="\n")
        rc_def, out_def = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "tools/history.py", "--message", "Forgot --branch",
        ])
        self.assertEqual(rc_def, git_sync.EXIT_ERROR)
        self.assertEqual(_git(self.work, "diff", "--cached", "--name-only").stdout.strip(), "")

        # 2) Mismatched branch prefix (`core/feat` + `--zone board`) -> EXIT 1
        rc_pre, out_pre = _run_git_sync([
            "publish", "--zone", "board", "--branch", "core/feat", "--repo-root", str(self.work),
            "--files", "docs/board.js", "--message", "Wrong zone for branch",
        ])
        self.assertEqual(rc_pre, git_sync.EXIT_ERROR)
        self.assertIn("prefix", out_pre["reason"].lower())

        # 3) Own-zone file on core/feat -> OK, requires_review=False
        rc_own, out_own = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/feat", "--repo-root", str(self.work),
            "--files", "tools/history.py", "--message", "Own code on branch",
        ])
        self.assertEqual(rc_own, git_sync.EXIT_OK, out_own)
        self.assertTrue(out_own["pushed"])
        self.assertFalse(out_own["requires_review"])
        self.assertEqual(out_own["contract_files"], [])

        # 4) Contract file on core/feat -> OK, requires_review=True, contract_files populated
        (self.work / "schemas" / "lot.schema.json").write_text('{"v": 2}\n', encoding="utf-8", newline="\n")
        rc_con, out_con = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/feat", "--repo-root", str(self.work),
            "--files", "schemas/lot.schema.json", "--message", "Schema update",
        ])
        self.assertEqual(rc_con, git_sync.EXIT_OK, out_con)
        self.assertTrue(out_con["requires_review"])
        self.assertEqual(out_con["contract_files"], ["schemas/lot.schema.json"])

        # 5) Foreign file on core/feat WITHOUT --cross-zone -> EXIT 4, index clean, no commit
        head_before = _git(self.work, "rev-parse", "HEAD").stdout.strip()
        (self.work / "docs" / "board.js").write_text("// cross-zone change\n", encoding="utf-8", newline="\n")
        rc_for, out_for = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/feat", "--repo-root", str(self.work),
            "--files", "docs/board.js", "--message", "Missing cross-zone",
        ])
        self.assertEqual(rc_for, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out_for["violations"][0]["rule"], "foreign_zone")
        self.assertEqual(out_for["violations"][0]["source"], "requested")
        self.assertEqual(_git(self.work, "rev-parse", "HEAD").stdout.strip(), head_before)
        self.assertEqual(_git(self.work, "diff", "--cached", "--name-only").stdout.strip(), "")

        # 6) Same foreign file WITH --cross-zone -> OK, requires_review=True
        rc_cz, out_cz = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/feat", "--cross-zone", "--repo-root", str(self.work),
            "--files", "docs/board.js", "--message", "Agreed cross-zone change",
        ])
        self.assertEqual(rc_cz, git_sync.EXIT_OK, out_cz)
        self.assertTrue(out_cz["requires_review"])

        # 7) Subsequent publish on same branch WITHOUT --cross-zone fails because docs/board.js is in existing_commit!
        (self.work / "tools" / "history.py").write_text("# follow-up\n", encoding="utf-8", newline="\n")
        rc_ex, out_ex = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/feat", "--repo-root", str(self.work),
            "--files", "tools/history.py", "--message", "Follow-up without cross-zone",
        ])
        self.assertEqual(rc_ex, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out_ex["violations"][0]["file"], "docs/board.js")
        self.assertEqual(out_ex["violations"][0]["source"], "existing_commit")

        # 8) check-zone agrees with publish both without and with --cross-zone
        rc_chk1, out_chk1 = _run_git_sync([
            "check-zone", "--zone", "core", "--base", "origin/main", "--repo-root", str(self.work),
        ])
        self.assertEqual(rc_chk1, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out_chk1["violations"][0]["file"], "docs/board.js")

        rc_chk2, out_chk2 = _run_git_sync([
            "check-zone", "--zone", "core", "--base", "origin/main", "--cross-zone", "--repo-root", str(self.work),
        ])
        self.assertEqual(rc_chk2, git_sync.EXIT_OK, out_chk2)
        self.assertTrue(out_chk2["requires_review"])
        self.assertEqual(out_chk2["contract_files"], ["schemas/lot.schema.json"])

    def test_board_branch_blocks_core_contract_and_docs_thumbs(self) -> None:
        rc_s, _ = _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "board/ui"])
        self.assertEqual(rc_s, git_sync.EXIT_OK)

        # board touching schemas/lot.schema.json without --cross-zone -> EXIT 4 (foreign_zone)
        (self.work / "schemas" / "lot.schema.json").write_text('{"bad": true}\n', encoding="utf-8", newline="\n")
        rc1, out1 = _run_git_sync([
            "publish", "--zone", "board", "--branch", "board/ui", "--repo-root", str(self.work),
            "--files", "schemas/lot.schema.json", "--message", "Board editing core schema",
        ])
        self.assertEqual(rc1, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out1["violations"][0]["rule"], "foreign_zone")
        self.assertEqual(out1["violations"][0]["owner"], "core")
        _git(self.work, "checkout", "--", "schemas/lot.schema.json")

        # board touching docs/thumbs/x.webp -> EXIT 4 (foreign_zone, owner=core)
        (self.work / "docs" / "thumbs" / "x.webp").write_bytes(b"RIFFxxxxWEBP")
        rc2, out2 = _run_git_sync([
            "publish", "--zone", "board", "--branch", "board/ui", "--repo-root", str(self.work),
            "--files", "docs/thumbs/x.webp", "--message", "Board touching thumbs",
        ])
        self.assertEqual(rc2, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out2["violations"][0]["rule"], "foreign_zone")
        self.assertEqual(out2["violations"][0]["owner"], "core")

    def test_existing_manual_commit_with_foreign_file_blocked_on_main(self) -> None:
        # Agent manually committed a foreign file on main before calling publish for a valid file
        (self.work / "docs" / "board.js").write_text("// manual rogue commit\n", encoding="utf-8", newline="\n")
        _git(self.work, "add", "docs/board.js")
        _git(self.work, "commit", "-m", "Manual rogue commit")

        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "0-10000001.md").write_text("lot1 v2\n", encoding="utf-8", newline="\n")
        rc, out = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "registry/lots/audi-q5-2021-2024/0-10000001.md",
            "--message", "Legit lot update",
        ])
        self.assertEqual(rc, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out["violations"][0]["file"], "docs/board.js")
        self.assertEqual(out["violations"][0]["source"], "existing_commit")
        self.assertEqual(_git(self.work, "diff", "--cached", "--name-only").stdout.strip(), "")

    def test_pr_modifying_ownership_json_still_enforced_against_origin_main(self) -> None:
        _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "core/hijack"])
        # PR rewrites working-tree ownership.json to give docs/** to core
        hijacked = [{"path": "**", "zone": "core", "direct": True}]
        (self.work / ".github" / "ownership.json").write_text(json.dumps(hijacked) + "\n", encoding="utf-8", newline="\n")
        (self.work / "docs" / "board.js").write_text("// hijacked\n", encoding="utf-8", newline="\n")

        rc, out = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/hijack", "--repo-root", str(self.work),
            "--files", ".github/ownership.json", "docs/board.js",
            "--message", "Try to expand own zone",
        ])
        self.assertEqual(rc, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out["map_source"], "remote")
        self.assertEqual(out["violations"][0]["file"], "docs/board.js")
        self.assertEqual(out["violations"][0]["owner"], "board")

    def test_three_dot_diff_on_branch_after_merging_main_and_on_lagging_main(self) -> None:
        # Scenario A (#18): branch core/x merges origin/main containing foreign docs/board.js -> publishes tools/history.py OK
        _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "core/merge-ok"])
        (self.other / "docs" / "board.js").write_text("// board push on main\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "docs/board.js")
        _git(self.other, "commit", "-m", "Board update on main")
        _git(self.other, "push", "origin", "main")

        rc_sync, out_sync = _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "core/merge-ok"])
        self.assertEqual(rc_sync, git_sync.EXIT_OK, out_sync)
        self.assertTrue(out_sync["merged_main"])

        (self.work / "tools" / "history.py").write_text("# core edit after merge\n", encoding="utf-8", newline="\n")
        rc_pub, out_pub = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/merge-ok", "--repo-root", str(self.work),
            "--files", "tools/history.py", "--message", "Core edit after merging board commit",
        ])
        self.assertEqual(rc_pub, git_sync.EXIT_OK, out_pub)

        # Scenario B (#19): local main LAGS origin/main containing foreign docs/board.js -> core publishes registry/... OK!
        _run_git_sync(["sync", "--repo-root", str(self.work)])
        (self.other / "docs" / "board.js").write_text("// another board push on main\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "docs/board.js")
        _git(self.other, "commit", "-m", "Board update 2 on main")
        _git(self.other, "push", "origin", "main")
        # Fetch updates origin/main while local main stays behind!
        _git(self.work, "fetch", "origin")

        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "0-10000001.md").write_text("lot1 lag\n", encoding="utf-8", newline="\n")
        rc_lag, out_lag = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "registry/lots/audi-q5-2021-2024/0-10000001.md",
            "--message", "Publish while local main lags behind board commit",
        ])
        self.assertEqual(rc_lag, git_sync.EXIT_OK, out_lag)
        self.assertTrue(out_lag["pushed"])
        self.assertEqual(out_lag["retries"], 1)

    def test_no_renames_catches_git_mv_of_foreign_file_in_index_and_commits(self) -> None:
        _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "core/rename"])
        # Make board.js large enough for git rename detection to kick in without --no-renames
        big_js = "\n".join(f"const line_{i} = {i};" for i in range(40)) + "\n"
        (self.work / "docs" / "board.js").write_text(big_js, encoding="utf-8", newline="\n")
        _git(self.work, "add", "docs/board.js")
        _git(self.work, "commit", "-m", "Seed big board.js")
        _git(self.work, "checkout", "main")
        _git(self.work, "merge", "--ff-only", "core/rename")
        _git(self.work, "push", "origin", "main")
        _git(self.work, "checkout", "core/rename")

        # 1) git mv docs/board.js tools/x.py -> staged in index; publishing only tools/x.py caught by _get_staged_files(--no-renames)!
        _git(self.work, "mv", "docs/board.js", "tools/x.py")
        rc_idx, out_idx = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/rename", "--repo-root", str(self.work),
            "--files", "tools/x.py", "--message", "Sneaky rename",
        ])
        self.assertEqual(rc_idx, git_sync.EXIT_ERROR)
        self.assertIn("docs/board.js", out_idx["extra_staged_files"])

        # 2) Passing both files caught by zone_eval -> EXIT 4 referencing docs/board.js
        rc_both, out_both = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/rename", "--repo-root", str(self.work),
            "--files", "docs/board.js", "tools/x.py", "--message", "Explicit rename",
        ])
        self.assertEqual(rc_both, git_sync.EXIT_ZONE_VIOLATION)
        self.assertEqual(out_both["violations"][0]["file"], "docs/board.js")

        # 3) If manually committed, check-zone and publish both catch docs/board.js via --no-renames!
        _git(self.work, "commit", "-m", "Manual rename commit")
        rc_chk, out_chk = _run_git_sync([
            "check-zone", "--zone", "core", "--base", "origin/main", "--repo-root", str(self.work),
        ])
        self.assertEqual(rc_chk, git_sync.EXIT_ZONE_VIOLATION)
        self.assertIn("docs/board.js", [v["file"] for v in out_chk["violations"]])

    def test_feature_branch_sync_four_steps_ahead_remote_and_conflict_abort(self) -> None:
        # Step 1: create new branch core/collab in work and push initial commit
        _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "core/collab"])
        (self.work / "tools" / "history.py").write_text("# collab v1\n", encoding="utf-8", newline="\n")
        rc_p1, _ = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/collab", "--repo-root", str(self.work),
            "--files", "tools/history.py", "--message", "Collab v1",
        ])
        self.assertEqual(rc_p1, git_sync.EXIT_OK)

        # Step 2: `other` does NOT have local `core/collab` yet -> sync creates tracking branch from origin/core/collab!
        rc_o_sync, out_o_sync = _run_git_sync(["sync", "--repo-root", str(self.other), "--branch", "core/collab"])
        self.assertEqual(rc_o_sync, git_sync.EXIT_OK, out_o_sync)
        self.assertTrue(out_o_sync["created"])
        self.assertEqual((self.other / "tools" / "history.py").read_text(encoding="utf-8"), "# collab v1\n")

        # `other` advances origin/core/collab with a non-conflicting file
        (self.other / "shared.txt").write_text("from other on branch\n", encoding="utf-8", newline="\n")
        rc_o_pub, _ = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/collab", "--repo-root", str(self.other),
            "--files", "shared.txt", "--message", "Other branch commit",
        ])
        self.assertEqual(rc_o_pub, git_sync.EXIT_OK)

        # Step 3 (#24): `work` runs sync --branch core/collab (merges origin/core/collab), then publishes cleanly!
        rc_w_sync, out_w_sync = _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "core/collab"])
        self.assertEqual(rc_w_sync, git_sync.EXIT_OK, out_w_sync)
        self.assertTrue(out_w_sync["merged_remote_branch"])
        (self.work / "tools" / "history.py").write_text("# collab v2\n", encoding="utf-8", newline="\n")
        rc_w_pub, out_w_pub = _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/collab", "--repo-root", str(self.work),
            "--files", "tools/history.py", "--message", "Collab v2 after sync",
        ])
        self.assertEqual(rc_w_pub, git_sync.EXIT_OK, out_w_pub)

        # Conflict test (#23): both `work` (core/collab) and `other` (main) edit shared.txt conflictingly -> EXIT 3 + MERGE_HEAD gone!
        (self.work / "shared.txt").write_text("branch conflict side\n", encoding="utf-8", newline="\n")
        _run_git_sync([
            "publish", "--zone", "core", "--branch", "core/collab", "--repo-root", str(self.work),
            "--files", "shared.txt", "--message", "Branch conflict edit",
        ])
        _git(self.other, "checkout", "main")
        (self.other / "shared.txt").write_text("main conflict side\n", encoding="utf-8", newline="\n")
        _git(self.other, "add", "shared.txt")
        _git(self.other, "commit", "-m", "Main conflict edit")
        _git(self.other, "push", "origin", "main")

        rc_conf, out_conf = _run_git_sync(["sync", "--repo-root", str(self.work), "--branch", "core/collab"])
        self.assertEqual(rc_conf, git_sync.EXIT_CONFLICT, out_conf)
        self.assertEqual(out_conf["status"], "conflict")
        self.assertTrue(out_conf["aborted"])
        self.assertFalse((self.work / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(_git(self.work, "status", "--porcelain").stdout.strip(), "")

    def test_check_zone_fails_when_map_missing_in_base_and_publish_bootstrap_fallback(self) -> None:
        # Remove .github/ownership.json from origin/main to simulate pre-bootstrap remote
        _git(self.other, "rm", ".github/ownership.json")
        _git(self.other, "commit", "-m", "Remove ownership map")
        _git(self.other, "push", "origin", "main")
        _git(self.work, "fetch", "origin")

        # check-zone strictly fails when map is missing in --base (#25)
        rc_chk, out_chk = _run_git_sync([
            "check-zone", "--zone", "core", "--base", "origin/main", "--repo-root", str(self.work),
        ])
        self.assertEqual(rc_chk, git_sync.EXIT_ERROR)
        self.assertIn("ownership.json", out_chk["reason"])

        # publish falls back to working tree map (`map_source: "working_tree"`) for bootstrap
        (self.work / "registry" / "lots" / "audi-q5-2021-2024" / "0-10000001.md").write_text("bootstrap\n", encoding="utf-8", newline="\n")
        rc_pub, out_pub = _run_git_sync([
            "publish", "--zone", "core", "--repo-root", str(self.work),
            "--files", "registry/lots/audi-q5-2021-2024/0-10000001.md",
            "--message", "Bootstrap publish", "--no-push",
        ])
        self.assertEqual(rc_pub, git_sync.EXIT_OK, out_pub)
        self.assertEqual(out_pub["map_source"], "working_tree")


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
