#!/usr/bin/env python3
"""Standalone GIT Persistence/Sync CLI for AmberFoundry/auctioneer (stdlib-only, zero internal imports).

Enforces `AGENTS.md` invariants in one dedicated layer:
  - Only branch `main` (no `lot/*` branches, no PRs).
  - Clean working tree before `sync` (never uses `git rebase --autostash`).
  - Guaranteed `git rebase --abort` on merge conflict (never leaves repo mid-rebase).
  - Targeted `git add -- <exact_files>` strictly for explicitly listed files (rejects directories,
    traversal outside repo root, and pre-existing unrelated staged files in the git index).
  - Safe push retry loop (`fetch` -> `rebase` -> `push`) on non-fast-forward without force push.

Subcommands:
  status   Report branch, cleanliness, dirty/staged files, ahead/behind counts, and HEAD SHA.
  sync     Fetch remote, verify clean tree, switch to `main`, and rebase onto `<remote>/main`.
  publish  Stage exact files (via `--files` and/or `--from-report`), commit on `main`, and push.

Exit codes:
  0  Success
  1  Validation, configuration, branch, index, or runtime git error
  2  Working tree is dirty (sync refused without --autostash, or unstaged changes blocked rebase)
  3  Merge/rebase conflict (aborted cleanly via `git rebase --abort`)
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DIRTY = 2
EXIT_CONFLICT = 3

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_NON_FF_MARKERS = (
    "non-fast-forward",
    "fetch first",
    "[rejected]",
    "updates were rejected",
)
_UNSTAGED_REBASE_MARKERS = (
    "you have unstaged changes",
    "your index contains uncommitted changes",
    "please commit or stash them",
)


# ---------------------------------------------------------------------------
# Low-level git helpers
# ---------------------------------------------------------------------------

def _run_git(
    args: list[str],
    repo_root: Path,
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
        check=check,
    )


def _git_current_branch(repo_root: Path) -> str | None:
    proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_root, check=False)
    if proc.returncode == 0:
        branch = proc.stdout.strip()
        return branch or None
    sym = _run_git(["symbolic-ref", "--short", "HEAD"], repo_root, check=False)
    if sym.returncode == 0:
        return sym.stdout.strip() or None
    return None


def _git_head_sha(repo_root: Path) -> str | None:
    proc = _run_git(["rev-parse", "HEAD"], repo_root, check=False)
    if proc.returncode == 0:
        sha = proc.stdout.strip()
        return sha or None
    return None


def _get_staged_files(repo_root: Path) -> list[str]:
    proc = _run_git(["diff", "--cached", "--name-only", "-z"], repo_root, check=False)
    if proc.returncode != 0:
        # Unborn HEAD fallback
        proc = _run_git(["status", "--porcelain", "-z"], repo_root, check=False)
        if proc.returncode != 0:
            return []
        staged: list[str] = []
        tokens = proc.stdout.split("\0")
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if len(entry) < 4:
                continue
            x = entry[0]
            path = entry[3:].replace("\\", "/")
            if x not in (" ", "?"):
                staged.append(path)
            if x in ("R", "C") or entry[1] in ("R", "C"):
                i += 1
        return sorted(set(staged))
    return sorted({tok.replace("\\", "/") for tok in proc.stdout.split("\0") if tok})


def _get_dirty_files(repo_root: Path) -> list[str]:
    proc = _run_git(["status", "--porcelain", "-z", "-uall"], repo_root, check=True)
    dirty: list[str] = []
    tokens = proc.stdout.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:].replace("\\", "/")
        dirty.append(path)
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 1
    return sorted(set(dirty))


def _get_ahead_behind(repo_root: Path, remote: str, branch: str) -> tuple[int, int]:
    ref = f"refs/remotes/{remote}/{branch}"
    chk = _run_git(["rev-parse", "--verify", "--quiet", ref], repo_root, check=False)
    if chk.returncode != 0:
        return 0, 0
    proc = _run_git(["rev-list", "--left-right", "--count", f"HEAD...{remote}/{branch}"], repo_root, check=False)
    if proc.returncode != 0:
        return 0, 0
    parts = proc.stdout.strip().split()
    if len(parts) != 2:
        return 0, 0
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return 0, 0


def _is_rebase_in_progress(repo_root: Path) -> bool:
    for name in ("rebase-merge", "rebase-apply"):
        proc = _run_git(["rev-parse", "--git-path", name], repo_root, check=False)
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if raw:
                p = Path(raw)
                if not p.is_absolute():
                    p = repo_root / p
                if p.exists():
                    return True
    return False


def _validate_repo_file_path(repo_root: Path, raw_path: Any) -> str:
    if not isinstance(raw_path, str):
        raise ValueError(f"File path must be a string, got {type(raw_path).__name__}")
    s = raw_path.strip().replace("\\", "/")
    if not s:
        raise ValueError("Empty file path is not allowed")
    if s.startswith(":("):
        raise ValueError(f"Git pathspec magic is not allowed: `{raw_path}`")
    if any(ch in s for ch in ("*", "?", "[", "]")):
        raise ValueError(f"Wildcard/glob file paths are not allowed: `{raw_path}`")
    if s.endswith("/"):
        raise ValueError(f"Directory paths are not allowed (pass exact file paths): `{raw_path}`")
    if s.startswith("/") or _DRIVE_PREFIX_RE.match(s):
        raise ValueError(f"Absolute paths are not allowed (pass repo-relative file paths): `{raw_path}`")

    while s.startswith("./"):
        s = s[2:]
    if not s or s == ".":
        raise ValueError(f"Repository root / broad path is not allowed: `{raw_path}`")

    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Invalid or parent-traversal path is not allowed: `{raw_path}`")
    if parts[0] == ".git":
        raise ValueError(f"Staging `.git` internal paths is not allowed: `{raw_path}`")

    root_resolved = repo_root.resolve()
    full_resolved = (root_resolved / s).resolve()
    if not full_resolved.is_relative_to(root_resolved) or full_resolved == root_resolved:
        raise ValueError(f"Path escapes repository root: `{raw_path}`")
    if full_resolved.is_dir():
        raise ValueError(f"Directory paths are not allowed (pass exact file paths): `{raw_path}`")

    return "/".join(parts)


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _ensure_git_repo(repo_root: Path) -> str | None:
    proc = _run_git(["rev-parse", "--is-inside-work-tree"], repo_root, check=False)
    if proc.returncode != 0 or proc.stdout.strip().lower() != "true":
        detail = (proc.stderr or proc.stdout or "not a git repository").strip()
        return f"Not a valid git working tree ({repo_root}): {detail}"
    return None


# ---------------------------------------------------------------------------
# Subcommands: status, sync, publish
# ---------------------------------------------------------------------------

def cmd_status(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    repo_err = _ensure_git_repo(repo_root)
    if repo_err:
        _emit({"status": "error", "reason": repo_err})
        return EXIT_ERROR

    branch = _git_current_branch(repo_root)
    dirty_files = _get_dirty_files(repo_root)
    staged_files = _get_staged_files(repo_root)
    ahead, behind = _get_ahead_behind(repo_root, args.remote, args.branch)
    head_sha = _git_head_sha(repo_root)

    _emit({
        "branch": branch,
        "clean": len(dirty_files) == 0,
        "dirty_files": dirty_files,
        "staged_files": staged_files,
        "ahead": ahead,
        "behind": behind,
        "head_sha": head_sha,
    })
    return EXIT_OK


def cmd_sync(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    repo_err = _ensure_git_repo(repo_root)
    if repo_err:
        _emit({"status": "error", "reason": repo_err})
        return EXIT_ERROR

    branch = str(args.branch or "").strip()
    remote = str(args.remote or "origin").strip()
    if branch != "main":
        _emit({
            "status": "error",
            "reason": f"Only branch `main` is allowed by AGENTS.md (got `{branch}`).",
        })
        return EXIT_ERROR

    dirty_files = _get_dirty_files(repo_root)
    if dirty_files:
        _emit({
            "status": "dirty",
            "dirty_files": dirty_files,
        })
        return EXIT_DIRTY

    fetch_proc = _run_git(["fetch", remote], repo_root, check=False)
    if fetch_proc.returncode != 0:
        detail = (fetch_proc.stderr or fetch_proc.stdout or "").strip()
        _emit({"status": "error", "reason": f"git fetch {remote} failed: {detail}"})
        return EXIT_ERROR

    cur_branch = _git_current_branch(repo_root)
    if cur_branch != "main":
        co_proc = _run_git(["checkout", "main"], repo_root, check=False)
        if co_proc.returncode != 0:
            detail = (co_proc.stderr or co_proc.stdout or "").strip()
            _emit({"status": "error", "reason": f"git checkout main failed: {detail}"})
            return EXIT_ERROR

    ref = f"refs/remotes/{remote}/main"
    ref_chk = _run_git(["rev-parse", "--verify", "--quiet", ref], repo_root, check=False)
    if ref_chk.returncode != 0:
        _emit({"status": "error", "reason": f"Remote tracking branch `{remote}/main` not found."})
        return EXIT_ERROR

    behind_proc = _run_git(["rev-list", "--count", f"HEAD..{remote}/main"], repo_root)
    behind = int(behind_proc.stdout.strip() or "0")

    if behind > 0:
        rebase_proc = _run_git(["rebase", f"{remote}/main"], repo_root, check=False)
        if rebase_proc.returncode != 0:
            detail = (rebase_proc.stderr or rebase_proc.stdout or "").strip()
            _run_git(["rebase", "--abort"], repo_root, check=False)
            aborted = not _is_rebase_in_progress(repo_root)
            _emit({
                "status": "conflict",
                "aborted": aborted,
                "detail": detail,
            })
            return EXIT_CONFLICT

    _emit({
        "status": "ok",
        "branch": "main",
        "rebased": behind > 0,
        "behind_before": behind,
        "head_sha": _git_head_sha(repo_root),
    })
    return EXIT_OK


def cmd_publish(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    repo_err = _ensure_git_repo(repo_root)
    if repo_err:
        _emit({"status": "error", "reason": repo_err})
        return EXIT_ERROR

    branch = str(args.branch or "").strip()
    remote = str(args.remote or "origin").strip()
    if branch != "main":
        _emit({
            "status": "error",
            "reason": f"Only branch `main` is allowed by AGENTS.md (got `{branch}`).",
        })
        return EXIT_ERROR

    cur_branch = _git_current_branch(repo_root)
    if cur_branch != "main":
        _emit({
            "status": "error",
            "reason": f"Current branch must be `main` (got `{cur_branch}`). Run `git_sync.py sync` first.",
        })
        return EXIT_ERROR

    raw_paths: list[Any] = list(args.files or [])
    report_subjects: list[str] = []
    report_bodies: list[str] = []

    for rep_path_str in (args.from_report or []):
        rep_path = Path(rep_path_str)
        if not rep_path.is_file():
            _emit({"status": "error", "reason": f"Report file not found: {rep_path}"})
            return EXIT_ERROR
        try:
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
        except Exception as exc:
            _emit({"status": "error", "reason": f"Failed to parse report `{rep_path}`: {exc}"})
            return EXIT_ERROR
        if not isinstance(rep, dict):
            _emit({"status": "error", "reason": f"Report `{rep_path}` root must be a JSON object."})
            return EXIT_ERROR
        mod_files = rep.get("modified_files")
        if mod_files is not None:
            if not isinstance(mod_files, list):
                _emit({"status": "error", "reason": f"Report `{rep_path}` field `modified_files` must be a list."})
                return EXIT_ERROR
            raw_paths.extend(mod_files)
        subj = rep.get("commit_subject")
        if isinstance(subj, str) and subj.strip() and subj.strip() not in report_subjects:
            report_subjects.append(subj.strip())
        body_r = rep.get("commit_body")
        if isinstance(body_r, str) and body_r.strip() and body_r.strip() not in report_bodies:
            report_bodies.append(body_r.strip())

    # Validate every explicitly requested file path before touching the git index
    validated_set: set[str] = set()
    for raw_p in raw_paths:
        try:
            validated_set.add(_validate_repo_file_path(repo_root, raw_p))
        except ValueError as exc:
            _emit({"status": "error", "reason": str(exc)})
            return EXIT_ERROR
    target_files = sorted(validated_set)

    # Protect against accidentally sweeping unrelated already-staged files into this commit
    pre_staged = _get_staged_files(repo_root)
    extra_staged = sorted(set(pre_staged) - validated_set)
    if extra_staged:
        _emit({
            "status": "error",
            "reason": (
                "Git index already contains staged file(s) outside the requested file list; "
                "unstage or commit them separately."
            ),
            "extra_staged_files": extra_staged,
        })
        return EXIT_ERROR

    if not target_files:
        _emit({
            "status": "ok",
            "committed": False,
            "pushed": False,
            "staged_files": [],
        })
        return EXIT_OK

    # Resolve commit subject & body before staging
    if args.message is not None:
        subject = str(args.message).strip()
    elif len(report_subjects) == 1:
        subject = report_subjects[0]
    elif len(report_subjects) > 1:
        subject = "; ".join(report_subjects)
    else:
        subject = ""

    if args.body is not None:
        body = str(args.body).strip()
    else:
        body = "\n\n".join(report_bodies)

    add_proc = _run_git(["add", "--", *target_files], repo_root, check=False)
    if add_proc.returncode != 0:
        detail = (add_proc.stderr or add_proc.stdout or "").strip()
        _emit({"status": "error", "reason": f"git add failed: {detail}"})
        return EXIT_ERROR

    staged = _get_staged_files(repo_root)
    if not staged:
        _emit({
            "status": "ok",
            "committed": False,
            "pushed": False,
            "staged_files": [],
        })
        return EXIT_OK

    unexpected_staged = sorted(set(staged) - validated_set)
    if unexpected_staged:
        _run_git(["reset", "-q", "HEAD", "--", *unexpected_staged], repo_root, check=False)
        _emit({
            "status": "error",
            "reason": "Unexpected files ended up staged outside target list.",
            "extra_staged_files": unexpected_staged,
        })
        return EXIT_ERROR

    if not subject:
        newly_staged = sorted(set(staged) - set(pre_staged))
        if newly_staged:
            _run_git(["reset", "-q", "HEAD", "--", *newly_staged], repo_root, check=False)
        _emit({
            "status": "error",
            "reason": "Non-empty commit subject is required (--message or commit_subject in --from-report).",
        })
        return EXIT_ERROR

    commit_cmd = ["commit", "-m", subject]
    if body:
        commit_cmd.extend(["-m", body])
    commit_proc = _run_git(commit_cmd, repo_root, check=False)
    if commit_proc.returncode != 0:
        detail = (commit_proc.stderr or commit_proc.stdout or "").strip()
        _emit({"status": "error", "reason": f"git commit failed: {detail}"})
        return EXIT_ERROR

    retries = 0
    pushed = False
    max_retries = max(0, int(args.max_retries))

    if not args.no_push:
        while True:
            push_proc = _run_git(["push", remote, "main"], repo_root, check=False)
            if push_proc.returncode == 0:
                pushed = True
                break
            err_text = (push_proc.stderr or push_proc.stdout or "").strip()
            err_low = err_text.lower()
            is_non_ff = any(m in err_low for m in _NON_FF_MARKERS)
            if not is_non_ff or retries >= max_retries:
                _emit({
                    "status": "error",
                    "committed": True,
                    "pushed": False,
                    "retries": retries,
                    "commit_sha": _git_head_sha(repo_root),
                    "staged_files": staged,
                    "reason": f"git push {remote} main failed: {err_text}",
                })
                return EXIT_ERROR

            retries += 1
            fetch_proc = _run_git(["fetch", remote], repo_root, check=False)
            if fetch_proc.returncode != 0:
                f_err = (fetch_proc.stderr or fetch_proc.stdout or "").strip()
                _emit({
                    "status": "error",
                    "committed": True,
                    "pushed": False,
                    "retries": retries,
                    "commit_sha": _git_head_sha(repo_root),
                    "staged_files": staged,
                    "reason": f"git fetch {remote} during push retry failed: {f_err}",
                })
                return EXIT_ERROR

            rebase_proc = _run_git(["rebase", f"{remote}/main"], repo_root, check=False)
            if rebase_proc.returncode != 0:
                detail = (rebase_proc.stderr or rebase_proc.stdout or "").strip()
                det_low = detail.lower()
                in_prog = _is_rebase_in_progress(repo_root)
                if not in_prog and any(m in det_low for m in _UNSTAGED_REBASE_MARKERS):
                    _emit({
                        "status": "dirty",
                        "committed": True,
                        "pushed": False,
                        "retries": retries,
                        "commit_sha": _git_head_sha(repo_root),
                        "staged_files": staged,
                        "dirty_files": _get_dirty_files(repo_root),
                        "detail": detail,
                    })
                    return EXIT_DIRTY
                _run_git(["rebase", "--abort"], repo_root, check=False)
                aborted = not _is_rebase_in_progress(repo_root)
                _emit({
                    "status": "conflict",
                    "committed": True,
                    "pushed": False,
                    "aborted": aborted,
                    "retries": retries,
                    "commit_sha": _git_head_sha(repo_root),
                    "staged_files": staged,
                    "detail": detail,
                })
                return EXIT_CONFLICT

    _emit({
        "status": "ok",
        "committed": True,
        "pushed": pushed,
        "retries": retries,
        "commit_sha": _git_head_sha(repo_root),
        "staged_files": staged,
    })
    return EXIT_OK


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Standalone GIT Persistence/Sync CLI for AmberFoundry/auctioneer.",
    )
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Path to auctioneer repo root")
    sub = p.add_subparsers(dest="command", required=True)

    sp_status = sub.add_parser("status", help="Inspect current git branch, cleanliness, and ahead/behind counts.")
    sp_status.add_argument("--repo-root", default=argparse.SUPPRESS, help="Path to auctioneer repo root")
    sp_status.add_argument("--remote", default="origin", help="Remote name (default: origin)")
    sp_status.add_argument("--branch", default="main", help="Target branch for ahead/behind (default: main)")
    sp_status.set_defaults(func=cmd_status)

    sp_sync = sub.add_parser("sync", help="Verify clean tree, fetch remote, checkout main, and rebase onto origin/main.")
    sp_sync.add_argument("--repo-root", default=argparse.SUPPRESS, help="Path to auctioneer repo root")
    sp_sync.add_argument("--remote", default="origin", help="Remote name (default: origin)")
    sp_sync.add_argument("--branch", default="main", help="Target branch (only `main` is allowed)")
    sp_sync.set_defaults(func=cmd_sync)

    sp_pub = sub.add_parser("publish", help="Stage exact files, commit on main, and push with safe non-ff retry.")
    sp_pub.add_argument("--repo-root", default=argparse.SUPPRESS, help="Path to auctioneer repo root")
    sp_pub.add_argument("--files", nargs="*", default=[], help="Explicit repo-relative file paths to stage")
    sp_pub.add_argument(
        "--from-report",
        action="append",
        default=[],
        help="Path to JSON report with `modified_files` (and optional `commit_subject`/`commit_body`); repeatable",
    )
    sp_pub.add_argument("--message", default=None, help="Commit subject (overrides `commit_subject` from report)")
    sp_pub.add_argument("--body", default=None, help="Commit body (overrides `commit_body` from report)")
    sp_pub.add_argument("--remote", default="origin", help="Remote name (default: origin)")
    sp_pub.add_argument("--branch", default="main", help="Target branch (only `main` is allowed)")
    sp_pub.add_argument("--no-push", action="store_true", help="Commit locally on main without pushing to remote")
    sp_pub.add_argument("--max-retries", type=int, default=3, help="Push retries on non-fast-forward (default: 3)")
    sp_pub.set_defaults(func=cmd_publish)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        _emit({"status": "error", "reason": f"{type(exc).__name__}: {exc}"})
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
