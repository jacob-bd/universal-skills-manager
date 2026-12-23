#!/usr/bin/env python3
"""
Codex Duplicate Cleanup

Codex reads skills from both ~/.agents/skills and its older ~/.codex/skills
folder, so a skill installed in both shows up twice. This tool moves the extra
copies out of ~/.codex/skills. Nothing is deleted: copies go to a backup folder.

Usage:
    python3 cleanup_duplicates.py                    # Show what would happen
    python3 cleanup_duplicates.py --apply            # Move identical copies to a backup
    python3 cleanup_duplicates.py --apply --include my-skill
                                                     # Also move a copy that differs

Left alone: Codex's own folders (such as .system) and skills that exist only in
~/.codex/skills.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_skill import MANIFEST_FILENAME, read_manifest, write_manifest  # noqa: E402
from sync_skills import codex_skills_dir, find_codex_duplicates  # noqa: E402

VERSION = "1.0.0"


def move_duplicates(skills_dir: Path, names: list[str]) -> Path:
    """Move the named skills into a new backup folder next to skills_dir."""
    backup = skills_dir.parent / f"skills-backup-{datetime.now():%Y%m%d-%H%M%S}"
    backup.mkdir()
    for name in names:
        os.rename(str(skills_dir / name), str(backup / name))

    manifest_path = skills_dir / MANIFEST_FILENAME
    if manifest_path.is_file():
        manifest = read_manifest(manifest_path)
        moved = {n: manifest["skills"].pop(n) for n in names if n in manifest["skills"]}
        if moved:
            (backup / MANIFEST_FILENAME).write_text(
                json.dumps({"version": manifest.get("version"), "skills": moved}, indent=2), encoding="utf-8")
            write_manifest(manifest_path, manifest)
    return backup


def main() -> None:
    parser = argparse.ArgumentParser(description="Tidy up skills that Codex sees twice")
    parser.add_argument("--apply", action="store_true", help="Move the copies (default: only show them)")
    parser.add_argument("--include", action="append", default=[], metavar="SKILL",
                        help="Also move this skill even though its two copies differ")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    args = parser.parse_args()

    duplicates = find_codex_duplicates()
    if not duplicates:
        print("No duplicates found.")
        return
    unknown = set(args.include) - {d["skill"] for d in duplicates}
    if unknown:
        parser.error(f"not a duplicate: {', '.join(sorted(unknown))}")

    move = [d["skill"] for d in duplicates if d["identical"] or d["skill"] in args.include]
    differ = [d for d in duplicates if d["skill"] not in move]
    skills_dir = codex_skills_dir()
    print(f"Extra copies in {skills_dir}: {len(duplicates)}")
    if move:
        print(f"\n  {'Moving' if args.apply else 'Would move'} {len(move)}: {', '.join(move)}")
    if differ:
        print(f"\n  Copies that differ, left alone ({len(differ)}):")
        for d in differ:
            changed = d["file_diff"]["modified"] + d["file_diff"]["added"] + d["file_diff"]["removed"]
            print(f"    {d['skill']}: {', '.join(changed[:5])}")
    if not args.apply:
        print("\nNothing was changed. Add --apply to move them to a backup folder.")
        return
    if move:
        print(f"\nDone. Backup: {move_duplicates(skills_dir, move)}")


if __name__ == "__main__":
    main()
