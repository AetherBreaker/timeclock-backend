"""The overtime emails' decision and wording: pure functions, no database."""
# Status flags read clearer positionally here, and now_local is a naive local wall time by design.
# ruff: noqa: FBT003, DTZ001

# Standard library imports
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

# Third party imports
from timeclock_schema.enums import OvertimeEmailKind
from timeclock_schema.models import OvertimeEmail

# First party imports
from timeclock_backend.jobs.overtime_emails import Due, Lines, Status, decide, next_due, render

WARNING = OvertimeEmailKind.WARNING
REACHED = OvertimeEmailKind.REACHED
RESET = OvertimeEmailKind.RESET


def hm(hours: int, minutes: int = 0) -> timedelta:
  return timedelta(hours=hours, minutes=minutes)


L = Lines(hm(39, 30), hm(40), 30)
W_LINE = hm(39, 30)
R_LINE = hm(40)
_next_id = iter(range(1, 1000))


def row(
  kind: OvertimeEmailKind,
  warning: timedelta | None = None,
  reached: timedelta | None = None,
  resets: tuple[OvertimeEmailKind, ...] | None = None,
) -> OvertimeEmail:
  return OvertimeEmail(
    id=next(_next_id),
    employee_id=1,
    week_of=date(2026, 11, 30),
    kind=kind,
    warning_line=warning,
    reached_line=reached,
    resets=resets,
    total=hm(0),
    subject="s",
    body="b",
    created_at=datetime(2026, 12, 1, tzinfo=UTC),
  )


BOTH_SENT = [row(WARNING, W_LINE), row(REACHED, W_LINE, R_LINE)]


def test_warning_at_its_line_on_the_clock() -> None:
  assert decide(Status(hm(39, 30), True, True), [], L) == [Due(WARNING, W_LINE, None, None)]


def test_reached_carries_both_lines() -> None:
  assert decide(Status(hm(40), True, True), [row(WARNING, W_LINE)], L) == [Due(REACHED, W_LINE, R_LINE, None)]


def test_past_the_limit_sends_only_reached() -> None:
  assert decide(Status(hm(40, 17), True, True), [], L) == [Due(REACHED, W_LINE, R_LINE, None)]


def test_off_the_clock_waits_for_clock_in() -> None:
  assert decide(Status(hm(39, 45), False, False), [], L) == []


def test_done_emails_are_not_sent_again() -> None:
  assert decide(Status(hm(40, 5), True, True), BOTH_SENT, L) == []


def test_a_drop_under_the_limit_resets_reached_only() -> None:
  assert decide(Status(hm(39, 45), True, True), BOTH_SENT, L) == [Due(RESET, None, None, frozenset({REACHED}))]


def test_a_drop_under_the_warning_resets_both() -> None:
  assert decide(Status(hm(38, 50), True, True), BOTH_SENT, L) == [Due(RESET, None, None, frozenset({WARNING, REACHED}))]


def test_a_reset_while_off_the_clock_still_goes() -> None:
  assert decide(Status(hm(38, 50), False, False), BOTH_SENT, L) == [Due(RESET, None, None, frozenset({WARNING, REACHED}))]


def test_after_a_reset_the_line_sends_again() -> None:
  history = [*BOTH_SENT, row(RESET, resets=(WARNING, REACHED))]
  assert decide(Status(hm(39, 30), True, True), history, L) == [Due(WARNING, W_LINE, None, None)]


def test_a_raised_limit_sends_reached_again_without_a_reset() -> None:
  raised = Lines(hm(44, 30), hm(45), 30)
  history = [row(REACHED, W_LINE, R_LINE)]
  assert decide(Status(hm(41), True, True), history, raised) == []
  assert decide(Status(hm(45), True, True), history, raised) == [Due(REACHED, hm(44, 30), hm(45), None)]


def test_no_warning_past_the_limit_after_a_lead_change() -> None:
  longer_lead = Lines(hm(39), hm(40), 60)
  assert decide(Status(hm(40, 10), True, True), [row(REACHED, W_LINE, R_LINE)], longer_lead) == []


def test_next_due_is_the_next_line_not_done() -> None:
  now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
  on = Status(hm(39), True, True)
  assert next_due(on, frozenset(), L, now) == now + timedelta(minutes=30)
  assert next_due(on, frozenset({WARNING}), L, now) == now + timedelta(minutes=60)
  assert next_due(on, frozenset({WARNING, REACHED}), L, now) is None
  assert next_due(Status(hm(39), True, False), frozenset(), L, now) is None


def test_render_matches_the_spec_wording() -> None:
  week = date(2026, 11, 30)
  weekspan = "Monday, November 30 to Sunday, December 6"
  at = datetime(2026, 12, 2, 14, 14)
  subject, body = render(Due(WARNING, W_LINE, None, None), name="Ann Smith", total=W_LINE, lines=L, week_start=week, now_local=at)
  assert subject == "[Overtime Hours Warning] Ann Smith will reach 40 hours this week at about 2:44 PM"
  assert body == (
    f"Ann Smith has 39 hours 30 minutes of paid time this week ({weekspan}), as of 2:14 PM. "
    "If they keep working, they'll reach 40 hours at about 2:44 PM."
  )

  at = datetime(2026, 12, 2, 14, 44)
  subject, body = render(Due(REACHED, W_LINE, R_LINE, None), name="Ann Smith", total=R_LINE, lines=L, week_start=week, now_local=at)
  assert subject == "[Overtime Hours Reached] Ann Smith has reached 40 hours this week"
  assert body == (
    f"Ann Smith has reached 40 hours of paid time this week ({weekspan}): 40 hours 0 minutes as of 2:44 PM. "
    "Any more time on the clock this week is over 40 hours."
  )

  at = datetime(2026, 12, 2, 16, 10)
  both = Due(RESET, None, None, frozenset({WARNING, REACHED}))
  subject, body = render(both, name="Ann Smith", total=hm(38, 50), lines=L, week_start=week, now_local=at)
  assert subject == "[Overtime Hours Reset] Ann Smith is back under 39 hours 30 minutes this week"
  assert body == (
    f"After a change to their punches, Ann Smith now has 38 hours 50 minutes of paid time this week ({weekspan}), as of 4:10 PM. "
    "The 30-minute warning and the 40-hour email will be sent again if they reach those marks."
  )

  only_reached = Due(RESET, None, None, frozenset({REACHED}))
  subject, body = render(only_reached, name="Ann Smith", total=hm(39, 45), lines=L, week_start=week, now_local=at)
  assert subject == "[Overtime Hours Reset] Ann Smith is back under 40 hours this week"
  assert body.endswith("The 40-hour email will be sent again if they reach 40 hours.")

  only_warning = Due(RESET, None, None, frozenset({WARNING}))
  subject, body = render(only_warning, name="Ann Smith", total=hm(38), lines=L, week_start=week, now_local=at)
  assert subject == "[Overtime Hours Reset] Ann Smith is back under 39 hours 30 minutes this week"
  assert body.endswith("The 30-minute warning will be sent again if they reach 39 hours 30 minutes.")


def test_render_singulars_and_floored_minutes() -> None:
  lines = Lines(hm(0, 59), hm(1, 1), 2)
  at = datetime(2026, 12, 2, 9, 5)
  total = timedelta(minutes=1, seconds=59)
  _, body = render(
    Due(RESET, None, None, frozenset({WARNING, REACHED})),
    name="Ann Smith",
    total=total,
    lines=lines,
    week_start=date(2026, 11, 30),
    now_local=at,
  )
  assert "has 0 hours 1 minute of paid time" in body
  assert "as of 9:05 AM" in body
  assert body.endswith("The 2-minute warning and the email at 1 hour 1 minute will be sent again if they reach those marks.")


def test_render_names_a_fractional_limit() -> None:
  lines = Lines(hm(37), hm(37, 30), 30)
  week = date(2026, 11, 30)
  at = datetime(2026, 12, 2, 14, 44)
  subject, _ = render(
    Due(REACHED, hm(37), hm(37, 30), None), name="Ann Smith", total=hm(37, 30), lines=lines, week_start=week, now_local=at
  )
  assert subject == "[Overtime Hours Reached] Ann Smith has reached 37 hours 30 minutes this week"
  _, body = render(
    Due(RESET, None, None, frozenset({REACHED})), name="Ann Smith", total=hm(37), lines=lines, week_start=week, now_local=at
  )
  assert body.endswith("The email at 37 hours 30 minutes will be sent again if they reach 37 hours 30 minutes.")


def test_the_warning_time_counts_elapsed_time_across_a_dst_change() -> None:
  # 00:30 EDT on the night clocks go back, two real hours later is 1:30 AM EST, not the 2:30 wall-clock arithmetic gives.
  lines = Lines(hm(38), hm(40), 120)
  now_local = datetime(2026, 11, 1, 0, 30, tzinfo=ZoneInfo("America/New_York"))
  subject, _ = render(
    Due(WARNING, lines.warning, None, None),
    name="Ann Lee",
    total=hm(38),
    lines=lines,
    week_start=date(2026, 10, 26),
    now_local=now_local,
  )
  assert subject.endswith("at about 1:30 AM")
