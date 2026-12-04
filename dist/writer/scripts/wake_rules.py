"""Pure wake rules shared by every rendered gate (not a Hermes entrypoint).

The gate asks personal-mcp who is unprocessed, then applies these rules
before it prints wakeAgent. Reports are not a wake kind for roles that do
not consume them; that list lives in role-configs.json. This module decides
the cases the list call cannot: a consult counts only when it is addressed
to this role, and Coordinator does not re-wake on a question a completed
run already saw.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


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


def consult_request_for_role(artifact: dict[str, Any], role: str) -> bool:
    """True when this consult-request's payload names `role` as responder."""
    payload = artifact.get("payload") if isinstance(artifact.get("payload"), dict) else {}
    return payload.get("responder") == role


def response_addressed_to(summary: dict[str, Any], request_ids: set[str]) -> bool:
    """True when a consult-response summary names one of this role's requests.

    List rows carry `refs` and not `payload`. The requester is the producer
    of the request, so the gate intersects `refs.request_id` with the ids of
    requests this role produced.
    """
    refs = summary.get("refs") if isinstance(summary.get("refs"), dict) else {}
    request_id = refs.get("request_id")
    return isinstance(request_id, str) and request_id in request_ids


def question_key(item: dict[str, Any]) -> tuple[str, str]:
    """(item_ref, class) for dedupe. Class lives on refs so the index row has it."""
    refs = item.get("refs") if isinstance(item.get("refs"), dict) else {}
    item_ref = refs.get("item_ref")
    if not isinstance(item_ref, str) or not item_ref.strip():
        item_ref = str(item.get("id") or "")
    klass = refs.get("class")
    if not isinstance(klass, str):
        klass = ""
    return (item_ref.strip(), klass.strip())


def _empty_state() -> dict[str, Any]:
    return {"presented": {}, "suppressed_keys": []}


def present_questions(
    items: list[dict[str, Any]],
    state: dict[str, Any] | None,
    runs: list[dict[str, Any]],
    *,
    now_iso: str,
) -> tuple[bool, dict[str, Any]]:
    """Whether Coordinator should wake for these unprocessed questions.

    `items` is oldest-first. One question per (item_ref, class) is the
    representative (the oldest). It does not wake again after a run that
    started at or after it was presented has finished with status
    `completed`, or while such a run is still open. A finished `failed` run
    does not suppress: the question was not handled. Newer duplicates of a
    suppressed key do not wake either.
    """
    incoming = state if isinstance(state, dict) else {}
    presented_in = incoming.get("presented") if isinstance(incoming.get("presented"), dict) else {}
    suppressed = incoming.get("suppressed_keys")
    suppressed_keys = set(suppressed) if isinstance(suppressed, list) else set()

    oldest: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        key = question_key(item)
        if key not in oldest:
            oldest[key] = item

    presented: dict[str, dict[str, str]] = {}
    for art_id, record in presented_in.items():
        if isinstance(record, dict) and isinstance(record.get("at"), str):
            presented[str(art_id)] = {
                "at": record["at"],
                "item_ref": str(record.get("item_ref") or ""),
                "class": str(record.get("class") or ""),
            }

    def run_covers(presented_at: str, *, completed_only: bool) -> bool:
        presented_dt = parse_time(presented_at)
        if presented_dt is None:
            return False
        for run in runs:
            if not isinstance(run, dict):
                continue
            started = parse_time(run.get("started_at"))
            if started is None or started < presented_dt:
                continue
            finished = bool(run.get("finished_at"))
            if not finished:
                if not completed_only:
                    return True
                continue
            if run.get("status") == "completed":
                return True
        return False

    for art_id, record in list(presented.items()):
        if run_covers(record["at"], completed_only=True):
            suppressed_keys.add(f"{record['item_ref']}\t{record['class']}")
            del presented[art_id]

    wake_ids: list[dict[str, Any]] = []
    for key, item in oldest.items():
        token = f"{key[0]}\t{key[1]}"
        if token in suppressed_keys:
            continue
        art_id = str(item["id"])
        record = presented.get(art_id)
        if record is not None and run_covers(record["at"], completed_only=False):
            continue
        wake_ids.append(item)

    for item in wake_ids:
        key = question_key(item)
        presented[str(item["id"])] = {
            "at": now_iso,
            "item_ref": key[0],
            "class": key[1],
        }

    if len(presented) > 2000:
        for art_id in list(presented)[: len(presented) - 2000]:
            del presented[art_id]
    keys_out = sorted(suppressed_keys)[-2000:]
    return bool(wake_ids), {"presented": presented, "suppressed_keys": keys_out}


def load_state(text: str | None) -> dict[str, Any]:
    if not text:
        return _empty_state()
    import json

    try:
        data = json.loads(text)
    except ValueError:
        return _empty_state()
    if not isinstance(data, dict):
        return _empty_state()
    return data
