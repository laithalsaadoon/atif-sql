# SPDX-License-Identifier: Apache-2.0

"""A rollout whose images Codex kept in its image store names that loss, in ATIF v2.

Codex 0.180.0's ``rollout_image_blobs`` feature (under development and off by
default at that release) writes a stand-in picture where a record's inline
image was and lists the stored image in a top-level ``images`` member of the
line. The emitter never reads the store, so the loss report says so and the
trajectory counts the images under the converter's extension namespace. Every
value here is made up.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st
from v2_codex_fixtures import (
    ROLLOUTS,
    SESSION_ID,
    Document,
    step_text,
    stored_image,
    write_rollout,
)

from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.application.v2_conversion import V2Conversion
from atif_converter.domain.codex_fidelity import (
    CodexFidelityGap,
    inherited_record_flags,
    stored_image_count,
)
from atif_converter.domain.fidelity import LossReport
from atif_converter.domain.v2 import (
    EXTENSION_NAMESPACE,
    IMAGES,
    LOSS_REPORT_NAMESPACE,
    TRAJECTORY_STORED_IMAGES,
)

_GAP = CodexFidelityGap.IMAGES_STORED_OUTSIDE_ROLLOUT


def _image(member: int) -> dict[str, Any]:
    return stored_image(f"/payload/content/{member}/image_url", f"{member:x}")


def _with_images(images: object, *, on_type: str = "response_item") -> list[dict[str, Any]]:
    records = ROLLOUTS["plain_exchange"]()
    target = next(record for record in records if record["type"] == on_type)
    target["images"] = images
    return records


def _convert(directory: Path, records: list[dict[str, Any]]) -> tuple[V2Conversion, LossReport]:
    return emit_codex_v2(write_rollout(directory, records))


def _ours(conversion: V2Conversion) -> dict[str, Any]:
    """What the emitter wrote under its namespace on the rollout's trajectory."""
    root = Document(conversion.trajectories_document).root
    return root.get("extensions", {}).get(EXTENSION_NAMESPACE, {})


def _without_the_loss(document: bytes) -> list[dict[str, Any]]:
    """A document's records with the stored-image count and the gap's name taken out."""
    records: list[dict[str, Any]] = [json.loads(line) for line in document.splitlines()]
    for record in records:
        holders = [record.get("trajectory"), record.get("event", {}).get("trajectory")]
        for holder in holders:
            if isinstance(holder, dict):
                holder.get("extensions", {}).get(EXTENSION_NAMESPACE, {}).pop(
                    TRAJECTORY_STORED_IMAGES, None
                )
        extension = record.get("extension", {})
        if extension.get("namespace") == LOSS_REPORT_NAMESPACE:
            gaps = extension["data"]["gaps_observed"]
            extension["data"]["gaps_observed"] = [gap for gap in gaps if gap != _GAP.value]
    return records


class TestStoredImageCount:
    def test_counts_one_per_object(self) -> None:
        assert stored_image_count({"images": [_image(1), _image(2)]}) == 2

    @pytest.mark.parametrize(
        "record",
        [
            {},
            {"images": None},
            {"images": "made up"},
            {"images": {"pointer": "/payload"}},
            {"images": 3},
            {"images": []},
            {"images": ["made up", 7, None, [_image(1)]]},
            "not a record",
            None,
        ],
    )
    def test_a_value_of_another_kind_names_no_image(self, record: object) -> None:
        assert stored_image_count(record) == 0

    def test_only_the_objects_of_a_mixed_list_count(self) -> None:
        assert stored_image_count({"images": [_image(1), "made up", None]}) == 1


class TestConversion:
    def test_the_loss_is_named_and_counted(self, tmp_path: Path) -> None:
        records = _with_images([_image(1), _image(2)])
        event = next(record for record in records if record["type"] == "event_msg")
        event["images"] = [_image(3)]

        conversion, report = _convert(tmp_path, records)

        assert conversion.findings == ()
        assert _GAP in report.gaps_observed
        assert _ours(conversion)[TRAJECTORY_STORED_IMAGES] == 3

    def test_the_document_carries_the_loss_report_that_names_it(self, tmp_path: Path) -> None:
        conversion, report = _convert(tmp_path, _with_images([_image(1)]))
        for document in (conversion.events_document, conversion.trajectories_document):
            (data,) = [
                record["extension"]["data"]
                for record in map(json.loads, document.splitlines())
                if record.get("extension", {}).get("namespace") == LOSS_REPORT_NAMESPACE
            ]
            assert data == report.to_json()
            assert _GAP.value in data["gaps_observed"]

    def test_the_list_changes_nothing_else(self, tmp_path: Path) -> None:
        plain, plain_report = _convert(tmp_path / "plain", ROLLOUTS["plain_exchange"]())
        listed, listed_report = _convert(tmp_path / "listed", _with_images([_image(1)]))

        assert _ours(listed)[TRAJECTORY_STORED_IMAGES] == 1
        assert listed.trajectories_document != plain.trajectories_document
        for with_list, without in (
            (listed.trajectories_document, plain.trajectories_document),
            (listed.events_document, plain.events_document),
        ):
            assert _without_the_loss(with_list) == _without_the_loss(without)
            assert _without_the_loss(without) == [json.loads(line) for line in without.splitlines()]
        assert listed.edges_lines == plain.edges_lines
        assert listed.events_lines == plain.events_lines
        assert listed.blobs == plain.blobs
        assert listed_report.record_counts == plain_report.record_counts
        assert listed_report.records_converted == plain_report.records_converted
        assert listed_report.records_dropped == plain_report.records_dropped
        assert listed_report.gaps_observed - {_GAP} == plain_report.gaps_observed

    def test_a_rollout_with_no_list_reports_no_such_loss(self, tmp_path: Path) -> None:
        conversion, report = _convert(tmp_path, ROLLOUTS["plain_exchange"]())
        assert _GAP not in report.gaps_observed
        assert TRAJECTORY_STORED_IMAGES not in _ours(conversion)

    @pytest.mark.parametrize("images", [None, "made up", {"a": 1}, [], ["made up"], 0])
    def test_a_list_of_another_kind_converts_and_names_nothing(
        self, tmp_path: Path, images: object
    ) -> None:
        conversion, report = _convert(tmp_path, _with_images(images))
        assert conversion.findings == ()
        assert _GAP not in report.gaps_observed
        assert TRAJECTORY_STORED_IMAGES not in _ours(conversion)

    def test_a_line_inherited_from_the_parent_thread_is_not_the_rollouts_own(
        self, tmp_path: Path
    ) -> None:
        records = ROLLOUTS["subagent_with_inherited_prefix"]()
        flags = inherited_record_flags(records)
        assert flags is not None
        inherited = next(
            record
            for record, flag in zip(records, flags, strict=True)
            if flag and "payload" in record
        )
        own = next(
            record
            for record, flag in zip(records, flags, strict=True)
            if not flag and record["type"] == "response_item"
        )
        inherited["images"] = [_image(1), _image(2), _image(3)]

        conversion, report = _convert(tmp_path / "inherited", copy.deepcopy(records))
        assert _GAP not in report.gaps_observed
        assert TRAJECTORY_STORED_IMAGES not in _ours(conversion)

        own["images"] = [_image(4)]
        conversion, report = _convert(tmp_path / "own", records)
        assert _GAP in report.gaps_observed
        assert _ours(conversion)[TRAJECTORY_STORED_IMAGES] == 1


class TestTheFixtureRollout:
    """``stored_images``: an attached image and a drawn one, both listed as kept elsewhere."""

    def test_both_listed_images_are_counted_and_the_loss_is_named(self, tmp_path: Path) -> None:
        conversion, report = _convert(tmp_path, ROLLOUTS["stored_images"]())
        assert conversion.findings == ()
        assert _ours(conversion)[TRAJECTORY_STORED_IMAGES] == 2
        assert _GAP in report.gaps_observed

    def test_the_image_the_step_carries_is_the_stand_in_the_rollout_holds(
        self, tmp_path: Path
    ) -> None:
        conversion, _report = _convert(tmp_path, ROLLOUTS["stored_images"]())
        doc = Document(conversion.trajectories_document)
        prompt = doc.root_steps[0]
        assert prompt["source"] == "user"
        assert "Say which color the swatch is" in step_text(prompt)
        # The stand-in is the one inline image of the rollout, so it is the one blob.
        (blob,) = conversion.blobs
        (entry,) = prompt["extensions"][EXTENSION_NAMESPACE][IMAGES]
        assert entry["sha256"] == blob.ref.sha256
        assert (entry["media_type"], entry["width"], entry["height"]) == ("image/png", 6, 2)
        assert list(doc.trajectories) == [SESSION_ID]


#: What a line's ``images`` member can hold: Codex's list of objects, and every other kind.
_ENTRIES = st.one_of(
    st.builds(_image, st.integers(0, 9)),
    st.none(),
    st.integers(),
    st.text(max_size=4),
    st.lists(st.none(), max_size=2),
)
_IMAGES_MEMBERS = st.one_of(
    st.lists(_ENTRIES, max_size=4),
    st.none(),
    st.integers(),
    st.text(max_size=4),
    st.dictionaries(st.text(max_size=3), st.integers(), max_size=2),
)


@settings(max_examples=40, deadline=None, derandomize=True)
@given(
    name=st.sampled_from(["plain_exchange", "subagent_with_inherited_prefix", "compaction"]),
    members=st.dictionaries(st.integers(0, 40), _IMAGES_MEMBERS, max_size=6),
)
def test_the_count_is_the_listed_objects_of_the_rollouts_own_lines(
    name: str, members: dict[int, object]
) -> None:
    """Whatever the lines hold under ``images``: the gap is named exactly when the count is stated."""
    records = ROLLOUTS[name]()
    for position, images in members.items():
        records[position % len(records)]["images"] = images
    flags = inherited_record_flags(records) or [False] * len(records)
    expected = sum(
        stored_image_count(record)
        for record, inherited in zip(records, flags, strict=True)
        if not inherited
    )
    with TemporaryDirectory() as directory:
        conversion, report = _convert(Path(directory), records)
    assert conversion.findings == ()
    assert _ours(conversion).get(TRAJECTORY_STORED_IMAGES, 0) == expected
    assert (_GAP in report.gaps_observed) == (expected > 0)
