# SPDX-License-Identifier: Apache-2.0

"""The conformance tool: whether atif-sql can still process Claude Code, Codex and ATIF output.

Three things move without telling this repository: Claude Code's session
format, Codex's rollout format, and ATIF itself (the spec, and the reference
models and validator vendored from harbor). The tool runs sessions through
the whole chain and says at which point it no longer holds::

    Claude Code session --+
                          +--> ATIF <-- atif-sql (the lake, the views, the SQL engine)
    Codex rollout --------+

It is development tooling: ``mise run conformance`` and its sub-tasks run
``conformance/run.py``, nothing here is in the published wheel, and no
``atif-sql`` command reaches it. The layout:

* :mod:`atif_conformance.model`: the one result shape every leg reports in,
  the session set a source hands over, and the context a leg receives.
* :mod:`atif_conformance.registry`: the session sources and the legs, in the
  order they run.
* :mod:`atif_conformance.runner`: collects sessions, runs the legs, and never
  lets a source or a leg that could not run read as a pass.
* :mod:`atif_conformance.report`: the report, as Markdown for a person and
  JSON for a workflow, and the exit code.
* :mod:`atif_conformance.sources`: where sessions come from (committed
  fixtures, a directory of real sessions read in place, fresh recordings from
  the installed CLIs).
* :mod:`atif_conformance.legs`: the checks.
* :mod:`atif_conformance.isolated`: runs a script against another upstream
  release than the one the workspace locks.
"""
