# SPDX-License-Identifier: Apache-2.0

"""Env-driven LLM settings for atif-models (CONTRACT-V2 §Model registry).

Pydantic v2 ``BaseSettings`` under the workspace-wide ``ATIF_SQL_`` prefix.
Carries the host, family, region and concurrency knobs plus the per-pipeline
size, model and effort overrides — ``ATIF_SQL_LLM_SIZE_CLASSIFY`` and
friends. Reading process env is I/O, so this lives in ``infrastructure``.

The host is who receives the calls and bills them: ``bedrock`` (the default)
or a vendor's own API (``openai``, ``anthropic``, ``google``). Each host's
credential is the one its SDK reads from the environment, and is not a
setting here (:mod:`atif_models.infrastructure.readiness` lists the
variables).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Self, cast

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from atif_models.domain.registry import (
    DEFAULT_FAMILY,
    DEFAULT_HOST,
    HOST_DEFAULT_FAMILY,
    Family,
    Host,
    ModelSpec,
    ReasoningEffort,
    Size,
    host_serves,
    hosts_for_family,
    resolve,
    resolve_model,
)

#: The reviewer when ``ATIF_SQL_LLM_MODEL_REVIEW`` is unset and the host
#: serves it: another vendor's model than the default narrator's.
REVIEW_DEFAULT_MODEL = "claude-sonnet-5-5"


class LlmSettings(BaseSettings):
    """Env-driven model selection for the LLM analytics pipelines."""

    model_config = SettingsConfigDict(
        env_prefix="ATIF_SQL_",
        env_file=".env",
        extra="ignore",
    )

    # Who receives the calls. Env: ATIF_SQL_LLM_HOST. The default keeps an
    # install with no setting on Amazon Bedrock.
    llm_host: Host = DEFAULT_HOST
    # The vendor whose models the size aliases resolve to. Unset, it follows
    # the host: a vendor's API runs that vendor's models, and Bedrock runs
    # OpenAI's. Env: ATIF_SQL_LLM_FAMILY. The default is left unvalidated so
    # that the validator below sees only a value the environment set; the
    # unset case is `_unset_values_follow_the_host`'s.
    llm_family: Family = Field(default=DEFAULT_FAMILY, validate_default=False)
    # The AWS Region of the bedrock-runtime endpoint. Only the bedrock host
    # reads it. Env: ATIF_SQL_LLM_REGION.
    llm_region: str = "us-east-1"
    llm_concurrency: int = 16

    @field_validator("llm_family")
    @classmethod
    def _host_must_serve_the_family(cls, value: Family, info: ValidationInfo) -> Family:
        """Refuse a family the host has no model of, naming the hosts that do.

        A host that itself failed validation is absent from ``info.data``;
        its own error is the one to report, so the family passes.
        """
        host = cast("Host | None", info.data.get("llm_host"))
        if host is None or host in hosts_for_family(value):
            return value
        serving = ", ".join(hosts_for_family(value))
        msg = (
            f"the {host} host serves no {value} model. Hosts that do: {serving}. "
            f"Set ATIF_SQL_LLM_HOST to one of those, or unset ATIF_SQL_LLM_FAMILY "
            f"to run the host's own models."
        )
        raise ValueError(msg)

    # Per-pipeline size assignments (CONTRACT-V2 §Pipeline size assignments).
    # A size is a class of model, the same class in every family
    # (:data:`atif_models.domain.registry.SIZE_ALIASES`): conflicts is the
    # hardest judgment task (xlarge, the Astra class), friction is a
    # per-message enum (small, the Luna class). classify moved to small on
    # 2026-09-27 when its schema shrank to work category + goal; the
    # trajectory pipeline (and its size) left the same day.
    llm_size_classify: Size = "small"
    llm_size_conflicts: Size = "xlarge"
    llm_size_friction: Size = "small"
    # perceived judges user-visible evidence over full transcripts: large,
    # the Sol class. Env: ATIF_SQL_LLM_SIZE_PERCEIVED.
    llm_size_perceived: Size = "large"
    # Any pipeline can be pointed at one model by name without moving another:
    # the model wins over the pipeline's size alias and brings its own family.
    # A name is one :func:`atif_models.domain.registry.resolve_model` accepts
    # (``gpt-6.1-terra``, ``gpt-6-astra``, ...), served by the configured
    # host, or ``host:name`` (``anthropic:claude-haiku-5-5``) to send that
    # pipeline's calls to another host. It is how a pipeline stays on a
    # model its size alias does not name. Env:
    # ATIF_SQL_LLM_MODEL_CLASSIFY / _CONFLICTS / _FRICTION / _PERCEIVED.
    llm_model_classify: str | None = Field(default=None, validate_default=False)
    llm_model_conflicts: str | None = Field(default=None, validate_default=False)
    llm_model_friction: str | None = Field(default=None, validate_default=False)
    llm_model_perceived: str | None = Field(default=None, validate_default=False)
    # narrate describes one window per call and makes many calls per session,
    # so it runs on the high-volume tier. Env: ATIF_SQL_LLM_SIZE_NARRATE.
    llm_size_narrate: Size = "small"
    # narrate takes a model by name like the pipelines above, and a reasoning
    # effort of its own, which replaces the registry's default for narrate's
    # calls only. Env:
    # ATIF_SQL_LLM_MODEL_NARRATE / ATIF_SQL_LLM_EFFORT_NARRATE.
    llm_model_narrate: str | None = Field(default=None, validate_default=False)
    llm_effort_narrate: ReasoningEffort | None = None
    # review judges whether the agent fell short, from narrations another
    # model wrote. It names its model so that it defaults to a different
    # vendor's than narrate's default: a reviewer from the narrator's own
    # family tends to share its blind spots. Unset on a host that does not
    # serve that model, and whenever the value is empty, review runs its size
    # alias in the configured family; ``host:name`` reaches another vendor
    # with a second credential. Env: ATIF_SQL_LLM_MODEL_REVIEW /
    # ATIF_SQL_LLM_EFFORT_REVIEW / ATIF_SQL_LLM_SIZE_REVIEW.
    llm_size_review: Size = "medium"
    llm_model_review: str | None = Field(default=REVIEW_DEFAULT_MODEL, validate_default=False)
    llm_effort_review: ReasoningEffort | None = None

    @field_validator(
        "llm_model_classify",
        "llm_model_conflicts",
        "llm_model_friction",
        "llm_model_perceived",
        "llm_model_narrate",
        "llm_model_review",
    )
    @classmethod
    def _model_must_be_served(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Refuse a model the registry or the host can't resolve, with the choices.

        As with the family, a host that failed validation reports its own
        error and the model passes.
        """
        if not value:
            return None
        host = cast("Host | None", info.data.get("llm_host"))
        if host is None:
            return value
        try:
            resolve_model(value, host)
        except KeyError as exc:
            raise ValueError(str(exc.args[0])) from None
        return value

    @model_validator(mode="after")
    def _unset_values_follow_the_host(self) -> Self:
        """Give the family and the reviewer their host-dependent defaults.

        A value the environment set is already validated against the host
        and stays. An unset family becomes the host's own; an unset reviewer
        stays :data:`REVIEW_DEFAULT_MODEL` where the host serves it and
        becomes ``None`` elsewhere, which is the size alias.
        """
        if "llm_family" not in self.model_fields_set:
            self.llm_family = HOST_DEFAULT_FAMILY[self.llm_host]
        if "llm_model_review" not in self.model_fields_set and not host_serves(
            self.llm_host, REVIEW_DEFAULT_MODEL
        ):
            self.llm_model_review = None
        return self

    def size_for(self, pipeline: str) -> Size:
        """The configured size alias for ``pipeline``.

        Pipelines: classify / conflicts / friction / perceived / narrate / review.
        """
        try:
            size = getattr(self, f"llm_size_{pipeline}")
        except AttributeError:
            msg = f"unknown pipeline {pipeline!r} — no llm_size_{pipeline} setting"
            raise KeyError(msg) from None
        return cast("Size", size)

    def spec_for(self, pipeline: str) -> ModelSpec:
        """Resolve ``pipeline`` to its :class:`~atif_models.domain.registry.ModelSpec`.

        The pipeline's size alias in the configured family on the configured
        host, unless its ``llm_model_<pipeline>`` setting names a model (and,
        as ``host:name``, a host of its own); a ``llm_effort_<pipeline>``
        setting, which narrate and review have, then replaces the spec's
        reasoning effort. The spec carries the host and the id that host
        takes.
        """
        name = getattr(self, f"llm_model_{pipeline}", None)
        spec = (
            resolve_model(name, self.llm_host)
            if name
            else resolve(self.size_for(pipeline), self.llm_family, self.llm_host)
        )
        effort = getattr(self, f"llm_effort_{pipeline}", None)
        return replace(spec, reasoning_effort=effort) if effort else spec


__all__ = ["REVIEW_DEFAULT_MODEL", "LlmSettings"]
