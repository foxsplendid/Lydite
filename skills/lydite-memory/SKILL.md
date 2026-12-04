---
name: lydite-memory
description: Use Lydite's anchor-verified local memory kernel across coding sessions. Trigger when recalling project architecture decisions, constraints, preferences, or verified procedures, or when proposing high-signal memories with file anchors at milestone completion.
---

# Lydite Memory Workflow

Lydite is a local-first, anchor-verified memory kernel (`lyd` CLI + `lydite` MCP server). Confirmed memories are injected automatically at `SessionStart` via Tier-1 briefing; deeper search and draft proposals run over Tier-2 MCP tools.

## Reading Project Memory

1. Call `search` (with `include_evidence="auto"` and `expand_hops=1`) when answering questions about prior architecture decisions, historical changes, constraints, or multi-session timelines.
2. Call `recall_procedures` before running unfamiliar build, release, migration, or debugging workflows.
3. When a confirmed procedure succeeds or fails in practice, call `record_outcome` (`outcome="helped"` or `"failed"`) so utility counters stay accurate.

## Proposing High-Signal Drafts (Anti-Spam Discipline)

1. Only call `propose_entries` for durable, reusable project knowledge (`decision`, `fact`, `preference`, `state`, `todo`, `procedure`) — never propose transient turn chatter or speculative guesses.
2. Attach concrete repository `anchors` (`file_blob` or `path_exists`) whenever a claim depends on source code or configuration files (`origin="tool_verified"`). If those files later change or disappear, Lydite automatically demotes the entry to `stale` instead of injecting outdated context.
3. Never attempt to self-confirm drafts over MCP. Present the owner with `lyd review -i` (interactive single-key triage) or `lyd review --confirm <id>` so promotion remains strictly owner-gated or verifier-checked.
