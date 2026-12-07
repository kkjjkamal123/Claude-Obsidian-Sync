# sync_vault.py

Turns your Claude Code history into an Obsidian vault you can browse and search.

It reads `~/.claude/projects/*/*.jsonl` (session transcripts) and `~/.claude/projects/*/memory/*.md`
(Claude's memory files) and writes:

| Path | Contents |
|:--|:--|
| `Home.md` | Dashboard: every project, recent sessions, tool usage |
| `Projects/<project>.md` | Stats, memory index, session table, most-touched files |
| `Sessions/<project>/<date> <title>.md` | One note per conversation: your prompts, Claude's replies, tool calls folded into one line per turn |
| `Memory/<project>/*.md` | Claude's memory files, tagged, secrets redacted |
| `Meta/` | How the vault works, sync log |

Tool results, thinking blocks, subagent transcripts, background-task notifications and the output of `!`
shell commands are left out on purpose. Context-compaction summaries appear as a folded callout.

Python 3.9+, standard library only.

## Usage

```sh
python3 sync_vault.py --dry-run    # show what would be created or updated, write nothing
python3 sync_vault.py              # incremental sync
python3 sync_vault.py --full       # re-parse every transcript
```

| Flag | Default | |
|:--|:--|:--|
| `--vault PATH` | `ClaudeVault/` next to the script, or `$CLAUDE_VAULT` | Vault to write |
| `--claude-dir PATH` | `~/.claude/projects`, or `$CLAUDE_PROJECTS_DIR` | History to read |
| `--full` | off | Ignore the size/mtime cache and re-parse everything |
| `--dry-run`, `-n` | off | List every create/update; write nothing, not even the lock or log |
| `--quiet` | off | Only print problems |
| `--version` | | |

`$CLAUDE_PROJECTS_ROOT` (default `~/Documents/Projects/Claude`) is stripped from project folder names, so
`-Users-me-Documents-Projects-Claude-mysite` becomes `mysite`.

Incremental runs skip transcripts whose size and mtime are unchanged, so a sync after one session takes
about a second.

## Safety guarantees

- Nothing in the vault is ever deleted.
- A note is only replaced if this script generated it (its frontmatter has a `claude/...` tag). A
  hand-written note with a clashing name is left alone and reported on stderr.
- A session keeps its note name forever, even if its title changes or the cache is lost. Two sessions
  never share a note.
- Sessions whose transcript is gone (another machine, or cleaned up by Claude Code) stay listed in Home
  and their project note.
- Writes are atomic (temp file plus rename), never follow a symlink and never land outside the vault.
- One sync at a time: a PID-aware lock in `.sync/sync.lock`, only taken over if its owner is dead.
- Secrets are redacted from transcripts, titles and memory files: GitHub (`ghp_`, `gho_`, `github_pat_`
  and the rest), Anthropic/OpenAI `sk-`, NVIDIA `nvapi-`, Meko `mko_`, Hugging Face `hf_`, Slack, AWS key
  IDs, Google API keys, JWTs, Supabase, PEM private keys, `Bearer` tokens, `user:password@` in URLs, and
  any `SOMETHING_KEY/SECRET/TOKEN/PASSWORD = value`. Redaction is pattern-based: a secret in an unknown
  format can still get through, so treat the vault as private.

## Auto-sync

Not installed by default. To sync whenever a Claude Code session ends, add a `SessionEnd` hook to
`~/.claude/settings.json` (merge it into the existing `hooks` object; don't replace other hooks):

```json
"SessionEnd": [
  {"hooks": [{"type": "command",
              "command": "python3 /Users/kamal/Documents/Projects/Claude/OBSIDIAN/sync_vault.py --quiet"}]}
]
```

The lock makes overlapping runs safe. Run `/hooks` in Claude Code afterwards to check it loaded.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Everything runs in temporary directories; the real vault and `~/.claude` are never touched.
