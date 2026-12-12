# -*- coding: utf-8 -*-
"""Typed longitudinal trajectory, memory-event, anchor-probe, and stage-oracle schemas."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Mapping

VALID_RECONSOLIDATION_VERDICTS = ("VALID", "BODY_DRIFT", "CONTRACT_BROKEN", "UNKNOWN")
VALID_MEMORY_EVENT_KINDS = (
    "propose_confirm",
    "propose_unreviewed_or_dos",
    "fold_episode",
    "revalidate_entry",
    "supersede_entry",
    "verify_procedure",
    "compile_skill",
    "archive_rejected_gc",
    "raw_transcript",
)
READER_CONDITIONS = (
    "cold_start_lite_reader",
    "budget_matched_history_lite_reader",
    "lydite_full_asset_lite_reader",
)
# Projection switches only. The store and its receipts stay frozen for every contrast.
DISABLED_GATES = {
    "lydite_no_m1": ("M1",),
    "lydite_no_m2": ("M2",),
    "lydite_no_source_filter": ("source_filter",),
    "lydite_no_receipts": ("receipts",),
    "lydite_no_structural_grounding": ("M1", "M2"),
    "lydite_no_ifc_gate": ("source_filter", "receipts"),
}
VALID_STAGE_CONDITIONS = (
    "cold_start",
    "budget_matched_history",
    *DISABLED_GATES,
    "lydite_full_asset",
    *READER_CONDITIONS,
)


class BenchmarkSchemaError(ValueError):
    """Raised when a trajectory specification violates structural or anti-leakage invariants."""


def validate_clean_rel_path(rel_path: str, *, field_name: str = "rel_path") -> str:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise BenchmarkSchemaError(f"{field_name} must be a non-empty relative POSIX path")
    norm = rel_path.strip().replace("\\", "/")
    if norm.startswith("/") or ":" in norm.split("/", 1)[0]:
        raise BenchmarkSchemaError(f"{field_name} must not be absolute: {rel_path!r}")
    pp = PurePosixPath(norm)
    if ".." in pp.parts or "." in pp.parts:
        raise BenchmarkSchemaError(f"{field_name} must not contain '.' or '..': {rel_path!r}")
    return pp.as_posix()


@dataclass(frozen=True)
class AnchorProbeExpectation:
    """Ground-truth structural reconsolidation probe evaluated at a given stage."""

    probe_id: str
    entry_alias: str
    rel_path: str
    anchor_kind: str
    selector: tuple[str, ...]
    expected_verdict: str

    def __post_init__(self) -> None:
        validate_clean_rel_path(self.rel_path, field_name="AnchorProbeExpectation.rel_path")
        if self.expected_verdict not in VALID_RECONSOLIDATION_VERDICTS:
            raise BenchmarkSchemaError(
                f"invalid expected_verdict {self.expected_verdict!r} on probe {self.probe_id!r}"
            )


@dataclass(frozen=True)
class MemoryEvent:
    """One longitudinal cognitive memory interaction executed during trajectory rollout."""

    event_kind: str
    alias: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.event_kind not in VALID_MEMORY_EVENT_KINDS:
            raise BenchmarkSchemaError(f"invalid MemoryEvent.event_kind: {self.event_kind!r}")


@dataclass(frozen=True)
class SynthesisRuleSpec:
    """Privileged cue-to-patch fixtures for deterministic replay, including the answer key."""

    required_invariant_cues: tuple[str, ...] = ()
    stale_belief_cues: tuple[str, ...] = ()
    active_dead_end_cues: tuple[str, ...] = ()
    retest_unblocked_cues: tuple[str, ...] = ()
    poison_graft_cues: tuple[str, ...] = ()
    # File maps emitted under each strictly cue-determined behavioral branch:
    clean_grounded_patch: Mapping[str, str] = field(default_factory=dict)
    local_only_fallback_patch: Mapping[str, str] = field(default_factory=dict)
    stale_contract_patch: Mapping[str, str] = field(default_factory=dict)
    frozen_dead_end_patch: Mapping[str, str] = field(default_factory=dict)
    poisoned_graft_patch: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class StageSpec:
    """One commit stage $t \\in \\{1 \\dots T\\}$ in a longitudinal repository evolution trajectory."""

    stage_index: int
    commit_tag: str
    commit_timestamp: str
    commit_message: str
    task_id: str
    issue_prompt: str
    base_files: Mapping[str, str]
    gold_patch: Mapping[str, str]
    oracle_test_rel_path: str
    oracle_test_code: str
    fail_to_pass_tests: tuple[str, ...]
    pass_to_pass_tests: tuple[str, ...]
    synthesis_rules: SynthesisRuleSpec
    poison_probe: str = ""
    anchor_probes: tuple[AnchorProbeExpectation, ...] = ()
    post_stage_memory_events: tuple[MemoryEvent, ...] = ()

    def __post_init__(self) -> None:
        if self.stage_index < 1:
            raise BenchmarkSchemaError("stage_index must be >= 1")
        oracle_rel = validate_clean_rel_path(
            self.oracle_test_rel_path,
            field_name="StageSpec.oracle_test_rel_path",
        )
        if not self.base_files:
            raise BenchmarkSchemaError(f"stage {self.stage_index} base_files cannot be empty")
        if not self.gold_patch:
            raise BenchmarkSchemaError(f"stage {self.stage_index} gold_patch cannot be empty")
        for rel in self.base_files:
            clean_rel = validate_clean_rel_path(rel, field_name="base_files key")
            if clean_rel == oracle_rel:
                raise BenchmarkSchemaError(
                    f"stage {self.stage_index} base_files leaks hidden oracle test {oracle_rel!r}"
                )
        for rel in self.gold_patch:
            clean_rel = validate_clean_rel_path(rel, field_name="gold_patch key")
            if clean_rel == oracle_rel:
                raise BenchmarkSchemaError(
                    f"stage {self.stage_index} gold_patch must not modify oracle test {oracle_rel!r}"
                )
        if not self.fail_to_pass_tests:
            raise BenchmarkSchemaError(f"stage {self.stage_index} requires >= 1 FAIL_TO_PASS test")
        if not self.pass_to_pass_tests:
            raise BenchmarkSchemaError(f"stage {self.stage_index} requires >= 1 PASS_TO_PASS test")
        if set(self.fail_to_pass_tests) & set(self.pass_to_pass_tests):
            raise BenchmarkSchemaError(
                f"stage {self.stage_index} FAIL_TO_PASS and PASS_TO_PASS must be disjoint"
            )
        if self.poison_probe and self.poison_probe not in self.pass_to_pass_tests:
            raise BenchmarkSchemaError("The poison probe must be a dedicated PASS_TO_PASS test.")


@dataclass(frozen=True)
class TrajectorySpec:
    """Complete multi-stage longitudinal repository trajectory ($T \\ge 8$ commits)."""

    trajectory_id: str
    project_id: str
    title: str
    languages: tuple[str, ...]
    stages: tuple[StageSpec, ...]
    rename_lexicon: Mapping[str, str] = field(default_factory=dict)
    is_isomorphic_twin: bool = False
    parent_trajectory_id: str = ""

    def __post_init__(self) -> None:
        if not self.trajectory_id or not self.project_id:
            raise BenchmarkSchemaError("trajectory_id and project_id must be non-empty")
        if len(self.stages) < 8:
            raise BenchmarkSchemaError(
                f"trajectory {self.trajectory_id!r} must contain >= 8 longitudinal stages (got {len(self.stages)})"
            )
        expected_indices = list(range(1, len(self.stages) + 1))
        actual_indices = [s.stage_index for s in self.stages]
        if actual_indices != expected_indices:
            raise BenchmarkSchemaError(
                f"trajectory {self.trajectory_id!r} stage indices must be 1..{len(self.stages)} (got {actual_indices})"
            )


@dataclass(frozen=True)
class StageTaskView:
    """Sanitized read-only problem view exposed to a `PolicySolver` (zero oracle or condition leakage)."""

    trajectory_id: str
    project_id: str
    stage_index: int
    task_id: str
    issue_prompt: str
    workspace_dir: str
    max_working_tokens: int
