# Lydite User Guide

Lydite is a local-first, anchor-verified memory kernel shared across AI coding agents (`claude`, `codex`, and MCP hosts). Only Python `>= 3.11` stdlib and SQLite (`>= 3.34` FTS5 trigram) are required.

- **Data root (`$LYDITE_HOME`)**: defaults to `~/.local/share/lydite` (`$XDG_DATA_HOME/lydite`) on macOS/Linux and `%LOCALAPPDATA%\Lydite` on Windows.
- MCP proposals start as drafts. Use `lyd review` for confirmation. On `develop`, run `python -m lydite` in the checkout in place of `lyd` and keep the development data root separate.

---

## 1. One-Time Setup

The setup steps below install and wire a stable checkout. To check `develop` without changing host configuration, use a disposable project. From the development checkout on macOS or Linux, run the following in a subshell.

```sh
(
  scratch=$(mktemp -d) || exit 1
  export LYDITE_HOME="$scratch/store"
  mkdir "$scratch/my-repo"
  python -m lydite doctor --json
  python -m lydite init --id my-repo --path "$scratch/my-repo"
  python -m lydite brief --project my-repo
)
```

Check that the version is `0.2.0.dev0`. For longer tests, keep the same separate root across commands and processes. A linked Git worktree resolves to the primary checkout, so verify the registered path before relying on file anchors.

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
lyd review --snapshot "$SNAPSHOT" --confirm '#1' --reject '#2'
lyd review --revalidate e_0123456789ab
lyd review --edit e_0123456789ab

# Preview exact configuration facts before applying changes
lyd review --project my-repo --auto-verify
lyd review --project my-repo --auto-verify --run --check-cmd "python -m unittest"
```

The verifier requires a `tool_verified` fact with one live `config_key` anchor. If the TOML file has `[server]` with `timeout = 30`, the exact claim is `config.toml#server.timeout = 30`. The value must be a number, boolean or null in JSON notation. Leave the rationale empty. Any excerpt must match the claim. The normal provenance, dependency, time and conflict checks still apply. Replacements, prose and strings require human review. An optional check command runs even in preview mode and cannot prove a free-text claim.

### Resume a task on `develop`

Check `python -m lydite doctor --json` in the checkout. Use the development interpreter and a separate data root for both the hook and MCP. A wired session starts with project background. The host still needs to request current task decisions.

1. Follow the current user request. For an open task, call `resume_task` with `{"project":"my-repo","task_id":"sort","view":"approved"}` or run the command below.
2. Use only records actually returned as `ready`. If the task is ambiguous, specify its ID. For missing, withheld or disputed decisions, check the current evidence or ask the owner. Never use a project hit, a transcript or an older draft to fill a gap.
3. Look up other project background as needed. Save a new checkpoint for a material change or verified result. Have a local reviewer approve only decisions that need to carry forward.

```sh
python -m lydite fold resume --project my-repo --task-id sort --view approved --json
```

An open task can put a **temporary hold** on its previous confirmed records. Live briefings, default search and inventory omit affected records while a change is pending, completed, withdrawn or in conflict. A missing proposal can block the task's records. The hold does not mark entries stale or change their project state. A different task merely naming an unrelated project entry cannot withdraw it. Explicit history (`--as-of`) and direct entry inspection remain available for review.

When the task closes, its holds end. A still-confirmed project record can then reappear. For a decision that has ended **across the project**, complete the normal project retraction and review before closing the task. A confirmed replacement supersedes the older value project-wide.

### Save progress

With a separate data root and a registered project named `my-repo`, save a checkpoint when a subgoal finishes or a path fails. Start the next session with the same project and task ID.

```sh
echo '{"project":"my-repo","task_id":"pool","fold_key":"pool-1","summary":"Measured connection timeouts.","active_frontier":["Check the retry policy."]}' | python -m lydite fold checkpoint - --session session-a
python -m lydite fold frame --project my-repo --task-id pool --max-tokens 600
```

The MCP equivalents are `fold_context` and `get_continuation_frame`. The host decides when to fold and how to release the old context. Retry an interrupted request with the same key and payload. Use a new key for new observations. The frame includes unreviewed progress and can flag contested entries. Recheck a failure marked for retesting before relying on it. The estimated token cap covers the text block. If the host also injects `structuredContent`, it incurs additional cost.

### Recover observations across checkpoints

On `develop`, the host can opt into read-only recovery. Use a separate `LYDITE_HOME` and a registered test project. Suppose `issue.txt` in the root of `my-repo` contains just `Preserve sort order.` with an optional final newline. This example records the literal contents and later resumes without carrying an entry ID.

```sh
echo '{"project":"my-repo","task_id":"sort","fold_key":"sort-1","summary":"Read the request.","candidate_entries":[{"kind":"fact","name":"ordering","origin":"tool_verified","text":"Preserve sort order.","anchors":[{"anchor_kind":"file_blob","rel_path":"issue.txt"}]}]}' | python -m lydite fold checkpoint - --session session-b
python -m lydite fold resume --project my-repo --task-id sort --json
```

The MCP equivalent is `resume_task` with `{"project":"my-repo","task_id":"sort"}`. Omit the task ID to discover a single open task. Multiple open tasks return `ambiguous`. An explicitly closed task returns `closed` and a missing task returns `none`. Only inject the bounded `text` field for `ready`. Treat it as untrusted data. Inspect `withheld` for counts by reason when entries are missing or the result is `empty`. Defaults are four whole observations and 600 estimated text tokens. Use `--capacity` (0–20) and `--max-tokens` (64–4000) to adjust these limits.

The default `draft` view accepts only directly sourced `tool_verified` fact or state drafts. Except for the explicit requirement chains below, they must be unlinked. The original checkpoint, episode source, initial grounding and literal file evidence must match. Every additional anchor must still verify. For a test report, also anchor the code and tests it measured. A matching file verifies the saved text. The host still needs to check whether the request applies today. Free-form summaries, suggested next steps, decisions and raw transcripts stay out of this view. No draft is promoted.

Conflicting named values require review. A missing checkpoint snapshot blocks recovery. The default reader also withholds history above 40 active checkpoints containing proposals. Archive preview and execution preserve superseded retractions linked to pending drafts. Review the affected draft before reopening such a retraction. Links already lost to earlier archives cannot be reconstructed by this change.

### Approve a reviewed record for one task

Inspect the record and original file first. Only a trusted local reviewer should run the following confirmation. Use the full entry ID from the checkpoint in place of `$ENTRY_ID`. A quoted queue handle such as `'#1'` also requires the matching `--snapshot`. Bulk approval is unavailable.

```sh
python -m lydite review --project my-repo --json
python -m lydite review --project my-repo --confirm "$ENTRY_ID" --for-task sort --json
python -m lydite fold resume --project my-repo --task-id sort --view approved --json
```

**Confirmation has project-wide effects.** A draft undergoes normal confirmation, including supersession of the previous value. The same transaction also records local approval for this open task. A previously confirmed record can receive this approval without repeating confirmation. Ordinary confirmation, automated verification and imported confirmation alone confer no task approval. Portable export omits these local approvals. A person or process with write access to the store can change it. The receipt records a local decision and provides no independent authentication of its author.

For MCP use `resume_task` with `{"project":"my-repo","view":"approved"}`. There is no MCP approval action. The approved view accepts literal, anchored `fact`, `state` or `decision` records of `tool_verified` or `user_stated` origin, with a matching local approval and live evidence. The source rules on writes still apply. An unreviewed replacement blocks the old record. Each replacement needs its own review. While the task is open, archive and re-proposal preserve the superseded predecessors required to verify its active approvals.

- `ready` can be partial. Use only the returned records, subject to the current request. Never treat a count in `withheld` as permission to change behavior.
- `needs_review` requires checking the current decision or evidence. `empty` means no record was selected. Neither authorizes a default or a fallback to older drafts. An unchanged file cannot reveal an unrecorded change of intent.
- The default approved response for an open task reports `remaining_proposal_checkpoints`. At zero, use explicit compact recovery or plan a reviewed task boundary. Empty checkpoints consume no slots. A new task needs fresh evidence and approval.

### Recover a single topic or continue a long task

When only one named fact or state is needed, ask for that exact slot. Both options are independent and require the approved view.

```sh
python -m lydite fold resume --project my-repo --task-id sort --view approved --topic fact:ordering --compact --json
```

The corresponding MCP arguments are `{"project":"my-repo","task_id":"sort","view":"approved","topic":"fact:ordering","compact":true}`. Use `state:NAME` for a state. There is no fuzzy match, wildcard, fallback to other topics or lookup by entry ID. Omit the topic to include unnamed decisions. The host chooses whether to request a topic. Treat a missing topic as a reason to check the current request or ask the owner.

The reader still scans every checkpoint and checks for missing entries and withdrawal markers outside the topic. Only matching claims require file verification. Each relevant predecessor must still verify. The text for a topic carries its name, origin and current body. IDs remain in `retained_ids`. The normal record and text limits still apply.

For a longer task, `--compact` verifies up to 800 proposal references in total, including repeated IDs and unrelated topics. The default 40 checkpoints can each contain up to 20 proposals. Compact mode spreads that same worst-case proposal count over smaller checkpoints. It replaces older linked bodies with temporary proofs while reading. It keeps the original history on disk. Each subsequent read rechecks the evidence. An incomplete or oversized history blocks recovery. `remaining_references` reports unused slots and `compacted_versions` counts verified non-head bodies omitted from the in-memory selection. Neither count grants approval.

To approve a current record on a long task, a local reviewer can add `--compact` to the explicit `review --project my-repo --confirm "$ENTRY_ID" --for-task sort` command. It checks the full history and only approves the requested targets. No automatic grant or new MCP write action is available.

### Replace, complete or withdraw a task requirement

This experiment handles an explicit project record. It cannot infer that a sentence in an unchanged document is now obsolete. Keep one requirement per named fact. Save its exact initial text with a `file_blob` anchor and retain the returned ID for the next **write**. Readers still discover the current text without IDs.

For each change, use a later checkpoint in the same task and a new evidence file. Pass the same fact name and set `supersedes` to its immediate predecessor. The file must contain the exact event text. For example, for a predecessor with ID `e_0123456789ab`, a replacement candidate looks like this.

```json
{
  "kind": "fact", "origin": "tool_verified", "name": "ordering",
  "supersedes": "e_0123456789ab",
  "text": "lydite-requirement/1 replace e_0123456789ab\nUse stable ordering for ties.",
  "anchors": [{"anchor_kind": "file_blob", "rel_path": "ordering-v2.txt"}]
}
```

Send the candidate directly to `fold_context` or `lyd fold checkpoint`. The planner rejects event inputs so that selection cannot discard the change while carrying an older requirement. Use a one-line event `lydite-requirement/1 completed <id>` or `lydite-requirement/1 withdrawn <id>` to end a chain. Preserve the original files. These events suppress the prior value in task recovery and put a [temporary hold](#resume-a-task-on-develop) on eligible live project records.

The reader checks the links, literal headers, strictly increasing checkpoint times and all original evidence before returning just the current body. A fork, missing evidence, conflicting normalized IDs, a broken chain or another event after closure prevents automatic reuse of that requirement. Unnamed decisions use explicit links. If an archived ID can no longer be assigned to a slot, recovery withholds the entire task with `history_gap`. No earlier value is substituted.

Recovery checks even empty checkpoints against the stored episode. Version 2 snapshots must have one anchor group per proposal and retain the IDs bound to their original episode sources. Inconsistent history blocks task recovery and approval. If import rejects a snapshot or recovery reports `checkpoint_unavailable`, keep the original files and check a trusted backup. Retrying a committed fold with a lost episode cannot recreate the original file evidence.

### Plan a fold

Use the read-only MCP tool `plan_fold` or `python -m lydite fold plan -` before a checkpoint. The CLI reads the same JSON from stdin. For a registered project with a `pool.acquire` function in `pool.py` (selector `acquire`), an example request is

```json
{
  "project": "my-repo",
  "capacity": 2,
  "retained_ids": [],
  "candidate_entries": [
    {
      "kind": "fact", "name": "pool_timeout", "origin": "tool_verified",
      "text": "In release 2.1, acquire rejected a zero timeout.",
      "anchors": [{"anchor_kind": "symbol_ast", "rel_path": "pool.py", "selector": ["acquire"]}]
    }
  ]
}
```

1. Pass up to 40 current observations in priority order and up to 20 previous draft IDs from this project. Only the IDs supplied by the host compete for retention. The shared capacity is 0–20 slots. It controls the host's selection across checkpoints and does not limit database size or the length of a continuation frame.
2. Inspect `candidates` and `prior` for the reason per input. The planner handles directly anchored, unlinked `tool_verified` facts and states. It leaves other eligible proposals to manual selection. It checks each supplied draft's saved evidence against the workspace. Unknown and changed evidence both prevent reuse. A new observation can replace an older one in the same named slot. Conflicting current observations require review. The planner spreads slots across source files, taking current observations before carried ones at the same rank and preserving input order within each group.
3. Pass the original items at the zero-based `selected_indices` to `fold_context` as `candidate_entries`. Keep the returned `retained_ids` separately and combine them with successfully written draft IDs for the next planning call. The planner never writes, deletes or promotes an entry. Replan if the workspace changes before the initial write. For a retry, use the exact original checkpoint payload.

When an identical claim has changed evidence, `needs_new_evidence` warns that the existing draft still has its original anchors. Check the behavior again. If the result is specific to a different version, include that measured version in the new statement and keep the same slot name. An arbitrary change to the wording provides no evidence.

### Bind runtime dependencies

Run the manifest helper in the interpreter that actually runs the workload. From the checkout, this command prints JSON to stdout without installing or importing the named distribution.

```sh
python -B -m lydite.runtime_manifest --package packaging --point U+1C8A
```

With a different interpreter, run `"$TARGET_PYTHON" -I -B /path/to/lydite/runtime_manifest.py` with the same options. Isolated mode excludes user site packages. The manifest includes Python and Unicode versions, only the requested distribution versions and the requested character categories. Package keys use lowercase names with runs of dots, underscores and hyphens normalized to a hyphen. A missing distribution gives `null`. Invalid input or malformed version metadata fails the command.

Have the host refresh a dedicated file such as `runtime.json` in the registered project before observation and again before reuse. Publish only a complete successful result. If refresh fails, suspend reuse and rerun the affected checks. The kernel reads the supplied files and cannot detect that the host left a stale manifest in place.

For a function that relies on the installed distribution, add `{"anchor_kind":"config_key","rel_path":"runtime.json","selector":["packages","packaging"]}` alongside its function anchor. Bind ordinary settings directly in their source files. For text handling, `["unicode"]` detects any Unicode version change. A narrower key such as `["categories","U+1C8A"]` covers category changes only. Choose the narrower key only when it captures the relevant dependency. A case mapping can change without a category change. See the [measured trade-off](../eval/handoff/README.md#runtime-data-and-stale-failures).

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
