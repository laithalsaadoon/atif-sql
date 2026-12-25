# atif-models

Model registry + structured-output LLM client for the atif-sql
workspace (CONTRACT-V2 §Model registry / §Client contract).

A model call goes to a *host*: Amazon Bedrock (the default), or a vendor's own
API (OpenAI, Anthropic, or Google's Gemini Developer API). `ATIF_SQL_LLM_HOST`
picks it, and each host's credential is the one its SDK reads from the
environment (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY` or
`GEMINI_API_KEY`; for Bedrock, AWS credentials or `AWS_BEARER_TOKEN_BEDROCK`).

- `atif_models.domain.registry`: frozen `ModelCard` and `ModelSpec`, the
  models by name, the id each host takes for each model, and the size aliases:
  four sizes (`small`, `medium`, `large`, `xlarge`), each the same class of
  model in the `openai`, `anthropic` and `google` families.
  NO other package writes a chat model id down (the embedding model ids are
  atif-embed's).
- `atif_models.domain.ports`: `LlmStructuredProvider` protocol (one call, and
  the `usage` the cost ceiling reads), error taxonomy (`RefusalError` /
  `ProviderUnavailable` and its subclass `RequestRejected` /
  `ProviderMisconfigured`), `CallUsage` + `UsageAccumulator` token accounting.
- `atif_models.infrastructure.pydantic_ai_provider`: the one adapter, over
  pydantic-ai's `direct.model_request`: native structured output in strict
  mode on every host, the reasoning effort sent alone, one retry policy with
  every SDK's own retries off. On Bedrock it speaks each vendor's own protocol
  to `bedrock-runtime` (the OpenAI Responses API under `/openai/v1`, the
  Anthropic Messages API under `/anthropic`), at the endpoint the AWS SDK resolves, so a
  person's AWS endpoint configuration and `AWS_CA_BUNDLE` are honored. Each
  vendor's client is built with that vendor's own endpoint, so a base-URL
  variable set for another tool (`OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`) does
  not move a call. A client that cannot be built ends the run
  (`ProviderMisconfigured`): a missing key, a key with whitespace at an end, a
  Region that is not a Region code, an endpoint an SDK refuses, a missing SDK.
  A failed request ends it only for a named cause: a refused credential or
  permission, AWS credentials that do not resolve, a model the host does not
  have, a feature the model lacks, a used-up quota. Any other failed request
  is `ProviderUnavailable` for its one unit, which the caller queues for
  retry; a rejection the host gives no category is `RequestRejected`, which
  atif-analytics counts, and three of them from a host that has answered
  nothing end the run too.
- `atif_models.infrastructure.providers`: `build_structured_provider`, which
  builds the adapter for a spec. Building it makes no client and reads no
  credential.
- `atif_models.infrastructure.readiness`: `check_host` / `check_hosts`: is a
  host's credential present and sendable, and which variable is missing.
  Never returns a value and never raises for a credential source that fails.
  `static_only=True` reads only what is written down (key variables, static
  keys in the AWS files) and reports "not checked" where the AWS credential
  chain would have to run a helper or call a service.
- `atif_models.infrastructure.settings`: `ATIF_SQL_LLM_*` env settings: the
  host, the family, the per-pipeline size, model and effort overrides.

Unset, five of the six pipelines call OpenAI's models on Bedrock, and review
calls Claude Sonnet 5.6 there. `ATIF_SQL_LLM_FAMILY` picks another vendor among those
the host serves, and a model setting may name its own host
(`ATIF_SQL_LLM_MODEL_REVIEW=anthropic:claude-sonnet-5-5`).

Only atif-cli and atif-analytics may import this package (import-linter
independence contract at the workspace root).
