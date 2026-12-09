# SPDX-License-Identifier: Apache-2.0

"""The engine point: ATIF into a corpus and a lake, and every query surface on top. Not built yet.

When built, this leg materializes the session sets into a temporary corpus
and lake, binds every view and macro, runs the tested example queries, and
checks invariants between each trajectory and its rows. It also loads
trajectories written by the reference implementation at the newest spec
version it writes, with no transcript behind them, and queries those.

Until then it reports ``not-run``, so a run never reads as having checked the
engine.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from atif_conformance.model import FixHere, Leg, Point, Result, Status

if TYPE_CHECKING:
    from atif_conformance.model import LegContext

NAME: Final = "engine"


def _run(context: LegContext) -> list[Result]:
    del context
    return [
        Result(
            point=Point.ENGINE,
            version=None,
            check="engine",
            status=Status.NOT_RUN,
            evidence=("the engine leg is not built yet",),
            fix_here=(FixHere("conformance/atif_conformance/legs/engine.py", "_run"),),
        )
    ]


LEG: Final = Leg(
    name=NAME,
    summary="ATIF into a temporary corpus and lake; views, macros, example queries, invariants",
    points=(Point.ENGINE,),
    run=_run,
    offline=True,
)

__all__ = ["LEG", "NAME"]
