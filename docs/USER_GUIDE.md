# Lydite User Guide

Lydite is a local-first, anchor-verified memory kernel shared across AI coding agents (`claude`, `codex`, and MCP hosts). Only Python `>= 3.11` stdlib and SQLite (`>= 3.34` FTS5 trigram) are required.

- **Data root (`$LYDITE_HOME`)**: defaults to `~/.local/share/lydite` (`$XDG_DATA_HOME/lydite`) on macOS/Linux and `%LOCALAPPDATA%\Lydite` on Windows.
- MCP proposals start as drafts. Use `lyd review` for confirmation. On the research branch, run `python -m lydite` in the checkout in place of `lyd` and keep the research data root separate.

---

## 1. One-Time Setup

### Step 1: Install Lydite

```bash
# Recommended: isolated CLI tool via uv
uv tool install .

# Or inside a virtual environment (macOS / Linux / Windows)
python3 -m venv .venv
./.venv/bin/pip install -e .
./.venv/bin/lyd --help
```

### Step 2: Initialize your repository & wire Claude Code / Codex

Inside any git repository (including linked `git worktree` checkouts, which automatically resolve to the canonical repository):

```bash
# Preview the exact host config changes without modifying disk:
lyd setup all

# Initialize $LYDITE_HOME, register the current repo, and apply host wiring (creates *.bak backups):
lyd init --setup all

# Verify SQLite trigram, project mapping, and host wiring:
lyd doctor
```

Prefer manual configuration? Run `lyd install-hooks claude-code` or `lyd install-hooks codex` to print copy-pasteable JSON/TOML snippets without touching `~/.claude` or `~/.codex`, or run `lyd setup all --uninstall --run` at any time to cleanly remove Lydite's host entries.

### Optional Step 3: Enable local semantic hybrid search (`O10`)

Lydite works out of the box with zero-dependency SQLite FTS5 `trigram` + BM25 lexical search. If you run a local embedding server (such as Ollama `bge-m3` or any OpenAI-compatible `/v1/embeddings` endpoint), persist it once:

```bash
lyd config embed --url http://127.0.0.1:11434/api/embed --model bge-m3
lyd doctor --ping
```

If the local embedding server is offline later, Lydite automatically falls back to pure FTS5 without failing reads or writes.

---

## 2. Daily Workflow

| Step | Command / Action | What happens |
| --- | --- | --- |
| 1 | Run `claude` or `codex` | `SessionStart` injects a lock-free (`?mode=ro`) confirmed-only Tier-1 briefing (`<= 6,000` chars). During the session, the agent queries Tier-2 MCP (`search`, `recall_procedures`, `get_entry`), proposes anchored `draft`s (`propose_entries`), and logs procedure outcomes (`record_outcome`). |
| 2 | `lyd review -i` | Triage pending `draft` and drifted `stale` entries with single keypresses (`y` confirm, `n` reject, `v` revalidate, `s` skip, `q` quit). |
| 3 | `lyd maintain` | Drain queued `SessionEnd` transcripts into redacted `transcripts.db`, scan file-blob anchors and `depends_on` cascades for drift, flag duplicate or failing procedures, and sync local embeddings. |

### Non-interactive `lyd review` examples

```bash
# Inspect pending queue with snapshot hash
lyd review
lyd review --verbose --project my-repo

# Confirm or reject using snapshot handles or explicit entry IDs
lyd review --snapshot <hash> --confirm #1 --reject #2
lyd review --revalidate e_0123456789ab
lyd review --edit e_0123456789ab

# Preview exact configuration facts before applying changes
lyd review --project my-repo --auto-verify
lyd review --project my-repo --auto-verify --run --check-cmd "python -m unittest"
```

The verifier requires a `tool_verified` fact with one live `config_key` anchor. If the TOML file has `[server]` with `timeout = 30`, the exact claim is `config.toml#server.timeout = 30`. The value must be a number, boolean or null in JSON notation. Leave the rationale empty. Any excerpt must match the claim. The normal provenance, dependency, time and conflict checks still apply. Replacements, prose and strings require human review. An optional check command runs even in preview mode and cannot prove a free-text claim.

### Resume a task on the research branch

With a separate data root and a registered project named `my-repo`, save a checkpoint when a subgoal finishes or a path fails. Start the next session with the same project and task ID.

```sh
echo '{"project":"my-repo","task_id":"pool","fold_key":"pool-1","summary":"Measured connection timeouts.","active_frontier":["Check the retry policy."]}' | python -m lydite fold checkpoint - --session session-a
python -m lydite fold frame --project my-repo --task-id pool --max-tokens 600
```

The MCP equivalents are `fold_context` and `get_continuation_frame`. The host decides when to fold and how to release the old context. Retry an interrupted request with the same key and payload. Use a new key for new observations. The frame includes unreviewed progress and can flag contested entries. Recheck a failure marked for retesting before relying on it. The estimated token cap covers the text block. If the host also injects `structuredContent`, it incurs additional cost.

### Export or compile a skill

`export-skill` packages a confirmed procedure. For corroboration, use `verify-skill ID --task-id TASK --episode-root SOURCE` on a trusted repository. SOURCE identifies a captured session in this project or a matching task's fold episode with an explicit session. The runner executes the procedure's declared verification command. An explicit `--check-cmd` must match that normalized command. Check its target and coverage before running it.

`compile-skill ID --out DIR` requires two distinct tasks and independent sources by default. A duplicated body, the same session, an implicit fold session, a changed witness or a legacy unsigned receipt cannot supply a second confirmation. Reverify older receipts locally. Ordinary feedback such as `helped` does not qualify.

---

## 3. Search, Web Chat Import, Skills & Archival

| Task | Command | Notes |
| --- | --- | --- |
| Hybrid lexical/vector + temporal search | `lyd search "<query>" [--project ID] [--kind K] [--state S] [--expand-hops 1\|0] [--auto-evidence\|--excerpt-only\|--with-evidence] [--auto-transcripts] [--adaptive-limit] [--after DATE] [--before DATE] [--sort relevance\|event_time_asc\|event_time_desc] [--as-of ISO]` | Defaults to `confirmed` non-drifted entries with 1-hop link/tag expansion (`--expand-hops 1`); supports intent-adaptive bounded evidence, confidence-gated trust-isolated transcript fallback, and bi-temporal time travel. |
| Inspect full entry lineage | `lyd show <entry_id> [--with-evidence] [--json]` | Shows metadata, tags, `[contested]` challengers, source sessions, causal links, file anchors, and outcome counters. |
| Import browser chat exports | `lyd import-chat <export.zip\|.json> [--project ID]` | Redacts and imports `Lydite Capture` `.zip` archives (ChatGPT & Claude web) into `transcripts.db`. |
| Export verified procedure to Skill | `lyd export-skill <proc_id> --out <dir> [--name slug]` | Validates frontmatter, checks for secret or local-path leaks, and writes a portable `SKILL.md`. |
| Render project Markdown view | `lyd render-note <project> [--out FILE]` | Lock-free confirmed-only Markdown summary for a project. |
| Structured export and restore | `lyd export --out backup.jsonl` / `lyd import backup.jsonl --run` | Includes fold bodies and session restrictions. Captured session bodies and the private runner key stay local. |
| Cold archival & pruning | `lyd gc [--run] [--age-days 90] [--prune-transcripts]` | Dry-run by default; archives aged retired entries to `archives/entries-YYYY.jsonl.gz` while protecting unreviewed drafts. |
