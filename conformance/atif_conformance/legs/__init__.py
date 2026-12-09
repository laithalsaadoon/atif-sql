# SPDX-License-Identifier: Apache-2.0

"""The checks: one module per leg, each exporting its ``LEG``.

* :mod:`.shapes`: record types, subtypes, content blocks, keys and CLI
  versions in the sessions, against the allowlist.
* :mod:`.convert`: each session through the converter, the vendored ATIF
  validator and the price table.
* :mod:`.atif`: the vendored ATIF models and validator against upstream's
  latest release, and the converter's output under upstream's validator.
* :mod:`.engine`: converted sessions and reference trajectories into a
  temporary corpus and lake, with every view, macro and example query run.
"""
