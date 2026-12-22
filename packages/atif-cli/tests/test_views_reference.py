# SPDX-License-Identifier: Apache-2.0

"""`docs/reference/views-and-macros.md` is what `scripts/docs_views_reference.py` emits.

The page is generated from the static atif-duck catalog, the source `atif-sql schema` and
`atif-sql examples` print. A catalog change that is not followed by `mise run docs:reference`
fails here, naming the task, so the committed page cannot describe a column, a signature or
an example statement the catalog no longer has.

Anti-vacuity: the page must hold a section per catalog object, a change to the catalog must
change what the script emits, `--check` must go red on a stale page, and the two hand-written
tables in the script must fail loudly when the catalog moves under them.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from atif_duck.domain.catalog import (
    ANALYTICS_MACRO_SIGNATURES,
    ANALYTICS_VIEW_SCHEMA,
    MACRO_SIGNATURES,
    VIEW_SCHEMA,
)
from atif_duck.domain.examples import build_examples

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "docs_views_reference.py"
PAGE = ROOT / "docs" / "reference" / "views-and-macros.md"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("docs_views_reference", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["docs_views_reference"] = module
    spec.loader.exec_module(module)
    return module


generator = _load()


def test_the_committed_page_is_what_the_script_emits() -> None:
    assert PAGE.read_text(encoding="utf-8") == generator.render(), (
        "docs/reference/views-and-macros.md is stale: run `mise run docs:reference` and commit it"
    )


def test_the_page_has_a_section_and_an_example_for_every_catalog_object() -> None:
    page = generator.render()
    objects = [
        *VIEW_SCHEMA,
        *ANALYTICS_VIEW_SCHEMA,
        *MACRO_SIGNATURES,
        *ANALYTICS_MACRO_SIGNATURES,
    ]
    assert len(objects) >= 55
    for name in objects:
        assert f"\n### `{name}`\n" in page, name
    examples = build_examples()
    assert len(examples) >= len(objects)
    for example in examples:
        assert f"```sql\n{example.sql}\n```" in page, example.name
    assert f"reads {len(VIEW_SCHEMA) + len(ANALYTICS_VIEW_SCHEMA)} views" in page
    for column, column_type in VIEW_SCHEMA["sessions"]:
        assert f"| `{column}` | `{column_type}` |" in page


def test_a_long_nested_type_is_printed_by_its_outer_shape() -> None:
    """One long cell pads every row of its table wherever the page is rendered again."""
    long_struct = "STRUCT(" + ", ".join(f"field_{n} VARCHAR" for n in range(8)) + ")"
    assert len(long_struct) > generator.LONG_TYPE_CHARS
    assert generator.display_type(long_struct) == "STRUCT(...)"
    assert generator.display_type(long_struct + "[]") == "STRUCT(...)[]"
    assert generator.display_type("STRUCT(code VARCHAR, message VARCHAR)") == (
        "STRUCT(code VARCHAR, message VARCHAR)"
    )
    assert generator.display_type("TIMESTAMP WITH TIME ZONE") == "TIMESTAMP WITH TIME ZONE"
    page = generator.render()
    widest = max(
        len(line) for line in page.splitlines() if line.startswith("| `") and line.count("|") == 3
    )
    assert widest <= generator.LONG_TYPE_CHARS + 60
    canonical = dict(VIEW_SCHEMA["atif_actions"])["canonical"]
    assert len(canonical) > generator.LONG_TYPE_CHARS
    assert "| `canonical` | `STRUCT(...)` |" in page
    assert canonical not in page


def test_the_page_says_it_is_generated_and_how_to_regenerate_it() -> None:
    head = generator.render().split("## ", 1)[0]
    assert "This page is generated" in head
    assert "mise run docs:reference" in head


class TestTheComparisonIsNotVacuous:
    def test_a_catalog_change_changes_the_page(self, monkeypatch: pytest.MonkeyPatch) -> None:
        before = generator.render()
        grown = {**VIEW_SCHEMA, "sessions": (*VIEW_SCHEMA["sessions"], ("planted", "VARCHAR"))}
        monkeypatch.setattr(generator, "VIEW_SCHEMA", grown)
        after = generator.render()
        assert after != before
        assert "| `planted` | `VARCHAR` |" in after

    def test_check_fails_on_a_stale_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stale = tmp_path / "views-and-macros.md"
        stale.write_text(generator.render() + "drift\n", encoding="utf-8")
        monkeypatch.setattr(generator, "ROOT", tmp_path)
        monkeypatch.setattr(generator, "PAGE", stale)
        assert generator.main(["--check"]) == 1
        assert "mise run docs:reference" in capsys.readouterr().err
        assert generator.main([]) == 0
        assert generator.main(["--check"]) == 0

    def test_an_orientation_row_naming_a_missing_object_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        planted = (*generator.START_HERE, ("Nothing", ("no_such_view",), "note"))
        monkeypatch.setattr(generator, "START_HERE", planted)
        with pytest.raises(ValueError, match="no_such_view"):
            generator.render()

    def test_an_object_without_an_example_raises_by_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kept = tuple(example for example in build_examples() if example.name != "tool_rank")
        monkeypatch.setattr(generator, "build_examples", lambda: kept)
        with pytest.raises(ValueError, match="tool_rank has no example"):
            generator.render()

    def test_a_rewording_of_a_line_the_catalog_dropped_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        planted = {**generator.REWORDED, "a line no description has": "x"}
        monkeypatch.setattr(generator, "REWORDED", planted)
        with pytest.raises(ValueError, match="no longer has"):
            generator.render()


class TestPurpose:
    def test_a_short_first_sentence_is_kept_whole(self) -> None:
        assert generator.purpose("Model name one session used. More.") == (
            "Model name one session used."
        )

    def test_a_long_first_sentence_is_cut_at_its_first_top_level_colon(self) -> None:
        long = "One row per thing (a: b) the session made: " + "x " * 80 + "end. Second."
        assert generator.purpose(long) == "One row per thing (a: b) the session made."

    def test_identifiers_become_code_and_table_characters_are_escaped(self) -> None:
        assert generator.purpose("Join tool_calls on tool_use_id | or <tag>.") == (
            "Join `tool_calls` on `tool_use_id` \\| or \\<tag>."
        )

    def test_a_brace_raises(self) -> None:
        with pytest.raises(ValueError, match="brace"):
            generator.purpose("Payload is {a: 1}.")
