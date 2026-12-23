# SPDX-License-Identifier: Apache-2.0

"""Shared helpers for the conformance tool's tests: the fixtures, copies of them, and options."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import zstandard

from atif_conformance.model import Options
from atif_conformance.registry import leg_names, source_names
from atif_converter.domain.agents import AgentSource

#: Repository root: ``conformance/tests/`` is two levels below it.
REPO_ROOT = Path(__file__).resolve().parents[2]
CLAUDE_FIXTURES = REPO_ROOT / "conformance" / "fixtures" / "claude-code" / "projects"
CODEX_FIXTURES = REPO_ROOT / "conformance" / "fixtures" / "codex" / "sessions"

#: The fixture session each agent's helper below reads and rewrites.
CLAUDE_SESSION = "-home-dev-example/00000000-0000-7000-8000-000000000001.jsonl"
CODEX_ROLLOUT = "2026/01/01/rollout-2026-01-01T00-00-01-00000000-0000-7000-8000-000000000003.jsonl"
#: The Codex fixture rollout stored the way Codex stores a cold one: zstd-compressed.
CODEX_COMPRESSED_ROLLOUT = (
    "2026/01/03/rollout-2026-01-03T00-00-01-00000000-0000-7000-8000-000000000005.jsonl.zst"
)
#: Every Codex fixture rollout, in either form.
CODEX_ROLLOUT_GLOB = "rollout-*.jsonl*"
_COMPRESSED_SUFFIX = ".jsonl.zst"


def codex_frame(data: bytes) -> bytes:
    """``data`` as Codex stores a compressed rollout: one zstd frame, level 3, size pledged."""
    return zstandard.ZstdCompressor(level=3, write_content_size=True).compress(data)


def read_session_text(path: Path) -> str:
    """A session file's text, decoded first when it is a compressed rollout."""
    data = path.read_bytes()
    if path.name.endswith(_COMPRESSED_SUFFIX):
        data = zstandard.ZstdDecompressor().decompressobj().decompress(data)
    return data.decode("utf-8")


def read_records(path: Path) -> list[dict[str, Any]]:
    """Every record of a JSONL file, plain or a compressed rollout.

    Lines end at a newline only: a JSON string may hold U+2028 unescaped, which
    ``str.splitlines`` would cut a record at.
    """
    return [json.loads(line) for line in read_session_text(path).split("\n") if line]


def write_records(path: Path, records: list[dict[str, Any]]) -> Path:
    """Write ``records`` as a JSONL file (a compressed one under ``.jsonl.zst``), creating its directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(record) + "\n" for record in records).encode("utf-8")
    path.write_bytes(codex_frame(data) if path.name.endswith(_COMPRESSED_SUFFIX) else data)
    return path


def claude_fixture_records() -> list[dict[str, Any]]:
    """The records of the first Claude Code fixture session."""
    return read_records(CLAUDE_FIXTURES / CLAUDE_SESSION)


def codex_fixture_records() -> list[dict[str, Any]]:
    """The records of the first Codex fixture rollout."""
    return read_records(CODEX_FIXTURES / CODEX_ROLLOUT)


def write_codex_rollout(sessions_root: Path, records: list[dict[str, Any]] | None = None) -> Path:
    """Write a rollout into Codex's ``<YYYY>/<MM>/<DD>/`` layout and return its path."""
    payload = codex_fixture_records() if records is None else records
    return write_records(sessions_root / CODEX_ROLLOUT, payload)


def copy_claude_fixtures(destination: Path) -> Path:
    """A writable copy of the Claude Code fixture root."""
    shutil.copytree(CLAUDE_FIXTURES, destination)
    return destination


def copy_codex_fixtures(destination: Path) -> Path:
    """A writable copy of the Codex fixture root."""
    shutil.copytree(CODEX_FIXTURES, destination)
    return destination


def append_record(session: Path, record: dict[str, Any]) -> None:
    """Add one record to the end of a session file."""
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def make_options(workdir: Path, **overrides: Any) -> Options:
    """Options for a run over the real repository, everything selected unless overridden."""
    values: dict[str, Any] = {
        "repo_root": REPO_ROOT,
        "workdir": workdir,
        "agents": tuple(AgentSource),
        "sources": source_names(),
        "legs": leg_names(),
    }
    values.update(overrides)
    return Options(**values)
