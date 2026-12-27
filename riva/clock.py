"""Human wording of the local clock, and the context line given to the model."""

from __future__ import annotations

from datetime import datetime

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def time_phrase(hour: int, minute: int) -> str:
    """Say a wall-clock time the way a person would: '3:48 in the morning'."""
    if hour == 0 and minute == 0:
        return "midnight"
    if hour == 12 and minute == 0:
        return "noon"
    if 1 <= hour <= 11:
        part = "in the morning"
    elif 12 <= hour <= 17:
        part = "in the afternoon"
    elif 18 <= hour <= 21:
        part = "in the evening"
    else:
        part = "at night"
    return f"{(hour % 12) or 12}:{minute:02d} {part}"


def moment(now: datetime | None = None) -> str:
    """The context line put in front of what the user says (without brackets)."""
    now = now or datetime.now().astimezone()
    day = DAYS[now.weekday()]
    month = MONTHS[now.month - 1]
    return f"{day} {now.day} {month} {now.year}, {time_phrase(now.hour, now.minute)}"


def context_line(now: datetime | None = None) -> str:
    return f"[{moment(now)}.]"


if __name__ == "__main__":  # tiny self-check
    for h, m, want in [
        (0, 0, "midnight"),
        (3, 48, "3:48 in the morning"),
        (12, 0, "noon"),
        (12, 24, "12:24 in the afternoon"),
        (17, 33, "5:33 in the afternoon"),
        (23, 5, "11:05 at night"),
    ]:
        got = time_phrase(h, m)
        assert got == want, (h, m, got, want)
    print(context_line())
