#!/usr/bin/env python3
"""
Universal Skill Installer

Downloads, scans, and installs AI skills. Zero dependencies.

Usage:
    # GitHub
    python3 install_skill.py --url "https://github.com/user/repo/tree/main/skills/my-skill" --dest ~/.claude/skills/my-skill
    # ClawHub
    python3 install_skill.py --url "clawhub:owner/my-skill" --dest ~/.claude/skills/my-skill
    # Copy an installed skill to other tools (one scan, many destinations)
    python3 install_skill.py --source ~/.claude/skills/my-skill --dest ~/.agents/skills/my-skill --dest ~/.cursor/skills/my-skill

Safety:
    - Every install is scanned first. Dangerous or unreadable content is blocked
      until the user approves that exact content with --accept-risk.
    - --force only skips the "overwrite this skill?" question. It never skips the
      scan and never allows writing over a folder that is not a skill.
    - Installs are staged and swapped in, so a failure leaves the old copy intact.
    - User settings (config.json, .env) survive updates.

Exit codes:
    0 - Installed, or already up to date
    1 - Download failed
    2 - Bad arguments, or not a valid skill
    3 - Could not write to the destination
    4 - Destination is not a skill folder; nothing was changed
    5 - Blocked by the security scan; nothing was changed
    6 - Skill already exists and differs; re-run with --force to replace it
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote, urlencode, urlsplit

if sys.platform == "win32" and not os.environ.get("PYTHONIOENCODING"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

VERSION = "2.0.0"

EXIT_DOWNLOAD, EXIT_INVALID, EXIT_WRITE, EXIT_UNSAFE_DEST, EXIT_BLOCKED, EXIT_EXISTS = 1, 2, 3, 4, 5, 6

MAX_DOWNLOAD_BYTES = 500_000_000   # compressed, whole repository
MAX_SKILL_BYTES = 100_000_000      # extracted, this skill only
MAX_SKILL_FILES = 5000

# Never part of a skill: version control data, caches, and OS clutter.
SKIP_DIRS = {".git", ".svn", ".hg", "__pycache__", ".pytest_cache"}
SKIP_NAMES = {".DS_Store", "Thumbs.db"}
# Local settings that belong to the user, not to the skill author.
USER_CONFIG_NAMES = {"config.json", ".env"}


class InstallError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# =============================================================================
# Downloading
# =============================================================================

class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only, and never forward a token to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise InstallError(EXIT_DOWNLOAD, f"Refusing insecure redirect to {newurl}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlsplit(newurl).netloc != urlsplit(req.full_url).netloc:
            new.headers.pop("Authorization", None)
        return new


class _LimitedReader:
    """File-like wrapper that stops runaway downloads."""

    def __init__(self, stream, limit: int):
        self.stream, self.left = stream, limit

    def read(self, size: int = -1) -> bytes:
        data = self.stream.read(size if size >= 0 else self.left + 1)
        self.left -= len(data)
        if self.left < 0:
            raise InstallError(EXIT_DOWNLOAD, "Download is too large")
        return data


def open_url(url: str, token: Optional[str] = None):
    headers = {"User-Agent": "Universal-Skills-Manager"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    opener = urllib.request.build_opener(_SafeRedirect)
    return opener.open(urllib.request.Request(url, headers=headers), timeout=60)


class _Extractor:
    """Writes archive members into a folder, refusing anything unsafe."""

    def __init__(self, dest: Path):
        self.dest, self.bytes, self.files, self.skipped = dest, 0, 0, []

    def add(self, rel: str, stream, executable: bool = False) -> None:
        parts = rel.split("/")
        for part in parts:
            if (not part.strip() or part in (".", "..") or "\\" in part or any(ord(c) < 32 for c in part)
                    or (os.name == "nt" and ":" in part)):
                raise InstallError(EXIT_INVALID, f"Unsafe file name in download: {rel!r}")
        if set(parts[:-1]) & SKIP_DIRS or parts[-1] in SKIP_NAMES:
            return
        self.files += 1
        if self.files > MAX_SKILL_FILES:
            raise InstallError(EXIT_INVALID, f"Skill has more than {MAX_SKILL_FILES} files")
        target = self.dest.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(target, "xb") as out:  # "x": two names must not map to one file
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    self.bytes += len(chunk)
                    if self.bytes > MAX_SKILL_BYTES:
                        raise InstallError(EXIT_INVALID, "Skill is too large")
                    out.write(chunk)
        except FileExistsError:
            raise InstallError(EXIT_INVALID, f"Two files in the download share the name {rel!r}")
        if executable:
            target.chmod(0o755)


def parse_github_url(url: str) -> Optional[dict]:
    """Split a GitHub URL into owner, repo, and the "branch/path" remainder.

    A branch name may itself contain slashes, so the remainder is resolved later.
    """
    match = re.match(r"https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/(?:tree|blob)/([^?#]+?))?/*(?:[?#].*)?$", url)
    if not match:
        return None
    rest = [unquote(p) for p in (match.group(3) or "HEAD").split("/") if p]
    if rest[-1].lower() == "skill.md":
        rest.pop()
    return {"owner": match.group(1), "repo": match.group(2), "rest": rest}


def _open_github_archive(owner: str, repo: str, ref: str, token: Optional[str]):
    if token:
        try:
            return open_url(f"https://api.github.com/repos/{owner}/{repo}/tarball/{quote(ref)}", token)
        except urllib.error.HTTPError as e:
            if e.code not in (401, 403):  # a stale token must not break public repos
                raise
    return open_url(f"https://codeload.github.com/{owner}/{repo}/tar.gz/{quote(ref)}")


def download_github(parsed: dict, dest: Path, token: Optional[str] = None) -> dict:
    """Fetch the repository as one archive and keep only the skill folder."""
    owner, repo, rest = parsed["owner"], parsed["repo"], parsed["rest"]
    for split in range(1, min(len(rest), 6) + 1):
        ref, path = "/".join(rest[:split]), "/".join(rest[split:])
        try:
            response = _open_github_archive(owner, repo, ref, token)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue  # maybe the branch name has a slash in it
            raise InstallError(EXIT_DOWNLOAD, f"GitHub returned HTTP {e.code}: {e.reason}")
        with response:
            return _extract_tar(response, path, dest, ref)
    raise InstallError(EXIT_DOWNLOAD, f"Not found: {owner}/{repo} ({'/'.join(rest)}). Check the URL. "
                       "For a private repository, set GITHUB_TOKEN or use --token.")


def _extract_tar(stream, path: str, dest: Path, ref: str) -> dict:
    extractor, commit, skills_seen = _Extractor(dest), None, []
    prefix = path + "/" if path else ""
    with tarfile.open(fileobj=_LimitedReader(stream, MAX_DOWNLOAD_BYTES), mode="r|gz") as tar:
        for member in tar:
            commit = commit or tar.pax_headers.get("comment")
            rel = member.name.split("/", 1)[1] if "/" in member.name else ""
            if rel.endswith("SKILL.md") and len(skills_seen) < 200:
                skills_seen.append(rel[:-len("SKILL.md")].rstrip("/") or "(repository root)")
            if not rel or not rel.startswith(prefix) or member.isdir():
                continue
            rel = rel[len(prefix):]
            if member.isreg():
                extractor.add(rel, tar.extractfile(member), bool(member.mode & 0o100))
            else:
                extractor.skipped.append(rel)
    if not (dest / "SKILL.md").exists():
        hint = "\nSkills found in this repository:\n  " + "\n  ".join(sorted(skills_seen)[:20]) if skills_seen else ""
        raise InstallError(EXIT_INVALID, f"No SKILL.md in '{path or 'the repository root'}'.{hint}")
    if not re.fullmatch(r"[0-9a-f]{40,64}", commit or ""):
        commit = None
    return {"ref": ref, "commit": commit, "skipped": extractor.skipped}


def parse_clawhub_url(url: str) -> Optional[dict]:
    """Accepts clawhub:[owner/]slug[@version] and clawhub.ai page links."""
    match = re.match(r"clawhub:(?:@?([\w.-]+)/)?([\w.-]+)(?:@([\w.+-]+))?$", url)
    if match:
        return {"owner": match.group(1), "slug": match.group(2), "version": match.group(3)}
    match = re.match(r"https?://(?:www\.)?clawhub\.ai/(?:(?!skills/)@?([\w.-]+)/)?(?:skills/)?([\w.-]+)/?(?:[?#].*)?$", url)
    return {"owner": match.group(1), "slug": match.group(2), "version": None} if match else None


def download_clawhub(parsed: dict, dest: Path) -> dict:
    query = {"slug": parsed["slug"]}
    if parsed["owner"]:
        query["ownerHandle"] = parsed["owner"]
    if parsed["version"]:
        query["version"] = parsed["version"]
    try:
        with open_url("https://clawhub.ai/api/v1/download?" + urlencode(query)) as response:
            data = _LimitedReader(response, MAX_SKILL_BYTES).read()
    except urllib.error.HTTPError as e:
        detail = e.read(500).decode("utf-8", "replace").strip()
        hint = " Use clawhub:owner/slug to pick a publisher." if e.code == 409 else ""
        raise InstallError(EXIT_DOWNLOAD, f"ClawHub returned HTTP {e.code}: {detail}{hint}")

    extractor = _Extractor(dest)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()]
            roots = {m.filename.split("/", 1)[0] for m in members if "/" in m.filename}
            wrapped = len(roots) == 1 and all("/" in m.filename for m in members)
            for member in members:
                rel = member.filename.split("/", 1)[1] if wrapped else member.filename
                mode = member.external_attr >> 16
                if mode & 0o170000 == 0o120000:
                    extractor.skipped.append(rel)
                    continue
                with archive.open(member) as stream:
                    extractor.add(rel, stream, bool(mode & 0o100))
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as e:
        raise InstallError(EXIT_DOWNLOAD, f"ClawHub sent an unreadable archive: {e}")
    return {"ref": parsed["version"], "commit": None, "skipped": extractor.skipped}


def copy_local(source: Path, dest: Path) -> dict:
    """Stage an already installed skill for copying to other tools."""
    extractor = _Extractor(dest)
    for root, dirs, files in os.walk(source, followlinks=False):
        links = [d for d in dirs if (Path(root) / d).is_symlink()]
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and d not in links)
        for name in sorted(files) + links:
            path = Path(root) / name
            rel = path.relative_to(source).as_posix()
            if path.is_symlink() or not path.is_file():
                extractor.skipped.append(rel)
            elif rel not in USER_CONFIG_NAMES:  # settings and keys stay with their own tool
                with open(path, "rb") as stream:
                    extractor.add(rel, stream, os.access(str(path), os.X_OK))
    return {"ref": None, "commit": None, "skipped": extractor.skipped}


# =============================================================================
# Validation
# =============================================================================

def parse_simple_yaml(yaml_str: str) -> dict:
    """
    Parse simple key: value YAML (no nested objects, no lists).
    Sufficient for SKILL.md frontmatter.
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


def read_frontmatter(skill_dir: Path) -> Optional[dict]:
    """Return SKILL.md frontmatter, or None if there is no valid block."""
    try:
        content = (skill_dir / "SKILL.md").read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    parts = content.split("---", 2)
    if not content.startswith("---") or len(parts) < 3:
        return None
    return parse_simple_yaml(parts[1])


def validate_skill(directory: Path) -> list:
    """Raise if this is not a skill. Return warnings about broken helper files."""
    if not (directory / "SKILL.md").is_file():
        raise InstallError(EXIT_INVALID, "SKILL.md not found in skill directory")
    frontmatter = read_frontmatter(directory)
    if frontmatter is None:
        raise InstallError(EXIT_INVALID, "SKILL.md has no valid YAML frontmatter (a block between --- lines)")
    for field in ("name", "description"):
        if field not in frontmatter:
            raise InstallError(EXIT_INVALID, f"SKILL.md is missing the required field: {field}")

    # Skills often ship templates that are not valid on their own, so problems
    # in helper files are reported but do not stop the install.
    warnings = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        try:
            if path.suffix == ".py":
                ast.parse(path.read_bytes())
            elif path.suffix == ".json":
                json.loads(path.read_text(encoding="utf-8-sig"))
        except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
            warnings.append(f"{path.relative_to(directory)}: {type(e).__name__}")
    return warnings


# =============================================================================
# Hashing and comparison
# =============================================================================

def file_hash(file_path: Path) -> str:
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def hash_files(directory: Path) -> dict:
    """Map of relative path to SHA-256 for every file that counts as skill content."""
    result = {}
    for root, dirs, files in os.walk(directory, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(root) / name
            if name not in SKIP_NAMES and path.is_file() and not path.is_symlink():
                result[path.relative_to(directory).as_posix()] = file_hash(path)
    return result


def content_id(files: dict) -> str:
    """Fingerprint of a set of files. Any change to name or content changes it."""
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def compare_files(new: dict, existing: dict) -> dict:
    return {
        "identical": new == existing,
        "added": sorted(set(new) - set(existing)),
        "removed": sorted(set(existing) - set(new)),
        "modified": sorted(f for f in set(new) & set(existing) if new[f] != existing[f]),
    }


def check_destination(dest: Path) -> None:
    """Refuse to replace anything that is not a single skill folder. No override."""
    if not dest.exists():
        return
    if not dest.is_dir():
        raise InstallError(EXIT_UNSAFE_DEST, f"Destination is a file: {dest}")
    contents = [p for p in dest.iterdir() if p.name not in SKIP_NAMES]
    if not contents:
        return
    nested = sorted(p.name for p in contents if p.is_dir() and (p / "SKILL.md").exists())
    is_root = (dest / MANIFEST_FILENAME).exists() or (nested and dest.name in ("skills", "extensions", "agents"))
    if is_root or not (dest / "SKILL.md").exists():
        found = f" It contains these skills: {', '.join(nested[:5])}." if nested else ""
        raise InstallError(EXIT_UNSAFE_DEST, f"{dest} is not a skill folder, so it was left alone.{found}\n"
                           f"You probably meant: {dest}{os.sep}<skill-name>")


def display_skill_diff(diff: dict, dest: Path, force: bool) -> bool:
    """
    Display diff and prompt user for confirmation.
    
    Returns True if user approves (or force=True), False otherwise.
    """
    if diff["identical"]:
        print(f"\n✓ Skill is already up to date: {dest}")
        return False  # No need to reinstall
    
    print(f"\n📋 Changes detected for skill at: {dest}")
    print("-" * 50)
    
    if diff["added"]:
        print(f"\n  ➕ New files ({len(diff['added'])}):", )
        for f in diff["added"][:10]:
            print(f"      {f}")
        if len(diff["added"]) > 10:
            print(f"      ... and {len(diff['added']) - 10} more")
    
    if diff["removed"]:
        print(f"\n  ➖ Removed files ({len(diff['removed'])}):", )
        for f in diff["removed"][:10]:
            print(f"      {f}")
        if len(diff["removed"]) > 10:
            print(f"      ... and {len(diff['removed']) - 10} more")
    
    if diff["modified"]:
        print(f"\n  📝 Modified files ({len(diff['modified'])}):", )
        for f in diff["modified"][:10]:
            print(f"      {f}")
        if len(diff["modified"]) > 10:
            print(f"      ... and {len(diff['modified']) - 10} more")
    
    print("-" * 50)
    
    if force:
        print("  (--force specified, proceeding without prompt)")
        return True
    
    try:
        if not sys.stdin.isatty():
            raise EOFError
        response = input("\nProceed with update? [y/N]: ")
        return response.lower() == 'y'
    except EOFError:
        print("\n  Non-interactive mode: update requires --force to proceed.")
        return False


# =============================================================================
# Manifest (skills.lock.json)
# =============================================================================

MANIFEST_FILENAME = "skills.lock.json"


def extract_skill_version(skill_dir: Path) -> Optional[str]:
    """
    Extract version from SKILL.md using fallback methods:
    1. YAML frontmatter 'version' field
    2. HTML comment <!-- Version: X.Y.Z -->
    Returns None if no version info found.
    """
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.exists():
        return None

    try:
        content = skill_md.read_text(encoding='utf-8')
    except OSError:
        return None

    # Method 1: Check frontmatter for version field
    if content.startswith('---'):
        parts = content.split('---', 2)
        if len(parts) >= 3:
            try:
                frontmatter = parse_simple_yaml(parts[1])
                if 'version' in frontmatter and frontmatter['version']:
                    return frontmatter['version']
            except Exception:
                pass

    # Method 2: Check HTML comment <!-- Version: X.Y.Z -->
    version_match = re.search(r'<!--\s*Version:\s*(\S+)\s*-->', content, re.IGNORECASE)
    if version_match:
        return version_match.group(1)

    return None


def read_manifest(manifest_path: Path) -> dict:
    """Read existing skills.lock.json or return empty manifest structure."""
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("skills"), dict):
                return data
            problem = "unexpected format"
        except (ValueError, OSError) as e:
            problem = str(e)
        backup = manifest_path.with_name(MANIFEST_FILENAME + ".corrupt")
        print(f"  Warning: Could not read {manifest_path} ({problem}). Keeping it as {backup.name}.")
        try:
            os.replace(str(manifest_path), str(backup))
        except OSError:
            pass
    return {"version": "1.1", "skills": {}}


def write_manifest(manifest_path: Path, manifest: dict) -> None:
    """Atomically write manifest to disk using tmp + rename."""
    fd, tmp = tempfile.mkstemp(prefix=".skills-lock-", dir=str(manifest_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, str(manifest_path))
    except OSError:
        os.unlink(tmp)
        raise


def update_manifest_entry(dest: Path, origin: dict, user_files: list) -> None:
    """Record what was installed, so later changes to the files can be noticed."""
    manifest_path = dest.parent / MANIFEST_FILENAME
    manifest = read_manifest(manifest_path)
    now = datetime.now(timezone.utc).isoformat()
    # Leave the user's own files out, so the next update still knows they are theirs.
    files = {name: h for name, h in hash_files(dest).items() if name not in user_files}
    manifest["version"] = "1.1"
    manifest["skills"][dest.name] = {
        "name": dest.name,
        "description": (read_frontmatter(dest) or {}).get("description", ""),
        "source_url": origin["source_url"],
        "commit": origin.get("commit"),
        "installed_at": manifest["skills"].get(dest.name, {}).get("installed_at", now),
        "updated_at": now,
        "version": extract_skill_version(dest),
        "files_hash": f"sha256:{content_id(files)}",
        "file_count": len(files),
        "files": files,
        "scan": origin.get("scan"),
    }
    write_manifest(manifest_path, manifest)


def display_manifest(manifest_path: Path) -> None:
    """Display installed skills from a manifest file."""
    manifest = read_manifest(manifest_path)
    skills = manifest.get("skills", {})

    if not skills:
        print("No skills tracked in manifest.")
        return

    print(f"\nInstalled skills ({len(skills)}):")
    print("-" * 70)
    print(f"  {'Name':<25} {'Version':<10} {'Files':<6} {'Description'}")
    print("-" * 70)

    for name, info in sorted(skills.items()):
        version = info.get("version") or "unknown"
        file_count = info.get("file_count", "?")
        desc = info.get("description", "")
        if len(desc) > 35:
            desc = desc[:32] + "..."
        print(f"  {name:<25} {version:<10} {file_count:<6} {desc}")

    print("-" * 70)
    print(f"  Total: {len(skills)} skill(s)")
    print(f"  Manifest: {manifest_path}")


# =============================================================================
# Tool-specific Modifications
# =============================================================================

def _inject_frontmatter_extras(skill_path: Path, extras: dict) -> None:
    """Inject extra frontmatter fields into SKILL.md for tool-specific compatibility."""
    if not skill_path.exists():
        return
        
    content = skill_path.read_text(encoding="utf-8")
    if not content.startswith("---"):
        return

    try:
        end_idx = content.index("---", 3)
    except ValueError:
        return
        
    frontmatter = content[3:end_idx]

    for key, value in extras.items():
        # Remove any existing line for this key
        frontmatter = re.sub(rf"\n{re.escape(key)}:.*", "", frontmatter)
        # Add the field
        frontmatter = frontmatter.rstrip() + f"\n{key}: {value}\n"

    content = "---" + frontmatter + "---" + content[end_idx + 3 :]
    skill_path.write_text(content, encoding="utf-8")


def _get_frontmatter_extras_for_dest(dest: Path) -> dict:
    """Check destination path against registry to find frontmatter extras."""
    try:
        from sync_skills import TOOLS
    except ImportError:
        return {}
        
    for tool in TOOLS:
        if "frontmatter_extras" not in tool:
            continue
            
        user_path_str = tool.get("user_path")
        if user_path_str:
            user_path = Path(user_path_str).expanduser().resolve()
            try:
                # Check if dest is inside user_path
                dest.resolve().relative_to(user_path)
                return tool["frontmatter_extras"]
            except ValueError:
                pass
                
        project_path_str = tool.get("project_path")
        if project_path_str:
            if str(dest.resolve()).endswith(project_path_str) or project_path_str in str(dest.resolve()):
                return tool["frontmatter_extras"]
                
    return {}


# =============================================================================
# Security Scanning
# =============================================================================

def run_security_scan(skill_dir: Path, accept_risk: Optional[str] = None) -> dict:
    """Scan the staged skill. Raises InstallError if it must not be installed.

    Critical findings, and content the scanner could not inspect, block the
    install. Approval is tied to a fingerprint of the exact files, so approving
    one version never approves a different one.
    """
    scanner = Path(__file__).resolve().parent / "scan_skill.py"
    if not scanner.exists():
        raise InstallError(EXIT_BLOCKED, "Security scanner (scan_skill.py) is missing. Reinstall the Universal Skills Manager.")
    print("\nRunning security scan...")
    try:
        result = subprocess.run([sys.executable, str(scanner), str(skill_dir)], capture_output=True, timeout=90,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        report = json.loads(result.stdout.decode("utf-8"))
        summary, findings = report["summary"], report["findings"]
        complete, reasons = report["complete"], report["incomplete_reasons"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError) as e:
        raise InstallError(EXIT_BLOCKED, f"The security scan could not finish ({type(e).__name__}), so nothing was installed.")

    for severity, limit in (("critical", 20), ("warning", 10)):
        group = [f for f in findings if f["severity"] == severity]
        if group:
            print(f"\n  [{severity.upper()}]")
        for f in group[:limit]:
            print(f"    - {f['file']}:{f['line']}: {f['description']}")
            if f["matched_text"]:
                print(f"        {' '.join(f['matched_text'].split())[:100]}")
        if len(group) > limit:
            print(f"    ... and {len(group) - limit} more")
    for reason in reasons[:10]:
        print(f"    - Not inspected: {reason}")
    print(f"\n  Scan result: {summary['critical']} critical, {summary['warning']} warning, {summary['info']} info")

    record = dict(summary, complete=complete, scanner_version=report.get("scanner_version"), risk_accepted=False)
    if summary["critical"] == 0 and complete:
        return record

    approval = content_id(hash_files(skill_dir))[:12]
    if accept_risk == approval:
        print("  Risk accepted by the user for this exact content.")
        return dict(record, risk_accepted=True)
    why = "has critical security findings" if summary["critical"] else "contains files that could not be inspected"
    if accept_risk is None and sys.stdin.isatty():
        if input(f"\nThis skill {why}. Install anyway? [y/N]: ").strip().lower() == "y":
            return dict(record, risk_accepted=True)
    raise InstallError(EXIT_BLOCKED, f"BLOCKED: this skill {why}. Nothing was installed.\n"
                       "Show the findings to the user. Only if they decide to install anyway, re-run with:\n"
                       f"  --accept-risk {approval}")


# =============================================================================
# Installation
# =============================================================================

def _keep_user_config(staged: Path, dest: Path) -> list:
    """Carry the user's own settings files into the new version."""
    entry = read_manifest(dest.parent / MANIFEST_FILENAME)["skills"].get(dest.name, {}) if dest.exists() else {}
    installed = entry.get("files") or {}
    kept = []
    for name in sorted(USER_CONFIG_NAMES):
        current = dest / name
        if current.is_symlink() or not current.is_file():
            continue
        if file_hash(current) != installed.get(name):  # unchanged since install: take the new one
            shutil.copy2(str(current), str(staged / name))
            kept.append(name)
    return kept


def install_to(stage: Path, dest: Path, origin: dict, force: bool, dry_run: bool) -> int:
    """Install the scanned skill into one destination. Returns an exit code."""
    print(f"\n→ {dest}")
    parent = dest.parent
    if dry_run:
        diff = compare_files(hash_files(stage), hash_files(dest) if dest.exists() else {})
        print("  [DRY RUN] Already up to date" if diff["identical"] else
              f"  [DRY RUN] Would {'update' if dest.exists() else 'install'}: {len(diff['added'])} new, "
              f"{len(diff['modified'])} changed, {len(diff['removed'])} removed")
        return 0

    parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".skill-install-", dir=str(parent)))
    try:
        staged, previous = work / "new", work / "previous"
        shutil.copytree(str(stage), str(staged))
        extras = _get_frontmatter_extras_for_dest(dest)
        if extras:
            _inject_frontmatter_extras(staged / "SKILL.md", extras)
        kept = _keep_user_config(staged, dest)

        if dest.exists() and any(dest.iterdir()):
            diff = compare_files(hash_files(staged), hash_files(dest))
            if diff["identical"]:
                print("  ✓ Already up to date")
                update_manifest_entry(dest, origin, kept)
                return 0
            if not display_skill_diff(diff, dest, force):
                return EXIT_EXISTS
        if dest.exists():
            os.rename(str(dest), str(previous))
        try:
            os.rename(str(staged), str(dest))
        except OSError:
            if previous.exists():
                os.rename(str(previous), str(dest))
            raise
        if kept:
            print(f"  Kept your settings: {', '.join(kept)}")
        update_manifest_entry(dest, origin, kept)
        print("  ✓ Installed")
        return 0
    finally:
        # If restoring failed, the old copy is still in here. Never delete it.
        if dest.exists() or not (work / "previous").exists():
            shutil.rmtree(str(work), ignore_errors=True)
        else:
            print(f"  Your previous copy is safe in {work / 'previous'}", file=sys.stderr)


def fetch(args, stage: Path) -> dict:
    """Put the requested skill in the staging folder and describe where it came from."""
    if args.source:
        source = Path(args.source).expanduser().resolve()
        if not (source / "SKILL.md").is_file():
            raise InstallError(EXIT_INVALID, f"Not a skill folder: {source}")
        entry = read_manifest(source.parent / MANIFEST_FILENAME)["skills"].get(source.name, {})
        info = copy_local(source, stage)
        origin = {"source_url": entry.get("source_url") or f"local:{source.name}", "commit": entry.get("commit")}
    else:
        github, clawhub = parse_github_url(args.url), parse_clawhub_url(args.url)
        token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        print(f"Downloading {args.url}")
        try:
            if github:
                info = download_github(github, stage, token)
            elif clawhub:
                info = download_clawhub(clawhub, stage)
            else:
                raise InstallError(EXIT_INVALID, "Unrecognized URL. Expected one of:\n"
                                   "  https://github.com/{owner}/{repo}/tree/{branch}/{path}\n"
                                   "  clawhub:{owner}/{slug}")
        except (http.client.HTTPException, tarfile.TarError, zlib.error, EOFError, OSError) as e:
            raise InstallError(EXIT_DOWNLOAD, f"Download failed: {e}")
        origin = {"source_url": args.url, "commit": info["commit"]}
    if info["skipped"]:
        print(f"  Note: {len(info['skipped'])} link(s) left out: {', '.join(info['skipped'][:5])}")
    if origin["commit"]:
        print(f"  Version: commit {origin['commit'][:12]}")
    return origin


def run(args) -> int:
    dests = []
    for raw in args.dest:
        dest = Path(raw).expanduser().resolve()
        if dest not in dests:
            dests.append(dest)
    if args.source:
        source = Path(args.source).expanduser().resolve()
        dests = [d for d in dests if d != source]
        if any(source in d.parents or d in source.parents for d in dests):
            raise InstallError(EXIT_UNSAFE_DEST, "Source and destination must not contain each other")
    for dest in dests:  # check every destination before touching any
        check_destination(dest)
    if not dests:
        print("Nothing to do: source and destination are the same folder.")
        return 0

    with tempfile.TemporaryDirectory(prefix="skill_install_") as temp:
        # The scanner reports paths relative to this folder.
        stage = Path(temp).resolve() / "skill"
        stage.mkdir()
        origin = fetch(args, stage)
        for warning in validate_skill(stage):
            print(f"  Note: {warning} (helper file may be a template)")
        if args.skip_scan:
            print("\n  WARNING: security scan skipped (--skip-scan)")
            origin["scan"] = None
        else:
            origin["scan"] = run_security_scan(stage, args.accept_risk)

        worst = 0
        for dest in dests:
            try:
                worst = max(worst, install_to(stage, dest, origin, args.force, args.dry_run))
            except OSError as e:
                print(f"  ✗ Could not install: {e}", file=sys.stderr)
                worst = max(worst, EXIT_WRITE)
        return worst


def main():
    parser = argparse.ArgumentParser(description="Download, scan, and install AI skills",
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=__doc__[__doc__.index("Exit codes:"):])
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--url", help="GitHub skill folder URL, or clawhub:owner/slug[@version]")
    where.add_argument("--source", help="Local skill folder to copy to other tools")
    parser.add_argument("--dest", action="append", help="Destination skill folder (repeat for several tools)")
    parser.add_argument("--token", help="GitHub token for private repositories (default: $GITHUB_TOKEN or $GH_TOKEN)")
    parser.add_argument("--force", action="store_true", help="Replace an existing skill without asking (still scans)")
    parser.add_argument("--accept-risk", metavar="ID",
                        help="Install despite a blocked scan. ID is printed when an install is blocked; use only after the user agrees")
    parser.add_argument("--dry-run", action="store_true", help="Download and scan, but change nothing")
    parser.add_argument("--skip-scan", action="store_true", help="Skip security scan (not recommended)")
    parser.add_argument("--manifest", help="Show installed skills from a skills.lock.json file")
    parser.add_argument("--version", action="version", version=f"Universal Skill Installer v{VERSION}")
    # Accepted so older instructions keep working; they no longer change anything.
    parser.add_argument("--verbose", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--max-depth", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.manifest:
        display_manifest(Path(args.manifest).expanduser().resolve())
        return
    if not (args.url or args.source) or not args.dest:
        parser.error("--dest and one of --url or --source are required")
    try:
        code = run(args)
    except InstallError as e:
        print(f"\n{e}", file=sys.stderr)
        code = e.code
    sys.exit(code)


if __name__ == "__main__":
    main()
