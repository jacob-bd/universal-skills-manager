# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in the Universal Skills Manager, please report it responsibly.

**Preferred method:** Open a [GitHub Issue](https://github.com/jacob-bd/universal-skills-manager/issues) with the label "security". For sensitive issues that should not be disclosed publicly, reach out via Red Hat Slack (if applicable) or email.

**What to include:**
- Description of the vulnerability
- Steps to reproduce
- Affected component (`scan_skill.py`, `install_skill.py`, `SKILL.md` instructions, etc.)
- Severity assessment (if you have one)

**What's in scope:**
- The security scanner (`scan_skill.py`) -- detection bypasses, evasion techniques, false negatives
- The installer (`install_skill.py`) -- path traversal, symlink attacks, network security, credential handling
- The skill definition (`SKILL.md`) -- overly broad instructions, credential exposure, unintended side effects

**What's NOT in scope:**
- Skills discovered/installed via SkillsMP, SkillHub, or ClawHub (those are third-party)
- The SkillsMP, SkillHub, or ClawHub APIs themselves

## Response Timeline

- **Acknowledgment:** Within 48 hours
- **Assessment:** Within 1 week
- **Fix (if accepted):** Best effort, typically within 2 weeks for critical issues

## Security Architecture

### Security Scanner (`scan_skill.py`)

Every skill is scanned before it is installed or copied to another tool. See [Security Scanning](docs/SECURITY_SCANNING.md) for what it checks and its limits.

- Critical findings block the install. Warnings are shown but do not block.
- If any part of a skill could not be read (unknown binary, too large, too deep, time limit), the scan is incomplete and the install is blocked too.
- An exception needs `--accept-risk ID`. The ID is derived from the exact content, so changed content needs a new decision.
- Reports never contain full secrets, and terminal control codes are removed.

### Installer (`install_skill.py`)

- Downloads to a temporary folder. Absolute paths, `..`, and control characters in file names are refused; links are left out
- HTTPS only. Access tokens are not forwarded to other hosts on redirect
- A destination that is not a skill folder is never replaced, even with `--force`
- The previous version is restored if an update fails
- The commit and a SHA-256 for each file are stored in `skills.lock.json`, so later changes can be noticed. This file sits next to the skills, so it reveals accidental or careless changes, not an attacker who can also edit it

### Credential Handling

- The `SKILLSMP_API_KEY` is declared as the primary credential in skill metadata
- The API key is only used for authenticated requests to the SkillsMP API
- For claude.ai ZIP packaging: the key is stored locally in `config.json` inside the ZIP and is never transmitted to third-party servers
- The scanner flags any hardcoded credentials in skill files being installed

## Known Limitations

- The scanner looks for known patterns. A clean result means no known warning signs were found, not that a skill is safe. Carefully worded or non-English instructions can pass.
- Text inside PDF and Office documents is not read. They produce a warning.

## Acknowledgments

- [@ben-alkov](https://github.com/ben-alkov) -- Security analysis and hardening of `scan_skill.py` (PR #2), addressing 20 findings across 4 severity levels with comprehensive test coverage.
