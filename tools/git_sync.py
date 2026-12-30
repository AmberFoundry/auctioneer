#!/usr/bin/env python3
"""Standalone GIT Persistence/Sync CLI for AmberFoundry/auctioneer (stdlib-only, zero internal imports).

Enforces `AGENTS.md` and `.github/ownership.json` invariants in one dedicated layer:
  - Allowed branches: `main`, `core/*`, `board/*` (no `lot/*` or arbitrary branches).
  - Ownership & PR policy (ADR-001, Variant B):
      * On `main`: own-zone and `shared` files without `contract: true` are allowed;
        foreign-zone files (`foreign_zone`) and `contract: true` files (`pr_required`)
        are rejected with exit code 4 before `git add`.
      * On `core/*` / `board/*`: own-zone, `shared`, and `contract: true` files are
        allowed; foreign-zone files require explicit `--cross-zone`.
  - Clean working tree before `sync` (never uses `git rebase --autostash`).
  - Guaranteed `git rebase --abort` / `git merge --abort` on conflict (never leaves repo mid-merge).
  - Targeted `git add -- <exact_files>` strictly for explicitly listed files (rejects directories,
    traversal outside repo root, wildcards, and pre-existing unrelated staged files using `--no-renames`).
  - Existing local unpushed commits are also verified via `<remote>/main...HEAD` (`--no-renames`).
  - Safe push retry loop (`fetch` -> `rebase` -> `push`) on `main` without force push;
    feature branches push directly to `<remote>/<branch>` without rebase/force-push.

Subcommands:
  status      Report branch, cleanliness, dirty/staged files, ahead/behind counts, and HEAD SHA.
  sync        Fetch remote, verify clean tree, and sync `main` (rebase) or `core/*`/`board/*` (merge).
  publish     Validate zone rules, stage exact files, commit, and push.
  check-zone  Read-only zone check for `<base>...HEAD` (shared with CI / local preflight).

Exit codes:
  0  Success
  1  Validation, configuration, branch, index, or runtime git error
  2  Working tree is dirty (sync refused without --autostash, or unstaged changes blocked rebase)
  3  Merge/rebase conflict (aborted cleanly via `git rebase --abort` or `git merge --abort`)
  4  Ownership / PR zone violation (`foreign_zone` or `pr_required`; index untouched)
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
EXIT_ZONE_VIOLATION = 4

# ADR-001 workflow mode:
#   "B" (active): own-zone & shared without `contract: true` allowed directly on `main`;
#                 `contract: true` and foreign-zone require PR branches.
#   "A" (future): only `direct: true` files allowed on `main`; all other code/docs require PR.
WORKFLOW_MODE = "B"

VALID_ZONES = ("core", "board")
MAP_VALID_ZONES = ("core", "board", "shared")
OWNERSHIP_MAP_REL = ".github/ownership.json"

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_FEATURE_BRANCH_RE = re.compile(r"^(core|board)/(.+)$")
_SAFE_BRANCH_SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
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


def _ref_exists(repo_root: Path, ref: str) -> bool:
    proc = _run_git(["rev-parse", "--verify", "--quiet", ref], repo_root, check=False)
    return proc.returncode == 0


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
        return proc.stdout.strip() or None
    return None


def _get_staged_files(repo_root: Path) -> list[str]:
    proc = _run_git(["diff", "--cached", "--no-renames", "--name-only", "-z"], repo_root, check=False)
    if proc.returncode != 0:
        # Unborn HEAD fallback
        proc = _run_git(["status", "--porcelain", "-z", "--no-renames"], repo_root, check=False)
        if proc.returncode != 0:
            return []
        staged: list[str] = []
        for entry in proc.stdout.split("\0"):
            if len(entry) < 4:
                continue
            x = entry[0]
            path = entry[3:].replace("\\", "/")
            if x not in (" ", "?"):
                staged.append(path)
        return sorted(set(staged))
    return sorted({tok.replace("\\", "/") for tok in proc.stdout.split("\0") if tok})


def _get_dirty_files(repo_root: Path) -> list[str]:
    proc = _run_git(["status", "--porcelain", "-z", "-uall", "--no-renames"], repo_root, check=True)
    dirty: list[str] = []
    for entry in proc.stdout.split("\0"):
        if len(entry) < 4:
            continue
        path = entry[3:].replace("\\", "/")
        dirty.append(path)
    return sorted(set(dirty))


def _get_ahead_behind(repo_root: Path, remote: str, branch: str) -> tuple[int, int]:
    ref = f"refs/remotes/{remote}/{branch}"
    if not _ref_exists(repo_root, ref):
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


def _is_merge_in_progress(repo_root: Path) -> bool:
    proc = _run_git(["rev-parse", "--git-path", "MERGE_HEAD"], repo_root, check=False)
    if proc.returncode == 0:
        raw = proc.stdout.strip()
        if raw:
            p = Path(raw)
            if not p.is_absolute():
                p = repo_root / p
            if p.exists():
                return True
    return False


def _get_three_dot_diff_files(repo_root: Path, base_ref: str) -> list[str]:
    """Return files changed between merge-base(base_ref, HEAD) and HEAD without rename hiding."""
    proc = _run_git(["diff", "--no-renames", "--name-only", "-z", f"{base_ref}...HEAD"], repo_root, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git diff --no-renames --name-only -z {base_ref}...HEAD failed: {detail}")
    return sorted({tok.replace("\\", "/") for tok in proc.stdout.split("\0") if tok})


# ---------------------------------------------------------------------------
# Path, branch, glob, and ownership-map validation
# ---------------------------------------------------------------------------

def _validate_branch_name(branch: str) -> tuple[bool, str | None, str | None]:
    """Validate allowed branch names: `main`, `core/*`, or `board/*`."""
    b = str(branch or "").strip()
    if b == "main":
        return True, None, None
    m = _FEATURE_BRANCH_RE.fullmatch(b)
    if not m:
        return (
            False,
            None,
            f"Only `main`, `core/*`, and `board/*` branches are allowed by AGENTS.md (got `{b}`).",
        )
    prefix, suffix = m.group(1), m.group(2)
    if (
        not suffix
        or not _SAFE_BRANCH_SUFFIX_RE.fullmatch(suffix)
        or "//" in suffix
        or ".." in suffix
        or "@{" in suffix
        or suffix.endswith("/")
        or suffix.endswith(".")
        or suffix.endswith(".lock")
        or any(seg.startswith(".") or seg.endswith(".lock") for seg in suffix.split("/"))
    ):
        return False, None, f"Invalid branch name `{b}`."
    return True, prefix, None


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile ownership glob: `*` matches within one path segment, `**` crosses `/`."""
    pat = str(pattern).strip().replace("\\", "/")
    out: list[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        if pat[i : i + 3] == "**/":
            out.append("(?:.+/)?")
            i += 3
        elif pat[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def glob_match(pattern: str, path: str) -> bool:
    norm_path = str(path).replace("\\", "/")
    return _compile_glob(pattern).fullmatch(norm_path) is not None


def _validate_ownership_rules(raw: Any, source_desc: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Ownership map `{source_desc}` must be a non-empty JSON array.")
    compiled: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"Ownership map `{source_desc}` entry #{idx} must be an object.")
        pat = entry.get("path")
        zone = entry.get("zone")
        if not isinstance(pat, str) or not pat.strip():
            raise ValueError(f"Ownership map `{source_desc}` entry #{idx} has invalid `path`.")
        if zone not in MAP_VALID_ZONES:
            raise ValueError(
                f"Ownership map `{source_desc}` entry #{idx} has invalid `zone` `{zone}` "
                f"(expected one of {MAP_VALID_ZONES})."
            )
        direct = entry.get("direct", False)
        contract = entry.get("contract", False)
        if not isinstance(direct, bool):
            raise ValueError(f"Ownership map `{source_desc}` entry #{idx} field `direct` must be boolean.")
        if not isinstance(contract, bool):
            raise ValueError(f"Ownership map `{source_desc}` entry #{idx} field `contract` must be boolean.")
        compiled.append({
            "path": pat.strip().replace("\\", "/"),
            "regex": _compile_glob(pat),
            "zone": zone,
            "direct": direct,
            "contract": contract,
        })
    return compiled


def load_ownership_map(
    repo_root: Path,
    *,
    ref: str | None,
    allow_working_tree_fallback: bool,
) -> tuple[list[dict[str, Any]], str]:
    """Load `.github/ownership.json` from `<ref>` (preferred) or working tree (bootstrap fallback)."""
    if ref and _ref_exists(repo_root, ref):
        show_proc = _run_git(["show", f"{ref}:{OWNERSHIP_MAP_REL}"], repo_root, check=False)
        if show_proc.returncode == 0:
            try:
                raw = json.loads(show_proc.stdout)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in `{ref}:{OWNERSHIP_MAP_REL}`: {exc}") from exc
            return _validate_ownership_rules(raw, f"{ref}:{OWNERSHIP_MAP_REL}"), "remote"

    if not allow_working_tree_fallback:
        raise ValueError(f"Ownership map `{OWNERSHIP_MAP_REL}` not found in `{ref}`.")

    wt_path = repo_root / OWNERSHIP_MAP_REL
    if not wt_path.is_file():
        raise ValueError(
            f"Ownership map `{OWNERSHIP_MAP_REL}` not found in `{ref or 'remote'}` or working tree."
        )
    try:
        raw = json.loads(wt_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in `{OWNERSHIP_MAP_REL}`: {exc}") from exc
    return _validate_ownership_rules(raw, OWNERSHIP_MAP_REL), "working_tree"


def match_ownership_rule(rules: list[dict[str, Any]], file_path: str) -> dict[str, Any]:
    norm = str(file_path).replace("\\", "/")
    for rule in rules:
        if rule["regex"].fullmatch(norm) is not None:
            return rule
    return {"path": "**", "zone": "core", "direct": False, "contract": False}


def evaluate_zone_files(
    rules: list[dict[str, Any]],
    *,
    zone: str,
    is_main: bool,
    cross_zone: bool,
    files_with_source: list[tuple[str, str]],
    workflow_mode: str = WORKFLOW_MODE,
) -> dict[str, Any]:
    """Evaluate a list of `(repo_rel_path, source)` tuples against `.github/ownership.json`."""
    violations: list[dict[str, str]] = []
    seen_violation_keys: set[tuple[str, str]] = set()
    contract_files_set: set[str] = set()
    foreign_files_set: set[str] = set()

    for raw_file, source in files_with_source:
        fpath = str(raw_file).replace("\\", "/")
        rule = match_ownership_rule(rules, fpath)
        owner = str(rule["zone"])
        is_direct = bool(rule.get("direct", False))
        is_contract = bool(rule.get("contract", False))
        is_foreign = owner not in (zone, "shared")

        if is_contract:
            contract_files_set.add(fpath)
        if is_foreign:
            foreign_files_set.add(fpath)

        viol_rule: str | None = None
        if is_main:
            if is_foreign:
                viol_rule = "foreign_zone"
            elif is_contract:
                viol_rule = "pr_required"
            elif workflow_mode == "A" and not is_direct:
                viol_rule = "pr_required"
        else:
            if is_foreign and not cross_zone:
                viol_rule = "foreign_zone"

        if viol_rule is not None:
            vkey = (fpath, source)
            if vkey not in seen_violation_keys:
                seen_violation_keys.add(vkey)
                violations.append({
                    "file": fpath,
                    "owner": owner,
                    "rule": viol_rule,
                    "source": source,
                })

    contract_files = sorted(contract_files_set)
    foreign_files = sorted(foreign_files_set)
    requires_review = bool(contract_files) or bool(cross_zone)

    reason: str | None = None
    if violations:
        has_foreign = any(v["rule"] == "foreign_zone" for v in violations)
        has_pr = any(v["rule"] == "pr_required" for v in violations)
        target_handoff = "handoffs/to-board/" if zone == "core" else "handoffs/to-core/"
        parts: list[str] = []
        if has_foreign:
            if is_main:
                parts.append(
                    f"Файл чужой зоны запрещён на main. Создайте карточку в {target_handoff} "
                    f"или используйте ветку {zone}/* с --cross-zone в согласованном PR."
                )
            else:
                parts.append(
                    f"Файл чужой зоны. Создайте карточку в {target_handoff} "
                    "или используйте --cross-zone в согласованном PR."
                )
        if has_pr:
            parts.append(
                f"Файл требует PR и не может быть опубликован напрямую в main; "
                f"используйте ветку {zone}/* (`git_sync.py sync --branch {zone}/<name>`)."
            )
        reason = " ".join(parts)

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "contract_files": contract_files,
        "foreign_files": foreign_files,
        "requires_review": requires_review,
        "reason": reason,
    }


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
# Subcommands: status, sync, publish, check-zone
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
    track_branch = args.branch or (branch if branch and branch != "HEAD" else "main")
    ahead, behind = _get_ahead_behind(repo_root, args.remote, track_branch)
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


def _merge_ref_or_abort(repo_root: Path, branch: str, target_ref: str) -> tuple[bool, bool, dict[str, Any] | None]:
    """Merge `target_ref` into current branch with `--no-edit`; abort cleanly on conflict.

    Returns `(ok, changed, conflict_or_error_payload)`.
    """
    head_before = _git_head_sha(repo_root)
    merge_proc = _run_git(["merge", "--no-edit", target_ref], repo_root, check=False)
    if merge_proc.returncode == 0:
        head_after = _git_head_sha(repo_root)
        return True, (head_after != head_before), None

    detail = (merge_proc.stderr or merge_proc.stdout or "").strip()
    if _is_merge_in_progress(repo_root) or "conflict" in detail.lower() or "automatic merge failed" in detail.lower():
        _run_git(["merge", "--abort"], repo_root, check=False)
        aborted = not _is_merge_in_progress(repo_root)
        return False, False, {
            "status": "conflict",
            "branch": branch,
            "target_ref": target_ref,
            "aborted": aborted,
            "detail": detail,
        }
    return False, False, {
        "status": "error",
        "branch": branch,
        "reason": f"git merge {target_ref} failed: {detail}",
    }


def cmd_sync(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    repo_err = _ensure_git_repo(repo_root)
    if repo_err:
        _emit({"status": "error", "reason": repo_err})
        return EXIT_ERROR

    branch = str(args.branch or "main").strip()
    remote = str(args.remote or "origin").strip()
    br_ok, _br_prefix, br_err = _validate_branch_name(branch)
    if not br_ok:
        _emit({"status": "error", "reason": br_err})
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

    remote_main_ref = f"refs/remotes/{remote}/main"
    if not _ref_exists(repo_root, remote_main_ref):
        _emit({"status": "error", "reason": f"Remote tracking branch `{remote}/main` not found."})
        return EXIT_ERROR

    # --- Branch `main`: rebase onto `<remote>/main` ---
    if branch == "main":
        cur_branch = _git_current_branch(repo_root)
        if cur_branch != "main":
            co_proc = _run_git(["checkout", "main"], repo_root, check=False)
            if co_proc.returncode != 0:
                detail = (co_proc.stderr or co_proc.stdout or "").strip()
                _emit({"status": "error", "reason": f"git checkout main failed: {detail}"})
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

    # --- Feature branch (`core/*` or `board/*`): create/checkout + merge `<remote>/<branch>` + merge `<remote>/main` ---
    local_exists = _ref_exists(repo_root, f"refs/heads/{branch}")
    remote_branch_ref = f"refs/remotes/{remote}/{branch}"
    remote_exists = _ref_exists(repo_root, remote_branch_ref)

    created = False
    merged_remote_branch = False
    merged_main = False

    if not local_exists and not remote_exists:
        # Step 1: branch does not exist locally or remotely -> create from `<remote>/main`
        co_proc = _run_git(["checkout", "-b", branch, f"{remote}/main"], repo_root, check=False)
        if co_proc.returncode != 0:
            detail = (co_proc.stderr or co_proc.stdout or "").strip()
            _emit({"status": "error", "reason": f"git checkout -b {branch} {remote}/main failed: {detail}"})
            return EXIT_ERROR
        created = True
    elif not local_exists and remote_exists:
        # Step 2: branch exists only on remote -> create local tracking branch from `<remote>/<branch>`
        co_proc = _run_git(["checkout", "-b", branch, f"{remote}/{branch}"], repo_root, check=False)
        if co_proc.returncode != 0:
            detail = (co_proc.stderr or co_proc.stdout or "").strip()
            _emit({"status": "error", "reason": f"git checkout -b {branch} {remote}/{branch} failed: {detail}"})
            return EXIT_ERROR
        created = True
    else:
        # Branch exists locally -> switch to it if needed
        cur_branch = _git_current_branch(repo_root)
        if cur_branch != branch:
            co_proc = _run_git(["checkout", branch], repo_root, check=False)
            if co_proc.returncode != 0:
                detail = (co_proc.stderr or co_proc.stdout or "").strip()
                _emit({"status": "error", "reason": f"git checkout {branch} failed: {detail}"})
                return EXIT_ERROR
        # Step 3: branch exists both locally and remotely -> merge `<remote>/<branch>` first
        if remote_exists:
            ok_rb, chg_rb, err_rb = _merge_ref_or_abort(repo_root, branch, f"{remote}/{branch}")
            if not ok_rb and err_rb is not None:
                _emit(err_rb)
                return EXIT_CONFLICT if err_rb.get("status") == "conflict" else EXIT_ERROR
            merged_remote_branch = chg_rb

    # Step 4: merge `<remote>/main` (no-op if freshly branched from `<remote>/main`)
    if not (created and not remote_exists):
        ok_m, chg_m, err_m = _merge_ref_or_abort(repo_root, branch, f"{remote}/main")
        if not ok_m and err_m is not None:
            _emit(err_m)
            return EXIT_CONFLICT if err_m.get("status") == "conflict" else EXIT_ERROR
        merged_main = chg_m

    _emit({
        "status": "ok",
        "branch": branch,
        "created": created,
        "merged_remote_branch": merged_remote_branch,
        "merged_main": merged_main,
        "head_sha": _git_head_sha(repo_root),
    })
    return EXIT_OK


def cmd_publish(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    repo_err = _ensure_git_repo(repo_root)
    if repo_err:
        _emit({"status": "error", "reason": repo_err})
        return EXIT_ERROR

    zone = str(args.zone or "").strip()
    if zone not in VALID_ZONES:
        _emit({"status": "error", "reason": f"Invalid or missing --zone `{zone}` (expected one of {VALID_ZONES})."})
        return EXIT_ERROR

    branch = str(args.branch or "main").strip()
    remote = str(args.remote or "origin").strip()
    cross_zone = bool(args.cross_zone)

    br_ok, br_prefix, br_err = _validate_branch_name(branch)
    if not br_ok:
        _emit({"status": "error", "reason": br_err})
        return EXIT_ERROR

    is_main = branch == "main"
    if is_main and cross_zone:
        _emit({"status": "error", "reason": "`--cross-zone` is not allowed on `main`; use a `core/*` or `board/*` PR branch."})
        return EXIT_ERROR

    if not is_main and br_prefix != zone:
        _emit({
            "status": "error",
            "reason": f"Branch prefix `{br_prefix}/*` does not match `--zone {zone}` (branch: `{branch}`).",
        })
        return EXIT_ERROR

    cur_branch = _git_current_branch(repo_root)
    if cur_branch != branch:
        _emit({
            "status": "error",
            "reason": (
                f"Current branch is `{cur_branch}`, expected `{branch}`. "
                f"Run `git_sync.py sync" + (f" --branch {branch}`" if not is_main else "`") + " or pass `--branch` explicitly."
            ),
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
            "zone": zone,
            "branch": branch,
            "committed": False,
            "pushed": False,
            "staged_files": [],
        })
        return EXIT_OK

    # Step 4 & 5: Load ownership map from `<remote>/main` (working-tree fallback for bootstrap)
    # and verify BOTH requested files and existing local commits (`<remote>/main...HEAD`) BEFORE `git add`.
    remote_main = f"{remote}/main"
    try:
        ownership_rules, map_source = load_ownership_map(
            repo_root,
            ref=remote_main,
            allow_working_tree_fallback=True,
        )
    except ValueError as exc:
        _emit({"status": "error", "reason": str(exc)})
        return EXIT_ERROR

    files_to_check: list[tuple[str, str]] = [(f, "requested") for f in target_files]
    if _ref_exists(repo_root, f"refs/remotes/{remote}/main") and _git_head_sha(repo_root) is not None:
        existing_commit_files = _get_three_dot_diff_files(repo_root, remote_main)
        for ef in existing_commit_files:
            if ef not in validated_set:
                files_to_check.append((ef, "existing_commit"))

    zone_eval = evaluate_zone_files(
        ownership_rules,
        zone=zone,
        is_main=is_main,
        cross_zone=cross_zone,
        files_with_source=files_to_check,
        workflow_mode=WORKFLOW_MODE,
    )
    if not zone_eval["ok"]:
        _emit({
            "status": "zone_violation",
            "zone": zone,
            "branch": branch,
            "map_source": map_source,
            "violations": zone_eval["violations"],
            "reason": zone_eval["reason"],
        })
        return EXIT_ZONE_VIOLATION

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
            "zone": zone,
            "branch": branch,
            "map_source": map_source,
            "contract_files": zone_eval["contract_files"],
            "requires_review": zone_eval["requires_review"],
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
        if is_main:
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
                        "zone": zone,
                        "branch": branch,
                        "map_source": map_source,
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
                        "zone": zone,
                        "branch": branch,
                        "map_source": map_source,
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
                            "zone": zone,
                            "branch": branch,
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
                        "zone": zone,
                        "branch": branch,
                        "committed": True,
                        "pushed": False,
                        "aborted": aborted,
                        "retries": retries,
                        "commit_sha": _git_head_sha(repo_root),
                        "staged_files": staged,
                        "detail": detail,
                    })
                    return EXIT_CONFLICT
        else:
            # Feature branch: direct push without rebase or force push
            push_proc = _run_git(["push", "-u", remote, branch], repo_root, check=False)
            if push_proc.returncode != 0:
                err_text = (push_proc.stderr or push_proc.stdout or "").strip()
                _emit({
                    "status": "error",
                    "zone": zone,
                    "branch": branch,
                    "map_source": map_source,
                    "committed": True,
                    "pushed": False,
                    "retries": 0,
                    "commit_sha": _git_head_sha(repo_root),
                    "staged_files": staged,
                    "reason": (
                        f"git push -u {remote} {branch} failed (run `git_sync.py sync --branch {branch}` "
                        f"if remote branch moved ahead): {err_text}"
                    ),
                })
                return EXIT_ERROR
            pushed = True

    _emit({
        "status": "ok",
        "zone": zone,
        "branch": branch,
        "map_source": map_source,
        "contract_files": zone_eval["contract_files"],
        "requires_review": zone_eval["requires_review"],
        "committed": True,
        "pushed": pushed,
        "retries": retries,
        "commit_sha": _git_head_sha(repo_root),
        "staged_files": staged,
    })
    return EXIT_OK


def cmd_check_zone(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    repo_err = _ensure_git_repo(repo_root)
    if repo_err:
        _emit({"status": "error", "reason": repo_err})
        return EXIT_ERROR

    zone = str(args.zone or "").strip()
    if zone not in VALID_ZONES:
        _emit({"status": "error", "reason": f"Invalid or missing --zone `{zone}` (expected one of {VALID_ZONES})."})
        return EXIT_ERROR

    base_ref = str(args.base or "origin/main").strip()
    if not _ref_exists(repo_root, base_ref):
        _emit({"status": "error", "reason": f"Base ref `{base_ref}` not found."})
        return EXIT_ERROR

    try:
        ownership_rules, map_source = load_ownership_map(
            repo_root,
            ref=base_ref,
            allow_working_tree_fallback=False,
        )
    except ValueError as exc:
        _emit({"status": "error", "reason": str(exc)})
        return EXIT_ERROR

    diff_files = _get_three_dot_diff_files(repo_root, base_ref)
    zone_eval = evaluate_zone_files(
        ownership_rules,
        zone=zone,
        is_main=False,
        cross_zone=bool(args.cross_zone),
        files_with_source=[(f, "branch_diff") for f in diff_files],
        workflow_mode=WORKFLOW_MODE,
    )

    if not zone_eval["ok"]:
        _emit({
            "status": "zone_violation",
            "zone": zone,
            "base": base_ref,
            "map_source": map_source,
            "checked_files": diff_files,
            "contract_files": zone_eval["contract_files"],
            "requires_review": zone_eval["requires_review"],
            "violations": zone_eval["violations"],
            "reason": zone_eval["reason"],
        })
        return EXIT_ZONE_VIOLATION

    _emit({
        "status": "ok",
        "zone": zone,
        "base": base_ref,
        "map_source": map_source,
        "checked_files": diff_files,
        "contract_files": zone_eval["contract_files"],
        "requires_review": zone_eval["requires_review"],
        "violations": [],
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
    sp_status.add_argument("--branch", default=None, help="Target branch for ahead/behind (defaults to current branch or main)")
    sp_status.set_defaults(func=cmd_status)

    sp_sync = sub.add_parser(
        "sync",
        help="Verify clean tree, fetch remote, and sync `main` (rebase) or `core/*`/`board/*` (merge).",
    )
    sp_sync.add_argument("--repo-root", default=argparse.SUPPRESS, help="Path to auctioneer repo root")
    sp_sync.add_argument("--remote", default="origin", help="Remote name (default: origin)")
    sp_sync.add_argument("--branch", default="main", help="Target branch: `main`, `core/*`, or `board/*` (default: main)")
    sp_sync.set_defaults(func=cmd_sync)

    sp_pub = sub.add_parser(
        "publish",
        help="Validate ownership zone rules, stage exact files, commit, and push.",
    )
    sp_pub.add_argument("--repo-root", default=argparse.SUPPRESS, help="Path to auctioneer repo root")
    sp_pub.add_argument("--zone", required=True, choices=VALID_ZONES, help="Caller ownership zone (`core` or `board`; required)")
    sp_pub.add_argument("--cross-zone", action="store_true", help="Allow foreign-zone files in a coordinated PR branch (forbidden on `main`)")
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
    sp_pub.add_argument("--branch", default="main", help="Target branch: `main`, `core/*`, or `board/*` (default: main)")
    sp_pub.add_argument("--no-push", action="store_true", help="Commit locally without pushing to remote")
    sp_pub.add_argument("--max-retries", type=int, default=3, help="Push retries on non-fast-forward on `main` (default: 3)")
    sp_pub.set_defaults(func=cmd_publish)

    sp_chk = sub.add_parser(
        "check-zone",
        help="Read-only zone validation for `<base>...HEAD` (PR branch rules).",
    )
    sp_chk.add_argument("--repo-root", default=argparse.SUPPRESS, help="Path to auctioneer repo root")
    sp_chk.add_argument("--zone", required=True, choices=VALID_ZONES, help="Zone to validate (`core` or `board`; required)")
    sp_chk.add_argument("--base", default="origin/main", help="Base ref for map & three-dot diff (default: origin/main)")
    sp_chk.add_argument("--cross-zone", action="store_true", help="Allow foreign-zone files (e.g. PR labeled `cross-zone`)")
    sp_chk.set_defaults(func=cmd_check_zone)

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
