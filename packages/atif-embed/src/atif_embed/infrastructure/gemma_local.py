# SPDX-License-Identifier: Apache-2.0

"""EmbeddingGemma 2 on this machine: the local ``EmbeddingProvider`` adapter.

Runs the ONNX export of ``google/embeddinggemma-2`` through ONNX Runtime, at a
pinned revision of ``onnx-community/embeddinggemma-2-ONNX``. Text is
tokenized with ``tokenizers``, padded into numpy arrays, and read back from
the graph's ``sentence_embedding`` output, which is already pooled and
normalized. Documents go in under the model's document prompt (``title: none
| text: ``) and queries under its search prompt (``task: search result |
query: ``), and each vector is truncated to the configured Matryoshka width
and re-normalized.

Two files of the export can run, chosen by ``ATIF_SQL_GEMMA_VARIANT``:

* ``fp32`` holds the model's weights as published. Its vectors match the
  ones the PyTorch model writes, so it stamps the same model name and reads
  and extends a store written that way.
* ``q4`` holds 4-bit weights, a fifth of the download. Its vectors are close
  to the full precision ones and not interchangeable with them, so it stamps
  its own name and keeps its own store.

The libraries (onnxruntime, tokenizers, numpy, huggingface-hub) come from the
optional ``local`` extra and are imported by name at load time, never at
module scope: the paid providers' paths, the type checkers, and every command
that embeds nothing run without them. Selecting this provider without the extra
raises :class:`~atif_embed.domain.errors.EmbeddingProviderNotInstalled`.

The files download once into a plain directory
(:attr:`~atif_embed.infrastructure.settings.EmbedSettings.gemma_model_path`),
not the Hugging Face cache: the cache reaches its files through symlinks, and
``onnxruntime-gpu`` refuses a graph whose weights file resolves outside the
graph's own directory. Once the files are there no later run touches the
network, and ``HF_HUB_OFFLINE=1`` makes the first run fail instead of
downloading.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loguru import logger

from atif_embed.domain.errors import (
    EmbeddingProviderNotInstalled,
    EmbeddingProviderUnavailable,
    EmbeddingResponseInvalid,
)
from atif_embed.domain.provider_table import paid_providers_text
from atif_embed.domain.text_stamp import MAX_EMBEDDABLE_CHARS, clip_text

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from atif_embed.infrastructure.settings import EmbedSettings

#: The model's own prompts, from its ``config_sentence_transformers.json``:
#: the corpus side (``Document``) and the query side (``SearchQuery``) of its
#: asymmetric search task. Each is put in front of the text as it is, with
#: nothing stripped.
DOCUMENT_PROMPT = "title: none | text: "
QUERY_PROMPT = "task: search result | query: "

#: The model's context window. The tokenizer file declares no maximum, so
#: without a cap a 50,000-character step would run past the window the
#: model was trained on. Each variant has its own default cap, and
#: ``ATIF_SQL_GEMMA_MAX_TOKENS`` sets it, never above this.
MAX_TOKENS = 8192

#: The tokenizer, and each variant's graph with the weights file beside it.
#: These are the only files of the repository a run downloads.
TOKENIZER_FILE = "tokenizer.json"
VARIANT_FILES: dict[str, tuple[str, str]] = {
    "fp32": ("onnx/model.onnx", "onnx/model.onnx_data"),
    "q4": ("onnx/model_q4.onnx", "onnx/model_q4.onnx_data"),
}

#: The graph output that holds one pooled, normalized vector per text.
SENTENCE_OUTPUT = "sentence_embedding"

#: The graph inputs text fills. The export also declares image, video and
#: audio feature inputs; text-only runs feed each of those zero rows.
_TEXT_INPUTS = frozenset({"input_ids", "attention_mask"})

#: The modules of the ``local`` extra this adapter imports.
LOCAL_MODULES = ("onnxruntime", "tokenizers", "numpy", "huggingface_hub")

#: How to get the extra, and the other way out, given as the hint of the
#: error a missing install raises.
INSTALL_HINT = (
    "install the local extra: `uv tool install 'atif-sql[local]'` (in a checkout, "
    "`uv sync --all-packages --extra local`); or set ATIF_SQL_EMBED_PROVIDER to a provider "
    f"that bills its own account: {paid_providers_text()}"
)

_CUDA = "CUDAExecutionProvider"
_CPU = "CPUExecutionProvider"

#: Padded tokens one forward pass may hold: its text count times its longest
#: text. A batch pads every text to its longest, and attention memory grows
#: with the square of that length, so texts near the model's window go one to
#: a pass while short texts batch freely.
BATCH_TOKEN_BUDGET = MAX_TOKENS


def plan_batches(lengths: list[int], *, max_texts: int) -> list[list[int]]:
    """Group text positions shortest first into batches a forward pass can hold.

    ``lengths`` are token counts. A batch closes at ``max_texts`` texts, or
    when the next (longer) text would push ``texts x longest`` past
    :data:`BATCH_TOKEN_BUDGET`. A text at the budget on its own still gets a
    batch of one.
    """
    batches: list[list[int]] = []
    current: list[int] = []
    for position in sorted(range(len(lengths)), key=lambda i: lengths[i]):
        if current and (
            len(current) >= max_texts or (len(current) + 1) * lengths[position] > BATCH_TOKEN_BUDGET
        ):
            batches.append(current)
            current = []
        current.append(position)
    if current:
        batches.append(current)
    return batches


def missing_local_modules() -> list[str]:
    """The modules of the ``local`` extra that are not installed, without importing any."""
    return [name for name in LOCAL_MODULES if importlib.util.find_spec(name) is None]


def ensure_local_extra() -> None:
    """Raise unless the ``local`` extra is installed.

    Looks the modules up and imports none, so a caller can ask before it
    downloads or writes anything on the provider's behalf.

    Raises
    ------
    EmbeddingProviderNotInstalled
        One or more of the extra's modules is absent.
    """
    missing = missing_local_modules()
    if missing:
        msg = (
            f"the gemma embedding provider needs {', '.join(missing)}, which "
            f"{'is' if len(missing) == 1 else 'are'} not installed"
        )
        raise EmbeddingProviderNotInstalled(msg, hint=INSTALL_HINT)


def _import(name: str) -> Any:
    """Import one module of the ``local`` extra, or say how to install it.

    By name rather than as a statement: the extra is optional, and the type
    checkers and CI run without it, so a static import would not resolve.
    """
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        msg = f"the gemma embedding provider needs {name}, which is not installed"
        raise EmbeddingProviderNotInstalled(msg, hint=INSTALL_HINT) from exc


def pick_providers(requested: str, available: Sequence[str]) -> list[str]:
    """The ONNX Runtime execution providers to load on, first choice first.

    ``auto`` takes CUDA when the installed build offers it, which the
    ``onnxruntime`` package of the ``local`` extra never does: a machine gets
    there by installing ``onnxruntime-gpu`` in its place. The CPU provider is
    always last, so an operator the GPU provider cannot run still runs.

    Raises
    ------
    EmbeddingProviderUnavailable
        ``cuda`` was asked for by name and the build has no CUDA provider.
    """
    if requested == "cuda" and _CUDA not in available:
        msg = (
            "ATIF_SQL_GEMMA_DEVICE=cuda, and the installed ONNX Runtime build has no CUDA "
            "provider; install onnxruntime-gpu in place of onnxruntime, or use auto or cpu"
        )
        raise EmbeddingProviderUnavailable(msg)
    if requested in ("auto", "cuda") and _CUDA in available:
        return [_CUDA, _CPU]
    if requested == "mps":
        logger.warning(
            "ATIF_SQL_GEMMA_DEVICE=mps: ONNX Runtime has no MPS device, so the local model "
            "runs on the CPU; set auto or cpu to drop this line"
        )
    return [_CPU]


def model_files(settings: EmbedSettings) -> list[str]:
    """The repository files the selected variant runs from, tokenizer first."""
    return [TOKENIZER_FILE, *VARIANT_FILES[settings.gemma_variant]]


def ensure_model_files(settings: EmbedSettings) -> Path:
    """The directory holding the selected variant's files, downloading them if absent.

    Files already in place are used as they are and nothing is asked of the
    network. Otherwise the three files download from the pinned revision into
    the directory itself (``local_dir``), as plain files. huggingface-hub
    writes each one under a temporary name and moves it into place when it is
    whole, so a file at its final path is a complete one.

    Raises
    ------
    EmbeddingProviderNotInstalled
        huggingface-hub is not installed.
    EmbeddingProviderUnavailable
        The files are absent and could not be fetched: no network,
        ``HF_HUB_OFFLINE=1``, or a repository or revision the hub does not
        have.
    """
    root = settings.gemma_model_path
    needed = model_files(settings)
    if all((root / name).is_file() for name in needed):
        return root
    hub = _import("huggingface_hub")
    logger.info(
        "Downloading {} of {} at {} into {}",
        ", ".join(needed),
        settings.gemma_model_id,
        settings.gemma_revision[:12],
        root,
    )
    try:
        hub.snapshot_download(
            repo_id=settings.gemma_model_id,
            revision=settings.gemma_revision,
            allow_patterns=needed,
            local_dir=str(root),
        )
    except (OSError, ValueError) as exc:
        msg = (
            f"could not download {settings.gemma_model_id} at revision "
            f"{settings.gemma_revision} into {root}: {type(exc).__name__}: {exc}"
        )
        raise EmbeddingProviderUnavailable(msg) from exc
    absent = [name for name in needed if not (root / name).is_file()]
    if absent:
        msg = (
            f"{settings.gemma_model_id} at revision {settings.gemma_revision} "
            f"has no {', '.join(absent)}"
        )
        raise EmbeddingProviderUnavailable(msg)
    return root


@dataclass(frozen=True, slots=True)
class LoadedModel:
    """What one forward pass needs: the tokenizer, the session, and how to feed it.

    ``tokenizer`` answers ``encode_batch(texts)`` with one encoding per text,
    each carrying ``ids``. ``session`` answers ``run([output], feed)`` with
    one array per output. ``extra_inputs`` are the graph inputs text does not
    fill, each with the zero-row shape to feed it. ``errors`` are the
    exception classes a forward pass raises for a failure one batch's loss
    should absorb. ``np`` is the numpy module the arrays are built with.
    """

    tokenizer: Any
    session: Any
    pad_id: int
    extra_inputs: tuple[tuple[str, tuple[int, ...]], ...]
    errors: tuple[type[Exception], ...]
    np: Any


def _session_errors(ort: Any) -> tuple[type[Exception], ...]:
    """ONNX Runtime's own exception classes, beside the built-in ones a pass can raise.

    The runtime raises classes of its binding module (``Fail``,
    ``InvalidArgument``, ``RuntimeException`` and others) that derive from
    ``Exception`` directly, so no built-in base class names them.
    """
    state = getattr(getattr(ort, "capi", None), "onnxruntime_pybind11_state", None)
    own = [
        value
        for value in (vars(state).values() if state is not None else ())
        if isinstance(value, type) and issubclass(value, Exception)
    ]
    return (RuntimeError, ValueError, OSError, MemoryError, *own)


def _zero_row_inputs(session: Any) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Each graph input text does not fill, with a shape of zero rows.

    A dimension the graph leaves symbolic (``num_image_tokens``) becomes 0;
    a fixed one (the feature width) is kept.
    """
    return tuple(
        (str(spec.name), tuple(dim if isinstance(dim, int) else 0 for dim in spec.shape))
        for spec in session.get_inputs()
        if spec.name not in _TEXT_INPUTS
    )


def load_onnx_model(settings: EmbedSettings) -> LoadedModel:
    """Load EmbeddingGemma 2's selected variant at the pinned revision.

    Raises
    ------
    EmbeddingProviderNotInstalled
        A module of the ``local`` extra is not installed.
    EmbeddingProviderUnavailable
        The files could not be fetched or loaded (no network and no local
        copy, a revision the hub does not have, a device that is not there,
        a graph without the output this adapter reads).
    """
    ort = _import("onnxruntime")
    tokenizers = _import("tokenizers")
    np = _import("numpy")
    root = ensure_model_files(settings)
    graph = root / VARIANT_FILES[settings.gemma_variant][0]
    providers = pick_providers(settings.gemma_device, ort.get_available_providers())
    threads = min(settings.gemma_threads, os.cpu_count() or settings.gemma_threads)
    logger.info(
        "Loading {} at {} ({}) on {} with {} threads",
        settings.gemma_model_id,
        settings.gemma_revision[:12],
        settings.gemma_variant,
        providers[0],
        threads,
    )
    try:
        tokenizer = tokenizers.Tokenizer.from_file(str(root / TOKENIZER_FILE))
        tokenizer.enable_truncation(max_length=min(settings.max_tokens, MAX_TOKENS))
        tokenizer.no_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.log_severity_level = 3
        if providers[0] == _CUDA and hasattr(ort, "preload_dlls"):
            ort.preload_dlls()
        session = ort.InferenceSession(str(graph), sess_options=options, providers=providers)
    except Exception as exc:
        # Nothing narrower names these: tokenizers raises bare Exception, and
        # ONNX Runtime's own classes derive from it directly.
        msg = (
            f"could not load {settings.gemma_model_id} at revision {settings.gemma_revision} "
            f"({settings.gemma_variant}) from {root}: {type(exc).__name__}: {exc}"
        )
        raise EmbeddingProviderUnavailable(msg) from exc
    if SENTENCE_OUTPUT not in {spec.name for spec in session.get_outputs()}:
        msg = f"{graph} has no {SENTENCE_OUTPUT} output, so it is not the export this adapter reads"
        raise EmbeddingProviderUnavailable(msg)
    pad_id = tokenizer.token_to_id("<pad>")
    return LoadedModel(
        tokenizer=tokenizer,
        session=session,
        pad_id=0 if pad_id is None else int(pad_id),
        extra_inputs=_zero_row_inputs(session),
        errors=_session_errors(ort),
        np=np,
    )


def _token_ids(model: LoadedModel, texts: list[str], prompt: str) -> list[list[int] | None]:
    """Each text's token ids under ``prompt``, special tokens included, cut at the cap.

    A text the tokenizer refuses (a lone surrogate, for one) is ``None``, so
    one such step costs its own slot and not the run: the batch is encoded
    again one text at a time to find it.
    """
    prompted = [prompt + text for text in texts]
    try:
        return [list(enc.ids) for enc in model.tokenizer.encode_batch(prompted)]
    except Exception:  # noqa: BLE001 — tokenizers raises TypeError and bare Exception for text it can't encode
        ids: list[list[int] | None] = []
        for text in prompted:
            try:
                ids.append(list(model.tokenizer.encode_batch([text])[0].ids))
            except Exception:  # noqa: BLE001 — as above, for the one text at fault
                ids.append(None)
        return ids


def _forward(model: LoadedModel, ids: list[list[int]]) -> Any:
    """One forward pass over ``ids``, padded on the right to the longest row."""
    np = model.np
    longest = max(len(row) for row in ids)
    input_ids = np.full((len(ids), longest), model.pad_id, dtype=np.int64)
    attention_mask = np.zeros((len(ids), longest), dtype=np.int64)
    for index, row in enumerate(ids):
        input_ids[index, : len(row)] = row
        attention_mask[index, : len(row)] = 1
    feed = {"input_ids": input_ids, "attention_mask": attention_mask}
    for name, shape in model.extra_inputs:
        feed[name] = np.zeros(shape, dtype=np.float32)
    return model.session.run([SENTENCE_OUTPUT], feed)[0]


def _unit_rows(
    model: LoadedModel, encoded: Any, expected: int, dim: int
) -> list[list[float] | None]:
    """The pass's rows cut to ``dim`` and re-normalized, a row that can't be as ``None``.

    Raises
    ------
    EmbeddingResponseInvalid
        The pass returned another number of rows than texts, or rows
        narrower than ``dim``.
    """
    np = model.np
    rows = np.asarray(encoded, dtype=np.float32)
    if rows.ndim != 2 or rows.shape[0] != expected or rows.shape[1] < dim:  # noqa: PLR2004
        msg = (
            f"the local model returned an array of shape {tuple(rows.shape)} "
            f"for {expected} texts at width {dim}"
        )
        raise EmbeddingResponseInvalid(msg)
    cut = rows[:, :dim]
    norms = np.linalg.norm(cut, axis=1, keepdims=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        unit = (cut / norms).tolist()
    return [row if all(map(math.isfinite, row)) else None for row in unit]


class EmbeddingGemmaLocalEmbedder:
    """``EmbeddingProvider`` over EmbeddingGemma 2, run on this machine.

    The model loads once, lazily, on the first call that needs it, so
    constructing the embedder costs nothing and a run with nothing pending
    never touches ONNX Runtime. ``model_factory`` replaces the loader (tests
    pass a fake; production uses :func:`load_onnx_model`).
    """

    provider = "gemma-local"

    def __init__(
        self,
        settings: EmbedSettings,
        *,
        model_factory: Callable[[EmbedSettings], LoadedModel] | None = None,
    ) -> None:
        self._settings = settings
        self._factory = model_factory or load_onnx_model
        self._model: LoadedModel | None = None
        self._lock = threading.Lock()

    @property
    def model_id(self) -> str:
        """The stamp on every row this embedder writes: the model, and the variant's space."""
        return self._settings.active_model_id

    @property
    def dimension(self) -> int:
        """The Matryoshka width every vector is truncated to (768, 512, 256 or 128)."""
        return self._settings.embedding_dim

    def _loaded(self) -> LoadedModel:
        """The model, loaded on first use and shared by every later call."""
        with self._lock:
            if self._model is None:
                self._model = self._factory(self._settings)
            return self._model

    def _encode(self, model: LoadedModel, ids: list[list[int]]) -> list[list[float] | None]:
        """One forward pass: run, truncate to the width, re-normalize."""
        return _unit_rows(model, _forward(model, ids), len(ids), self.dimension)

    async def embed_documents(self, texts: list[str]) -> list[list[float] | None]:
        """Embed corpus documents one batch at a time; one slot per input text, in order.

        Texts are tokenized, then batched shortest first under
        :func:`plan_batches`, so each forward pass pads to a similar length
        and a long text never pads a whole batch to its length, then put back
        in input order. A batch that raises is logged and left as ``None``
        slots, and so is any single non-finite vector; the other batches are
        kept, and the next run's staleness anti-join re-picks the rows that
        are missing.
        """
        if not texts:
            return []
        model = await asyncio.to_thread(self._loaded)

        clipped: list[str] = []
        for position, text in enumerate(texts):
            sent, was_truncated = clip_text(text)
            if was_truncated:
                logger.warning(
                    "Clipping text at position {} for embedding: {} chars -> {} "
                    "(content past the cap will not match a search)",
                    position,
                    len(text),
                    MAX_EMBEDDABLE_CHARS,
                )
            clipped.append(sent)

        tokenized = await asyncio.to_thread(_token_ids, model, clipped, DOCUMENT_PROMPT)
        ids = {position: row for position, row in enumerate(tokenized) if row is not None}
        if len(ids) < len(texts):
            logger.error(
                "The tokenizer refused {} of {} texts; those rows stay unembedded",
                len(texts) - len(ids),
                len(texts),
            )
        cap = self._settings.max_tokens
        cut = sum(1 for row in ids.values() if len(row) >= cap)
        if cut:
            logger.warning(
                "{} of {} texts reached the {}-token cap and were embedded up to it "
                "(ATIF_SQL_GEMMA_MAX_TOKENS; content past the cap will not match a search)",
                cut,
                len(texts),
                cap,
            )
        order = list(ids)
        batches = [
            [order[i] for i in group]
            for group in plan_batches(
                [len(ids[position]) for position in order],
                max_texts=self._settings.gemma_batch_size,
            )
        ]
        vectors: list[list[float] | None] = [None] * len(texts)
        failed_batches = 0
        n_batches = len(batches)
        t0 = time.monotonic()
        for index, positions in enumerate(batches):
            batch = [ids[i] for i in positions]
            try:
                rows = await asyncio.to_thread(self._encode, model, batch)
            except (*model.errors, EmbeddingResponseInvalid) as exc:
                failed_batches += 1
                logger.error(
                    "Local batch {} ({} texts) failed ({}: {}); keeping the batches that "
                    "succeeded — the next run re-picks these rows",
                    index,
                    len(batch),
                    type(exc).__name__,
                    exc,
                )
                continue
            for position, row in zip(positions, rows, strict=True):
                vectors[position] = row
        elapsed = time.monotonic() - t0

        embedded = sum(1 for v in vectors if v is not None)
        dropped = len(texts) - embedded
        if dropped and not failed_batches:
            logger.error("Dropped {} non-finite vectors; those rows stay unembedded", dropped)
        logger.info(
            "Embedded {} vectors locally across {}/{} batches in {:.2f}s ({:.1f} vec/s)",
            embedded,
            n_batches - failed_batches,
            n_batches,
            elapsed,
            embedded / elapsed if elapsed > 0 else 0.0,
        )
        return vectors

    def embed_query(self, text: str) -> list[float]:
        """Embed one query under the search prompt, at :attr:`dimension`.

        Raises
        ------
        EmbeddingProviderUnavailable
            The forward pass failed.
        EmbeddingResponseInvalid
            The vector came back non-finite or at the wrong width.
        """
        sent, was_truncated = clip_text(text)
        if was_truncated:
            logger.warning(
                "Clipping query for embedding: {} chars -> {}", len(text), MAX_EMBEDDABLE_CHARS
            )
        model = self._loaded()
        ids = _token_ids(model, [sent], QUERY_PROMPT)[0]
        if ids is None:
            msg = "the local model's tokenizer refused the query text"
            raise EmbeddingProviderUnavailable(msg)
        try:
            rows = self._encode(model, [ids])
        except model.errors as exc:
            msg = f"the local model failed on the query: {type(exc).__name__}: {exc}"
            raise EmbeddingProviderUnavailable(msg) from exc
        vector = rows[0]
        if vector is None:
            msg = "the local model returned a non-finite query vector"
            raise EmbeddingResponseInvalid(msg)
        return vector


__all__ = [
    "BATCH_TOKEN_BUDGET",
    "DOCUMENT_PROMPT",
    "INSTALL_HINT",
    "LOCAL_MODULES",
    "MAX_TOKENS",
    "QUERY_PROMPT",
    "SENTENCE_OUTPUT",
    "TOKENIZER_FILE",
    "VARIANT_FILES",
    "EmbeddingGemmaLocalEmbedder",
    "LoadedModel",
    "ensure_local_extra",
    "ensure_model_files",
    "load_onnx_model",
    "missing_local_modules",
    "model_files",
    "pick_providers",
    "plan_batches",
]
