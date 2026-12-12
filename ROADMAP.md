# Roadmap

Lydite focuses on deterministic, local-first, anchor-verified memory for AI coding and research agents — keeping zero third-party Python runtime dependencies in the core kernel.

## Cognitive Horizon research branch

The prototype adds structural anchors, recoverable task folds and skill compilation with signed source evidence. The research verifier now accepts only exact scalar configuration facts. These changes have separate [verification instructions](docs/DEVELOPMENT.md) and have not shipped in the release below.

The [eight-repository pilot](eval/repairs/README.md) reached 80/80 repairs across five conditions. Both readers also solved every cold-start task. Function anchors preserved more accurate observations than file anchors, but the trial showed no savings in total probe requests or estimated text cost.

- Test new histories where diagnosis requires finding the faulty code and checking a dependent module. Keep the same-reader controls and measure cost across several handoffs.
- Compare host-selected checkpoints with autonomous exploration and writing. Measure which saved observations address actual reader demand.
- Test dependency-aware rechecks on unseen paths. Review the coverage of each procedure's verification command before making transfer claims.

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
