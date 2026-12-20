<div align="center">
  <img src="docs/assets/logo-mark.svg" width="112" height="112" alt="Lydite Memory Vault Mark" />
  <h1>Lydite</h1>
  <p><strong>The Touchstone for AI Agent Memory — Anchor-Verified, Anti-Laundering, Local-First.</strong></p>

  <p>
    <a href="https://pypi.org/project/lydite/"><img src="https://img.shields.io/pypi/v/lydite?color=d97706&label=PyPI" alt="PyPI version" /></a>
    <a href="https://github.com/foxsplendid/Lydite/actions/workflows/ci.yml"><img src="https://github.com/foxsplendid/Lydite/actions/workflows/ci.yml/badge.svg" alt="CI status" /></a>
    <img src="https://img.shields.io/badge/python-3.11%2B%20%7C%20zero--deps-0d9488" alt="Python 3.11+ | Zero Dependencies" />
    <img src="https://img.shields.io/badge/protocol-MCP%20stdio-2563eb" alt="MCP Stdio" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-238636" alt="MIT License" /></a>
  </p>

  <p>
    <a href="README.md"><strong>English</strong></a> ·
    <a href="README.zh.md">简体中文</a> ·
    <a href="docs/USER_GUIDE.md">User Guide</a> ·
    <a href="docs/OVERVIEW.md">Architecture</a> ·
    <a href="browser-capture/README.md">Browser Capture</a> ·
    <a href="docs/PRIVACY.md">Privacy</a>
  </p>
</div>

---

**Lydite** (*Lydian stone*, the siliceous black touchstone goldsmiths rub metal against to separate pure gold from counterfeits) is a local-first memory verification kernel and MCP server for AI coding agents (**Claude Code**, **Codex CLI**, **Antigravity**, **Cursor**, and any MCP-compatible host).

## Development checkout

`main` carries the stable 0.1.0 release. This checkout on `develop` reports `0.2.0.dev0`. Use a separate `LYDITE_HOME` and run `python -m lydite doctor --json` from the repository root to check the version and data root. Your installed `lyd` may still run 0.1.0. Keep the stable store untouched during [migration checks](docs/DEVELOPMENT.md#release-checks).

For an open task, [resume approved decisions](docs/USER_GUIDE.md#resume-a-task-on-develop) before acting on project background. A pending replacement, completion or withdrawal can temporarily hide the previous value from live project reads.

The [user guide](docs/USER_GUIDE.md) covers structural anchors, resumable folds and attested skills. See [verification](docs/DEVELOPMENT.md) for the real-history pilot and [EvoCodeMem](benchmarks/evocodemem/README.md) for synthetic replay. The figure below combines historical development and holdout judgments across systems with an older offline replay. It predates these research changes.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmark-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmark-light.svg" />
    <img alt="Lydite Empirical Benchmark Results" src="docs/assets/benchmark-light.svg" width="100%" />
  </picture>
</p>

## 30-Second Quick Start

Install the standalone `lyd` CLI directly from PyPI via [`uv`](https://docs.astral.sh/uv/) (or `pipx` / `pip`):

```bash
uv tool install lydite
```

Inside any Git repository, initialize your local store (`$LYDITE_HOME`), wire your coding agents (creates `*.bak` backups automatically), and verify health:

```bash
lyd init --setup all
lyd doctor
```

*(Optional)* Enable local hybrid vector reranking alongside SQLite FTS5 `trigram` (falls back silently to FTS5 whenever offline):

```bash
lyd config embed --url http://127.0.0.1:11434/api/embed --model bge-m3
```

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/terminal-demo-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/terminal-demo-light.svg" />
    <img alt="Lydite Setup and Interactive Review Demo" src="docs/assets/terminal-demo-light.svg" width="100%" />
  </picture>
</p>

## Works With Your Coding Agents

Lydite keeps one user-owned SQLite store (`~/.local/share/lydite` on macOS/Linux, `%LOCALAPPDATA%\Lydite` on Windows) shared safely across all your local agents:

<details open>
<summary><strong>Claude Code &amp; Codex CLI (Automatic One-Command Setup)</strong></summary>

<br />

Preview the exact JSON/TOML diff first (dry-run), then apply:

```bash
lyd setup all          # Preview unified diff without touching disk
lyd setup all --run    # Merge MCP + SessionStart/SessionEnd hooks (saves *.bak)
```

- The **`SessionStart` hook** reads up to 6,000 characters of confirmed project background in read-only mode. It does not choose an active task.
- **Stdio MCP** (`lyd mcp`) exposes project search and review proposals. On `develop`, use `resume_task` with `view="approved"` for an ongoing task.
- **`SessionEnd` hook**: Appends a lightweight event drained by `lyd maintain` into redacted `transcripts.db`.

</details>

<details>
<summary><strong>Antigravity / Cursor / Any MCP Host</strong></summary>

<br />

Add `lyd mcp` to your host's `mcp_config.json` (for example `~/.gemini/config/mcp_config.json` in Antigravity or `~/.cursor/mcp.json` in Cursor):

```json
{
  "mcpServers": {
    "lydite": {
      "command": "lyd",
      "args": ["mcp", "--agent", "antigravity"]
    }
  }
}
```

Pair with [`skills/lydite-memory/SKILL.md`](skills/lydite-memory/SKILL.md) so the agent automatically recalls verified procedures before complex workflows and proposes repo-anchored drafts at milestone completion.

</details>

## How Lydite Stops Memory Laundering & Code Drift

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg" />
    <img alt="Lydite Touchstone Architecture Diagram" src="docs/assets/architecture-light.svg" width="100%" />
  </picture>
</p>

| Pillar | What Lydite Enforces |
| --- | --- |
| **1. Epistemic Origin Clamping** | Separates **6 memory kinds** (`state`, `decision`, `fact`, `preference`, `todo`, `procedure`) across **4 origins** (`user_stated` > `tool_verified` > `agent_inferred` > `external_doc`). MCP callers can never forge `user_stated` or self-confirm entries; `derived_from` children clamp automatically to their weakest parent origin. |
| **2. Promotion and tombstones** | Sensitive patterns are redacted before hashing. Review drafts with `lyd review -i`. Automated approval is limited to exact scalar configuration facts. Rejected IDs remain blocked. |
| **3. Tri-Axis Grounded Invalidation** | Every entry tracks bi-temporal windows (`valid_from`, `valid_until`, `event_time`, `--as-of`), LF-normalized repository `file_blob` / `path_exists` SHA-1 anchors, AGM explicit `retracts` links, and cycle-safe `depends_on` cascades. When source files change, stale claims stop injecting immediately. |
| **4. Two-Tier Recall & Skills Bridge** | Startup stays lean (up to 6,000 characters in the briefing), while deep queries run over 5-column FTS5 `trigram` + BM25 + optional HTTP vector RRF, 1-hop graph/tag expansion, intent-routed bounded evidence, and `lyd export-skill` (`procedure` → portable `SKILL.md`). |

## Daily 3-Step Workflow

1. **Code normally in your agent** — Confirmed context loads at startup; agents search history and propose anchored `draft` entries over MCP as you solve bugs or lock in architecture decisions.
2. **Review drafts** — Use `lyd review -i` to confirm, reject or revalidate. Preview eligible configuration facts with `lyd review --project <id> --auto-verify`.
3. **Keep anchors fresh (`lyd maintain`)** — Drains queued transcripts into redacted `transcripts.db`, marks refactored code anchors `stale`, and syncs optional local embeddings.

## Browser Companion: Lydite Capture (`browser-capture/`)

When high-value design discussions happen in **ChatGPT** or **Claude** on the web, the zero-dependency Manifest V3 extension under [`browser-capture/`](browser-capture/README.md) exports selected threads into a local `.zip`—ready for one-step redacted ingestion:

```bash
lyd import-chat ~/Downloads/lydite-chatgpt-20261205T000000Z.zip --project my-repo
```

## CLI & MCP Reference

<details>
<summary><strong>Expand full <code>lyd</code> CLI command reference</strong></summary>

<br />

| Category | Command | Description |
| --- | --- | --- |
| **Setup & Health** | `lyd init [--setup all]` | Initialize `$LYDITE_HOME`, register canonical Git root (worktree-aware), optionally wire hosts. |
| | `lyd setup [target] [--run] [--uninstall]` | Preview diff or atomically wire/unwire `claude-code`, `codex`, or `all` (`*.bak` backups). |
| | `lyd doctor [--ping]` | Check SQLite FTS5 `trigram`, project mapping, host wiring, and live embedding endpoint. |
| | `lyd config embed` | Save or clear optional HTTP embedding provider (`Ollama /api/embed` or OpenAI `/v1/embeddings`). |
| **Daily Loop** | `lyd status` | Read-only counts by state, queue depth, captured sessions, and database size. |
| | `lyd review [-i \| --auto-verify]` | Single-key interactive triage, snapshot batch actions (`--confirm`/`--reject`/`--revalidate`/`--edit`), or exact configuration verification. |
| | `lyd fold checkpoint` / `lyd fold frame` | Save progress and inspect failures that may warrant another attempt. |
| | `lyd fold resume --project NAME --view approved` | Read current records with [explicit local task approval](docs/USER_GUIDE.md#approve-a-reviewed-record-for-one-task). Omit `--view` for drafts. |
| | `lyd fold resume --project NAME --view approved --topic fact:ordering --compact` | [Read one named topic or verify a longer task](docs/USER_GUIDE.md#recover-a-single-topic-or-continue-a-long-task). Each option works independently. Original history stays on disk. |
| | `lyd verify-skill` / `lyd compile-skill` | Verify a declared command against a specific episode and compile corroborated procedures. |
| | `lyd maintain` | Drain `SessionEnd` queue, run tri-axis invalidation scan, detect duplicates/failing procedures, sync vectors. |
| **Search & Recall** | `lyd search "<query>"` | Hybrid lexical/vector + 1-hop search with `--kind`, `--state`, `--after`, `--before`, `--as-of`, `--auto-evidence`. |
| | `lyd show <id>` | Inspect full lineage, `[contested]` challengers, sources, links, file anchors, and outcome counters. |
| | `lyd brief` | Emit lock-free (`?mode=ro`) confirmed-only Tier-1 startup briefing. |
| **Capture & Exit** | `lyd import-chat <file>` | Redact and import `Lydite Capture` `.zip` or `.json`/`.jsonl` chats into `transcripts.db`. |
| | `lyd export-skill <id> --out <dir>` | Export a verified confirmed `procedure` into a leak-checked `SKILL.md`. |
| | `lyd render-note <project>` | Render a lock-free confirmed-only Markdown progress note. |
| | `lyd export` / `lyd import` | Transfer structured records, folds and session restrictions. Task approvals, captured session bodies and the runner key stay local. |
| | `lyd gc [--run]` | Cold-archive aged non-active entries to `.jsonl.gz` and prune unreferenced transcripts safely. |

</details>

<details>
<summary><strong>Expand MCP Server tools (<code>lyd mcp</code>) &amp; Verification suite</strong></summary>

<br />

**MCP Tools (`stdio` JSON-RPC 2.0)**:
- `get_briefing` — Lock-free confirmed Tier-1 project briefing.
- `search` — Intent-routed hybrid search (`expand_hops=1`, `include_evidence="auto"`, `include_transcripts="auto"`, temporal summary math, and inventory aggregation).
- `recall_procedures` — Utility-ranked, live-anchor-checked runbook recall.
- `get_entry` — Full provenance, anchors, links, and bounded source excerpts for one entry ID.
- `propose_entries` — Propose `draft` entries or AGM `retract` actions (enforces redaction, origin clamping, and anchor hashing).
- `record_outcome` — Log `used` / `helped` / `failed` execution feedback on confirmed procedures.
- `plan_fold` — [Choose observations within a slot limit](docs/USER_GUIDE.md#plan-a-fold) and recheck earlier draft evidence without writing to memory.
- `fold_context` — Save a checkpoint, episode, draft proposals and grounded failed attempts.
- `resume_task` — [Recover draft evidence or locally approved records](docs/USER_GUIDE.md#recover-observations-across-checkpoints) for one active task without supplying entry IDs. Drafts remain the default.
- `get_continuation_frame` — Return bounded handoff text and separate structured diagnostics.

**Run the local verification & ablation suite**:

```bash
python -m unittest discover -s tests -v
python eval/continuity_eval.py
python eval/ablation_runner.py --include-m4-plus
python eval/history_transfer.py diagnose
(cd benchmarks/evocodemem && python -B -m unittest discover -s tests -v)
python -B browser-capture/tests/test_extension.py
python tools/check_public_tree.py
```

</details>

## License

MIT. See [LICENSE](LICENSE).
