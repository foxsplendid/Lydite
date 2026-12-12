# -*- coding: utf-8 -*-
"""CLI entry point for EvoCodeMem-Bench (`python3 -m harness.cli`)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys

from harness.baselines import DEFAULT_MAX_WORKING_TOKENS, validate_token_budget_arg
from harness.runner import run_full_benchmark_suite, validate_trajectory_oracles_and_isolation
from harness.solvers import (
    CommandLLMSolver,
    ContextDrivenSynthesisSolver,
    OpenAICompatibleLLMSolver,
    BenchmarkSolver,
)
from trajectories import load_all_canonical_trajectories


def _split_cmd_argv(raw_cmd: str, *, flag_name: str) -> list[str]:
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        raise ValueError(f"{flag_name} must be a non-empty command string")
    argv = [tok for tok in shlex.split(raw_cmd.strip(), posix=(os.name != "nt")) if tok.strip()]
    if not argv:
        raise ValueError(f"{flag_name} resolved to an empty argv list")
    return argv


def _build_solver_from_args(args: argparse.Namespace) -> tuple[BenchmarkSolver, BenchmarkSolver]:
    if args.solver == "reference":
        s = ContextDrivenSynthesisSolver()
        return s, s
    if args.solver == "openai":
        if not args.model or not str(args.model).strip():
            raise ValueError("--model is required when --solver=openai")
        primary = OpenAICompatibleLLMSolver(
            model=args.model.strip(),
            api_base=args.api_base,
            api_key_env=args.api_key_env,
        )
        reader = (
            OpenAICompatibleLLMSolver(
                model=args.reader_model.strip(),
                api_base=args.api_base,
                api_key_env=args.api_key_env,
            )
            if args.reader_model and str(args.reader_model).strip()
            else primary
        )
        return primary, reader
    if args.solver == "command":
        if not args.solver_cmd:
            raise ValueError("--solver-cmd is required when --solver=command")
        primary_cmd = CommandLLMSolver(_split_cmd_argv(args.solver_cmd, flag_name="--solver-cmd"))
        reader_cmd = (
            CommandLLMSolver(_split_cmd_argv(args.reader_solver_cmd, flag_name="--reader-solver-cmd"))
            if args.reader_solver_cmd and str(args.reader_solver_cmd).strip()
            else primary_cmd
        )
        return primary_cmd, reader_cmd
    raise ValueError(f"unsupported solver: {args.solver!r}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="evocodemem",
        description="EvoCodeMem-Bench longitudinal code-evolution and cognitive-asset evaluation harness",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser(
        "validate",
        help="Run pre-flight anti-leakage and FAIL_TO_PASS / PASS_TO_PASS oracle validation across trajectories",
    )
    p_val.add_argument("--no-twins", action="store_true", help="Validate canonical trajectories only")

    p_run = sub.add_parser(
        "run",
        help="Execute Track A + Track B + Stage-T paired comparisons and write results",
    )
    p_run.add_argument(
        "--solver",
        choices=("reference", "openai", "command"),
        default="reference",
        help="Backend (default: privileged fixture replay with supplied patches)",
    )
    p_run.add_argument("--model", default=None, help="Primary LLM model name for --solver=openai")
    p_run.add_argument(
        "--reader-model",
        default=None,
        help="Optional lightweight reader LLM model for cross-model Stage-T asset transfer",
    )
    p_run.add_argument("--api-base", default="https://api.openai.com/v1", help="OpenAI-compatible base URL")
    p_run.add_argument("--api-key-env", default="OPENAI_API_KEY", help="Environment variable holding API key")
    p_run.add_argument("--solver-cmd", default=None, help="External command for --solver=command")
    p_run.add_argument("--reader-solver-cmd", default=None, help="External reader command for Stage-T transfer")
    p_run.add_argument("--no-twins", action="store_true", help="Skip isomorphic renamed twin trajectories")
    p_run.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_WORKING_TOKENS,
        help="Maximum working-memory token budget (64..4000, default: 1200)",
    )
    p_run.add_argument(
        "--out-dir",
        default=str(Path(__file__).resolve().parent.parent / "results"),
        help="Output directory for JSON ledger, summary JSON, and Markdown report",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    trajectories = load_all_canonical_trajectories()

    if args.command == "validate":
        from harness.perturbation import build_isomorphic_twin_trajectory

        targets = list(trajectories)
        if not args.no_twins:
            targets.extend(
                build_isomorphic_twin_trajectory(t, seed_tag="iso_v1")
                for t in trajectories
                if t.rename_lexicon
            )
        reports = [validate_trajectory_oracles_and_isolation(t) for t in targets]
        sys.stdout.write(json.dumps({"validated_trajectories": len(reports), "reports": reports}, indent=2) + "\n")
        return 0

    if args.command == "run":
        validate_token_budget_arg(args.max_tokens)
        primary_solver, reader_solver = _build_solver_from_args(args)
        summary = run_full_benchmark_suite(
            trajectories,
            solver=primary_solver,
            reader_solver=reader_solver,
            include_isomorphic_twins=not args.no_twins,
            max_working_tokens=args.max_tokens,
            out_dir=Path(args.out_dir),
        )
        sys.stdout.write(
            json.dumps(
                {
                    "total_trajectories": summary["total_trajectories"],
                    "total_stage_tasks": summary["total_stage_tasks"],
                    "track_a_longitudinal_pass_pct": summary["track_a_longitudinal_pass_pct"],
                    "solver_mode": summary["solver_mode"],
                    "paired_differences_pp": summary["track_a_stage_t_ablation"]["paired_differences_pp"],
                    "reconsolidation_macro_f1": summary["structural_reconsolidation"]["macro_f1"],
                },
                indent=2,
            )
            + "\n"
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
