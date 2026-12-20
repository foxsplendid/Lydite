# Roadmap

Lydite focuses on deterministic, local-first, anchor-verified memory for AI coding and research agents — keeping zero third-party Python runtime dependencies in the core kernel.

## Core feature freeze on `develop`

`0.2.0.dev0` is the development build. The current scope is [task recovery and live project context](docs/USER_GUIDE.md#resume-a-task-on-develop), checkpoint integrity and [release verification](docs/DEVELOPMENT.md#release-checks). Keep `main` on 0.1.0 during validation. Defer new capabilities and larger studies until a concrete use case justifies them.

## Cognitive Horizon results

The prototype adds structural anchors, recoverable task folds and skill compilation with signed source evidence. The research verifier now accepts only exact scalar configuration facts. These changes have separate [verification instructions](docs/DEVELOPMENT.md) and have not shipped in the release below.

The [eight-repository pilot](eval/repairs/README.md) reached 80/80 repairs across five conditions. Both readers also solved every cold-start task. Function anchors preserved more accurate observations than file anchors, but the trial showed no savings in total probe requests or estimated text cost.

In the [multi-stage pilot](eval/stages/README.md), readers chose where to inspect and what to save across four more public histories. Each matched condition passed 13/16 repairs under combined hidden and upstream checks. Following calls reduced obsolete outcomes shown from 14 to 2 versus unverified selections. It also blocked useful evidence. All four policies on the actual first-round edits passed 6/8, with the same inherited regression.

In [two-module repairs](eval/stages/README.md#two-module-repairs), an independently anchored requirement survived when test results went stale. With a relevant requirement chosen by the host, readers passed 6/6 versus 4/6 with test evidence alone in a retrospective Marshmallow comparison. On a separate TinyDB task with fixed scoring, the corresponding results were 7/8 versus 3/8. The groups used the same number of requests and adding the requirement increased estimated text cost. Among 512 simulated draft candidates, the relevant TinyDB requirement ranked seventh, outside the four available slots.

The [task recovery pilot](eval/resume/README.md) tests an opt-in reader across multiple checkpoints without host-supplied draft IDs. Cold and automatic readers completed both three-stage public histories. Recovery excluded changed test evidence but added 16.0% estimated model-visible text. An unchanged issue still carried an obsolete deferral.

The [eight-project follow-up](eval/lifecycle/README.md) adds explicit replacement, completion and withdrawal for named draft requirements. The reader recovered all five active agreements. On the constructed downstream tasks the draft condition passed 3/8, cold 3/8, writer summaries 5/8 and complete agreement histories 8/8. A separate simulation of review reached 8/8 on the same cases.

The [six-visit study](eval/task_review/README.md) tests local task approvals and simulated changes on four fresh public projects. All four conditions passed 4/4 chains on the original checks. Additional upstream tests reduced that to 3/4 in every condition. A seventh visit corrected the shared regression. The approved reader made fewer register queries than cold start but more than a current decision log, and used more estimated text than both.

The [on-demand study](eval/continuation/README.md) used selected upstream checks from the outset and up to 108 checkpoints in the separate delivery check. All four conditions completed 2/4 primary chains. Requesting named topics cut individual anchor checks from 1,440 to 28 and estimated visible text by 21.8% relative to automatic retrieval. A short maintained note used the least text. Approvals were simulated, and total time and cost remain unmeasured. No task success advantage was established.

A future trial should compare against a short current log and count owner interventions, record maintenance and reruns. Dependency selection remains experimental. A changed lookup table escaped every observed function check, while binding the whole table also withheld five accurate results.

## Shipped in `v0.1.0`

| Area | Capabilities |
| --- | --- |
| **Anti-laundering memory kernel** | 6 structured kinds (`state`, `decision`, `fact`, `preference`, `todo`, `procedure`), 4 epistemic origins (`user_stated`, `tool_verified`, `agent_inferred`, `external_doc`), pre-hash secret/PII redaction, `derived_from` origin clamping, and permanent `rejected` tombstones. |
| **Tri-axis grounded invalidation** | Bi-temporal windows (`valid_from`, `valid_until`, `event_time`, `--as-of`), LF-normalized repository `file_blob` & `path_exists` anchors, AGM explicit retraction (`retracts`), and cycle-safe `depends_on` cascade. |
| **Two-tier recall & hybrid retrieval** | Lock-free `?mode=ro` Tier-1 startup briefing (`<= 6,000` chars, prompt-cache-friendly prefix), 5-column SQLite FTS5 `trigram` + BM25, optional stdlib HTTP vector RRF plugin (`LYDITE_EMBED_*` / `lyd config embed`), 1-hop link & selective tag expansion, intent-adaptive bounded evidence, confidence-gated trust-isolated transcript fallback, cross-session inventory aggregation, and exact temporal span math. |
| **UX & host integrations** | Unified `lyd` CLI, one-command safe host setup (`lyd setup` / `lyd init --setup`), single-keypress interactive triage (`lyd review -i`), 4-gate deterministic verifier (`lyd review --auto-verify`), `lyd doctor` health diagnostics, stdio MCP server (`lyd mcp`), `SKILL.md` exporter (`lyd export-skill`), and `Lydite Capture` browser extension (`browser-capture/` + `lyd import-chat`). |

## Future Exploration (Outside Frozen `v0.1` Kernel)

- **End-to-end encrypted cross-device sync**: Zero-knowledge encrypted delta sync across macOS, Windows, and Linux workstations without manual `lyd export` / `lyd import`.
- **Native desktop / menubar review companion**: Lightweight visual inbox for reviewing anchored memory cards, timeline diffs, and stale-anchor highlights.
- **Shared team verification packs**: Curated team-level `decision` and `procedure` bundles with git-signed anchor provenance.
