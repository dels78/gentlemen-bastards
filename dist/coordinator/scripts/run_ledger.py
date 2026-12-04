"""Close runs the model left open, and attach usage when the runtime recorded it.

personal-mcp `runs_finish` takes `usage` (one SDK object or a list) and
`model`. Explicit `tokens_used` and `cost_usd` still win when present.
A run the model already finished cannot be amended, so this module only
closes runs that are still open past the grace window. It marks those
`failed` (the role did not close them). The server's own reaper uses the
same status with `reaped: true`, not a status named abandoned.

Usage comes from, in order: `GB_TOKENS_USED` / `GB_COST_USD` /
`GB_TOOL_CALLS` in the environment, then the newest session JSON under the
profile home. The gate also sends `model` for this role. The model's own
`runs_finish` is specified in the Run ledger contract and is the path for
a normal finish; this file cannot see that call. `python3 scripts/run_ledger.py`
is the same closer for a manual or cron hook.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

GRACE = timedelta(minutes=20)
LOOKBACK = timedelta(hours=30)
SESSION_DIR_NAMES = ("sessions", "state/sessions", ".hermes/sessions", "logs")
MAX_SESSION_FILES = 40
MAX_SESSION_BYTES = 2_000_000
SDK_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "cache_creation_1h_input_tokens",
)
ROLE_MODELS = {
    "scout": "claude-haiku-5-5",
    "writer": "claude-haiku-5-5",
    "herald": "claude-haiku-5-5",
    "coordinator": "claude-haiku-5-5",
    "planner": "claude-sonnet-5-5",
    "librarian": "claude-sonnet-5-5",
}


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def usage_from_mapping(data: object) -> dict[str, Any]:
    """Pull tokens_used, cost_usd, and tool_calls out of a session or usage dict."""
    if not isinstance(data, dict):
        return {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    tokens = _as_int(data.get("tokens_used"))
    if tokens is None:
        tokens = _as_int(usage.get("total_tokens"))
    if tokens is None:
        pieces = [
            _as_int(usage.get("input_tokens") if "input_tokens" in usage else data.get("input_tokens")),
            _as_int(usage.get("output_tokens") if "output_tokens" in usage else data.get("output_tokens")),
        ]
        if any(piece is not None for piece in pieces):
            tokens = sum(piece or 0 for piece in pieces)
    cost = _as_float(data.get("cost_usd"))
    if cost is None:
        for key in ("cost_usd", "cost", "total_cost"):
            cost = _as_float(usage.get(key))
            if cost is not None:
                break
    tool_calls = _as_int(data.get("tool_calls"))
    if tool_calls is None:
        tool_calls = _as_int(usage.get("tool_calls"))
    sdk_source = usage if any(key in usage for key in SDK_USAGE_KEYS) else data
    sdk = {
        key: value
        for key in SDK_USAGE_KEYS
        if (value := _as_int(sdk_source.get(key))) is not None
    }
    model = None
    for key in ("model", "usage_model"):
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            model = raw.strip()
            break
    out: dict[str, Any] = {}
    if tokens is not None:
        out["tokens_used"] = tokens
    if cost is not None:
        out["cost_usd"] = cost
    if tool_calls is not None:
        out["tool_calls"] = tool_calls
    if sdk:
        out["usage"] = sdk
    if model:
        out["model"] = model
    return out


def usage_from_env(env: object | None = None) -> dict[str, Any]:
    source = env if isinstance(env, dict) else os.environ
    raw: dict[str, Any] = {}
    if source.get("GB_TOKENS_USED"):
        raw["tokens_used"] = source.get("GB_TOKENS_USED")
    if source.get("GB_COST_USD"):
        raw["cost_usd"] = source.get("GB_COST_USD")
    if source.get("GB_TOOL_CALLS"):
        raw["tool_calls"] = source.get("GB_TOOL_CALLS")
    # The env values are strings. Parse them the same way as JSON numbers.
    parsed: dict[str, Any] = {}
    tokens = _as_int(_number_from_env(raw.get("tokens_used")))
    cost = _as_float(_number_from_env(raw.get("cost_usd")))
    tools = _as_int(_number_from_env(raw.get("tool_calls")))
    if tokens is not None:
        parsed["tokens_used"] = tokens
    if cost is not None:
        parsed["cost_usd"] = cost
    if tools is not None:
        parsed["tool_calls"] = tools
    return parsed


def _number_from_env(value: object) -> object:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return None
    try:
        if "." in text:
            return float(text)
        return int(text)
    except ValueError:
        return None


def usage_from_home(home: Path, *, not_before: datetime | None = None) -> dict[str, Any]:
    """Newest session file under the profile home, optionally mtime-filtered."""
    files: list[Path] = []
    for name in SESSION_DIR_NAMES:
        root = home.joinpath(*name.split("/"))
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if path.is_file() and path.suffix in {".json", ".jsonl"}:
                files.append(path)
    files.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    for path in files[:MAX_SESSION_FILES]:
        if not_before is not None:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            if mtime < not_before:
                continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size > MAX_SESSION_BYTES or size == 0:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        found = _usage_in_text(text, path.suffix)
        if found:
            return found
    return {}


def _usage_in_text(text: str, suffix: str) -> dict[str, Any]:
    if suffix == ".jsonl":
        lines = [line for line in text.splitlines() if line.strip()]
        for line in reversed(lines[-50:]):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            found = usage_from_mapping(parsed)
            if found:
                return found
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return usage_from_mapping(parsed)


def merged_usage(home: Path, env: object | None = None, *, not_before: datetime | None = None) -> dict[str, Any]:
    found = usage_from_home(home, not_before=not_before)
    override = usage_from_env(env)
    found.update(override)
    return found


def unwrap_tool(result: object) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise RuntimeError("tool result is not an object")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            try:
                parsed = json.loads(block.get("text") or "")
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return result


def stale_runs(runs: list[dict[str, Any]], *, now: datetime, grace: timedelta = GRACE) -> list[dict[str, Any]]:
    chosen: list[dict[str, Any]] = []
    for run in runs:
        if not isinstance(run, dict) or run.get("finished_at"):
            continue
        started = parse_time(run.get("started_at"))
        if started is None or now - started < grace:
            continue
        if not run.get("run_id"):
            continue
        chosen.append(run)
    return chosen


def finish_args(
    run: dict[str, Any],
    usage: dict[str, Any] | None,
    *,
    model: str | None = None,
) -> dict[str, Any]:
    """Finish payload. Explicit tokens_used and cost_usd are passed through.

    `usage` is the SDK object when the session had those fields. `model`
    lets the server price a usage object. A reaper close on the server is
    `failed` with `reaped: true`; this closer uses `failed` and does not
    send a status named abandoned.
    """
    args: dict[str, Any] = {"run_id": run["run_id"], "status": "failed"}
    usage = usage or {}
    for key in ("tokens_used", "cost_usd", "tool_calls"):
        if usage.get(key) is not None:
            args[key] = usage[key]
    sdk = usage.get("usage")
    if isinstance(sdk, dict) and sdk:
        args["usage"] = sdk
    chosen = usage.get("model") or model
    if isinstance(chosen, str) and chosen:
        args["model"] = chosen
    return args


def finish_stale_runs(
    client: Any,
    role: str,
    home: Path,
    *,
    now: datetime | None = None,
    env: object | None = None,
) -> list[str]:
    """Finish this role's open runs older than the grace window. Returns run ids closed."""
    now = now or datetime.now(timezone.utc)
    since = (now - LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = unwrap_tool(client.call_tool("runs_list", {"role": role, "since": since, "limit": 500}))
    runs = payload.get("runs")
    if not isinstance(runs, list):
        raise RuntimeError("runs_list result carries no runs list")
    stale = stale_runs(runs, now=now)
    if not stale:
        return []
    newest = max(stale, key=lambda run: parse_time(run.get("started_at")) or now)
    closed: list[str] = []
    for run in stale:
        started = parse_time(run.get("started_at"))
        usage = None
        if run is newest:
            usage = merged_usage(home, env, not_before=started)
        try:
            client.call_tool(
                "runs_finish",
                finish_args(run, usage, model=ROLE_MODELS.get(role)),
            )
        except Exception:
            continue
        closed.append(str(run["run_id"]))
    return closed


def main() -> int:
    """Close stale runs for the profile that owns this script. Does not wake anyone."""
    import sys

    scripts = Path(__file__).resolve().parent
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    import gate

    home = scripts.parent
    role = home.name
    token = gate.load_token(home, role)
    client = gate.McpClient(token)
    client.initialize()
    closed = finish_stale_runs(client, role, home)
    print(json.dumps({"closed": closed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
