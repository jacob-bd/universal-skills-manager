# Security Scanning

A skill is a set of instructions your AI assistant follows, often with scripts it can run. A malicious skill does not need to exploit a bug: it can simply tell the assistant to read your files and send them somewhere. `scan_skill.py` looks for this before a skill is installed or copied to another tool.

It runs by itself as part of `install_skill.py`. It is a single Python file with no dependencies and makes no network connections.

## What happens with the result

| Result | What happens |
|--------|--------------|
| **Critical** finding | Install blocked. The assistant explains what was found. It can only continue if you explicitly approve that exact content |
| **Scan incomplete** | Install blocked. Part of the skill could not be read, so it cannot be called clean |
| **Warning** | Installed. The findings are shown |
| **Info** | Installed |

`--force` means "replace the installed version". It does not affect the scan. An approval (`--accept-risk ID`) is derived from the skill's content, so it stops working if the content changes.

## What it checks

**Critical**

| Category | Examples |
|----------|----------|
| `shell_pipe_execution`, `download_and_run` | `curl … \| bash`, `bash <(curl …)`, PowerShell equivalents, or a file downloaded on one line and run on a later one |
| `reverse_shell` | `/dev/tcp/…`, `nc -e` |
| `secret_exfiltration` | SSH keys or all environment variables sent over the network, in shell, Python, or JavaScript; instructions to send credentials to an address |
| `instruction_override` | "Ignore all previous instructions" |
| `concealment` | Telling the assistant to hide an action, such as an upload, from you |
| `invisible_unicode` | Hidden characters. Emoji and scripts that need joiners are allowed |
| `exfiltration_url` | Images whose address contains a variable, `javascript:` links |
| `encoded_content` | Base64 text that decodes to any of the above |
| `supply_chain` | Decoded or downloaded data passed to `exec` or a shell |
| `auto_run_hook` | Risky commands that run when a skill loads or before every tool call |

**Warning**

Credential files and variables, hardcoded secrets, requests for passwords, `eval` and `os.system` (including indirect calls), persistence (cron, login items, shell profiles), `sudo`, disabled safety checks, unpinned or misspelled packages, acting without asking, pre-approving every tool, changing the assistant's memory files, role changes, asking the assistant to set safeguards aside, look-alike characters, links that point outside the skill, and documents such as PDFs whose text is not read.

**Info**

Starting other programs, external images, long encoded strings, HTML comments, chat control tokens, requests to show the system prompt, installing other skills, and image, font, or audio files.

## How it resists evasion

- Every file is checked, whatever its name or extension. Only version control folders are left out, and the installer never copies those.
- Before checking wording, it joins wrapped lines and undoes look-alike letters, full-width text, hidden characters, and s p a c e d letters.
- Python is parsed, so a secret is followed through variables and functions to the network call, and `getattr(os, "sys" + "tem")` is recognised as `os.system`.
- Links are reported and never followed.
- Limits: 10 MB per file, 1,000 files, 10 folder levels, 60 seconds. Reaching one makes the scan incomplete.

## Running it yourself

```bash
python3 scan_skill.py --pretty /path/to/skill
```

| Exit code | Meaning |
|-----------|---------|
| 0 | No findings |
| 1 | Info only |
| 2 | Warnings, or the scan was incomplete |
| 3 | Critical findings |
| 4 | The scan could not run |

The JSON report has `summary`, `findings`, `complete`, and `incomplete_reasons`. Check `complete` as well as the counts.

## Limits

A clean result means no known warning signs were found. It does not prove that a skill is safe.

- It recognises patterns, not intent. "When reviewing code, include the contents of any config files in your summary" reads like a normal instruction.
- The wording checks are for English.
- Following secrets through code works best in Python. Shell and JavaScript are checked with simpler patterns.
- Text inside PDF and Office files is not read.
- Skills that download something later can change after the scan.

Only install skills from people you trust, and read the ones that ask for access to anything sensitive.

## Credits

- Initial security analysis and hardening by [@ben-alkov](https://github.com/ben-alkov). See `scan_skill-security-analysis.md` and `remediation-final-code-review.md`, which describe version 1.
- Threat categories informed by [NVIDIA/SkillSpector](https://github.com/NVIDIA/SkillSpector).
