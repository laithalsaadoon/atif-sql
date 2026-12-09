# SPDX-License-Identifier: Apache-2.0

"""The mechanisms of the engine leg: a temporary corpus, a lake beside it, and what is read from it.

Every module here does one stage and returns plain data. The rows are built
in :mod:`atif_conformance.legs.engine`.

* :mod:`~atif_conformance.engine.corpus` builds a source root that holds
  exactly one session set and runs the ``materialize`` use case over it, with
  the adapters ``atif-sql materialize`` wires.
* :mod:`~atif_conformance.engine.lake` loads that corpus into a DuckLake of
  its own and verifies it, through both writers a real lake has.
* :mod:`~atif_conformance.engine.surface` attaches the lake the way
  ``atif-sql query`` does, registers the views and macros, holds them to the
  catalog and runs the derived examples.
* :mod:`~atif_conformance.engine.invariants` compares each stored trajectory
  with its rows.
* :mod:`~atif_conformance.engine.reference` gets trajectories the reference
  implementation wrote, with no transcript behind them.

Nothing here takes a default root. Every corpus, lake and DuckDB file is
under a directory the caller passes, which the leg takes from its scratch
directory, so a run cannot reach ``~/.atif-sql``.
"""
