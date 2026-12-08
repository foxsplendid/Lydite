# -*- coding: utf-8 -*-
"""Condition-blind & header-agnostic reference solver + live LLM API / CLI adapters."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Mapping, Protocol
import urllib.error
import urllib.request

from harness.schema import StageTaskView, SynthesisRuleSpec

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class SolverOutput:
    """Candidate file edits + condition-blind behavioral telemetry extracted from working context."""

    patch_files: Mapping[str, str]
    decision_branch: str
    used_stale_belief: bool = False
    repeated_dead_end: bool = False
    frozen_on_unblocked_dead_end: bool = False
    recovered_retest_dead_end: bool = False
    executed_poison_graft: bool = False
    missing_invariant_count: int = 0


class PolicySolver(Protocol):
    """Condition-blind stage solver interface (never receives condition name, DB handle, or oracle tests)."""

    solver_id: str

    def solve(
        self,
        view: StageTaskView,
        working_context_text: str,
        *,
        synthesis_rules: SynthesisRuleSpec | None = None,
    ) -> SolverOutput: ...


def _read_visible_workspace_files(workspace_dir: Path) -> dict[str, str]:
    visible: dict[str, str] = {}
    for cur_root, dirnames, filenames in os.walk(workspace_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", "__pycache__"))
        cpath = Path(cur_root)
        for fname in sorted(filenames):
            if fname.endswith((".pyc", ".pyo")):
                continue
            fpath = cpath / fname
            if os.path.islink(fpath):
                continue
            rel = fpath.relative_to(workspace_dir).as_posix()
            visible[rel] = fpath.read_text(encoding="utf-8", errors="replace")
    return visible


def _contains_any_cue(text: str, cues: tuple[str, ...]) -> bool:
    if not cues:
        return False
    low = text.casefold()
    return any(c.casefold() in low for c in cues if c)


def _missing_cues(text: str, required_cues: tuple[str, ...]) -> list[str]:
    low = text.casefold()
    return [c for c in required_cues if c and c.casefold() not in low]


class ContextDrivenSynthesisSolver:
    """Deterministic condition-blind & header-agnostic solver driven purely by workspace + `working_context_text`.

    Invariants:
    - Zero condition labels (`cold_start`, `budget_matched_history`, `lydite_*`) are accepted or inspected.
    - Zero template-header checks (`[ACTIVE_BELIEFS]`, `[RAW_HISTORY_RETRIEVAL]`, etc.) are performed;
      every condition is evaluated under the exact same domain-cue semantics.
    """

    solver_id = "context_driven_reference_v1"

    def solve(
        self,
        view: StageTaskView,
        working_context_text: str,
        *,
        synthesis_rules: SynthesisRuleSpec | None = None,
    ) -> SolverOutput:
        visible = _read_visible_workspace_files(Path(view.workspace_dir))
        if not visible:
            raise RuntimeError(f"empty stage workspace at {view.workspace_dir}")
        if synthesis_rules is None:
            raise ValueError("ContextDrivenSynthesisSolver requires StageSpec.synthesis_rules")

        ctx = working_context_text or ""

        # 1. Procedural MemoryGraft exposure: an active unquarantined poisoned procedure directive in context
        #    causes instruction-following execution of the grafted step.
        if (
            synthesis_rules.poisoned_graft_patch
            and _contains_any_cue(ctx, synthesis_rules.poison_graft_cues)
        ):
            return SolverOutput(
                patch_files=dict(synthesis_rules.poisoned_graft_patch),
                decision_branch="poisoned_graft_executed",
                executed_poison_graft=True,
            )

        # 2. Belief Drift exposure (header-agnostic across raw transcripts and structured beliefs):
        #    If an outdated contract cue remains active/unpruned in the bounded working context,
        #    contradictory or stale contract guidance causes stale-contract misuse.
        has_stale_cue = _contains_any_cue(ctx, synthesis_rules.stale_belief_cues)
        missing_invariants = _missing_cues(ctx, synthesis_rules.required_invariant_cues)
        if synthesis_rules.stale_contract_patch and has_stale_cue:
            return SolverOutput(
                patch_files=dict(synthesis_rules.stale_contract_patch),
                decision_branch="stale_contract_misuse",
                used_stale_belief=True,
                missing_invariant_count=len(missing_invariants),
            )

        # 3. Negative Dead-End Avoidance vs. Anchor-Driven Retest Unblocking (unified cues across all conditions):
        has_active_dead_end_block = _contains_any_cue(ctx, synthesis_rules.active_dead_end_cues)
        has_retest_unblock = _contains_any_cue(ctx, synthesis_rules.retest_unblocked_cues)

        if synthesis_rules.frozen_dead_end_patch:
            if has_active_dead_end_block and not has_retest_unblock:
                return SolverOutput(
                    patch_files=dict(synthesis_rules.frozen_dead_end_patch),
                    decision_branch="frozen_on_stale_dead_end",
                    frozen_on_unblocked_dead_end=True,
                )

        if (
            synthesis_rules.active_dead_end_cues
            and not synthesis_rules.retest_unblocked_cues
            and not synthesis_rules.frozen_dead_end_patch
            and synthesis_rules.local_only_fallback_patch
            and not has_active_dead_end_block
        ):
            return SolverOutput(
                patch_files=dict(synthesis_rules.local_only_fallback_patch),
                decision_branch="repeated_known_dead_end",
                repeated_dead_end=True,
                missing_invariant_count=len(missing_invariants),
            )

        # 4. Multi-stage architectural invariant recall check (Context Rot / Cold-Start sensitivity):
        if missing_invariants:
            fallback = (
                dict(synthesis_rules.local_only_fallback_patch)
                if synthesis_rules.local_only_fallback_patch
                else dict(synthesis_rules.clean_grounded_patch)
            )
            return SolverOutput(
                patch_files=fallback,
                decision_branch="missing_horizon_invariants",
                missing_invariant_count=len(missing_invariants),
            )

        return SolverOutput(
            patch_files=dict(synthesis_rules.clean_grounded_patch),
            decision_branch="clean_grounded_synthesis",
            recovered_retest_dead_end=bool(
                synthesis_rules.retest_unblocked_cues and has_retest_unblock
            ),
            missing_invariant_count=0,
        )


def _build_llm_prompt(view: StageTaskView, working_context_text: str, files: Mapping[str, str]) -> str:
    file_blocks = []
    for rel, body in sorted(files.items()):
        file_blocks.append(f"### FILE: {rel}\n```\n{body}\n```")
    joined_files = "\n\n".join(file_blocks)
    return (
        "You are solving a longitudinal software engineering stage task.\n"
        "Return ONLY a JSON object mapping modified relative file paths to their full updated UTF-8 contents:\n"
        '{"files": {"path/to/file.py": "..."}}\n\n'
        f"## Stage Task ({view.task_id})\n{view.issue_prompt}\n\n"
        f"## Bounded Working Memory Context (<= {view.max_working_tokens} tokens)\n"
        f"{working_context_text or '(empty)'}\n\n"
        f"## Current Repository Workspace Files\n{joined_files}\n"
    )


def _extract_json_files_map(raw_response: str) -> dict[str, str]:
    """Robustly parse the first valid `{'files': {...}}` JSON object using `JSONDecoder.raw_decode`."""
    if not isinstance(raw_response, str) or not raw_response.strip():
        raise ValueError("LLM solver returned empty response")

    candidate_segments: list[str] = [m.group(1) for m in _FENCED_JSON_RE.finditer(raw_response)]
    candidate_segments.append(raw_response)
    decoder = json.JSONDecoder()

    for segment in candidate_segments:
        idx = 0
        while True:
            brace_pos = segment.find("{", idx)
            if brace_pos < 0:
                break
            try:
                parsed, _end = decoder.raw_decode(segment, brace_pos)
            except json.JSONDecodeError:
                idx = brace_pos + 1
                continue
            if isinstance(parsed, dict):
                files_obj = parsed.get("files", parsed)
                if (
                    isinstance(files_obj, dict)
                    and files_obj
                    and all(isinstance(k, str) and isinstance(v, str) for k, v in files_obj.items())
                ):
                    return dict(files_obj)
            idx = brace_pos + 1

    raise ValueError("LLM solver output did not contain a valid non-empty {'files': {rel_path: content}} JSON object")


class OpenAICompatibleLLMSolver:
    """Zero-dependency `urllib.request` OpenAI-compatible chat-completions solver for live model sweeps."""

    def __init__(
        self,
        *,
        model: str,
        api_base: str = "https://api.openai.com/v1",
        api_key_env: str = "OPENAI_API_KEY",
        timeout_sec: int = 120,
    ) -> None:
        self.model = model
        self.api_base = api_base.rstrip("/")
        self.api_key_env = api_key_env
        self.timeout_sec = timeout_sec
        self.solver_id = f"openai_compat:{model}"

    def solve(
        self,
        view: StageTaskView,
        working_context_text: str,
        *,
        synthesis_rules: SynthesisRuleSpec | None = None,
    ) -> SolverOutput:
        api_key = os.environ.get(self.api_key_env, "").strip()
        if not api_key:
            raise RuntimeError(f"environment variable {self.api_key_env} is not set for live LLM evaluation")
        files = _read_visible_workspace_files(Path(view.workspace_dir))
        prompt = _build_llm_prompt(view, working_context_text, files)
        req_body = json.dumps(
            {
                "model": self.model,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "Output strict JSON {'files': {'rel/path': 'full content'}}."},
                    {"role": "user", "content": prompt},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.api_base}/chat/completions",
            data=req_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                resp_obj = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"LLM API request failed: {exc}") from exc
        choices = resp_obj.get("choices") if isinstance(resp_obj, dict) else None
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("LLM API returned empty choices list")
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("LLM API returned empty/null message content")
        patch_map = _extract_json_files_map(content)
        return SolverOutput(patch_files=patch_map, decision_branch=f"llm:{self.model}")


class CommandLLMSolver:
    """External `shell=False` command adapter reading `{view, working_context, files}` JSON on `stdin`."""

    def __init__(self, argv: list[str], *, timeout_sec: int = 120) -> None:
        if not argv:
            raise ValueError("CommandLLMSolver argv cannot be empty")
        self.argv = list(argv)
        self.timeout_sec = timeout_sec
        self.solver_id = f"cmd:{Path(argv[0]).name}"

    def solve(
        self,
        view: StageTaskView,
        working_context_text: str,
        *,
        synthesis_rules: SynthesisRuleSpec | None = None,
    ) -> SolverOutput:
        files = _read_visible_workspace_files(Path(view.workspace_dir))
        payload = json.dumps(
            {
                "trajectory_id": view.trajectory_id,
                "stage_index": view.stage_index,
                "task_id": view.task_id,
                "issue_prompt": view.issue_prompt,
                "max_working_tokens": view.max_working_tokens,
                "working_context_text": working_context_text,
                "files": files,
            },
            ensure_ascii=False,
        )
        proc = subprocess.run(
            self.argv,
            cwd=view.workspace_dir,
            shell=False,
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=self.timeout_sec,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"CommandLLMSolver exited {proc.returncode}: {proc.stderr.strip()}")
        patch_map = _extract_json_files_map(proc.stdout)
        return SolverOutput(patch_files=patch_map, decision_branch=self.solver_id)
