#!/usr/bin/env python3
"""PERSO-816: integration tests for rendered gate.py and loop_health.py."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent

_validate_spec = importlib.util.spec_from_file_location(
    "gb_validate_perso816", REPO_ROOT / "bots" / "validate.py"
)
assert _validate_spec and _validate_spec.loader
_validate = importlib.util.module_from_spec(_validate_spec)
_validate_spec.loader.exec_module(_validate)
parse_config_yaml = _validate.parse_config_yaml


def load_module(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeMcpClient:
    def __init__(self, token: str, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, dict]] = []
        self.timeout = 30
        self.timeouts: list[float] = []

    def initialize(self) -> None:
        return None

    def call_tool(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, dict(arguments)))
        self.timeouts.append(self.timeout)
        return self.handler(name, arguments)


class FixedDateTime(datetime):
    """Patch target: freeze datetime.now for loop_health staleness tests."""

    fixed: datetime = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.fixed


def personal_mcp_list_runs(
    all_runs: list[dict],
    *,
    role: str | None = None,
    since: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Mirror personal-mcp ArtifactStore.list_runs (src/tools/artifacts.py)."""

    def parse_iso(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    since_dt = parse_iso(since) if since else None
    results: list[dict] = []
    for run in all_runs:
        if run.get("started_at") is None:
            continue
        if role and run.get("role") != role:
            continue
        started = parse_iso(str(run["started_at"]))
        if since_dt and started < since_dt:
            continue
        results.append(run)
    results.sort(key=lambda r: str(r["started_at"]))
    limit = max(1, min(int(limit), 500))
    return results[:limit]


def run_loop_health(handler) -> dict:
    health = LoopHealthScriptTest.health
    with (
        patch.object(health, "McpClient", lambda token: FakeMcpClient(token, handler)),
        patch.object(health, "load_token", return_value="herald-test-token"),
        patch.object(health, "datetime", FixedDateTime),
        redirect_stdout(io.StringIO()) as out,
    ):
        health.main()
    return json.loads(out.getvalue().strip())


class GateScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.gate = load_module(
            REPO_ROOT / "dist/coordinator/scripts/gate.py",
            "perso816_coord_gate",
        )
        cls._state = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._state.cleanup()

    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {"GB_GATE_STATE_DIR": self._state.name})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def test_wakes_via_per_type_queries_when_question_exists(self) -> None:
        calls: list[dict] = []

        def handler(name: str, arguments: dict) -> dict:
            if name != "artifacts_list":
                raise AssertionError(name)
            calls.append(arguments)
            if arguments.get("type") == "question":
                return {
                    "structuredContent": {
                        "artifacts": [{"type": "question", "id": "q1"}],
                    }
                }
            return {"structuredContent": {"artifacts": []}}

        with (
            patch.object(self.gate, "McpClient", lambda token: FakeMcpClient(token, handler)),
            patch.object(self.gate, "load_token", return_value="token"),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.gate.main(), 0)

        payload = json.loads(out.getvalue().strip())
        self.assertTrue(payload["wakeAgent"])
        self.assertTrue(
            all("type" in call for call in calls),
            "each artifacts_list call must pass type (per-kind wake queries)",
        )
        question_calls = [
            call for call in calls
            if call.get("type") == "question" and call.get("unprocessed_for") == "coordinator"
        ]
        self.assertTrue(question_calls, calls)

    def test_wakes_despite_unrelated_types_starving_a_bulk_query(self) -> None:
        """Per-type limit=1 cannot be starved by hundreds of plan rows."""
        plan_ids = [f"plan-{i}" for i in range(600)]

        def handler(name: str, arguments: dict) -> dict:
            if name != "artifacts_list":
                raise AssertionError(name)
            if arguments.get("type") == "question":
                return {
                    "structuredContent": {
                        "artifacts": [{"type": "question", "id": "q-only"}],
                    }
                }
            if arguments.get("type") == "plan":
                return {
                    "structuredContent": {
                        "artifacts": [{"type": "plan", "id": plan_ids[0]}],
                    }
                }
            return {"structuredContent": {"artifacts": []}}

        with (
            patch.object(self.gate, "McpClient", lambda token: FakeMcpClient(token, handler)),
            patch.object(self.gate, "load_token", return_value="token"),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.gate.main(), 0)
        self.assertTrue(json.loads(out.getvalue().strip())["wakeAgent"])

    def test_stays_asleep_when_no_relevant_unprocessed(self) -> None:
        def handler(name: str, arguments: dict) -> dict:
            return {"structuredContent": {"artifacts": []}}

        with (
            patch.object(self.gate, "McpClient", lambda token: FakeMcpClient(token, handler)),
            patch.object(self.gate, "load_token", return_value="token"),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.gate.main(), 0)

        self.assertFalse(json.loads(out.getvalue().strip())["wakeAgent"])


class HeraldGateLoopHealthTest(unittest.TestCase):
    """Herald's rendered gate prints the loop-health line, then the wakeAgent line."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.gate = load_module(
            REPO_ROOT / "dist/herald/scripts/gate.py", "perso816_herald_gate_hh"
        )
        cls._saved_gate = sys.modules.get("gate")
        sys.modules["gate"] = cls.gate
        cls.health = load_module(
            REPO_ROOT / "dist/herald/scripts/loop_health.py", "perso816_herald_lh_hh"
        )

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._saved_gate is None:
            sys.modules.pop("gate", None)
        else:
            sys.modules["gate"] = cls._saved_gate

    def _fake(self, token: str, handler) -> FakeMcpClient:
        self.client = FakeMcpClient(token, handler)
        return self.client

    def run_gate(self, handler) -> list[dict]:
        health = self.health
        with (
            patch.object(self.gate, "McpClient", lambda token: self._fake(token, handler)),
            patch.object(self.gate, "load_token", return_value="token"),
            patch.object(health, "datetime", FixedDateTime),
            patch.dict(sys.modules, {"loop_health": health, "gate": self.gate}),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.gate.main(), 0)
        return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]

    def test_prints_health_line_then_wake_line(self) -> None:
        def handler(name: str, arguments: dict) -> dict:
            if name == "runs_list":
                return {"structuredContent": {"runs": []}}
            return {"structuredContent": {"artifacts": []}}

        lines = self.run_gate(handler)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["loop_health"]["status"], "ok")
        self.assertEqual(lines[1], {"wakeAgent": False})

    def test_degraded_health_wakes_without_wake_kind_artifacts(self) -> None:
        def handler(name: str, arguments: dict) -> dict:
            if name == "runs_list":
                return {"structuredContent": {"runs": []}}
            if arguments.get("type") == "question":
                return {"structuredContent": {"artifacts": [
                    {"id": "q1", "created_at": "2026-11-27T10:00:00Z"}
                ]}}
            return {"structuredContent": {"artifacts": []}}

        lines = self.run_gate(handler)
        self.assertEqual(lines[0]["loop_health"]["status"], "degraded")
        self.assertEqual(lines[-1], {"wakeAgent": True})

    def test_health_failure_still_prints_wake_line(self) -> None:
        def handler(name: str, arguments: dict) -> dict:
            if name == "runs_list":
                raise self.gate.GateError("boom")
            return {"structuredContent": {"artifacts": []}}

        lines = self.run_gate(handler)
        health = lines[0]["loop_health"]
        self.assertEqual(health["status"], "degraded")
        self.assertIn("loop_health check failed: boom", health["alerts"][0]["message"])
        self.assertEqual(lines[-1], {"wakeAgent": True})

    def test_health_requests_use_short_timeout_then_restore(self) -> None:
        def handler(name: str, arguments: dict) -> dict:
            if name == "runs_list":
                return {"structuredContent": {"runs": []}}
            return {"structuredContent": {"artifacts": []}}

        self.run_gate(handler)
        seen = self.client.timeouts
        short = [t for t in seen if t == self.gate.LOOP_HEALTH_TIMEOUT_SECONDS]
        self.assertEqual(short, [self.gate.LOOP_HEALTH_TIMEOUT_SECONDS] * 2)
        self.assertEqual(seen[-2:], [self.gate.LOOP_HEALTH_TIMEOUT_SECONDS] * 2)
        self.assertLess(self.gate.LOOP_HEALTH_TIMEOUT_SECONDS, self.gate.TIMEOUT_SECONDS)
        self.assertEqual(self.client.timeout, self.gate.TIMEOUT_SECONDS)

    def test_other_roles_gate_has_no_loop_health(self) -> None:
        for role in ("coordinator", "planner", "writer", "librarian"):
            text = (REPO_ROOT / "dist" / role / "scripts" / "gate.py").read_text()
            self.assertNotIn("loop_health", text, role)


class LoopHealthScriptTest(unittest.TestCase):
    health = None  # set in setUpClass

    @classmethod
    def setUpClass(cls) -> None:
        gate_path = REPO_ROOT / "dist/herald/scripts/gate.py"
        sys.modules["gate"] = load_module(gate_path, "perso816_herald_gate")
        cls.health = load_module(
            REPO_ROOT / "dist/herald/scripts/loop_health.py",
            "perso816_loop_health",
        )
        LoopHealthScriptTest.health = cls.health

    def test_degraded_when_questions_wait_and_coordinator_stale(self) -> None:
        fixed_now = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [
                            {
                                "type": "question",
                                "id": "q1",
                                "created_at": "2026-11-27T17:00:00Z",
                            }
                        ],
                    }
                }
            if name == "runs_list":
                return {
                    "structuredContent": {
                        "runs": [
                            {
                                "role": "coordinator",
                                "status": "finished",
                                "finished_at": "2026-11-27T16:30:00Z",
                            }
                        ],
                    }
                }
            raise AssertionError(name)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        with (
            patch.object(self.health, "McpClient", lambda token: FakeMcpClient(token, handler)),
            patch.object(self.health, "load_token", return_value="token"),
            patch.object(self.health, "datetime", FixedDateTime),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.health.main(), 0)

        body = json.loads(out.getvalue().strip())
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["alerts"][0]["code"], "coordinator_stale")

    def test_ignores_runs_without_coordinator_role(self) -> None:
        fixed_now = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [
                            {
                                "type": "question",
                                "id": "q1",
                                "created_at": "2026-11-27T17:00:00Z",
                            }
                        ],
                    }
                }
            if name == "runs_list":
                return {
                    "structuredContent": {
                        "runs": [
                            {
                                "finished_at": "2026-11-27T19:30:00Z",
                            }
                        ],
                    }
                }
            raise AssertionError(name)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        with (
            patch.object(self.health, "McpClient", lambda token: FakeMcpClient(token, handler)),
            patch.object(self.health, "load_token", return_value="token"),
            patch.object(self.health, "datetime", FixedDateTime),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.health.main(), 0)

        body = json.loads(out.getvalue().strip())
        self.assertEqual(body["status"], "degraded")
        self.assertIsNone(body.get("coordinator_last_finished_at"))

    def test_ok_when_coordinator_finished_after_oldest_question(self) -> None:
        fixed_now = datetime(2026, 11, 27, 19, 30, tzinfo=timezone.utc)

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [
                            {
                                "type": "question",
                                "id": "q1",
                                "created_at": "2026-11-27T18:00:00Z",
                            }
                        ],
                    }
                }
            if name == "runs_list":
                return {
                    "structuredContent": {
                        "runs": [
                            {
                                "role": "coordinator",
                                "finished_at": "2026-11-27T19:00:00Z",
                            }
                        ],
                    }
                }
            raise AssertionError(name)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        with (
            patch.object(self.health, "McpClient", lambda token: FakeMcpClient(token, handler)),
            patch.object(self.health, "load_token", return_value="token"),
            patch.object(self.health, "datetime", FixedDateTime),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.health.main(), 0)

        self.assertEqual(json.loads(out.getvalue().strip())["status"], "ok")

    def test_ok_fresh_question_after_idle_coordinator(self) -> None:
        """1-minute-old Question must not flag stale after a long Coordinator idle."""
        fixed_now = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [
                            {
                                "type": "question",
                                "id": "q1",
                                "created_at": "2026-11-27T19:59:00Z",
                            }
                        ],
                    }
                }
            if name == "runs_list":
                return {
                    "structuredContent": {
                        "runs": [
                            {
                                "role": "coordinator",
                                "status": "finished",
                                "finished_at": "2026-11-27T15:00:00Z",
                            }
                        ],
                    }
                }
            raise AssertionError(name)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        with (
            patch.object(self.health, "McpClient", lambda token: FakeMcpClient(token, handler)),
            patch.object(self.health, "load_token", return_value="token"),
            patch.object(self.health, "datetime", FixedDateTime),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.health.main(), 0)

        self.assertEqual(json.loads(out.getvalue().strip())["status"], "ok")

    def test_ignores_failed_coordinator_run_for_freshness(self) -> None:
        fixed_now = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [
                            {
                                "type": "question",
                                "id": "q1",
                                "created_at": "2026-11-27T18:00:00Z",
                            }
                        ],
                    }
                }
            if name == "runs_list":
                return {
                    "structuredContent": {
                        "runs": [
                            {
                                "role": "coordinator",
                                "status": "failed",
                                "finished_at": "2026-11-27T19:55:00Z",
                            }
                        ],
                    }
                }
            raise AssertionError(name)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        with (
            patch.object(self.health, "McpClient", lambda token: FakeMcpClient(token, handler)),
            patch.object(self.health, "load_token", return_value="token"),
            patch.object(self.health, "datetime", FixedDateTime),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(self.health.main(), 0)

        self.assertEqual(json.loads(out.getvalue().strip())["status"], "degraded")

    def test_boundary_59_minute_question_stays_ok(self) -> None:
        FixedDateTime.fixed = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        created = (FixedDateTime.fixed - timedelta(minutes=59)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [{"type": "question", "id": "q1", "created_at": created}],
                    }
                }
            if name == "runs_list":
                return {"structuredContent": {"runs": []}}
            raise AssertionError(name)

        self.assertEqual(run_loop_health(handler)["status"], "ok")

    def test_boundary_60_minute_question_stays_ok(self) -> None:
        FixedDateTime.fixed = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        created = (FixedDateTime.fixed - timedelta(minutes=60)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [{"type": "question", "id": "q1", "created_at": created}],
                    }
                }
            if name == "runs_list":
                return {
                    "structuredContent": {
                        "runs": [
                            {
                                "role": "coordinator",
                                "status": "completed",
                                "finished_at": "2026-11-27T15:00:00Z",
                            }
                        ],
                    }
                }
            raise AssertionError(name)

        self.assertEqual(run_loop_health(handler)["status"], "ok")

    def test_boundary_61_minute_question_degraded(self) -> None:
        FixedDateTime.fixed = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        created = (FixedDateTime.fixed - timedelta(minutes=61)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [{"type": "question", "id": "q1", "created_at": created}],
                    }
                }
            if name == "runs_list":
                return {
                    "structuredContent": {
                        "runs": [
                            {
                                "role": "coordinator",
                                "status": "completed",
                                "finished_at": "2026-11-27T18:30:00Z",
                            }
                        ],
                    }
                }
            raise AssertionError(name)

        body = run_loop_health(handler)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["alerts"][0]["code"], "coordinator_stale")

    def test_boundary_61_minute_failed_finish_does_not_clear_stale(self) -> None:
        FixedDateTime.fixed = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        created = (FixedDateTime.fixed - timedelta(minutes=61)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [{"type": "question", "id": "q1", "created_at": created}],
                    }
                }
            if name == "runs_list":
                return {
                    "structuredContent": {
                        "runs": [
                            {
                                "role": "coordinator",
                                "status": "failed",
                                "finished_at": "2026-11-27T19:58:00Z",
                            }
                        ],
                    }
                }
            raise AssertionError(name)

        self.assertEqual(run_loop_health(handler)["status"], "degraded")

    def test_runs_list_since_beats_oldest_first_limit_window(self) -> None:
        """personal-mcp returns oldest N by started_at; since must pull in recent finishes."""
        FixedDateTime.fixed = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        question_created = "2026-11-27T18:59:00Z"
        all_runs: list[dict] = []
        for i in range(150):
            all_runs.append(
                {
                    "role": "coordinator",
                    "status": "completed",
                    "started_at": f"2026-10-01T12:{i % 60:02d}:00Z",
                    "finished_at": f"2026-10-01T13:{i % 60:02d}:00Z",
                }
            )
        all_runs.append(
            {
                "role": "coordinator",
                "status": "completed",
                "started_at": "2026-11-27T18:50:00Z",
                "finished_at": "2026-11-27T19:30:00Z",
            }
        )
        captured_runs_args: list[dict] = []

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {
                    "structuredContent": {
                        "artifacts": [
                            {"type": "question", "id": "q1", "created_at": question_created},
                        ],
                    }
                }
            if name == "runs_list":
                captured_runs_args.append(dict(arguments))
                subset = personal_mcp_list_runs(
                    all_runs,
                    role=arguments.get("role"),
                    since=arguments.get("since"),
                    limit=arguments.get("limit", 50),
                )
                return {"structuredContent": {"runs": subset}}
            raise AssertionError(name)

        body = run_loop_health(handler)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(len(captured_runs_args), 1)
        self.assertEqual(captured_runs_args[0]["limit"], 500)
        self.assertIn("since", captured_runs_args[0])
        naively_truncated = personal_mcp_list_runs(all_runs, role="coordinator", limit=100)
        self.assertLess(
            max(r["finished_at"] for r in naively_truncated),
            "2026-11-27T19:00:00Z",
            "oldest-first limit=100 must not include the recent finish",
        )


class HeraldLoopHealthProfileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if "gate" not in sys.modules or not hasattr(sys.modules["gate"], "PERSONAL_MCP_URL"):
            gate_path = REPO_ROOT / "dist/herald/scripts/gate.py"
            sys.modules["gate"] = load_module(gate_path, "perso816_herald_gate_profile")
        if LoopHealthScriptTest.health is None:
            LoopHealthScriptTest.setUpClass()

    def test_rendered_herald_config_exposes_loop_health_tools(self) -> None:
        cfg = parse_config_yaml(
            (REPO_ROOT / "dist/herald/config.yaml").read_text(encoding="utf-8")
        )
        inc = cfg["mcp_servers"]["personal-mcp"]["tools"]["include"]
        self.assertIn("artifacts_list", inc)
        self.assertIn("runs_list", inc)
        url = cfg["mcp_servers"]["personal-mcp"]["url"]
        auth = cfg["mcp_servers"]["personal-mcp"]["headers"]["Authorization"]
        self.assertIn("personal-mcp.personal-mcp.svc.cluster.local", url)
        self.assertEqual(auth, "Bearer ${MCP_SERVICE_TOKEN_HERALD}")

    def test_loop_health_uses_herald_gate_mcp_client_and_expected_calls(self) -> None:
        health = LoopHealthScriptTest.health
        gate = sys.modules["gate"]

        def handler(name: str, arguments: dict) -> dict:
            if name == "artifacts_list":
                return {"structuredContent": {"artifacts": []}}
            if name == "runs_list":
                return {"structuredContent": {"runs": []}}
            raise AssertionError(name)

        client_holder: list[FakeMcpClient] = []

        def make_client(token: str) -> FakeMcpClient:
            client = FakeMcpClient(token, handler)
            client_holder.append(client)
            return client

        health.__file__ = str(REPO_ROOT / "dist/herald/scripts/loop_health.py")
        FixedDateTime.fixed = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        with (
            patch.object(health, "McpClient", make_client),
            patch.object(health, "load_token", return_value="herald-test-token"),
            patch.object(health, "datetime", FixedDateTime),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(health.main(), 0)

        self.assertEqual(len(client_holder), 1)
        client = client_holder[0]
        artifacts_call = client.calls[0]
        runs_call = client.calls[1]
        self.assertEqual(
            artifacts_call,
            ("artifacts_list", {"type": "question", "unprocessed_for": "coordinator", "limit": 500}),
        )
        self.assertEqual(runs_call[0], "runs_list")
        self.assertEqual(runs_call[1]["role"], "coordinator")
        self.assertEqual(runs_call[1]["limit"], 500)
        self.assertNotIn("since", runs_call[1])
        self.assertEqual(gate.PERSONAL_MCP_URL, "http://personal-mcp.personal-mcp.svc.cluster.local:80/mcp")


def tearDownModule() -> None:
    """The classes above register the rendered gate as sys.modules["gate"]
    (loop_health.py imports from it); drop it so other test modules start clean."""
    sys.modules.pop("gate", None)


if __name__ == "__main__":
    unittest.main()
