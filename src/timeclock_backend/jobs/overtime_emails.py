"""Overtime hours emails: when one is due (warning, reached, reset) and what it says.

Pure decision and wording; the week's totals, sending and scheduling live elsewhere. Spec §4 gives the rules, §5 the text.
"""

# Standard library imports
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

# Third party imports
from timeclock_schema.enums import OvertimeEmailKind

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Sequence

  # Third party imports
  from timeclock_schema.models import OvertimeEmail, Settings

_WARNING = OvertimeEmailKind.WARNING
_REACHED = OvertimeEmailKind.REACHED
_RESET = OvertimeEmailKind.RESET


@dataclass(frozen=True)
class Lines:
  """The two lines, from the current settings (spec §4.1)."""

  warning: timedelta
  reached: timedelta
  lead_minutes: int

  @classmethod
  def from_settings(cls, settings: Settings) -> Lines:
    """The lines for these settings."""
    reached = timedelta(seconds=int(settings.weekly_hours_alert * 3600))
    return cls(reached - timedelta(minutes=settings.overtime_warning_minutes), reached, settings.overtime_warning_minutes)


@dataclass(frozen=True)
class Status:
  """One employee's week now: paid total, whether a shift is open, whether paid time is growing."""

  total: timedelta
  on_clock: bool  # state not OFF
  accruing: bool  # WORKING or ON_BREAK; at lunch the total stands still


@dataclass(frozen=True)
class Due:
  """An email to send; fields mirror the `overtime_emails` row's columns."""

  kind: OvertimeEmailKind
  warning_line: timedelta | None
  reached_line: timedelta | None
  resets: frozenset[OvertimeEmailKind] | None


def done(history: Sequence[OvertimeEmail | Due], lines: Lines) -> frozenset[OvertimeEmailKind]:
  """The kinds done at the current lines, from one employee-week's emails, oldest first.

  A fold: a set line records that kind's line, a RESET clears the kinds it names. A kind is done only at the line it was
  sent at, so a settings change makes it due again at the new line. A REACHED email records both lines, so the warning is
  done with it.
  """
  recorded: dict[OvertimeEmailKind, timedelta] = {}
  for email in history:
    if email.warning_line is not None:
      recorded[_WARNING] = email.warning_line
    if email.reached_line is not None:
      recorded[_REACHED] = email.reached_line
    for kind in email.resets or ():
      recorded.pop(kind, None)
  current = {_WARNING: lines.warning, _REACHED: lines.reached}
  return frozenset(kind for kind, line in recorded.items() if line == current[kind])


def decide(status: Status, history: Sequence[OvertimeEmail], lines: Lines) -> list[Due]:
  """The emails due now (spec §4.3, §4.4): a reset for done lines above the total, then at most one warning or reached."""
  current = {_WARNING: lines.warning, _REACHED: lines.reached}
  done_kinds = done(history, lines)
  resets = frozenset(kind for kind in done_kinds if current[kind] > status.total)
  due: list[Due] = []
  if resets:
    due.append(Due(_RESET, None, None, resets))
    done_kinds -= resets
  # Off the clock nothing but a reset goes; the rest waits for the next clock-in.
  if status.on_clock:
    if status.total >= lines.reached:
      if _REACHED not in done_kinds:
        due.append(Due(_REACHED, lines.warning, lines.reached, None))
    elif status.total >= lines.warning and _WARNING not in done_kinds:
      due.append(Due(_WARNING, lines.warning, None, None))
  return due


def next_due(status: Status, done_kinds: frozenset[OvertimeEmailKind], lines: Lines, now: datetime) -> datetime | None:
  """When this employee next reaches a line not done, if paid time is growing (it grows at most as fast as the clock)."""
  if not status.accruing:
    return None
  if _WARNING not in done_kinds and status.total < lines.warning:
    return now + (lines.warning - status.total)
  if _REACHED not in done_kinds and status.total < lines.reached:
    return now + (lines.reached - status.total)
  return None


def render(due: Due, *, name: str, total: timedelta, lines: Lines, week_start: date, now_local: datetime) -> tuple[str, str]:
  """The (subject, body) of an email, as written in spec §5."""

  def count(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"

  def clock(t: datetime) -> str:
    return f"{t:%I:%M %p}".lstrip("0")  # Windows has no %-I

  def line_text(line: timedelta) -> str:
    hours, minutes = divmod(int(line.total_seconds()) // 60, 60)
    return count(hours, "hour") if minutes == 0 else f"{count(hours, 'hour')} {count(minutes, 'minute')}"

  hours, minutes = divmod(int(total.total_seconds()) // 60, 60)
  total_text = f"{count(hours, 'hour')} {count(minutes, 'minute')}"
  week_end = week_start + timedelta(days=6)
  week = f"{week_start:%A, %B} {week_start.day} to {week_end:%A, %B} {week_end.day}"
  reached_text = line_text(lines.reached)
  at = clock(now_local)

  if due.kind is _WARNING:
    reach_at = clock(now_local + (lines.reached - total))
    return (
      f"[Overtime Hours Warning] {name} will reach {reached_text} this week at about {reach_at}",
      (
        f"{name} has {total_text} of paid time this week ({week}), as of {at}.\n"
        f"If they keep working, they'll reach {reached_text} at about {reach_at}."
      ),
    )
  if due.kind is _REACHED:
    return (
      f"[Overtime Hours Reached] {name} has reached {reached_text} this week",
      (
        f"{name} has reached {reached_text} of paid time this week ({week}): {total_text} as of {at}. "
        f"Any more time on the clock this week is over {reached_text}."
      ),
    )

  reset = due.resets or frozenset()
  warning_email = f"{lines.lead_minutes}-minute warning"
  hours_email = (
    f"{lines.reached.total_seconds() // 3600:.0f}-hour email"
    if lines.reached % timedelta(hours=1) == timedelta(0)
    else f"email at {reached_text}"
  )
  if reset == frozenset({_WARNING, _REACHED}):
    again = f"The {warning_email} and the {hours_email} will be sent again if they reach those marks."
  elif reset == frozenset({_REACHED}):
    again = f"The {hours_email} will be sent again if they reach {reached_text}."
  else:
    again = f"The {warning_email} will be sent again if they reach {line_text(lines.warning)}."
  lowest = line_text(lines.warning if _WARNING in reset else lines.reached)
  return (
    f"[Overtime Hours Reset] {name} is back under {lowest} this week",
    f"After a change to their punches, {name} now has {total_text} of paid time this week ({week}), as of {at}. {again}",
  )
