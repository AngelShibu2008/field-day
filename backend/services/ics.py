"""iCalendar (RFC 5545) export for a plan's sessions.

Times are written in UTC (`…Z`) so no VTIMEZONE block is needed. Lines end in CRLF, text is
escaped (backslash, semicolon, comma, newline) and folded at 75 octets. UIDs are stable per
session so re-importing updates rather than duplicates. Tentative sessions (no forecast yet)
are exported with STATUS:TENTATIVE.
"""

from datetime import datetime, timezone
from typing import Any

PRODID = "-//Sunpocket//exercise planner//EN"


def escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")
    )


def fold(line: str) -> str:
    """Fold to 75 octets per line (continuation lines start with one space)."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts, current = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(current) + len(b) > (75 if not parts else 74):
            parts.append(current.decode("utf-8"))
            current = b""
        current += b
    parts.append(current.decode("utf-8"))
    return "\r\n ".join(parts)


def _utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# The UID host predates the rename to Sunpocket; kept so re-imported plans update instead of duplicating.
def plan_to_ics(plan: Any, host: str = "fieldday.local") -> str:
    now = _utc(int(datetime.now(timezone.utc).timestamp()))
    from .activities import label as activity_label
    from .planner import goal_for

    def session_label(sess: Any) -> str:
        g = goal_for(plan, sess.candidate)
        return getattr(g, "label", None) or activity_label(g.activity)

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{escape('Sunpocket plan')}",
    ]
    for s in sorted(plan.sessions, key=lambda s: s.candidate.start_epoch):
        c = s.candidate
        minutes = (c.end_epoch - c.start_epoch) // 60
        tentative = bool(c.display.get("provisional"))
        description = s.explanation or ""
        if tentative:
            description = "Tentative: no forecast for this day yet. " + description
        lines += [
            "BEGIN:VEVENT",
            f"UID:session-{s.id}-plan-{plan.id}@{host}",
            f"DTSTAMP:{now}",
            f"DTSTART:{_utc(c.start_epoch)}",
            f"DTEND:{_utc(c.end_epoch)}",
            f"SUMMARY:{escape(f'{session_label(s)} ({minutes} min)')}",
            f"LOCATION:{escape(plan.location.name)}",
            f"DESCRIPTION:{escape(description.strip())}",
            f"STATUS:{'TENTATIVE' if tentative else 'CONFIRMED'}",
            "TRANSP:OPAQUE",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(line) for line in lines) + "\r\n"
