"""Tests for sync_vault.py. Standard library only:

    python3 -m unittest discover -s tests -v

Everything runs in temporary directories; the real vault and the real
~/.claude are never touched.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import sync_vault as sv  # noqa: E402


def line(role, text, ts, **extra):
    msg = {"content": text} if role == "user" else {
        "content": [{"type": "text", "text": text}], "model": "test-model", "usage": {"output_tokens": 7}}
    d = {"type": role, "message": msg, "timestamp": ts, "cwd": "/work/proj"}
    d.update(extra)
    return json.dumps(d)


def slurp(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def tree(root):
    """{relpath: bytes} for every file under root (symlinks recorded, not followed)."""
    out = {}
    for d, dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            rel = os.path.relpath(p, root)
            out[rel] = ("link:" + os.readlink(p)).encode() if os.path.islink(p) else slurp(p, "rb")
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.claude = os.path.join(self.root, "claude-projects")
        self.vault = os.path.join(self.root, "vault")
        os.makedirs(self.claude)

    def tearDown(self):
        self.tmp.cleanup()

    def transcript(self, project_dir, sid, prompt, reply="Done.", day="2026-11-01", title=None):
        d = os.path.join(self.claude, project_dir)
        os.makedirs(d, exist_ok=True)
        lines = []
        if title:
            lines.append(json.dumps({"type": "ai-title", "aiTitle": title}))
        lines += [line("user", prompt, f"{day}T10:00:00Z"), line("assistant", reply, f"{day}T10:05:00Z")]
        path = os.path.join(d, sid + ".jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return path

    def memory(self, project_dir, fn, name, body="Remember this.", desc="a memory"):
        d = os.path.join(self.claude, project_dir, "memory")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, fn), "w", encoding="utf-8") as f:
            f.write(f"---\nname: {name}\ndescription: {desc}\nmetadata:\n  type: feedback\n---\n\n{body}\n")

    def sync(self, **kw):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            summary = sv.run(self.vault, self.claude, quiet=True, **kw)
        summary["stderr"] = err.getvalue()
        return summary

    def read(self, *parts):
        with open(os.path.join(self.vault, *parts), encoding="utf-8") as f:
            return f.read()

    def session_notes(self, project):
        return sorted(os.listdir(os.path.join(self.vault, "Sessions", project)))


class BasicSync(Base):
    def test_builds_vault_and_is_idempotent(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        self.memory("C--CLAUDE-PROJECTS-alpha", "note.md", "parser-rules")
        s = self.sync()
        self.assertEqual(s["code"], 0)
        self.assertEqual(self.session_notes("alpha"), ["2026-11-01 Please build the telemetry parser.md"])
        self.assertIn("[[alpha]]", self.read("Home.md"))
        self.assertIn("parser-rules", self.read("Projects", "alpha.md"))
        self.assertIn("claude/memory", self.read("Memory", "alpha", "parser-rules.md"))
        before = tree(self.vault)
        again = self.sync(dry_run=True)
        changed = [p for p in again["writer"].updated if p != os.path.join("Meta", "Sync Log.md")]
        self.assertEqual((again["writer"].created, changed), ([], []))
        self.assertEqual(tree(self.vault), before)

    def test_dry_run_writes_nothing_even_for_a_new_vault(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        s = self.sync(dry_run=True)
        self.assertFalse(os.path.exists(self.vault))
        self.assertIn("Home.md", s["writer"].created)

    def test_dry_run_on_existing_vault_leaves_it_byte_identical(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        self.sync()
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s2", "Now add a second feature please", day="2026-11-02")
        before = tree(self.vault)
        s = self.sync(dry_run=True)
        self.assertEqual(tree(self.vault), before)
        self.assertTrue(any("second feature" in p for p in s["writer"].created))

    def test_missing_claude_dir_creates_nothing(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code = sv.main(["--vault", self.vault, "--claude-dir", os.path.join(self.root, "nope")])
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(self.vault))

    def test_cli_version_and_dry_run(self):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "sync_vault.py"), "--version"],
                             capture_output=True, text=True, timeout=60)
        self.assertIn(sv.__version__, out.stdout)
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        out = subprocess.run([sys.executable, os.path.join(ROOT, "sync_vault.py"), "--vault", self.vault,
                              "--claude-dir", self.claude, "--dry-run"], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Dry run (nothing written)", out.stdout)
        self.assertFalse(os.path.exists(self.vault))


class NoteNames(Base):
    def test_new_session_never_takes_a_cached_sessions_note(self):
        # Old bug: names were only de-duplicated among sessions parsed in the
        # same run, so a new session with the same date and title as an
        # already-synced one overwrote that session's note.
        self.transcript("C--CLAUDE-PROJECTS-alpha", "a-first", "Fix the build please", reply="first reply")
        self.sync()
        self.transcript("C--CLAUDE-PROJECTS-alpha", "b-second", "Fix the build please", reply="second reply")
        self.sync()
        notes = self.session_notes("alpha")
        self.assertEqual(len(notes), 2, notes)
        bodies = [self.read("Sessions", "alpha", n) for n in notes]
        self.assertTrue(any("first reply" in b for b in bodies))
        self.assertTrue(any("second reply" in b for b in bodies))

    def test_note_name_is_stable_when_title_changes(self):
        p = self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Initial request about sensors")
        self.sync()
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Initial request about sensors",
                        reply="longer reply now", title="A brand new AI title")
        os.utime(p, (time.time() + 5, time.time() + 5))
        self.sync()
        self.assertEqual(self.session_notes("alpha"), ["2026-11-01 Initial request about sensors.md"])
        self.assertIn("longer reply now", self.read("Sessions", "alpha", "2026-11-01 Initial request about sensors.md"))

    def test_lost_cache_reuses_own_notes_instead_of_duplicating(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Initial request about sensors")
        self.sync()
        os.remove(os.path.join(self.vault, ".sync", "cache.json"))
        os.remove(os.path.join(self.vault, ".sync", "state.json"))
        self.sync()
        self.assertEqual(self.session_notes("alpha"), ["2026-11-01 Initial request about sensors.md"])

    def test_full_rebuild_keeps_names(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Initial request about sensors")
        self.sync()
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Initial request about sensors", title="Different title")
        self.sync(full=True)
        self.assertEqual(self.session_notes("alpha"), ["2026-11-01 Initial request about sensors.md"])

    def test_two_folders_mapping_to_one_project_do_not_clobber(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Same prompt text here", reply="from windows")
        self.transcript("-Users-me-Documents-Projects-Claude-alpha", "s2", "Same prompt text here", reply="from mac")
        old = sv.PROJECTS_ROOT
        sv.PROJECTS_ROOT = "/Users/me/Documents/Projects/Claude"
        try:
            self.sync()
        finally:
            sv.PROJECTS_ROOT = old
        notes = self.session_notes("alpha")
        self.assertEqual(len(notes), 2, notes)
        self.assertEqual(self.read("Projects", "alpha.md").count("| 2026-11-01 |"), 2)


class DoNotDestroy(Base):
    def test_hand_written_note_is_never_overwritten(self):
        os.makedirs(os.path.join(self.vault, "Projects"))
        mine = "# alpha\n\nMy own notes about alpha. Not generated.\n"
        with open(os.path.join(self.vault, "Projects", "alpha.md"), "w") as f:
            f.write(mine)
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        s = self.sync()
        self.assertEqual(self.read("Projects", "alpha.md"), mine)
        self.assertIn("not generated", s["stderr"])

    def test_hand_written_note_in_session_folder_is_avoided(self):
        folder = os.path.join(self.vault, "Sessions", "alpha")
        os.makedirs(folder)
        name = "2026-11-01 Please build the telemetry parser.md"
        with open(os.path.join(folder, name), "w") as f:
            f.write("my scratch\n")
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        self.sync()
        self.assertEqual(self.read("Sessions", "alpha", name), "my scratch\n")
        self.assertIn("2026-11-01 Please build the telemetry parser (2).md", self.session_notes("alpha"))

    def test_sessions_whose_transcript_is_gone_stay_indexed(self):
        p = self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Session from the other machine")
        self.sync()
        note = self.read("Sessions", "alpha", "2026-11-01 Session from the other machine.md")
        os.remove(p)
        self.transcript("C--CLAUDE-PROJECTS-beta", "s2", "Unrelated new work please")
        s = self.sync()
        self.assertEqual(s["retained"], 1)
        self.assertIn("Session from the other machine", self.read("Projects", "alpha.md"))
        self.assertIn("[[alpha]]", self.read("Home.md"))
        self.assertEqual(self.read("Sessions", "alpha", "2026-11-01 Session from the other machine.md"), note)

    def test_nothing_is_ever_deleted(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        self.sync()
        before = set(tree(self.vault))
        for d, _, files in os.walk(self.claude):
            for f in files:
                os.remove(os.path.join(d, f))
        self.sync(full=True)
        self.assertTrue(before <= set(tree(self.vault)))


class Containment(Base):
    def test_symlinked_folder_pointing_outside_is_refused(self):
        outside = os.path.join(self.root, "outside")
        os.makedirs(outside)
        os.makedirs(os.path.join(self.vault, "Sessions"))
        os.symlink(outside, os.path.join(self.vault, "Sessions", "alpha"))
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        s = self.sync()
        self.assertEqual(os.listdir(outside), [])
        self.assertIn("outside the vault", s["stderr"])
        self.assertEqual(self.sync()["parsed"], 1)   # not recorded as synced, so it is retried

    def test_symlinked_note_is_not_written_through(self):
        target = os.path.join(self.root, "precious.txt")
        with open(target, "w") as f:
            f.write("do not touch")
        os.makedirs(self.vault)
        os.symlink(target, os.path.join(self.vault, "Home.md"))
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        s = self.sync()
        self.assertEqual(slurp(target), "do not touch")
        self.assertTrue(os.path.islink(os.path.join(self.vault, "Home.md")))
        self.assertIn("symlink", s["stderr"])

    def test_titles_cannot_escape_the_folder(self):
        for evil in ("../../etc/passwd", "..", "a/b\\c", "\x00nul", "CON:"):
            name = sv.sanitize(evil)
            self.assertNotIn("/", name)
            self.assertNotIn("\\", name)
            self.assertNotIn("\x00", name)
            self.assertNotIn(name, ("", ".", ".."))
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "../../../../escape attempt here")
        self.sync()
        self.assertEqual(set(os.listdir(self.root)), {"claude-projects", "vault"})

    def test_names_fit_filesystem_byte_limits(self):
        self.assertLessEqual(len(sv.sanitize("界" * 300, 300).encode()), 200)

    def test_vault_writer_resolve(self):
        os.makedirs(self.vault)
        w = sv.VaultWriter(self.vault)
        with self.assertRaises(sv.UnsafePath):
            w.resolve("..", "x.md")


class Memory(Base):
    def test_same_named_memories_do_not_overwrite_each_other(self):
        self.memory("C--CLAUDE-PROJECTS-alpha", "one.md", "rules", body="first body")
        self.memory("C--CLAUDE-PROJECTS-alpha", "two.md", "rules", body="second body")
        self.sync()
        bodies = "".join(self.read("Memory", "alpha", f) for f in os.listdir(os.path.join(self.vault, "Memory", "alpha")))
        self.assertIn("first body", bodies)
        self.assertIn("second body", bodies)

    def test_memory_from_elsewhere_is_kept_and_listed(self):
        folder = os.path.join(self.vault, "Memory", "alpha")
        os.makedirs(folder)
        other = "---\nname: rules\ndescription: from the other machine\ntags:\n  - claude/memory\n---\n\nold body\n"
        with open(os.path.join(folder, "rules.md"), "w") as f:
            f.write(other)
        self.memory("C--CLAUDE-PROJECTS-alpha", "rules.md", "rules", body="this machine")
        self.sync()
        self.assertEqual(self.read("Memory", "alpha", "rules.md"), other)
        project = self.read("Projects", "alpha.md")
        self.assertIn("from the other machine", project)
        self.assertIn("a memory", project)
        # and a later edit on this machine updates its own copy, not the other one
        self.memory("C--CLAUDE-PROJECTS-alpha", "rules.md", "rules", body="this machine, edited")
        self.sync()
        self.assertEqual(self.read("Memory", "alpha", "rules.md"), other)
        mine = [f for f in os.listdir(folder) if f != "rules.md"]
        self.assertEqual(len(mine), 1)
        self.assertIn("edited", self.read("Memory", "alpha", mine[0]))

    def test_secrets_in_memory_files_are_redacted(self):
        self.memory("C--CLAUDE-PROJECTS-alpha", "k.md", "keys", body="token ghp_" + "a" * 36)
        self.sync()
        text = self.read("Memory", "alpha", "keys.md")
        self.assertNotIn("ghp_aaaa", text)
        self.assertIn("redacted", text)

    def test_existing_tags_are_merged_not_duplicated(self):
        d = os.path.join(self.claude, "C--CLAUDE-PROJECTS-alpha", "memory")
        os.makedirs(d)
        with open(os.path.join(d, "t.md"), "w") as f:
            f.write("---\nname: tagged\ntags:\n  - mine\n---\nbody\n")
        self.sync()
        text = self.read("Memory", "alpha", "tagged.md")
        self.assertEqual(text.count("tags:"), 1)
        self.assertIn("  - mine", text)
        self.assertIn("  - claude/memory", text)


class Redaction(unittest.TestCase):
    def test_patterns(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"
        for secret in (pem, "Authorization: Bearer " + "x" * 30, "sk-ant-" + "b" * 30, "password = hunter2hunter2hunter2"):
            self.assertNotIn(secret, sv.redact(f"before {secret} after"))
        self.assertEqual(sv.redact("nothing secret here"), "nothing secret here")

    def test_tokens_pasted_into_prompts(self):
        secrets = {
            "ghp": "ghp_" + "A1b2" * 9, "gho": "gho_" + "Z9y8" * 9, "pat": "github_pat_11AB" + "c_d3" * 15,
            "nvapi": "nvapi-" + "Q7-w_" * 12, "openai-proj": "sk-proj-" + "Ab3_x-" * 12, "meko": "mko_tkn_" + "iY4z" * 10,
            "aws-id": "AKIA" + "ABCDEFGH23456789", "aws-sts": "ASIA" + "ZYXWVUTS98765432", "hf": "hf_" + "kLm9" * 9,
        }
        for kind, secret in secrets.items():
            out = sv.redact(f"use this key {secret} please")
            self.assertNotIn(secret, out, kind)
            self.assertNotIn(secret[6:20], out, kind)

    def test_named_assignments_and_url_credentials(self):
        cases = ["AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                 'export OPENAI_API_KEY="abcdefghijklmnopqrstuvwxyz123456"',
                 '{"client_secret": "0123456789abcdefABCDEF"}']
        for text in cases:
            out = sv.redact(text)
            self.assertIn("«redacted-secret»", out, text)
            self.assertNotIn("0123456789abcdef", out)
            self.assertNotIn("wJalrXUtnFEMI", out)
        out = sv.redact("db at postgres://admin:s3cretpw@db.local:5432/app")
        self.assertNotIn("s3cretpw", out)
        self.assertIn("db.local:5432/app", out)

    def test_meko_key_in_a_prompt_never_reaches_the_vault(self):
        with tempfile.TemporaryDirectory() as root:
            claude, vault = os.path.join(root, "c"), os.path.join(root, "v")
            os.makedirs(os.path.join(claude, "C--CLAUDE-PROJECTS-alpha"))
            key = "mko_tkn_" + "Sx91" * 10
            with open(os.path.join(claude, "C--CLAUDE-PROJECTS-alpha", "s1.jsonl"), "w") as f:
                f.write(line("user", f"Set up meko with key {key} for me", "2026-12-01T10:00:00Z") + "\n")
                f.write(line("assistant", f"Configured {key}.", "2026-12-01T10:01:00Z") + "\n")
            with contextlib.redirect_stdout(io.StringIO()):
                sv.run(vault, claude, quiet=True)
            self.assertNotIn(key, "".join(v.decode("utf-8", "replace") for v in tree(vault).values()))


class RedactionCoverage(unittest.TestCase):
    """Every supported format is caught, and ordinary prose and code are left alone."""

    SECRETS = {
        "gitlab": "glpat-" + "aB3_dE6-gH9j" * 2,
        "stripe": "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
        "stripe-restricted": "rk_test_" + "51H8xYzAbCdEfGhIjKlMn",
        "npm": "npm_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
        "groq": "gsk_" + "Qw9Er8Ty7Ui6Op5As4Df3Gh",
        "google-oauth": "ya29." + "a0AfH6SMBx_Kq9-Lw8Zp7Yr6",
        "sendgrid": "SG." + "ngeVfQFYQlKU0ufo8x5d1A" + "." + "TwL2iGABf9DHoTf-09kqeF8tAmbihYzrnopKc-1s5cr",
        "telegram": "123456789:" + "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
        "slack-webhook": "https://hooks.slack.com/services/" + "T00000000/B00000000/XXXXXXXXXXXXXXXXXXXXXXXX",
        "discord-webhook": "https://discord.com/api/webhooks/" + "123456789012345678/AbCdEfGhIjKlMnOpQrStUv",
        "jwt": "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0" + ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "supabase": "sbp_" + "0123456789abcdefABCDEF0123",
        "google-api": "AIza" + "SyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY",
        "anthropic": "sk-ant-api03-" + "Xy9_Zw8-Vu7Ts6Rq5Po4Nm3Lk2",
        "slack-bot": "xoxb-" + "123456789012-1234567890123-AbCdEfGh",
    }

    def test_every_format_is_redacted_where_it_appears(self):
        for kind, secret in self.SECRETS.items():
            for text in (secret, f"key: {secret}.", f"`{secret}`", f'{{"k": "{secret}"}}', f"({secret})"):
                out = sv.redact(text)
                self.assertNotIn(secret, out, f"{kind} in {text!r}")
                self.assertIn(sv.REDACTED, out, kind)

    def test_hints_are_case_insensitive(self):
        for text in ("authorization: BEARER " + "Zz9" * 10, "AUTHORIZATION: Basic dXNlcjpwYXNzd29yZDEyMw=="):
            self.assertIn(sv.REDACTED, sv.redact(text), text)
        self.assertNotIn("dXNlcjpwYXNzd29yZDEyMw", sv.redact("Authorization: Basic dXNlcjpwYXNzd29yZDEyMw=="))

    def test_passwords_with_punctuation_or_short_length(self):
        for text, secret in (("DB_PASSWORD=Sup3r$ecret!Pass2024", "Sup3r$ecret"),
                             ('password: "hunter2!x"', "hunter2"),
                             ("MYSQL_ROOT_PASSWD = tr0ub4dor&3", "tr0ub4dor"),
                             ("API_TOKEN=abc.def~ghi/jkl+mno=pqr", "abc.def"),
                             ("SECRET_KEY='django-insecure-^x7!k@q#w$e%r'", "django-insecure")):
            out = sv.redact(text)
            self.assertNotIn(secret, out, text)
            self.assertIn(sv.REDACTED, out, text)

    def test_private_key_cut_off_before_its_end_line(self):
        out = sv.redact("here:\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\nQyNTUxOQAAACD")
        self.assertTrue(out.startswith("here:"))
        for part in ("b3BlbnNzaC1rZXktdjEAAAAA", "QyNTUxOQAAACD"):
            self.assertNotIn(part, out)

    def test_ordinary_text_and_code_are_untouched(self):
        for text in ("The password policy needs review before launch.",
                     "max_tokens = 4096 and temperature = 0.2",
                     "Use scikit-learn; see sk-learn docs. The asia-south1 region is close.",
                     "Commit 3f9a2c7e1b4d8f0a6e5c2b1d9f8e7a6c5b4d3e2f fixed it.",
                     "Session 0485ad9e-b7b8-4dd1-9c65-3352ca87a716 in /Users/me/Projects/app/main.py",
                     "Key insight: the token count was triple-counted.",
                     "https://example.com/docs/page?id=42",
                     "They keyed the map by session id."):
            self.assertEqual(sv.redact(text), text)

    def test_redaction_is_idempotent(self):
        text = " ".join(self.SECRETS.values()) + " DB_PASSWORD=hunter2!xyz"
        once = sv.redact(text)
        self.assertEqual(sv.redact(once), once)


class RedactionInTheVault(Base):
    def test_memory_description_secret_never_reaches_the_project_note(self):
        key = "mko_" + "Lq2w" * 6
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        self.memory("C--CLAUDE-PROJECTS-alpha", "k.md", "meko-setup", desc=f"Meko key is {key}")
        self.sync()
        self.assertNotIn(key, "".join(v.decode("utf-8", "replace") for v in tree(self.vault).values()))
        self.assertIn(sv.REDACTED, self.read("Projects", "alpha.md"))

    def test_artifact_links_are_redacted(self):
        d = os.path.join(self.claude, "C--CLAUDE-PROJECTS-alpha")
        os.makedirs(d)
        with open(os.path.join(d, "s1.jsonl"), "w") as f:
            f.write(line("user", "Please publish the dashboard", "2026-12-01T10:00:00Z") + "\n")
            f.write(json.dumps({"type": "frame-link", "frameUrl": "https://x.dev/a?access_token=" + "Tk7" * 8}) + "\n")
        self.sync()
        note = self.read("Sessions", "alpha", self.session_notes("alpha")[0])
        self.assertIn("Artifact: https://x.dev/a?access_token=", note)
        self.assertNotIn("Tk7Tk7Tk7", note)


class Robustness(Base):
    def test_odd_records_are_skipped_not_fatal(self):
        d = os.path.join(self.claude, "C--CLAUDE-PROJECTS-alpha")
        os.makedirs(d)
        odd = ["[1, 2]", "42", '"text"', "{not json", json.dumps({"type": "user", "message": "flat string"}),
               json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": {"x": 1}},
                           {"type": "tool_use", "name": {"x": 1}, "input": "Bash"}], "usage": "lots"}}),
               json.dumps({"type": "ai-title", "aiTitle": ["not", "a", "string"]})]
        with open(os.path.join(d, "s1.jsonl"), "w") as f:
            f.write("\n".join(odd + [line("user", "Please build the telemetry parser", "2026-12-01T10:00:00Z")]))
        s = sv.parse_transcript(os.path.join(d, "s1.jsonl"))
        self.assertEqual((s["title"], s["user_msgs"]), ("Please build the telemetry parser", 1))

    def test_a_transcript_the_parser_chokes_on_is_reported_and_retried(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        bad = self.transcript("C--CLAUDE-PROJECTS-alpha", "s2", "Now add the export feature", day="2026-11-02")
        real = sv.parse_transcript

        def flaky(path):
            if path == bad:
                raise RuntimeError("unexpected record")
            return real(path)
        sv.parse_transcript = flaky
        try:
            s = self.sync()
        finally:
            sv.parse_transcript = real
        self.assertEqual(s["code"], 0)
        self.assertIn("could not parse (RuntimeError: unexpected record)", s["stderr"])
        self.assertEqual(self.session_notes("alpha"), ["2026-11-01 Please build the telemetry parser.md"])
        self.assertEqual(self.sync()["parsed"], 1)         # retried once the parser copes
        self.assertEqual(len(self.session_notes("alpha")), 2)

    def test_empty_transcripts_are_not_reparsed_every_run(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        with open(os.path.join(self.claude, "C--CLAUDE-PROJECTS-alpha", "empty.jsonl"), "w") as f:
            f.write(json.dumps({"type": "summary", "summary": "nothing"}) + "\n")
        self.assertEqual(self.sync()["parsed"], 1)
        self.assertEqual(self.sync()["parsed"], 0)

    def test_parallel_parse_matches_serial(self):
        for i in range(4):
            self.transcript(f"C--CLAUDE-PROJECTS-p{i % 2}", f"s{i}", f"Please build feature number {i}",
                            day=f"2026-11-0{i + 1}")
        jobs = [(p, os.path.getsize(p)) for p in sorted(
            os.path.join(r, f) for r, _, fs in os.walk(self.claude) for f in fs)]
        serial = list(sv.parse_many(jobs))
        old = sv.PARALLEL_BYTES
        sv.PARALLEL_BYTES = 0
        try:
            parallel = list(sv.parse_many(jobs))
        finally:
            sv.PARALLEL_BYTES = old
        self.assertEqual([(p["title"], p["user_msgs"]) for p, _ in parallel],
                         [(p["title"], p["user_msgs"]) for p, _ in serial])

    def test_cli_reports_changed_notes_then_up_to_date(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        cmd = [sys.executable, os.path.join(ROOT, "sync_vault.py"), "--vault", self.vault, "--claude-dir", self.claude]
        first = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("+ " + os.path.join("Sessions", "alpha", "2026-11-01 Please build the telemetry parser.md"),
                      first.stdout)
        self.assertNotIn(".sync", first.stdout)
        second = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertIn("Vault is up to date", second.stdout)
        quiet = subprocess.run(cmd + ["--quiet"], capture_output=True, text=True, timeout=60)
        self.assertEqual(quiet.stdout, "")

class ProjectNames(unittest.TestCase):
    def test_pretty_project(self):
        old_home, old_root = sv.HOME, sv.PROJECTS_ROOT
        sv.HOME, sv.PROJECTS_ROOT = "/Users/me", "/Users/me/Documents/Projects/Claude"
        try:
            self.assertEqual(sv.pretty_project("-Users-me-Documents-Projects-Claude-mysite"), "mysite")
            self.assertEqual(sv.pretty_project("-Users-me-Documents-Projects-Claude-Agentic-OS"), "Agentic-OS")
            self.assertEqual(sv.pretty_project("-Users-me"), "Home Directory")
            self.assertEqual(sv.pretty_project("C--CLAUDE-PROJECTS-RANE-CDC-simu"), "RANE-CDC-simu")
            self.assertEqual(sv.pretty_project("C--Users-kkjjk"), "Home Directory")
            self.assertEqual(sv.pretty_project("-Users-me-Documents-Projects-claude-mysite"), "mysite")
        finally:
            sv.HOME, sv.PROJECTS_ROOT = old_home, old_root

    def test_default_vault_is_next_to_the_script(self):
        if not os.environ.get("CLAUDE_VAULT"):
            self.assertEqual(sv.DEFAULT_VAULT, os.path.join(ROOT, "ClaudeVault"))


class Transcripts(Base):
    """Record shapes written by current Claude Code versions."""

    def write_lines(self, records, sid="s1"):
        d = os.path.join(self.claude, "C--CLAUDE-PROJECTS-alpha")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, sid + ".jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(r if isinstance(r, str) else json.dumps(r) for r in records) + "\n")
        return path

    def asst(self, mid, block, out_tokens, ts="2026-12-01T10:01:00Z"):
        return {"type": "assistant", "timestamp": ts, "message": {
            "id": mid, "model": "m", "content": [block], "usage": {"output_tokens": out_tokens}}}

    def test_output_tokens_counted_once_per_message(self):
        # Claude Code writes one line per content block, each repeating the message's usage
        p = self.write_lines([
            line("user", "Please refactor the parser module", "2026-12-01T10:00:00Z"),
            self.asst("msg_1", {"type": "thinking", "thinking": "hm"}, 120),
            self.asst("msg_1", {"type": "text", "text": "Refactoring."}, 120),
            self.asst("msg_1", {"type": "tool_use", "name": "Edit", "input": {}}, 120),
            self.asst("msg_2", {"type": "text", "text": "Done."}, 30),
        ])
        self.assertEqual(sv.parse_transcript(p)["tokens_out"], 150)

    def test_custom_title_wins_over_ai_title(self):
        p = self.write_lines([
            {"type": "ai-title", "aiTitle": "Generated title here"},
            line("user", "Please refactor the parser module", "2026-12-01T10:00:00Z"),
            {"type": "custom-title", "customTitle": "Parser refactor sprint"},
        ])
        self.assertEqual(sv.parse_transcript(p)["title"], "Parser refactor sprint")

    def test_machinery_is_not_shown_as_the_user_speaking(self):
        p = self.write_lines([
            line("user", "Please refactor the parser module", "2026-12-01T10:00:00Z"),
            line("user", "[Image: source: /private/var/tmp/Screenshot.png]", "2026-12-01T10:00:01Z", isMeta=True),
            line("user", "<task-notification><task-id>b1</task-id><status>completed</status></task-notification>",
                 "2026-12-01T10:00:02Z"),
            line("user", "<bash-input>env</bash-input><bash-stdout>HOME=/Users/me</bash-stdout><bash-stderr></bash-stderr>",
                 "2026-12-01T10:00:03Z"),
            line("user", "<command-name>/effort</command-name>\n<command-message>effort</command-message>",
                 "2026-12-01T10:00:04Z"),
            line("assistant", "API Error: 529 overloaded", "2026-12-01T10:00:05Z", isApiErrorMessage=True),
            line("assistant", "Refactored.", "2026-12-01T10:01:00Z"),
        ])
        s = sv.parse_transcript(p)
        text = "\n".join(t.get("text", "") for t in s["turns"])
        for leak in ("Screenshot.png", "task-notification", "HOME=/Users/me", "command-name", "API Error"):
            self.assertNotIn(leak, text)
        self.assertIn("<bash-input>env</bash-input>", text)
        self.assertEqual((s["user_msgs"], s["asst_msgs"]), (2, 1))

    def test_compaction_summary_is_folded_not_a_prompt(self):
        self.write_lines([
            line("user", "Please refactor the parser module", "2026-12-01T10:00:00Z"),
            line("user", "This session is being continued from a previous conversation. Summary: parser work.",
                 "2026-12-01T11:00:00Z", isCompactSummary=True),
            line("assistant", "Continuing.", "2026-12-01T11:01:00Z"),
        ])
        self.sync()
        note = self.read("Sessions", "alpha", self.session_notes("alpha")[0])
        self.assertIn("> [!note]- 📦 Context compacted", note)
        self.assertIn("prompts: 1\n", note)

    def test_parser_upgrade_reparses_cached_sessions_once(self):
        self.transcript("C--CLAUDE-PROJECTS-alpha", "s1", "Please build the telemetry parser")
        self.sync()
        state_path = os.path.join(self.vault, ".sync", "state.json")
        state = json.loads(slurp(state_path))
        with open(state_path, "w") as f:
            json.dump({k: v[:2] for k, v in state.items()}, f)      # as written by 1.1.0
        self.assertEqual(self.sync()["parsed"], 1)
        self.assertEqual(self.sync()["parsed"], 0)


class Lock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = self.tmp.name
        os.makedirs(os.path.join(self.vault, ".sync"))
        self.path = os.path.join(self.vault, ".sync", "sync.lock")

    def tearDown(self):
        self.tmp.cleanup()

    def test_lock_of_a_dead_process_is_taken_over(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        with open(self.path, "w") as f:
            f.write(f"{dead.pid} 1")
        with sv.VaultLock(self.vault, timeout=2):
            self.assertIn(str(os.getpid()), slurp(self.path))
        self.assertFalse(os.path.exists(self.path))

    def test_lock_of_a_live_process_is_respected(self):
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            with open(self.path, "w") as f:
                f.write(f"{live.pid} 1")
            with self.assertRaises(SystemExit):
                with sv.VaultLock(self.vault, timeout=0.5):
                    pass
            self.assertTrue(os.path.exists(self.path))
        finally:
            live.kill()
            live.wait()

    def test_release_never_removes_someone_elses_lock(self):
        lock = sv.VaultLock(self.vault, timeout=1)
        lock.__enter__()
        with open(self.path, "w") as f:      # another run took over
            f.write("99999999 other")
        lock.__exit__(None, None, None)
        self.assertEqual(slurp(self.path), "99999999 other")


if __name__ == "__main__":
    unittest.main()
