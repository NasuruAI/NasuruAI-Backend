"""A calendar feed of the candidate's own deadlines (web.md §10.4 "Add to
calendar"): one all-day VEVENT per tracked application deadline. No library
needed — the format is a handful of fixed fields."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

_FOLD = 74  # RFC 5545 §3.1: lines longer than 75 octets should be folded


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    if len(line) <= _FOLD:
        return line
    parts = [line[:_FOLD]]
    rest = line[_FOLD:]
    while rest:
        parts.append(" " + rest[: _FOLD - 1])
        rest = rest[_FOLD - 1 :]
    return "\r\n".join(parts)


def build(deadlines: list[dict], *, now: datetime | None = None) -> str:
    """``deadlines``: ``{id, title, organisation, date, note}``. Each becomes a
    day-long event on its deadline date, so it shows on the day it's due."""
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Nasuru AI//Deadlines//EN", "CALSCALE:GREGORIAN"]
    for item in deadlines:
        due: date = item["date"]
        summary = f"{item['title']} deadline"
        if item.get("organisation"):
            summary += f" — {item['organisation']}"
        lines += [
            "BEGIN:VEVENT",
            f"UID:deadline-{item['id']}@nasuru.ai",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{due:%Y%m%d}",
            f"DTEND;VALUE=DATE:{due + timedelta(days=1):%Y%m%d}",
            f"SUMMARY:{_escape(summary)}",
        ]
        if item.get("note"):
            lines.append(f"DESCRIPTION:{_escape(item['note'])}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"
