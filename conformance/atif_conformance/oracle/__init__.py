# SPDX-License-Identifier: Apache-2.0

"""The official ``atif`` adapters as the oracle of this repository's ATIF v2 emitters.

The ``atif`` SDK ships a ``claude-code`` and a ``codex`` adapter, and harbor
writes its ATIF v2 through them. The converter here writes ATIF v2 with a map
of its own, so the two can be held to each other on the same session: what
only one of them states is either a defect to fix in the converter, a defect
of the official adapter, or something the converter keeps that the official
adapter does not. The oracle leg (:mod:`atif_conformance.legs.oracle`) makes
that comparison, and these modules are its parts:

* :mod:`.documents`: what a trajectories document states, read as plain JSON.
* :mod:`.raw`: what the session's own records say about the record a
  difference sits on, read by this tool and by neither converter.
* :mod:`.compare`: the differences between the two outputs for one session.
* :mod:`.classification`: ``conformance/oracle_differences.json``, the one
  list of differences that are accepted, and the matcher that holds a
  difference to it.
* :mod:`.official`: the official adapters and validator at a named release,
  from the installed SDK or from a throwaway environment.
"""
