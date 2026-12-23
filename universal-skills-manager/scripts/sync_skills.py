#!/usr/bin/env python3
"""
Skill Sync Status Reporter

A read-only diagnostic tool that detects installed AI tools, inventories skills
across them, compares content via hashes, and outputs a sync status report.

This script never creates, modifies, or deletes any files. All write operations
(copy, overwrite, deploy) are performed by the calling agent with explicit user
approval -- never by this script.

Usage:
    python3 sync_skills.py
    python3 sync_skills.py --skill code-review
    python3 sync_skills.py --project-dir /path/to/project
    python3 sync_skills.py --json
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

if sys.platform == "win32" and not os.environ.get("PYTHONIOENCODING"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

VERSION = "2.1.0"

# ============================================================================
# Tool Registry
#
# Gemini CLI (v0.30+) reads both ~/.agents/skills/ and ~/.gemini/skills/, with
# .agents/ taking precedence.
# OpenAI Codex reads BOTH ~/.agents/skills and $CODEX_HOME/skills (default
# ~/.codex/skills). Its source calls the second one deprecated:
#   github.com/openai/codex  codex-rs/ext/skills/src/host_roots.rs
# So one entry at ~/.agents/skills serves both tools, and a skill that is also
# in ~/.codex/skills is a duplicate. See find_codex_duplicates().
# ============================================================================

TOOLS = [
    {
        "id": "gemini-cli",
        "name": "Gemini CLI / Codex",
        "user_path": "~/.agents/skills",
        "project_path": ".agents/skills",
    },
    {
        "id": "antigravity",
        "name": "Google Antigravity",
        "user_path": "~/.gemini/antigravity/skills",
        "project_path": ".antigravity/extensions",
    },
    {
        "id": "antigravity-cli",
        "name": "Google Antigravity CLI",
        "user_path": "~/.gemini/antigravity-cli/skills",
        "project_path": ".agents/skills",
    },
    {
        "id": "opencode",
        "name": "OpenCode",
        "user_path": "~/.config/opencode/skills",
        "project_path": ".opencode/skills",
    },
    {
        "id": "openclaw",
        "name": "OpenClaw",
        "user_path": "~/.openclaw/workspace/skills",
        "project_path": ".openclaw/skills",
    },
    {
        "id": "alef-agent",
        "name": "Alef Agent",
        "user_path": "~/.alef-agent/workspace/skills",
        "project_path": "",
        "frontmatter_extras": {"type": "tool", "status": "approved"},
    },
    {
        "id": "claude-code",
        "name": "Claude Code",
        "user_path": "~/.claude/skills",
        "project_path": ".claude/skills",
    },
    {
        "id": "goose",
        "name": "block/goose",
        "user_path": "~/.config/goose/skills",
        "project_path": ".goose/agents",
    },
    {
        "id": "roo-code",
        "name": "Roo Code",
        "user_path": "~/.roo/skills",
        "project_path": ".roo/skills",
    },
    {
        "id": "cursor",
        "name": "Cursor",
        "user_path": "~/.cursor/skills",
        "project_path": ".cursor/skills",
    },
    {
        "id": "cline",
        "name": "Cline",
        "user_path": "~/.cline/skills",
        "project_path": ".cline/skills",
    },
    {
        "id": "hermes",
        "name": "Hermes Agent",
        "user_path": "~/.hermes/skills",
        "project_path": ".hermes/skills",
        "env_override": "HERMES_HOME",
    },
]


# ============================================================================
# Hashing Utilities
# ============================================================================

def file_hash(file_path: Path) -> str:
    """Calculate SHA-256 hash of a file for comparison."""
    hasher = hashlib.sha256()
    with open(file_path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


# Files that are not part of a skill's payload and must never affect sync status.
#
# Without this, any skill kept as a git checkout (the canonical copies usually are)
# hashes its entire .git directory and can therefore never match a deployed copy,
# and a single macOS .DS_Store reports a false conflict on skills whose SKILL.md is
# byte-identical. Observed 2026-08-29 on my-voice: identical SKILL.md in all six
# locations, reported as "CONFLICT: 3 distinct versions".
IGNORED_NAMES = {'.DS_Store', 'Thumbs.db', '.gitignore', '.gitattributes'}
IGNORED_DIRS = {'.git', '__pycache__', '.pytest_cache', 'node_modules', '.claude'}
# Local settings that belong to the user. Changing them is not tampering.
USER_CONFIG_NAMES = {'config.json', '.env'}


def is_payload_file(rel_path: Path) -> bool:
    """True if this path counts as skill content for sync comparison."""
    if rel_path.name in IGNORED_NAMES:
        return False
    return not any(part in IGNORED_DIRS for part in rel_path.parts)


def directory_file_hashes(directory: Path) -> dict[str, str]:
    """
    Return a map of {relative_path: sha256_hash} for all files in directory.

    Symlinks, unreadable files, and non-payload files (see IGNORED_*) are skipped.
    """
    result = {}
    for file_path in sorted(directory.rglob('*')):
        if file_path.is_file() and not file_path.is_symlink():
            rel_path = file_path.relative_to(directory)
            if not is_payload_file(rel_path):
                continue
            try:
                result[rel_path.as_posix()] = file_hash(file_path)
            except OSError:
                continue
    return result


def _hash_without_tool_fields(skill_md: Path) -> Optional[str]:
    """
    Hash SKILL.md as it was before the installer added tool-specific fields.

    Some tools need extra frontmatter (see frontmatter_extras). Without this,
    their copies would be reported as out of sync forever.
    """
    try:
        text = skill_md.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    end = text.find("\n---", 3)
    if not text.startswith("---") or end == -1:
        return None
    head = text[:end]
    for tool in TOOLS:
        for key, value in tool.get("frontmatter_extras", {}).items():
            head = re.sub(rf"\n{re.escape(key)}: *{re.escape(value)}(?=\n|$)", "", head)
    return hashlib.sha256((head + text[end:]).encode("utf-8")).hexdigest()


def check_integrity(skill_dir: Path, file_hashes: dict[str, str], manifest: dict) -> str:
    """
    Compare a skill with what the installer recorded in skills.lock.json.

    Returns "ok", "modified", or "untracked" (not installed by this tool, or
    installed before per-file hashes were recorded).
    """
    entry = manifest.get(skill_dir.name)
    recorded = entry.get("files") if isinstance(entry, dict) else None
    if not isinstance(recorded, dict):
        return "untracked"

    def relevant(files):
        return {k: v for k, v in files.items() if k not in USER_CONFIG_NAMES and is_payload_file(Path(k))}

    return "ok" if relevant(recorded) == relevant(file_hashes) else "modified"


def read_manifest_skills(skills_dir: Path) -> dict:
    """Return the skills recorded in skills.lock.json, or {} if unavailable."""
    try:
        skills = json.loads((skills_dir / "skills.lock.json").read_text(encoding="utf-8"))["skills"]
        return skills if isinstance(skills, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def combine_hashes(file_hashes: dict[str, str]) -> str:
    """Hash a map of file hashes into one value."""
    entries = [f"{rel}:{fh}" for rel, fh in sorted(file_hashes.items())]
    return hashlib.sha256('\n'.join(entries).encode()).hexdigest()


def directory_hash(directory: Path) -> str:
    """
    Compute a composite hash for an entire directory.

    Hashes each file's relative path + content, then hashes the sorted list
    so that identical directory trees always produce the same result.
    Unreadable files are silently skipped.
    """
    return combine_hashes(directory_file_hashes(directory))


# ============================================================================
# Frontmatter Parsing
# ============================================================================

def parse_simple_yaml(yaml_str: str) -> dict:
    """
    Parse simple key: value YAML (no nested objects, no lists).
    Sufficient for extracting name/version from SKILL.md frontmatter.
    """
    result = {}
    for line in yaml_str.strip().split('\n'):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if ':' in line:
            key, value = line.split(':', 1)
            result[key.strip()] = value.strip().strip('"').strip("'")
    return result


def extract_frontmatter(skill_md: Path) -> dict:
    """Extract YAML frontmatter fields from a SKILL.md file."""
    try:
        content = skill_md.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return {}
    if not content.startswith('---'):
        return {}
    parts = content.split('---', 2)
    if len(parts) < 3:
        return {}
    try:
        return parse_simple_yaml(parts[1])
    except (ValueError, AttributeError):
        return {}


# ============================================================================
# Tool Detection
# ============================================================================

def resolve_tool_path(raw_path: str, home: Optional[Path] = None) -> Path:
    """
    Resolve a tool path, replacing ~ with the provided home directory.

    Accepting home as a parameter makes this testable without touching the
    real filesystem.
    """
    if home is not None:
        return home / (raw_path[2:] if raw_path.startswith("~/") else raw_path)
    return Path(raw_path).expanduser()


def detect_tools(
    home: Optional[Path] = None,
    project_dir: Optional[Path] = None,
) -> list[dict]:
    """
    Detect which AI tools are installed by probing for their skills directories.

    Returns a list of dicts with keys: id, name, scope, path (resolved Path).
    A tool is "detected" if its skills directory exists.
    """
    detected = []
    for tool in TOOLS:
        env_var = tool.get("env_override")
        env_val = os.environ.get(env_var) if env_var and home is None else None
        if env_val:
            user_dir = Path(env_val) / "skills"
        else:
            user_dir = resolve_tool_path(tool["user_path"], home)
        if user_dir.is_dir():
            detected.append({
                "id": tool["id"],
                "name": tool["name"],
                "scope": "user",
                "path": user_dir,
            })
        if project_dir is not None and tool["project_path"]:
            proj_dir = project_dir / tool["project_path"]
            if proj_dir.is_dir():
                detected.append({
                    "id": tool["id"],
                    "name": tool["name"],
                    "scope": "project",
                    "path": proj_dir,
                })
    return detected


# ============================================================================
# Skill Inventory
# ============================================================================

def latest_mtime(directory: Path) -> Optional[float]:
    """Return the most recent mtime across a skill's payload files.

    Ignores the same non-payload files as directory_file_hashes: a `git fetch`
    touching .git, or Finder writing a .DS_Store, must not make a skill look
    newer than the copy that actually received an edit.
    """
    newest = None
    for file_path in directory.rglob('*'):
        if file_path.is_file() and not file_path.is_symlink():
            if not is_payload_file(file_path.relative_to(directory)):
                continue
            try:
                mt = file_path.stat().st_mtime
            except OSError:
                continue
            if newest is None or mt > newest:
                newest = mt
    return newest


def inventory_tool(tool_entry: dict) -> dict[str, dict]:
    """
    List all skills installed under a single tool's skills directory.

    Returns {skill_name: {path, hash, mtime, mtime_iso, version, name}}.
    A subdirectory counts as a skill if it contains a SKILL.md file.
    """
    skills = {}
    skills_dir = tool_entry["path"]
    if not skills_dir.is_dir():
        return skills

    manifest = read_manifest_skills(skills_dir)
    for child in sorted(skills_dir.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.exists():
            continue

        skill_name = child.name
        fm = extract_frontmatter(skill_md)
        mtime = latest_mtime(child)
        mtime_iso = (
            datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
            if mtime else None
        )
        file_hashes = directory_file_hashes(child)
        integrity = check_integrity(child, file_hashes, manifest)
        file_hashes["SKILL.md"] = _hash_without_tool_fields(skill_md) or file_hashes.get("SKILL.md", "")

        skills[skill_name] = {
            "path": str(child),
            "hash": combine_hashes(file_hashes),
            "integrity": integrity,
            "file_hashes": file_hashes,
            "file_count": len(file_hashes),
            "mtime": mtime,
            "mtime_iso": mtime_iso,
            "version": fm.get("version"),
            "name": fm.get("name", skill_name),
        }
    return skills


def build_inventory(detected_tools: list[dict]) -> dict:
    """
    Build a unified inventory of all skills across all detected tools.

    Returns:
        {
            "skill-name": {
                "tool-id:scope": { path, hash, mtime, mtime_iso, version, name, tool_name },
                ...
            },
            ...
        }
    """
    inventory = {}
    for tool_entry in detected_tools:
        tool_key = f"{tool_entry['id']}:{tool_entry['scope']}"
        skills = inventory_tool(tool_entry)
        for skill_name, info in skills.items():
            if skill_name not in inventory:
                inventory[skill_name] = {}
            info["tool_name"] = tool_entry["name"]
            info["tool_id"] = tool_entry["id"]
            info["scope"] = tool_entry["scope"]
            inventory[skill_name][tool_key] = info
    return inventory


# ============================================================================
# Comparison
# ============================================================================

def compare_file_hashes(a: dict[str, str], b: dict[str, str]) -> dict:
    """
    Compare per-file hash maps from two skill directories.

    Returns {"added": [...], "removed": [...], "modified": [...]}.
    Perspective is a→b: "added" means in b but not a, "removed" means in a but not b.
    """
    a_set = set(a.keys())
    b_set = set(b.keys())
    return {
        "added": sorted(b_set - a_set),
        "removed": sorted(a_set - b_set),
        "modified": sorted(f for f in a_set & b_set if a[f] != b[f]),
    }


def compare_inventory(inventory: dict) -> list[dict]:
    """
    Compare each skill across its installed locations.

    Returns a list of skill status dicts:
        {
            "skill": skill name,
            "status": "in_sync" | "out_of_sync" | "conflict" | "single",
            "locations": [ { tool_key, tool_name, scope, path, hash, file_count, mtime_iso, version, is_newest } ],
            "newest_tool_key": tool_key of the newest copy (by mtime),
            "file_diff": {tool_key: {added, removed, modified}} (vs newest, only for out_of_sync/conflict),
        }

    Status meanings:
        in_sync     — all locations have identical content
        out_of_sync — exactly 2 distinct versions (clear newest/stale)
        conflict    — 3+ distinct versions across locations (multi-way divergence)
        single      — skill exists in only one tool
    """
    results = []
    for skill_name in sorted(inventory.keys()):
        locations_map = inventory[skill_name]
        locations = []
        for tool_key, info in sorted(locations_map.items()):
            locations.append({
                "tool_key": tool_key,
                "tool_name": info["tool_name"],
                "tool_id": info["tool_id"],
                "scope": info["scope"],
                "path": info["path"],
                "hash": info["hash"],
                "file_hashes": info.get("file_hashes", {}),
                "file_count": info.get("file_count", 0),
                "mtime": info["mtime"],
                "mtime_iso": info["mtime_iso"],
                "version": info["version"],
                "integrity": info.get("integrity", "untracked"),
                "is_newest": False,
            })

        if len(locations) < 2:
            results.append({
                "skill": skill_name,
                "status": "single",
                "locations": locations,
                "newest_tool_key": locations[0]["tool_key"] if locations else None,
                "file_diff": {},
            })
            continue

        hashes = {loc["hash"] for loc in locations}
        if len(hashes) == 1:
            status = "in_sync"
        elif len(hashes) >= 3:
            status = "conflict"
        else:
            status = "out_of_sync"

        newest_loc = max(locations, key=lambda x: x["mtime"] or 0)
        newest_loc["is_newest"] = True

        file_diff = {}
        if status in ("out_of_sync", "conflict"):
            newest_files = newest_loc["file_hashes"]
            for loc in locations:
                if loc["tool_key"] != newest_loc["tool_key"]:
                    file_diff[loc["tool_key"]] = compare_file_hashes(
                        newest_files, loc["file_hashes"]
                    )

        results.append({
            "skill": skill_name,
            "status": status,
            "locations": locations,
            "newest_tool_key": newest_loc["tool_key"],
            "file_diff": file_diff,
        })
    return results


# ============================================================================
# Codex duplicates
# ============================================================================

def codex_skills_dir(home: Optional[Path] = None) -> Path:
    """The deprecated Codex skills folder ($CODEX_HOME/skills)."""
    codex_home = os.environ.get("CODEX_HOME") if home is None else None
    return (Path(codex_home).expanduser() if codex_home else (home or Path.home()) / ".codex") / "skills"


def find_codex_duplicates(home: Optional[Path] = None) -> list[dict]:
    """
    Find skills that Codex sees twice: in ~/.codex/skills and ~/.agents/skills.

    Skills that exist only in ~/.codex/skills still work and are not listed.
    """
    old_dir, new_dir = codex_skills_dir(home), (home or Path.home()) / ".agents" / "skills"
    if not old_dir.is_dir() or not new_dir.is_dir() or old_dir.resolve() == new_dir.resolve():
        return []
    duplicates = []
    for old in sorted(old_dir.iterdir()):
        new = new_dir / old.name
        if old.name.startswith(".") or not (old / "SKILL.md").is_file() or not (new / "SKILL.md").is_file():
            continue
        if old.resolve() == new.resolve():
            continue
        diff = compare_file_hashes(directory_file_hashes(new), directory_file_hashes(old))
        duplicates.append({
            "skill": old.name, "path": str(old), "kept_path": str(new),
            "identical": not any(diff.values()), "file_diff": diff,
        })
    return duplicates


def find_same_name(detected_tools: list[dict]) -> list[dict]:
    """
    Find folders in one tool that hold the same skill under different folder names.

    This happens when a skill's folder is renamed: updates go to the new folder
    and the old one stays behind.
    """
    found = []
    for tool in detected_tools:
        by_name = {}
        try:
            folders = sorted(tool["path"].iterdir())
        except OSError:
            continue
        for folder in folders:
            skill_md = folder / "SKILL.md"
            if folder.name.startswith(".") or not skill_md.is_file():
                continue
            fields = extract_frontmatter(skill_md)
            if fields.get("name"):
                by_name.setdefault(fields["name"], {})[folder.resolve()] = {
                    "path": str(folder), "version": fields.get("version")}
        found += [{"name": name, "tool_name": tool["name"], "scope": tool["scope"], "folders": list(folders.values())}
                  for name, folders in by_name.items() if len(folders) > 1]
    return found


# ============================================================================
# Output Formatting
# ============================================================================

def format_scope_label(scope: str) -> str:
    """Format scope for display."""
    return "(user)" if scope == "user" else "(project)"


def format_human(results: list[dict], detected_tools: list[dict], verbose: bool) -> str:
    """Format results as a human-readable report."""
    lines = []

    tool_names = []
    for t in detected_tools:
        label = f"{t['name']} {format_scope_label(t['scope'])}"
        if label not in tool_names:
            tool_names.append(label)
    lines.append(f"Detected tools: {', '.join(tool_names)}")
    lines.append("")

    if not results:
        lines.append("No skills found across any detected tools.")
        return '\n'.join(lines)

    lines.append("Skill Sync Status")
    lines.append("-" * 60)

    count_sync = 0
    count_out = 0
    count_conflict = 0
    count_single = 0

    for entry in results:
        lines.append(f"\n  {entry['skill']}")

        if entry["status"] == "single":
            count_single += 1
            loc = entry["locations"][0]
            files_label = f"({loc['file_count']} file{'s' if loc['file_count'] != 1 else ''})"
            lines.append(f"    {loc['tool_name']:20s} {loc['path']}")
            lines.append(f"    {'':20s} (only installed here) {files_label}")
            continue

        if entry["status"] == "in_sync":
            count_sync += 1
            for loc in entry["locations"]:
                lines.append(
                    f"    {loc['tool_name']:20s} {loc['path']:50s} "
                    f"\u2713 in sync"
                )
        elif entry["status"] == "conflict":
            count_conflict += 1
            distinct = len({loc["hash"] for loc in entry["locations"]})
            lines.append(f"    \u26a0 CONFLICT: {distinct} distinct versions found")
            for loc in entry["locations"]:
                date_str = loc["mtime_iso"][:10] if loc["mtime_iso"] else "unknown"
                if loc["is_newest"]:
                    marker = f"\u2713 newest ({date_str})"
                else:
                    marker = f"\u2717 differs ({date_str})"
                lines.append(
                    f"    {loc['tool_name']:20s} {loc['path']:50s} {marker}"
                )
        else:
            count_out += 1
            for loc in entry["locations"]:
                date_str = loc["mtime_iso"][:10] if loc["mtime_iso"] else "unknown"
                if loc["is_newest"]:
                    marker = f"\u2713 newest ({date_str})"
                else:
                    marker = f"\u2717 stale  ({date_str})"
                lines.append(
                    f"    {loc['tool_name']:20s} {loc['path']:50s} {marker}"
                )

        if verbose and entry["status"] in ("out_of_sync", "conflict"):
            file_diff = entry.get("file_diff", {})
            for tool_key, diff in file_diff.items():
                tool_label = tool_key.split(":")[0]
                diff_parts = []
                if diff["modified"]:
                    diff_parts.append(f"{len(diff['modified'])} modified")
                if diff["added"]:
                    diff_parts.append(f"{len(diff['added'])} only in newest")
                if diff["removed"]:
                    diff_parts.append(f"{len(diff['removed'])} only here")
                if diff_parts:
                    lines.append(f"    {'':20s} {tool_label}: {', '.join(diff_parts)}")
                    for f in diff["modified"][:5]:
                        lines.append(f"    {'':22s} ~ {f}")
                    for f in diff["added"][:3]:
                        lines.append(f"    {'':22s} + {f} (missing here)")
                    for f in diff["removed"][:3]:
                        lines.append(f"    {'':22s} - {f} (not in newest)")

    lines.append("")
    lines.append("-" * 60)
    parts = []
    if count_sync:
        parts.append(f"{count_sync} in sync")
    if count_out:
        parts.append(f"{count_out} out of sync")
    if count_conflict:
        parts.append(f"{count_conflict} conflict")
    if count_single:
        parts.append(f"{count_single} single-tool only")
    lines.append(f"Summary: {', '.join(parts) if parts else 'no skills found'}")

    return '\n'.join(lines)


def format_notices(results: list[dict], duplicates: list[dict], same_name: Optional[list[dict]] = None) -> str:
    """Extra lines shown only when something needs attention."""
    lines = []
    modified = [loc["path"] for r in results for loc in r["locations"] if loc.get("integrity") == "modified"]
    if modified:
        lines.append(f"\nChanged since they were installed ({len(modified)}):")
        lines += [f"    {path}" for path in modified]
        lines.append("  Fine if you edited them. If not, scan them before use.")
    if duplicates:
        same = sum(1 for d in duplicates if d["identical"])
        lines.append(f"\nCodex sees {len(duplicates)} skill(s) twice: in ~/.agents/skills and its older folder "
                     f"({same} identical, {len(duplicates) - same} different).")
        lines.append("  Run cleanup_duplicates.py to review and tidy them up.")
    if same_name:
        lines.append(f"\nSame skill in more than one folder ({len(same_name)}):")
        for item in same_name:
            lines.append(f"    {item['name']} in {item['tool_name']}:")
            lines += [f"        {f['path']} (version {f['version'] or 'unknown'})" for f in item["folders"]]
        lines.append("  Usually a leftover from a renamed skill. Keep the current one.")
    return '\n'.join(lines)


def format_json(results: list[dict], detected_tools: list[dict], duplicates: Optional[list[dict]] = None,
                same_name: Optional[list[dict]] = None) -> str:
    """Format results as machine-readable JSON."""
    tool_list = [
        {
            "id": t["id"],
            "name": t["name"],
            "scope": t["scope"],
            "path": str(t["path"]),
        }
        for t in detected_tools
    ]

    clean_results = []
    for entry in results:
        clean_locs = []
        for loc in entry["locations"]:
            clean_locs.append({
                "tool_key": loc["tool_key"],
                "tool_name": loc["tool_name"],
                "tool_id": loc["tool_id"],
                "scope": loc["scope"],
                "path": loc["path"],
                "hash": loc["hash"],
                "file_count": loc.get("file_count", 0),
                "mtime_iso": loc["mtime_iso"],
                "version": loc["version"],
                "integrity": loc.get("integrity", "untracked"),
                "is_newest": loc["is_newest"],
            })
        skill_entry = {
            "skill": entry["skill"],
            "status": entry["status"],
            "newest_tool_key": entry["newest_tool_key"],
            "locations": clean_locs,
        }
        if entry.get("file_diff"):
            skill_entry["file_diff"] = entry["file_diff"]
        clean_results.append(skill_entry)

    output = {
        "version": VERSION,
        "detected_tools": tool_list,
        "skills": clean_results,
        "codex_duplicates": duplicates or [],
        "same_name": same_name or [],
        "summary": {
            "total": len(clean_results),
            "in_sync": sum(1 for r in clean_results if r["status"] == "in_sync"),
            "out_of_sync": sum(1 for r in clean_results if r["status"] == "out_of_sync"),
            "conflict": sum(1 for r in clean_results if r["status"] == "conflict"),
            "single": sum(1 for r in clean_results if r["status"] == "single"),
        },
    }
    return json.dumps(output, indent=2)


# ============================================================================
# Main
# ============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Skill Sync Status Reporter — read-only diagnostic tool "
                    "that inventories skills across AI tools and reports sync status.",
    )
    parser.add_argument(
        '--project-dir',
        help='Also scan project-level skill directories under this path',
    )
    parser.add_argument(
        '--skill',
        help='Check a specific skill only (instead of all)',
    )
    parser.add_argument(
        '--json', action='store_true', dest='json_output',
        help='Output as JSON instead of a human-readable table',
    )
    parser.add_argument(
        '--verbose', action='store_true',
        help='Show per-file details for out-of-sync skills',
    )
    parser.add_argument(
        '--version', action='version', version=f'%(prog)s {VERSION}',
    )

    args = parser.parse_args()

    project_dir = Path(args.project_dir).resolve() if args.project_dir else None
    if project_dir and not project_dir.is_dir():
        print(f"Error: --project-dir path does not exist: {project_dir}", file=sys.stderr)
        sys.exit(1)

    detected = detect_tools(home=None, project_dir=project_dir)
    if not detected:
        if args.json_output:
            print(format_json([], []))
        else:
            print("No supported AI tools detected on this system.")
            print("Looked for skills directories for: " + ", ".join(
                t["name"] for t in TOOLS
            ))
        sys.exit(0)

    inventory = build_inventory(detected)

    if args.skill:
        if args.skill in inventory:
            inventory = {args.skill: inventory[args.skill]}
        else:
            if args.json_output:
                print(format_json([], detected))
            else:
                print(f"Skill '{args.skill}' not found in any detected tool.")
            sys.exit(0)

    results = compare_inventory(inventory)

    duplicates = [d for d in find_codex_duplicates() if not args.skill or d["skill"] == args.skill]
    same_name = [n for n in find_same_name(detected)
                 if not args.skill or args.skill in [n["name"]] + [Path(f["path"]).name for f in n["folders"]]]

    if args.json_output:
        print(format_json(results, detected, duplicates, same_name))
    else:
        print(format_human(results, detected, args.verbose))
        notices = format_notices(results, duplicates, same_name)
        if notices:
            print(notices)

    has_drift = any(r["status"] in ("out_of_sync", "conflict") for r in results)
    if has_drift:
        sys.exit(2)


if __name__ == '__main__':
    main()
