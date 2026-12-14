# SPDX-License-Identifier: Apache-2.0

"""``analyze`` and ``status`` on the model host: who would be billed, and whether it can be called.

``ATIF_SQL_LLM_HOST`` names the host a paid ``analyze --no-dry-run`` calls. A
real run checks first that every host its stages call has a credential, and a
host without one stops it with exit 78 before a session is read. A dry run
makes no such check and shows the host beside each stage's model. ``status``
reports the same readiness, and never waits long for it.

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
    from collections.abc import Iterator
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
                ["claude-haiku-5-5", "claude-fable-5-2", "claude-haiku-5-5", "claude-opus-5-5"],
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
            "claude-sonnet-5-5",
            "global.anthropic.claude-sonnet-5-5",
        )


class TestARealRunStopsOnAHostWithNoCredential:
    @pytest.fixture(autouse=True)
    def _nothing_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
        """The run's body and the lake are out of reach: the refusal has to come first."""
        monkeypatch.setattr(
            "atif_analytics.application.analyze.run_analyze", _never("the analyze run")
        )
        monkeypatch.setattr(app_module, "_analyze_lake_source", _never("the lake"))

    @pytest.mark.parametrize(
        ("host", "variables"),
        [
            ("openai", ["OPENAI_API_KEY"]),
            ("anthropic", ["ANTHROPIC_API_KEY"]),
            ("google", ["GOOGLE_API_KEY", "GEMINI_API_KEY"]),
            ("bedrock", ["AWS_BEARER_TOKEN_BEDROCK"]),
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

    def test_bedrock_also_says_the_aws_chain_found_nothing(
        self, corpus: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        err = _refused(capsys, corpus[1])
        assert "bedrock (the AWS credential chain found nothing and " in err["message"]
        assert "AWS_PROFILE" in err["hint"]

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
    def test_the_default_is_bedrock_and_with_no_aws_credential_it_is_not_ready(
        self, corpus: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = _status(capsys, corpus)
        assert (report["llm_host"], report["llm_family"]) == ("bedrock", "openai")
        (host,) = report["llm_hosts"]
        assert host["host"] == "bedrock"
        assert host["stages"] == [*DEFAULT_STAGES, "narrate", "review"]
        assert host["ready"] is False
        assert host["missing"] == ["AWS_BEARER_TOKEN_BEDROCK"]
        assert "AWS_BEARER_TOKEN_BEDROCK" in host["note"]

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

    def test_the_readable_form_says_which_command_the_host_is_for(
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
                "model host:   openai  not ready  (openai models, which only a paid "
                "`atif-sql analyze --no-dry-run` calls; set OPENAI_API_KEY to an OpenAI API key)"
            ),
            (
                "model host:   anthropic  not ready  (the model of the review stage; "
                "set ANTHROPIC_API_KEY to an Anthropic API key)"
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


class TestStatusNeverWaitsLongForTheCheck:
    """A credential lookup that hangs costs ``status`` its bound and no more."""

    @pytest.fixture
    def hung_lookup(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
        """The readiness check blocks until the test ends, as a lookup on a dead address would."""
        release = threading.Event()
        entered = threading.Event()

        def blocked(settings: object, stages: object) -> list[Any]:
            del settings, stages
            entered.set()
            release.wait(timeout=60)
            return []

        monkeypatch.setattr("atif_analytics.application.analyze.check_analyze_hosts", blocked)
        monkeypatch.setattr(app_module, "HOST_CHECK_SECONDS", 0.05)
        yield entered
        release.set()

    def test_a_lookup_that_does_not_answer_is_reported_as_not_checked(
        self,
        corpus: tuple[Path, Path],
        hung_lookup: threading.Event,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        began = time.monotonic()
        report = _status(capsys, corpus)
        took = time.monotonic() - began
        assert hung_lookup.is_set(), "the stand-in lookup never ran"
        # The stand-in holds for a minute; the report must not.
        assert took < 30
        (host,) = report["llm_hosts"]
        assert (host["host"], host["ready"], host["missing"]) == ("bedrock", None, [])
        assert host["note"].startswith("the credential lookup for this host did not answer within")
        # Everything else is still reported.
        assert report["staleness"]["up_to_date"] == 1

    def test_the_readable_form_says_not_checked(
        self,
        corpus: tuple[Path, Path],
        hung_lookup: threading.Event,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        del hung_lookup
        status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.TABLE)
        (line,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("model host")]
        assert line.startswith("model host:   bedrock  not checked  (openai models, ")

    def test_the_lookup_runs_on_a_thread_that_cannot_keep_the_process_alive(
        self,
        corpus: tuple[Path, Path],
        hung_lookup: threading.Event,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _status(capsys, corpus)
        assert hung_lookup.is_set()
        (worker,) = [t for t in threading.enumerate() if t.name == "atif-sql-host-check"]
        assert worker.daemon

    def test_one_host_that_hangs_does_not_hide_another_hosts_answer(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Review is sent to Amazon Bedrock, whose lookup hangs; the OpenAI answer still shows."""
        from atif_analytics.application.analyze import check_analyze_hosts

        release = threading.Event()

        def bedrock_hangs(settings: Any, stages: tuple[str, ...]) -> list[Any]:
            if stages == ("review",):
                release.wait(timeout=60)
                return []
            return check_analyze_hosts(settings, stages)

        monkeypatch.setenv("ATIF_SQL_LLM_HOST", "openai")
        monkeypatch.setenv("ATIF_SQL_LLM_MODEL_REVIEW", "bedrock:claude-sonnet-5-5")
        monkeypatch.setattr("atif_analytics.application.analyze.check_analyze_hosts", bedrock_hangs)
        monkeypatch.setattr(app_module, "HOST_CHECK_SECONDS", 0.2)
        try:
            report = _status(capsys, corpus)
        finally:
            release.set()
        assert [(h["host"], h["ready"], h["missing"]) for h in report["llm_hosts"]] == [
            ("openai", False, ["OPENAI_API_KEY"]),
            ("bedrock", None, []),
        ]

    def test_a_check_that_fails_is_raised_and_not_reported_as_not_checked(
        self,
        corpus: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def broken(settings: object, stages: object) -> list[Any]:
            del settings, stages
            msg = "the check itself is broken"
            raise RuntimeError(msg)

        monkeypatch.setattr("atif_analytics.application.analyze.check_analyze_hosts", broken)
        with pytest.raises(RuntimeError, match="the check itself is broken"):
            status(source_root=corpus[0], corpus_root=corpus[1], fmt=OutputFormat.JSON)
