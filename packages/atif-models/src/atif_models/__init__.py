# SPDX-License-Identifier: Apache-2.0

"""atif-models: model registry + structured-output LLM client.

Owns CONTRACT-V2.md §Model registry and §Client contract — size aliases
(small/medium/large/xlarge) resolve, per family and per host, to the id that host
takes for a model (a Bedrock GLOBAL inference-profile id, or a vendor's own),
and the ``LlmStructuredProvider`` port turns (system, prompt, pydantic
schema) into a validated schema instance. NO other atif-sql package
hardcodes a chat model id. Hexagonal: ``domain`` (registry, port, usage
accounting — pure) < ``infrastructure`` (the pydantic-ai adapter, the
host readiness check, env settings). Independence contract: only atif-cli
and atif-analytics may import this package.
"""
