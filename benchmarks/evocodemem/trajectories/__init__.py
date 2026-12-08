# -*- coding: utf-8 -*-
"""Canonical longitudinal repository evolution trajectories for EvoCodeMem-Bench."""

from __future__ import annotations

from harness.schema import TrajectorySpec
from trajectories.traj_01_token_gateway import build_token_gateway_trajectory
from trajectories.traj_02_schema_migrator import build_schema_migrator_trajectory
from trajectories.traj_03_polyglot_router import build_polyglot_router_trajectory


def load_all_canonical_trajectories() -> tuple[TrajectorySpec, ...]:
    """Load all 3 canonical 8-stage longitudinal trajectories (24 canonical stages; 48 with twins)."""
    return (
        build_token_gateway_trajectory(),
        build_schema_migrator_trajectory(),
        build_polyglot_router_trajectory(),
    )
