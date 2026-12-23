#!/usr/bin/env python3
"""
Claude Mind — sync Claude Code session history into an Obsidian vault.

Reads  : ~/.claude/projects/*/*.jsonl          (session transcripts)
         ~/.claude/projects/*/memory/*.md      (Claude's memory files)
Writes : <vault>/Home.md, Projects/, Sessions/, Memory/, Meta/

Incremental: transcripts whose size+mtime are unchanged since the last run are
skipped, so re-running after a session only costs the work of one file.

Safety rules (see CHANGELOG.md):
  * Nothing in the vault is ever deleted.
  * A note is only overwritten if this script generated it (its frontmatter
    carries a `claude/...` tag). Hand-written notes with a clashing name are
    left alone and reported.
  * A generated note you edited is copied to Meta/Edited notes/ before it is
    refreshed.
  * Sessions whose transcript is no longer on disk (another machine, cleaned-up
    history) stay in the indexes; their notes were never touched anyway.
  * Writes are atomic, never follow a symlink, and never land outside the vault.
  * --dry-run reports every create/update without writing anything.

Usage:
    python3 sync_vault.py [--vault PATH] [--claude-dir PATH] [--full]
                          [--dry-run] [--quiet] [--version]
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone

__version__ = "1.4.0"
# Bump when parse_transcript output changes, so cached sessions are re-parsed once.
PARSER_VERSION = 4

# ---------------------------------------------------------------- config ----

HOME = os.path.expanduser("~")
CLAUDE_PROJECTS = os.environ.get("CLAUDE_PROJECTS_DIR") or os.path.join(HOME, ".claude", "projects")
# The vault that ships next to this script. (It used to be a hard-coded
# Windows path, which on macOS/Linux silently created a directory literally
# named "C:\CLAUDE PROJECTS\OBSIDIAN" inside whatever the current directory was.)
DEFAULT_VAULT = os.environ.get("CLAUDE_VAULT") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "ClaudeVault")
# Where your projects live; its encoded form is stripped from project names
# so "-Users-me-Documents-Projects-Claude-mysite" files under "mysite".
PROJECTS_ROOT = os.environ.get("CLAUDE_PROJECTS_ROOT") or os.path.join(HOME, "Documents", "Projects", "Claude")

MAX_MSG_CHARS = 4000        # per message, before truncation
MAX_NOTE_CHARS = 500_000    # per session note
MIN_MESSAGES = 1            # skip sessions with fewer real messages

NOISE_PATTERNS = [
    re.compile(r"<system-reminder>.*?</system-reminder>", re.S),
    re.compile(r"<command-(name|message|args)>.*?</command-\1>", re.S),
    re.compile(r"<local-command-stdout>.*?</local-command-stdout>", re.S),
    re.compile(r"<user-prompt-submit-hook>.*?</user-prompt-submit-hook>", re.S),
    re.compile(r"^Caveat: The messages below were generated .*?$", re.M),
    re.compile(r"<local-command-caveat>.*?</local-command-caveat>", re.S),
    re.compile(r"<task-notification>.*?</task-notification>", re.S),
    re.compile(r"<bash-(stdout|stderr)>.*?</bash-\1>", re.S),
]

# user turns that are machinery, not something the user actually said
BOILERPLATE = re.compile(
    r"^(\s*(\*\[image\]\*|\*\[document\]\*|\*\[interrupted\]\*|"
    r"This session is being continued from|Caveat: The messages below|"
    r"Analysis:|<command-|\[Request interrupted|Interrupted|Thought for |"
    r"continue\b|yes\b|no\b|ok\b|thanks|good|nice|cool|do it|go ahead))", re.I)


def make_title(candidates: list[str]) -> str:
    """First candidate that reads like a human asking for something."""
    for raw in candidates:
        t = clean_text(raw or "")
        t = re.sub(r"```.*?```", " ", t, flags=re.S)
        t = re.sub(r"https?://\S+", " ", t)
        t = re.sub(r"[`*_#>\[\]]", " ", t)
        t = re.sub(r"\s+", " ", t).strip(" -–—:")
        if len(t) < 8 or BOILERPLATE.match(t):
            continue
        t = re.sub(r"^(ok\s+so\s+|ok\s+|so\s+|now\s+|hey\s+|hi\s+)", "", t, flags=re.I)
        words = t.split()
        out = " ".join(words[:12])
        if len(out) > 64:
            out = out[:64].rsplit(" ", 1)[0]
        return out[:1].upper() + out[1:]
    return ""

# ---------------------------------------------------------------- helpers ---


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # On Windows os.kill(pid, 0) does not probe: it TERMINATES the process.
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.GetLastError() == 5          # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except OSError as e:
        return e.errno == errno.EPERM      # exists, just not ours
    return True


class VaultLock:
    """Single-writer lock so concurrent SessionEnd hooks don't clobber state.

    The lock file holds "<pid> <token>". A lock is only taken over when its
    owner process is gone (or, for a lock with no readable pid, when it is
    older than `stale_after`), and on release a process only removes the lock
    if it still holds its own token, so a slow run can never delete the lock
    of the run that came after it.
    """

    def __init__(self, vault: str, timeout: float = 90.0, stale_after: float = 1800.0):
        self.path = os.path.join(vault, ".sync", "sync.lock")
        self.timeout = timeout
        self.stale_after = stale_after
        self.token = f"{os.getpid()} {time.time_ns()}"

    def _read(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return None

    def _is_stale(self) -> bool:
        content = self._read()
        if content is None:
            return False                    # vanished: just retry
        try:
            pid = int(content.split()[0])
        except (ValueError, IndexError):
            pid = 0
        if pid and pid != os.getpid():
            return not _pid_alive(pid)
        try:
            return time.time() - os.path.getmtime(self.path) > self.stale_after
        except OSError:
            return False

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        deadline = time.time() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(self.token)
                return self
            except FileExistsError:
                if self._is_stale():
                    try:
                        os.unlink(self.path)
                    except OSError:
                        pass
                    continue
                if time.time() > deadline:
                    raise SystemExit("sync: another sync is running, giving up")
                time.sleep(0.4)

    def __exit__(self, *exc):
        if self._read() == self.token:
            try:
                os.unlink(self.path)
            except OSError:
                pass
        return False


class UnsafePath(Exception):
    pass


class VaultWriter:
    """Every write into the vault goes through here.

    * paths are confined to the vault (a symlinked folder that points
      elsewhere is refused, a symlinked file is never written through);
    * an existing note is only replaced if this script generated it;
    * writes go to a temp file in the same folder and are renamed into
      place, so a crash or a full disk cannot leave a half-written note;
    * with dry_run=True nothing touches the disk and every intended change
      is recorded instead.
    """

    GENERATED_TAG = re.compile(r"^\s*-\s*claude/[a-z]+\s*$", re.M)

    def __init__(self, vault: str, dry_run: bool = False):
        self.vault = os.path.abspath(vault)
        self.real_vault = os.path.realpath(self.vault)
        self.dry_run = dry_run
        self.created: list = []
        self.updated: list = []
        self.unchanged = 0
        self.rendered: set = set()        # generated notes that are current as of this run
        self.skipped: list = []           # (relpath, reason)
        self.hashes = load_json(os.path.join(self.vault, ".sync", "notes.json"))  # relpath -> digest as last written
        try:
            # every sync appends to the log after its last note
            self.last_sync = os.path.getmtime(os.path.join(self.vault, "Meta", "Sync Log.md"))
        except OSError:
            self.last_sync = 0.0

    @staticmethod
    def digest(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]

    def edited(self, path: str, text: str) -> bool:
        """True if someone changed this generated note since the sync wrote it."""
        known = self.hashes.get(self.rel(path))
        if known:
            return known != self.digest(text)
        return os.path.getmtime(path) > self.last_sync      # written by 1.3.0 or older

    def rel(self, path: str) -> str:
        return os.path.relpath(path, self.vault)

    def resolve(self, *parts: str) -> str:
        path = os.path.abspath(os.path.join(self.vault, *parts))
        real_parent = os.path.realpath(os.path.dirname(path))
        if real_parent != self.real_vault and not real_parent.startswith(self.real_vault + os.sep):
            raise UnsafePath(f"{self.rel(path)} resolves outside the vault ({real_parent})")
        if os.path.islink(path):
            raise UnsafePath(f"{self.rel(path)} is a symlink")
        return path

    @classmethod
    def is_generated(cls, text: str) -> bool:
        """True if the note's frontmatter carries one of our `claude/...` tags."""
        t = text.replace("\r\n", "\n")
        if not t.startswith("---\n"):
            return False
        end = t.find("\n---", 3)
        if end == -1:
            return False
        return cls.GENERATED_TAG.search(t[4:end + 1]) is not None

    def write(self, parts, content: str, require_generated: bool = True) -> bool:
        """Write `content` at vault/<parts>. Returns True if it (would have) changed."""
        if isinstance(parts, str):
            parts = (parts,)
        try:
            path = self.resolve(*parts)
        except UnsafePath as e:
            self.skipped.append((os.path.join(*parts), str(e)))
            return False
        existing = None
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    existing = f.read()
            except OSError as e:
                self.skipped.append((self.rel(path), f"unreadable: {e}"))
                return False
            if existing == content:
                self.unchanged += 1
                if require_generated:
                    self.rendered.add(self.rel(path))
                    self.hashes[self.rel(path)] = self.digest(content)
                return False
            if require_generated and not self.is_generated(existing):
                self.skipped.append((self.rel(path), "exists and was not generated by this script"))
                return False
            if require_generated and self.edited(path, existing):
                stem = os.path.splitext(self.rel(path))[0]
                copy = os.path.join("Meta", "Edited notes", datetime.now().strftime("%Y-%m-%d %H%M%S"),
                                    stem + " (my edit).md")
                refused = len(self.skipped)
                self.write(copy, redact_note(existing), require_generated=False)
                if len(self.skipped) > refused:
                    return False              # the edit could not be kept, so leave the note alone
        (self.updated if existing is not None else self.created).append(self.rel(path))
        if not self.dry_run:
            self._atomic_write(path, content)
        if require_generated:
            self.rendered.add(self.rel(path))
            self.hashes[self.rel(path)] = self.digest(content)
        return True

    def scrub(self, *parts: str) -> None:
        """Redact a generated note in place, for notes that can no longer be re-rendered."""
        try:
            path = self.resolve(*parts)
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except (UnsafePath, OSError, UnicodeDecodeError):
            return
        if not self.is_generated(text):
            return
        mine = not self.edited(path, text)
        clean = redact_note(text)
        if clean != text:
            self.updated.append(self.rel(path))
            if not self.dry_run:
                self._atomic_write(path, clean)
        self.hashes[self.rel(path)] = self.digest(clean) if mine else "edited"

    def write_json(self, parts, data) -> None:
        self.write(parts, json.dumps(data), require_generated=False)

    def append(self, parts, header: str, line: str) -> None:
        """Append a line to a log note (creating it with `header`)."""
        if isinstance(parts, str):
            parts = (parts,)
        try:
            path = self.resolve(*parts)
        except UnsafePath as e:
            self.skipped.append((os.path.join(*parts), str(e)))
            return
        current = header
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    current = f.read()
            except OSError as e:
                self.skipped.append((self.rel(path), f"unreadable: {e}"))
                return
        if current and not current.endswith("\n"):
            current += "\n"
        self.write(parts, current + line, require_generated=False)

    def makedirs(self, *parts: str) -> None:
        path = os.path.abspath(os.path.join(self.vault, *parts))
        if self.dry_run or os.path.isdir(path):
            return
        os.makedirs(path, exist_ok=True)
        self.resolve(*parts, "x")         # refuse if it turned out to point outside

    def _atomic_write(self, path: str, content: str) -> None:
        d = os.path.dirname(path)
        os.makedirs(d, exist_ok=True)
        # makedirs follows symlinks; re-check now that the folders exist
        self.resolve(self.rel(path))
        fd, tmp = tempfile.mkstemp(prefix=".sync-", suffix=".tmp", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def log(quiet: bool, *a):
    if not quiet:
        print(*a, flush=True)


def sanitize(name: str, limit: int = 70) -> str:
    """Filesystem-safe, Obsidian-safe note name."""
    name = re.sub(r"[\\/:*?\"<>|\[\]#^\x00-\x1f\x7f]", "", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    name = name[:limit].strip(" .")
    # Filesystems cap a name at 255 bytes, not characters; leave room for a
    # " (n)" suffix and ".md".
    while len(name.encode("utf-8")) > 200:
        name = name[:-1]
    return name.strip(" .") or "untitled"


# (hints, pattern): a pattern only runs when one of its lowercase hints occurs in
# the text. A scan per pattern over every message was most of the parse time.
SECRET_PATTERNS = [
    (("ghp_", "gho_", "ghu_", "ghs_", "ghr_"), r"\bgh[pousr]_[A-Za-z0-9]{16,}"),  # GitHub classic tokens
    (("github_pat_",), r"\bgithub_pat_[A-Za-z0-9_]{20,}"),              # GitHub fine-grained
    (("glpat-",), r"\bglpat-[A-Za-z0-9\-_]{20,}"),                      # GitLab
    (("sk-",), r"\bsk-ant-[A-Za-z0-9\-_]{20,}"),                        # Anthropic
    (("sk-",), r"\bsk-[A-Za-z0-9\-_]{32,}"),                            # OpenAI-style, incl. sk-proj-
    (("k_live_", "k_test_"), r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}"),  # Stripe secret/restricted
    (("nvapi-",), r"\bnvapi-[A-Za-z0-9\-_]{20,}"),                      # NVIDIA
    (("mko_",), r"\bmko_[A-Za-z0-9_]{16,}"),                            # Meko
    (("hf_",), r"\bhf_[A-Za-z0-9]{30,}"),                               # Hugging Face
    (("gsk_",), r"\bgsk_[A-Za-z0-9]{20,}"),                             # Groq
    (("npm_",), r"\bnpm_[A-Za-z0-9]{36}\b"),                            # npm
    (("xox", "xapp-"), r"\b(?:xox[abeprs]|xapp)[-.][A-Za-z0-9.\-]{10,}"),  # Slack
    (("hooks.slack.com",), r"hooks\.slack\.com/services/[A-Za-z0-9/]+"),  # Slack webhook
    (("/api/webhooks/",), r"/api/webhooks/\d+/[A-Za-z0-9\-_]+"),        # Discord webhook
    (("akia", "asia"), r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),               # AWS key id
    (("aiza",), r"\bAIza[0-9A-Za-z\-_]{35}\b"),                         # Google API
    (("ya29.",), r"\bya29\.[A-Za-z0-9\-_]{20,}"),                       # Google OAuth access token
    (("sg.",), r"\bSG\.[A-Za-z0-9\-_]{16,}\.[A-Za-z0-9\-_]{16,}"),      # SendGrid
    ((":aa",), r"\b\d{8,10}:AA[A-Za-z0-9\-_]{30,}"),                    # Telegram bot
    (("eyj",), r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT
    (("sbp_", "sb_secret_"), r"\b(?:sbp|sb_secret)_[A-Za-z0-9_\-]{20,}"),  # Supabase
    (("aq.",), r"\bAQ\.[A-Za-z0-9\-_]{30,}"),                           # Google AI Studio
    (("gocspx-",), r"\bGOCSPX-[A-Za-z0-9\-_]{20,}"),                    # Google OAuth client secret
    (("xai-", "pplx-"), r"\b(?:xai|pplx)-[A-Za-z0-9\-_]{40,}"),         # xAI, Perplexity
    (("r8_",), r"\br8_[A-Za-z0-9]{30,}"),                               # Replicate
    (("tvly-",), r"\btvly-[A-Za-z0-9\-_]{20,}"),                        # Tavily
    (("fc-",), r"\bfc-[0-9a-f]{32}\b"),                                 # Firecrawl
    (("sk_",), r"\bsk_[0-9a-f]{48}\b"),                                 # ElevenLabs
    (("sk",), r"\bSK[0-9a-f]{32}\b"),                                   # Twilio API key
    (("whsec_",), r"\bwhsec_[A-Za-z0-9+/=]{20,}"),                      # Stripe webhook
    (("glptt-", "gldt-", "glrt-", "glcbt-"), r"\bgl(?:ptt|dt|rt|cbt)-[A-Za-z0-9\-_]{20,}"),  # GitLab CI
    (("pypi-",), r"\bpypi-AgE[A-Za-z0-9\-_]{40,}"),                     # PyPI
    (("dckr_",), r"\bdckr_[po]at_[A-Za-z0-9\-_]{20,}"),                 # Docker Hub
    (("_v1_",), r"\bdo[opr]_v1_[0-9a-f]{40,}"),                         # DigitalOcean
    (("shp",), r"\bshp(?:at|ca|pa|ss)_[0-9a-fA-F]{32}"),                # Shopify
    (("lin_api_", "lin_oauth_"), r"\blin_(?:api|oauth)_[A-Za-z0-9]{20,}"),  # Linear
    (("ntn_",), r"\bntn_[A-Za-z0-9]{30,}"),                             # Notion
    (("figd_",), r"\bfigd_[A-Za-z0-9\-_]{20,}"),                        # Figma
    (("sntry",), r"\bsntry[su]_[A-Za-z0-9+/=_\-]{20,}"),                # Sentry
    (("atatt3", "atctt3"), r"\bAT[AC]TT3[A-Za-z0-9\-_=]{40,}"),         # Atlassian
    (("hvs.", "hvb."), r"\bhv[sb]\.[A-Za-z0-9\-_]{20,}"),               # HashiCorp Vault
    (("pmak-",), r"\bPMAK-[0-9a-f]{24}-[0-9a-f]{30,}"),                 # Postman
    (("npg_",), r"\bnpg_[A-Za-z0-9]{12,}"),                             # Neon
    (("vcp_", "nfp_"), r"\b(?:vcp|nfp)_[A-Za-z0-9]{24,}"),              # Vercel, Netlify
    (("re_",), r"\bre_[A-Za-z0-9]{8}_[A-Za-z0-9]{24}\b"),               # Resend
    (("age-secret-key-1",), r"\bAGE-SECRET-KEY-1[0-9A-Z]{50,}"),        # age
    # PEM or PGP key; one cut off before its END line is redacted as far as the key material goes
    (("private key",), r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
                       r"(?:.*?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|[\w\s+/=:,>\\-]*)"),
    (("bearer",), r"(?i)\bBearer\s+[A-Za-z0-9\-_.=~+/]{20,}"),          # HTTP bearer tokens
    (("authorization",), r"(?i)\bAuthorization:\s*Basic\s+[A-Za-z0-9+/=]{12,}"),  # HTTP basic auth
    (("://",), r"(?<=://)(?:[^/\s:@]*:[^/\s@]{3,}|[A-Za-z0-9\-_]{20,})(?=@)"),  # user:password@, token@ in URLs
]
SECRET_PATTERNS = [(hints, re.compile(p)) for hints, p in SECRET_PATTERNS]
# NAME=value where the name mentions a secret: AWS_SECRET_ACCESS_KEY=..., "token": "...",
# also with the \\" quotes of JSON pasted inside a string. The name is kept, the value goes.
# Passwords are often short, so they get a lower length floor. A match starts at the telling
# word, not at the start of the name: scanning every word for one took twice as long.
_IS = r"(?:\\?['\"])?\s*[:=]\s*"
_VALUE = r"(?:\\?['\"])?[A-Za-z0-9\-_/+=.~!@#$%%^&*]{%d,}(?:\\?['\"])?"
_PASSWORD = r"(?:(['\"])[^\s'\"]{6,}\2|" + _VALUE % 6 + ")"
SECRET_ASSIGNMENTS = [
    (("key", "secret", "token", "credential", "authorization"), re.compile(
        r"(?i)((?:(?:api|access|private|account|encryption|signing|master|service)[_-]?key"
        r"|secret|token|credential|authorization)[A-Za-z0-9_]*)" + _IS + _VALUE % 16)),
    (("_key",), re.compile(r"(?<=[A-Z0-9])(_KEY)" + _IS + _VALUE % 16)),
    (("passw", "passphrase", "passcode"), re.compile(
        r"(?i)((?:password|passwd|passphrase|passcode)[A-Za-z0-9_]*)" + _IS + _PASSWORD)),
    (("_pass", "_pwd"), re.compile(r"(?<=[A-Z0-9])(_(?:PASS|PWD))" + _IS + _PASSWORD)),
    # "the password is hunter22": a digit tells a password from ordinary prose
    (("passw", "passphrase", "passcode"), re.compile(
        r"(?i)\b(password|passphrase|passcode)\s+is:?\s+['\"`]?(?=\S*\d)[^\s'\"`]{6,}")),
    (("--",), re.compile(r"(?i)(?<![\w-])(--(?:password|passphrase))\s+['\"]?(?![-$<])[^\s'\"]{6,}['\"]?")),
    (("--",), re.compile(r"(?i)(?<![\w-])(--[a-z\-]*(?:token|secret|api-key))\s+['\"]?(?![-$<])[^\s'\"]{16,}['\"]?")),
    (("curl",), re.compile(r"(\bcurl\b[^\n]{0,400}?\s(?:-u|--user))\s+['\"]?[^\s:'\"]+:[^\s'\"]+['\"]?")),
    (("cookie",), re.compile(r"(?i)\b((?:set-)?cookie):\s*[^\s=;'\"]+=[^\n'\"]{12,}")),
]
REDACTED = "«redacted-secret»"


def redact(t: str) -> str:
    low = t.lower()
    for hints, pat in SECRET_PATTERNS:
        if any(h in low for h in hints):
            t = pat.sub(REDACTED, t)
    for hints, pat in SECRET_ASSIGNMENTS:
        if any(h in low for h in hints):
            t = pat.sub(lambda m: f"{m.group(1)}={REDACTED}", t)
    return t


def redact_note(t: str) -> str:
    """Redact a finished note block by block, so one match can never run into the next message."""
    return "\n\n".join(redact(block) for block in t.split("\n\n"))


def clean_text(t: str) -> str:
    if "<" in t or "Caveat:" in t:
        for pat in NOISE_PATTERNS:
            t = pat.sub("", t)
    return redact(t).strip()


FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def close_fence(t: str) -> str:
    """An unclosed code fence would swallow the rest of the note."""
    fence = ""
    for ln in t.splitlines():
        m = FENCE.match(ln)
        if not m:
            continue
        mark, info = m.groups()
        if not fence:
            fence = "" if mark[0] == "`" and "`" in info else mark
        elif mark.startswith(fence) and not info.strip():
            fence = ""
    return f"{t}\n{fence}" if fence else t


def truncate(t: str, limit: int = MAX_MSG_CHARS) -> str:
    if len(t) <= limit:
        return close_fence(t)
    return close_fence(t[:limit].rstrip()) + f"\n\n*…truncated ({len(t):,} chars total)*"


def quote(t: str) -> str:
    return "\n".join("> " + ln for ln in t.splitlines())


def parse_ts(ts: str):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
    except Exception:
        return None


def human_num(n: int) -> str:
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}k"
    return str(n)


def yaml_str(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def encode_path(path: str) -> str:
    """How Claude Code names a project folder: every non-alphanumeric -> '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def project_prefixes() -> tuple:
    home = encode_path(HOME)
    root = encode_path(PROJECTS_ROOT)
    return (
        # Windows machine this vault was first built on (kept so names stay stable)
        "C--CLAUDE-PROJECTS-", "C--Users-kkjjk-Downloads-", "C--Users-kkjjk",
        # this machine
        root + "-", home + "-Downloads-", home,
    )


def pretty_project(dirname: str) -> str:
    """C--CLAUDE-PROJECTS-RANE-CDC-simu            ->  RANE-CDC-simu
    -Users-me-Documents-Projects-Claude-mysite  ->  mysite
    -Users-me                                   ->  Home Directory"""
    n = dirname
    for prefix in project_prefixes():
        # macOS paths are case-insensitive: ~/Documents/Projects/claude is the same folder
        if n.lower().startswith(prefix.lower()):
            n = n[len(prefix):] or "Home Directory"
            break
    n = n.strip("-") or dirname
    if len(n) > 48:
        n = n[:48].rstrip("-") + "…"
    return n


# ----------------------------------------------------------- transcript -----


def parse_transcript(path: str) -> dict | None:
    """Extract a readable conversation + stats from one .jsonl transcript."""
    turns = []                 # [{role, text, ts}] or {'role':'tools', ...}
    pending_tools = Counter()
    title = None
    cwd = None
    branch = None
    session_id = os.path.splitext(os.path.basename(path))[0]
    first_ts = last_ts = None
    custom_title = None
    out_tokens = {}            # message id -> output tokens (one message spans several lines)
    tool_totals = Counter()
    files_touched = Counter()
    artifacts = []
    sidechain_msgs = 0
    models = Counter()

    def flush_tools():
        nonlocal pending_tools
        if pending_tools:
            turns.append({"role": "tools", "tools": pending_tools.copy()})
            pending_tools = Counter()

    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return None

    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                if "\\ud" in line:           # half an emoji cannot be written as UTF-8
                    d = json.loads(json.dumps(d, ensure_ascii=False).encode("utf-8", "replace"))
            except (ValueError, RecursionError):
                continue
            if not isinstance(d, dict):
                continue

            ty = d.get("type")

            if ty == "ai-title" and isinstance(d.get("aiTitle"), str):
                title = d["aiTitle"]
                continue
            if ty == "custom-title" and isinstance(d.get("customTitle"), str):
                custom_title = d["customTitle"]
                continue
            if ty == "frame-link" and isinstance(d.get("frameUrl"), str):
                artifacts.append(redact(d["frameUrl"]))
                continue
            if ty not in ("user", "assistant"):
                continue

            cwd = d.get("cwd") or cwd
            branch = d.get("gitBranch") or branch
            ts = parse_ts(d.get("timestamp"))
            if ts:
                first_ts = first_ts or ts
                last_ts = ts

            if d.get("isSidechain"):
                sidechain_msgs += 1
                continue
            # isMeta: caveats and image-path notes the harness adds, not the user speaking
            if d.get("isMeta") or d.get("isApiErrorMessage"):
                continue

            msg = d.get("message")
            msg = msg if isinstance(msg, dict) else {}
            content = msg.get("content")
            if isinstance(msg.get("model"), str):
                models[msg["model"]] += 1
            usage = msg.get("usage")
            if isinstance(usage, dict) and isinstance(usage.get("output_tokens"), int):
                out_tokens[str(msg.get("id") or d.get("uuid") or len(out_tokens))] = usage["output_tokens"]

            texts = []
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text" and isinstance(b.get("text"), str):
                        texts.append(b["text"])
                    elif bt == "tool_use":
                        name = str(b.get("name") or "tool")
                        tool_totals[name] += 1
                        pending_tools[name] += 1
                        inp = b.get("input")
                        fp = (inp.get("file_path") or inp.get("notebook_path")) if isinstance(inp, dict) else None
                        if isinstance(fp, str):
                            files_touched[fp] += 1
                    elif bt == "image":
                        texts.append("*[image]*")
                    elif bt == "document":
                        texts.append("*[document]*")
                    # tool_result deliberately dropped — that is the bulk

            body = clean_text("\n\n".join(t for t in texts if t))
            if not body:
                continue
            if body.startswith("[Request interrupted"):
                body = "*[interrupted]*"

            flush_tools()
            turns.append({"role": "summary" if d.get("isCompactSummary") else d["type"], "text": body, "ts": ts})

    flush_tools()

    real = [t for t in turns if t["role"] in ("user", "assistant")]
    if len(real) < MIN_MESSAGES:
        return None

    user_texts = [t["text"] for t in turns if t["role"] == "user"]
    title = make_title([t for t in (custom_title, title) if t] + user_texts) \
        or make_title([t["text"] for t in turns if t["role"] == "assistant"]) \
        or "Untitled session"

    return {
        "session_id": session_id,
        "title": title,
        "turns": turns,
        "cwd": cwd,
        "branch": branch,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "tokens_out": sum(out_tokens.values()),
        "tools": tool_totals,
        "files": files_touched,
        "artifacts": artifacts,
        "sidechain": sidechain_msgs,
        "user_msgs": sum(1 for t in real if t["role"] == "user"),
        "asst_msgs": sum(1 for t in real if t["role"] == "assistant"),
        "models": models,
        "size": os.path.getsize(path),
    }


# ------------------------------------------------------------ rendering -----


def render_session(s: dict, project: str) -> str:
    date = s["first_ts"].strftime("%Y-%m-%d") if s["first_ts"] else "unknown"
    time_s = s["first_ts"].strftime("%H:%M") if s["first_ts"] else ""
    dur = ""
    if s["first_ts"] and s["last_ts"]:
        mins = int((s["last_ts"] - s["first_ts"]).total_seconds() // 60)
        dur = f"{mins//60}h {mins%60}m" if mins >= 60 else f"{mins}m"

    top_tools = ", ".join(f"`{k}` ×{v}" for k, v in s["tools"].most_common(6)) or "—"

    out = []
    out.append("---")
    out.append("type: session")
    out.append(f"project: {yaml_str(project)}")
    out.append(f"title: {yaml_str(s['title'])}")
    out.append(f"date: {date}")
    out.append(f"session_id: {s['session_id']}")
    out.append(f"messages: {s['user_msgs'] + s['asst_msgs']}")
    out.append(f"prompts: {s['user_msgs']}")
    out.append(f"tool_calls: {sum(s['tools'].values())}")
    out.append(f"tokens_out: {s['tokens_out']}")
    if s["branch"]:
        out.append(f"branch: {yaml_str(s['branch'])}")
    out.append("tags:\n  - claude/session\n  - " + "project/" + re.sub(r"[^A-Za-z0-9_-]", "-", project))
    out.append("---")
    out.append("")
    out.append(f"# {s['title']}")
    out.append("")
    out.append(f"> [!info]+ Session · [[{project}]]")
    out.append(f"> **{date}** {time_s}{' · ' + dur if dur else ''}"
               f" · **{s['user_msgs']}** prompts · **{sum(s['tools'].values())}** tool calls"
               f" · **{human_num(s['tokens_out'])}** tokens out")
    out.append(f"> Tools: {top_tools}")
    if s["sidechain"]:
        out.append(f"> Subagent messages: {s['sidechain']}")
    if s["files"]:
        shown = ", ".join(f"`{os.path.basename(p)}`" for p, _ in s["files"].most_common(8))
        out.append(f"> Files: {shown}")
    for url in s["artifacts"][:5]:
        out.append(f"> Artifact: {url}")
    out.append("")

    final = next((t["text"] for t in reversed(s["turns"]) if t["role"] == "assistant"), "")
    if final:
        out.append("> [!success]+ Final result")
        out.append(quote(truncate(final, 3000)))
        out.append("")

    out.append("---")
    out.append("")

    total = 0
    for t in s["turns"]:
        if total > MAX_NOTE_CHARS:
            out.append("\n> [!warning] Conversation truncated — note size limit reached.")
            break
        if t["role"] == "tools":
            summary = " · ".join(f"`{k}`×{v}" if v > 1 else f"`{k}`"
                                 for k, v in t["tools"].most_common(10))
            out.append(f"> [!abstract]- ⚙️ {sum(t['tools'].values())} tool calls")
            out.append(f"> {summary}")
            out.append("")
        elif t["role"] == "summary":
            body = truncate(t["text"])
            out.append("> [!note]- 📦 Context compacted: summary of the earlier conversation")
            out.append(quote(body))
            out.append("")
            total += len(body)
        elif t["role"] == "user":
            stamp = t["ts"].strftime("%H:%M") if t.get("ts") else ""
            body = truncate(t["text"])
            out.append(f"> [!question]+ 👤 You{' · ' + stamp if stamp else ''}")
            out.append(quote(body))
            out.append("")
            total += len(body)
        else:
            body = truncate(t["text"])
            out.append(body)
            out.append("")
            total += len(body)

    out.append("")
    out.append("---")
    out.append(f"*Back to [[{project}]] · [[Home]]*")
    return "\n".join(out)


def link(folder: str, s: dict, sep: str = "|", limit: int = 200) -> str:
    """Wikilink by path: two projects can each have a note of the same name. A session
    whose note was deleted from the vault is named without a dead link."""
    label = re.sub(r"[\[\]|]+", " ", s["title"])[:limit].strip() or s["note"]
    return label if s.get("missing") else f"[[{folder}/{s['note']}{sep}{label}]]"


def render_project(project: str, sessions: list, memories: list, meta: dict) -> str:
    sessions = sorted(sessions, key=lambda s: s["first_ts"] or datetime.min.replace(tzinfo=timezone.utc),
                      reverse=True)
    total_prompts = sum(s["user_msgs"] for s in sessions)
    total_tools = sum(sum(s["tools"].values()) for s in sessions)
    total_tokens = sum(s["tokens_out"] for s in sessions)
    tool_mix = Counter()
    files = Counter()
    for s in sessions:
        tool_mix.update(s["tools"])
        files.update(s["files"])

    first = min((s["first_ts"] for s in sessions if s["first_ts"]), default=None)
    last = max((s["last_ts"] for s in sessions if s["last_ts"]), default=None)

    out = []
    out.append("---")
    out.append("type: project")
    out.append(f"project: {yaml_str(project)}")
    out.append(f"path: {yaml_str(meta.get('cwd') or '')}")
    out.append(f"sessions: {len(sessions)}")
    out.append(f"prompts: {total_prompts}")
    out.append(f"tool_calls: {total_tools}")
    if first:
        out.append(f"first_activity: {first.strftime('%Y-%m-%d')}")
    if last:
        out.append(f"last_activity: {last.strftime('%Y-%m-%d')}")
    out.append("tags:\n  - claude/project\n  - " + "project/" + re.sub(r"[^A-Za-z0-9_-]", "-", project))
    out.append("---")
    out.append("")
    out.append(f"# {project}")
    out.append("")
    out.append("> [!abstract]+ At a glance")
    if meta.get("cwd"):
        out.append(f"> **Path** `{meta['cwd']}`")
    out.append(f"> **{len(sessions)}** sessions · **{total_prompts}** prompts · "
               f"**{total_tools}** tool calls · **{human_num(total_tokens)}** tokens generated")
    if first and last:
        out.append(f"> **Active** {first.strftime('%d %b %Y')} → {last.strftime('%d %b %Y')}")
    if tool_mix:
        out.append("> **Tool mix** " + " · ".join(f"`{k}` {v}" for k, v in tool_mix.most_common(6)))
    out.append("")

    if memories:
        out.append("## 🧠 Memory")
        out.append("")
        for m in memories:
            desc = f" — {m['description']}" if m.get("description") else ""
            out.append(f"- {link('Memory/' + sanitize(project), m)}{desc}")
        out.append("")

    out.append("## 🗂 Sessions")
    out.append("")
    out.append("| Date | Session | Prompts | Tools |")
    out.append("|:--|:--|--:|--:|")
    sep = "\\|"                           # a bare | would end the table cell
    for s in sessions:
        d = s["first_ts"].strftime("%Y-%m-%d") if s["first_ts"] else "—"
        out.append(f"| {d} | {link('Sessions/' + sanitize(s['project']), s, sep, 58)} | {s['user_msgs']} | {sum(s['tools'].values())} |")
    out.append("")

    if files:
        out.append("## 📄 Most-touched files")
        out.append("")
        for p, c in files.most_common(12):
            out.append(f"- `{p}` — {c}×")
        out.append("")

    out.append("---")
    out.append("*[[Home]]*")
    return "\n".join(out)


def render_home(projects: list, stats: dict) -> str:
    projects = sorted(projects, key=lambda p: p["last"] or datetime.min.replace(tzinfo=timezone.utc),
                      reverse=True)
    out = []
    out.append("---")
    out.append("type: dashboard")
    out.append(f"generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    out.append("tags:\n  - claude/home")
    out.append("---")
    out.append("")
    out.append("# 🧠 Claude Mind")
    out.append("")
    out.append("> [!tip]+ Memory bank")
    out.append(f"> **{stats['projects']}** projects · **{stats['sessions']}** sessions · "
               f"**{stats['prompts']}** prompts · **{stats['tools']}** tool calls · "
               f"**{human_num(stats['tokens'])}** tokens generated")
    out.append(f"> Last sync **{datetime.now().strftime('%d %b %Y, %H:%M')}**")
    out.append("")
    out.append("## 📌 Projects")
    out.append("")
    out.append("| Project | Last active | Sessions | Prompts | Memory |")
    out.append("|:--|:--|--:|--:|--:|")
    for p in projects:
        last = p["last"].strftime("%Y-%m-%d") if p["last"] else "—"
        out.append(f"| [[{p['name']}]] | {last} | {p['sessions']} | {p['prompts']} | {p['memories'] or ''} |")
    out.append("")

    if stats["recent"]:
        out.append("## 🕒 Recent sessions")
        out.append("")
        for s in stats["recent"]:
            d = s["first_ts"].strftime("%Y-%m-%d") if s["first_ts"] else "—"
            out.append(f"- `{d}` {link('Sessions/' + sanitize(s['project']), s, limit=64)} — [[{s['project']}]]")
        out.append("")

    if stats["tool_mix"]:
        out.append("## 🛠 Tool usage")
        out.append("")
        out.append("| Tool | Calls |")
        out.append("|:--|--:|")
        for k, v in stats["tool_mix"].most_common(12):
            out.append(f"| `{k}` | {v} |")
        out.append("")

    out.append("---")
    out.append("*[[How This Vault Works]] · [[Sync Log]]*")
    return "\n".join(out)


# ------------------------------------------------------------ vault init ----

OBSIDIAN_CONFIG = {
    "app.json": {
        "attachmentFolderPath": "Meta/attachments",
        "alwaysUpdateLinks": True,
        "newLinkFormat": "shortest",
        "useMarkdownLinks": False,
        "showLineNumber": True,
        "readableLineLength": True,
        "strictLineBreaks": False,
        "showInlineTitle": False,
        "showUnsupportedFiles": False,
        "defaultViewMode": "preview",
    },
    "appearance.json": {
        "accentColor": "#c96442",
        "theme": "obsidian",
        "interfaceFontFamily": "",
        "textFontFamily": "",
        "baseFontSize": 16,
        "cssTheme": "",
    },
    "core-plugins.json": [
        "file-explorer", "global-search", "switcher", "graph", "backlink",
        "outgoing-link", "tag-pane", "page-preview", "note-composer",
        "command-palette", "editor-status", "bookmarks", "outline",
        "word-count", "file-recovery", "properties", "random-note",
    ],
    "graph.json": {
        "collapse-filter": True,
        "search": "",
        "showTags": True,
        "showAttachments": False,
        "hideUnresolved": True,
        "showOrphans": False,
        "collapse-color-groups": False,
        "colorGroups": [
            {"query": "tag:#claude/project", "color": {"a": 1, "rgb": 13221954}},
            {"query": "tag:#claude/session", "color": {"a": 1, "rgb": 5025616}},
            {"query": "tag:#claude/memory", "color": {"a": 1, "rgb": 14456020}},
            {"query": "tag:#claude/home", "color": {"a": 1, "rgb": 16777215}},
        ],
        "collapse-display": False,
        "showArrow": False,
        "textFadeMultiplier": -0.5,
        "nodeSizeMultiplier": 1.4,
        "lineSizeMultiplier": 1,
        "collapse-forces": False,
        "centerStrength": 0.52,
        "repelStrength": 12,
        "linkStrength": 1,
        "linkDistance": 190,
        "scale": 0.8,
        "close": False,
    },
    "hotkeys.json": {},
}

HOW_IT_WORKS = """---
type: meta
tags:
  - claude/meta
---

# How This Vault Works

> [!info] This vault is generated: a re-sync refreshes `Sessions/`, `Projects/` and
> `Memory/`. Write your own notes anywhere else; links to generated notes survive. If
> you do edit a generated note, your version is kept in `Meta/Edited notes/` when the
> sync refreshes it.

## Layout

| Folder | What lives there |
|:--|:--|
| `Projects/` | One note per Claude Code project — stats, session index, hot files |
| `Sessions/` | One note per conversation — your prompts, Claude's replies, collapsed tool calls |
| `Memory/` | Claude's own persistent memory files, copied with secrets redacted |
| `Meta/` | This note, the sync log, attachments |

## Refreshing

```sh
python3 sync_vault.py              # incremental
python3 sync_vault.py --dry-run    # show what would change, write nothing
python3 sync_vault.py --full       # re-parse every transcript
```

Incremental runs only re-parse transcripts whose size or mtime changed, so a
sync after one session is near-instant. Hook it to Claude Code's `SessionEnd`
event to run it automatically when a session closes.

## What the sync will and won't touch

- It never deletes anything.
- It only overwrites notes it generated itself (ones tagged `claude/...`). A
  hand-written note that happens to share a name is skipped and reported.
- A session note you rename inside its folder keeps its new name.
- Sessions from another machine, or whose transcript has since been cleaned
  up, stay listed in Home and in their project note.

## What is dropped on purpose

Tool *results* (file dumps, command output, screenshots) are not imported —
they are ~95% of the raw log volume and add no recall value. Tool *calls* are
kept, collapsed into one foldable line per turn. Subagent side-conversations
are counted but not transcribed.

## Reading tips

- Graph view is colour-coded: projects, sessions, memory.
- Every session note has `tags: claude/session` + `project/<name>` — search
  `tag:#project/RANE-CDC` to pull one project's whole history.
- Properties panel exposes `prompts`, `tool_calls`, `tokens_out` for sorting.

*[[Home]]*
"""




def ensure_vault(w: VaultWriter):
    for sub in ("Projects", "Sessions", "Memory", "Meta", "Meta/attachments", ".obsidian", ".sync"):
        w.makedirs(*sub.split("/"))
    for fname, data in OBSIDIAN_CONFIG.items():
        # Only seeded once: after that .obsidian belongs to the user.
        if not os.path.exists(os.path.join(w.vault, ".obsidian", fname)):
            w.write((".obsidian", fname), json.dumps(data, indent=2), require_generated=False)
    w.write(("Meta", "How This Vault Works.md"), HOW_IT_WORKS)


# ----------------------------------------------------------------- main -----


def add_vault_tags(body: str, project: str) -> str:
    """Tag a memory file for the vault, merging into any tags it already has."""
    items = ["claude/memory", "project/" + re.sub(r"[^A-Za-z0-9_-]", "-", project)]
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            front, rest = body[:end + 1], body[end + 1:]
            m = re.search(r"^tags:[ \t]*(.*)\n", front, re.M)
            if m:                             # "tags: [a, b]" becomes a list, so ours can join it
                items += [t for t in (x.strip(" \t\"'") for x in m.group(1).strip("[] \t").split(",")) if t]
                front = front[:m.start()] + "tags:\n" + "".join(f"  - {t}\n" for t in items) + front[m.end():]
            else:
                front += "tags:\n" + "".join(f"  - {t}\n" for t in items)
            return front + rest
    return "---\ntags:\n" + "".join(f"  - {t}\n" for t in items) + "---\n\n" + body


def read_memory_files(src_dir: str, project: str, w: VaultWriter, taken: set,
                      owners: dict = None) -> list:
    """Copy one project's memory files into Memory/<project>/.

    `owners` maps a memory note (vault-relative path) to the source file it
    was copied from. A note is only rewritten from the file that owns it; a
    note with the same name from somewhere else (another machine, or written
    before ownership was recorded) is left alone and the new file gets a
    suffixed name instead.
    """
    owners = {} if owners is None else owners
    out = []
    mem_dir = os.path.join(src_dir, "memory")
    if not os.path.isdir(mem_dir):
        return out
    p_safe = sanitize(project)
    for fn in sorted(listdir(mem_dir, w)):
        if not fn.endswith(".md") or fn.upper() == "MEMORY.MD":
            continue
        src = os.path.join(mem_dir, fn)
        try:
            with open(src, encoding="utf-8", errors="replace") as f:
                raw = redact(f.read())     # before name/description reach the project note
        except OSError:
            continue
        name = re.search(r"^name:\s*(.+)$", raw, re.M)
        desc = re.search(r"^description:\s*(.+)$", raw, re.M)
        mtype = re.search(r"^\s*type:\s*(.+)$", raw, re.M)
        title = (name.group(1).strip().strip("\"'") if name else os.path.splitext(fn)[0])
        folder = os.path.join("Memory", p_safe)

        def free(n: str) -> bool:
            rel = os.path.join(folder, n + ".md")
            if n in taken:
                return False
            if rel in owners:
                return owners[rel] == src
            return not os.path.exists(os.path.join(w.vault, rel))

        mine = next((os.path.splitext(os.path.basename(r))[0] for r, o in owners.items()
                     if o == src and os.path.dirname(r) == folder), None)
        if mine and mine not in taken:
            note = mine                   # keep the name it was first given
        else:
            # Two memory files with the same `name:` used to overwrite each other.
            note = sanitize(title)
            if not free(note):
                note = sanitize(f"{title} ({os.path.splitext(fn)[0]})")
            base, i = note, 2
            while not free(note):
                note = f"{base} ({i})"
                i += 1
        taken.add(note)
        owners[os.path.join(folder, note + ".md")] = src
        body = add_vault_tags(raw, project)
        body += f"\n\n---\n*Memory of [[{project}]] · [[Home]]*\n"
        w.write(("Memory", p_safe, note + ".md"), body)
        out.append({
            "note": note,
            "title": title,
            "description": desc.group(1).strip() if desc else "",
            "type": mtype.group(1).strip() if mtype else "",
        })
    return out


def existing_memories(w: VaultWriter, project: str, known: set) -> list:
    """Memory notes already in the vault for this project that this run did
    not produce (their source is on another machine, or gone). They are
    still listed in the project note."""
    folder = os.path.join(w.vault, "Memory", sanitize(project))
    out = []
    if not os.path.isdir(folder):
        return out
    for fn in sorted(os.listdir(folder)):
        note = os.path.splitext(fn)[0]
        if not fn.endswith(".md") or note in known:
            continue
        try:
            with open(os.path.join(folder, fn), encoding="utf-8", errors="replace") as f:
                text = f.read(8192)
        except OSError:
            continue
        if not VaultWriter.is_generated(text):
            continue
        name = re.search(r"^name:\s*(.+)$", text, re.M)
        desc = re.search(r"^description:\s*(.+)$", text, re.M)
        out.append({
            "note": note,
            "title": name.group(1).strip().strip("\"'") if name else note,
            "description": desc.group(1).strip() if desc else "",
            "type": "",
        })
    return out


def load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def hydrate(entry: dict) -> dict:
    s = dict(entry)
    s["first_ts"] = parse_ts(s.get("first_iso"))
    s["last_ts"] = parse_ts(s.get("last_iso"))
    s["tools"] = Counter(s.get("tools") or {})
    s["files"] = Counter(s.get("files") or {})
    s.setdefault("user_msgs", 0)
    s.setdefault("asst_msgs", 0)
    s.setdefault("tokens_out", 0)
    s.setdefault("title", s.get("note") or "Untitled session")
    return s


def note_session_id(path: str):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(4096)
    except OSError:
        return None
    m = re.search(r"^session_id:\s*(\S+)", head, re.M)
    return m.group(1) if m else None


def session_notes_on_disk(w: VaultWriter) -> dict:
    """{session_id: (project folder, note name, first 4 KB)} for every generated session note."""
    out = {}
    root = os.path.join(w.vault, "Sessions")
    for folder in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        d = os.path.join(root, folder)
        if os.path.islink(d) or not os.path.isdir(d):
            continue
        for fn in sorted(listdir(d, w)):
            sid = note_session_id(os.path.join(d, fn)) if fn.endswith(".md") else None
            if sid and sid not in out:
                with open(os.path.join(d, fn), encoding="utf-8", errors="replace") as f:
                    head = f.read(4096)
                if VaultWriter.is_generated(head):
                    out[sid] = (folder, fn[:-3], head)
    return out


def entry_from_note(sid: str, folder: str, note: str, head: str) -> dict:
    """Cache entry for a session known only from its note (the cache was lost)."""
    def field(name, default=""):
        m = re.search(rf"^{name}: (.*)$", head, re.M)
        return m.group(1) if m else default

    def number(name):
        return int(field(name, "0")) if field(name, "0").isdigit() else 0
    when = re.search(r"^> \*\*(\d{4}-\d\d-\d\d)\*\* (\d\d:\d\d)", head, re.M)
    iso = "T".join(when.groups()) if when else ""
    tools = re.search(r"^> Tools: (.*)$", head, re.M)
    title = re.sub(r'\\(["\\])', r"\1", field("title")[1:-1]) or note
    return {"session_id": sid, "title": title, "note": note, "project": folder, "cwd": "",
            "user_msgs": number("prompts"), "asst_msgs": max(0, number("messages") - number("prompts")),
            "tokens_out": number("tokens_out"), "files": {}, "first_iso": iso, "last_iso": iso,
            "tools": {k: int(v) for k, v in re.findall(r"`([^`]+)` ×(\d+)", tools.group(1))} if tools else {}}


def reconcile(w: VaultWriter, cache: dict, present: set, rebuild: bool) -> None:
    """Match the cache to the notes and transcripts that exist now, so a session never
    gets a second note after a rename, a moved project folder or a lost cache."""
    def path(e):
        return os.path.join(w.vault, "Sessions", sanitize(e["project"]), e["note"] + ".md")
    known = {k: e for k, e in cache.items() if isinstance(e, dict) and e.get("note") and e.get("project")}
    lost = [e for e in known.values() if not os.path.exists(path(e))]
    if lost or rebuild:
        disk = session_notes_on_disk(w)
        for e in lost:                        # renamed in Obsidian: follow it
            folder, note, _ = disk.get(e.get("session_id"), ("", "", ""))
            if folder == sanitize(e["project"]):
                e["note"] = note
        ids = {e.get("session_id") for e in known.values()}
        for sid, (folder, note, head) in disk.items():
            if sid not in ids:
                cache["vault:" + sid] = known["vault:" + sid] = entry_from_note(sid, folder, note, head)
    gone = {e.get("session_id"): k for k, e in known.items() if k not in present}
    for key in sorted(present - known.keys()):
        old = gone.pop(os.path.splitext(os.path.basename(key))[0], None)
        if old:
            cache[key] = cache.pop(old)


def listdir(path: str, w: VaultWriter) -> list:
    try:
        return os.listdir(path)
    except OSError as e:
        w.skipped.append((path, f"unreadable: {e.strerror or e}"))
        return []


def parse_job(path: str):
    """(parsed, None), or (None, error) for a transcript the parser cannot handle,
    so one odd file never stops the whole sync."""
    try:
        return parse_transcript(path), None
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


PARALLEL_BYTES = 64 << 20   # below this, starting worker processes costs more than it saves


def parse_many(jobs: list):
    """Yield parse_job(path) for each (path, size), in order. Large batches (a first
    sync, --full, a parser upgrade) use every core."""
    paths = [p for p, _ in jobs]
    if len(paths) > 1 and sum(size for _, size in jobs) > PARALLEL_BYTES:
        try:
            from concurrent.futures import BrokenExecutor, ProcessPoolExecutor
            ex = ProcessPoolExecutor(min(len(paths), os.cpu_count() or 1))
        except (ImportError, NotImplementedError, OSError):
            ex = None                     # no process support here: parse serially
        if ex:
            done = 0
            try:
                for result in ex.map(parse_job, paths):
                    done += 1
                    yield result
                return
            except BrokenExecutor:
                paths = paths[done:]          # a worker was killed (out of memory): go on one by one
            finally:
                ex.shutdown(cancel_futures=True)
    yield from map(parse_job, paths)


def run(vault: str, claude_dir: str, full: bool = False, dry_run: bool = False,
        quiet: bool = False) -> dict:
    """One sync. Returns a summary dict (also used by the tests)."""
    w = VaultWriter(vault, dry_run=dry_run)
    summary = {"code": 0, "writer": w, "parsed": 0, "cached": 0, "retained": 0,
               "sessions": 0, "projects": 0, "started": time.monotonic()}

    if not os.path.isdir(claude_dir):
        print(f"No Claude project history at {claude_dir}", file=sys.stderr)
        summary["code"] = 1
        return summary

    ensure_vault(w)

    state_path = os.path.join(w.vault, ".sync", "state.json")
    cache_path = os.path.join(w.vault, ".sync", "cache.json")
    # The cache is always loaded, even with --full: it is the record of which
    # note belongs to which session, and of sessions whose transcript is no
    # longer on this disk. --full only stops it being used to skip parsing.
    cache = load_json(cache_path)
    state = {} if full or not cache else load_json(state_path)
    # First run of this version, --full or a lost cache: go over the notes already in the vault too.
    rebuild = state.get("vault") != [PARSER_VERSION]
    mem_owners = load_json(os.path.join(w.vault, ".sync", "memories.json"))

    listing = []                          # (folder, project, [(transcript, signature)])
    for dirname in sorted(listdir(claude_dir, w)):
        src_dir = os.path.join(claude_dir, dirname)
        if not os.path.isdir(src_dir):
            continue
        files = []
        for fn in sorted(f for f in listdir(src_dir, w) if f.endswith(".jsonl")):
            fp = os.path.join(src_dir, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            files.append((fp, [st.st_size, int(st.st_mtime), PARSER_VERSION]))
        listing.append((src_dir, pretty_project(dirname), files))

    reconcile(w, cache, {key for _, _, files in listing for key, _ in files}, rebuild)

    if rebuild:
        for entry in cache.values():
            if isinstance(entry, dict) and isinstance(entry.get("title"), str):
                entry["title"] = redact(entry["title"])

    projects = {}

    def bucket(project: str) -> dict:
        p_safe = sanitize(project)
        b = projects.get(p_safe)
        if b is None:
            b = projects[p_safe] = {"name": project, "sessions": [], "memories": [],
                                    "notes": set(), "mem_notes": set(), "cwd": ""}
        return b

    # Claim every note name already owned by a known session, so a new
    # session can never be given (and overwrite) an existing session's note.
    # Earlier versions could hand out the same name twice; for such pairs the
    # note keeps whichever session it actually contains and the other one is
    # renamed and re-rendered.
    owners = {}
    reparse = set()
    for key, entry in sorted(cache.items()):
        if not isinstance(entry, dict) or not entry.get("note") or not entry.get("project"):
            continue
        b = bucket(entry["project"])
        slot = (sanitize(entry["project"]), entry["note"])
        if slot in owners:
            path = os.path.join(w.vault, "Sessions", slot[0], slot[1] + ".md")
            sid = note_session_id(path)
            loser = key if sid != entry.get("session_id") else owners[slot]
            if loser == owners[slot]:
                owners[slot] = key
            reparse.add(loser)
        else:
            owners[slot] = key
        b["notes"].add(entry["note"])

    def free_name(b: dict, base: str, session_id: str) -> str:
        """First free note name. A file already on disk only counts as free
        if it is this very session's note (lost cache), never otherwise."""
        folder = os.path.join(w.vault, "Sessions", sanitize(b["name"]))
        note, i = base, 2
        while True:
            path = os.path.join(folder, note + ".md")
            if note not in b["notes"] and (not os.path.exists(path) or note_session_id(path) == session_id):
                break
            note = f"{base} ({i})"
            i += 1
        b["notes"].add(note)
        return note

    def fresh(key, sig) -> bool:
        """Unchanged since the last run: a cached session, or a transcript known to be empty."""
        prev = cache.get(key)
        return state.get(key) == sig and key not in reparse and (not isinstance(prev, dict) or bool(prev.get("note")))

    # Parsed in this same order below, so results can stream from worker processes.
    results = parse_many([(key, sig[0]) for _, _, files in listing for key, sig in files if not fresh(key, sig)])

    seen = set()
    for src_dir, dir_project, files in listing:
        for key, sig in files:
            seen.add(key)
            prev = cache.get(key) if isinstance(cache.get(key), dict) else None
            # A session keeps the project (and note) it was first filed under.
            project = prev["project"] if prev and prev.get("project") else dir_project
            b = bucket(project)

            if fresh(key, sig):
                if prev:
                    b["sessions"].append(hydrate(prev))
                    summary["cached"] += 1
                continue

            parsed, err = next(results)
            if err:
                w.skipped.append((key, f"could not parse ({err}); kept the previous note, will retry"))
            if not parsed:
                if prev and prev.get("note"):
                    # unreadable right now: keep listing it, retry next run
                    b["sessions"].append(hydrate(prev))
                    summary["retained"] += 1
                elif not err:
                    state[key] = sig
                continue
            summary["parsed"] += 1

            if prev and prev.get("note") and key not in reparse:
                note = prev["note"]           # stable even if the title changed
            else:
                if prev and prev.get("note") and key in reparse:
                    b["notes"].add(prev["note"])
                date = parsed["first_ts"].strftime("%Y-%m-%d") if parsed["first_ts"] else "0000-00-00"
                note = free_name(b, f"{date} {sanitize(parsed['title'], 60)}", parsed["session_id"])
            parsed["note"] = note
            parsed["project"] = project

            refused = len(w.skipped)
            w.write(("Sessions", sanitize(project), note + ".md"), render_session(parsed, project))
            if len(w.skipped) > refused:
                if prev and prev.get("note"):
                    b["sessions"].append(hydrate(prev))
                continue                      # not written: don't record it, retry next run

            slim = {
                "session_id": parsed["session_id"], "title": parsed["title"],
                "note": note, "project": project, "cwd": parsed["cwd"],
                "user_msgs": parsed["user_msgs"], "asst_msgs": parsed["asst_msgs"],
                "tokens_out": parsed["tokens_out"], "tools": dict(parsed["tools"]),
                "files": dict(parsed["files"].most_common(20)),
                "first_iso": parsed["first_ts"].isoformat() if parsed["first_ts"] else "",
                "last_iso": parsed["last_ts"].isoformat() if parsed["last_ts"] else "",
            }
            cache[key] = slim
            state[key] = sig
            b["sessions"].append(hydrate(slim))

        b = bucket(dir_project)
        b["memories"].extend(read_memory_files(src_dir, dir_project, w, b["mem_notes"], mem_owners))

    # Sessions synced earlier whose transcript isn't here any more: from the
    # machine the vault was built on, or history Claude Code has cleaned up.
    # Their notes are still in the vault, so they stay in the indexes.
    for key, entry in sorted(cache.items()):
        if key in seen or not isinstance(entry, dict) or not entry.get("note") or not entry.get("project"):
            continue
        bucket(entry["project"])["sessions"].append(hydrate(entry))
        summary["retained"] += 1

    if rebuild:
        # Notes this run did not render (their source is gone) still get the current redaction.
        for top in ("Sessions", "Memory"):
            for d, _, names in os.walk(os.path.join(w.vault, top)):
                for fn in sorted(names):
                    rel = os.path.relpath(os.path.join(d, fn), w.vault)
                    if fn.endswith(".md") and rel not in w.rendered:
                        w.scrub(rel)
        state["vault"] = [PARSER_VERSION]
    for b in projects.values():
        for s in b["sessions"]:
            s["missing"] = not dry_run and not os.path.exists(
                os.path.join(w.vault, "Sessions", sanitize(s["project"]), s["note"] + ".md"))

    for b in projects.values():
        b["memories"].extend(existing_memories(w, b["name"], {m["note"] for m in b["memories"]}))
    # projects known only from memory notes already in the vault
    mem_root = os.path.join(w.vault, "Memory")
    if os.path.isdir(mem_root):
        for d in sorted(os.listdir(mem_root)):
            if os.path.isdir(os.path.join(mem_root, d)) and d not in projects:
                found = existing_memories(w, d, set())
                if found:
                    bucket(d)["memories"].extend(found)

    all_projects = []
    all_sessions = []
    global_tools = Counter()
    totals = dict(sessions=0, prompts=0, tools=0, tokens=0)
    for p_safe, b in sorted(projects.items()):
        sessions, memories = b["sessions"], b["memories"]
        if not sessions and not memories:
            continue
        meta = {"cwd": next((s.get("cwd") for s in sessions if s.get("cwd")), "")}
        w.write(("Projects", p_safe + ".md"), render_project(b["name"], sessions, memories, meta))
        last = max(((s["last_ts"] or s["first_ts"]) for s in sessions if s["last_ts"] or s["first_ts"]),
                   default=None)
        all_projects.append({
            "name": p_safe, "sessions": len(sessions),
            "prompts": sum(s["user_msgs"] for s in sessions),
            "memories": len(memories), "last": last,
        })
        for s in sessions:
            global_tools.update(s["tools"])
        all_sessions.extend(sessions)
        totals["sessions"] += len(sessions)
        totals["prompts"] += sum(s["user_msgs"] for s in sessions)
        totals["tools"] += sum(sum(s["tools"].values()) for s in sessions)
        totals["tokens"] += sum(s["tokens_out"] for s in sessions)

    recent = sorted([s for s in all_sessions if s["first_ts"]],
                    key=lambda s: s["first_ts"], reverse=True)[:12]
    stats = dict(projects=len(all_projects), recent=recent, tool_mix=global_tools, **totals)
    w.write("Home.md", render_home(all_projects, stats))

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    w.append(("Meta", "Sync Log.md"),
             "---\ntype: meta\ntags:\n  - claude/meta\n---\n\n# Sync Log\n\n",
             f"- `{stamp}` — {totals['sessions']} sessions "
             f"({summary['parsed']} parsed, {summary['cached']} cached, {summary['retained']} kept from "
             f"earlier syncs) across {len(all_projects)} projects\n")

    # cache before state: a crash in between only costs a re-parse, never a stale cache entry
    w.write_json((".sync", "cache.json"), cache)
    w.write_json((".sync", "state.json"), state)
    w.write_json((".sync", "memories.json"), mem_owners)
    w.write_json((".sync", "notes.json"), w.hashes)

    summary.update(sessions=totals["sessions"], projects=len(all_projects))
    report(w, summary, totals["sessions"], len(all_projects), quiet)
    return summary


SHOWN_CHANGES = 20


def report(w: VaultWriter, summary: dict, sessions: int, projects: int, quiet: bool) -> None:
    """What a person running the sync wants to know: where, how much, what changed, what needs a look."""
    # bookkeeping files change on every run; listing them would hide the notes that did
    def note(p):
        return not p.startswith(".sync" + os.sep) and p != os.path.join("Meta", "Sync Log.md")
    created = [p for p in w.created if note(p)]
    updated = [p for p in w.updated if note(p)]
    if not created and updated == ["Home.md"]:
        updated = []                          # only its "last sync" time moved
    vault = w.vault.replace(HOME, "~", 1) if w.vault.startswith(HOME + os.sep) else w.vault
    secs = time.monotonic() - summary["started"]

    def notes(n):
        return f"{n} note{'' if n == 1 else 's'}"

    log(quiet, f"{'Dry run (nothing written) for' if w.dry_run else 'Synced'} {vault}")
    log(quiet, f"  {sessions} sessions in {projects} projects · {summary['parsed']} parsed, "
               f"{summary['cached']} unchanged, {summary['retained']} kept from earlier syncs · {secs:.1f}s")
    if w.dry_run:
        log(quiet, f"  Would create {notes(len(created))} and update {len(updated)}")
    elif created or updated:
        log(quiet, f"  {notes(len(created))} created, {len(updated)} updated")
    else:
        log(quiet, "  Vault is up to date")
    changes = [f"  + {p}" for p in created] + [f"  ~ {p}" for p in updated]
    shown = changes if w.dry_run else changes[:SHOWN_CHANGES]
    for line in shown:
        log(quiet, line)
    if len(changes) > len(shown):
        log(quiet, f"  … and {len(changes) - len(shown)} more")
    for p, why in w.skipped:
        print(f"sync: skipped {p}: {why}", file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Sync Claude Code session history into an Obsidian vault.")
    ap.add_argument("--vault", default=DEFAULT_VAULT, help=f"vault folder (default: {DEFAULT_VAULT})")
    ap.add_argument("--claude-dir", default=CLAUDE_PROJECTS,
                    help=f"Claude Code projects folder (default: {CLAUDE_PROJECTS})")
    ap.add_argument("--full", action="store_true", help="re-parse every transcript, ignoring the size/mtime cache")
    ap.add_argument("--dry-run", "-n", action="store_true", help="report what would change; write nothing")
    ap.add_argument("--quiet", "-q", action="store_true", help="print only problems (for hooks)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)

    # a console that cannot show "·" or an emoji title must not stop the sync
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    vault = os.path.abspath(os.path.expanduser(args.vault))
    claude_dir = os.path.abspath(os.path.expanduser(args.claude_dir))
    try:
        if args.dry_run:
            return run(vault, claude_dir, full=args.full, dry_run=True, quiet=args.quiet)["code"]
        if not os.path.isdir(claude_dir):
            print(f"No Claude project history at {claude_dir}", file=sys.stderr)
            return 1
        with VaultLock(vault):
            return run(vault, claude_dir, full=args.full, quiet=args.quiet)["code"]
    except OSError as e:
        # every write is atomic, so a failure here leaves each note either old or new, never torn
        print(f"sync: stopped: {e.strerror or e}{': ' + e.filename if e.filename else ''}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("sync: interrupted; finished notes are saved, the next run picks up the rest", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
