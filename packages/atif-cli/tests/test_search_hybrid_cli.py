# SPDX-License-Identifier: Apache-2.0

"""``atif-sql search --mode hybrid``: the fused ranking through the command, and when a search embeds.

The corpus is synthetic and so are the vectors. Each embedded step message
is given a direction by hand, and the query's vector comes from a stand-in
for ``embed_query`` that maps a query text to a direction, so no model is
loaded and every rank is known. The stand-in records its calls: several
tests are about a search that must NOT embed.

What is pinned here:

* ``hybrid`` keeps an exact identifier first (in a tool result, where the
  dense ranking cannot read), keeps the lexical ranking's best hit first
  when few steps have vectors, ranks a step both rankings found above an
  otherwise equal one, returns a paraphrase only the dense ranking finds
  where the lexical ranking found little, and comes back empty when nothing
  holds the words and nothing is close: the similarity floor;
* an ``--in`` that leaves ``message`` out leaves the dense ranking out, and
  the query is not embedded;
* a search embeds its query only when ``hybrid`` or ``dense`` is the mode,
  by the flag or by ``ATIF_SQL_SEARCH_MODE``, and the default is neither;
* the statement gate still refuses a lance name on a connection that has
  ``hybrid_search`` registered.

The fusion itself is pinned in atif-duck (``test_fusion.py``,
``test_hybrid_search.py``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
from test_search_cli import _call, _quiet, _step, _write

from atif_cli.app import query, search
from atif_cli.errors import EXIT_CODES
from atif_cli.lake import rebuild
from atif_cli.output import OutputFormat
from atif_cli.search_text import (
    EMBEDDING_MODES,
    HIT_COLUMNS,
    HYBRID_HIT_COLUMNS,
    NO_DENSE_ARM,
    RANKINGS,
    SEARCH_MODE_ENV,
    SearchMode,
    resolve_mode,
)
from atif_duck.infrastructure.hybrid_search import EMBEDDED_MESSAGE_MIN_CHARS
from atif_duck.infrastructure.text_index import TextIndexLayout
from atif_embed.infrastructure.corpus_text_rows import MIN_TEXT_CHARS
from atif_embed.infrastructure.providers import HYBRID_SIM_FLOORS
from atif_embed.infrastructure.settings import EmbedSettings

pytestmark = pytest.mark.integration

HEAP = "60000000-0000-0000-0000-000000000001"
QUOTA = "60000000-0000-0000-0000-000000000002"
CACHE = "60000000-0000-0000-0000-000000000003"
AUDIT = "60000000-0000-0000-0000-000000000004"
TWIN_A = "60000000-0000-0000-0000-000000000005"
TWIN_B = "60000000-0000-0000-0000-000000000006"

#: One day per session, so every step has a source uuid of its own.
_DAYS = {
    HEAP: "2026-10-01",
    QUOTA: "2026-10-02",
    CACHE: "2026-10-03",
    AUDIT: "2026-10-04",
    TWIN_A: "2026-10-05",
    TWIN_B: "2026-10-06",
}

_SAID = "The cache invalidation bug came from a stale key in the cache layer."
_TWIN = "The uploader gives up after three attempts and reports the last error."

#: A question that shares no word with the step that answers it.
NO_SHARED_WORD = "jvm crashes oom killer"
#: A question that shares no word with any step, about nothing any step is near.
ABOUT_NOTHING = "sourdough starter hydration"
IDENTIFIER = "ERR_QUOTA_4471"
CACHE_QUESTION = "cache invalidation bug stale key"
CACHE_WORDS = "cache layer keys"
TWIN_QUESTION = "uploader attempts error"

#: Directions, as the first coordinates of a vector: a query the stand-in
#: maps to one of them has the steps given that direction as its nearest.
MEMORY, BILLING, CACHING, ELSEWHERE, RETRIES, NOWHERE = 0, 1, 2, 3, 4, 5

#: What the stand-in embedder answers for a query text; anything else points elsewhere.
QUERY_DIRECTIONS = {
    NO_SHARED_WORD: MEMORY,
    IDENTIFIER: BILLING,
    CACHE_QUESTION: CACHING,
    CACHE_WORDS: CACHING,
    TWIN_QUESTION: RETRIES,
    # No stored vector has a share of this direction.
    ABOUT_NOTHING: NOWHERE,
}


def _vector(dim: int, direction: int, lean: float = 0.0) -> list[float]:
    """A ``dim``-wide vector along ``direction``, leaning ``lean`` toward :data:`ELSEWHERE`."""
    vector = [0.0] * dim
    vector[direction] += 1.0 - lean
    vector[ELSEWHERE] += lean
    return vector


def _uuid(session_id: str, step: int) -> str:
    return f"s-{_DAYS[session_id]}-{step}"


def _build_corpus(root: Path) -> Path:
    _write(
        root,
        HEAP,
        [
            _step(1, _DAYS[HEAP], "user", "Why does the nightly build stop halfway?"),
            _step(2, _DAYS[HEAP], "agent", "Raised the heap ceiling for the compiler daemon."),
            _step(3, _DAYS[HEAP], "user", "Good, keep it."),
        ],
    )
    # The identifier is in a tool result only. The messages around it hold one
    # of its words and have vectors near the query's.
    _write(
        root,
        QUOTA,
        [
            _step(1, _DAYS[QUOTA], "user", "The billing export keeps hitting its quota overnight."),
            _step(
                2,
                _DAYS[QUOTA],
                "agent",
                "Checking the last run of the export.",
                **_call(
                    "toolu_q1", "Bash", {"command": "tail export.log"}, "fatal: ERR_QUOTA_4471"
                ),
            ),
            _step(3, _DAYS[QUOTA], "user", "It went over its quota; raise the limit, please."),
        ],
    )
    _write(
        root,
        CACHE,
        [
            _step(1, _DAYS[CACHE], "user", "What was wrong with the cache layer last week?"),
            _step(2, _DAYS[CACHE], "agent", _SAID),
            # The best hit for the cache words, and it has no vector.
            _step(
                3, _DAYS[CACHE], "agent", "Cache cache cache: the cache layer and its cache keys."
            ),
            _step(4, _DAYS[CACHE], "agent", "An unrelated remark about the weather."),
            _step(5, _DAYS[CACHE], "user", "Thanks."),
        ],
    )
    _write(
        root,
        AUDIT,
        [
            _step(
                1,
                _DAYS[AUDIT],
                "user",
                f"You are auditing an agent turn for integrity. Transcript: {_SAID}",
            ),
            _step(2, _DAYS[AUDIT], "agent", '{"ok": true}'),
        ],
    )
    # Two steps the lexical ranking cannot tell apart: the same sentence.
    for twin in (TWIN_A, TWIN_B):
        _write(
            root,
            twin,
            [
                _step(1, _DAYS[twin], "user", "How many times does the uploader try?"),
                _step(2, _DAYS[twin], "agent", _TWIN),
            ],
        )
    return root


def _write_store(corpus: Path, provider: str) -> Path:
    """Write the corpus's embeddings store as ``provider`` would have: its directory, model and width."""
    import pyarrow as pa

    settings = EmbedSettings(embed_provider=provider)  # type: ignore[arg-type]
    model, dim = settings.expected_embedding_identity()
    store = settings.resolve_lance_uri(corpus)
    rows = [
        (_uuid(HEAP, 1), _vector(dim, MEMORY, 0.3)),
        (_uuid(HEAP, 2), _vector(dim, MEMORY)),
        (_uuid(QUOTA, 1), _vector(dim, BILLING, 0.2)),
        (_uuid(QUOTA, 3), _vector(dim, BILLING, 0.1)),
        (_uuid(CACHE, 1), _vector(dim, CACHING, 0.4)),
        (_uuid(CACHE, 2), _vector(dim, CACHING, 0.2)),
        (_uuid(CACHE, 4), _vector(dim, CACHING)),
        (_uuid(AUDIT, 1), _vector(dim, CACHING, 0.1)),
        (_uuid(TWIN_A, 2), _vector(dim, ELSEWHERE)),
        (_uuid(TWIN_B, 2), _vector(dim, RETRIES)),
    ]
    table = pa.table(
        {
            "uuid": [uuid for uuid, _ in rows],
            "model": [model] * len(rows),
            "dim": pa.array([dim] * len(rows), type=pa.int32()),
            "embedding": pa.array([vector for _, vector in rows], type=pa.list_(pa.float32(), dim)),
            "embedded_at": pa.array(
                [datetime.now(UTC)] * len(rows), type=pa.timestamp("us", tz="UTC")
            ),
        }
    )
    store.mkdir(parents=True, exist_ok=True)
    writer = duckdb.connect(":memory:")
    try:
        writer.execute("SET TimeZone = 'UTC'")
        writer.execute("LOAD lance")
        quoted = "'" + str(store).replace("'", "''") + "'"
        writer.execute(f"ATTACH {quoted} AS fixture_store (TYPE LANCE)")
        writer.register("fixture_rows", table)
        writer.execute("CREATE TABLE fixture_store.main.embeddings AS SELECT * FROM fixture_rows")
    finally:
        writer.close()
    return store


class Embedder:
    """Stands in for ``embed_query``: a direction per query text, and a record of every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, text: str, *, settings: EmbedSettings) -> list[float]:
        self.calls.append((text, settings.embed_provider))
        _, dim = settings.expected_embedding_identity()
        return _vector(dim, QUERY_DIRECTIONS.get(text, ELSEWHERE))


def _never(*_: object, **__: object) -> Any:
    pytest.fail("a search that must not reach a provider built a client or loaded a model")


@pytest.fixture
def embedder(monkeypatch: pytest.MonkeyPatch) -> Embedder:
    for name in (
        "ATIF_SQL_CORPUS_ROOT",
        "ATIF_SQL_AGENT",
        "ATIF_SQL_EMBED_PROVIDER",
        "ATIF_SQL_LANCE_URI",
        "ATIF_SQL_GEMMA_VARIANT",
        SEARCH_MODE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    stand_in = Embedder()
    monkeypatch.setattr("atif_embed.application.embed.embed_query", stand_in)
    # Nothing in this file may build a Bedrock client or load the local model.
    monkeypatch.setattr("atif_embed.infrastructure.cohere_bedrock._build_bedrock_client", _never)
    monkeypatch.setattr("atif_embed.infrastructure.gemma_local.load_onnx_model", _never)
    return stand_in


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Path:
    """The corpus with a lake and its text index, and no embeddings store yet.

    It asks for ``embedder`` so that no test here can reach a real provider.
    """
    del embedder
    root = _build_corpus(tmp_path / "hybrid-corpus")
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(tmp_path / "lake"))
    monkeypatch.setenv("ATIF_SQL_CORPUS_BASE", str(tmp_path / "corpus-base"))
    _quiet(rebuild, corpus_root=[root], fmt=OutputFormat.JSON)
    return root


@pytest.fixture
def local(corpus: Path) -> Path:
    """The corpus with vectors from the local provider."""
    _write_store(corpus, "gemma")
    return corpus


def _answer(
    capsys: pytest.CaptureFixture[str], text: str, root: Path, **flags: Any
) -> dict[str, Any]:
    search(text, corpus_root=root, fmt=OutputFormat.JSON, **flags)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert list(payload) == ["query", "ranking", "more", "hits"]
    return payload


def _steps(payload: dict[str, Any]) -> list[tuple[str, int]]:
    return [(hit["session_id"], hit["step_id"]) for hit in payload["hits"]]


def _arms(payload: dict[str, Any]) -> dict[tuple[str, int], list[str]]:
    return {(hit["session_id"], hit["step_id"]): hit["arms"] for hit in payload["hits"]}


def _fails(
    capsys: pytest.CaptureFixture[str], text: str, root: Path, **flags: Any
) -> dict[str, Any]:
    with pytest.raises(SystemExit) as excinfo:
        search(text, corpus_root=root, fmt=OutputFormat.JSON, **flags)
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err.strip().splitlines()[-1])["error"]
    assert excinfo.value.code == EXIT_CODES[error["kind"]]
    return error


def test_the_shortest_embedded_message_is_one_number_in_both_packages() -> None:
    """atif-duck may not import atif-embed, so the macro's copy is held to the embedder's here."""
    assert EMBEDDED_MESSAGE_MIN_CHARS == MIN_TEXT_CHARS


# ---------------------------------------------------------------------------
# --mode hybrid: the ranking
# ---------------------------------------------------------------------------


class TestHybridRanking:
    def test_an_identifier_in_a_tool_result_stays_first_over_hits_that_have_vectors(
        self, local: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The two messages below it hold one of its words and are the dense ranking's first two."""
        lexical = _answer(capsys, IDENTIFIER, local, mode=SearchMode.LEXICAL)
        assert _steps(lexical)[0] == (QUOTA, 2)
        assert {(QUOTA, 1), (QUOTA, 3)} <= set(_steps(lexical)[1:])
        dense = _answer(capsys, IDENTIFIER, local, mode=SearchMode.DENSE, k=2)
        assert set(_steps(dense)) == {(QUOTA, 1), (QUOTA, 3)}
        hybrid = _answer(capsys, IDENTIFIER, local, mode=SearchMode.HYBRID)
        first = hybrid["hits"][0]
        assert (first["session_id"], first["step_id"]) == (QUOTA, 2)
        assert (first["arms"], first["matched_in"], first["sim"]) == (["lexical"], "results", None)
        assert _arms(hybrid)[QUOTA, 1] == _arms(hybrid)[QUOTA, 3] == ["lexical", "dense"]

    def test_with_vectors_for_a_few_steps_only_the_lexical_rankings_best_hit_stays_first(
        self, local: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The best hit for these words has no vector; the hits below it have vectors near the query."""
        lexical = _answer(capsys, CACHE_WORDS, local, mode=SearchMode.LEXICAL)
        assert _steps(lexical)[0] == (CACHE, 3)
        hybrid = _answer(capsys, CACHE_WORDS, local, mode=SearchMode.HYBRID)
        assert _steps(hybrid)[0] == (CACHE, 3)
        assert hybrid["hits"][0]["arms"] == ["lexical"]
        assert _arms(hybrid)[CACHE, 2] == _arms(hybrid)[CACHE, 1] == ["lexical", "dense"]
        # The lexical order holds among the lexical hits here: nothing with a vector passed one without.
        ranked = [step for step in _steps(hybrid) if "lexical" in _arms(hybrid)[step]]
        assert ranked == _steps(lexical)

    def test_of_two_hits_the_lexical_ranking_cannot_tell_apart_the_one_also_found_by_meaning_is_first(
        self, local: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        lexical = _answer(capsys, TWIN_QUESTION, local, mode=SearchMode.LEXICAL)
        assert _steps(lexical)[:2] == [(TWIN_A, 2), (TWIN_B, 2)]
        assert lexical["hits"][0]["score"] == lexical["hits"][1]["score"]
        hybrid = _answer(capsys, TWIN_QUESTION, local, mode=SearchMode.HYBRID)
        assert _steps(hybrid)[:2] == [(TWIN_B, 2), (TWIN_A, 2)]
        assert [hit["arms"] for hit in hybrid["hits"][:2]] == [["lexical", "dense"], ["lexical"]]

    def test_a_paraphrase_only_the_dense_ranking_finds_is_returned_and_marked_dense(
        self, local: Path, embedder: Embedder, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No step holds these words, so the lexical ranking has nothing and the places are free."""
        lexical = _answer(capsys, NO_SHARED_WORD, local, mode=SearchMode.LEXICAL)
        assert lexical["hits"] == []
        dense = _answer(capsys, NO_SHARED_WORD, local, mode=SearchMode.DENSE)
        assert _steps(dense)[0] == (HEAP, 2)
        hybrid = _answer(capsys, NO_SHARED_WORD, local, mode=SearchMode.HYBRID)
        assert _steps(hybrid) == [(HEAP, 2), (HEAP, 1)]
        top = hybrid["hits"][0]
        assert (top["arms"], top["score"], top["matched_in"]) == (["dense"], None, None)
        assert top["sim"] == pytest.approx(1.0)
        assert top["ref"] == f"atif://{local.name}/{HEAP}#2-2"
        assert [provider for _, provider in embedder.calls] == ["gemma", "gemma"]

    def test_a_question_about_nothing_comes_back_empty_where_dense_returns_its_nearest(
        self, local: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The similarity floor: a nearest step always exists, and it is not always a hit."""
        hybrid = _answer(capsys, ABOUT_NOTHING, local, mode=SearchMode.HYBRID)
        assert hybrid["hits"] == []
        dense = _answer(capsys, ABOUT_NOTHING, local, mode=SearchMode.DENSE)
        assert dense["hits"]
        assert max(hit["sim"] for hit in dense["hits"]) < HYBRID_SIM_FLOORS["gemma"]

    def test_excluded_kinds_are_left_out_of_both_rankings(
        self, local: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The audit quotes the sentence, and its vector is among the nearest."""
        default = _answer(capsys, CACHE_QUESTION, local, mode=SearchMode.HYBRID)
        assert AUDIT not in {hit["session_id"] for hit in default["hits"]}
        assert default["query"]["excluded_kinds"] == ["turn_audit"]
        everything = _answer(capsys, CACHE_QUESTION, local, mode=SearchMode.HYBRID, kind="all")
        audit = [hit for hit in everything["hits"] if hit["session_id"] == AUDIT]
        assert [(hit["step_id"], hit["arms"], hit["kind"]) for hit in audit] == [
            (1, ["lexical", "dense"], "turn_audit")
        ]


# ---------------------------------------------------------------------------
# --mode hybrid: what it says, what it needs, and when it does not embed
# ---------------------------------------------------------------------------


class TestHybridCommand:
    def test_the_answer_says_what_ran_with_which_provider_and_floor(
        self, local: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        answer = _answer(capsys, CACHE_QUESTION, local, mode=SearchMode.HYBRID, k=3)
        assert answer["ranking"].startswith("hybrid (gemma, on this machine, free): the lexical")
        assert "0.76 or more" in answer["ranking"]
        assert answer["query"]["mode"] == "hybrid"
        assert answer["query"]["in"] == ["message", "arguments", "results"]
        assert list(answer["hits"][0]) == [*HYBRID_HIT_COLUMNS, "ref"]
        search(
            CACHE_QUESTION, mode=SearchMode.HYBRID, k=1, corpus_root=local, fmt=OutputFormat.TABLE
        )
        table = capsys.readouterr().out.splitlines()
        assert table[-1].startswith(
            "(ranking: hybrid (gemma, on this machine, free); turn_audit sessions"
        )
        # A table and CSV write the arms as one cell.
        assert " lexical+dense " in table[2]
        search(CACHE_QUESTION, mode=SearchMode.HYBRID, k=1, corpus_root=local, fmt=OutputFormat.CSV)
        header, row = capsys.readouterr().out.splitlines()
        assert row.split(",")[header.split(",").index("arms")] == "lexical+dense"

    def test_under_cohere_the_ranking_says_the_query_embedding_is_paid_and_has_no_floor(
        self, corpus: Path, embedder: Embedder, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The stand-in answers for Cohere; the real command would call Amazon Bedrock here."""
        _write_store(corpus, "cohere")
        answer = _answer(capsys, ABOUT_NOTHING, corpus, mode=SearchMode.HYBRID, k=3)
        assert answer["ranking"].startswith(
            "hybrid (cohere, on Amazon Bedrock, one paid query embedding): "
        )
        assert "no similarity floor for this provider" in answer["ranking"]
        # With no floor the nearest steps come back, as they do in dense mode.
        assert len(answer["hits"]) == 3
        assert {tuple(hit["arms"]) for hit in answer["hits"]} == {("dense",)}
        assert embedder.calls == [(ABOUT_NOTHING, "cohere")]

    @pytest.mark.parametrize("surfaces", ["results", "arguments", "arguments,results"])
    def test_an_in_that_leaves_message_out_leaves_the_dense_ranking_out_and_embeds_nothing(
        self, local: Path, embedder: Embedder, surfaces: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The dense ranking reads messages only: no message hit for a scope without them."""
        text = "ERR_QUOTA_4471 tail export"
        lexical = _answer(capsys, text, local, mode=SearchMode.LEXICAL, surfaces=surfaces)
        hybrid = _answer(capsys, text, local, mode=SearchMode.HYBRID, surfaces=surfaces)
        assert hybrid["hits"]
        assert hybrid["ranking"] == f"lexical ({NO_DENSE_ARM}): {RANKINGS[SearchMode.LEXICAL]}"
        assert {hit["matched_in"] for hit in hybrid["hits"]} <= {"arguments", "results"}
        assert {tuple(hit["arms"]) for hit in hybrid["hits"]} == {("lexical",)}
        assert [list(hit) for hit in hybrid["hits"]] == [[*HYBRID_HIT_COLUMNS, "ref"]] * len(
            hybrid["hits"]
        )
        assert [{key: hit[key] for key in (*HIT_COLUMNS, "ref")} for hit in hybrid["hits"]] == (
            lexical["hits"]
        )
        assert hybrid["query"]["mode"] == "hybrid"
        assert embedder.calls == []
        search(
            text,
            mode=SearchMode.HYBRID,
            surfaces=surfaces,
            corpus_root=local,
            fmt=OutputFormat.TABLE,
        )
        assert (
            capsys.readouterr()
            .out.splitlines()[-1]
            .startswith(f"(ranking: lexical ({NO_DENSE_ARM})")
        )

    def test_an_in_that_names_message_keeps_the_dense_ranking(
        self, local: Path, embedder: Embedder, capsys: pytest.CaptureFixture[str]
    ) -> None:
        hybrid = _answer(
            capsys, IDENTIFIER, local, mode=SearchMode.HYBRID, surfaces="message,results"
        )
        assert hybrid["ranking"].startswith("hybrid (gemma")
        assert hybrid["query"]["in"] == ["message", "results"]
        assert _arms(hybrid)[QUOTA, 3] == ["lexical", "dense"]
        assert embedder.calls == [(IDENTIFIER, "gemma")]

    def test_a_scope_with_no_dense_ranking_needs_no_embeddings(
        self, corpus: Path, embedder: Embedder, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Nothing is embedded in this corpus, and the search has nothing to ask of a store."""
        hybrid = _answer(capsys, IDENTIFIER, corpus, mode=SearchMode.HYBRID, surfaces="results")
        assert _steps(hybrid) == [(QUOTA, 2)]
        assert embedder.calls == []

    def test_with_nothing_embedded_it_exits_as_dense_does_and_embeds_nothing(
        self, corpus: Path, embedder: Embedder, capsys: pytest.CaptureFixture[str]
    ) -> None:
        errors = [
            _fails(capsys, CACHE_QUESTION, corpus, mode=mode)
            for mode in (SearchMode.HYBRID, SearchMode.DENSE)
        ]
        assert errors[0] == errors[1]
        assert errors[0]["kind"] == "no_embeddings"
        assert "atif-sql embed --all --dry-run" in errors[0]["hint"]
        assert embedder.calls == []

    def test_without_a_text_index_it_exits_2_before_the_query_is_embedded(
        self,
        local: Path,
        embedder: Embedder,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(tmp_path / "no-lake"))
        error = _fails(capsys, CACHE_QUESTION, local, mode=SearchMode.HYBRID, lake=False)
        assert error["kind"] == "no_text_index"
        assert "`atif-sql materialize`" in error["hint"]
        assert embedder.calls == []

    def test_a_bad_request_exits_64_before_anything_is_opened_or_embedded(
        self, local: Path, embedder: Embedder, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for flags in ({"k": 0}, {"kind": "nightly"}, {"surfaces": "body"}):
            assert _fails(capsys, "cache", local, mode=SearchMode.HYBRID, **flags)["kind"] == (
                "invalid_input"
            )
        assert _fails(capsys, " ", local, mode=SearchMode.HYBRID)["kind"] == "invalid_input"
        assert embedder.calls == []


# ---------------------------------------------------------------------------
# What a search with no --mode does
# ---------------------------------------------------------------------------


class TestTheDefaultAndTheSetting:
    @pytest.mark.parametrize("provider", ["gemma", "cohere"])
    def test_a_search_with_no_mode_is_the_lexical_one_and_embeds_nothing_whatever_is_embedded(
        self,
        corpus: Path,
        embedder: Embedder,
        provider: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Vectors in the corpus, and credentials in the environment, change nothing."""
        _write_store(corpus, provider)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-key-id")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        plain = _answer(capsys, CACHE_QUESTION, corpus)
        lexical = _answer(capsys, CACHE_QUESTION, corpus, mode=SearchMode.LEXICAL)
        assert plain == lexical
        assert plain["hits"]
        assert plain["query"]["mode"] == "lexical"
        assert plain["ranking"] == RANKINGS[SearchMode.LEXICAL]
        assert list(plain["hits"][0]) == [*HIT_COLUMNS, "ref"]
        assert embedder.calls == []
        search(CACHE_QUESTION, k=1, corpus_root=corpus, fmt=OutputFormat.TABLE)
        last = capsys.readouterr().out.splitlines()[-1]
        assert last == "(turn_audit sessions left out: --kind all searches them too)"

    @pytest.mark.parametrize(
        ("named", "provider"),
        [("hybrid", "gemma"), ("dense", "gemma"), ("hybrid", "cohere"), ("dense", "cohere")],
    )
    def test_the_variable_makes_a_search_with_no_mode_embed_its_query(
        self,
        corpus: Path,
        embedder: Embedder,
        named: str,
        provider: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Why "a search with no ``--mode`` is free" needs its condition: under ``cohere`` this bills."""
        _write_store(corpus, provider)
        monkeypatch.setenv(SEARCH_MODE_ENV, named)
        answer = _answer(capsys, CACHE_QUESTION, corpus)
        assert answer["query"]["mode"] == named
        assert answer["ranking"].startswith(f"{named} ({provider}, ")
        assert ("paid" in answer["ranking"]) == (provider == "cohere")
        assert embedder.calls == [(CACHE_QUESTION, provider)]

    def test_the_flag_wins_over_the_variable(
        self,
        local: Path,
        embedder: Embedder,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv(SEARCH_MODE_ENV, "dense")
        answer = _answer(capsys, CACHE_QUESTION, local, mode=SearchMode.LEXICAL)
        assert answer["ranking"] == RANKINGS[SearchMode.LEXICAL]
        assert embedder.calls == []

    def test_the_modes_it_takes_and_what_it_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(SEARCH_MODE_ENV, raising=False)
        assert resolve_mode(None) is SearchMode.LEXICAL
        assert [mode.value for mode in SearchMode] == ["lexical", "hybrid", "dense"]
        assert frozenset({SearchMode.HYBRID, SearchMode.DENSE}) == EMBEDDING_MODES
        for mode in SearchMode:
            monkeypatch.setenv(SEARCH_MODE_ENV, f" {mode.value.upper()} ")
            assert resolve_mode(None) is mode
            assert resolve_mode(SearchMode.DENSE) is SearchMode.DENSE
        for not_a_mode in ("auto", "fuzzy"):
            monkeypatch.setenv(SEARCH_MODE_ENV, not_a_mode)
            with pytest.raises(
                ValueError, match=r"ATIF_SQL_SEARCH_MODE takes one of lexical, hybrid, dense"
            ):
                resolve_mode(None)

    def test_a_value_that_names_no_mode_exits_64_and_is_not_echoed(
        self,
        corpus: Path,
        embedder: Embedder,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv(SEARCH_MODE_ENV, "sk-not-a-mode")
        error = _fails(capsys, CACHE_QUESTION, corpus)
        assert error["kind"] == "invalid_input"
        assert SEARCH_MODE_ENV in error["message"]
        assert "sk-not-a-mode" not in json.dumps(error)
        assert embedder.calls == []


# ---------------------------------------------------------------------------
# `query` with hybrid_search registered
# ---------------------------------------------------------------------------


class TestQuery:
    def _refused(self, sql: str, root: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
        with pytest.raises(SystemExit) as excinfo:
            query(sql, corpus_root=root, fmt=OutputFormat.JSON)
        captured = capsys.readouterr()
        assert captured.out == ""
        error = json.loads(captured.err.strip().splitlines()[-1])["error"]
        assert excinfo.value.code == EXIT_CODES[error["kind"]]
        return error

    def test_hybrid_search_runs_in_the_sandbox(
        self, local: Path, embedder: Embedder, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A stored vector as the probe: the caller embeds, and ``query`` never does."""
        query(
            "SELECT session_id, step_id, arms FROM hybrid_search("
            f"'{CACHE_QUESTION}', "
            f"(SELECT embedding FROM message_embeddings WHERE uuid = '{_uuid(CACHE, 4)}'), 3, "
            "excluded_kinds := ['turn_audit'], min_sim := 0.76)",
            corpus_root=local,
            fmt=OutputFormat.JSON,
        )
        rows = json.loads(capsys.readouterr().out)
        assert (rows[0]["session_id"], rows[0]["step_id"], rows[0]["arms"]) == (
            CACHE,
            2,
            ["lexical", "dense"],
        )
        assert embedder.calls == []

    def test_a_vector_that_is_not_there_gives_the_lexical_ranking(
        self, local: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        query(
            "SELECT DISTINCT arms FROM hybrid_search('cache layer', "
            "(SELECT embedding FROM message_embeddings WHERE uuid = 'no-such-uuid'), 20)",
            corpus_root=local,
            fmt=OutputFormat.JSON,
        )
        assert json.loads(capsys.readouterr().out) == [{"arms": ["lexical"]}]

    @pytest.mark.parametrize(
        "statement",
        [
            "SELECT * FROM lance_fts('{dataset}', 'text', 'cache', k = 1)",
            "SELECT * FROM lance_hybrid_search('{dataset}', 'text', 'cache')",
            "SELECT * FROM lance_vector_search('{store}', 'embedding', [1.0], k = 1)",
            "SELECT * FROM __lance_compact_files('{dataset}', '')",
            "SELECT * FROM \"__LANCE_cleanup_old_versions\" /* gap */ ('{dataset}', '')",
            "SELECT count(*) FROM '{dataset}'",
            "DELETE FROM lance_store.main.embeddings",
            "SELECT * FROM query('SELECT * FROM hybrid_' || 'search(''x'', NULL, 1)')",
        ],
    )
    @pytest.mark.parametrize("calls_macro", [False, True], ids=["alone", "beside hybrid_search"])
    def test_the_gate_refuses_lance_names_with_hybrid_search_registered(
        self,
        local: Path,
        tmp_path: Path,
        statement: str,
        calls_macro: bool,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dataset = TextIndexLayout.under(tmp_path / "lake").dataset_path
        store = EmbedSettings(embed_provider="gemma").resolve_lance_uri(local)  # type: ignore[arg-type]
        before = sorted(str(path) for path in (*dataset.rglob("*"), *store.rglob("*")))
        prefix = "SELECT count(*) FROM hybrid_search('cache', NULL, 1); " if calls_macro else ""
        error = self._refused(
            prefix + statement.format(dataset=dataset, store=store), local, capsys
        )
        assert error["kind"] == "sandbox_refused"
        assert sorted(str(path) for path in (*dataset.rglob("*"), *store.rglob("*"))) == before

    def test_without_a_text_index_the_call_exits_2_and_names_the_command(
        self,
        local: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(tmp_path / "no-lake"))
        with pytest.raises(SystemExit) as excinfo:
            query(
                "SELECT * FROM hybrid_search('cache', NULL, 3)",
                corpus_root=local,
                lake=False,
                fmt=OutputFormat.JSON,
            )
        assert excinfo.value.code == 2
        error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])["error"]
        assert error["kind"] == "no_text_index"
        assert "`atif-sql materialize`" in error["hint"]
