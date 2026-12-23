# SPDX-License-Identifier: Apache-2.0

"""The to-do, task, skill and spawn views select a call by its canonical kind, so Codex has rows.

Before the lake held ATIF v2, each of these views matched Claude Code tool
names, and a Codex session had no row in any of them. A call now carries
``Action.canonical``, filled by the SDK's rule table and by atif-sql's own for
the calls that table leaves untyped (:mod:`atif_duck.domain.canonical_gap`).
These tests hold:

* the rule table itself, call by call, and that every overlay it returns is
  one the SDK's model accepts and its validator passes;
* which table produced an overlay is recorded beside it;
* a Codex code-mode script and its nested commands are counted once;
* the views return a Codex session's plan, spawn and commands from a lake,
  and return a Claude Code session's rows unchanged on both read paths.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest
from duck_fixtures import build_corpus, codex_trajectory, register_via, write_codex_session
from spine_fixtures import META_RECORD, step_record, tool_action, trajectory_record

from atif_duck.domain.canonical_gap import (
    ALIASES,
    BUILTIN_NORMALIZER_NAME,
    EXTENSION_KINDS,
    GAP_RULES,
    KIND_AGENT_WAIT,
    KIND_TASK_CREATE,
    KIND_TASK_UPDATE,
    KIND_TODO_WRITE,
    NORMALIZER_KEY,
    NORMALIZER_NAME,
    NORMALIZER_VERSION,
    extension_namespace,
    gap_canonical,
    is_code_mode_agent,
    override_canonical,
)
from atif_duck.domain.session_documents import document_text
from atif_duck.domain.spine import EXTENSION_NAMESPACE
from atif_duck.infrastructure.atif_documents import (
    SEVERITY_ERROR,
    AtifSqlActionNormalizer,
    records_from_bytes,
    records_from_v1,
    validate_records,
)
from atif_duck.infrastructure.lake import (
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    rebuild_lake,
)
from atif_duck.infrastructure.registry import register

#: One call per rule, with arguments in the shape the tool takes.
CALLS: dict[str, dict[str, Any]] = {
    "TodoWrite": {
        "todos": [{"content": "Write tests", "status": "pending", "activeForm": "Writing"}]
    },
    "update_plan": {
        "explanation": "next",
        "plan": [{"step": "Read the code", "status": "in_progress"}],
    },
    "TaskCreate": {"subject": "Ship it", "description": "All of it", "activeForm": "Shipping"},
    "TaskUpdate": {"taskId": "3", "status": "completed"},
    "TaskList": {},
    "StructuredOutput": {"summary": "done", "outcome": "ok"},
    "ExitPlanMode": {"plan": "1. do it", "planFilePath": "plans/next.md"},
    "wait_agent": {"timeout_ms": 30000},
    "followup_task": {"target": "worker-1", "message": "also check the logs"},
    "Monitor": {"command": "tail -f build.log", "description": "watch", "timeout_ms": 5000},
    "Workflow": {"script": "await step('a')", "description": "two steps"},
}


class TestRuleTable:
    def test_every_rule_has_a_sample_call(self) -> None:
        assert set(CALLS) == set(GAP_RULES)

    @pytest.mark.parametrize("name", sorted(CALLS))
    def test_a_gap_call_gets_an_overlay_the_sdk_model_accepts(self, name: str) -> None:
        from atif.v2.canonical_actions import CanonicalAction

        overlay = gap_canonical(name, CALLS[name])
        assert overlay is not None
        model = CanonicalAction.model_validate(overlay)
        assert model.type == overlay["type"]
        assert getattr(model, overlay["type"]) is not None

    def test_the_kinds_the_views_read(self) -> None:
        todo = gap_canonical("TodoWrite", CALLS["TodoWrite"])
        plan = gap_canonical("update_plan", CALLS["update_plan"])
        assert todo == {
            "type": "extension",
            "extension": {
                "namespace": extension_namespace(KIND_TODO_WRITE),
                "data": {
                    "items": [
                        {"subject": "Write tests", "status": "pending", "active_form": "Writing"}
                    ]
                },
            },
        }
        assert plan is not None
        assert plan["extension"] == {
            "namespace": extension_namespace(KIND_TODO_WRITE),
            "data": {"items": [{"subject": "Read the code", "status": "in_progress"}]},
        }
        create = gap_canonical("TaskCreate", CALLS["TaskCreate"])
        update = gap_canonical("TaskUpdate", CALLS["TaskUpdate"])
        assert create is not None
        assert update is not None
        assert create["extension"]["namespace"] == extension_namespace(KIND_TASK_CREATE)
        assert update["extension"] == {
            "namespace": extension_namespace(KIND_TASK_UPDATE),
            "data": {"task_id": "3", "status": "completed"},
        }

    def test_a_call_with_a_catalog_kind_gets_that_kind(self) -> None:
        assert gap_canonical("followup_task", CALLS["followup_task"]) == {
            "type": "message_send",
            "message_send": {
                "message": "also check the logs",
                "recipients": [{"name": "worker-1"}],
            },
        }
        assert gap_canonical("Monitor", CALLS["Monitor"]) == {
            "type": "shell_command",
            "shell_command": {"command": "tail -f build.log", "timeout_sec": 5.0},
        }
        assert gap_canonical("Workflow", CALLS["Workflow"]) == {
            "type": "script_exec",
            "script_exec": {"source": "await step('a')"},
        }
        wait = gap_canonical("wait_agent", CALLS["wait_agent"])
        assert wait is not None
        assert wait["extension"] == {
            "namespace": extension_namespace(KIND_AGENT_WAIT),
            "data": {"timeout_sec": 30.0},
        }

    def test_a_task_id_written_as_a_number_is_kept(self) -> None:
        update = gap_canonical("TaskUpdate", {"taskId": 7, "status": "completed"})
        assert update is not None
        assert update["extension"]["data"] == {"task_id": "7", "status": "completed"}
        # A flag is not an id.
        flagged = gap_canonical("TaskUpdate", {"taskId": True, "status": "completed"})
        assert flagged is not None
        assert flagged["extension"]["data"] == {"status": "completed"}

    @pytest.mark.parametrize(
        ("name", "arguments"),
        [
            ("Bash", {"command": "ls"}),
            ("Monitor", {}),
            ("followup_task", {"target": "x"}),
            ("Workflow", None),
            # A plan or a to-do list that is not a list is not a to-do write with no item.
            ("update_plan", {"plan": "free text plan"}),
            ("update_plan", {}),
            ("TodoWrite", {"todos": {"content": "a"}}),
        ],
    )
    def test_a_call_no_rule_fits_gets_nothing(
        self, name: str, arguments: dict[str, Any] | None
    ) -> None:
        assert gap_canonical(name, arguments) is None

    def test_every_extension_namespace_is_under_the_projects_own(self) -> None:
        for kind in EXTENSION_KINDS:
            assert extension_namespace(kind) == f"{EXTENSION_NAMESPACE}.{kind}"

    def test_the_override_is_one_call_only(self) -> None:
        script = {"input": "await tools.exec_command({cmd: 'ls'})"}
        assert override_canonical("exec", script, agent_name="codex") == {
            "type": "script_exec",
            "script_exec": {
                "language": "javascript",
                "source": "await tools.exec_command({cmd: 'ls'})",
            },
        }
        assert override_canonical("exec", {"cmd": "ls"}, agent_name="codex") is None
        assert (
            override_canonical("exec", {"input": "x", "command": "ls"}, agent_name="codex") is None
        )
        assert override_canonical("exec", None, agent_name="codex") is None
        assert override_canonical("exec_command", {"input": "x"}, agent_name="codex") is None

    @pytest.mark.parametrize("agent_name", ["codex", "Codex", "codex-cli", "codex_cli", " codex "])
    def test_the_override_is_codexs(self, agent_name: str) -> None:
        assert is_code_mode_agent(agent_name)
        assert override_canonical("exec", {"input": "code()"}, agent_name=agent_name) is not None

    @pytest.mark.parametrize("agent_name", [None, "", "my-python-harness", "claude-code", "codexa"])
    def test_another_agents_exec_is_left_to_the_sdk_table(self, agent_name: str | None) -> None:
        assert not is_code_mode_agent(agent_name)
        assert override_canonical("exec", {"input": "code()"}, agent_name=agent_name) is None


def _action(name: str, arguments: dict[str, Any] | None) -> Any:
    from atif.v2.models import Action

    return Action(action_id="a1", name=name, arguments=arguments)


def _stamp(canonical: Any) -> dict[str, str]:
    return dict(canonical.extensions[EXTENSION_NAMESPACE][NORMALIZER_KEY])


class TestNormalizerChain:
    def test_the_sdk_table_answers_first_and_is_named(self) -> None:
        import atif

        canonical = AtifSqlActionNormalizer().normalize(_action("Bash", {"command": "ls -la"}))
        assert canonical.type == "shell_command"
        assert _stamp(canonical) == {"name": BUILTIN_NORMALIZER_NAME, "version": atif.__version__}

    def test_the_gap_rules_answer_what_the_sdk_table_leaves(self) -> None:
        import atif

        action = _action("TaskCreate", CALLS["TaskCreate"])
        assert atif.BuiltinActionNormalizer().normalize(action) is None
        canonical = AtifSqlActionNormalizer().normalize(action)
        assert canonical.type == "extension"
        assert _stamp(canonical) == {"name": NORMALIZER_NAME, "version": NORMALIZER_VERSION}

    def test_the_sdk_table_still_types_exec_as_a_shell_command(self) -> None:
        """Why the override exists. If the SDK stops, the override can go."""
        import atif

        builtin = atif.BuiltinActionNormalizer().normalize(_action("exec", {"input": "code()"}))
        assert builtin is not None
        assert builtin.type == "shell_command"
        ours = AtifSqlActionNormalizer("codex").normalize(_action("exec", {"input": "code()"}))
        assert ours.type == "script_exec"
        assert _stamp(ours)["name"] == NORMALIZER_NAME

    def test_a_chain_with_no_codex_agent_gives_exec_the_sdk_tables_answer(self) -> None:
        for agent_name in (None, "my-python-harness"):
            canonical = AtifSqlActionNormalizer(agent_name).normalize(
                _action("exec", {"input": "print('python, not javascript')"})
            )
            assert canonical.type == "shell_command"
            assert _stamp(canonical)["name"] == BUILTIN_NORMALIZER_NAME

    def test_an_alias_is_the_sdk_tables_own_answer(self) -> None:
        import atif

        (raw, known), *_ = ALIASES.items()
        assert atif.BuiltinActionNormalizer().normalize(_action(raw, {})) is None
        aliased = AtifSqlActionNormalizer().normalize(_action(raw, {}))
        direct = atif.BuiltinActionNormalizer().normalize(_action(known, {}))
        assert direct is not None
        assert aliased.type == direct.type
        assert _stamp(aliased)["name"] == BUILTIN_NORMALIZER_NAME

    def test_an_unknown_call_stays_untyped(self) -> None:
        assert AtifSqlActionNormalizer().normalize(_action("frobnicate", {"x": 1})) is None

    def test_a_producers_own_overlay_is_never_replaced(self) -> None:
        import atif
        from atif.v2.canonical_actions import CanonicalAction

        action = _action("exec", {"input": "code()"})
        action.canonical = CanonicalAction.model_validate(
            {"type": "shell_command", "shell_command": {"command": "theirs"}}
        )
        kept = atif.normalize_action(action, AtifSqlActionNormalizer())
        assert kept.canonical is not None
        assert kept.canonical.type == "shell_command"
        assert kept.canonical.extensions is None


def _exec_document(agent_name: str) -> bytes:
    """A native document of two trajectories: ``agent_name``'s ``exec`` call, and Codex's."""
    script = {"input": "print('python, not javascript')"}
    records = [
        META_RECORD,
        trajectory_record("exec-session", "theirs", agent=agent_name),
        step_record("exec-session", "theirs", 1, actions=[tool_action("a1", "exec", script)]),
        trajectory_record("exec-session", "codex", agent="codex"),
        step_record(
            "exec-session",
            "codex",
            1,
            actions=[
                tool_action("a1", "exec", script),
                tool_action(
                    "a2",
                    "exec",
                    script,
                    canonical={"type": "shell_command", "shell_command": {"command": "theirs"}},
                ),
            ],
        ),
    ]
    return document_text(records).encode("utf-8")


class TestOverrideScope:
    """The Codex ``exec`` rule reaches a Codex trajectory's actions and no other's."""

    def test_a_native_document_is_typed_trajectory_by_trajectory(self) -> None:
        records = records_from_bytes(_exec_document("my-python-harness")).records
        overlays = {
            (record["trajectory_id"], action["action_id"]): action["canonical"]
            for record in records
            if record["type"] == "step"
            for action in record["step"]["actions"]
        }
        theirs = overlays["theirs", "a1"]
        assert theirs["type"] == "shell_command"
        assert (
            theirs["extensions"][EXTENSION_NAMESPACE][NORMALIZER_KEY]["name"]
            == BUILTIN_NORMALIZER_NAME
        )
        ours = overlays["codex", "a1"]
        assert ours["script_exec"]["language"] == "javascript"
        assert ours["extensions"][EXTENSION_NAMESPACE][NORMALIZER_KEY] == {
            "name": NORMALIZER_NAME,
            "version": NORMALIZER_VERSION,
        }
        # A producer's own overlay stands, in a Codex trajectory too.
        assert overlays["codex", "a2"] == {
            "type": "shell_command",
            "shell_command": {"command": "theirs"},
        }
        assert [f for f in validate_records(records) if f.severity == SEVERITY_ERROR] == []

    def test_a_v1_trajectory_is_typed_by_its_agent(self) -> None:
        def kind(agent_name: str) -> str:
            trajectory = _codex_code_mode()
            trajectory["agent"]["name"] = agent_name
            actions = _actions(records_from_v1(trajectory).records)
            return str(actions["exec_1"]["canonical"]["type"])

        assert kind("codex") == "script_exec"
        assert kind("my-python-harness") == "shell_command"


def _codex_code_mode() -> dict[str, Any]:
    """A Codex session: a plan, a spawned agent, and a code-mode script that ran two commands."""
    trajectory = codex_trajectory()
    steps = trajectory["steps"]
    step_id = len(steps) + 1
    steps.append(
        {
            "step_id": step_id,
            "timestamp": "2026-09-11T17:28:00.000Z",
            "source": "agent",
            "model_name": trajectory["agent"]["model_name"],
            "message": "",
            "tool_calls": [
                {
                    "tool_call_id": "plan_1",
                    "function_name": "update_plan",
                    "arguments": {"plan": [{"step": "Read the code", "status": "in_progress"}]},
                },
                {
                    "tool_call_id": "spawn_1",
                    "function_name": "spawn_agent",
                    "arguments": {"task_name": "reviewer", "message": "Review the diff"},
                },
                {
                    "tool_call_id": "exec_1",
                    "function_name": "exec",
                    "arguments": {"input": "await tools.exec_command({cmd: 'ls'})"},
                },
                {
                    "tool_call_id": "exec-n1",
                    "function_name": "exec_command",
                    "arguments": {"cmd": "ls"},
                    "extra": {"nested_in": "exec_1", "via": "exec"},
                },
                {
                    "tool_call_id": "exec-n2",
                    "function_name": "exec_command",
                    "arguments": {"cmd": "false"},
                    "extra": {"nested_in": "exec_1", "via": "exec"},
                },
            ],
            "observation": {
                "results": [
                    {"source_call_id": "plan_1", "content": "Plan updated"},
                    {"source_call_id": "spawn_1", "content": "spawned"},
                    {
                        "source_call_id": "exec_1",
                        "content": "done",
                        "extra": {"is_error": False, "exit_code": 0},
                    },
                    {
                        "source_call_id": "exec-n1",
                        "content": "a\nb",
                        "extra": {"is_error": False, "exit_code": 0},
                    },
                    {
                        "source_call_id": "exec-n2",
                        "content": "",
                        "extra": {"is_error": True, "exit_code": 1},
                    },
                ]
            },
            "extra": {"source_uuids": ["codex-step-plan"]},
        }
    )
    return trajectory


def _actions(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        action["action_id"]: action
        for record in records
        if record["type"] == "step"
        for action in record["step"].get("actions") or []
    }


class TestCodeMode:
    def test_a_script_and_its_commands_are_counted_once(self) -> None:
        loaded = records_from_v1(_codex_code_mode())
        actions = _actions(loaded.records)
        assert actions["exec_1"]["canonical"]["type"] == "script_exec"
        assert actions["exec_1"]["canonical"]["script_exec"] == {
            "language": "javascript",
            "source": "await tools.exec_command({cmd: 'ls'})",
            "exit_code": 0,
        }
        nested = [actions["exec-n1"], actions["exec-n2"]]
        assert [a["parent_action_id"] for a in nested] == ["exec_1", "exec_1"]
        assert [a["canonical"]["type"] for a in nested] == ["shell_command", "shell_command"]
        assert [a["canonical"]["shell_command"]["exit_code"] for a in nested] == [0, 1]
        assert [a["errored"] for a in nested] == [False, True]
        shell = [a for a in actions.values() if a["canonical"]["type"] == "shell_command"]
        assert {a["action_id"] for a in shell} >= {"exec-n1", "exec-n2"}
        assert "exec_1" not in {a["action_id"] for a in shell}

    def test_the_upgraded_document_is_one_the_validator_passes(self) -> None:
        loaded = records_from_v1(_codex_code_mode())
        errors = [f for f in validate_records(loaded.records) if f.severity == SEVERITY_ERROR]
        assert errors == []


@pytest.fixture
def codex_lake(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    root = tmp_path / "codex"
    write_codex_session(root, _codex_code_mode())
    layout = LakeLayout(tmp_path / "lake")
    rebuild_lake(layout, [LakeCorpus(root=root, agent="codex")])
    con = duckdb.connect(":memory:")
    reader = attach_lake_for_query(con, layout, corpus_root=root, all_corpora=False)
    assert isinstance(reader, LakeReader), reader
    register(con, root, lake=reader, skip_vss=True)
    return con


class TestCodexRows:
    def test_a_codex_plan_is_a_todo(self, codex_lake: duckdb.DuckDBPyConnection) -> None:
        assert codex_lake.execute("SELECT subject, status FROM todo_events").fetchall() == [
            ("Read the code", "in_progress")
        ]
        assert codex_lake.execute("SELECT subject, status FROM todo_state_current").fetchall() == [
            ("Read the code", "in_progress")
        ]

    def test_a_codex_spawn_is_a_spawn(self, codex_lake: duckdb.DuckDBPyConnection) -> None:
        rows = codex_lake.execute("SELECT spawn_tool, tool_use_id FROM subagent_spawns").fetchall()
        assert rows == [("spawn_agent", "spawn_1")]

    def test_shell_commands_are_counted_once_and_fail_once(
        self, codex_lake: duckdb.DuckDBPyConnection
    ) -> None:
        row = codex_lake.execute(
            "SELECT count(*), count(*) FILTER (WHERE canonical.shell_command.exit_code <> 0) "
            "FROM atif_actions WHERE canonical.type = 'shell_command' AND parent_action_id IS NOT NULL"
        ).fetchone()
        assert row == (2, 1)
        scripts = codex_lake.execute(
            "SELECT name, canonical.script_exec.language FROM atif_actions "
            "WHERE canonical.type = 'script_exec'"
        ).fetchall()
        assert scripts == [("exec", "javascript")]

    def test_the_overlay_names_the_table_that_made_it(
        self, codex_lake: duckdb.DuckDBPyConnection
    ) -> None:
        rows = dict(
            codex_lake.execute(
                "SELECT name, json_extract_string(canonical.extensions, ?) FROM atif_actions",
                [f'$."{EXTENSION_NAMESPACE}".{NORMALIZER_KEY}.name'],
            ).fetchall()
        )
        assert rows["update_plan"] == NORMALIZER_NAME
        assert rows["exec"] == NORMALIZER_NAME
        assert rows["exec_command"] == BUILTIN_NORMALIZER_NAME


CANONICAL_VIEWS = (
    "todo_events",
    "todo_state_current",
    "subagent_spawns",
    "task_creations",
    "task_updates",
    "tasks_state_current",
    "skill_invocations",
    "skill_usage",
)


@pytest.mark.parametrize("view", CANONICAL_VIEWS)
def test_a_claude_code_session_reads_the_same_on_both_paths(
    tmp_path: Path, shared_lakes_dir: Path, view: str
) -> None:
    """The canonical kind adds rows for other agents; it takes none from Claude Code."""
    root = build_corpus(tmp_path / "corpus")
    per_session = duckdb.connect(":memory:")
    register_via(per_session, root, "per-session", skip_vss=True)
    lake = duckdb.connect(":memory:")
    register_via(lake, root, "lake", lakes_dir=shared_lakes_dir, skip_vss=True)
    query = f"SELECT * FROM {view}"
    expected = sorted(map(repr, per_session.execute(query).fetchall()))
    assert expected, view
    assert sorted(map(repr, lake.execute(query).fetchall())) == expected


def test_the_fixture_corpus_reaches_the_views_through_canonical_kinds(
    tmp_path: Path, shared_lakes_dir: Path
) -> None:
    """GUARD: the lake rows carry the kinds, so the parity above is not two name matches."""
    root = build_corpus(tmp_path / "corpus")
    lake = duckdb.connect(":memory:")
    register_via(lake, root, "lake", lakes_dir=shared_lakes_dir, skip_vss=True)
    kinds = dict(
        lake.execute(
            "SELECT DISTINCT name, canonical.type FROM atif_actions "
            "WHERE name IN ('TodoWrite', 'Task', 'Skill', 'TaskCreate')"
        ).fetchall()
    )
    assert kinds == {
        "TodoWrite": "extension",
        "Task": "subagent",
        "Skill": "skill_activate",
        "TaskCreate": "extension",
    }
