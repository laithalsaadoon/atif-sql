# SPDX-License-Identifier: Apache-2.0

"""The versions this repository was last verified against, from the release watch's pins.

``.github/conformance-pins.json`` is the release watch's data file
(``scripts/conformance_release_watch.py`` owns its full schema and validates
it). The conformance tool reads one thing from it: the pinned version of each
upstream, to print beside the version a run tested and to name the pin as the
last edit once a newer version passes.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from pathlib import Path

#: The pins file, relative to the repository root.
PINS_FILE: Final = ".github/conformance-pins.json"


def load_pins(repo_root: Path) -> dict[str, str]:
    """Each upstream's pinned version, or an empty mapping when the file can't be read.

    A missing or malformed pins file is the release watch's failure to
    report, with its own tests; here it only means the report prints no pin.
    """
    try:
        document = json.loads((repo_root / PINS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    upstreams = document.get("upstreams") if isinstance(document, dict) else None
    if not isinstance(upstreams, dict):
        return {}
    pins: dict[str, str] = {}
    for key, pin in upstreams.items():
        version = pin.get("version") if isinstance(pin, dict) else None
        if isinstance(key, str) and isinstance(version, str):
            pins[key] = version
    return pins


__all__ = ["PINS_FILE", "load_pins"]
