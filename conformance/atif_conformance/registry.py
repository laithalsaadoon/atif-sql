# SPDX-License-Identifier: Apache-2.0

"""The session sources and the legs, in the order they run.

A source or a leg is registered by being listed here. Each lives in its own
module and exports one object (``SOURCE`` or ``LEG``; the fixtures and local
sources export one per agent), so building or replacing one is an edit to
that module alone.

Sources run first, in this order, and the legs then see every session set
the sources delivered. A leg depends on no other leg: what two legs both
need (the inventory of a session set, its sessions converted to ATIF) is
memoized on the context they share.
"""

from __future__ import annotations

from typing import Final

from atif_conformance.legs import atif, convert, engine, oracle, shapes
from atif_conformance.model import Leg, Source
from atif_conformance.sources import fixtures, live_claude, live_codex, local

SOURCES: Final[tuple[Source, ...]] = (
    fixtures.CLAUDE_CODE,
    fixtures.CODEX,
    local.CLAUDE_CODE,
    local.CODEX,
    live_claude.SOURCE,
    live_codex.SOURCE,
)

LEGS: Final[tuple[Leg, ...]] = (
    shapes.LEG,
    convert.LEG,
    oracle.LEG,
    atif.LEG,
    engine.LEG,
)


def source_names() -> tuple[str, ...]:
    """Every source name, once each, in registration order."""
    return tuple(dict.fromkeys(source.name for source in SOURCES))


def leg_names() -> tuple[str, ...]:
    """Every leg name, in registration order."""
    return tuple(leg.name for leg in LEGS)


__all__ = ["LEGS", "SOURCES", "leg_names", "source_names"]
