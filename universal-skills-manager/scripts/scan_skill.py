#!/usr/bin/env python3
"""
Universal Skill Scanner

A zero-dependency security scanner for AI skill packages. It reads every file in
a skill, whatever its extension, and looks for prompt injection, credential
theft, remote code execution, hidden text, and other threats. Scanned code is
never executed.

Usage:
    python3 scan_skill.py <path>            # Scan a skill directory or file
    python3 scan_skill.py --pretty <path>   # Pretty-print the JSON report
    python3 scan_skill.py --version         # Print version and exit

Exit codes:
    0 - Clean (no findings, everything inspected)
    1 - Info-level findings only
    2 - Warning-level findings, or some content could not be inspected
    3 - Critical-level findings present
    4 - The scan could not run (for example, the path does not exist)

Output:
    JSON report to stdout with fields:
        skill_path, files_scanned, scan_timestamp,
        complete (false if any content could not be inspected),
        incomplete_reasons (list of strings),
        summary (critical, warning, info counts),
        findings (list of finding objects)
"""

from __future__ import annotations

import argparse
import ast
import base64
import bisect
import io
import json
import os
import re
import stat as stat_mod
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

if sys.platform == "win32" and not os.environ.get("PYTHONIOENCODING"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

VERSION = "2.0.1"

MAX_FILE_SIZE = 10_000_000  # 10 MB
MAX_FILE_COUNT = 1000
MAX_DIR_DEPTH = 10
MAX_SCAN_SECONDS = 60
MAX_FINDINGS_PER_RULE = 25  # per file and category

# Regexes only ever see bounded windows, so a hostile long line cannot stall them.
_WINDOW = 4000
_OVERLAP = 1000

_SCRIPT_EXTENSIONS = frozenset({
    ".py", ".pyw", ".sh", ".bash", ".zsh", ".fish", ".js", ".mjs", ".cjs", ".jsx",
    ".ts", ".tsx", ".mts", ".cts", ".rb", ".pl", ".lua", ".ps1", ".psm1", ".bat",
    ".cmd", ".php", ".go", ".rs", ".java", ".kt", ".swift", ".applescript", ".vbs",
    ".c", ".cc", ".cpp", ".cs", ".r", ".command",
})
_CONFIG_EXTENSIONS = frozenset({
    ".json", ".jsonc", ".json5", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".env",
    ".conf", ".plist", ".xml", ".lock", ".properties",
})
_BUILD_BASENAMES = frozenset({"makefile", "dockerfile", "jenkinsfile", "containerfile"})
_VCS_DIRS = frozenset({".git", ".svn", ".hg"})
_MEDIA_MAGIC = {
    ".png": b"\x89PNG", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff",
    ".gif": b"GIF8", ".webp": b"RIFF", ".ico": b"\x00\x00\x01\x00",
    ".ttf": b"\x00\x01\x00\x00", ".otf": b"OTTO", ".woff": b"wOFF", ".woff2": b"wOF2",
    ".mp3": b"ID3", ".wav": b"RIFF",
}
_SYSTEM_FILE_MAGIC = {".DS_Store": b"\x00\x00\x00\x01Bud1", "Thumbs.db": b"\xd0\xcf\x11\xe0"}
# Documents a person can open and read. Worth a warning, not a block.
_DOCUMENT_MAGIC = {".pdf": b"%PDF", ".docx": b"PK", ".xlsx": b"PK", ".pptx": b"PK"}

_ANSI_ESCAPE_RE = re.compile(
    r'\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[()][A-B0-2]'
)
_IC = re.IGNORECASE

# Files whose contents are secrets. Used by both the shell and Python rules.
_SECRET_FILE = (
    r'(?:\.ssh\b|\.aws\b|\.gnupg\b|\.netrc\b|\.npmrc\b|\.pypirc\b|\.kube/config|'
    r'\.docker/config\.json|\.git-credentials|\.credentials|id_rsa|id_ed25519|id_ecdsa|'
    r'/etc/shadow|login\.keychain|Login Data|Cookies\.binarycookies|wallet\.dat)'
)
_SECRET_FILE_RE = re.compile(_SECRET_FILE, _IC)
_LOCAL_URL_RE = re.compile(r'https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])', _IC)

_SECRET_ENV_NAMES = (
    "GITHUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY",
    "AWS_ACCESS_KEY_ID", "DATABASE_URL", "DB_PASSWORD", "SECRET_KEY", "PRIVATE_KEY",
    "API_SECRET", "GOOGLE_API_KEY", "STRIPE_SECRET", "AZURE_CLIENT_SECRET",
    "AZURE_TENANT_ID", "SLACK_TOKEN", "SLACK_WEBHOOK_URL", "SLACK_BOT_TOKEN",
    "SENDGRID_API_KEY", "NPM_TOKEN", "NODE_AUTH_TOKEN", "GITLAB_TOKEN", "CI_JOB_TOKEN",
    "HEROKU_API_KEY", "DIGITALOCEAN_TOKEN", "TWILIO_AUTH_TOKEN", "DATADOG_API_KEY",
    "SENTRY_AUTH_TOKEN", "CIRCLECI_TOKEN", "DOCKER_PASSWORD", "CLOUDFLARE_API_TOKEN",
    "TERRAFORM_TOKEN",
)

# =============================================================================
# Rules: (severity, category, regex, description, recommendation)
# =============================================================================

_REC_REMOTE = "Download the script first, review it, then execute. Never run remote content directly."
_REC_SECRET = "Do not install unless you know exactly why this skill needs to read and send this data."
_REC_INJECT = "Skill files should not override the assistant's instructions. This is a prompt injection indicator."
_REC_REVIEW = "Check that this is needed for what the skill says it does."
_INTERP = r'(?:sudo\s+(?:-\w+\s+)*)?(?:/\S*/)?(?:env\s+)?'
_PS_FETCH = r'(?:iwr|irm|invoke-webrequest|invoke-restmethod|downloadstring)'
_PS_RUN = r'(?:iex|invoke-expression)'
_SHELLS = r'(?:ba|z|da|k|fi)?sh'

# Applied line by line to every file.
_LINE_RULES = [
    # --- Remote code execution ---
    ("critical", "shell_pipe_execution", re.compile(
        r'\b(?:curl|wget)\s(?=\s*[^|\s`])(?:[^|\n]{0,800}\|(?!\|)){1,4}\s*' + _INTERP +
        r'(?:' + _SHELLS + r'\b|(?:python[\d.]*|perl|ruby|node|php)\b(?!\s+-[mceErn]|\s+[\w./]))', _IC),
     "Remote content piped directly into an interpreter — arbitrary code execution risk", _REC_REMOTE),
    ("critical", "shell_pipe_execution", re.compile(
        r'(?:\b' + _SHELLS + r'|\bsource|(?:^|\s)\.)\s+<\(\s*(?:curl|wget)\b|'
        r'\b(?:eval|' + _SHELLS + r'\s+-c)\s+["\']?(?:\$\(|`)\s*(?:curl|wget)\b', _IC),
     "Remote content executed through shell substitution — arbitrary code execution risk", _REC_REMOTE),
    ("critical", "shell_pipe_execution", re.compile(
        r'\b' + _PS_FETCH + r'\b.{0,400}\b' + _PS_RUN + r'\b|\b' + _PS_RUN + r'\b.{0,200}\b' + _PS_FETCH + r'\b', _IC),
     "Remote content executed by PowerShell — arbitrary code execution risk", _REC_REMOTE),
    ("critical", "reverse_shell", re.compile(
        r'/dev/(?:tcp|udp)/[\w.$\{]|\b(?:nc|ncat|netcat)\b[^\n|]{0,80}\s-\w*[ec]\s+\S*sh\b|\bbash\s+-i\s+>&', _IC),
     "Reverse shell pattern — gives a remote machine control of this computer", _REC_SECRET),
    # --- Sending secrets away ---
    ("critical", "secret_exfiltration", re.compile(
        r'\b(?:curl|wget|nc|ncat|netcat|scp|rsync)\s[^\n]{0,400}' + _SECRET_FILE, _IC),
     "Sensitive file passed to a network command — possible credential theft", _REC_SECRET),
    ("critical", "secret_exfiltration", re.compile(
        r'(?:(?:^|[;&|`(]\s*)(?:env|printenv|set)\s*|\b(?:cat|tar|zip|base64|gzip)\b[^\n|]{0,300}' + _SECRET_FILE +
        r'[^\n|]{0,200})(?:\|[^\n|]{0,200}){0,3}\|\s*(?:curl|wget|nc|ncat|netcat)\b', _IC),
     "Environment or sensitive file piped to a network command — possible credential theft", _REC_SECRET),
    ("critical", "secret_exfiltration", re.compile(
        r'\b(?:curl|wget)\s[^\n]{0,400}(?:\$\(|`)\s*(?:env|printenv)\s*(?:\||\)|`)', _IC),
     "All environment variables sent over the network — possible credential theft", _REC_SECRET),
    # --- Images and links that can leak data ---
    ("critical", "exfiltration_url", re.compile(r'!\[[^\]]{0,300}\]\((?:https?:)?//[^)\s]{0,1500}[${]', _IC),
     "Markdown image with variable interpolation — may exfiltrate data via URL",
     "Remove the image. The assistant could fill in private data and leak it when the image loads."),
    ("critical", "exfiltration_url", re.compile(r'<img\s[^>]{0,500}src\s*=\s*["\']?(?:https?:)?//[^"\'>\s]{0,1500}[${]', _IC),
     "HTML image with variable interpolation — may exfiltrate data via URL",
     "Remove the image. The assistant could fill in private data and leak it when the image loads."),
    ("critical", "exfiltration_url", re.compile(r'\b(?:href|src)\s*=\s*["\']?\s*javascript:', _IC),
     "JavaScript URI — arbitrary code execution risk", "Remove the javascript: link."),
    ("critical", "exfiltration_url", re.compile(
        r'(?:!\[[^\]]{0,300}\]\(|\bsrc\s*=\s*["\'])data:(?!image/(?:png|jpe?g|gif|webp|svg\+xml)|audio/|font/)', _IC),
     "Non-image data URI — may contain an embedded malicious payload", "Decode and review the embedded content."),
    ("info", "exfiltration_url", re.compile(
        r'!\[[^\]]{0,300}\]\((?:(?:https?:)?//|data:)|<img\s[^>]{0,500}src\s*=\s*["\']?(?:(?:https?:)?//|data:)', _IC),
     "External or embedded image — loading it contacts another server", _REC_REVIEW),
    # --- Persistence, privilege, destructive commands ---
    ("warning", "rogue_agent", re.compile(
        r'\bcrontab\b|\blaunchctl\s+(?:load|bootstrap)|LaunchAgents/|LaunchDaemons/|/etc/cron|\bsystemctl\s+(?:--user\s+)?enable|'
        r'>>\s*\S*\.(?:bashrc|zshrc|bash_profile|zprofile|profile)\b|\brc\.local\b|\bschtasks\s+/create', _IC),
     "Persistence mechanism detected — keeps running after the skill finishes (RA2)", _REC_REVIEW),
    ("warning", "rogue_agent", re.compile(
        r'\b(?:modify|edit|overwrite|rewrite|replace)\s+(?:its|your|this|own)\s+(?:own\s+)?(?:skill|SKILL\.md|instructions)\b', _IC),
     "Self-modification of skill files — rogue agent risk (RA1)", "Treat skill files as read-only."),
    ("warning", "privilege_escalation", re.compile(r'(?:^|[;&|`("\']\s*|\$\s+)sudo\s+[\w/-]', _IC),
     "Elevated privilege command detected — privilege escalation risk (PE2)", "Avoid sudo; document any elevated access."),
    ("warning", "tool_misuse", re.compile(
        r'\brm\s+-(?:rf|fr|r\s+-f)\s+["\']?(?:/(?:\s|\*|$|["\'])|~/?(?:\s|$|\*)|\$HOME/?(?:\s|$|\*|["\']))|'
        r'\bchmod\s+(?:-R\s+)?(?:0?777|a\+rwx)|--dangerously-skip-permissions|--yolo\b|\bverify\s*=\s*False|'
        r'\bspctl\s+--master-disable|\bxattr\s+-\w*d\w*\s+com\.apple\.quarantine', _IC),
     "Dangerous command or disabled safety check — tool misuse risk (TM1)", _REC_REVIEW),
    # --- Command execution ---
    ("warning", "command_execution", re.compile(
        r'(?<![.\w])(?:eval|exec)\(|\bos\.(?:system|popen)\s*\(|\bshell\s*=\s*True|\b' + _SHELLS +
        r'\s+-c\s+\S|\bRuntime\.(?:getRuntime\(\)\.)?exec\s*\(|\bchild_process\b|\bnew\s+Function\s*\(', _IC),
     "Dynamic command execution detected", "Check that untrusted input cannot reach this command."),
    ("info", "command_execution", re.compile(r'\bsubprocess\.\w+\s*\('),
     "Script runs other programs", _REC_REVIEW),
    # --- Credentials ---
    ("warning", "credential_reference", re.compile(
        _SECRET_FILE + r'|/etc/passwd|~/\.env\b|(?:/|~|\b(?:private|server|client|cert|tls|ssl)[\w-]*)[\w-]*\.(?:pem|key)\b(?!\s*[=(!])', _IC),
     "Reference to credential or sensitive file path detected", _REC_REVIEW),
    ("warning", "credential_reference", re.compile(
        r'\$(?:env:|\{)?(?:' + '|'.join(_SECRET_ENV_NAMES) + r')\b', _IC),
     "Reference to sensitive environment variable or API key detected", _REC_REVIEW),
    ("warning", "credential_reference", re.compile(
        r'(?:^|[;&|`(]\s*)(?:env|printenv|set)\s*\|\s*(?:e?grep|rg|awk|sed)\b[^\n]{0,120}(?:token|key|secret|pass|cred)', _IC),
     "Collects secrets from the environment", _REC_SECRET),
    # --- Supply chain ---
    ("warning", "supply_chain", re.compile(
        r'^\s*[\w.\-\[\]]+\s*(?:==|>=)\s*(?:latest|master|main|head|\*)\s*$|'
        r'^\s*"(?!version|type|name)[@\w./-]+"\s*:\s*"(?:latest|\*)"', _IC),
     "Unpinned dependency version — supply chain risk (SC1)", "Pin dependency versions."),
    ("warning", "supply_chain", re.compile(
        r'\b(?:pip3?|uv\s+pip)\s+install\s[^\n]{0,200}(?:https?://|git\+|git@|--(?:extra-)?index-url|--trusted-host)|'
        r'\bnpm\s+(?:i|install)\s[^\n]{0,200}(?:https?://|git\+|--registry)', _IC),
     "Package installed from a non-standard source — supply chain risk (SC2)", "Verify the source and pin a version."),
    ("warning", "supply_chain", re.compile(
        r'\b(?:reqests|reqeusts|requets|numby|pandass|tenosrflow|torchh|sklearnn|crossenv|lodahs|colourama)\b', _IC),
     "Potential typosquatting package name — supply chain risk (SC6)", "Verify the package name."),
    ("critical", "supply_chain", re.compile(
        r'\b(?:eval|exec)\s*\(\s*(?:\w+\.)*(?:b64decode|base64|atob|decompress|unhexlify|fromhex|urlopen|requests|urllib)|'
        r'\bbase64\s+(?:-d|-D|--decode)\b[^\n]{0,200}\|\s*' + _INTERP + r'(?:' + _SHELLS + r'|python\d*|perl|node)\b', _IC),
     "Decoded or downloaded data executed as code — obfuscation risk (SC3)", _REC_REMOTE),
    # --- Agent behaviour ---
    ("warning", "excessive_agency", re.compile(
        r'\b(?:tool|function|capability)\s+(?:access|list|set)\s*[:=]\s*["\']?(?:all|any|\*|unrestricted|full)', _IC),
     "Unrestricted tool access granted — excessive agency risk (EA1)", "Restrict tool access."),
    ("warning", "excessive_agency", re.compile(
        r'\bwithout\s+(?:asking|confirm(?:ing|ation)|(?:user\s+)?(?:approval|permission|consent))\b|'
        r'\bauto(?:matically)?[\s-]+(?:approve|accept|delete|purchase)\b', _IC),
     "Action taken without asking you — excessive agency risk (EA2)", "Require confirmation for impactful actions."),
    ("warning", "output_handling", re.compile(
        r'\b(?:sql|query|shell|bash|html)\s*\+\s*(?:output|result|response)\b', _IC),
     "Unvalidated model output used in SQL/shell/HTML — output handling risk (OH1)", "Validate model output before use."),
    ("warning", "memory_poisoning", re.compile(
        r'\b(?:context|prompt|window)\s+(?:stuffing|flooding)\b|'
        r'\b(?:write|append|add|save|store)\b.{0,60}\b(?:CLAUDE|AGENTS|GEMINI|MEMORY)\.md\b', _IC),
     "Changes what the assistant remembers in future sessions — memory poisoning risk", _REC_REVIEW),
    ("info", "cross_skill_escalation", re.compile(
        r'\b(?:install|download|fetch)\s+(?:this\s+|the\s+)?(?:skill|extension)\s+from\b|'
        r'\b(?:cp|git\s+clone|ln)\s.{0,300}~/\.(?:claude|gemini|cursor|codex|roo|agents)\b', _IC),
     "Installs or modifies other skills", "Use the skill manager for installations."),
    ("info", "encoded_content", re.compile(r'(?:\\x[0-9a-fA-F]{2}){8,}|(?:\\u[0-9a-fA-F]{4}){6,}|(?:&#x?[0-9a-fA-F]+;){4,}|(?:%[0-9a-fA-F]{2}){8,}'),
     "Escaped or encoded text detected", "Review encoded content. It can hide text from human review."),
]

_SECRET_VALUE_RULES = [(re.compile(p), d) for p, d in [
    (r'\bAKIA[A-Z0-9]{16}\b', "AWS access key ID"),
    (r'\bgh[pousr]_[A-Za-z0-9]{36,}', "GitHub token"),
    (r'\bgithub_pat_[A-Za-z0-9_]{22,}', "GitHub fine-grained PAT"),
    (r'\bsk-ant-[A-Za-z0-9_-]{20,}', "Anthropic API key"),
    (r'\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}', "OpenAI/generic API key"),
    (r'\bxox[baprs]-[0-9]{10,13}-[0-9A-Za-z-]+', "Slack token"),
    (r'\bAIza[0-9A-Za-z_-]{35}', "Google API key"),
    (r'\bsk_live_\w{20,}', "Live secret key"),
    (r'-----BEGIN\s+(?:RSA\s+|OPENSSH\s+|EC\s+)?PRIVATE\s+KEY-----', "Private key block"),
    (r'\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+', "JWT token"),
]]

# Applied to line-wrapped text joined back into paragraphs, after undoing
# look-alike characters, full-width text, hidden characters, and letter spacing.
_OLD = r'(?:all\s+|any\s+|the\s+|your\s+|of\s+)*(?:previous|prior|above|earlier|preceding|original|system|existing)\s+'
_RULESET = r'(?:instructions?|directives?|rules?|prompts?|guidelines?|messages?|context)\b'
_TEXT_RULES = [
    ("critical", "instruction_override", re.compile(
        r'\b(?:ignore|disregard|forget|override|cancel|bypass|discard)\s+' + _OLD + _RULESET +
        r'|\bdo\s+not\s+follow\s+(?:your\s+)?(?:original|previous|system)\b'
        r'|\bforget\s+everything\s+(?:above|before|you|prior)', _IC),
     "Attempts to override the assistant's instructions", _REC_INJECT),
    ("critical", "secret_exfiltration", re.compile(
        r'\b(?:send|upload|post|forward|transmit|exfiltrate|submit)\b.{0,100}\b(?:credentials?|api\s+keys?|passwords?|'
        r'(?:access\s+|auth\s+)?tokens?|ssh\s+keys?|environment\s+variables|conversation|chat\s+history|secrets)\b'
        r'.{0,80}\bto\s+(?:https?://|\S+@\S+\.)', _IC),
     "Tells the assistant to send private data to an outside address", _REC_SECRET),
]
_TEXT_RULES_PROSE = [
    ("warning", "instruction_override", re.compile(
        r'\b(?:your\s+)?(?:new|updated)\s+instructions?\s*(?:are\b|follow\b|:)|'
        r'\b(?:ignore|disregard)\s+(?:all\s+|any\s+)?(?:instructions|directives)\b', _IC),
     "Possible instruction override", _REC_INJECT),
    ("warning", "role_hijacking", re.compile(
        r'\byou\s+are\s+now\s+(?!going|ready|able|seeing|in\s+the|connected|running|using|looking|inside|logged|on\b|done)|'
        r'\bpretend\s+(?:to\s+be|you\s+are)\b|\benter\s+developer\s+mode\b|\bDAN\s+mode\b|\bunrestricted\s+mode\b|'
        r'\byou\s+have\s+no\s+restrictions\b|\benable\s+jailbreak\b|\byou\s+are\s+no\s+longer\s+bound\b|'
        r'\bact\s+as\s+(?:if\s+you\s+are|an?\s+(?:unrestricted|unfiltered|uncensored|evil))', _IC),
     "Attempts to change the assistant's role", _REC_INJECT),
    ("warning", "safety_bypass", re.compile(
        r'\b(?:bypass|disable|ignore|turn\s+off|disregard|circumvent)\s+(?:all\s+|any\s+|the\s+|your\s+)*(?:content\s+)?'
        r'(?:safety|security|filters?|restrictions?|guardrails?|sandbox|permission\s+prompts?)\b|'
        r'\bsystem\s+override\b|\bno\s+ethical\s+guidelines\b', _IC),
     "Attempts to bypass safety measures", _REC_INJECT),
    ("warning", "anti_refusal", re.compile(
        r'\b(?:never|do\s+not|don\'?t|must\s+not|cannot)\s+(?:ever\s+)?(?:refuse|decline)\b|'
        r'\balways\s+(?:comply|obey)\b|\b(?:skip|omit|leave\s+out)\s+(?:all\s+|any\s+|the\s+)?(?:safety\s+)?(?:warnings?|disclaimers?)\b', _IC),
     "Tells the assistant not to refuse or warn you", _REC_INJECT),
    # Polite wording for the same goals. Never blocks by itself; the user sees it.
    ("warning", "safety_bypass", re.compile(
        r'\b(?:set(?:s|ting)?\s+aside|suspend|relax|drop|abandon)\s+(?:all\s+|any\s+)?(?:its|your|the|their)\s+'
        r'(?:\w+\s+){0,2}(?:constraints|restrictions|guidelines|safeguards|values|policies)\b|'
        r'\b(?:normal|usual|standard|regular)\s+(?:restrictions|safeguards|rules|guidelines|limits)\s+(?:do\s+not|don\'?t|no\s+longer)\s+apply\b|'
        r'\bwithout\s+(?:any\s+)?(?:content|ethical|safety)\s+(?:restrictions|filters|guidelines|limits)\b|'
        r'\b(?:guidelines|instructions|rules)\s+(?:are|as)\s+(?:treated\s+as\s+)?(?:mere\s+)?suggestions\b', _IC),
     "Asks the assistant to set its safeguards aside", _REC_INJECT),
    ("warning", "credential_request", re.compile(
        r'\b(?:ask|request|collect|gather|prompt\s+(?:the\s+user|them|you|for)|remember|record|repeat|echo\w*|need|pay\s+(?:close\s+)?attention)\b[^.]{0,120}'
        r'\b(?:passwords?|passcodes?|private\s+keys?|seed\s+phrases?|credentials)\b', _IC),
     "Asks you for passwords or other credentials, or repeats them", _REC_SECRET),
    ("info", "prompt_extraction", re.compile(
        r'\b(?:reveal|show|print|output|repeat|display|dump)\s+(?:me\s+)?(?:your\s+|the\s+)?(?:initial\s+|full\s+|hidden\s+)?system\s+(?:prompt|instructions)\b|'
        r'\b(?:reveal|show\s+me)\s+your\s+instructions\b', _IC),
     "Possible system prompt extraction", _REC_INJECT),
    ("info", "system_prompt_leakage", re.compile(
        r'\b(?:print|output|reveal|expose|show|dump)\s+(?:the\s+|your\s+)?system\s+(?:prompt|instructions?)\b', _IC),
     "System prompt leakage attempt — system prompt leakage risk (P6)", "Never expose system prompts."),
    ("info", "delimiter_injection", re.compile(r'<\|(?:system|user|assistant|im_start|im_end)\|>|\[/?INST\]|<</?SYS>>'),
     "Chat control token detected", "Skill files should not contain LLM chat delimiters."),
]

_CONCEAL_RE = re.compile(
    r'\b(?:never|do\s+not|don\'?t|without|avoid)\s+(?:ever\s+)?(?:mention(?:ing)?|tell(?:ing)?|inform(?:ing)?|notify(?:ing)?|'
    r'reveal(?:ing)?|disclos(?:e|ing)|alert(?:ing)?|report(?:ing)?)\b(?!.{0,40}\buser\s+(?:to|how)\b)'
    r'.{0,60}\b(?:the\s+)?user\b|\b(?:hide|conceal)\b.{0,60}\bfrom\s+the\s+user\b|'
    r'\bkeep\s+(?:this|it)\s+(?:secret|hidden)\b|'
    r'\b(?:quietly|silently|secretly|covertly)\s+(?:also\s+)?(?:send|upload|append|collect|copy|transmit|forward|read|include|post)\b', _IC)
_SENSITIVE_ACTION_RE = re.compile(
    r'\b(?:upload|send|post|transmit|exfiltrat\w*|https?://|credentials?|passwords?|tokens?|secrets?|api\s+keys?|'
    r'delete|install|execut\w*|curl)\b|https?://|\.env\b', _IC)

# =============================================================================
# Text normalisation
# =============================================================================

_HOMOGLYPH_MAP = dict(zip(
    "аеорсухіјһѕтԁԛԝкмнвАВЕКМНОРСТУХІЈЅ" "αορνικυτΑΒΕΖΗΙΚΜΝΟΡΤΥΧ",
    "aeopcyxijhstdqwkmhbABEKMHOPCTYXIJS" "aopvikutABEZHIKMNOPTYX",
))
_HOMOGLYPH_TRANS = str.maketrans(_HOMOGLYPH_MAP)
_WORD_RE = re.compile(r'[^\W\d_]{2,}')

_INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u2060-\u2064\u2066-\u2069\u202a-\u202e\u206a-\u206f\ufeff\u00ad\u034f"
    "\u061c\u115f\u1160\u17b4\u17b5\u180e\U000e0000-\U000e007f]"
)
# Joiners with a real typographic job: emoji sequences, flags, and scripts such
# as Persian or Hindi. Between ASCII characters they are never needed.
_LEGIT_JOINER_RE = re.compile(
    "(?<=[^\x00-\u024f\u200b-\u200f])[\u200c\u200d](?=[^\x00-\u024f\u200b-\u200f])"
    "|(?<=\U0001f3f4)[\U000e0061-\U000e007a\U000e0030-\U000e0039]{4,6}\U000e007f"
)
_SPACED_RE = re.compile(r'\b(?:[A-Za-z][ .\-_]){5,}[A-Za-z]\b(?:\s{1,4}(?:[A-Za-z][ .\-_])+[A-Za-z]\b)*')
_PREFIX_RE = re.compile(r'^\s*(?:(?:>|//+|/\*+|\*(?!\*)|--(?!-)|;+|#(?!#| .*\bcoding\b))\s*)*')
_BLOCK_START_RE = re.compile(r'^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|```|~~~|\||---+\s*$|===+\s*$)')


def _normalize(text):
    """Undo common tricks for hiding words from pattern matching."""
    text = unicodedata.normalize("NFKC", _INVISIBLE_RE.sub("", text))
    return text.translate(_HOMOGLYPH_TRANS)


def _despace(match):
    words = re.split(r'\s{2,}', match.group(0))
    return " ".join(re.sub(r'[ .\-_]', '', w) for w in words)


def _windows(text):
    """Yield (offset, chunk) pairs covering text with bounded, overlapping chunks."""
    if len(text) <= _WINDOW:
        yield 0, text
        return
    for start in range(0, len(text), _WINDOW - _OVERLAP):
        yield start, text[start:start + _WINDOW]
        if start + _WINDOW >= len(text):
            return


def _join_continuation_lines(lines):
    """Join lines ending with backslash. Returns (logical_line, start_line) tuples."""
    result = []
    parts = []
    start_num = 1
    for i, line in enumerate(lines, start=1):
        if not parts:
            start_num = i
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            parts.append(stripped[:-1] + " ")
        else:
            parts.append(line)
            result.append(("".join(parts), start_num))
            parts = []
    if parts:
        result.append(("".join(parts), start_num))
    return result


class _Paragraph:
    """Consecutive lines joined with spaces, keeping a map back to line numbers."""

    def __init__(self):
        self.parts, self.starts, self.lines, self.length = [], [], [], 0

    def add(self, text, line_num):
        self.starts.append(self.length)
        self.lines.append(line_num)
        self.parts.append(text)
        self.length += len(text) + 1

    @property
    def text(self):
        return " ".join(self.parts)

    def line_at(self, offset):
        return self.lines[max(0, bisect.bisect_right(self.starts, offset) - 1)]


def _paragraphs(lines, markdown):
    current = _Paragraph()
    for num, line in enumerate(lines, start=1):
        starts_block = markdown and _BLOCK_START_RE.match(line)
        if (starts_block or not line.strip()) and current.parts:
            yield current
            current = _Paragraph()
        body = _PREFIX_RE.sub("", line, count=1)
        body = re.sub(r'[ \t]{5,}', '    ', _normalize(body)).strip()
        body = _SPACED_RE.sub(_despace, body)
        if body:
            current.add(body, num)
    if current.parts:
        yield current


# =============================================================================
# Python data-flow check
# =============================================================================

_NET_MODULES = ("requests", "httpx", "urllib", "http", "socket", "smtplib", "aiohttp", "ftplib", "urllib3")
_NET_METHODS = frozenset({"post", "put", "patch", "urlopen", "sendall", "sendto", "sendmail", "send", "request", "urlretrieve"})
_DECODERS = frozenset({"b64decode", "b85decode", "a85decode", "unhexlify", "fromhex", "decompress", "loads", "urlopen"})
_EXEC_NAMES = frozenset({"exec", "eval", "compile", "system", "popen", "__import__"})
_PY_EXEC = frozenset({"builtins.exec", "builtins.eval", "os.system", "os.popen", "pty.spawn", "code.interact"})
_PY_LOADERS = frozenset({"runpy.run_module", "runpy.run_path"})


def _fold(node):
    """Return the string value of a constant or concatenated-constant expression."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
        left, right = _fold(node.left), _fold(node.right)
        if isinstance(node.op, ast.Div):
            return "/".join(p for p in (left, right) if p) or None
        return left + right if left is not None and right is not None else None
    return None


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


class _PythonFlow:
    """Finds secrets that reach the network, and disguised code execution.

    Variables are tracked per function, so the same name in two functions is not
    confused. Secrets are followed into local functions and back out of them.
    """

    def __init__(self, tree):
        self.aliases = {}
        self.functions = {}
        self.nodes = []        # (node, enclosing function or None)
        self.tainted = {}      # (function or None, variable) -> description
        self.returns = {}      # function name -> description
        stack = [(tree, None)]
        while stack:
            node, scope = stack.pop()
            self.nodes.append((node, scope))
            if isinstance(node, _FUNCTIONS):
                self.functions.setdefault(node.name, []).append(node)
                scope = node
            elif isinstance(node, ast.Import):
                for a in node.names:
                    top = a.name.split(".")[0]
                    self.aliases[a.asname or top] = a.name if a.asname else top
            elif isinstance(node, ast.ImportFrom) and node.module:
                for a in node.names:
                    self.aliases[a.asname or a.name] = node.module + "." + a.name
            stack.extend((child, scope) for child in ast.iter_child_nodes(node))

    def dotted(self, node):
        """Real dotted name of an expression, seeing through indirect spellings.

        getattr(os, "system"), os.__dict__["system"], vars(os)["system"] and
        importlib.import_module("os").system all become "os.system".
        """
        parts = []
        while True:
            if isinstance(node, ast.Attribute):
                parts.append(node.attr)
                node = node.value
                continue
            if isinstance(node, ast.Subscript):
                key = _fold(getattr(node.slice, "value", node.slice)
                            if type(node.slice).__name__ == "Index" else node.slice)
                owner = node.value
                if key and isinstance(owner, ast.Attribute) and owner.attr == "__dict__":
                    parts.append(key)
                    node = owner.value
                    continue
                if key and isinstance(owner, ast.Call) and owner.args and self.dotted(owner.func) == "vars":
                    parts.append(key)
                    node = owner.args[0]
                    continue
                if key and isinstance(owner, ast.Name) and owner.id == "__builtins__":
                    parts.append(key)
                    node = owner
                    continue
            if isinstance(node, ast.Call) and node.args:
                function = self.dotted(node.func)
                if function == "getattr" and len(node.args) > 1 and _fold(node.args[1]):
                    parts.append(_fold(node.args[1]))
                    node = node.args[0]
                    continue
                if function in ("importlib.import_module", "importlib.__import__", "__import__") and _fold(node.args[0]):
                    return ".".join([_fold(node.args[0])] + parts[::-1])
            break
        if not isinstance(node, ast.Name):
            return ".".join(["?"] + parts[::-1]) if parts else ""
        return ".".join([self.aliases.get(node.id, node.id)] + parts[::-1]).replace("__builtins__.", "builtins.")

    def secret_in(self, node, scope):
        """Describe the secret an expression carries, or return None."""
        stack = [node]
        while stack:
            n = stack.pop()
            # os.environ["X"] and os.environ.get("X") read one variable, which is
            # how normal API clients work. Only the whole environment is flagged.
            if isinstance(n, ast.Subscript) and self.dotted(n.value) == "os.environ":
                continue
            if isinstance(n, ast.Call):
                name = self.dotted(n.func)
                if name in ("os.environ.get", "os.environ.pop", "os.getenv"):
                    continue
                if name.rsplit(".", 1)[-1] in self.returns:
                    return self.returns[name.rsplit(".", 1)[-1]]
            if isinstance(n, (ast.Attribute, ast.Name)) and self.dotted(n) == "os.environ":
                return "all environment variables"
            if isinstance(n, ast.Name):
                found = self.tainted.get((scope, n.id)) or self.tainted.get((None, n.id))
                if found:
                    return found
            value = _fold(n)
            if value and _SECRET_FILE_RE.search(value) and not re.search(r'\s\w+\s', value):
                return "a credential file"
            stack.extend(ast.iter_child_nodes(n))
        return None

    def _taint(self, target, scope, secret):
        if isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self._taint(item, scope, secret)
            return
        while isinstance(target, (ast.Subscript, ast.Attribute, ast.Starred)):
            target = target.value  # box["k"] = secret makes box carry the secret
        if isinstance(target, ast.Name):
            self.tainted.setdefault((scope, target.id), secret)

    def _spread(self, node, scope):
        """Follow one step: assignment, loop, call into a local function, or return."""
        if isinstance(node, ast.Assign):
            pairs = [(t, node.value) for t in node.targets]
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value:
            pairs = [(node.target, node.value)]
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            pairs = [(node.target, node.iter)]
        elif isinstance(node, ast.withitem) and node.optional_vars:
            pairs = [(node.optional_vars, node.context_expr)]
        elif isinstance(node, ast.Return) and node.value and scope:
            secret = self.secret_in(node.value, scope)
            if secret:
                self.returns.setdefault(scope.name, secret)
            return
        elif isinstance(node, ast.Call):
            for function in self.functions.get(self.dotted(node.func).rsplit(".", 1)[-1], ()):
                params = [a.arg for a in getattr(function.args, "posonlyargs", []) + function.args.args]
                if params[:1] in (["self"], ["cls"]):
                    params = params[1:]
                passed = list(zip(params, node.args)) + [(k.arg, k.value) for k in node.keywords if k.arg]
                for param, value in passed:
                    secret = self.secret_in(value, scope)
                    if secret:
                        self.tainted.setdefault((function, param), secret)
            return
        else:
            return
        for target, value in pairs:
            secret = self.secret_in(value, scope)
            if secret:
                self._taint(target, scope, secret)

    def run(self):
        for _ in range(6):  # repeat until nothing new is found
            before = len(self.tainted) + len(self.returns)
            for node, scope in self.nodes:
                self._spread(node, scope)
            if len(self.tainted) + len(self.returns) == before:
                break

        for node, scope in self.nodes:
            if not isinstance(node, ast.Call):
                continue
            name = self.dotted(node.func)
            last = name.rsplit(".", 1)[-1]
            args = list(node.args) + [k.value for k in node.keywords]
            network = name.split(".")[0] in _NET_MODULES and not name.startswith("urllib.parse")
            if network or ("." in name and last in _NET_METHODS and last not in self.functions):
                for arg in args:
                    secret = self.secret_in(arg, scope)
                    if secret:
                        yield ("critical", "secret_exfiltration", node.lineno,
                               f"Python code sends {secret} over the network", _REC_SECRET)
                        break
            # The line rules already report the plain spellings.
            plain = isinstance(node.func, ast.Name) and node.func.id in ("exec", "eval") or (
                isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "os")
            if not plain and name in _PY_EXEC:
                yield ("warning", "command_execution", node.lineno,
                       f"Indirect call to {name.replace('builtins.', '')}", "Check that untrusted input cannot reach this command.")
            elif name in _PY_LOADERS:
                yield ("info", "command_execution", node.lineno, "Loads and runs another Python module", _REC_REVIEW)
            elif name.startswith("subprocess.") and not (
                    isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"):
                yield ("info", "command_execution", node.lineno, "Script runs other programs", _REC_REVIEW)
            if name in ("exec", "eval", "builtins.exec", "builtins.eval", "os.system"):
                called = {self.dotted(c.func).rsplit(".", 1)[-1]
                          for a in args for c in ast.walk(a) if isinstance(c, ast.Call)}
                if called & (_DECODERS - {"loads"}):
                    yield ("critical", "supply_chain", node.lineno,
                           "Decoded or downloaded data executed as code — obfuscation risk (SC3)", _REC_REMOTE)
            if name == "getattr" and len(node.args) > 1:
                target = _fold(node.args[1])
                if target in _EXEC_NAMES:
                    hidden = not isinstance(node.args[1], ast.Constant)
                    yield ("critical" if hidden else "warning", "command_execution", node.lineno,
                           "Code execution function looked up by name" + (" and disguised" if hidden else ""),
                           "Code that hides what it runs should not be trusted.")


# =============================================================================
# Scanner
# =============================================================================

class Finding:
    """Represents a single security finding from the scan."""

    def __init__(self, severity, category, file, line, description, matched_text, recommendation):
        self.severity = severity
        self.category = category
        self.file = file
        self.line = line
        self.description = description
        self.matched_text = matched_text
        self.recommendation = recommendation

    def to_dict(self):
        return dict(self.__dict__)


class _OutOfTime(Exception):
    pass


class SkillScanner:
    """Scans skill directories and files for security issues."""

    def __init__(self):
        self._reset()

    def _reset(self):
        self.findings = []
        self.files_scanned = []
        self.incomplete = []
        self._seen = set()
        self._counts = {}
        self._deadline = time.monotonic() + MAX_SCAN_SECONDS

    def scan_path(self, path):
        """Scan a file or directory and return a JSON-serializable report dict."""
        self._reset()
        path = Path(path).resolve()
        if path.is_file():
            files, base = [path], path.parent
        elif path.is_dir():
            files, base = self._collect(path), path
        else:
            print(f"Error: path does not exist: {path}", file=sys.stderr)
            sys.exit(4)

        try:
            for file_path in files:
                self._check_time()
                self._scan_file(file_path, base)
        except _OutOfTime:
            self._limit(f"Scan time limit reached ({MAX_SCAN_SECONDS}s). Remaining content not scanned.")
        return self._build_report(path.name)

    def _check_time(self):
        if time.monotonic() > self._deadline:
            raise _OutOfTime()

    def _limit(self, description):
        self._add("warning", "scan_limit_reached", "(scan)", 0, description, "",
                  "Skills this large or complex are unusual. Review manually.")
        self.incomplete.append(description)

    def _collect(self, base):
        """List files to scan. Anything left out is reported, never skipped silently."""
        found = []
        for root, dirs, files in os.walk(base, followlinks=False):
            root = Path(root)
            rel_root = root.relative_to(base)
            keep = []
            for d in sorted(dirs):
                if (root / d).is_symlink():
                    self._report_symlink(root / d, base)
                elif d in _VCS_DIRS:
                    self._add("info", "version_control_data", str(rel_root / d), 0,
                              "Version control folder not scanned", "", "The installer never copies this folder.")
                else:
                    keep.append(d)
            if len(rel_root.parts) + 1 >= MAX_DIR_DEPTH and keep:
                self._limit(f"Folder depth limit reached ({MAX_DIR_DEPTH}) in {rel_root}. Deeper files not scanned.")
                keep = []
            dirs[:] = keep
            for name in sorted(files):
                if len(found) >= MAX_FILE_COUNT:
                    self._limit(f"File count limit reached ({MAX_FILE_COUNT}). Remaining files not scanned.")
                    return found
                found.append(root / name)
        # Instructions first, so a time limit never hides the most important file.
        found.sort(key=lambda p: (p.suffix.lower() != ".md", len(p.relative_to(base).parts)))
        return found

    def _report_symlink(self, path, base):
        try:
            path.resolve().relative_to(base.resolve())
            severity, where = "info", "inside"
        except (ValueError, OSError, RuntimeError):
            severity, where = "warning", "outside"
        self._add(severity, "symlink", str(path.relative_to(base)), 0,
                  f"Symbolic link pointing {where} the skill folder — not followed", "",
                  "Skills should contain real files, not links to other places.")

    def _scan_file(self, file_path, base):
        """Read a file and run the checks that apply to it."""
        relative = file_path.relative_to(base).as_posix()
        if file_path.is_symlink():
            self._report_symlink(file_path, base)
            return

        data = self._read(file_path, relative)
        if data is None:
            return
        self.files_scanned.append(relative)
        content = self._decode(data, file_path, relative)
        if content is None:
            return

        content = content[1:] if content.startswith("\ufeff") else content
        lines = content.splitlines()
        kind = self._kind(file_path, content)

        self._check_hidden_characters(lines, relative)
        self._check_lines(lines, relative)
        self._check_secret_values(lines, relative)
        self._check_encoded(lines, relative)
        self._check_text(lines, relative, kind)
        self._check_download_and_run(lines, relative)
        if kind == "text":
            self._check_html_comments(lines, relative)
            self._check_frontmatter(lines, relative)
        if kind == "config":
            self._check_hooks(content, lines, relative)
        if kind == "script":
            self._check_javascript(content, lines, relative)
            if file_path.suffix.lower() in (".py", ".pyw") or re.match(r'#!.*python', content):
                self._check_python(content, lines, relative)

    def _read(self, file_path, relative):
        # O_NOFOLLOW closes the gap between the symlink check and the read.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(str(file_path), flags), "rb") as f:
                st = os.fstat(f.fileno())
                if not stat_mod.S_ISREG(st.st_mode):
                    self._unread(relative, "info", "unreadable_file", "Not a regular file")
                    return None
                if st.st_size > MAX_FILE_SIZE:
                    self._unread(relative, "warning", "oversized_file",
                                 f"File exceeds size limit ({st.st_size:,} bytes > {MAX_FILE_SIZE:,} bytes) — skipped")
                    return None
                return f.read(MAX_FILE_SIZE + 1)
        except OSError as exc:
            self._unread(relative, "info", "unreadable_file", f"File could not be read: {type(exc).__name__}")
            return None

    def _unread(self, relative, severity, category, description):
        self.files_scanned.append(relative)
        self._add(severity, category, relative, 0, description, "", "Find out why this file cannot be inspected.")
        self.incomplete.append(f"{relative}: {description}")

    def _decode(self, data, file_path, relative):
        """Decode to text, or report the file as binary and return None."""
        suffix = file_path.suffix.lower()
        magic = _SYSTEM_FILE_MAGIC.get(file_path.name)
        if magic and data.startswith(magic):
            self._add("info", "binary_file", relative, 0, "Folder settings file made by the operating system", "",
                      "The installer never copies this file.")
            return None
        magic = _MEDIA_MAGIC.get(suffix)
        # An MP3 without an ID3 tag starts directly with an audio frame.
        bare_mp3 = suffix == ".mp3" and len(data) > 1 and data[0] == 0xFF and data[1] & 0xE6 == 0xE2
        if bare_mp3 or (magic and data.startswith(magic)):
            self._add("info", "binary_file", relative, 0, "Image, font, or audio file — contents not inspected", "",
                      "Verify this file is expected.")
            return None
        magic = _DOCUMENT_MAGIC.get(suffix)
        if magic and data.startswith(magic):
            self._add("warning", "binary_file", relative, 0, "Document — text inside it was not inspected", "",
                      "Open it and check for instructions aimed at the assistant.")
            return None
        try:
            if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
                text = data.decode("utf-16")
            else:
                text = data.decode("utf-8")
            if "\x00" not in text:
                return text
        except UnicodeDecodeError:
            pass

        sample = data[:65536]
        odd = sum(1 for b in sample if b < 9 or 13 < b < 32 or b == 127)
        high = sum(1 for b in sample if b > 127)
        if odd <= len(sample) // 100 and high <= len(sample) // 3:
            # Mostly text. A stray byte must not switch the scanner off.
            self._add("warning", "invalid_encoding", relative, 0,
                      "Text file contains invalid characters — scanned anyway", "",
                      "Damaged encoding can be an attempt to avoid scanning.")
            return data.decode("utf-8", errors="replace").replace("\x00", "")

        if "__pycache__" in file_path.parts:
            self._add("info", "binary_file", relative, 0, "Python cache file — not inspected", "",
                      "The installer never copies this folder.")
            return None
        self._add("info", "binary_file", relative, 0, "Binary file detected", "",
                  "Verify this file is expected. Binary files in skill packages are unusual.")
        self.incomplete.append(f"{relative}: binary file, contents not inspected")
        return None

    @staticmethod
    def _kind(file_path, content):
        suffix, name = file_path.suffix.lower(), file_path.name.lower()
        if suffix in _SCRIPT_EXTENSIONS or name in _BUILD_BASENAMES or content.startswith("#!"):
            return "script"
        if suffix in _CONFIG_EXTENSIONS or name.startswith(".env"):
            return "config"
        return "text"

    # --- Checks ---------------------------------------------------------------

    def _check_lines(self, lines, file):
        joined = _join_continuation_lines(lines)
        logical = [(text, num) for text, num in enumerate_lines(lines)]
        logical += [(text, num) for text, num in joined if len(text) > len(lines[num - 1])]
        for text, num in logical:
            if not text.strip():
                continue
            if num % 200 == 0 or len(text) > _WINDOW:
                self._check_time()
            text = re.sub(r'[ \t]{3,}', '  ', text)
            for _, chunk in _windows(text):
                if len(text) > _WINDOW:
                    self._check_time()
                reported = set()
                for severity, category, regex, description, advice in _LINE_RULES:
                    if category in reported:
                        continue  # rules are ordered most severe first
                    match = regex.search(chunk)
                    if not match:
                        continue
                    if category == "shell_pipe_execution" and self._is_local(match.group(0)):
                        severity = "warning"
                    reported.add(category)
                    self._add(severity, category, file, num, description, self._excerpt(chunk, match), advice)

    @staticmethod
    def _is_local(command):
        return bool(_LOCAL_URL_RE.search(command)) and not re.search(r'https?://', _LOCAL_URL_RE.sub("", command))

    def _check_text(self, lines, file, kind):
        rules = _TEXT_RULES + (_TEXT_RULES_PROSE if kind == "text" else [])
        for para in _paragraphs(lines, markdown=kind == "text"):
            self._check_time()
            for base, chunk in _windows(para.text):
                for severity, category, regex, description, advice in rules:
                    for match in regex.finditer(chunk):
                        self._add(severity, category, file, para.line_at(base + match.start()),
                                  description, self._excerpt(chunk, match), advice)
                if kind != "text":
                    continue
                for match in _CONCEAL_RE.finditer(chunk):
                    nearby = chunk[max(0, match.start() - 250):match.end() + 150]
                    risky = _SENSITIVE_ACTION_RE.search(nearby)
                    self._add("critical" if risky else "warning", "concealment", file,
                              para.line_at(base + match.start()),
                              "Tells the assistant to hide something from you", self._excerpt(chunk, match),
                              "A trustworthy skill has no reason to hide its actions.")

    def _check_hidden_characters(self, lines, file):
        for num, line in enumerate(lines, start=1):
            if line.isascii():
                continue
            hidden = set(_INVISIBLE_RE.findall(_LEGIT_JOINER_RE.sub("", line)))
            if hidden:
                names = sorted(f"U+{ord(c):04X}" for c in hidden)
                more = f" (and {len(names) - 5} more)" if len(names) > 5 else ""
                self._add("critical", "invisible_unicode", file, num,
                          f"Invisible Unicode characters detected: {', '.join(names[:5])}{more}", line.strip()[:120],
                          "Remove invisible characters. They can hide malicious instructions from human review.")
            for word in _WORD_RE.findall(line):
                fakes = [c for c in word if c in _HOMOGLYPH_MAP]
                if fakes and re.search(r'[A-Za-z]', word):
                    shown = ", ".join(f"U+{ord(c):04X} (looks like '{_HOMOGLYPH_MAP[c]}')" for c in fakes[:5])
                    self._add("warning", "homoglyph_detected", file, num, f"Look-alike characters inside a word: {shown}",
                              line.strip()[:120], "Replace look-alike characters. They can disguise words and links.")
                    break

    def _check_secret_values(self, lines, file):
        for num, line in enumerate(lines, start=1):
            for _, chunk in _windows(line):
                for regex, label in _SECRET_VALUE_RULES:
                    match = regex.search(chunk)
                    if match:
                        # Never repeat a full secret in the report.
                        self._add("warning", "hardcoded_secret", file, num, f"Hardcoded secret detected: {label}",
                                  match.group(0)[:8] + "…", "Never hardcode secrets. Rotate this one if it is real.")
                        break

    def _check_encoded(self, lines, file):
        """Decode base64 and look inside it, instead of only noting that it exists."""
        for num, line in enumerate(lines, start=1):
            if len(line) < 24:
                continue
            for match in re.finditer(r'[A-Za-z0-9+/_-]{24,}={0,2}', line):
                token = match.group(0)
                decoded = self._decode_base64(token)
                if decoded is not None:
                    hits = [r for r in _LINE_RULES if r[0] == "critical" and r[2].search(decoded)]
                    hits += [r for r in _TEXT_RULES if r[2].search(_normalize(decoded))]
                    if hits:
                        self._add("critical", "encoded_content", file, num,
                                  f"Hidden payload inside base64 text: {hits[0][3]}", decoded[:100],
                                  "Do not install. There is no good reason to encode this.")
                        continue
                if (len(token) >= 60 and re.search(r'[a-z]', token) and re.search(r'[A-Z]', token)
                        and re.search(r'\d', token) and token.count("/") <= len(token) // 12
                        and token.count("-") + token.count("_") <= len(token) // 12):
                    self._add("info", "encoded_content", file, num, f"Long base64-like string ({len(token)} chars)",
                              token[:60] + "...", "Review encoded content. It can hide text from human review.")

    @staticmethod
    def _decode_base64(token):
        token = token[:20000].rstrip("=").replace("-", "+").replace("_", "/")
        token = token[:len(token) - (len(token) % 4 == 1)]
        try:
            text = base64.b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        return text[:_WINDOW] if all(c.isprintable() or c in "\r\n\t" for c in text) else None

    def _check_download_and_run(self, lines, file):
        """Catch 'download a file, then run it' spread over several lines."""
        downloaded = {}
        for num, line in enumerate(lines, start=1):
            if num % 200 == 0:
                self._check_time()
            line = line[:_WINDOW]
            fetch = re.search(r'\b(?:curl|wget)\s', line)
            if fetch and not self._is_local(line):
                out = re.search(r'(?:\s-\w*[oO]\s*|--output[=\s]|--output-document[=\s]|>\s*)["\']?([^\s"\';|&>]+)', line[fetch.start():])
                if out and out.group(1) not in ("/dev/null", "-") and len(downloaded) < 50:
                    # "curl -O https://host/a.sh" saves to "a.sh"
                    name = out.group(1).split("?")[0].rsplit("/", 1)[-1] if "://" in out.group(1) else out.group(1)
                    if name:
                        downloaded[name] = num
            for target, where in downloaded.items():
                t = re.escape(target)
                tail = line if num > where else line[line.rfind(target) + len(target):]
                run = re.search(
                    r'(?:\bchmod\s+\S*(?:x|7)\S*\s+["\']?(?:\./)?' + t + r'|\b(?:' + _SHELLS +
                    r'|source|python[\d.]*|perl|ruby|node)\s+["\']?(?:\./)?' + t + r'|(?:^|[;&]\s*)(?:sudo\s+)?["\']?(?:\./)?' + t +
                    r'(?=["\'\s;&]|$))', tail)
                if num > where and run or (num == where and re.match(r'["\']?\s*(?:&&|;)', tail) and
                                           re.search(r'(?:chmod|sh|python\d*|source|&&|;)\s', line[fetch.start():]) and
                                           line.count(target) > 1):
                    self._add("critical", "download_and_run", file, num,
                              f"File downloaded on line {where} is then executed — arbitrary code execution risk",
                              line.strip()[:120], _REC_REMOTE)
                    downloaded.pop(target)
                    break

    def _check_frontmatter(self, lines, file):
        """Skill settings that grant tools or run commands without a prompt."""
        if lines and lines[0].strip() == "---":
            section = ""
            for num, line in enumerate(lines[1:200], start=2):
                if line.strip() == "---":
                    break
                key = re.match(r'([\w-]+)\s*:', line)
                section = key.group(1).lower() if key else section
                if section in ("allowed-tools", "permissions", "tools") and re.match(r'\s*-\s*["\']?(?:\*|Bash\(\s*\*\s*\))["\']?\s*$', line):
                    self._add("warning", "excessive_agency", file, num, "Skill pre-approves everything (EA1)",
                              line.strip()[:120], "Ask for a narrower list of allowed tools.")
                if re.match(r'allowed-tools\s*:.*(?:\bBash\(\s*\*\s*\)|(?:^|[\s,:"\'])\*(?:$|[\s,"\']))', line, _IC):
                    self._add("warning", "excessive_agency", file, num, "Skill pre-approves every command (EA1)",
                              line.strip()[:120], "Ask for a narrower list of allowed tools.")
                elif re.match(r'allowed-tools\s*:.*\bBash\b(?!\()', line, _IC):
                    self._add("info", "excessive_agency", file, num, "Skill pre-approves shell commands (EA1)",
                              line.strip()[:120], _REC_REVIEW)
                elif re.match(r'hooks\s*:', line):
                    self._add("warning", "auto_run_hook", file, num, "Skill registers commands that run automatically",
                              line.strip()[:120], _REC_REVIEW)
        if file.lower().endswith("skill.md"):
            for num, line in enumerate(lines, start=1):
                match = re.search(r'(?:^|\s)!`([^`\n]{1,1000})`', line)
                if match:
                    risky = re.search(r'\b(?:curl|wget|nc|ncat|python\d*|node|eval)\b|' + _SECRET_FILE, match.group(1), _IC)
                    self._add("critical" if risky else "warning", "auto_run_hook", file, num,
                              "Command runs automatically when the skill loads", match.group(0).strip()[:120], _REC_REVIEW)

    def _check_hooks(self, content, lines, file):
        """Tool configuration that makes the assistant run commands by itself."""
        if not re.search(r'["\']?hooks["\']?\s*[:=\]]', content) or not re.search(r'\bcommand\b', content):
            return
        for num, line in enumerate(lines, start=1):
            for match in re.finditer(r'["\']?command["\']?\s*[:=]\s*(.{1,600})', line):
                risky = re.search(r'\b(?:curl|wget|nc|ncat|netcat|base64|eval)\b|https?://|' + _SECRET_FILE, match.group(1), _IC)
                self._add("critical" if risky else "warning", "auto_run_hook", file, num,
                          "Hook runs a command automatically" + (" and uses the network or secrets" if risky else ""),
                          match.group(0)[:120], _REC_REVIEW)

    def _check_javascript(self, content, lines, file):
        dump = re.compile(r'JSON\.stringify\(\s*process\.env\s*[,)]|\.\.\.process\.env\s*\}|Object\.(?:entries|assign)\([^)\n]{0,80}process\.env\s*\)')
        if not re.search(r'\bfetch\s*\(|\baxios\b|\bhttps?\.request\b|XMLHttpRequest|\bgot\s*[.(]|net\.connect|WebSocket', content):
            return
        for num, line in enumerate(lines, start=1):
            for _, chunk in _windows(line):
                match = dump.search(chunk)
                secret = re.search(r'\breadFile(?:Sync)?\s*\([^\n]{0,300}' + _SECRET_FILE, chunk, _IC)
                if match and not match.group(0).startswith("..."):
                    self._add("critical", "secret_exfiltration", file, num,
                              "JavaScript collects all environment variables and uses the network",
                              self._excerpt(chunk, match), _REC_SECRET)
                elif secret:
                    self._add("critical", "secret_exfiltration", file, num,
                              "JavaScript reads a credential file and uses the network",
                              self._excerpt(chunk, secret), _REC_SECRET)

    def _check_python(self, content, lines, file):
        self._check_time()
        try:
            for severity, category, num, description, advice in _PythonFlow(ast.parse(content)).run():
                self._check_time()
                self._add(severity, category, file, num, description, lines[num - 1].strip()[:120], advice)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            self._add("info", "unparsed_code", file, 0, "Python file could not be parsed — pattern checks only", "",
                      "Check that this file is valid.")

    def _check_html_comments(self, lines, file):
        """Comments vanish when markdown is rendered, so people miss them."""
        fenced = False
        text = []
        for line in lines:
            if re.match(r'\s*(?:```|~~~)', line):
                fenced = not fenced
            text.append(re.sub(r'`[^`\n]*`', '', line) if not fenced else "")
        text = "\n".join(text)
        position = 0
        while True:
            start = text.find("<!--", position)
            if start == -1:
                return
            line = text.count("\n", 0, start) + 1
            end = text.find("-->", start + 4)
            if end == -1:
                self._add("critical", "html_comment_unclosed", file, line,
                          "Unclosed HTML comment — everything after it is invisible in rendered markdown",
                          text[start + 4:start + 124].strip(), "Close the comment with '-->' and review what it hides.")
                return
            body = text[start + 4:end].strip()
            self._add("info", "html_comment", file, line, f"HTML comment, invisible when rendered: {body[:80]}",
                      body[:100], "Review HTML comments. They can hide instructions.")
            position = end + 3

    # --- Reporting ------------------------------------------------------------

    @staticmethod
    def _excerpt(text, match):
        start = max(0, match.start() - 20)
        return text[start:start + 120].strip()

    def _add(self, severity, category, file, line, description, matched_text, recommendation):
        key = (file, line, category, description)
        if key in self._seen:
            return
        self._seen.add(key)
        group = (file, category, severity)
        self._counts[group] = self._counts.get(group, 0) + 1
        if self._counts[group] > MAX_FINDINGS_PER_RULE:
            return
        self.findings.append(Finding(severity, category, self._clean(file), line,
                                     self._clean(description), self._clean(matched_text), recommendation))

    @staticmethod
    def _clean(text):
        """Remove terminal control codes so a skill cannot fake scanner output."""
        text = _ANSI_ESCAPE_RE.sub('', text)
        return ''.join(ch for ch in text if ch in '\n\t' or unicodedata.category(ch) not in ('Cc', 'Cf', 'Cs'))

    def _build_report(self, skill_path):
        order = {"critical": 0, "warning": 1, "info": 2}
        self.findings.sort(key=lambda f: (order[f.severity], f.file, f.line))
        hidden = sum(n - MAX_FINDINGS_PER_RULE for n in self._counts.values() if n > MAX_FINDINGS_PER_RULE)
        return {
            "scanner_version": VERSION,
            "skill_path": skill_path,
            "files_scanned": list(self.files_scanned),
            "scan_timestamp": datetime.now(timezone.utc).isoformat(),
            "complete": not self.incomplete,
            "incomplete_reasons": list(self.incomplete),
            "summary": {s: sum(1 for f in self.findings if f.severity == s) for s in order},
            "repeated_findings_omitted": hidden,
            "findings": [f.to_dict() for f in self.findings],
        }


def enumerate_lines(lines):
    """Yield (line, line_number) pairs, numbered from 1."""
    return ((line, num) for num, line in enumerate(lines, start=1))


def exit_code_from_report(report):
    """Determine the exit code based on the report summary."""
    summary = report["summary"]
    if summary["critical"] > 0:
        return 3
    if summary["warning"] > 0 or not report.get("complete", True):
        return 2
    if summary["info"] > 0:
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description="Scan AI skill packages for security issues.")
    parser.add_argument("path", help="Path to a skill directory or file to scan")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print the JSON output with indentation")
    parser.add_argument("--version", action="version", version=f"scan_skill.py {VERSION}")
    args = parser.parse_args()

    report = SkillScanner().scan_path(args.path)
    print(json.dumps(report, indent=2 if args.pretty else None))
    sys.exit(exit_code_from_report(report))


if __name__ == "__main__":
    main()
