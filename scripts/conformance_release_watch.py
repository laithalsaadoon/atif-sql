#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Report upstream releases the converter has not been verified against yet.

    scripts/conformance_release_watch.py check [--json-out FILE] [--markdown-out FILE]
    scripts/conformance_release_watch.py issues --report FILE --repository OWNER/NAME

The converter reads files three upstreams define: Claude Code session files, Codex rollouts,
and harbor's ATIF models. `.github/conformance-pins.json` records, for each, the release the
converter was last verified against. `check` compares those pins with what is published:

- Claude Code: the npm registry document of `@anthropic-ai/claude-code`, following one
  dist-tag, with notes from the `CHANGELOG.md` of `anthropics/claude-code` (one section per
  version).
- Codex and harbor: the GitHub releases of their repositories (drafts and prereleases
  skipped), with notes from each release body.

Every note line of a release newer than its pin is matched against the terms in
`.github/conformance-terms.json`, and the lines that mention the transcript or rollout format
are listed. A match is a prompt to read the line; a release can change the format without
saying so, which is why Codex gets a second check on structure: the Rust enums that define
the rollout wire format are fetched at the newest tag, their serde wire names are derived,
and each must be a key of the matching section of `conformance/known_shapes.json`. Claude Code
publishes no source for its session files, so its side reads release notes only.

This is the trigger half of conformance. Whether atif-sql still processes what a release
writes is answered by running sessions from that release through the chain, which is
`mise run conformance` (the tool under `conformance/`); this script says which releases to
run it for.

Exit codes of `check`, highest wins:

    0  no pin is behind and the Codex enums match known_shapes.json
    1  a fetch or a parse failed, so the report is incomplete (an enum that moved or no
       longer parses counts: it is a finding, never a silent pass)
    2  usage error
    3  releases newer than a pin are pending review, nothing else
    4  a Codex enum carries a wire name known_shapes.json does not list

`check` prints a Markdown report and can write the same report as JSON. `issues` reads that
JSON and keeps one open GitHub issue per upstream with pending releases: it opens the issue,
rewrites it when the upstream state changes, and closes it once the pin has caught up. The
issue's first line carries a digest of the upstream state it was rendered from, and that
digest alone decides a rewrite, so a ticked checklist box or an edit to the text is left
alone until upstream moves. An issue closed by hand stays closed while the state it was
written for still holds, and a new one opens when the state changes. Text
from upstream notes is only ever placed inside fenced code blocks, so an author handle or a
pull request number in a note cannot notify anyone or link back into another repository.

stdlib only, matching the other gate helpers: it runs on a runner that has no venv. Fetching
is injected, so every parser and the whole check run offline under
`packages/atif-cli/tests/test_conformance_release_watch.py`.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence
    from http.client import HTTPMessage
    from typing import IO

#: One decoded JSON value, as in scripts/vex_to_osv_config.py.
type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None
#: Fetch one https URL and return its body, or raise :class:`FetchError`.
type Fetch = Callable[[str], bytes]
#: Call the GitHub REST API: method, path below the API root, JSON payload or None.
type Api = Callable[[str, str, JsonValue], JsonValue]

ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_PINS: Final = ROOT / ".github" / "conformance-pins.json"
DEFAULT_TERMS: Final = ROOT / ".github" / "conformance-terms.json"
DEFAULT_KNOWN_SHAPES: Final = ROOT / "conformance" / "known_shapes.json"

EXIT_CURRENT: Final = 0
EXIT_BROKEN: Final = 1
EXIT_PENDING: Final = 3
EXIT_UNKNOWN_SHAPES: Final = 4

#: The hosts `http_fetch` may reach. A pin or a term file cannot point the run anywhere else.
ALLOWED_HOSTS: Final = frozenset(
    {"registry.npmjs.org", "api.github.com", "raw.githubusercontent.com"}
)
#: The one host that is ever sent the token.
API_HOST: Final = "api.github.com"
GITHUB_API: Final = f"https://{API_HOST}"
USER_AGENT: Final = "atif-sql-conformance-release-watch"
HTTP_NOT_FOUND: Final = 404
#: Statuses worth a second attempt: rate limiting and upstream server errors.
RETRYABLE_STATUSES: Final = frozenset({429, 500, 502, 503, 504})
FETCH_ATTEMPTS: Final = 3

#: Releases per page and pages read before giving up on finding the pinned tag. Codex cuts
#: dozens of alpha releases between two stable ones, so the pin can sit several pages deep.
#: The page is small because a release entry lists every asset: a Codex release carries about
#: 200 of them, which makes 100 releases a 33 MB answer that GitHub often cuts off or answers
#: with a 504. Twenty is 8 MB, and the page budget keeps the same 1,000 releases in reach.
RELEASES_PER_PAGE: Final = 20
MAX_RELEASE_PAGES: Final = 50

#: Issues per page when looking for the watch's own; an issue entry is small.
ISSUES_PER_PAGE: Final = 100
MAX_ISSUE_PAGES: Final = 10

#: GitHub refuses an issue body over 65,536 characters; the renderer stays under this.
ISSUE_BODY_LIMIT: Final = 60_000
#: Flagged lines shown per release, tried in order until the issue body fits.
FLAGGED_LINE_CAPS: Final = (40, 15, 5, 0)
NOTE_LINE_WIDTH: Final = 400
#: The first line of every issue the watch writes. ``state`` is :func:`issue_state` of the
#: upstream state the issue was rendered from.
ISSUE_MARKER: Final = "<!-- conformance-release-watch upstream={key} state={state} -->"
_ISSUE_MARKER: Final = re.compile(
    r"<!-- conformance-release-watch upstream=([A-Za-z0-9_.-]+)(?: state=([0-9a-f]+))? -->"
)
#: Hex characters of the SHA-256 kept in the marker: 64 bits, far past any chance collision
#: among the handful of states one upstream goes through.
ISSUE_STATE_LENGTH: Final = 16
ISSUE_CREATOR: Final = "github-actions[bot]"

_VERSION: Final = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
_REPOSITORY: Final = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_NPM_PACKAGE: Final = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
_SAFE_PATH: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
_SAFE_NAME: Final = re.compile(r"[A-Za-z0-9_.-]*")
_IDENTIFIER: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CHANGELOG_HEADING: Final = re.compile(r"##\s+\[?v?(\d+\.\d+\.\d+)\]?(?:\s.*)?")
_BULLET: Final = re.compile(r"^[-*+]\s+")
_BACKTICKS: Final = re.compile(r"`+")
_RAW_STRING_OPEN: Final = re.compile(r'r(#*)"')
#: The longest char literal, `'\u{10FFFF}'`, closes 11 characters after it opens.
_CHAR_LITERAL_SPAN: Final = 11


class WatchError(Exception):
    """The watch could not finish one of its checks."""


class ConfigError(WatchError):
    """A data file in this repository is missing, unparsable or malformed."""


class FetchError(WatchError):
    """An upstream URL could not be read. ``status`` is the HTTP status when there was one."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class UpstreamFormatError(WatchError):
    """An upstream document no longer has the shape this script reads."""


class RustParseError(UpstreamFormatError):
    """A Rust enum is absent, ambiguous, or written in a form this reader does not cover."""


# ---------------------------------------------------------------------------
# Decoded-JSON access. Every upstream document and data file goes through these, so a
# changed shape is a named error and never a KeyError or a silent default.
# ---------------------------------------------------------------------------


def _decode(raw: bytes | str, where: str) -> JsonValue:
    try:
        value: JsonValue = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        msg = f"{where} is not JSON: {error}"
        raise UpstreamFormatError(msg) from error
    return value


def _obj(value: JsonValue, where: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        msg = f"{where} is not a JSON object"
        raise UpstreamFormatError(msg)
    return value


def _items(value: JsonValue, where: str) -> list[JsonValue]:
    if not isinstance(value, list):
        msg = f"{where} is not a JSON array"
        raise UpstreamFormatError(msg)
    return value


def _text(value: JsonValue, where: str) -> str:
    if not isinstance(value, str):
        msg = f"{where} is not a string"
        raise UpstreamFormatError(msg)
    return value


def _field(document: Mapping[str, JsonValue], key: str, where: str) -> JsonValue:
    if key not in document:
        msg = f"{where} has no {key!r}"
        raise UpstreamFormatError(msg)
    return document[key]


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------


def parse_version(text: str) -> tuple[int, int, int] | None:
    """``X.Y.Z`` as a comparable tuple; None for anything else, a prerelease included."""
    match = _VERSION.fullmatch(text)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _version_of(text: str, where: str) -> tuple[int, int, int]:
    version = parse_version(text)
    if version is None:
        msg = f"{where} is {text!r}, not an X.Y.Z version"
        raise UpstreamFormatError(msg)
    return version


# ---------------------------------------------------------------------------
# The data files: pins, terms, known shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WireEnum:
    """One Rust enum whose serde wire names must all be keys of a known_shapes.json section."""

    path: str
    enum: str
    tag: str
    section: tuple[str, ...]


@dataclass(frozen=True)
class Pin:
    """One upstream: where its releases and notes live, and the release last verified."""

    key: str
    title: str
    kind: str
    version: str
    verified_on: str
    checklist: tuple[str, ...]
    package: str = ""
    dist_tag: str = ""
    changelog_repository: str = ""
    changelog_ref: str = ""
    changelog_path: str = ""
    repository: str = ""
    tag_prefix: str = ""
    tag: str = ""
    wire_enums: tuple[WireEnum, ...] = ()


def _checked(pattern: re.Pattern[str], value: JsonValue, where: str) -> str:
    text = _text(value, where)
    if pattern.fullmatch(text) is None or ".." in text:
        msg = f"{where} is {text!r}, which is not a name this script will put in a URL"
        raise ConfigError(msg)
    return text


def _wire_enum(value: JsonValue, where: str) -> WireEnum:
    entry = _obj(value, where)
    section = tuple(
        _checked(_IDENTIFIER, part, f"{where}.known_shapes[]")
        for part in _items(_field(entry, "known_shapes", where), f"{where}.known_shapes")
    )
    if not section:
        msg = f"{where}.known_shapes names no section"
        raise ConfigError(msg)
    return WireEnum(
        path=_checked(_SAFE_PATH, _field(entry, "path", where), f"{where}.path"),
        enum=_checked(_IDENTIFIER, _field(entry, "enum", where), f"{where}.enum"),
        tag=_checked(_IDENTIFIER, _field(entry, "tag", where), f"{where}.tag"),
        section=section,
    )


def _pin(key: str, value: JsonValue) -> Pin:
    where = f"upstreams.{key}"
    entry = _obj(value, where)
    kind = _text(_field(entry, "kind", where), f"{where}.kind")
    if kind not in {"npm", "github-releases"}:
        msg = f"{where}.kind is {kind!r}; this script reads 'npm' and 'github-releases'"
        raise ConfigError(msg)
    version = _text(_field(entry, "version", where), f"{where}.version")
    if parse_version(version) is None:
        msg = f"{where}.version is {version!r}, not an X.Y.Z version"
        raise ConfigError(msg)
    pin = Pin(
        key=key,
        title=_text(_field(entry, "title", where), f"{where}.title"),
        kind=kind,
        version=version,
        verified_on=_checked(_DATE, _field(entry, "verified_on", where), f"{where}.verified_on"),
        checklist=tuple(
            _text(item, f"{where}.checklist[]")
            for item in _items(_field(entry, "checklist", where), f"{where}.checklist")
        ),
    )
    if kind == "npm":
        log = _obj(_field(entry, "changelog", where), f"{where}.changelog")
        return replace(
            pin,
            package=_checked(_NPM_PACKAGE, _field(entry, "package", where), f"{where}.package"),
            dist_tag=_checked(_IDENTIFIER, _field(entry, "dist_tag", where), f"{where}.dist_tag"),
            changelog_repository=_checked(
                _REPOSITORY, _field(log, "repository", where), f"{where}.changelog.repository"
            ),
            changelog_ref=_checked(_SAFE_PATH, _field(log, "ref", where), f"{where}.changelog.ref"),
            changelog_path=_checked(
                _SAFE_PATH, _field(log, "path", where), f"{where}.changelog.path"
            ),
        )
    prefix = _checked(_SAFE_NAME, _field(entry, "tag_prefix", where), f"{where}.tag_prefix")
    tag = _text(_field(entry, "tag", where), f"{where}.tag")
    if tag != prefix + version:
        msg = f"{where}.tag is {tag!r}, but tag_prefix plus version is {prefix + version!r}"
        raise ConfigError(msg)
    enums = _items(entry.get("wire_enums", []), f"{where}.wire_enums")
    return replace(
        pin,
        repository=_checked(_REPOSITORY, _field(entry, "repository", where), f"{where}.repository"),
        tag_prefix=prefix,
        tag=tag,
        wire_enums=tuple(
            _wire_enum(item, f"{where}.wire_enums[{index}]") for index, item in enumerate(enums)
        ),
    )


def _read_json(path: Path) -> JsonValue:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        msg = f"cannot read {path}: {error}"
        raise ConfigError(msg) from error
    try:
        return _decode(raw, str(path))
    except UpstreamFormatError as error:
        raise ConfigError(str(error)) from error


def load_pins(path: Path) -> list[Pin]:
    """The upstreams in ``conformance-pins.json``, in file order."""
    try:
        document = _obj(_read_json(path), str(path))
        upstreams = _obj(_field(document, "upstreams", str(path)), "upstreams")
        pins = [_pin(key, value) for key, value in upstreams.items()]
    except UpstreamFormatError as error:
        raise ConfigError(str(error)) from error
    if not pins:
        msg = f"{path} lists no upstream"
        raise ConfigError(msg)
    return pins


@dataclass(frozen=True)
class Terms:
    """The compiled term list: which note lines mention the transcript or rollout format."""

    patterns: tuple[tuple[str, re.Pattern[str]], ...]

    def matches(self, line: str) -> list[str]:
        """The terms ``line`` mentions, in list order."""
        return [term for term, pattern in self.patterns if pattern.search(line)]


def term_pattern(term: str) -> re.Pattern[str]:
    """Match ``term`` at the start of a word, in any case, with any separator between its words.

    ``persist`` matches "persisted" and "Persist", and ``token count`` matches "token_count";
    ``cache`` does not match "memcache", because the term must start the word.
    """
    words = [re.escape(word) for word in re.split(r"[\s_-]+", term.strip()) if word]
    if not words:
        msg = "a term is empty"
        raise ConfigError(msg)
    return re.compile(r"(?<![A-Za-z0-9])" + r"[\s_-]+".join(words), re.IGNORECASE)


def compile_terms(terms: Sequence[str]) -> Terms:
    """Compile a term list, dropping repeats and keeping first-seen order."""
    unique = list(dict.fromkeys(term.strip() for term in terms))
    return Terms(tuple((term, term_pattern(term)) for term in unique))


def load_terms(path: Path) -> dict[str, Terms]:
    """The compiled terms of each upstream named in ``conformance-terms.json``.

    The file holds named term groups and, per upstream, the groups that apply to it, so the
    transcript vocabulary is written once and harbor's notes are read against harbor's own.
    """
    try:
        document = _obj(_read_json(path), str(path))
        groups = {
            name: [_text(item, f"terms.{name}[]") for item in _items(value, f"terms.{name}")]
            for name, value in _obj(_field(document, "terms", str(path)), "terms").items()
        }
        upstreams = {
            key: [_text(item, f"upstreams.{key}[]") for item in _items(value, f"upstreams.{key}")]
            for key, value in _obj(_field(document, "upstreams", str(path)), "upstreams").items()
        }
    except UpstreamFormatError as error:
        raise ConfigError(str(error)) from error
    compiled: dict[str, Terms] = {}
    for key, names in upstreams.items():
        missing = [name for name in names if name not in groups]
        terms = [term for name in names if name in groups for term in groups[name]]
        if missing or not terms:
            msg = f"{path}: upstream {key!r} names no terms" + (
                f" (unknown group {missing[0]!r})" if missing else ""
            )
            raise ConfigError(msg)
        compiled[key] = compile_terms(terms)
    return compiled


def known_names(known_shapes: JsonValue, section: Sequence[str]) -> dict[str, str]:
    """The name-to-disposition map at ``section`` of known_shapes.json."""
    where = ".".join(section)
    value = known_shapes
    try:
        for part in section:
            value = _field(_obj(value, "known_shapes.json"), part, "known_shapes.json")
        names = {
            name: _text(disposition, f"{where}.{name}")
            for name, disposition in _obj(value, where).items()
        }
    except UpstreamFormatError as error:
        msg = f"known_shapes.json section {where}: {error}"
        raise ConfigError(msg) from error
    if not names:
        msg = f"known_shapes.json section {where} is empty"
        raise ConfigError(msg)
    return names


# ---------------------------------------------------------------------------
# Rust enums: the serde wire names of the variants
#
# A reader for the subset of Rust an enum declaration uses, not a Rust parser. It finds
# `enum <Name>`, the `#[serde(...)]` attributes on it and on each variant, and derives the
# name serde writes for each variant. Anything outside that subset raises, because a guess
# here would turn a changed wire format into a clean report.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Variant:
    """One enum variant and what serde does with it."""

    name: str
    wire_name: str
    #: Extra names accepted on read (`alias`, or a `deserialize` rename), never written.
    aliases: tuple[str, ...] = ()
    #: `#[serde(other)]`: the catch-all for unknown tags, which has no wire name of its own.
    catch_all: bool = False
    #: False for `skip` and `skip_serializing`: the variant is never written.
    written: bool = True


@dataclass(frozen=True)
class EnumShape:
    """A parsed enum: how it is tagged and what each variant is called on the wire."""

    name: str
    tag: str | None
    untagged: bool
    variants: tuple[Variant, ...]

    def wire_names(self) -> dict[str, str]:
        """Wire name to variant name, for every variant serde can write."""
        return {
            variant.wire_name: variant.name
            for variant in self.variants
            if variant.written and not variant.catch_all
        }

    def aliases(self) -> dict[str, str]:
        """Read-only name to variant name."""
        return {alias: variant.name for variant in self.variants for alias in variant.aliases}


def _is_identifier_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _string_end(source: str, start: int) -> int:
    index = start + 1
    while index < len(source):
        if source[index] == "\\":
            index += 2
        elif source[index] == '"':
            return index + 1
        else:
            index += 1
    msg = "unterminated string literal"
    raise RustParseError(msg)


def _raw_string_end(source: str, start: int) -> int | None:
    # `r"..."`, `r#"..."#` and their `br` forms; an identifier that merely ends in `r` is not one.
    before = source[max(0, start - 2) : start]
    if before[-1:] == "b":
        before = before[:-1]
    raw = _RAW_STRING_OPEN.match(source, start)
    if raw is None or (before and _is_identifier_char(before[-1])):
        return None
    closing = source.find('"' + raw.group(1), raw.end())
    if closing < 0:
        msg = "unterminated raw string literal"
        raise RustParseError(msg)
    return closing + 1 + len(raw.group(1))


def _char_end(source: str, start: int) -> int | None:
    # A char literal closes within a few characters; a lifetime (`'a`) never closes.
    if source.startswith("\\", start + 1):
        closing = source.find("'", start + 3)
        return closing + 1 if 0 <= closing <= start + _CHAR_LITERAL_SPAN else None
    return start + 3 if source.startswith("'", start + 2) else None


def _literal_end(source: str, start: int) -> int | None:
    """The index after the string or char literal starting at ``start``, or None if none does."""
    char = source[start]
    if char == '"':
        return _string_end(source, start)
    if char == "r":
        return _raw_string_end(source, start)
    if char == "'":
        return _char_end(source, start)
    return None


def _skeleton(source: str) -> tuple[str, str]:
    """Two same-length copies of ``source``: comments blanked, and literals blanked as well.

    Offsets are shared, so structure is found in the second copy, where no brace, bracket or
    keyword can hide in a comment or a string, and attribute text is read from the first.
    """
    code: list[str] = []
    bare: list[str] = []
    index = 0
    while index < len(source):
        if source.startswith("//", index):
            end = source.find("\n", index)
            end = len(source) if end < 0 else end
            blank = " " * (end - index)
            code.append(blank)
            bare.append(blank)
            index = end
            continue
        if source.startswith("/*", index):
            end = _block_comment_end(source, index)
            blank = re.sub(r"[^\n]", " ", source[index:end])
            code.append(blank)
            bare.append(blank)
            index = end
            continue
        end_of_literal = _literal_end(source, index)
        if end_of_literal is not None:
            literal = source[index:end_of_literal]
            code.append(literal)
            bare.append(literal[0] + re.sub(r"[^\n]", " ", literal[1:-1]) + literal[-1])
            index = end_of_literal
            continue
        code.append(source[index])
        bare.append(source[index])
        index += 1
    return "".join(code), "".join(bare)


def _block_comment_end(source: str, start: int) -> int:
    depth = 0
    index = start
    while index < len(source):
        if source.startswith("/*", index):
            depth += 1
            index += 2
        elif source.startswith("*/", index):
            depth -= 1
            index += 2
            if depth == 0:
                return index
        else:
            index += 1
    msg = "unterminated block comment"
    raise RustParseError(msg)


_OPENERS: Final = {"(": ")", "[": "]", "{": "}"}


def _group_end(bare: str, start: int) -> int:
    """The index after the bracket group opening at ``start`` of a literal-free text."""
    stack: list[str] = []
    for index in range(start, len(bare)):
        char = bare[index]
        if char in _OPENERS:
            stack.append(_OPENERS[char])
        elif char in ")]}":
            if not stack or stack.pop() != char:
                break
            if not stack:
                return index + 1
    msg = "unbalanced brackets"
    raise RustParseError(msg)


def _skip_space(text: str, index: int, end: int) -> int:
    while index < end and text[index].isspace():
        index += 1
    return index


def _attributes_before(code: str, bare: str, position: int) -> list[str]:
    """The text inside each `#[...]` that directly precedes ``position``, in source order."""
    attributes: list[str] = []
    end = len(bare[:position].rstrip())
    while end > 0 and bare[end - 1] == "]":
        depth = 0
        start = end - 1
        while start >= 0:
            if bare[start] == "]":
                depth += 1
            elif bare[start] == "[":
                depth -= 1
                if depth == 0:
                    break
            start -= 1
        if start < 1 or bare[start - 1] != "#":
            break
        attributes.append(code[start + 1 : end - 1])
        end = len(bare[: start - 1].rstrip())
    attributes.reverse()
    return attributes


def _split_top_level(text: str) -> list[str]:
    """Split an attribute's arguments on the commas outside brackets and strings."""
    _, bare = _skeleton(text)
    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(bare):
        if char in _OPENERS:
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


_SERDE: Final = re.compile(r"\s*serde\s*\((.*)\)\s*", re.DOTALL)
_KEY_VALUE: Final = re.compile(r'([a-z_]+)\s*=\s*"([^"\\]*)"')
_KEY_GROUP: Final = re.compile(r"([a-z_]+)\s*\((.*)\)", re.DOTALL)


def _serde_arguments(attributes: Sequence[str]) -> list[tuple[str, str, str]]:
    """Every serde argument as ``(key, value, side)``.

    ``side`` is "" for `key` and `key = "value"`, and "serialize" or "deserialize" for the
    split form `key(serialize = "a", deserialize = "b")`.
    """
    arguments: list[tuple[str, str, str]] = []
    for attribute in attributes:
        if attribute.lstrip().startswith("cfg_attr") and "serde" in attribute:
            msg = f"a conditional serde attribute is not read: #[{attribute.strip()}]"
            raise RustParseError(msg)
        match = _SERDE.fullmatch(attribute)
        if match is None:
            continue
        for part in _split_top_level(match.group(1)):
            if _IDENTIFIER.fullmatch(part):
                arguments.append((part, "", ""))
                continue
            pair = _KEY_VALUE.fullmatch(part)
            if pair is not None:
                arguments.append((pair.group(1), pair.group(2), ""))
                continue
            group = _KEY_GROUP.fullmatch(part)
            sides = [] if group is None else _split_top_level(group.group(2))
            pairs = [_KEY_VALUE.fullmatch(side) for side in sides]
            if group is None or not pairs or any(pair is None for pair in pairs):
                msg = f"a serde argument is not read: {part!r}"
                raise RustParseError(msg)
            arguments.extend(
                (group.group(1), pair.group(2), pair.group(1)) for pair in pairs if pair is not None
            )
    return arguments


def _snake_case(name: str) -> str:
    # serde's rule: an underscore before every uppercase letter but the first, then lowercase.
    return "".join(
        ("_" if index and char.isupper() else "") + char.lower() for index, char in enumerate(name)
    )


_RENAME_RULES: Final[dict[str, Callable[[str], str]]] = {
    "PascalCase": lambda name: name,
    "lowercase": lambda name: name.lower(),
    "UPPERCASE": lambda name: name.upper(),
    "camelCase": lambda name: name[:1].lower() + name[1:],
    "snake_case": _snake_case,
    "SCREAMING_SNAKE_CASE": lambda name: _snake_case(name).upper(),
    "kebab-case": lambda name: _snake_case(name).replace("_", "-"),
    "SCREAMING-KEBAB-CASE": lambda name: _snake_case(name).replace("_", "-").upper(),
}


def _variant(name: str, attributes: Sequence[str], rename_all: str | None) -> Variant:
    wire_name: str | None = None
    aliases: list[str] = []
    catch_all = False
    written = True
    for key, value, side in _serde_arguments(attributes):
        if key == "rename" and side != "deserialize":
            wire_name = value
        elif key in {"rename", "alias"}:
            aliases.append(value)
        elif key == "other":
            catch_all = True
        elif key in {"skip", "skip_serializing"}:
            written = False
        elif key == "untagged":
            msg = f"variant {name} is untagged, so it has no wire name to compare"
            raise RustParseError(msg)
    if wire_name is None:
        wire_name = name if rename_all is None else _RENAME_RULES[rename_all](name)
    return Variant(
        name=name,
        wire_name=wire_name,
        aliases=tuple(alias for alias in aliases if alias != wire_name),
        catch_all=catch_all,
        written=written,
    )


def _variant_declarations(
    code: str, bare: str, start: int, end: int
) -> Iterator[tuple[str, list[str]]]:
    """Each variant between ``start`` and ``end`` as its name and its attribute texts."""
    index = _skip_space(bare, start, end)
    while index < end:
        attributes: list[str] = []
        while bare.startswith("#[", index):
            after = _group_end(bare, index + 1)
            attributes.append(code[index + 2 : after - 1])
            index = _skip_space(bare, after, end)
        name = _IDENTIFIER.match(bare, index, end)
        if name is None:
            msg = f"expected a variant name, found {bare[index : index + 20]!r}"
            raise RustParseError(msg)
        index = _skip_space(bare, name.end(), end)
        if index < end and bare[index] in "({":
            index = _skip_space(bare, _group_end(bare, index), end)
        if index < end and bare[index] == "=":
            comma = bare.find(",", index, end)
            index = end if comma < 0 else comma
        if index < end:
            if bare[index] != ",":
                msg = f"expected a comma after variant {name.group()}"
                raise RustParseError(msg)
            index = _skip_space(bare, index + 1, end)
        yield name.group(), attributes


def parse_rust_enum(source: str, name: str) -> EnumShape:
    """Read ``enum <name>`` out of Rust source: its serde tagging and each variant's wire name."""
    code, bare = _skeleton(source)
    found = list(re.finditer(rf"\benum\s+{re.escape(name)}\b", bare))
    if len(found) != 1:
        msg = f"expected one `enum {name}`, found {len(found)}"
        raise RustParseError(msg)
    keyword = found[0]
    opening = bare.find("{", keyword.end())
    if opening < 0 or ";" in bare[keyword.end() : opening]:
        msg = f"`enum {name}` has no body"
        raise RustParseError(msg)
    closing = _group_end(bare, opening)
    visibility = re.search(r"pub(?:\s*\([^)]*\))?\s*$", bare[: keyword.start()])
    header_start = keyword.start() if visibility is None else visibility.start()

    tag: str | None = None
    untagged = False
    rename_all: str | None = None
    for key, value, side in _serde_arguments(_attributes_before(code, bare, header_start)):
        if key == "tag":
            tag = value
        elif key == "untagged":
            untagged = True
        elif key == "rename_all" and side != "deserialize":
            rename_all = value
    if rename_all is not None and rename_all not in _RENAME_RULES:
        msg = f"`enum {name}` uses rename_all = {rename_all!r}, which this reader does not cover"
        raise RustParseError(msg)

    variants = tuple(
        _variant(variant, attributes, rename_all)
        for variant, attributes in _variant_declarations(code, bare, opening + 1, closing - 1)
    )
    if not variants:
        msg = f"`enum {name}` has no variants"
        raise RustParseError(msg)
    return EnumShape(name=name, tag=tag, untagged=untagged, variants=variants)


@dataclass(frozen=True)
class EnumDiff:
    """One watched enum at one tag, compared with its known_shapes.json section."""

    enum: str
    path: str
    ref: str
    section: str
    wire_names: int = 0
    #: Wire names the enum can write that the section does not list, with their variants.
    unknown: tuple[tuple[str, str], ...] = ()
    #: Section names the enum no longer writes or accepts. Informational: old files carry them.
    removed: tuple[str, ...] = ()
    #: Names the enum accepts on read that the section does not list. Informational.
    unlisted_aliases: tuple[str, ...] = ()
    #: Why the enum could not be compared at all: it moved, or it no longer parses.
    problem: str = ""


def diff_enum(shape: EnumShape, known: Mapping[str, str], *, enum: WireEnum, ref: str) -> EnumDiff:
    """Compare a parsed enum with the names known_shapes.json lists for it."""
    section = ".".join(enum.section)
    if shape.untagged or shape.tag != enum.tag:
        found = (
            "untagged" if shape.untagged or shape.tag is None else f"tagged by {_span(shape.tag)}"
        )
        return EnumDiff(
            enum=enum.enum,
            path=enum.path,
            ref=ref,
            section=section,
            problem=f"`enum {enum.enum}` is {found}; the converter reads the tag `{enum.tag}`",
        )
    written = shape.wire_names()
    aliases = shape.aliases()
    # A catch-all variant is never written under its own name, yet the name is the enum's:
    # a section that lists it (`other`) is not listing something upstream removed.
    readable = {*aliases, *(variant.wire_name for variant in shape.variants if variant.catch_all)}
    return EnumDiff(
        enum=enum.enum,
        path=enum.path,
        ref=ref,
        section=section,
        wire_names=len(written),
        unknown=tuple(sorted((name, written[name]) for name in written if name not in known)),
        removed=tuple(
            sorted(name for name in known if name not in written and name not in readable)
        ),
        unlisted_aliases=tuple(sorted(name for name in aliases if name not in known)),
    )


# ---------------------------------------------------------------------------
# Release notes
# ---------------------------------------------------------------------------


def note_lines(body: str) -> list[str]:
    """The lines of a release body or a changelog section, without headings and bullet marks."""
    lines: list[str] = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(_BULLET.sub("", line))
    return lines


def changelog_sections(text: str) -> dict[str, str]:
    """A changelog's ``## X.Y.Z`` sections, version to section text."""
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        heading = _CHANGELOG_HEADING.fullmatch(line.rstrip())
        if heading is not None:
            current = sections.setdefault(heading.group(1), [])
        elif line.startswith("## "):
            current = None
        elif current is not None:
            current.append(line)
    return {version: "\n".join(lines) for version, lines in sections.items()}


@dataclass(frozen=True)
class Release:
    """One release newer than the pin, with the note lines the terms matched."""

    version: str
    url: str
    tag: str = ""
    published: str = ""
    #: False when the upstream published the version without notes this script could find.
    notes_found: bool = False
    note_lines: int = 0
    flagged: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _release(
    version: str, url: str, notes: str | None, terms: Terms, *, tag: str = "", published: str = ""
) -> Release:
    lines = [] if notes is None else note_lines(notes)
    flagged = tuple((line, tuple(matched)) for line in lines if (matched := terms.matches(line)))
    return Release(
        version=version,
        url=url,
        notes_found=bool(lines),
        note_lines=len(lines),
        flagged=flagged,
        tag=tag,
        published=published if _DATE.fullmatch(published) else "",
    )


@dataclass
class UpstreamReport:
    """What the watch found for one upstream."""

    pin: Pin
    newest: str = ""
    pending: list[Release] = field(default_factory=list[Release])
    structure: list[EnumDiff] = field(default_factory=list[EnumDiff])
    #: Context for the run summary that changes without a release, such as the other dist-tags.
    notes: list[str] = field(default_factory=list[str])
    #: Fetches and parses that failed. The report for this upstream is incomplete.
    errors: list[str] = field(default_factory=list[str])

    def unknown(self) -> list[tuple[str, str, str]]:
        """Every unknown wire name as ``(enum, wire name, variant)``."""
        return [
            (diff.enum, wire_name, variant)
            for diff in self.structure
            for wire_name, variant in diff.unknown
        ]

    def problems(self) -> list[str]:
        """The enums that could not be compared, one sentence each."""
        return [diff.problem for diff in self.structure if diff.problem]

    def status(self) -> str:
        """``error``, ``unknown_shapes``, ``pending`` or ``current``, the worst that applies."""
        if self.errors or self.problems():
            return "error"
        if self.unknown():
            return "unknown_shapes"
        return "pending" if self.pending else "current"

    def issue_wanted(self) -> str:
        """What the issue for this upstream should be: ``open``, ``closed`` or ``untouched``.

        A failed fetch says nothing about the upstream, so it leaves any issue as it is. An
        enum that moved or stopped parsing is a property of the release and belongs in the
        issue.
        """
        if self.errors:
            return "untouched"
        if self.pending or self.unknown() or self.problems():
            return "open"
        return "closed"


def _npm_url(package: str) -> str:
    return "https://registry.npmjs.org/" + urllib.parse.quote(package, safe="@/")


def _raw_url(repository: str, ref: str, path: str) -> str:
    return f"https://raw.githubusercontent.com/{repository}/{ref}/{path}"


def check_npm(pin: Pin, terms: Terms, fetch: Fetch) -> UpstreamReport:
    """Versions of an npm package newer than the pin, up to the dist-tag the pin follows."""
    report = UpstreamReport(pin=pin)
    where = f"the npm document of {pin.package}"
    packument = _obj(_decode(fetch(_npm_url(pin.package)), where), where)
    tags = _obj(_field(packument, "dist-tags", where), f"{where} dist-tags")
    followed = _text(_field(tags, pin.dist_tag, f"{where} dist-tags"), f"dist-tag {pin.dist_tag}")
    newest = _version_of(followed, f"dist-tag {pin.dist_tag}")
    published = {
        version: text
        for text in _obj(_field(packument, "versions", where), f"{where} versions")
        if (version := parse_version(text)) is not None
    }
    pinned = _version_of(pin.version, "the pin")
    if pinned not in published:
        msg = f"the pinned version {pin.version} is not a published version of {pin.package}"
        raise UpstreamFormatError(msg)
    times = _obj(packument.get("time", {}), f"{where} time")
    report.newest = followed
    report.notes.append(
        "npm dist-tags: "
        + ", ".join(
            f"{tag} {value}"
            for tag, value in sorted(tags.items())
            if isinstance(value, str) and parse_version(value) and _IDENTIFIER.fullmatch(tag)
        )
        + f". The watch follows `{pin.dist_tag}`."
    )
    ahead = sorted(version for version in published if version > max(newest, pinned))
    if ahead:
        report.notes.append(
            f"{len(ahead)} published version(s) are newer than `{pin.dist_tag}` "
            f"(newest {published[ahead[-1]]}) and are not counted as pending."
        )
    pending = sorted(version for version in published if pinned < version <= newest)
    if not pending:
        return report
    changelog = fetch(_raw_url(pin.changelog_repository, pin.changelog_ref, pin.changelog_path))
    sections = changelog_sections(changelog.decode("utf-8", errors="replace"))
    if not sections:
        msg = f"{pin.changelog_path} of {pin.changelog_repository} has no `## X.Y.Z` section"
        raise UpstreamFormatError(msg)
    page = (
        f"https://github.com/{pin.changelog_repository}/blob/{pin.changelog_ref}/"
        f"{pin.changelog_path}"
    )
    for version in pending:
        text = published[version]
        when = times.get(text)
        report.pending.append(
            _release(
                text,
                f"{page}#{text.replace('.', '')}",
                sections.get(text),
                terms,
                published=when[:10] if isinstance(when, str) else "",
            )
        )
    return report


def _stable_releases(
    pin: Pin, fetch: Fetch
) -> Iterator[tuple[tuple[int, int, int], dict[str, JsonValue]]]:
    """Published stable releases, newest page first, stopping after the page with the pinned tag."""
    for page in range(1, MAX_RELEASE_PAGES + 1):
        url = (
            f"{GITHUB_API}/repos/{pin.repository}/releases?per_page={RELEASES_PER_PAGE}&page={page}"
        )
        where = f"the releases of {pin.repository}"
        listing = _items(_decode(fetch(url), where), where)
        seen_pin = False
        for item in listing:
            release = _obj(item, f"a release of {pin.repository}")
            tag = _text(_field(release, "tag_name", where), "tag_name")
            seen_pin = seen_pin or tag == pin.tag
            if release.get("draft") is True or release.get("prerelease") is True:
                continue
            version = parse_version(tag.removeprefix(pin.tag_prefix))
            if tag.startswith(pin.tag_prefix) and version is not None:
                yield version, release
        if seen_pin:
            return
        if len(listing) < RELEASES_PER_PAGE:
            break
    msg = (
        f"the pinned tag {pin.tag} is not among the releases of {pin.repository} "
        f"(read up to {MAX_RELEASE_PAGES} pages of {RELEASES_PER_PAGE})"
    )
    raise UpstreamFormatError(msg)


def check_structure(pin: Pin, ref: str, known_shapes: JsonValue, fetch: Fetch) -> list[EnumDiff]:
    """Compare each watched enum at ``ref`` with its known_shapes.json section.

    A source file that is gone at ``ref`` and an enum that no longer parses come back as a
    diff with ``problem`` set. A fetch that failed for any other reason raises.
    """
    diffs: list[EnumDiff] = []
    for enum in pin.wire_enums:
        known = known_names(known_shapes, enum.section)
        section = ".".join(enum.section)
        try:
            source = fetch(_raw_url(pin.repository, ref, enum.path))
            shape = parse_rust_enum(source.decode("utf-8", errors="replace"), enum.enum)
        except FetchError as error:
            if error.status != HTTP_NOT_FOUND:
                raise
            problem = f"`{enum.path}` does not exist at `{ref}`, so `enum {enum.enum}` has moved"
            diffs.append(EnumDiff(enum.enum, enum.path, ref, section, problem=problem))
        except RustParseError as error:
            problem = f"`enum {enum.enum}` in `{enum.path}` at `{ref}` could not be read: " + _span(
                str(error)
            )
            diffs.append(EnumDiff(enum.enum, enum.path, ref, section, problem=problem))
        else:
            diffs.append(diff_enum(shape, known, enum=enum, ref=ref))
    return diffs


def check_github(pin: Pin, terms: Terms, known_shapes: JsonValue, fetch: Fetch) -> UpstreamReport:
    """Stable GitHub releases newer than the pin, and the wire enums at the newest tag."""
    report = UpstreamReport(pin=pin)
    pinned = _version_of(pin.version, "the pin")
    newer = sorted(
        (
            (version, release)
            for version, release in _stable_releases(pin, fetch)
            if version > pinned
        ),
        key=lambda found: found[0],
    )
    for _, release in newer:
        tag = _text(release["tag_name"], "tag_name")
        body = release.get("body")
        when = release.get("published_at")
        report.pending.append(
            _release(
                tag.removeprefix(pin.tag_prefix),
                f"https://github.com/{pin.repository}/releases/tag/{tag}",
                body if isinstance(body, str) else None,
                terms,
                tag=tag,
                published=when[:10] if isinstance(when, str) else "",
            )
        )
    report.newest = report.pending[-1].version if report.pending else pin.version
    if pin.wire_enums:
        ref = report.pending[-1].tag if report.pending else pin.tag
        try:
            report.structure = check_structure(pin, ref, known_shapes, fetch)
        except FetchError as error:
            report.errors.append(str(error))
    return report


def check_upstream(
    pin: Pin, terms: Mapping[str, Terms], known_shapes: JsonValue, fetch: Fetch
) -> UpstreamReport:
    """Run one upstream's check; a failure becomes an entry in its ``errors``."""
    try:
        if pin.key not in terms:
            msg = f"conformance-terms.json lists no terms for upstream {pin.key!r}"
            raise ConfigError(msg)
        if pin.kind == "npm":
            return check_npm(pin, terms[pin.key], fetch)
        return check_github(pin, terms[pin.key], known_shapes, fetch)
    except WatchError as error:
        return UpstreamReport(pin=pin, errors=[str(error)])


def exit_code(reports: Sequence[UpstreamReport]) -> int:
    """The exit code for a whole run: the worst status among the upstreams."""
    statuses = {report.status() for report in reports}
    if "error" in statuses:
        return EXIT_BROKEN
    if "unknown_shapes" in statuses:
        return EXIT_UNKNOWN_SHAPES
    return EXIT_PENDING if "pending" in statuses else EXIT_CURRENT


# ---------------------------------------------------------------------------
# Rendering. Upstream text goes inside fenced blocks and code spans only: GitHub resolves
# no @mention, issue reference or link there, so a note cannot notify its author or leave a
# backlink on an upstream pull request.
# ---------------------------------------------------------------------------


def _fence_for(text: str) -> str:
    longest = max((len(run) for run in _BACKTICKS.findall(text)), default=0)
    return "`" * max(3, longest + 1)


def _fenced(lines: Sequence[str]) -> list[str]:
    text = "\n".join(lines)
    fence = _fence_for(text)
    return [f"{fence}text", text, fence]


def _span(text: str) -> str:
    """``text`` as an inline code span that no backtick inside it can close."""
    cleaned = " ".join(text.split())
    fence = "`" * (max((len(run) for run in _BACKTICKS.findall(cleaned)), default=0) + 1)
    pad = " " if cleaned.startswith("`") or cleaned.endswith("`") else ""
    return f"{fence}{pad}{cleaned}{pad}{fence}"


def _joined(lines: Sequence[str]) -> str:
    """Lines as one text, with runs of blank lines collapsed. No note line is ever blank."""
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).rstrip("\n") + "\n"


def _clip(line: str) -> str:
    return line if len(line) <= NOTE_LINE_WIDTH else line[: NOTE_LINE_WIDTH - 3] + "..."


def _render_releases(report: UpstreamReport, cap: int) -> list[str]:
    out = [
        "### Releases since the pin",
        "",
        "| Version | Published | Note lines | Flagged |",
        "| --- | --- | --- | --- |",
    ]
    for release in report.pending:
        notes = str(release.note_lines) if release.notes_found else "no notes found"
        out.append(
            f"| [{release.version}]({release.url}) | {release.published or 'unknown'} "
            f"| {notes} | {len(release.flagged)} |"
        )
    out += [
        "",
        "### Note lines that mention the transcript or rollout format",
        "",
        (
            "Matched against `.github/conformance-terms.json`, with the matched terms in "
            "brackets. A match is a prompt to read the line. A release can change the format "
            "without saying so, so an empty list is not a clean bill."
        ),
    ]
    for release in report.pending:
        out += ["", f"**{release.version}**", ""]
        if not release.flagged:
            out.append("No line matched." if release.notes_found else "No notes found.")
            continue
        shown = release.flagged[:cap]
        if shown:
            out += _fenced([f"[{', '.join(terms)}] {_clip(line)}" for line, terms in shown])
        hidden = len(release.flagged) - len(shown)
        if hidden:
            out += ["", f"{hidden} more flagged line(s) are in the release notes linked above."]
    return out


def _render_structure(report: UpstreamReport) -> list[str]:
    out = [f"### Wire enums at {_span(report.structure[0].ref)}", ""]
    for diff in report.structure:
        where = f"{_span('enum ' + diff.enum)} in {_span(diff.path)}"
        section = _span(diff.section)
        if diff.problem:
            out.append(f"- **Not compared.** {diff.problem}")
            continue
        if diff.unknown:
            names = ", ".join(
                f"{_span(wire_name)} (variant {_span(variant)})"
                for wire_name, variant in diff.unknown
            )
            out.append(
                f"- **Unknown wire names.** {where} writes {diff.wire_names} names; "
                f"{section} in `known_shapes.json` does not list: {names}"
            )
        else:
            out.append(
                f"- {where}: all {diff.wire_names} wire names are listed in {section} "
                "of `known_shapes.json`."
            )
        if diff.unlisted_aliases:
            out.append(
                "  - Accepted on read under an older name the section does not list: "
                + ", ".join(_span(name) for name in diff.unlisted_aliases)
            )
        if diff.removed:
            out.append(
                "  - Listed in the section and no longer written by this enum: "
                + ", ".join(_span(name) for name in diff.removed)
            )
    return out


def _render_findings(report: UpstreamReport, cap: int) -> list[str]:
    out: list[str] = []
    if report.pending:
        out += _render_releases(report, cap)
    if report.pending and report.structure:
        out.append("")
    if report.structure:
        out += _render_structure(report)
    return out


def issue_title(report: UpstreamReport) -> str:
    """The issue title: the upstream and the newest version awaiting review."""
    pin = report.pin
    if report.pending:
        return f"Conformance watch: {pin.title} {report.newest} is newer than the verified {pin.version}"
    return f"Conformance watch: {pin.title} {pin.version} differs from known_shapes.json"


def issue_state(title: str, text: str) -> str:
    """A short digest of one upstream state: the issue's title and its text below the marker.

    The marker of an issue carries it, and `issues` rewrites an issue only when the digest of
    a new report differs from the one in the issue. Comparing digests and never the stored
    text is what keeps a ticked checklist box, an edit, or a line ending GitHub normalized
    from counting as a change upstream.
    """
    digest = hashlib.sha256(f"{title}\n{text}".encode()).hexdigest()
    return digest[:ISSUE_STATE_LENGTH]


def marker_state(body: object, key: str) -> str | None:
    """The state digest in ``body``'s marker for upstream ``key``.

    ``None`` when the text carries no marker for that upstream, and ``""`` for a marker
    written without a digest, which matches no state.
    """
    if not isinstance(body, str):
        return None
    for found in _ISSUE_MARKER.finditer(body):
        if found.group(1) == key:
            return found.group(2) or ""
    return None


def issue_body(report: UpstreamReport) -> str:
    """The issue text for one upstream. The same upstream state always renders the same text."""
    pin = report.pin
    count = len(report.pending)
    lead = (
        f"{count} newer {'release is' if count == 1 else 'releases are'} published, "
        f"the newest {_span(report.newest)}."
        if count
        else "No newer release is published, and its wire enums differ from `known_shapes.json`."
    )
    head = [
        (
            f"The converter was last verified against **{pin.title} {pin.version}** "
            f"on {pin.verified_on}. {lead}"
        ),
        "",
        (
            "`.github/workflows/conformance.yml` opens this issue, rewrites it when the "
            "upstream state changes, and closes it once the pin in "
            "`.github/conformance-pins.json` reaches the newest release. A rewrite replaces "
            "this text and clears the checklist; until then ticked boxes and edits stay. "
            "Closing this issue by hand sets the upstream aside: no new issue opens until "
            "its state changes."
        ),
        "",
    ]
    tail = ["", "### Checklist", "", *(f"- [ ] {item}" for item in pin.checklist)]
    title = issue_title(report)
    body = ""
    for cap in FLAGGED_LINE_CAPS:
        text = _joined([*head, *_render_findings(report, cap), *tail])
        marker = ISSUE_MARKER.format(key=pin.key, state=issue_state(title, text))
        body = f"{marker}\n{text}"
        if len(body) <= ISSUE_BODY_LIMIT:
            break
    return body


_STATUS_TEXT: Final = {
    "current": "current",
    "pending": "releases pending review",
    "unknown_shapes": "unknown wire names",
    "error": "check failed",
}


def render_summary(reports: Sequence[UpstreamReport], code: int) -> str:
    """The Markdown report of a whole run, for the terminal and the job summary."""
    out = [
        "# Conformance release watch",
        "",
        "| Upstream | Verified | On | Newest | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    out += [
        f"| {report.pin.title} | {report.pin.version} | {report.pin.verified_on} "
        f"| {report.newest or 'unknown'} | {_STATUS_TEXT[report.status()]} |"
        for report in reports
    ]
    out += ["", f"Exit code {code}."]
    for report in reports:
        out += ["", f"## {report.pin.title}", ""]
        out += [f"- **Failed:** {_span(error)}" for error in report.errors]
        out += [f"- {note}" for note in report.notes]
        if not report.pending and not report.errors:
            out.append("- Nothing is newer than the pin.")
        findings = _render_findings(report, FLAGGED_LINE_CAPS[0])
        if findings:
            out += ["", *findings]
    return _joined(out)


def _release_json(release: Release) -> dict[str, JsonValue]:
    return {
        "version": release.version,
        "tag": release.tag,
        "published": release.published,
        "url": release.url,
        "notes_found": release.notes_found,
        "note_lines": release.note_lines,
        "flagged": [{"line": line, "terms": list(terms)} for line, terms in release.flagged],
    }


def _diff_json(diff: EnumDiff) -> dict[str, JsonValue]:
    return {
        "enum": diff.enum,
        "path": diff.path,
        "ref": diff.ref,
        "known_shapes": diff.section,
        "wire_names": diff.wire_names,
        "unknown": [{"wire_name": name, "variant": variant} for name, variant in diff.unknown],
        "removed": list(diff.removed),
        "unlisted_aliases": list(diff.unlisted_aliases),
        "problem": diff.problem,
    }


def report_json(
    reports: Sequence[UpstreamReport], code: int, generated_at: str
) -> dict[str, JsonValue]:
    """The machine-readable report: what `check` found and what `issues` should make of it."""
    upstreams: list[JsonValue] = []
    for report in reports:
        wanted = report.issue_wanted()
        issue: JsonValue = None
        if wanted == "open":
            issue = {"title": issue_title(report), "body": issue_body(report)}
        upstreams.append(
            {
                "key": report.pin.key,
                "title": report.pin.title,
                "status": report.status(),
                "pinned": {
                    "version": report.pin.version,
                    "tag": report.pin.tag,
                    "verified_on": report.pin.verified_on,
                },
                "newest": report.newest,
                "pending": [_release_json(release) for release in report.pending],
                "structure": [_diff_json(diff) for diff in report.structure],
                "notes": list(report.notes),
                "errors": list(report.errors),
                "issue_wanted": wanted,
                "issue": issue,
            }
        )
    return {"schema": 1, "generated_at": generated_at, "exit_code": code, "upstreams": upstreams}


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IssueAction:
    """One change to make to this repository's issues for one upstream."""

    #: ``create``, ``update``, ``close``, ``keep`` or ``leave_closed``.
    kind: str
    upstream: str
    number: int = 0
    title: str = ""
    body: str = ""


def plan_issue_actions(
    report: Mapping[str, JsonValue], issues: Sequence[Mapping[str, JsonValue]]
) -> list[IssueAction]:
    """Decide, per upstream, what to do given the report and the issues this workflow wrote.

    ``issues`` must hold only issues the workflow's own account created, open and closed:
    the marker in a body is what ties an issue to an upstream, and anyone can type a marker.

    An open issue is rewritten only when the state digest in its marker differs from the
    report's. With no open issue, a closed one whose marker carries the report's digest
    means someone closed it for this very state, so nothing is opened until the state moves.
    """
    actions: list[IssueAction] = []
    for item in _items(_field(report, "upstreams", "the report"), "upstreams"):
        upstream = _obj(item, "an upstream")
        key = _text(_field(upstream, "key", "an upstream"), "key")
        wanted = _text(_field(upstream, "issue_wanted", key), "issue_wanted")
        open_states: dict[int, str] = {}
        closed_states: dict[int, str] = {}
        for found in issues:
            number = found.get("number")
            written_for = marker_state(found.get("body"), key)
            if "pull_request" in found or not isinstance(number, int) or written_for is None:
                continue
            states = closed_states if found.get("state") == "closed" else open_states
            states[number] = written_for
        numbers = sorted(open_states)
        if wanted == "untouched":
            continue
        if wanted == "closed":
            actions += [IssueAction("close", key, number) for number in numbers]
            continue
        issue = _obj(_field(upstream, "issue", key), "issue")
        title = _text(_field(issue, "title", key), "title")
        body = _text(_field(issue, "body", key), "body")
        state = marker_state(body, key)
        if not state:
            msg = f"{key}: the issue body in the report carries no state marker"
            raise ConfigError(msg)
        if not numbers:
            set_aside = [
                number for number, closed_for in closed_states.items() if closed_for == state
            ]
            if set_aside:
                actions.append(IssueAction("leave_closed", key, max(set_aside)))
            else:
                actions.append(IssueAction("create", key, title=title, body=body))
            continue
        # The oldest open issue is the one kept; a second one can only exist by accident.
        same = open_states[numbers[0]] == state
        actions.append(IssueAction("keep" if same else "update", key, numbers[0], title, body))
        actions += [IssueAction("close", key, number) for number in numbers[1:]]
    return actions


def apply_issue_actions(actions: Sequence[IssueAction], api: Api, repository: str) -> list[str]:
    """Carry out the planned actions and return one line per action for the log."""
    log: list[str] = []
    base = f"/repos/{repository}/issues"
    for action in actions:
        if action.kind == "create":
            created = _obj(api("POST", base, {"title": action.title, "body": action.body}), "issue")
            log.append(f"{action.upstream}: opened #{created.get('number')}")
        elif action.kind == "update":
            api("PATCH", f"{base}/{action.number}", {"title": action.title, "body": action.body})
            log.append(f"{action.upstream}: rewrote #{action.number}")
        elif action.kind == "close":
            comment = (
                "The pin in `.github/conformance-pins.json` has reached the newest release, "
                "or another open issue tracks this upstream. Closing."
            )
            api("POST", f"{base}/{action.number}/comments", {"body": comment})
            api(
                "PATCH", f"{base}/{action.number}", {"state": "closed", "state_reason": "completed"}
            )
            log.append(f"{action.upstream}: closed #{action.number}")
        elif action.kind == "leave_closed":
            log.append(
                f"{action.upstream}: #{action.number} was closed for this upstream state, "
                "so no issue is opened"
            )
        else:
            log.append(f"{action.upstream}: #{action.number} is up to date")
    return log


def watch_issues(api: Api, repository: str, creator: str) -> list[dict[str, JsonValue]]:
    """Every issue ``creator`` opened in ``repository``, open or closed, newest first."""
    issues: list[dict[str, JsonValue]] = []
    query = urllib.parse.urlencode(
        {"state": "all", "creator": creator, "per_page": str(ISSUES_PER_PAGE)}
    )
    for page in range(1, MAX_ISSUE_PAGES + 1):
        listing = _items(
            api("GET", f"/repos/{repository}/issues?{query}&page={page}", None), "issues"
        )
        issues += [_obj(item, "an issue") for item in listing]
        if len(listing) < ISSUES_PER_PAGE:
            break
    return issues


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _allowed_host(url: str) -> str:
    """The host of ``url``, or :class:`FetchError` unless it is https on a host the watch reads."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
        msg = f"refusing to fetch {url}: not https on a host this script reads"
        raise FetchError(msg)
    return parts.hostname


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Hold a redirect to the rules of the request it answers.

    The stock handler follows a redirect to any host and copies every header of the first
    request onto the next one. Here the new address has to pass the same https and host
    check, and the token is dropped unless the new host is the API host.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        host = _allowed_host(newurl)
        follow = super().redirect_request(req, fp, code, msg, headers, newurl)
        if follow is not None and host != API_HOST:
            follow.remove_header("Authorization")
        return follow


#: Every request goes through this opener, so no redirect is followed unchecked.
_HTTP: Final = urllib.request.build_opener(_CheckedRedirect)


def _request(
    url: str, token: str | None, method: str = "GET", payload: bytes | None = None
) -> bytes:
    host = _allowed_host(url)
    headers = {"User-Agent": USER_AGENT}
    if host == API_HOST:
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
        # The token goes to the API host only; the npm registry and raw file hosts never see it.
        if token:
            headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=payload, headers=headers, method=method)  # noqa: S310 - https and host checked above
    with _HTTP.open(request, timeout=30) as response:
        body: bytes = response.read()
    return body


def http_fetch(
    url: str, *, token: str | None = None, sleep: Callable[[float], None] = time.sleep
) -> bytes:
    """GET ``url``, retrying a rate limit, a server error or a dropped connection twice."""
    message = f"{url}: not attempted"
    failure = FetchError(message)
    for attempt in range(FETCH_ATTEMPTS):
        if attempt:
            sleep(2.0 * attempt)
        try:
            return _request(url, token)
        except urllib.error.HTTPError as error:
            message = f"{url}: HTTP {error.code}"
            failure = FetchError(message, status=error.code)
            if error.code not in RETRYABLE_STATUSES:
                break
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
            # http.client.HTTPException is here for IncompleteRead: a body the server stopped
            # sending part way is a dropped connection, and it is not an OSError.
            message = f"{url}: {error}"
            failure = FetchError(message)
    raise failure


def github_api(token: str | None) -> Api:
    """The REST client `issues` uses: one authenticated JSON call per invocation."""

    def call(method: str, path: str, payload: JsonValue) -> JsonValue:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        try:
            raw = _request(GITHUB_API + path, token, method, data)
        except urllib.error.HTTPError as error:
            msg = f"{method} {path}: HTTP {error.code}"
            raise FetchError(msg, status=error.code) from error
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
            msg = f"{method} {path}: {error}"
            raise FetchError(msg) from error
        return _decode(raw, f"{method} {path}") if raw else None

    return call


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def run_check(
    pins: Sequence[Pin], terms: Mapping[str, Terms], known_shapes: JsonValue, fetch: Fetch
) -> tuple[list[UpstreamReport], int]:
    """Check every upstream and return the reports with the run's exit code."""
    reports = [check_upstream(pin, terms, known_shapes, fetch) for pin in pins]
    return reports, exit_code(reports)


def _token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None


def _check(args: argparse.Namespace) -> int:
    try:
        pins = load_pins(args.pins)
        terms = load_terms(args.terms)
        known_shapes = _read_json(args.known_shapes)
    except ConfigError as error:
        sys.stderr.write(f"conformance watch: {error}\n")
        return EXIT_BROKEN
    token = _token()
    reports, code = run_check(pins, terms, known_shapes, lambda url: http_fetch(url, token=token))
    summary = render_summary(reports, code)
    sys.stdout.write(summary)
    if args.markdown_out is not None:
        args.markdown_out.write_text(summary, encoding="utf-8")
    if args.json_out is not None:
        generated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        document = report_json(reports, code, generated_at)
        args.json_out.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return code


def _issues(args: argparse.Namespace) -> int:
    if _REPOSITORY.fullmatch(args.repository or "") is None:
        sys.stderr.write("conformance watch: --repository must be OWNER/NAME\n")
        return EXIT_BROKEN
    try:
        report = _obj(_read_json(args.report), str(args.report))
        api = github_api(_token())
        issues = watch_issues(api, args.repository, args.creator)
        actions = plan_issue_actions(report, issues)
        if args.dry_run:
            log = [
                f"{action.upstream}: would {action.kind.replace('_', ' ')} "
                + (f"#{action.number}" if action.number else repr(action.title))
                for action in actions
            ]
        else:
            log = apply_issue_actions(actions, api, args.repository)
    except WatchError as error:
        sys.stderr.write(f"conformance watch: {error}\n")
        return EXIT_BROKEN
    sys.stdout.write("".join(f"{line}\n" for line in log) or "no issue to open, rewrite or close\n")
    return EXIT_CURRENT


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Report upstream releases the converter has not been verified against."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="compare the pins with what upstream has published")
    check.add_argument("--pins", type=Path, default=DEFAULT_PINS)
    check.add_argument("--terms", type=Path, default=DEFAULT_TERMS)
    check.add_argument("--known-shapes", type=Path, default=DEFAULT_KNOWN_SHAPES)
    check.add_argument("--json-out", type=Path, help="also write the report as JSON")
    check.add_argument("--markdown-out", type=Path, help="also write the Markdown report here")
    check.set_defaults(run=_check)
    issues = commands.add_parser("issues", help="open, rewrite or close one issue per upstream")
    issues.add_argument("--report", type=Path, required=True, help="the JSON `check` wrote")
    issues.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY"))
    issues.add_argument("--creator", default=ISSUE_CREATOR, help="the account whose issues count")
    issues.add_argument("--dry-run", action="store_true", help="print the plan and change nothing")
    issues.set_defaults(run=_issues)
    return parser


def main(argv: Sequence[str]) -> int:
    """Run one command and return its exit code."""
    args = _parser().parse_args(argv)
    code: int = args.run(args)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
