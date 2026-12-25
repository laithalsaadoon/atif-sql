# SPDX-License-Identifier: Apache-2.0

"""``atif-sql search`` in its default mode: ranked, free, and scoped by its flags.

The ranking itself is pinned in atif-duck (``test_search_text.py``,
``test_search_quality.py``); this file pins what the command adds: the mode
flag and its default, the hit columns and the step reference ``read`` opens,
the scope flags, the kinds it leaves out, the candidate pool it widens, the
typed error when there is no index to rank, what ``query`` refuses on the way
to a Lance dataset, and that no model is called. One synthetic
corpus is built for the module with a lake and its text index, and every
command test searches it through the lake and through the per-session files
(``--no-lake``), which read the same index.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from typing import Any

import pytest
from loguru import logger

from atif_cli.app import app, examples, materialize, query, schema, search, status
from atif_cli.errors import EXIT_CODES
from atif_cli.lake import compact, rebuild, status as lake_status, verify
from atif_cli.output import OutputFormat
from atif_cli.read import ReadFormat, read
from atif_cli.scope import KindScope
from atif_cli.search_text import (
    DEFAULT_MODE,
    HIT_COLUMNS,
    K_MAX,
    MAX_POOL,
    POOL_GROWTH,
    RANKINGS,
    SEARCH_MODE_ENV,
    SearchMode,
    SearchRequest,
    build_request,
    default_kinds,
    emit_hits,
    lexical_rows,
    parse_surfaces,
)
from atif_duck.infrastructure import text_search as duck_text_search
from atif_duck.infrastructure.lake import DuckLakeSessionSink, LakeLayout
from atif_duck.infrastructure.text_index import TextIndexLayout

pytestmark = pytest.mark.integration

WORK = "50000000-0000-0000-0000-000000000001"
JOB = "50000000-0000-0000-0000-000000000002"
AUDIT = "50000000-0000-0000-0000-000000000003"
LATER = "50000000-0000-0000-0000-000000000004"

CORPUS_NAME = "search-corpus"


def _step(step_id: int, day: str, source: str, message: str, **members: Any) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_id": step_id,
        "timestamp": f"{day}T10:{step_id:02d}:00.000Z",
        "source": source,
        "message": message,
        "extra": {"is_sidechain": False, "source_uuids": [f"s-{day}-{step_id}"]},
        **members,
    }
    if source == "agent":
        step["model_name"] = "claude-opus-4-6"
    return step


def _call(call_id: str, name: str, arguments: dict[str, Any], result: str) -> dict[str, Any]:
    return {
        "tool_calls": [{"tool_call_id": call_id, "function_name": name, "arguments": arguments}],
        "observation": {"results": [{"source_call_id": call_id, "content": result}]},
    }


def _write(root: Path, session_id: str, steps: list[dict[str, Any]]) -> None:
    sdir = root / "sessions" / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    trajectory = {
        "schema_version": "ATIF-v1.7",
        "session_id": session_id,
        "agent": {"name": "claude-code", "version": "2.1.218", "model_name": "claude-opus-4-6"},
        "steps": steps,
        "final_metrics": {"total_steps": len(steps)},
    }
    (sdir / "trajectory.json").write_text(json.dumps(trajectory, separators=(",", ":")))
    edges = [
        {
            "uuid": step["extra"]["source_uuids"][0],
            "parent_uuid": None,
            "message_id": None,
            "type": "user" if step["source"] == "user" else "assistant",
            "ts": step["timestamp"],
            "is_sidechain": False,
            "is_compact_summary": False,
            "source_file": "transcript.jsonl",
            "tool_use_ids": [],
        }
        for step in steps
    ]
    (sdir / "edges.jsonl").write_text("\n".join(json.dumps(edge) for edge in edges) + "\n")
    loss = {
        "record_counts": {"user": 1},
        "records_total": 1,
        "records_converted": 1,
        "records_dropped": 0,
        "gaps_observed": [],
        "subagent_files_found": 0,
        "subagent_files_convertible": 0,
        "workflow_subagent_files_found": 0,
    }
    (sdir / "loss_report.json").write_text(json.dumps(loss, separators=(",", ":")))
    meta = {
        "session_id": session_id,
        "source_mtime_ns": 1,
        "source_files": ["transcript.jsonl"],
        "harbor_version": "0.22.0",
        "converter_version": "0.1.0",
        "materialized_at": "2026-10-06T00:00:00Z",
    }
    (sdir / "meta.json").write_text(json.dumps(meta, separators=(",", ":")))


def _build_corpus(root: Path) -> Path:
    day = "2026-10-01"
    _write(
        root,
        WORK,
        [
            _step(1, day, "user", "The walrus importer rejects every invoice, please look."),
            _step(
                2,
                day,
                "agent",
                "Reading the importer.",
                **_call(
                    "toolu_s1",
                    "Bash",
                    {"command": "pytest tests/test_walrus_import.py -q"},
                    "E   ValueError: invoice total is not a number: 'n/a'",
                ),
            ),
            _step(3, day, "user", "ok, and after that check the retries"),
            _step(4, day, "agent", "The walrus importer rejected invoices whose total was 'n/a'."),
        ],
    )
    _write(
        root,
        JOB,
        [
            _step(1, day, "user", "Summarize yesterday's walrus imports."),
            _step(2, day, "agent", "Yesterday 40 walrus invoices were imported and 3 rejected."),
        ],
    )
    _write(
        root,
        AUDIT,
        [
            _step(
                1,
                day,
                "user",
                "Audit this turn for integrity. Transcript: "
                "the walrus importer rejected invoices whose total was 'n/a'.",
            ),
            _step(2, day, "agent", '{"ok": true}'),
        ],
    )
    _write(
        root,
        LATER,
        [
            _step(1, "2026-11-15", "user", "Did the walrus importer fix hold?"),
            _step(2, "2026-11-15", "user", "And is anything else rejecting invoices?"),
            _step(3, "2026-11-15", "agent", "Yes: no walrus invoice has been rejected since."),
        ],
    )
    return root


def _quiet(call: Any, *arguments: Any, **flags: Any) -> None:
    with contextlib.redirect_stdout(io.StringIO()):
        call(*arguments, **flags)


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """``(corpus, lake)``: the search corpus and a lake with its text index, once for the module."""
    base = tmp_path_factory.mktemp("search-cli")
    corpus = _build_corpus(base / CORPUS_NAME)
    lake_root = base / "lake"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
        patch.setenv("ATIF_SQL_CORPUS_BASE", str(base / "corpus-base"))
        _quiet(rebuild, corpus_root=[corpus], fmt=OutputFormat.JSON)
    return corpus, lake_root


def _lance_absent(_con: object) -> bool:
    """Stands in for ``lance_extension_installed`` on a machine without the extension."""
    return False


def _never_embed(*_: object, **__: object) -> list[float]:
    pytest.fail("a lexical search called the embedding model")


class Searcher:
    """Runs ``search`` over the module's corpus on one read path and parses what it prints."""

    def __init__(self, corpus: Path, *, lake: bool, capsys: pytest.CaptureFixture[str]) -> None:
        self.corpus = corpus
        self.lake = lake
        self.capsys = capsys

    def answer(self, text: str, **flags: Any) -> dict[str, Any]:
        """The whole JSON object a search prints: ``query``, ``ranking``, ``more``, ``hits``."""
        search(text, corpus_root=self.corpus, lake=self.lake, fmt=OutputFormat.JSON, **flags)
        payload = json.loads(self.capsys.readouterr().out)
        assert list(payload) == ["query", "ranking", "more", "hits"]
        return payload

    def run(self, text: str, **flags: Any) -> list[dict[str, Any]]:
        rows = self.answer(text, **flags)["hits"]
        assert isinstance(rows, list)
        return rows

    def where(self, text: str, **flags: Any) -> list[tuple[str, int]]:
        return [(row["session_id"], row["step_id"]) for row in self.run(text, **flags)]

    def fails(self, text: str, error_kind: str, /, **flags: Any) -> dict[str, Any]:
        """The error envelope of a search that must exit with ``error_kind``'s code."""
        with pytest.raises(SystemExit) as excinfo:
            search(text, corpus_root=self.corpus, lake=self.lake, fmt=OutputFormat.JSON, **flags)
        assert excinfo.value.code == EXIT_CODES[error_kind]
        captured = self.capsys.readouterr()
        assert captured.out == ""
        error = json.loads(captured.err)["error"]
        assert error["kind"] == error_kind
        return error


@pytest.fixture(params=["lake", "per-session"])
def searcher(
    request: pytest.FixtureRequest,
    built: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Searcher:
    corpus, lake_root = built
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_AGENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
    monkeypatch.setattr("atif_embed.application.embed.embed_query", _never_embed)
    return Searcher(corpus, lake=request.param == "lake", capsys=capsys)


# ---------------------------------------------------------------------------
# The flags, with no corpus
# ---------------------------------------------------------------------------


class TestFlags:
    def test_lexical_is_the_default_mode_and_the_modes_are_values_of_one_flag(self) -> None:
        assert DEFAULT_MODE is SearchMode.LEXICAL
        assert [mode.value for mode in SearchMode] == ["lexical", "hybrid", "dense"]

    def test_in_names_surfaces_and_all_of_them_is_no_scope(self) -> None:
        assert parse_surfaces(None) is None
        assert parse_surfaces("message,arguments,results") is None
        assert parse_surfaces(" results , message ") == ("message", "results")
        with pytest.raises(ValueError, match="--in takes one or more of"):
            parse_surfaces("message,body")
        with pytest.raises(ValueError, match="--in takes one or more of"):
            parse_surfaces(" , ")

    def test_a_request_caps_k_and_refuses_what_it_cannot_search(self) -> None:
        def request(
            text: str = "walrus", k: int = 10, mode: SearchMode = SearchMode.LEXICAL
        ) -> SearchRequest:
            return build_request(
                text,
                k=k,
                surfaces=None,
                since=None,
                until=None,
                session=None,
                kinds=KindScope(),
                mode=mode,
            )

        assert request(k=K_MAX + 50).k == K_MAX
        # Both modes: the text and -k are checked before anything is opened or embedded.
        for mode in SearchMode:
            with pytest.raises(ValueError, match="no query text"):
                request("   ", mode=mode)
            with pytest.raises(ValueError, match="-k must be at least 1"):
                request(k=0, mode=mode)
        assert request(k=K_MAX + 50, mode=SearchMode.DENSE).k == K_MAX + 50

    def test_audits_are_left_out_by_default_and_one_session_is_read_whole(self) -> None:
        assert default_kinds(None, None) == KindScope(excluded=("turn_audit",))
        assert default_kinds(None, "some-session") == KindScope()
        assert default_kinds("all", None) == KindScope()
        assert default_kinds("turn_audit", None) == KindScope(only=("turn_audit",))

    def test_an_unknown_mode_is_a_usage_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The roots point at nothing, so a word that became a mode could not read a real history."""
        monkeypatch.setenv("ATIF_SQL_CORPUS_ROOT", str(tmp_path / "no-corpus"))
        monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(tmp_path / "no-lake"))
        monkeypatch.delenv(SEARCH_MODE_ENV, raising=False)
        with pytest.raises(SystemExit) as excinfo:
            app(["search", "walrus", "--mode", "fuzzy"], exit_on_error=True)
        assert excinfo.value.code != 0
        assert "lexical" in capsys.readouterr().err


class TestCatalogCommands:
    """``schema`` and ``examples`` answer from the static catalog: no corpus, no index."""

    def test_schema_lists_search_text_with_its_optional_parameters(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        schema(fmt=OutputFormat.JSON)
        macros = {macro["name"]: macro for macro in json.loads(capsys.readouterr().out)["macros"]}
        assert macros["search_text"] == {
            "name": "search_text",
            "params": ["query_text", "top_k"],
            "optional_params": [
                "surfaces",
                "since_ts",
                "until_ts",
                "only_session",
                "excluded_kinds",
                "pool",
            ],
            "requires": "text",
        }
        assert macros["find_text"]["optional_params"] == []
        schema(fmt=OutputFormat.TABLE)
        listing = capsys.readouterr().out
        assert (
            "search_text(query_text, top_k, surfaces := NULL, since_ts := NULL, "
            "until_ts := NULL, only_session := NULL, excluded_kinds := NULL, pool := NULL)"
        ) in listing
        assert "requires: text" in listing

    def test_examples_filters_and_groups_by_the_text_requirement(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        examples(requires="text", fmt=OutputFormat.JSON)
        listed = json.loads(capsys.readouterr().out)["examples"]
        assert [example["name"] for example in listed] == [
            "search_text",
            "search_text_to_transcript",
        ]
        assert {example["requires"] for example in listed} == {"text"}
        examples(fmt=OutputFormat.TABLE)
        listing = capsys.readouterr().out
        assert "\n[text]\n" in listing
        assert listing.index("[vss]") < listing.index("[text]")


# ---------------------------------------------------------------------------
# The default mode over the corpus
# ---------------------------------------------------------------------------


class TestLexical:
    def test_hits_are_ranked_rows_with_a_reference_and_no_model_is_called(
        self, searcher: Searcher
    ) -> None:
        rows = searcher.run("why does the walrus importer reject invoices")
        assert rows, "the corpus says this in four sessions"
        assert list(rows[0]) == [*HIT_COLUMNS, "ref"]
        scores = [row["score"] for row in rows]
        assert scores == sorted(scores, reverse=True)
        top = rows[0]
        assert (
            top["ref"]
            == f"atif://{CORPUS_NAME}/{top['session_id']}#{top['step_id']}-{top['step_id']}"
        )
        assert top["ts"].endswith("Z")
        assert top["matched_in"] in {"message", "arguments", "results"}
        assert "walrus" in top["snippet"].lower()
        assert {row["kind"] for row in rows} == {"interactive", "one_shot_job"}

    def test_the_reference_of_a_hit_opens_in_read(self, searcher: Searcher) -> None:
        top = searcher.run("invoice total is not a number", k=1)[0]
        assert (top["session_id"], top["step_id"], top["matched_in"]) == (WORK, 2, "results")
        read(top["ref"], lake=searcher.lake, fmt=ReadFormat.JSON)
        opened = json.loads(searcher.capsys.readouterr().out)
        assert opened["ref"] == top["ref"]
        assert [step["step_id"] for step in opened["steps"]] == [2]
        assert "invoice total is not a number" in json.dumps(opened["steps"][0])

    def test_inflected_words_match_and_exact_scans_would_not(self, searcher: Searcher) -> None:
        assert (WORK, 4) in searcher.where("rejecting invoice totals")

    def test_k_caps_the_hits(self, searcher: Searcher) -> None:
        assert len(searcher.run("walrus", k=2)) == 2
        assert searcher.run("walrus", k=2) == searcher.run("walrus")[:2]

    def test_in_keeps_one_surface(self, searcher: Searcher) -> None:
        rows = searcher.run("walrus", surfaces="arguments")
        assert [(row["matched_in"], row["tool_name"]) for row in rows] == [("arguments", "Bash")]
        assert {row["matched_in"] for row in searcher.run("walrus", surfaces="message")} == {
            "message"
        }

    def test_a_window_narrows_what_is_ranked(self, searcher: Searcher) -> None:
        late = searcher.where("walrus importer", since="2026-11-01")
        assert late
        assert {session for session, _ in late} == {LATER}
        early = searcher.where("walrus importer", until="2026-11-01")
        assert LATER not in {session for session, _ in early}
        # The best hit over all time is in October; with -k 1 and a window that
        # starts later, the hit comes from inside the window, not from nothing.
        assert searcher.where("walrus importer rejected invoices", k=1)[0][0] != LATER
        assert (
            searcher.where("walrus importer rejected invoices", k=1, since="2026-11-01")[0][0]
            == LATER
        )

    def test_one_session(self, searcher: Searcher) -> None:
        assert {s for s, _ in searcher.where("walrus", session_id=JOB)} == {JOB}
        assert searcher.run("walrus", session_id="no-such-session") == []

    def test_audits_are_left_out_unless_kind_asks_and_the_output_says_so(
        self, searcher: Searcher
    ) -> None:
        """The audit quotes the sentence of real work, so it would rank beside it."""
        text = "walrus importer rejected invoices"
        default = searcher.answer(text)
        assert AUDIT not in {row["session_id"] for row in default["hits"]}
        assert default["query"]["excluded_kinds"] == ["turn_audit"]
        assert default["query"]["kinds"] is None
        everything = searcher.answer(text, kind="all")
        assert AUDIT in {row["session_id"] for row in everything["hits"]}
        assert (everything["query"]["kinds"], everything["query"]["excluded_kinds"]) == ("all", [])
        assert [row for row in everything["hits"] if row["kind"] != "turn_audit"] == default["hits"]
        audits = searcher.answer(text, kind="turn_audit")
        assert {row["session_id"] for row in audits["hits"]} == {AUDIT}
        assert audits["query"]["kinds"] == ["turn_audit"]
        named = searcher.run(text, kind="interactive,one_shot_job")
        assert named == default["hits"]
        # One session is searched whatever its kind.
        assert {row["session_id"] for row in searcher.run(text, session_id=AUDIT)} == {AUDIT}

    def test_the_answer_says_how_it_ran(self, searcher: Searcher) -> None:
        answer = searcher.answer("walrus", k=2, surfaces="message", since="2026-09-01")
        assert answer["query"] == {
            "text": "walrus",
            "mode": "lexical",
            "since": "2026-09-01T00:00:00Z",
            "until": None,
            "session": None,
            "kinds": None,
            "excluded_kinds": ["turn_audit"],
            "k": 2,
            "in": ["message"],
        }
        assert answer["ranking"].startswith("BM25 score")
        assert answer["more"] is False

    def test_a_table_ends_by_naming_what_was_left_out(self, searcher: Searcher) -> None:
        def table(**flags: Any) -> list[str]:
            search(
                "walrus",
                k=1,
                corpus_root=searcher.corpus,
                lake=searcher.lake,
                fmt=OutputFormat.TABLE,
                **flags,
            )
            return searcher.capsys.readouterr().out.splitlines()

        assert table()[-1] == "(turn_audit sessions left out: --kind all searches them too)"
        assert "left out" not in table(kind="all")[-1]

    def test_no_hit_is_an_empty_result_and_exit_zero(self, searcher: Searcher) -> None:
        assert searcher.run("xylophonist") == []

    def test_a_table_and_csv_carry_the_same_columns(self, searcher: Searcher) -> None:
        search("walrus", k=1, corpus_root=searcher.corpus, lake=searcher.lake, fmt=OutputFormat.CSV)
        header = searcher.capsys.readouterr().out.splitlines()[0]
        assert header.split(",") == [*HIT_COLUMNS, "ref"]

    def test_bad_flags_exit_64_before_anything_is_opened(self, searcher: Searcher) -> None:
        assert "no query text" in searcher.fails(" ", "invalid_input")["message"]
        assert "-k must be at least 1" in searcher.fails("walrus", "invalid_input", k=0)["message"]
        assert "--in takes" in searcher.fails("walrus", "invalid_input", surfaces="body")["message"]
        assert "--kind" in searcher.fails("walrus", "invalid_input", kind="nightly")["message"]
        assert "--since" in searcher.fails("walrus", "invalid_input", since="soon")["message"]
        dense_in = searcher.fails(
            "walrus", "invalid_input", mode=SearchMode.DENSE, surfaces="message"
        )
        assert "--in applies to the lexical ranking" in dense_in["message"]
        # Dense mode checks the text and -k first too: nothing is opened or embedded.
        assert (
            "no query text" in searcher.fails("", "invalid_input", mode=SearchMode.DENSE)["message"]
        )
        dense_k = searcher.fails("walrus", "invalid_input", mode=SearchMode.DENSE, k=0)
        assert "-k must be at least 1" in dense_k["message"]


def test_dense_mode_is_the_embedding_search_and_says_what_it_needs(
    built: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--mode dense`` reaches the embeddings path: with no store it exits 2, as it always did."""
    corpus, lake_root = built
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
    monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER", raising=False)
    monkeypatch.setattr("atif_embed.application.embed.embed_query", _never_embed)
    with pytest.raises(SystemExit) as excinfo:
        search("walrus", mode=SearchMode.DENSE, corpus_root=corpus, fmt=OutputFormat.JSON)
    assert excinfo.value.code == EXIT_CODES["no_embeddings"]
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["kind"] == "no_embeddings"
    assert "atif-sql embed --all --dry-run" in error["hint"]


def test_every_corpus_names_each_hits_corpus(
    built: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    corpus, _ = built
    other = tmp_path / "other-corpus"
    _write(other, LATER, [_step(1, "2026-12-01", "agent", "A walrus in another corpus.")])
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(tmp_path / "lake"))
    _quiet(rebuild, corpus_root=[corpus, other], fmt=OutputFormat.JSON)
    search("walrus", all_corpora=True, corpus_root=corpus, fmt=OutputFormat.JSON)
    rows = json.loads(capsys.readouterr().out)["hits"]
    assert list(rows[0]) == [*HIT_COLUMNS, "corpus", "ref"]
    assert {row["corpus"] for row in rows} == {CORPUS_NAME, "other-corpus"}
    for row in rows:
        assert row["ref"].startswith(f"atif://{row['corpus']}/{row['session_id']}#")
    later = sorted((row["corpus"], row["step_id"]) for row in rows if row["session_id"] == LATER)
    assert later == [("other-corpus", 1), (CORPUS_NAME, 1), (CORPUS_NAME, 3)]


# ---------------------------------------------------------------------------
# No index to rank
# ---------------------------------------------------------------------------


class TestNoTextIndex:
    def test_without_a_lake_the_error_names_the_free_command(
        self, built: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        corpus, _ = built
        # The autouse fixture points the lake at an empty directory of this test's own.
        with pytest.raises(SystemExit) as excinfo:
            search("walrus", corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["no_text_index"] == 2
        error = json.loads(capsys.readouterr().err)["error"]
        assert error["kind"] == "no_text_index"
        assert str(tmp_path) in error["message"]
        assert "`atif-sql materialize`" in error["hint"]
        assert "`atif-sql lake rebuild`" in error["hint"]
        assert "embed" not in error["hint"]

    def test_a_lake_built_without_the_index_says_so_and_a_rebuild_builds_it(
        self,
        built: tuple[Path, Path],
        isolated_lake: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        corpus, _ = built
        _quiet(rebuild, corpus_root=[corpus], text_index=False, fmt=OutputFormat.JSON)
        assert not TextIndexLayout.under(isolated_lake).text_dir.exists()
        with pytest.raises(SystemExit) as excinfo:
            search("walrus", corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == 2
        capsys.readouterr()
        lake_status(fmt=OutputFormat.JSON)
        assert json.loads(capsys.readouterr().out)["text_search"] == "no_index"
        # `materialize` builds it too, with nothing to convert: TestReports pins that
        # (`test_materialize_reports_what_it_left_the_index_as`).
        _quiet(rebuild, corpus_root=[corpus], fmt=OutputFormat.JSON)
        search("walrus", k=1, corpus_root=corpus, fmt=OutputFormat.JSON)
        assert len(json.loads(capsys.readouterr().out)["hits"]) == 1

    def test_a_machine_without_the_extension_is_told_what_works_there(
        self,
        built: tuple[Path, Path],
        isolated_lake: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The state such a machine is in: a lake, no extension, and so no index.

        The hint to run ``materialize`` would loop there (it builds nothing
        without the extension), so the error names ``find``, and the command
        that fetches the extension.
        """
        corpus, _ = built
        _quiet(rebuild, corpus_root=[corpus], text_index=False, fmt=OutputFormat.JSON)
        assert not TextIndexLayout.under(isolated_lake).exists()
        monkeypatch.setattr(duck_text_search, "lance_extension_installed", _lance_absent)
        for run in (
            lambda: search("walrus", corpus_root=corpus, fmt=OutputFormat.JSON),
            lambda: query(
                "SELECT * FROM search_text('walrus', 3)", corpus_root=corpus, fmt=OutputFormat.JSON
            ),
        ):
            with pytest.raises(SystemExit) as excinfo:
                run()
            assert excinfo.value.code == 2
            error = json.loads(capsys.readouterr().err)["error"]
            assert error["kind"] == "no_text_index"
            assert "lance extension is not installed" in error["message"]
            assert "none can be built" in error["message"]
            assert "`atif-sql find` searches without an index and works here" in error["hint"]
            assert "`atif-sql embed --install-extension`" in error["hint"]
            assert not error["hint"].startswith("`atif-sql materialize`")

    def test_an_index_whose_extension_went_missing_says_the_same(
        self,
        built: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        corpus, lake_root = built
        monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
        monkeypatch.setattr(duck_text_search, "lance_extension_installed", _lance_absent)
        with pytest.raises(SystemExit) as excinfo:
            search("walrus", corpus_root=corpus, fmt=OutputFormat.JSON)
        assert excinfo.value.code == 2
        error = json.loads(capsys.readouterr().err)["error"]
        assert error["kind"] == "no_text_index"
        assert "cannot be read" in error["message"]
        assert "`atif-sql embed --install-extension`" in error["hint"]
        assert "`atif-sql find`" in error["hint"]

    def test_an_index_behind_the_lake_still_answers_and_says_so(
        self,
        built: tuple[Path, Path],
        isolated_lake: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        corpus, _ = built
        _quiet(rebuild, corpus_root=[corpus], fmt=OutputFormat.JSON)
        # A lake write that carries no text index, as a writer from before the index would.
        DuckLakeSessionSink(LakeLayout(isolated_lake)).sync_sessions(
            corpus_root=corpus, agent="claude-code", session_ids=[WORK]
        )
        warnings: list[str] = []
        sink_id = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            search("walrus", k=1, corpus_root=corpus, fmt=OutputFormat.JSON)
            assert len(json.loads(capsys.readouterr().out)["hits"]) == 1
            assert any("search: the text index is behind the lake" in line for line in warnings)
            # The same ranking through `query` says the same thing.
            warnings.clear()
            query(
                "SELECT count(*) AS n FROM search_text('walrus', 1)",
                corpus_root=corpus,
                fmt=OutputFormat.JSON,
            )
            assert json.loads(capsys.readouterr().out) == [{"n": 1}]
            assert any("query: the text index is behind the lake" in line for line in warnings)
            # A statement that does not call the macro has nothing to be behind.
            warnings.clear()
            query("SELECT 1 AS n", corpus_root=corpus, fmt=OutputFormat.JSON)
            capsys.readouterr()
            assert not any("text index" in line for line in warnings)
        finally:
            logger.remove(sink_id)
        status(corpus_root=corpus, source_root=corpus, fmt=OutputFormat.JSON)
        report = json.loads(capsys.readouterr().out)
        assert report["text_search"] == "behind"
        assert report["text_index"]["corpus_passages"] > 0


# ---------------------------------------------------------------------------
# The candidate pool, and what the statement is given
# ---------------------------------------------------------------------------

_MACRO_COLUMNS = (
    "session_id",
    "step_id",
    "ts",
    "source",
    "matched_in",
    "tool_name",
    "score",
    "kind",
    "snippet",
    "corpus",
    "candidates",
)


class _Recorder:
    """A stand-in connection: ``search_text`` over passages, the first ``long`` of one step."""

    def __init__(self, long: int, others: int) -> None:
        #: The step each matching passage belongs to, best passage first.
        self.passages = [0] * long + list(range(1, others + 1))
        self.calls: list[list[Any]] = []
        self._rows: list[tuple[Any, ...]] = []
        self.description = [(name,) for name in _MACRO_COLUMNS]

    @property
    def pools(self) -> list[int]:
        return [int(params[7]) for params in self.calls]

    def execute(self, sql: str, params: list[Any]) -> _Recorder:
        assert "search_text" in sql
        self.calls.append(list(params))
        top_k, pool = int(params[1]), int(params[7])
        held = self.passages[:pool]
        steps = list(dict.fromkeys(held))[:top_k]
        self._rows = [
            (
                "s",
                step,
                None,
                "agent",
                "message",
                None,
                1.0 / (rank + 1),
                "interactive",
                "t",
                "c",
                len(held),
            )
            for rank, step in enumerate(steps)
        ]
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


def _request(k: int, kinds: KindScope | None = None) -> SearchRequest:
    return SearchRequest(
        mode=SearchMode.LEXICAL,
        query="walrus",
        k=k,
        surfaces=None,
        since=None,
        until=None,
        session=None,
        kinds=kinds or KindScope(),
    )


class TestCandidatePool:
    def test_a_pool_that_is_not_filled_is_read_once(self) -> None:
        con = _Recorder(long=3, others=40)
        _, rows, pool = lexical_rows(con, _request(5), corpus="c")
        assert con.pools == [100]
        assert len(rows) == 5
        assert (pool.asked, pool.returned, pool.cut_short) == (100, 43, False)

    def test_one_long_step_that_fills_the_pool_makes_it_ask_for_more(self) -> None:
        """500 passages of one step come first; the other steps are found two pools later."""
        con = _Recorder(long=500, others=13)
        _, rows, pool = lexical_rows(con, _request(10), corpus="c")
        assert con.pools == [100, 100 * POOL_GROWTH, 100 * POOL_GROWTH**2]
        assert [row[1] for row in rows] == list(range(10))
        assert not pool.cut_short

    def test_fewer_steps_than_k_in_a_pool_that_was_not_full_is_everything(self) -> None:
        con = _Recorder(long=150, others=2)
        _, rows, pool = lexical_rows(con, _request(10), corpus="c")
        assert con.pools == [100, 400]
        assert len(rows) == 3
        assert not pool.cut_short

    def test_the_largest_pool_is_the_last_and_the_output_says_more_may_match(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        con = _Recorder(long=MAX_POOL * 2, others=5)
        request = _request(10)
        columns, rows, pool = lexical_rows(con, request, corpus="c")
        assert con.pools[-1] == MAX_POOL
        assert con.pools == sorted(set(con.pools))
        assert len(rows) == 1
        assert pool.cut_short
        ranking = RANKINGS[SearchMode.LEXICAL]
        emit_hits(request, columns, rows, OutputFormat.JSON, ranking=ranking, pool=pool)
        assert json.loads(capsys.readouterr().out)["more"] is True
        emit_hits(request, columns, rows, OutputFormat.TABLE, ranking=ranking, pool=pool)
        last = capsys.readouterr().out.splitlines()[-1]
        assert f"the best {MAX_POOL} passages belong to 1 step, and more may match" in last

    @pytest.mark.parametrize(
        ("kinds", "left_out"),
        [
            (KindScope(), None),
            (KindScope(excluded=("turn_audit",)), ["turn_audit"]),
            (KindScope(only=("interactive",)), ["one_shot_job", "turn_audit", ""]),
            (KindScope(only=("turn_audit", "one_shot_job")), ["interactive", ""]),
        ],
    )
    def test_the_kinds_left_out_go_to_the_index_and_not_to_a_filter_after_it(
        self, kinds: KindScope, left_out: list[str] | None
    ) -> None:
        """Asking for kinds by name leaves out the sessions with no kind (``''``) too."""
        con = _Recorder(long=1, others=20)
        lexical_rows(con, _request(5, kinds), corpus="c")
        assert [params[6] for params in con.calls] == [left_out]
        assert con.pools == [100]


def test_the_two_lance_stores_keep_their_old_versions_as_long() -> None:
    """atif-duck cannot import atif-embed, so the two numbers are held together here."""
    from atif_duck.infrastructure.text_index import TEXT_VERSION_RETENTION_SECONDS
    from atif_embed.infrastructure.lance_store import VERSION_RETENTION_SECONDS

    assert TEXT_VERSION_RETENTION_SECONDS == VERSION_RETENTION_SECONDS


# ---------------------------------------------------------------------------
# The other commands' reports
# ---------------------------------------------------------------------------


def _json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def _dataset_files(dataset: Path) -> list[tuple[str, int]]:
    """Every file of a Lance dataset with its size: versions, fragments and index alike."""
    return sorted(
        (str(path.relative_to(dataset)), path.stat().st_size)
        for path in dataset.rglob("*")
        if path.is_file()
    )


#: A first statement that calls the macro, so the connection loads the lance extension.
_LOADS_LANCE = "SELECT count(*) FROM search_text('walrus', 1); "

#: Statements that reach a Lance dataset without the catalog. ``{dataset}`` is the text index.
_LANCE_REACHES: tuple[str, ...] = (
    # The extension's maintenance functions, which run from a SELECT.
    "SELECT * FROM __lance_cleanup_old_versions('{dataset}', '')",
    "SELECT * FROM __lance_compact_files('{dataset}', '')",
    "SELECT * FROM __lance_optimize_index('{dataset}', 'text_idx', '')",
    "SELECT * FROM __lance_set_auto_cleanup('{dataset}', 1, '1 second', 0, true)",
    "SELECT * FROM __lance_show_auto_cleanup('{dataset}')",
    # Its readers, called directly.
    "SELECT count(*) FROM __lance_scan('{dataset}')",
    "SELECT * FROM lance_fts('{dataset}', 'text', 'walrus', k = 1)",
    # The same names in other spellings: case, quotes, a comment, line breaks, a schema.
    "SELECT * FROM __LANCE_CLEANUP_OLD_VERSIONS('{dataset}', '')",
    """SELECT * FROM "__lance_compact_files"('{dataset}', '')""",
    """SELECT * FROM "__Lance_Compact_Files"('{dataset}', '')""",
    "SELECT * FROM __lance_compact_files /* a gap */ ('{dataset}', '')",
    "SELECT * FROM\n\t__lance_compact_files\n(\n'{dataset}', '')",
    "SELECT * FROM main.__lance_compact_files('{dataset}', '')",
    # Nested, and inside the statements that are not a SELECT.
    "WITH scanned AS (SELECT * FROM __lance_scan('{dataset}')) SELECT count(*) FROM scanned",
    "SELECT (SELECT count(*) FROM __lance_scan('{dataset}')) AS n",
    "CREATE TABLE kept AS SELECT * FROM __lance_compact_files('{dataset}', '')",
    "CREATE MACRO compact() AS TABLE (SELECT * FROM __lance_compact_files('{dataset}', ''))",
    "CALL __lance_compact_files('{dataset}', '')",
    # SQL built at run time, which would name nothing the gate can read.
    "SELECT * FROM query('SELECT * FROM __lance_' || 'show_auto_cleanup(''{dataset}'')')",
    """SELECT * FROM "QUERY"('SELECT 1')""",
    "SELECT * FROM query /* a gap */ ('SELECT 1')",
    "SELECT * FROM query_table('duckdb_' || 'tables')",
    "SELECT * FROM json_execute_serialized_sql(json_serialize_sql('SELECT 1'))",
    "CREATE TABLE kept AS SELECT * FROM query('SELECT 1')",
    # The dataset by its path, which the extension reads whatever the file allowlist says.
    "SELECT count(*) FROM '{dataset}'",
    """SELECT count(*) FROM "{dataset}" """,
    "SELECT count(*) FROM '{dataset}/'",
    "FROM '{dataset}' LIMIT 1",
    "DESCRIBE '{dataset}'",
    "SUMMARIZE '{dataset}'",
    "SELECT * FROM (SELECT count(*) FROM '{dataset}')",
    "SELECT count(*) FROM search_text('walrus', 1) JOIN '{dataset}' AS stored ON true",
    "CREATE TABLE kept AS SELECT * FROM '{dataset}'",
    "CREATE VIEW seen AS SELECT * FROM '{dataset}'",
    "EXPLAIN ANALYZE SELECT count(*) FROM '{dataset}'",
    "INSERT INTO '{dataset}' SELECT * FROM '{dataset}' LIMIT 1",
    "DELETE FROM '{dataset}' WHERE true",
    "UPDATE '{dataset}' SET text = 'x'",
    # An attached store's catalog.
    "DELETE FROM lance_store.main.embeddings",
    "SELECT count(*) FROM LANCE_STORE.main.embeddings",
)


class TestReports:
    def test_rebuild_status_verify_and_compact_report_the_index(
        self, built: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        corpus, _ = built
        rebuild(corpus_root=[corpus], fmt=OutputFormat.JSON)
        rebuilt = _json(capsys)["text_index"]
        assert (rebuilt["state"], rebuilt["rebuilt"]) == ("current", True)
        assert rebuilt["passages"] > 0

        lake_status(fmt=OutputFormat.JSON)
        lake_report = _json(capsys)
        assert lake_report["text_search"] == "ready"
        assert lake_report["text_index"]["passages"] == rebuilt["passages"]
        assert lake_report["text_index"]["passages_by_corpus"] == {CORPUS_NAME: rebuilt["passages"]}

        status(corpus_root=corpus, source_root=corpus, fmt=OutputFormat.JSON)
        report = _json(capsys)
        assert report["text_search"] == "ready"
        assert report["text_index"]["corpus_passages"] == rebuilt["passages"]

        verify(fmt=OutputFormat.JSON)
        verified = _json(capsys)
        assert verified["clean"] is True
        assert verified["text_index"]["clean"] is True
        assert verified["text_index"]["corpora"] == [{"corpus": CORPUS_NAME, "sessions": 4}]

        compact(fmt=OutputFormat.JSON)
        assert _json(capsys)["text_index"]["state"] == "current"

    def test_the_human_reports_have_a_text_line(
        self, built: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        corpus, _ = built
        rebuild(corpus_root=[corpus], fmt=OutputFormat.TABLE)
        assert "text index: current (" in capsys.readouterr().out
        lake_status(fmt=OutputFormat.TABLE)
        assert "text search:  ready  (" in capsys.readouterr().out
        status(corpus_root=corpus, source_root=corpus, fmt=OutputFormat.TABLE)
        assert "text search:  ready  (" in capsys.readouterr().out
        verify(fmt=OutputFormat.TABLE)
        assert "text index: clean  (ready)" in capsys.readouterr().out
        compact(fmt=OutputFormat.TABLE)
        assert "text index: current (" in capsys.readouterr().out

    def test_no_text_index_skips_the_index_and_says_null(
        self, built: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        corpus, _ = built
        rebuild(corpus_root=[corpus], text_index=False, fmt=OutputFormat.JSON)
        assert _json(capsys)["text_index"] is None
        verify(fmt=OutputFormat.JSON)
        verified = _json(capsys)
        assert verified["clean"] is True
        assert verified["text_index"]["state"] == "no_index"
        assert verified["text_index"]["compared"] is False

    def test_verify_exits_65_when_the_index_differs_from_the_lake(
        self,
        built: tuple[Path, Path],
        isolated_lake: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import duckdb

        corpus, _ = built
        _quiet(rebuild, corpus_root=[corpus], fmt=OutputFormat.JSON)
        con = duckdb.connect()
        con.execute("LOAD lance")
        con.execute(
            f"ATTACH '{TextIndexLayout.under(isolated_lake).text_dir}' AS tampered (TYPE LANCE)"
        )
        con.execute("DELETE FROM tampered.main.passages WHERE session_id = ?", [JOB])
        con.close()
        with pytest.raises(SystemExit) as excinfo:
            verify(fmt=OutputFormat.JSON)
        assert excinfo.value.code == EXIT_CODES["lake_mismatch"]
        verified = _json(capsys)
        assert verified["clean"] is False
        # The lake itself agrees with its artifacts; the difference is the index's.
        assert verified["mismatched_sessions"] == 0
        assert verified["text_index"]["mismatched_sessions"] == 1
        assert "`atif-sql lake rebuild` rebuilds the index" in verified["text_index"]["repair"]
        assert verified["text_index"]["mismatches"] == [
            {"corpus": CORPUS_NAME, "session_id": JOB, "lake_passages": 2, "stored_passages": 0}
        ]

    def test_materialize_reports_what_it_left_the_index_as(
        self,
        tmp_path: Path,
        isolated_lake: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from cli_fixtures import write_synthetic_session

        source = tmp_path / "projects"
        corpus = tmp_path / "corpus"
        write_synthetic_session(source, "61111111-1111-1111-1111-111111111111")

        def run(**flags: Any) -> dict[str, Any]:
            materialize(
                source_root=source, corpus_root=corpus, workers=1, fmt=OutputFormat.JSON, **flags
            )
            return _json(capsys)

        # No lake yet: nothing to index.
        assert run()["text_index"] is None
        _quiet(rebuild, corpus_root=[corpus], text_index=False, fmt=OutputFormat.JSON)
        # The first pass over a lake with no index builds it, with nothing to convert.
        first = run()
        assert (first["materialized"], first["lake_synced"]) == (0, 0)
        assert (first["text_index"]["state"], first["text_index"]["rebuilt"]) == ("current", True)
        # A pass that converts a session replaces that session's passages.
        write_synthetic_session(source, "62222222-2222-2222-2222-222222222222")
        second = run()
        assert second["lake_synced"] == 1
        assert second["text_index"]["state"] == "current"
        assert second["text_index"]["passages"] > first["text_index"]["passages"]
        assert run(lake=False)["text_index"] is None
        # A failed index write leaves the pass as it was and says the index is behind.
        from atif_duck.infrastructure import text_index as duck_text_index

        def broken(_rules: object) -> str:
            return "SELECT * FROM no_such_table"

        monkeypatch.setattr(duck_text_index, "insert_sessions_sql", broken)
        write_synthetic_session(source, "63333333-3333-3333-3333-333333333333")
        failed = run()
        assert (failed["failed"], failed["lake_synced"], failed["lake_pending"]) == (0, 1, 0)
        assert failed["text_index"]["state"] == "behind"
        assert "no_such_table" in failed["text_index"]["error"]
        assert isolated_lake.is_dir()
        monkeypatch.undo()
        monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(isolated_lake))
        caught_up = run()
        assert caught_up["text_index"]["state"] == "current"
        assert caught_up["text_index"]["sessions_replaced"] == 1

    def test_an_error_of_any_kind_in_the_end_of_pass_sync_never_fails_the_pass(
        self,
        tmp_path: Path,
        isolated_lake: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A ``ValueError`` is outside what the writer itself catches; the command still reports."""
        from cli_fixtures import write_synthetic_session

        from atif_duck.infrastructure import text_index as duck_text_index

        source = tmp_path / "projects"
        corpus = tmp_path / "corpus"
        write_synthetic_session(source, "64444444-4444-4444-4444-444444444444")
        materialize(source_root=source, corpus_root=corpus, workers=1, fmt=OutputFormat.JSON)
        capsys.readouterr()
        _quiet(rebuild, corpus_root=[corpus], fmt=OutputFormat.JSON)

        def planted(*_: object, **__: object) -> None:
            message = "planted in the end-of-pass sync"
            raise ValueError(message)

        monkeypatch.setattr(duck_text_index, "sync_text_index", planted)
        materialize(source_root=source, corpus_root=corpus, workers=1, fmt=OutputFormat.JSON)
        report = _json(capsys)
        assert report["failed"] == 0
        assert report["text_index"]["state"] == "behind"
        assert report["text_index"]["error"] == "ValueError: planted in the end-of-pass sync"
        monkeypatch.undo()
        monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(isolated_lake))
        materialize(source_root=source, corpus_root=corpus, workers=1, fmt=OutputFormat.JSON)
        assert _json(capsys)["text_index"]["state"] == "current"


# ---------------------------------------------------------------------------
# search_text from `query`, and what the sandbox does with the index
# ---------------------------------------------------------------------------


class TestQuery:
    @pytest.fixture
    def lake(self, built: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        corpus, lake_root = built
        monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
        monkeypatch.delenv("ATIF_SQL_EMBED_PROVIDER", raising=False)
        return corpus, TextIndexLayout.under(lake_root).dataset_path

    def _run(self, sql: str, corpus: Path, capsys: pytest.CaptureFixture[str]) -> Any:
        query(sql, corpus_root=corpus, fmt=OutputFormat.JSON)
        return _json(capsys)

    def _refused(
        self, sql: str, corpus: Path, capsys: pytest.CaptureFixture[str]
    ) -> tuple[int, dict[str, Any]]:
        with pytest.raises(SystemExit) as excinfo:
            query(sql, corpus_root=corpus, fmt=OutputFormat.JSON)
        captured = capsys.readouterr()
        assert captured.out == ""
        return int(excinfo.value.code or 0), json.loads(captured.err)["error"]

    def test_search_text_runs_in_the_sandbox_with_its_scope(
        self, lake: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        corpus, _ = lake
        rows = self._run(
            "SELECT session_id, step_id, matched_in FROM search_text("
            "'walrus importer', 3, surfaces := ['message'], since_ts := TIMESTAMP '2026-11-01')",
            corpus,
            capsys,
        )
        assert rows
        assert {(row["session_id"], row["matched_in"]) for row in rows} == {(LATER, "message")}

    def test_without_an_index_the_call_exits_2_and_names_the_command(
        self, built: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        corpus, _ = built
        code, error = self._refused("SELECT * FROM search_text('walrus', 3)", corpus, capsys)
        assert (code, error["kind"]) == (2, "no_text_index")
        assert error["message"].startswith("search_text: there is no text index at ")
        assert "`atif-sql materialize`" in error["hint"]

    @pytest.mark.parametrize(
        "statement",
        [
            "CREATE INDEX extra_idx ON '{dataset}' (text) USING INVERTED",
            "DROP INDEX text_idx ON '{dataset}'",
            "ALTER INDEX text_idx ON '{dataset}' OPTIMIZE",
            "OPTIMIZE '{dataset}'",
            "VACUUM LANCE '{dataset}' WITH (older_than_seconds = 0)",
            "SHOW INDEXES ON '{dataset}'",
        ],
    )
    def test_the_gate_refuses_lances_index_and_maintenance_statements(
        self, lake: tuple[Path, Path], capsys: pytest.CaptureFixture[str], statement: str
    ) -> None:
        """With the extension loaded these parse, as ``EXTENSION`` statements, and none runs."""
        corpus, dataset = lake
        before = _dataset_files(dataset)
        # The first statement calls the macro, which is what loads the extension.
        sql = _LOADS_LANCE + statement.format(dataset=dataset)
        code, error = self._refused(sql, corpus, capsys)
        assert (code, error["kind"]) == (70, "sandbox_refused")
        assert "EXTENSION" in error["message"]
        assert _dataset_files(dataset) == before

    @pytest.mark.parametrize(
        "statement",
        [
            "OPTIMIZE '{dataset}'",
            "OPTIMIZE '{dataset}' -- search_text",
            "SELECT 'search_text' AS word; OPTIMIZE '{dataset}'",
        ],
    )
    def test_a_statement_that_does_not_call_the_macro_never_loads_the_extension(
        self, lake: tuple[Path, Path], capsys: pytest.CaptureFixture[str], statement: str
    ) -> None:
        """Lance's statements are its parser's: where they do not parse, it is not loaded.

        A comment or a string that says ``search_text`` is not a call.
        """
        corpus, dataset = lake
        code, error = self._refused(statement.format(dataset=dataset), corpus, capsys)
        assert (code, error["kind"]) == (64, "parse_error")

    @pytest.mark.parametrize(
        "statement",
        ["COPY (SELECT 1) TO '{dataset}' (FORMAT lance)", "ATTACH '{dataset}' AS t (TYPE LANCE)"],
    )
    def test_copy_and_attach_are_refused_as_kinds(
        self, lake: tuple[Path, Path], capsys: pytest.CaptureFixture[str], statement: str
    ) -> None:
        corpus, dataset = lake
        before = _dataset_files(dataset)
        sql = _LOADS_LANCE + statement.format(dataset=dataset)
        code, error = self._refused(sql, corpus, capsys)
        assert (code, error["kind"]) == (70, "sandbox_refused")
        assert _dataset_files(dataset) == before

    @pytest.mark.parametrize("statement", _LANCE_REACHES)
    @pytest.mark.parametrize("loaded", [False, True], ids=["extension not loaded", "loaded"])
    def test_no_statement_reaches_a_lance_dataset_but_through_the_catalog(
        self,
        lake: tuple[Path, Path],
        capsys: pytest.CaptureFixture[str],
        statement: str,
        loaded: bool,
    ) -> None:
        """Each of these read, compacted, re-indexed or cleaned a dataset from ``query``, or would.

        The maintenance functions ran from a ``SELECT`` and committed: one
        removed every old version of the live index. The gate refuses the
        statement before anything runs, whether or not the extension is
        loaded, and the dataset's files are as they were.
        """
        corpus, dataset = lake
        before = _dataset_files(dataset)
        sql = (_LOADS_LANCE if loaded else "") + statement.format(dataset=dataset)
        code, error = self._refused(sql, corpus, capsys)
        assert (code, error["kind"]) == (70, "sandbox_refused"), error
        assert "search_text(...)" in error["hint"]
        assert _dataset_files(dataset) == before

    @pytest.mark.parametrize(
        ("statement", "expected"),
        [
            # A string that is a value, in a plain SELECT, is not a table.
            ("SELECT count(*) AS n FROM search_text('passages.lance walrus', 2)", [{"n": 2}]),
            (
                "SELECT count(*) AS n FROM search_text('walrus', 2) WHERE snippet <> '.lance'",
                [{"n": 2}],
            ),
            # Names that only look like the refused ones, and mentions that are not names.
            (
                "SELECT 1 AS balance, 'lance_fts' AS word, '__lance_scan(''x'')' AS t -- query(",
                [{"balance": 1, "word": "lance_fts", "t": "__lance_scan('x')"}],
            ),
            ("SELECT query FROM (SELECT 7 AS query) /* query('x') */", [{"query": 7}]),
            ("CREATE TABLE notes AS SELECT 1 AS n; SELECT n FROM notes", [{"n": 1}]),
        ],
    )
    def test_what_the_gate_leaves_alone(
        self,
        lake: tuple[Path, Path],
        capsys: pytest.CaptureFixture[str],
        statement: str,
        expected: list[dict[str, Any]],
    ) -> None:
        corpus, _ = lake
        assert self._run(statement, corpus, capsys) == expected

    def test_a_string_with_a_lance_path_outside_a_plain_select_is_refused_as_a_table_would_be(
        self, lake: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """DuckDB serializes a SELECT's parse tree and no other statement's, so there the gate is strict."""
        corpus, _ = lake
        code, error = self._refused(
            "CREATE TABLE notes AS SELECT 'passages.lance' AS name", corpus, capsys
        )
        assert (code, error["kind"]) == (70, "sandbox_refused")
        assert "not a plain SELECT" in error["message"]


def test_every_function_the_lance_extension_adds_is_a_name_the_gate_refuses() -> None:
    """A new build of the extension that adds a function under another name fails here."""
    import duckdb

    from atif_cli.app import _LANCE_NAME, _RUNTIME_SQL_FUNCTIONS

    def functions(con: duckdb.DuckDBPyConnection) -> set[str]:
        rows = con.execute("SELECT DISTINCT function_name FROM duckdb_functions()").fetchall()
        return {str(row[0]) for row in rows}

    con = duckdb.connect()
    try:
        before = functions(con)
        con.execute("LOAD lance")
        added = functions(con) - before
    finally:
        con.close()
    assert {"lance_fts", "__lance_compact_files", "__lance_cleanup_old_versions"} <= added
    assert sorted(name for name in added if not _LANCE_NAME.fullmatch(name.casefold())) == []
    # The functions that run SQL built at run time exist under these names.
    assert before >= _RUNTIME_SQL_FUNCTIONS
