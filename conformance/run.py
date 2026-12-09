# SPDX-License-Identifier: Apache-2.0

"""Entry point of the conformance tool: ``uv run python conformance/run.py``.

Run by path, the way ``fuzz/run_fuzzers.py`` is, so Python puts this
directory on ``sys.path`` and the ``atif_conformance`` package beside this
file imports without being installed. ``mise run conformance`` and its
sub-tasks call it; ``--help`` lists the flags.
"""

from __future__ import annotations

import sys

from atif_conformance.cli import main

if __name__ == "__main__":
    sys.exit(main())
