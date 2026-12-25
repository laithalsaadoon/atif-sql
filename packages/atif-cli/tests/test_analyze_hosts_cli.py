# SPDX-License-Identifier: Apache-2.0

"""``analyze`` and ``status`` on the model host: who would be billed, and whether it can be called.

``ATIF_SQL_LLM_HOST`` names the host a paid ``analyze --no-dry-run`` calls. A
real run checks first that every host its stages call has a credential, and a
host without one stops it with exit 78 before a session is read. A dry run
makes no such check and shows the host beside each stage's model. ``status``
reports readiness from what is written down, and starts nothing to learn more.

No test here holds a real credential (the package's autouse fixture removes
them) and none reaches a model: a real run's body is replaced where the test
gets that far. A key that has to be present is a made-up string.
"""

from __future__ import annotations

import contextlib
import io
import json
import threading
import time
import typing
from typing import TYPE_CHECKING, Any

import pytest
from cli_fixtures import write_synthetic_session

import atif_cli.app as app_module
from atif_analytics.application.analyze import ProviderMisconfigured
from atif_cli.app import analyze, materialize, status
from atif_cli.errors import EXIT_CODES
from atif_cli.output import OutputFormat

if TYPE_CHECKING:
    from pathlib import Path

MADE_UP_KEY = "made-up-key-0001-for-a-test"

DEFAULT_STAGES = ["classify", "conflicts", "friction", "perceived"]


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """``(source root, corpus root)``: one synthetic session, materialized, and no LLM setting."""
    for name in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_SOURCE_ROOT", "ATIF_SQL_AGENT"):
        monkeypatch.delenv(name, raising=False)
    for name in (
        "HOST",
        "FAMILY",
        *(f"MODEL_{stage}" for stage in ("CLASSIFY", "CONFLICTS", "FRICTION", "PERCEIVED")),
        "MODEL_NARRATE",
        "MODEL_REVIEW",
    ):
        monkeypatch.delenv(f"ATIF_SQL_LLM_{name}", raising=False)
    source, root = tmp_path / "projects", tmp_path / "corpus"
    write_synthetic_session(source, "aaaaaaaa-0000-4000-8000-00000000000a")
    with contextlib.redirect_stdout(io.StringIO()):
        materialize(source_root=source, corpus_root=root, fmt=OutputFormat.JSON)
    return source, root


def _never(what: str) -> Any:
    """A stand-in that fails the test when the thing it replaces is reached."""

    def reached(*args: object, **kwargs: object) -> Any:
        del args, kwargs
        pytest.fail(f"{what} was reached")

    return reached


def _refused(capsys: pytest.CaptureFixture[str], root: Path, **flags: Any) -> dict[str, Any]:
    """Run a real ``analyze`` that must stop on a host; return its error."""
    with pytest.raises(SystemExit) as excinfo:
        analyze(no_dry_run=True, since_days=None, corpus_root=root, fmt=OutputFormat.JSON, **flags)
    assert excinfo.value.code == EXIT_CODES["host_not_ready"] == 78
    captured = capsys.readouterr()
    assert captured.out == ""
    err: dict[str, Any] = json.loads(captured.err)["error"]
    assert err["kind"] == "host_not_ready"
    return err


class TestADryRunShowsTheHostAndChecksNothing:
    @pytest.mark.parametrize(
        ("host", "models"),
        [
            ("openai", ["gpt-6-luna", "gpt-6.3-astra", "gpt-6-luna", "gpt-6.2-sol"]),
            (
                "anthropic",
                ["claude-haiku-5-5", "claude-fable-5-2", "claude-haiku-5-5", "claude-opus-5-6"],
            ),
            (
                "google",
                [
                    "gemini-3.5-flash-lite",
                    "gemini-4-carbon",
                    "gemini-3.5-flash-lite",
                    "gemini-4-neon",
                ],
            ),
        ],
    )
    def test_each_stage_names_its_host_and_model_with_no_key_set(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        host: str,
        models: list[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        monkeypatch.setattr(
            "atif_analytics.application.analyze.check_analyze_hosts",
            _never("the readiness check, in a dry run"),
        )
        analyze(since_days=None, corpus_root=corpus[1], lake=False, fmt=OutputFormat.JSON)
        summary = json.loads(capsys.readouterr().out)
        assert summary["dry_run"] is True
        assert summary["models"] == [
            {"stage": stage, "host": host, "model": model, "model_id": model}
            for stage, model in zip(DEFAULT_STAGES, models, strict=True)
        ]
        for stage, model in zip(DEFAULT_STAGES, models, strict=True):
            assert (summary[stage]["host"], summary[stage]["model"]) == (host, model)

    def test_the_default_host_is_bedrock_and_its_ids_are_bedrocks(
        self, corpus: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        analyze(
            since_days=None,
            corpus_root=corpus[1],
            lake=False,
            narrate=True,
            review=True,
            fmt=OutputFormat.JSON,
        )
        models = json.loads(capsys.readouterr().out)["models"]
        assert [m["stage"] for m in models] == [*DEFAULT_STAGES, "narrate", "review"]
        assert {m["host"] for m in models} == {"bedrock"}
        assert models[0]["model_id"] == "global.openai.gpt-6-luna"
        assert (models[-1]["model"], models[-1]["model_id"]) == (
            "claude-sonnet-5-6",
            "global.anthropic.claude-sonnet-5-6",
        )


class TestARealRunStopsOnAHostWithNoCredential:
    @pytest.fixture(autouse=True)
    def _nothing_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
        """The run's body and the session source are out of reach: the refusal has to come first."""
        monkeypatch.setattr(
            "atif_analytics.application.analyze.run_analyze", _never("the analyze run")
        )
        monkeypatch.setattr(app_module, "_analyze_source", _never("the session source"))

    @pytest.mark.parametrize(
        ("host", "variables"),
        [
            ("openai", ["OPENAI_API_KEY"]),
            ("anthropic", ["ANTHROPIC_API_KEY"]),
            ("google", ["GOOGLE_API_KEY", "GEMINI_API_KEY"]),
        ],
    )
    def test_the_error_names_the_host_and_the_variable_to_set(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        host: str,
        variables: list[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        err = _refused(capsys, corpus[1])
        assert f"{host} (" in err["message"]
        assert f"{' or '.join(variables)} is not set" in err["message"]
        assert "Nothing was read and no model was called" in err["message"]
        assert f"for {host}, " in err["hint"]
        for variable in variables:
            assert variable in err["hint"]
        assert "previews the run at no cost" in err["hint"]

    def test_bedrock_says_the_aws_chain_gave_no_credentials_and_the_hint_says_what_to_set(
        self, corpus: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The message does not call a variable missing: the chain could have served instead."""
        err = _refused(capsys, corpus[1])
        assert err["message"] == (
            "no credential could be confirmed for a model host this run calls: bedrock (the AWS "
            "credential chain gave no credentials). Nothing was read and no model was called"
        )
        assert err["hint"].startswith("for bedrock, give the AWS SDK credentials it can find (")
        assert "AWS_PROFILE" in err["hint"]
        assert "AWS_BEARER_TOKEN_BEDROCK" in err["hint"]
        assert "previews the run at no cost" in err["hint"]

    def test_a_chain_that_stops_on_a_passing_error_is_not_confirmed_and_no_variable_is_blamed(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A token service that times out says nothing about whether a credential exists."""
        from botocore.exceptions import ConnectTimeoutError
        from botocore.session import Session

        def timed_out(self: object) -> object:
            del self
            raise ConnectTimeoutError(endpoint_url="https://made-up-token-service.invalid/")

        monkeypatch.setattr(Session, "get_credentials", timed_out)
        err = _refused(capsys, corpus[1])
        assert err["message"].startswith(
            "no credential could be confirmed for a model host this run calls: bedrock (the AWS "
            "credential chain gave no credentials)."
        )
        assert " is not set" not in err["message"]
        assert "the AWS credential chain stopped on an error (ConnectTimeoutError)" in err["hint"]
        assert "made-up-token-service" not in json.dumps(err)

    def test_a_report_that_was_not_checked_is_refused_in_its_own_words(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The full check settles every host today; a report that did not is still no credential.

        Such a report lists no missing variable, so the message is its hint
        and never "<nothing> is not set", and the hint is not said twice.
        """
        from atif_models.infrastructure.readiness import HostReadiness

        def not_checked(settings: object, stages: object, **options: object) -> list[Any]:
            del settings, stages, options
            reason = "not checked: a made-up reason"
            return [HostReadiness(host="bedrock", ready=False, checked=False, hint=reason)]

        monkeypatch.setattr("atif_analytics.application.analyze.check_analyze_hosts", not_checked)
        err = _refused(capsys, corpus[1])
        assert err["message"] == (
            "no credential could be confirmed for a model host this run calls: bedrock (not "
            "checked: a made-up reason). Nothing was read and no model was called"
        )
        assert err["hint"] == (
            "A bare `atif-sql analyze` previews the run at no cost, and ATIF_SQL_LLM_HOST "
            "selects another host"
        )

    def test_every_host_the_stages_call_is_named(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_CLASSIFY", "anthropic:claude-haiku-5-5")
        err = _refused(capsys, corpus[1])
        assert "openai (OPENAI_API_KEY is not set)" in err["message"]
        assert "anthropic (ANTHROPIC_API_KEY is not set)" in err["message"]

    def test_a_stage_that_does_not_run_is_not_checked(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Review is off unless asked for, so its host's key is asked for only with ``--review``."""
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", MADE_UP_KEY)
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "anthropic:claude-sonnet-5-5")
        err = _refused(capsys, corpus[1], review=True)
        assert "anthropic (ANTHROPIC_API_KEY is not set)" in err["message"]
        assert "openai" not in err["message"]
        assert MADE_UP_KEY not in json.dumps(err)


class TestARealRunThatGetsPastTheCheck:
    def test_a_present_key_lets_the_run_start_and_the_summary_names_who_is_billed(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        started: list[bool] = []

        def run(settings: object, **flags: Any) -> dict[str, Any]:
            del settings
            started.append(flags["dry_run"])
            return {"dry_run": False}

        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "google")
        monkeypatch.setenv("GEMINI_API_KEY", MADE_UP_KEY)
        monkeypatch.setattr("atif_analytics.application.analyze.run_analyze", run)
        analyze(
            no_dry_run=True,
            since_days=None,
            corpus_root=corpus[1],
            lake=False,
            fmt=OutputFormat.JSON,
        )
        captured = capsys.readouterr()
        assert started == [False]
        summary = json.loads(captured.out)
        assert [m["host"] for m in summary["models"]] == ["google"] * 4
        assert MADE_UP_KEY not in captured.out + captured.err

    def test_the_host_of_a_stage_that_does_not_run_is_not_asked_for_a_credential(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Review is sent to a host with no key, and review is off: the run starts.

        The other half of ``test_a_stage_that_does_not_run_is_not_checked``,
        which asks for review and is refused over the same host.
        """
        started: list[bool] = []

        def run(settings: object, **flags: Any) -> dict[str, Any]:
            del settings
            started.append(flags["review"])
            return {"dry_run": False}

        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", MADE_UP_KEY)
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "anthropic:claude-sonnet-5-5")
        monkeypatch.setattr("atif_analytics.application.analyze.run_analyze", run)
        analyze(
            no_dry_run=True,
            since_days=None,
            corpus_root=corpus[1],
            lake=False,
            fmt=OutputFormat.JSON,
        )
        captured = capsys.readouterr()
        assert started == [False]
        assert captured.err == ""
        assert {m["host"] for m in json.loads(captured.out)["models"]} == {"openai"}

    def test_with_every_stage_skipped_there_is_no_host_to_check(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")

        def run(settings: object, **flags: Any) -> dict[str, Any]:
            del settings, flags
            return {"dry_run": False}

        monkeypatch.setattr("atif_analytics.application.analyze.run_analyze", run)
        analyze(
            no_dry_run=True,
            skip_classify=True,
            skip_conflicts=True,
            skip_friction=True,
            skip_perceived=True,
            since_days=None,
            corpus_root=corpus[1],
            lake=False,
            fmt=OutputFormat.JSON,
        )
        assert json.loads(capsys.readouterr().out)["models"] == []

    def test_a_host_that_rejects_the_run_exits_78_with_the_adapters_hint(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def rejected(settings: object, **flags: Any) -> dict[str, Any]:
            del settings, flags
            msg = "ModelAuthenticationError: status_code: 401"
            raise ProviderMisconfigured(
                msg, host="openai", hint="set OPENAI_API_KEY to an OpenAI API key"
            )

        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", MADE_UP_KEY)
        monkeypatch.setattr("atif_analytics.application.analyze.run_analyze", rejected)
        err = _refused(capsys, corpus[1], lake=False)
        assert err["message"] == (
            "the openai model host ended the run: ModelAuthenticationError: status_code: 401"
        )
        assert err["hint"] == "set OPENAI_API_KEY to an OpenAI API key"
        assert MADE_UP_KEY not in json.dumps(err)


def _status(capsys: pytest.CaptureFixture[str], corpus: tuple[Path, Path]) -> dict[str, Any]:
    status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.JSON)
    return json.loads(capsys.readouterr().out)


class TestStatusReportsTheModelHost:
    def test_the_default_is_bedrock_and_with_nothing_written_down_it_is_not_checked(
        self, corpus: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = _status(capsys, corpus)
        assert (report["llm_host"], report["llm_family"]) == ("bedrock", "openai")
        (host,) = report["llm_hosts"]
        assert host["host"] == "bedrock"
        assert host["stages"] == [*DEFAULT_STAGES, "narrate", "review"]
        # The family is OpenAI's, and review still resolves to Claude Sonnet.
        assert host["models"] == [
            "gpt-6-luna",
            "gpt-6.3-astra",
            "gpt-6-luna",
            "gpt-6.2-sol",
            "gpt-6-luna",
            "claude-sonnet-5-6",
        ]
        assert host["ready"] is None
        assert host["missing"] == []
        assert "no AWS_BEARER_TOKEN_BEDROCK" in host["note"]

    def test_a_bedrock_api_key_reads_as_ready(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", MADE_UP_KEY)
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.TABLE)
        printed = capsys.readouterr()
        (line,) = [ln for ln in printed.out.splitlines() if ln.startswith("model host:")]
        assert line == (
            "model host:   bedrock  ready  (gpt-6-luna for classify, friction, narrate; "
            "gpt-6.3-astra for conflicts; gpt-6.2-sol for perceived; claude-sonnet-5-6 for "
            "review; called only by a paid `atif-sql analyze --no-dry-run`)"
        )
        assert MADE_UP_KEY not in printed.out + printed.err

    @pytest.mark.parametrize(
        ("host", "family", "variables"),
        [
            ("openai", "openai", ["OPENAI_API_KEY"]),
            ("anthropic", "anthropic", ["ANTHROPIC_API_KEY"]),
            ("google", "google", ["GOOGLE_API_KEY", "GEMINI_API_KEY"]),
        ],
    )
    def test_a_vendor_api_is_ready_once_one_of_its_variables_is_set(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        host: str,
        family: str,
        variables: list[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", host)
        report = _status(capsys, corpus)
        assert (report["llm_host"], report["llm_family"]) == (host, family)
        (entry,) = report["llm_hosts"]
        assert (entry["host"], entry["ready"], entry["missing"]) == (host, False, variables)
        assert variables[0] in entry["note"]

        monkeypatch.setenv(variables[-1], MADE_UP_KEY)
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.JSON)
        printed = capsys.readouterr()
        (entry,) = json.loads(printed.out)["llm_hosts"]
        assert len(entry.pop("models")) == len(entry["stages"])
        assert entry == {
            "host": host,
            "stages": [*DEFAULT_STAGES, "narrate", "review"],
            "ready": True,
            "missing": [],
            "note": "",
        }
        assert MADE_UP_KEY not in printed.out + printed.err

    def test_a_stage_sent_to_another_host_adds_that_host(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", MADE_UP_KEY)
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "anthropic:claude-sonnet-5-5")
        report = _status(capsys, corpus)
        assert report["llm_host"] == "openai"
        assert [(h["host"], h["stages"], h["ready"]) for h in report["llm_hosts"]] == [
            ("openai", [*DEFAULT_STAGES, "narrate"], True),
            ("anthropic", ["review"], False),
        ]
        assert report["llm_hosts"][1]["models"] == ["claude-sonnet-5-5"]

    def test_the_readable_form_names_each_stages_model_and_the_command_that_calls_it(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "anthropic:claude-sonnet-5-5")
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.TABLE)
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("model host:")]
        assert lines == [
            (
                "model host:   openai  not ready  (gpt-6-luna for classify, friction, narrate; "
                "gpt-6.3-astra for conflicts; gpt-6.2-sol for perceived; called only by a paid "
                "`atif-sql analyze --no-dry-run`; set OPENAI_API_KEY to an OpenAI API key)"
            ),
            (
                "model host:   anthropic  not ready  (claude-sonnet-5-5 for review; called "
                "only by a paid `atif-sql analyze --no-dry-run`; set ANTHROPIC_API_KEY to an "
                "Anthropic API key)"
            ),
        ]

    def test_the_block_has_no_settings_error_when_the_settings_load(
        self, corpus: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _status(capsys, corpus)["llm_settings_error"] is None


#: A value long enough that the message would cut it bare, shaped like a pasted key.
MADE_UP_SECRET = "made-up-secret-0002-in-the-wrong-variable"


class TestStatusReportsARefusedSettingAndStillExitsZero:
    """``status`` is a diagnostic: a setting ``analyze`` would refuse is one more fact it reports.

    The refresh script reads ``status --format json`` on every tick, and a
    ``status`` that printed nothing gave it nothing to read.
    """

    REFUSED: typing.ClassVar[list[tuple[dict[str, str], str]]] = [
        ({"ATIF_SQL_LLM_HOST": "nope"}, "ATIF_SQL_LLM_HOST"),
        ({"ATIF_SQL_REVIEW_ROUTE": "bogus"}, "ATIF_SQL_REVIEW_ROUTE"),
        (
            {"ATIF_SQL_LLM_HOST": "openai", "ATIF_SQL_LLM_MODEL_REVIEW": "claude-sonnet-5-5"},
            "ATIF_SQL_LLM_MODEL_REVIEW",
        ),
        ({"ATIF_SQL_LLM_HOST": MADE_UP_SECRET}, "ATIF_SQL_LLM_HOST"),
    ]

    @pytest.mark.parametrize(("variables", "named"), REFUSED)
    def test_the_json_report_is_whole_and_names_the_variable_in_the_host_block(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        variables: dict[str, str],
        named: str,
    ) -> None:
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        # Returning at all is exit 0: a refusal would raise SystemExit.
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.JSON)
        printed = capsys.readouterr()
        assert printed.err == ""
        report = json.loads(printed.out)
        # Everything that is not about the model host is still reported.
        assert report["staleness"]["up_to_date"] == 1
        assert report["corpus_root"] == str(corpus[1])
        assert "embed_provider_ready" in report
        assert (report["llm_host"], report["llm_family"], report["llm_hosts"]) == (None, None, [])
        refused = report["llm_settings_error"]
        assert refused["message"].startswith(f"invalid setting {named}: ")
        assert ".env" in refused["hint"]
        # The variable is named and its value is not.
        assert variables[named] not in printed.out
        assert "(the value given has " in refused["message"]

    @pytest.mark.parametrize(("variables", "named"), REFUSED)
    def test_the_readable_report_says_so_on_the_model_host_line(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        variables: dict[str, str],
        named: str,
    ) -> None:
        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.TABLE)
        printed = capsys.readouterr()
        assert printed.err == ""
        (line,) = [ln for ln in printed.out.splitlines() if ln.startswith("model host:")]
        assert line.startswith(f"model host:   not known  (invalid setting {named}: ")
        assert line.endswith("`atif-sql analyze` exits 64 on this setting)")
        assert variables[named] not in printed.out
        assert any(ln.startswith("staleness:") for ln in printed.out.splitlines())

    @pytest.mark.parametrize(("variables", "named"), REFUSED)
    def test_analyze_exits_64_on_the_same_setting(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        variables: dict[str, str],
        named: str,
    ) -> None:
        """What the ``status`` line says of ``analyze`` is so, for a dry run as well."""
        from loguru import logger

        for name, value in variables.items():
            monkeypatch.setenv(name, value)
        argv = ["atif-sql", "analyze", "--no-lake", "--corpus-root", str(corpus[1])]
        monkeypatch.setattr("sys.argv", [*argv, "--format", "json"])
        try:
            with pytest.raises(SystemExit) as excinfo:
                app_module.main()
        finally:
            logger.remove()
        assert excinfo.value.code == EXIT_CODES["invalid_input"] == 64
        err = json.loads(capsys.readouterr().err)["error"]
        assert err["message"].startswith(f"invalid setting {named}: ")


def _helper_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """Point the AWS config at a default profile whose ``credential_process`` is a script.

    ``body`` is the script's shell text; it first leaves a file behind, and
    the path of that file is returned, so a test can tell whether the helper
    ran. Any credential the script prints is made up.
    """
    ran = tmp_path / "helper-ran"
    helper = tmp_path / "credential-helper.sh"
    helper.write_text(f"#!/bin/sh\n: > '{ran}'\n{body}\n")
    helper.chmod(0o755)
    config = tmp_path / "aws-config"
    config.write_text(f"[default]\ncredential_process = {helper}\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    return ran


#: What a ``credential_process`` program prints, with made-up values.
MADE_UP_PROCESS_CREDENTIALS = (
    'echo \'{"Version": 1, "AccessKeyId": "made-up-access-key-id", '
    '"SecretAccessKey": "made-up-secret-access-key"}\''
)


class TestStatusChecksOnlyWhatIsWrittenDown:
    """``status`` starts nothing and calls nothing to learn whether a host is ready.

    The full check asks the AWS SDK's credential chain, which can run a
    profile's helper program or wait on a metadata address. ``status`` asks
    for the static check, and prints ``not checked`` with the reason when the
    sources that are simply written down do not settle it.
    """

    def test_status_asks_for_the_static_check_once_and_starts_no_thread(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from atif_analytics.application.analyze import check_analyze_hosts

        asked: list[tuple[tuple[str, ...], dict[str, Any], str]] = []

        def recording(settings: Any, stages: tuple[str, ...], **options: Any) -> list[Any]:
            asked.append((stages, options, threading.current_thread().name))
            return check_analyze_hosts(settings, stages, **options)

        monkeypatch.setattr("atif_analytics.application.analyze.check_analyze_hosts", recording)
        monkeypatch.setattr(threading.Thread, "start", _never("a thread, by status"))
        _status(capsys, corpus)
        assert asked == [
            (
                (*DEFAULT_STAGES, "narrate", "review"),
                {"static_only": True},
                threading.main_thread().name,
            )
        ]

    def test_a_profile_with_a_credential_helper_is_not_checked_and_the_helper_never_runs(
        self,
        corpus: tuple[Path, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        ran = _helper_profile(tmp_path, monkeypatch, MADE_UP_PROCESS_CREDENTIALS)
        report = _status(capsys, corpus)
        assert not ran.exists()
        (host,) = report["llm_hosts"]
        assert (host["host"], host["ready"], host["missing"]) == ("bedrock", None, [])
        assert "credential helper" in host["note"]
        assert not host["note"].startswith("not checked")
        # Everything else is still reported.
        assert report["staleness"]["up_to_date"] == 1

    def test_the_readable_form_says_not_checked_with_the_reason(
        self,
        corpus: tuple[Path, Path],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """No AWS file and no variable: nothing is written down, and the chain is not asked."""
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.TABLE)
        (line,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("model host")]
        assert line.startswith("model host:   bedrock  not checked  (gpt-6-luna for classify, ")
        assert "no AWS_BEARER_TOKEN_BEDROCK" in line
        assert line.endswith("; that paid run makes the full check before it calls a model)")

    def test_the_host_block_does_not_wait_for_a_helper_that_would_take_half_a_minute(
        self,
        corpus: tuple[Path, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The bound is a second against a helper that sleeps thirty: the helper is not started.

        The first call pays for the imports the block makes, which a loaded
        machine can stretch; the second is the check alone, and is the one timed.
        """
        del corpus
        ran = _helper_profile(tmp_path, monkeypatch, "sleep 30")
        app_module._host_block()
        began = time.monotonic()
        block = app_module._host_block()
        took = time.monotonic() - began
        assert took < 1.0, f"the host block took {took:.2f} s"
        assert not ran.exists()
        assert [(h["host"], h["ready"]) for h in block["llm_hosts"]] == [("bedrock", None)]

    def test_static_keys_in_the_environment_read_as_ready(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "made-up-access-key-id")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "made-up-secret-access-key")
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.JSON)
        printed = capsys.readouterr()
        (host,) = json.loads(printed.out)["llm_hosts"]
        assert (host["host"], host["ready"], host["note"]) == ("bedrock", True, "")
        assert "made-up-secret-access-key" not in printed.out + printed.err

    def test_a_check_that_fails_is_raised_and_not_reported_as_not_checked(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def broken(settings: object, stages: object, **options: object) -> list[Any]:
            del settings, stages, options
            msg = "the check itself is broken"
            raise RuntimeError(msg)

        monkeypatch.setattr("atif_analytics.application.analyze.check_analyze_hosts", broken)
        with pytest.raises(RuntimeError, match="the check itself is broken"):
            status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.JSON)


class TestARealRunKeepsTheFullCheck:
    """``analyze --no-dry-run`` asks the AWS chain itself, helper and all, before it starts."""

    def test_the_helper_runs_and_its_credentials_let_the_run_start(
        self,
        corpus: tuple[Path, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        started: list[bool] = []

        def run(settings: object, **flags: Any) -> dict[str, Any]:
            del settings
            started.append(flags["dry_run"])
            return {"dry_run": False}

        ran = _helper_profile(tmp_path, monkeypatch, MADE_UP_PROCESS_CREDENTIALS)
        monkeypatch.setattr("atif_analytics.application.analyze.run_analyze", run)
        analyze(
            no_dry_run=True,
            since_days=None,
            corpus_root=corpus[1],
            lake=False,
            fmt=OutputFormat.JSON,
        )
        printed = capsys.readouterr()
        assert ran.exists()
        assert started == [False]
        assert "made-up-secret-access-key" not in printed.out + printed.err


class TestACredentialSourceThatFailsIsOneLineAndNoTraceback:
    """A helper that is missing or prints nonsense, and a key with whitespace at an end.

    ``status`` reports it and exits 0. ``analyze --no-dry-run`` exits 78
    before anything is read. Neither prints a traceback, a path from the
    profile, or a key.
    """

    @pytest.fixture(autouse=True)
    def _nothing_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
        monkeypatch.setattr(
            "atif_analytics.application.analyze.run_analyze", _never("the analyze run")
        )
        monkeypatch.setattr(app_module, "_analyze_source", _never("the session source"))

    @staticmethod
    def _main(
        argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> tuple[object, str, str]:
        """Run ``atif-sql`` through ``main``; return ``(exit code, stdout, stderr)``."""
        from loguru import logger

        monkeypatch.setattr("sys.argv", ["atif-sql", *argv, "--format", "json"])
        code: object = 0
        try:
            app_module.main()
        except SystemExit as stop:
            code = stop.code
        finally:
            logger.remove()
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    @pytest.mark.parametrize(
        ("helper", "failure"),
        [
            ("/nonexistent/bin/made-up-helper", "FileNotFoundError"),
            ("/bin/echo not-json", "JSONDecodeError"),
        ],
    )
    def test_a_credential_helper_that_fails(
        self,
        corpus: tuple[Path, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        helper: str,
        failure: str,
    ) -> None:
        config = tmp_path / "aws-config"
        config.write_text(f"[default]\ncredential_process = {helper}\n")
        monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
        roots = ["--source-root", str(corpus[0]), "--corpus-root", str(corpus[1])]

        code, out, err = self._main(["status", *roots], monkeypatch, capsys)
        assert (code, err) == (0, "")
        (host,) = json.loads(out)["llm_hosts"]
        assert (host["host"], host["ready"]) == ("bedrock", None)

        argv = ["analyze", "--no-dry-run", "--no-lake", "--corpus-root", str(corpus[1])]
        code, out, err = self._main(argv, monkeypatch, capsys)
        assert (code, out) == (EXIT_CODES["host_not_ready"], "")
        assert "Traceback" not in err
        refusal = json.loads(err)["error"]
        assert refusal["kind"] == "host_not_ready"
        assert "bedrock (the AWS credential chain gave no credentials)" in refusal["message"]
        assert " is not set" not in refusal["message"]
        assert f"stopped on an error ({failure})" in refusal["hint"]
        assert "made-up-helper" not in err
        assert "not-json" not in err

    @pytest.mark.parametrize("key", ["made-up-key-0003\n", "made-up-key-0003 ", "   "])
    def test_a_key_with_whitespace_at_an_end(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        key: str,
    ) -> None:
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", key)
        roots = ["--source-root", str(corpus[0]), "--corpus-root", str(corpus[1])]

        code, out, err = self._main(["status", *roots], monkeypatch, capsys)
        assert (code, err) == (0, "")
        (host,) = json.loads(out)["llm_hosts"]
        assert (host["host"], host["ready"], host["missing"]) == ("openai", False, [])
        assert "OPENAI_API_KEY" in host["note"]
        assert "whitespace" in host["note"]
        assert "made-up-key-0003" not in out

        argv = ["analyze", "--no-dry-run", "--no-lake", "--corpus-root", str(corpus[1])]
        code, out, err = self._main(argv, monkeypatch, capsys)
        assert (code, out) == (EXIT_CODES["host_not_ready"], "")
        assert "Traceback" not in err
        refusal = json.loads(err)["error"]
        assert refusal["message"] == (
            "no credential could be confirmed for a model host this run calls: openai "
            "(OPENAI_API_KEY holds whitespace at an end of its value (a space, a tab or a line "
            "break), or nothing but whitespace; set it to the key alone). Nothing was read and "
            "no model was called"
        )
        # The report's hint is the message's account, so the hint does not repeat it.
        assert refusal["hint"].startswith("A bare `atif-sql analyze` previews the run")
        assert " is not set" not in err
        assert "made-up-key-0003" not in err

    def test_a_key_with_whitespace_at_an_end_in_the_readable_forms(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The same two commands as lines for a person: the variable is named, never "not set"."""
        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", "made-up-key-0003\n")
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.TABLE)
        printed = capsys.readouterr()
        (line,) = [ln for ln in printed.out.splitlines() if ln.startswith("model host:")]
        assert line.startswith("model host:   openai  not ready  (gpt-6-luna for classify, ")
        assert line.endswith(
            "; OPENAI_API_KEY holds whitespace at an end of its value (a space, a tab or a "
            "line break), or nothing but whitespace; set it to the key alone)"
        )
        with pytest.raises(SystemExit) as excinfo:
            analyze(no_dry_run=True, since_days=None, corpus_root=corpus[1], fmt=OutputFormat.TABLE)
        assert excinfo.value.code == EXIT_CODES["host_not_ready"]
        refused = capsys.readouterr()
        assert refused.out == ""
        first, second = refused.err.splitlines()
        assert first.startswith(
            "[host_not_ready] no credential could be confirmed for a model host this run "
            "calls: openai (OPENAI_API_KEY holds whitespace at an end of its value"
        )
        assert second.startswith("hint: A bare `atif-sql analyze` previews the run")
        for text in (printed.out, refused.err):
            assert " is not set" not in text
            assert "made-up-key-0003" not in text
