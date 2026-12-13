# SPDX-License-Identifier: Apache-2.0

"""Does the ONNX model write the vectors a store written through PyTorch holds?

``fixtures/gemma_pytorch_vectors.json`` records what ``google/embeddinggemma-2``
returned through sentence-transformers and PyTorch (float32, CPU) for six
documents and two queries written for this file, under the model's document
and search prompts. A store written that way is stamped
``google/embeddinggemma-2``, and the ``fp32`` variant writes the same stamp,
so it must also write the same vectors: that is the whole claim behind "an
existing local store keeps working".

The two tests that run the model are skipped unless asked for, because they
download it (1.1 GB for ``fp32``, 207 MB more for ``q4``) and need the
``local`` extra:

    ATIF_SQL_TEST_GEMMA_PARITY=1 uv run --all-packages --extra local \
        pytest packages/atif-embed/tests/test_gemma_parity.py -s

``ATIF_SQL_GEMMA_MODEL_DIR`` says where the files go (default
``~/.atif-sql/models``). Run it before a release that moves the pinned
revision, onnxruntime, or tokenizers. The fixture's own shape is checked on
every run, with no model.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
from typing import Any

import pytest

from atif_embed.infrastructure.gemma_local import EmbeddingGemmaLocalEmbedder
from atif_embed.infrastructure.settings import GEMMA_SPACE, EmbedSettings

FIXTURE = Path(__file__).parent / "fixtures" / "gemma_pytorch_vectors.json"

#: The lowest cosine the full precision variant may have with a PyTorch
#: vector. Two runs of one model in two runtimes differ in the last float32
#: digits; measured on 2026-12-13 every pair was above 0.99999.
SAME_SPACE = 0.999

#: The 4-bit variant is close to the full precision space and not in it:
#: measured on 2026-12-13 its cosines with these vectors ran from 0.955 to 0.992.
Q4_FLOOR = 0.9

needs_the_model = pytest.mark.skipif(
    os.environ.get("ATIF_SQL_TEST_GEMMA_PARITY") != "1",
    reason="downloads the pinned model and needs the local extra; "
    "set ATIF_SQL_TEST_GEMMA_PARITY=1 to run it",
)


def _reference() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def _embedded(variant: str, *, width: int | None = None) -> tuple[list[list[float]], str]:
    """The fixture's texts through the real model on the CPU: documents, then queries."""
    reference = _reference()
    settings = EmbedSettings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        embed_provider="gemma",
        gemma_variant=variant,
        gemma_device="cpu",
        output_dimension=width,
    )
    embedder = EmbeddingGemmaLocalEmbedder(settings)
    # One call, so texts of very different lengths share padded batches.
    documents = asyncio.run(
        embedder.embed_documents([entry["text"] for entry in reference["documents"]])
    )
    vectors: list[list[float]] = [vector for vector in documents if vector is not None]
    assert len(vectors) == len(reference["documents"])
    vectors.extend(embedder.embed_query(str(entry["text"])) for entry in reference["queries"])
    return vectors, embedder.model_id


def _reference_vectors(width: int | None = None) -> list[list[float]]:
    reference = _reference()
    vectors: list[list[float]] = [
        [float(x) for x in entry["vector"]]
        for entry in reference["documents"] + reference["queries"]
    ]
    return [vector[:width] for vector in vectors] if width else vectors


def test_the_fixture_is_eight_unit_vectors_from_the_pytorch_model() -> None:
    reference = _reference()
    assert reference["source"]["model"] == GEMMA_SPACE
    assert (reference["source"]["device"], reference["source"]["dtype"]) == ("cpu", "float32")
    assert (len(reference["documents"]), len(reference["queries"])) == (6, 2)
    for entry in reference["documents"] + reference["queries"]:
        assert len(entry["vector"]) == 768
        assert math.isclose(sum(x * x for x in entry["vector"]), 1.0, abs_tol=1e-4)
    texts = [entry["text"] for entry in reference["documents"]]
    # The cases a tokenizer or a prompt handled differently would show in: code
    # with a trailing newline, surrounding whitespace, and a text past 512 tokens.
    assert any(text.endswith("\n") for text in texts)
    assert any(text != text.strip() for text in texts)
    assert max(len(text) for text in texts) > 5000


@needs_the_model
def test_fp32_writes_the_vectors_the_pytorch_model_wrote() -> None:
    vectors, stamp = _embedded("fp32")
    cosines = [_cosine(a, b) for a, b in zip(vectors, _reference_vectors(), strict=True)]
    print(f"\nfp32 against PyTorch: cosine {min(cosines):.7f} to {max(cosines):.7f}")
    assert stamp == _reference()["source"]["model"]
    assert min(cosines) >= SAME_SPACE

    narrow, _ = _embedded("fp32", width=256)
    narrow_cosines = [_cosine(a, b) for a, b in zip(narrow, _reference_vectors(256), strict=True)]
    print(f"fp32 at width 256: cosine {min(narrow_cosines):.7f} to {max(narrow_cosines):.7f}")
    assert min(narrow_cosines) >= SAME_SPACE


@needs_the_model
def test_q4_is_near_that_space_and_not_in_it() -> None:
    """Why ``q4`` stamps its own name: its vectors can't extend a full precision store."""
    vectors, stamp = _embedded("q4")
    cosines = [_cosine(a, b) for a, b in zip(vectors, _reference_vectors(), strict=True)]
    print(f"\nq4 against PyTorch: cosine {min(cosines):.7f} to {max(cosines):.7f}")
    assert stamp != _reference()["source"]["model"]
    assert min(cosines) >= Q4_FLOOR
    assert min(cosines) < SAME_SPACE
