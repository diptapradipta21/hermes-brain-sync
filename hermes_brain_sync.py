#!/usr/bin/env python3
"""
hermes_brain_sync — Zero-Token Bi-Directional Memory & Skill Mirror for AI Agents.
Syncs local agent memories, learned skills, and custom scripts into a Git-backed Obsidian Vault.
Supports sync (agent -> vault), restore (vault -> agent), mirror pruning (--prune), dry-run, and JSON telemetry.
"""

import argparse
import fnmatch
import json
import shutil
import subprocess
import sys
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_EXCLUDES = [
    "*.lock", "*.tmp", ".git", "__pycache__",
    "node_modules", ".cache", "*.pyc", ".DS_Store"
]


__version__ = "1.3.0"

SYNC_CATEGORIES = ("memories", "skills", "scripts")


def resolve_categories(raw):
    """Normalise --categories input into an ordered, de-duplicated list.

    Accepts repeated flags and comma-separated values. Raises ValueError for an
    unknown category or an empty selection so a typo cannot silently sync nothing.
    """
    if not raw:
        return list(SYNC_CATEGORIES)

    chosen = []
    for chunk in raw:
        for name in str(chunk).split(","):
            name = name.strip().lower()
            if not name:
                continue
            if name not in SYNC_CATEGORIES:
                raise ValueError(
                    "unknown category %r; choose from %s" % (name, ", ".join(SYNC_CATEGORIES))
                )
            if name not in chosen:
                chosen.append(name)
    if not chosen:
        raise ValueError("--categories needs at least one of: %s" % ", ".join(SYNC_CATEGORIES))
    return chosen


def validate_sync_folder(sync_folder: str) -> Optional[str]:
    """Return an error message if sync_folder could escape the vault, else None."""
    name = (sync_folder or "").strip()
    if not name:
        return "sync folder name must not be empty"
    path = Path(name)
    if path.is_absolute() or ".." in path.parts:
        return f"sync folder must be a relative path inside the vault, got: {sync_folder}"
    return None


def run_cmd(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 120) -> Tuple[bool, str, str]:
    """Run a command without a shell. A hung git remote must not freeze the cron run."""
    try:
        res = subprocess.run(cmd, cwd=cwd, shell=False, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "", f"command timed out after {timeout}s: {cmd[0]}"
    return res.returncode == 0, res.stdout.strip(), res.stderr.strip()


def is_excluded(rel_path: Path, exclude_patterns: List[str]) -> bool:
    """Return True if rel_path matches any exclusion glob pattern or directory segment."""
    posix_rel = rel_path.as_posix()
    name = rel_path.name
    for pat in exclude_patterns:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(posix_rel, pat):
            return True
        if any(fnmatch.fnmatch(part, pat) for part in rel_path.parts):
            return True
    return False


def collect_files(source_dir: Path, exclude_patterns: List[str]) -> List[Path]:
    """Collect relative file paths from source_dir, filtering out exclusion patterns."""
    if not source_dir.exists():
        return []
    collected: List[Path] = []
    for item in sorted(source_dir.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(source_dir)
        if not is_excluded(rel, exclude_patterns):
            collected.append(rel)
    return collected


def _same_file(src: Path, dst: Path) -> bool:
    """True when dst already matches src in size and mtime (cheap copy skip)."""
    try:
        a, b = src.stat(), dst.stat()
    except OSError:
        return False
    return a.st_size == b.st_size and a.st_mtime_ns == b.st_mtime_ns


def mirror_directory(
    src: Path,
    dst: Path,
    exclude_patterns: List[str],
    dry_run: bool = False,
    prune: bool = False,
    max_prune: Optional[int] = None,
) -> Dict[str, Any]:
    """Mirror files from src to dst and return copy statistics.

    processed counts every source file considered, copied the files actually
    written, skipped the ones already identical (size and mtime), and pruned the
    destination files removed because the source dropped them. pruned_files
    lists those removals as posix paths so a dry run can show exactly what a
    real prune would delete.

    Pruning never runs for a category whose source directory is missing, which
    guards the vault copy when --agent-root is misconfigured or a brand new
    agent has no such folder yet. max_prune refuses the whole prune before any
    deletion when more than that many files would go, reporting prune_error so
    a typo cannot mass-delete the mirror.
    """
    src_exists = src.exists()
    rel_files = collect_files(src, exclude_patterns) if src_exists else []
    src_set = set(rel_files)
    stats: Dict[str, Any] = {
        "processed": 0,
        "copied": 0,
        "skipped": 0,
        "pruned": 0,
        "pruned_files": [],
        "prune_guarded": False,
        "prune_error": None,
    }

    for rel in rel_files:
        stats["processed"] += 1
        src_file = src / rel
        dst_file = dst / rel
        if dst_file.exists() and _same_file(src_file, dst_file):
            stats["skipped"] += 1
            continue
        if not dry_run:
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
        stats["copied"] += 1

    if prune and dst.exists():
        if not src_exists:
            stats["prune_guarded"] = True
        else:
            stale = [rel for rel in collect_files(dst, [".git"]) if rel not in src_set]
            if max_prune is not None and len(stale) > max_prune:
                stats["prune_error"] = (
                    "Refusing to prune %d file(s) in %s; --max-prune is %d"
                    % (len(stale), dst, max_prune)
                )
                return stats
            for dst_rel in stale:
                stats["pruned"] += 1
                stats["pruned_files"].append(dst_rel.as_posix())
                if not dry_run:
                    (dst / dst_rel).unlink()
            # Files removed above can leave empty category folders behind.
            if not dry_run:
                for folder in sorted((p for p in dst.rglob("*") if p.is_dir()),
                                     key=lambda p: len(p.parts), reverse=True):
                    try:
                        folder.rmdir()
                    except OSError:
                        pass

    return stats

def detect_git_branch(repo_path: Path) -> str:
    ok, out, _ = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_path)
    if ok and out and out != "HEAD":
        return out
    return "main"


def sync_brain(
    agent_root: str,
    vault_dir: str,
    sync_folder: str = "_Agent_Sync",
    auto_push: bool = False,
    restore: bool = False,
    dry_run: bool = False,
    prune: bool = False,
    custom_excludes: Optional[List[str]] = None,
    commit_msg: Optional[str] = None,
    output_json: bool = False,
    categories: Optional[List[str]] = None,
    max_prune: Optional[int] = None,
) -> Dict[str, Any]:
    try:
        selected_categories = resolve_categories(categories)
    except ValueError as exc:
        msg = "Invalid --categories: %s" % exc
        if not output_json:
            print("[!] Error: " + msg, file=sys.stderr)
        return {
            "status": "error",
            "mode": "restore" if restore else "sync",
            "error": msg,
            "counts": {"memories": 0, "skills": 0, "scripts": 0, "total": 0,
                       "copied": 0, "skipped": 0},
            "pruned": 0,
            "pruned_files": [],
            "prune_guarded": [],
            "git_pushed": False,
            "git_output": None,
        }

    folder_error = validate_sync_folder(sync_folder)
    if folder_error:
        msg = f"Invalid --sync-folder: {folder_error}"
        if not output_json:
            print(f"[!] Error: {msg}", file=sys.stderr)
        return {
            "status": "error",
            "mode": "restore" if restore else "sync",
            "error": msg,
            "counts": {"memories": 0, "skills": 0, "scripts": 0, "total": 0,
                       "copied": 0, "skipped": 0},
            "pruned_files": [],
            "pruned": 0,
            "git_pushed": False,
            "git_output": None,
        }

    agent_path = Path(agent_root).resolve()
    vault_path = Path(vault_dir).resolve()
    sync_path = vault_path / sync_folder

    excludes = list(DEFAULT_EXCLUDES)
    if custom_excludes:
        excludes.extend(custom_excludes)

    result: Dict[str, Any] = {
        "status": "success",
        "mode": "restore" if restore else "sync",
        "agent_root": str(agent_path),
        "vault_dir": str(vault_path),
        "sync_dir": str(sync_path),
        "dry_run": dry_run,
        "prune": prune,
        "categories": selected_categories,
        "counts": {"memories": 0, "skills": 0, "scripts": 0, "total": 0,
                   "copied": 0, "skipped": 0},
        "pruned": 0,
        "pruned_files": [],
        "prune_guarded": [],
        "git_pushed": False,
        "git_output": None,
        "error": None,
    }

    if not agent_path.exists() or not agent_path.is_dir():
        result["status"] = "error"
        result["error"] = f"Agent root is not a directory: {agent_path}"
        if not output_json:
            print("[!] Error: " + result["error"], file=sys.stderr)
        return result

    if vault_path.exists() and not vault_path.is_dir():
        result["status"] = "error"
        result["error"] = f"Vault path is not a directory: {vault_path}"
        if not output_json:
            print("[!] Error: " + result["error"], file=sys.stderr)
        return result

    if restore:
        src_base = sync_path
        dst_base = agent_path
        if not src_base.exists():
            result["status"] = "error"
            result["error"] = f"Vault sync folder does not exist: {sync_path}"
            if not output_json:
                print(f"[!] Error: {result['error']}", file=sys.stderr)
            return result
    else:
        src_base = agent_path
        dst_base = sync_path

    if not output_json:
        action_verb = "Restoring" if restore else "Starting agent brain synchronization"
        dry_str = " (DRY-RUN)" if dry_run else ""
        print(f"[*] {action_verb}{dry_str}...")
        print(f"    Source: {src_base}")
        print(f"    Target: {dst_base}")

    total_cnt = 0
    total_pruned = 0
    for cat in selected_categories:
        src_cat = src_base / cat
        dst_cat = dst_base / cat
        stats = mirror_directory(
            src_cat, dst_cat, excludes, dry_run=dry_run, prune=prune,
            max_prune=max_prune,
        )
        if stats.get("prune_error"):
            result["status"] = "error"
            result["error"] = stats["prune_error"]
            if not output_json:
                print("[!] Error: " + stats["prune_error"], file=sys.stderr)
            return result
        if stats.get("prune_guarded"):
            result["prune_guarded"].append(cat)
            if not output_json:
                print("  -> %s: prune skipped (source folder missing)." % cat.capitalize())
        result["counts"][cat] = stats["processed"]
        result["counts"]["copied"] += stats["copied"]
        result["counts"]["skipped"] += stats["skipped"]
        total_cnt += stats["processed"]
        total_pruned += stats["pruned"]
        result["pruned_files"].extend(cat + "/" + rel for rel in stats["pruned_files"])
        if not output_json and (stats["processed"] > 0 or stats["pruned"] > 0):
            if dry_run and stats["copied"]:
                label = "would copy"
            elif stats["copied"]:
                label = "new or changed"
            else:
                label = "no changes"
            prune_info = (", %d pruned" % stats["pruned"]) if stats["pruned"] > 0 else ""
            print("  -> %s: %d file(s), %d %s%s." % (
                cat.capitalize(), stats["processed"], stats["copied"], label, prune_info))
            if dry_run and stats["pruned_files"]:
                for rel in stats["pruned_files"][:20]:
                    print("     would prune: %s/%s" % (cat, rel))

    result["counts"]["total"] = total_cnt
    result["pruned"] = total_pruned

    # Git Versioning (only forward sync, non-dry-run, auto_push requested)
    if not restore and auto_push and not dry_run and (vault_path / ".git").exists():
        if not output_json:
            print("  -> Updating Git repository...")
        branch = detect_git_branch(vault_path)
        has_remote, remotes, _ = run_cmd(["git", "remote"], cwd=vault_path)
        if has_remote and "origin" in remotes.splitlines():
            pull_ok, _, pull_err = run_cmd(
                ["git", "pull", "--rebase", "origin", branch], cwd=vault_path
            )
            if not pull_ok and "couldn't find remote ref" not in pull_err.lower():
                result["status"] = "error"
                result["error"] = f"Git pull --rebase failed: {pull_err}"
                if not output_json:
                    print(f"  [!] {result['error']}", file=sys.stderr)
                return result

        add_ok, _, add_err = run_cmd(["git", "add", "--", sync_folder], cwd=vault_path)
        if not add_ok:
            result["status"] = "error"
            result["error"] = f"Git add failed: {add_err}"
            if not output_json:
                print(f"  [!] {result['error']}", file=sys.stderr)
            return result

        _, out, _ = run_cmd(["git", "status", "--porcelain", "--", sync_folder], cwd=vault_path)
        if out:
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
            msg = commit_msg or f"chore(sync): automated brain mirror {now_iso}"
            c_ok, _, c_err = run_cmd(["git", "commit", "-m", msg], cwd=vault_path)
            if not c_ok:
                result["status"] = "error"
                result["error"] = f"Git commit failed: {c_err}"
                if not output_json:
                    print(f"  [!] {result['error']}", file=sys.stderr)
                return result

            p_ok, p_out, p_err = run_cmd(["git", "push", "origin", branch], cwd=vault_path)
            result["git_pushed"] = p_ok
            result["git_output"] = p_out if p_ok else p_err
            if not p_ok:
                result["status"] = "error"
                result["error"] = f"Git push failed: {p_err}"
            if not output_json:
                if p_ok:
                    print("  [✓] Successfully committed and pushed to remote Git repository.")
                else:
                    print(f"  [!] Git push error: {p_err}", file=sys.stderr)
        else:
            result["git_pushed"] = False
            result["git_output"] = "clean"
            if not output_json:
                print("  [✓] Vault already up-to-date. No diff detected.")
    elif not output_json:
        print("  [✓] Mirror operation finished successfully.")

    return result


def main() -> None:
    logger = logging.getLogger("hermes-brain-sync")
    logger.addHandler(logging.StreamHandler())
    parser = argparse.ArgumentParser(
        description="Hermes Brain Sync: Automated Git/Obsidian bi-directional mirror for AI agents."
    )
    parser.add_argument("--version", action="version", version=f"hermes-brain-sync {__version__}")
    parser.add_argument("--agent-root", default=".", help="Path to AI agent working directory (default: current dir)")
    parser.add_argument("--vault", required=True, help="Path to your Obsidian Vault directory")
    parser.add_argument("--sync-folder", default="_Agent_Sync", help="Subfolder name inside vault (default: _Agent_Sync)")
    parser.add_argument("--push", action="store_true", help="Automatically commit and git push changes to remote")
    parser.add_argument("--restore", action="store_true", help="Reverse sync: Restore brain from vault into agent-root")
    parser.add_argument("--dry-run", action="store_true", help="Preview sync actions without modifying filesystem or Git")
    parser.add_argument("--prune", action="store_true", help="Prune stale files in destination not present in source")
    parser.add_argument("--exclude", action="append", default=[], help="Additional glob pattern to exclude (repeatable)")
    parser.add_argument(
        "--categories", action="append", default=[],
        help="Comma-separated subset of memories,skills,scripts to mirror (default: all)",
    )
    parser.add_argument("--max-prune", type=int, default=None, metavar="N", help="Abort without deleting if --prune would remove more than N files")
    parser.add_argument("--commit-msg", default=None, help="Custom commit message for Git versioning")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON summary")

    args = parser.parse_args()
    if args.max_prune is not None and args.max_prune < 0:
        parser.error("--max-prune must be zero or greater")
    if args.push and args.restore:
        parser.error("--push only applies to forward sync; --restore writes back into the agent root")
    res = sync_brain(
        agent_root=args.agent_root,
        vault_dir=args.vault,
        sync_folder=args.sync_folder,
        auto_push=args.push,
        restore=args.restore,
        dry_run=args.dry_run,
        prune=args.prune,
        custom_excludes=args.exclude,
        commit_msg=args.commit_msg,
        output_json=args.json,
        categories=args.categories,
        max_prune=args.max_prune,
    )

    if args.json:
        print(json.dumps(res, indent=2))

    sys.exit(0 if res.get("status") == "success" else 1)


if __name__ == "__main__":
    main()
