"""Wake-rule, run-ledger, and create_issue guard tests. No cluster, no secrets."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA = REPO_ROOT / "generator" / "data"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wake_rules = load("wake_rules", DATA / "wake_rules.py")
run_ledger = load("run_ledger", DATA / "run_ledger.py")
write_guards = load("write_guards", DATA / "write_guards.py")

NOW = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-12-04T18:00:00Z"


class WakeRulesTest(unittest.TestCase):
    def test_consult_request_only_when_addressed(self) -> None:
        artifact = {"payload": {"responder": "planner", "question": "what class is this"}}
        self.assertTrue(wake_rules.consult_request_for_role(artifact, "planner"))
        self.assertFalse(wake_rules.consult_request_for_role(artifact, "writer"))
        self.assertFalse(wake_rules.consult_request_for_role(artifact, "coordinator"))

    def test_consult_response_only_for_the_requester(self) -> None:
        summary = {"refs": {"request_id": "req-1"}}
        self.assertTrue(wake_rules.response_addressed_to(summary, {"req-1"}))
        self.assertFalse(wake_rules.response_addressed_to(summary, {"req-2"}))
        self.assertFalse(wake_rules.response_addressed_to({}, {"req-1"}))

    def test_question_wakes_once_then_stops_after_completed_run(self) -> None:
        items = [
            {"id": "q-new", "refs": {"item_ref": "gmail:1", "class": "newsletter"}},
            {"id": "q-dup", "refs": {"item_ref": "gmail:1", "class": "newsletter"}},
            {"id": "q-other", "refs": {"item_ref": "gmail:2", "class": "statement"}},
        ]
        wake, state = wake_rules.present_questions(items, None, [], now_iso=NOW_ISO)
        self.assertTrue(wake)
        self.assertIn("q-new", state["presented"])
        self.assertNotIn("q-dup", state["presented"])
        self.assertIn("q-other", state["presented"])

        completed = [{
            "run_id": "r1",
            "started_at": "2026-12-04T18:05:00Z",
            "finished_at": "2026-12-04T18:06:00Z",
            "status": "completed",
        }]
        wake_again, state2 = wake_rules.present_questions(items, state, completed, now_iso="2026-12-04T18:10:00Z")
        self.assertFalse(wake_again)
        self.assertIn("gmail:1\tnewsletter", state2["suppressed_keys"])
        self.assertIn("gmail:2\tstatement", state2["suppressed_keys"])

    def test_failed_run_does_not_suppress_the_question(self) -> None:
        items = [{"id": "q1", "refs": {"item_ref": "gmail:9", "class": "uncovered"}}]
        _wake, state = wake_rules.present_questions(items, None, [], now_iso=NOW_ISO)
        failed = [{
            "run_id": "r1",
            "started_at": "2026-12-04T18:05:00Z",
            "finished_at": "2026-12-04T18:06:00Z",
            "status": "failed",
        }]
        wake, _state = wake_rules.present_questions(items, state, failed, now_iso="2026-12-04T18:10:00Z")
        self.assertTrue(wake)

    def test_different_class_on_the_same_item_still_wakes(self) -> None:
        items = [
            {"id": "q1", "refs": {"item_ref": "gmail:1", "class": "newsletter"}},
            {"id": "q2", "refs": {"item_ref": "gmail:1", "class": "protection"}},
        ]
        wake, state = wake_rules.present_questions(items, None, [], now_iso=NOW_ISO)
        self.assertTrue(wake)
        self.assertEqual(set(state["presented"]), {"q1", "q2"})


class RunLedgerTest(unittest.TestCase):
    def test_usage_from_session_shape(self) -> None:
        found = run_ledger.usage_from_mapping({
            "usage": {"input_tokens": 100, "output_tokens": 20, "cost": 0.01, "tool_calls": 4}
        })
        self.assertEqual(found["tokens_used"], 120)
        self.assertEqual(found["cost_usd"], 0.01)
        self.assertEqual(found["tool_calls"], 4)

    def test_usage_from_env_overrides_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            session = home / "sessions"
            session.mkdir()
            (session / "turn.json").write_text(
                json.dumps({"tokens_used": 3, "cost_usd": 0.0}), encoding="utf-8"
            )
            found = run_ledger.merged_usage(home, {"GB_TOKENS_USED": "9", "GB_COST_USD": "1.5"})
        self.assertEqual(found["tokens_used"], 9)
        self.assertEqual(found["cost_usd"], 1.5)

    def test_stale_open_run_is_finished_failed_with_usage(self) -> None:
        calls: list[tuple[str, dict]] = []

        def call_tool(name: str, arguments: dict) -> dict:
            calls.append((name, arguments))
            if name == "runs_list":
                started = (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
                fresh = (NOW - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
                return {"structuredContent": {"runs": [
                    {"run_id": "old", "started_at": started, "finished_at": None, "status": "running"},
                    {"run_id": "fresh", "started_at": fresh, "finished_at": None, "status": "running"},
                    {"run_id": "done", "started_at": started, "finished_at": started, "status": "completed"},
                ]}}
            return {"structuredContent": {}}

        class Client:
            def call_tool(self, name: str, arguments: dict) -> dict:
                return call_tool(name, arguments)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "sessions").mkdir()
            (home / "sessions" / "s.json").write_text(
                json.dumps({"usage": {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.2}}),
                encoding="utf-8",
            )
            os.utime(home / "sessions" / "s.json", None)
            closed = run_ledger.finish_stale_runs(Client(), "planner", home, now=NOW, env={})
        self.assertEqual(closed, ["old"])
        finish = [args for name, args in calls if name == "runs_finish"]
        self.assertEqual(len(finish), 1)
        self.assertEqual(finish[0]["run_id"], "old")
        self.assertEqual(finish[0]["status"], "failed")
        self.assertEqual(finish[0]["tokens_used"], 15)
        self.assertEqual(finish[0]["cost_usd"], 0.2)
        self.assertEqual(finish[0]["usage"]["input_tokens"], 10)
        self.assertEqual(finish[0]["usage"]["output_tokens"], 5)
        self.assertEqual(finish[0]["model"], "claude-sonnet-5-5")
        self.assertNotIn("abandoned", finish[0]["status"])

    def test_finish_without_usage_omits_the_fields(self) -> None:
        args = run_ledger.finish_args({"run_id": "r"}, {})
        self.assertEqual(args, {"run_id": "r", "status": "failed"})
        self.assertNotIn("tokens_used", args)
        self.assertNotIn("cost_usd", args)


class WriteGuardsTest(unittest.TestCase):
    def _write(self, **overrides: object) -> dict:
        write = {
            "system": "linear",
            "action": "create_issue",
            "object_ref": "gmail:abc",
            "title": "Ship the parcel",
            "description": "🔗 gmail:abc\n<!-- source-url-id: gmail:abc -->",
            "due_date": "2026-12-10",
        }
        write.update(overrides)
        return write

    def test_complete_payload_is_clean(self) -> None:
        self.assertEqual(write_guards.create_issue_problems(self._write(), NOW), [])

    def test_refuses_each_missing_piece(self) -> None:
        self.assertIn("title", write_guards.create_issue_problems(self._write(title="gmail:abc"), NOW))
        self.assertIn("title", write_guards.create_issue_problems(self._write(title=""), NOW))
        self.assertIn(
            "source line",
            write_guards.create_issue_problems(self._write(description="<!-- source-url-id: gmail:abc -->"), NOW),
        )
        self.assertIn(
            "source-url-id",
            write_guards.create_issue_problems(self._write(description="🔗 gmail:abc"), NOW),
        )
        self.assertIn("due_date", write_guards.create_issue_problems(self._write(due_date="2026-12-01"), NOW))
        self.assertIn("due_date", write_guards.create_issue_problems(self._write(due_date=""), NOW))

    def test_other_actions_are_not_judged(self) -> None:
        self.assertEqual(
            write_guards.create_issue_problems({"system": "gmail", "action": "archive"}, NOW),
            [],
        )


class RenderedGateAddressingTest(unittest.TestCase):
    """The rendered planner gate wakes on an addressed consult, not on a foreign one."""

    @classmethod
    def setUpClass(cls) -> None:
        path = REPO_ROOT / "dist" / "planner" / "scripts" / "gate.py"
        spec = importlib.util.spec_from_file_location("planner_gate_wake", path)
        assert spec and spec.loader
        cls.gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.gate)

    def _run(self, handler) -> dict:
        from contextlib import redirect_stdout

        class Client:
            def __init__(self, token: str) -> None:
                self.timeout = 30

            def initialize(self) -> None:
                return None

            def call_tool(self, name: str, arguments: dict) -> dict:
                return handler(name, arguments)

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(self.gate, "McpClient", lambda token: Client(token)),
                patch.object(self.gate, "load_token", return_value="token"),
                patch.dict(os.environ, {"GB_GATE_STATE_DIR": tmp}),
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(self.gate.main(), 0)
            line = [ln for ln in out.getvalue().splitlines() if ln.strip()][-1]
            return json.loads(line)

    def test_foreign_consult_and_report_do_not_wake_planner(self) -> None:
        def handler(name: str, arguments: dict) -> dict:
            if name == "runs_list":
                return {"structuredContent": {"runs": []}}
            if name == "artifacts_read":
                return {"structuredContent": {
                    "id": arguments["artifact_id"],
                    "payload": {"responder": "writer", "question": "archive this?"},
                }}
            if arguments.get("type") == "consult-request":
                return {"structuredContent": {"artifacts": [
                    {"id": "c1", "created_at": "2026-12-04T17:00:00Z"}
                ]}}
            if arguments.get("type") == "report":
                return {"structuredContent": {"artifacts": [{"id": "rep-1"}]}}
            return {"structuredContent": {"artifacts": []}}

        self.assertFalse(self._run(handler)["wakeAgent"])
        self.assertNotIn("report", self.gate.WAKE_KINDS)

    def test_consult_addressed_to_planner_wakes(self) -> None:
        def handler(name: str, arguments: dict) -> dict:
            if name == "runs_list":
                return {"structuredContent": {"runs": []}}
            if name == "artifacts_read":
                return {"structuredContent": {
                    "id": arguments["artifact_id"],
                    "payload": {"responder": "planner", "question": "which class?"},
                }}
            if arguments.get("type") == "consult-request" and arguments.get("producer") is None:
                return {"structuredContent": {"artifacts": [
                    {"id": "c1", "created_at": "2026-12-04T17:00:00Z"}
                ]}}
            return {"structuredContent": {"artifacts": []}}

        self.assertTrue(self._run(handler)["wakeAgent"])


if __name__ == "__main__":
    unittest.main()
