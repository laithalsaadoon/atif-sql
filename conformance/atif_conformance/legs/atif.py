# SPDX-License-Identifier: Apache-2.0

"""The ATIF point: the vendored models and validator against upstream's latest. Not built yet.

When built, this leg compares the ATIF models and validator vendored in
``atif_converter.domain.atif`` with the newest harbor release, validates the
converter's output with that release's validator in an isolated environment,
and compares the spec versions each side writes and accepts.

Until then it reports ``not-run``, so a run never reads as having checked
ATIF.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from atif_conformance.model import FixHere, Leg, Point, Result, Status

if TYPE_CHECKING:
    from atif_conformance.model import LegContext

NAME: Final = "atif"


def _run(context: LegContext) -> list[Result]:
    return [
        Result(
            point=Point.ATIF,
            version=context.options.expected_versions.get("harbor"),
            check="atif",
            status=Status.NOT_RUN,
            evidence=("the ATIF leg is not built yet",),
            fix_here=(FixHere("conformance/atif_conformance/legs/atif.py", "_run"),),
        )
    ]


LEG: Final = Leg(
    name=NAME,
    summary="vendored ATIF models and validator against upstream's latest release",
    points=(Point.ATIF,),
    run=_run,
    offline=False,
)

__all__ = ["LEG", "NAME"]
