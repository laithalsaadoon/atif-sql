# SPDX-License-Identifier: Apache-2.0

"""Conformance tooling: whether atif-sql can still process Claude Code, Codex and ATIF output.

Development tooling, kept outside the published wheel. This package holds the
allowlist of record shapes the converter has looked at
(:mod:`atif_conformance.allowlist`, over ``conformance/known_shapes.json``)
and the reader that inventories a set of transcripts against it
(:mod:`atif_conformance.scan`).
"""
