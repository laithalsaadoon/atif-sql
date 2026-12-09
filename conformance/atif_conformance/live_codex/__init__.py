# SPDX-License-Identifier: Apache-2.0

"""Record Codex rollouts by driving the real ``codex`` CLI against a local stand-in model.

The live Codex source (:mod:`atif_conformance.sources.live_codex`) is built
from three parts kept here:

* :mod:`~atif_conformance.live_codex.scenarios` reads the scripted scenarios
  under ``conformance/scenarios/codex/``: the prompts the CLI is given and
  the model responses it gets back.
* :mod:`~atif_conformance.live_codex.standin` is the stand-in model endpoint.
  It answers the Responses API calls the CLI makes with the next scripted
  response, refuses every call addressed anywhere else, and logs both.
* :mod:`~atif_conformance.live_codex.recorder` builds a throwaway
  ``CODEX_HOME``, points a custom model provider in it at the stand-in, and
  runs ``codex exec`` once per scripted turn.

The CLI is real and so is the rollout file it writes. The model is not: no
request reaches a model provider and no credential is read, unless the run
was started with ``--real-model``.
"""
