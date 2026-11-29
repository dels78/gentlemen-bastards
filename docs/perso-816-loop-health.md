# PERSO-816: Herald `loop_health.py` execution

Linear **PERSO-816** adds `dist/herald/scripts/loop_health.py`, run deterministically by Herald's cron pre-run gate (`scripts/gate.py`) before the model composes a digest; Herald reads the result from the gate's Script Output (see `bots/herald/INSTRUCTIONS.md`).

## How Hermes runs it (same as `gate.py`)

1. Hermes lays `dist/herald/scripts/*` into the Herald profile home as `<home>/scripts/`.
2. The Herald model run has no shell tool, so the check runs in the cron pre-run gate instead: Herald's rendered `scripts/gate.py` (only Herald's; other roles' gates render with no loop-health code) calls `loop_health.compute_report()` on its already-initialized MCP client and prints the report as one JSON line keyed `loop_health`, then the final `{"wakeAgent": ...}` line. Hermes injects the gate's full stdout into the prompt as a "Script Output" block and parses only the last non-empty line as the wake decision. INSTRUCTIONS tell Herald to read the `loop_health` line from that block (missing or unparseable means degraded).
   - Wake rule: wake if any wake-kind artifact is unprocessed OR the health status is `degraded`.
   - If the health check raises, the gate prints a degraded `loop_health` line (code `loop_health_error`) and still prints the wake line; it never crashes on health.
   - Each health request is capped at `LOOP_HEALTH_TIMEOUT_SECONDS` (10 s) instead of the gate's 30 s, so the check adds at most ~20 s to the gate; a timeout becomes a degraded `loop_health_error` line.
   - `python3 scripts/loop_health.py` remains available for manual runs.
3. `loop_health.py` imports `McpClient`, `load_token`, and `extract_items` from sibling `scripts/gate.py` — the same stdlib streamable-HTTP client the wake gate uses.

## Token and MCP endpoint

| Item | Value |
|------|--------|
| Profile home directory name | `herald` (derived from dist layout) |
| Token env var | `MCP_SERVICE_TOKEN_HERALD` in `<home>/.env` |
| MCP URL | `http://personal-mcp.personal-mcp.svc.cluster.local:80/mcp` (constant in `gate.py`; matches `dist/herald/config.yaml` `mcp_servers.personal-mcp.url`) |
| Auth header | `Authorization: Bearer ${MCP_SERVICE_TOKEN_HERALD}` (config.yaml; gate.py reads the resolved value from `.env`) |

## personal-mcp scope (herald subject)

From `dels78/personal-mcp` → `src/auth/tool_scopes.json`, subject `herald` has `group:artifacts` and `group:runs`, which include `artifacts_list` and `runs_list`. The store does not restrict `unprocessed_for` to the caller's role — Herald may query `unprocessed_for: coordinator`.

## Tool calls issued

```text
artifacts_list(type="question", unprocessed_for="coordinator", limit=500)
runs_list(role="coordinator", limit=500, since=<oldest_question_created_at − 2h>)
```

`runs_list` in personal-mcp sorts by `started_at` ascending and returns the oldest *N* rows (`list_runs` in `src/tools/artifacts.py`). Without `since`, a `limit` of 100 only sees ancient Coordinator runs. `loop_health.py` passes `since` from the oldest waiting Question (minus two hours) so recent finishes stay in the window.

Payload shapes match `ArtifactStore.list_artifacts` / `list_runs` in personal-mcp `src/tools/artifacts.py` (see `generator/fixtures/personal_mcp_perso816_payloads.json` and `generator/test_personal_mcp_payload_contract.py`).

## Dry-run in repo

Unit tests execute the **rendered** `dist/herald/scripts/loop_health.py` with a fake `McpClient` that records tool names and arguments (no cluster required). `bots/validate.py` checks Herald's rendered `config.yaml` includes both tools.