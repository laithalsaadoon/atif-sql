# SPDX-License-Identifier: Apache-2.0

"""The report of one run: JSON for a workflow, Markdown for a person, and the exit code.

The report is a work list. Its Markdown leads with the drift rows, each with
its evidence and the place to fix it, then the rows that could not run and
why, then what passed. Its JSON carries the same rows under ``results``, in
the one shape every leg reports in.

EXIT CODES. 0: every row passed. 1: at least one row is drift. 3: no drift,
and at least one row could not run, so the run did not check everything it
was asked to; a report with no row at all is 3 as well, since a run that
checked nothing has not found that the chain holds. 2 is a usage error and
never comes from a report.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from atif_conformance.model import Point, Result, SessionSet, Status

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from atif_conformance.model import Options

#: The ``schema`` value of the JSON report. A renamed or removed field moves it.
REPORT_SCHEMA: Final = 1

EXIT_PASS: Final = 0
EXIT_DRIFT: Final = 1
EXIT_USAGE: Final = 2
EXIT_NOT_RUN: Final = 3

_PIN_TITLES: Final = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "harbor": "harbor",
    "atif": "atif",
}


def _now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class Report:
    """Everything one run found.

    ``session_versions`` runs parallel to ``session_sets``: the CLI version
    each set was written by. ``sources`` and ``legs`` are the ones that ran,
    after the agent and offline filters.
    """

    options: Options
    pins: Mapping[str, str]
    session_sets: tuple[SessionSet, ...]
    session_versions: tuple[str | None, ...]
    sources: tuple[str, ...]
    legs: tuple[str, ...]
    results: tuple[Result, ...]
    generated_at: str = field(default_factory=_now)

    def count(self, status: Status) -> int:
        """How many rows carry ``status``."""
        return sum(1 for result in self.results if result.status is status)

    @property
    def exit_code(self) -> int:
        """0 when every row passed, 1 on drift, 3 when a row could not run and none drifted.

        A report with no row is 3: nothing was checked.
        """
        if self.count(Status.DRIFT):
            return EXIT_DRIFT
        if self.count(Status.NOT_RUN) or not self.results:
            return EXIT_NOT_RUN
        return EXIT_PASS

    def to_json(self) -> dict[str, Any]:
        """The JSON document ``--json-out`` writes."""
        options = self.options
        return {
            "schema": REPORT_SCHEMA,
            "generated_at": self.generated_at,
            "selection": {
                "agents": [agent.value for agent in options.agents],
                "sources": list(self.sources),
                "legs": list(self.legs),
                "offline": options.offline,
            },
            "pins": dict(self.pins),
            "sessions": [
                {
                    "source": session_set.source,
                    "agent": session_set.agent.value,
                    "version": version,
                    "root": str(session_set.root),
                    "sessions": len(session_set.sessions),
                    "files": len(session_set.files),
                    "description": session_set.description,
                }
                for session_set, version in zip(
                    self.session_sets, self.session_versions, strict=True
                )
            ],
            "summary": {
                "pass": self.count(Status.PASS),
                "drift": self.count(Status.DRIFT),
                "not_run": self.count(Status.NOT_RUN),
                "exit_code": self.exit_code,
            },
            "results": [result.to_json() for result in self.results],
        }

    def to_json_text(self) -> str:
        """:meth:`to_json`, serialized."""
        return json.dumps(self.to_json(), indent=2) + "\n"

    def to_markdown(self) -> str:
        """The Markdown report a person reads."""
        return render_markdown(self)


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _title(result: Result) -> str:
    version = f" {result.version}" if result.version else ""
    source = f" ({result.source} sessions)" if result.source else ""
    return f"{result.point.value}{version}: {result.check}{source}"


def _detail(result: Result) -> list[str]:
    lines = [f"- {line}" for line in result.evidence]
    if result.fix_here:
        lines.append("")
        lines.append("Fix here:")
        lines.append("")
        for fix in result.fix_here:
            where = f", `{fix.where}`" if fix.where else ""
            change = f": {fix.change}" if fix.change else ""
            lines.append(f"- `{fix.file}`{where}{change}")
    return lines


def _summary_table(results: Sequence[Result]) -> list[str]:
    lines = [
        "| Point | Version tested | Pass | Drift | Not run |",
        "| --- | --- | --- | --- | --- |",
    ]
    for point in Point:
        rows = [result for result in results if result.point is point]
        if not rows:
            continue
        versions = sorted({result.version for result in rows if result.version})
        counts = [
            sum(1 for result in rows if result.status is status)
            for status in (Status.PASS, Status.DRIFT, Status.NOT_RUN)
        ]
        lines.append(
            f"| {point.value} | {', '.join(versions) or 'unknown'} | "
            + " | ".join(str(count) for count in counts)
            + " |"
        )
    return lines


def _sessions_table(report: Report) -> list[str]:
    lines = [
        "| Source | Agent | CLI version | Sessions |",
        "| --- | --- | --- | --- |",
    ]
    lines.extend(
        f"| {session_set.source} | {session_set.agent.value} | {version or 'unknown'} | "
        f"{_cell(session_set.description)} |"
        for session_set, version in zip(report.session_sets, report.session_versions, strict=True)
    )
    return lines


def _verdict(report: Report) -> str:
    drift = report.count(Status.DRIFT)
    not_run = report.count(Status.NOT_RUN)
    if drift:
        return f"Result: drift. {drift} row(s) to fix, listed first below (exit {EXIT_DRIFT})."
    if not_run:
        return (
            f"Result: no drift found, and {not_run} row(s) could not run, so the chain was not "
            f"checked in full (exit {EXIT_NOT_RUN})."
        )
    if not report.results:
        return f"Result: nothing was checked, so nothing is known (exit {EXIT_NOT_RUN})."
    return f"Result: the chain holds at every point checked (exit {EXIT_PASS})."


def render_markdown(report: Report) -> str:
    """The Markdown report: verdict, summary, work list, what could not run, what passed."""
    options = report.options
    pins = ", ".join(
        f"{_PIN_TITLES.get(key, key)} {version}" for key, version in report.pins.items()
    )
    lines = [
        "# Conformance report",
        "",
        _verdict(report),
        "",
        f"Generated {report.generated_at}. Verified pins: {pins or 'none read'}.",
        "",
        f"Selected: agents {', '.join(agent.value for agent in options.agents) or 'none'}; "
        f"sources {', '.join(report.sources) or 'none'}; "
        f"legs {', '.join(report.legs) or 'none'}" + ("; offline." if options.offline else "."),
        "",
        *_summary_table(report.results),
        "",
    ]
    if report.session_sets:
        lines += ["## Sessions", "", *_sessions_table(report), ""]
    drift = [result for result in report.results if result.status is Status.DRIFT]
    if drift:
        lines += [f"## Drift: {len(drift)} to fix", ""]
        for number, result in enumerate(drift, start=1):
            lines += [f"### {number}. {_title(result)}", "", *_detail(result), ""]
    not_run = [result for result in report.results if result.status is Status.NOT_RUN]
    if not_run:
        lines += [f"## Not run: {len(not_run)}", ""]
        for result in not_run:
            lines += [f"### {_title(result)}", "", *_detail(result), ""]
    passed = [result for result in report.results if result.status is Status.PASS]
    if passed:
        lines += [
            f"## Passed: {len(passed)}",
            "",
            "| Point | Version | Check | Sessions | Evidence |",
            "| --- | --- | --- | --- | --- |",
        ]
        lines.extend(
            f"| {result.point.value} | {result.version or 'unknown'} | {result.check} | "
            f"{result.source or ''} | {_cell('; '.join(result.evidence))} |"
            for result in passed
        )
        lines.append("")
    return "\n".join(lines)


__all__ = [
    "EXIT_DRIFT",
    "EXIT_NOT_RUN",
    "EXIT_PASS",
    "EXIT_USAGE",
    "REPORT_SCHEMA",
    "Report",
    "render_markdown",
]
