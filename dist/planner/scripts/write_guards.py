"""Writer preflight for a linear create_issue. Refusing here is the spec.

The Writer has no shell on the cron tick, so the instructions state the same
checks in prose. Tests lock this function so the prose and the rule stay one
check: a real title, a source line that starts with 🔗, a source-url-id
marker, and a due date that is still in the future.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
SOURCE_MARK = "source-url-id"
LINK_PREFIX = "🔗"


def _description(write: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("description", "body", "comment"):
        value = write.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value)
    return "\n".join(parts)


def _due_in_future(value: object, now: datetime) -> bool:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if isinstance(value, datetime):
        due = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return due > now
    if isinstance(value, date) and not isinstance(value, datetime):
        today = now.astimezone(NEW_YORK).date()
        return value > today
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    if "T" in text or text.endswith("Z") or "+" in text[1:]:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return False
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed > now
    try:
        parsed_date = date.fromisoformat(text[:10])
    except ValueError:
        return False
    today = now.astimezone(NEW_YORK).date()
    return parsed_date > today


def create_issue_problems(write: dict[str, Any], now: datetime) -> list[str]:
    """Missing pieces of a create_issue, in a stable order. Empty means send it.

    Non-create writes return an empty list: this guard does not judge them.
    """
    if write.get("system") != "linear" or write.get("action") != "create_issue":
        return []
    problems: list[str] = []
    object_ref = str(write.get("object_ref") or "").strip()
    title = write.get("title")
    title_text = title.strip() if isinstance(title, str) else ""
    if (
        not title_text
        or title_text == object_ref
        or title_text.startswith("gmail:")
        or title_text.startswith("linear:")
    ):
        problems.append("title")
    description = _description(write)
    if not any(line.strip().startswith(LINK_PREFIX) for line in description.splitlines()):
        problems.append("source line")
    if SOURCE_MARK not in description:
        problems.append("source-url-id")
    if not _due_in_future(write.get("due_date"), now):
        problems.append("due_date")
    return problems
