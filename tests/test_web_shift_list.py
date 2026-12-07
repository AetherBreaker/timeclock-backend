"""Tests for the shift list (spec 2026-11-05 §7, mockup screens B and I), over real databases."""

# Standard library imports
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

# Third party imports
from nicegui import ui
from page_sim import sign_in

# First party imports
from timeclock_backend.web import text

if TYPE_CHECKING:
  # Standard library imports
  from uuid import UUID

  # Third party imports
  import pytest
  from page_sim import DbPage, PageUnderTest

NY = ZoneInfo("America/New_York")


def _ny(day: int, clock: str, month: int = 11) -> datetime:
  return datetime.combine(date(2026, month, day), time.fromisoformat(clock), tzinfo=NY).astimezone(UTC)


def _shift(page: DbPage, employee: int, day: int, start: str, end: str | None, *, month: int = 11) -> UUID:
  first = page.db.punch(employee, "clock_in", _ny(day, start, month))
  if end is not None:
    page.db.punch(employee, "clock_out", _ny(day, end, month))
  return first


def _cards(page: DbPage) -> list[str]:
  """The employee cards' markers, top to bottom."""
  cards = sorted(page.user.find(marker="employee-card").elements, key=lambda e: e.id)
  markers = [card._markers for card in cards]  # pyright: ignore[reportPrivateUsage]
  return [next(m for m in found if m.startswith("employee-") and m != "employee-card") for found in markers]


def _set(page: DbPage, marker: str, value: object) -> None:
  assert page.user.client is not None
  with page.user.client:
    [select] = page.user.find(marker=marker).elements
    assert isinstance(select, ui.select)
    select.set_value(value)


async def test_the_list_opens_on_this_week_sorted_by_first_name_with_week_totals(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  cy = db_page.db.employee("Cy", "Adams", "56")
  _shift(db_page, cy, 2, "07:00", "15:30")
  db_page.db.punch(cy, "break_start", _ny(2, "10:00"))
  db_page.db.punch(cy, "break_end", _ny(2, "10:15"))
  _shift(db_page, bob, 3, "08:00", "16:00")
  await db_page.user.open("/")
  await db_page.user.should_see("Nov 2 to 8, 2026")
  assert _cards(db_page) == [f"employee-{bob}", f"employee-{cy}"]
  await db_page.user.should_see("Cy Adams")
  await db_page.user.should_see("ID 56")
  await db_page.user.should_see(marker=f"week-paid-{cy}", content="8:30")
  await db_page.user.should_see(marker=f"week-worked-{cy}", content="8:15")
  await db_page.user.should_see(marker=f"week-paid-{bob}", content="8:00")
  await db_page.user.should_see(marker=f"week-worked-{bob}", content="8:00")
  await db_page.user.should_see("Mon, Nov 2")
  await db_page.user.should_see("1 · 0:15")
  await db_page.user.should_not_see("unpaid")  # Cy's break is all paid


async def test_a_break_past_the_limit_shows_its_unpaid_part_and_the_paid_hours(db_page: DbPage) -> None:
  # The default 15-minute limit leaves 5 of the break's 20 minutes unpaid; paid hours are worked plus paid breaks.
  bob = db_page.db.employees[1]
  first = _shift(db_page, bob, 3, "08:00", "16:00")
  for kind, clock in (("break_start", "10:00"), ("break_end", "10:20"), ("lunch_start", "12:00"), ("lunch_end", "12:30")):
    db_page.db.punch(bob, kind, _ny(3, clock))
  await db_page.user.open("/")
  await db_page.user.should_see("1 · 0:20")
  await db_page.user.should_see(marker=f"unpaid-{first}", content="(0:05 unpaid)")
  await db_page.user.should_see(marker=f"paid-{first}", content="7:25")
  await db_page.user.should_see(marker=f"week-paid-{bob}", content="7:25")
  await db_page.user.should_see(marker=f"week-worked-{bob}", content="7:10")


async def test_employees_with_no_shift_that_week_are_left_out(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  cy = db_page.db.employee("Cy", "Adams", "56")
  _shift(db_page, bob, 27, "08:00", "16:00", month=10)
  _shift(db_page, cy, 3, "08:00", "16:00")
  await db_page.user.open("/")
  await db_page.user.should_see("Cy Adams")
  await db_page.user.should_not_see("Bob Lee")


async def test_an_open_shift_shows_working_and_hours_so_far(db_page: DbPage) -> None:
  _shift(db_page, db_page.db.employees[1], 5, "07:00", None)
  await db_page.user.open("/")
  await db_page.user.should_see("2:00 so far")
  await db_page.user.should_see("working")
  await db_page.user.should_see("Working now")


async def test_a_stray_punch_gets_its_own_row(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _shift(db_page, bob, 4, "07:00", "15:30")
  stray = db_page.db.punch(bob, "clock_out", _ny(4, "17:02"))
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"row-{stray}")
  await db_page.user.should_see("Clock out 5:02 PM")
  await db_page.user.should_see("Stray punch")


async def test_the_attention_bar_counts_and_filters(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  monday = _shift(db_page, bob, 2, "07:00", "15:00")
  tuesday = _shift(db_page, bob, 3, "07:01", None)
  db_page.db.punch(bob, "clock_in", _ny(3, "07:04"))
  db_page.db.punch(bob, "clock_out", _ny(3, "15:33"))
  wednesday = _shift(db_page, bob, 4, "07:58", None)
  db_page.db.punch(bob, "clock_out", _ny(4, "23:00"), automatic=True)
  await db_page.user.open("/")
  await db_page.user.should_see("2 shifts need attention this week:")
  await db_page.user.should_see("1 automatic clock-out")
  await db_page.user.should_see("1 extra clock-in")
  db_page.user.find(marker="attention-extra:clock_in").click()
  await db_page.user.should_not_see(marker=f"row-{monday}")
  await db_page.user.should_not_see(marker=f"row-{wednesday}")
  await db_page.user.should_see(marker=f"row-{tuesday}")
  db_page.user.find(marker="attention-only").click()
  await db_page.user.should_see(marker=f"row-{wednesday}")
  await db_page.user.should_see(marker=f"row-{tuesday}")
  await db_page.user.should_not_see(marker=f"row-{monday}")


async def test_filters_combine(db_page: DbPage) -> None:
  warehouse = db_page.db.group("Warehouse")
  bob = db_page.db.employees[1]
  cy = db_page.db.employee("Cy", "Adams", "56", group_id=warehouse, role="manager")
  dee = db_page.db.employee("Dee", "Moss", "78", group_id=warehouse)
  for employee in (bob, cy, dee):
    _shift(db_page, employee, 3, "08:00", "16:00")
  await db_page.user.open("/")
  await db_page.user.should_see("Bob Lee")
  _set(db_page, "filter-group", warehouse)
  await db_page.user.should_not_see("Bob Lee")
  await db_page.user.should_see("Dee Moss")
  _set(db_page, "filter-role", "manager")
  await db_page.user.should_not_see("Dee Moss")
  assert _cards(db_page) == [f"employee-{cy}"]
  _set(db_page, "filter-role", None)
  _set(db_page, "filter-employee", dee)
  await db_page.user.should_not_see("Cy Adams")  # a refresh lands after the event
  assert _cards(db_page) == [f"employee-{dee}"]


async def test_a_group_narrows_the_employee_filter_to_its_people(db_page: DbPage) -> None:
  warehouse = db_page.db.group("Warehouse")
  ann, bob = db_page.db.employees
  dee = db_page.db.employee("Dee", "Moss", "78", group_id=warehouse)
  cy = db_page.db.employee("Cy", "Adams", "56", group_id=warehouse)
  _shift(db_page, bob, 3, "08:00", "16:00")
  await db_page.user.open("/")
  await db_page.user.should_see("Bob Lee")
  [select] = db_page.user.find(marker="filter-employee").elements
  assert isinstance(select, ui.select)
  assert list(select.options) == [None, ann, bob, cy, dee]  # by first name: Ann, Bob, Cy, Dee
  _set(db_page, "filter-group", warehouse)
  assert list(select.options) == [None, cy, dee]
  _set(db_page, "filter-group", None)
  assert list(select.options) == [None, ann, bob, cy, dee]


async def test_a_group_drops_a_chosen_employee_outside_it(db_page: DbPage) -> None:
  warehouse = db_page.db.group("Warehouse")
  bob = db_page.db.employees[1]
  dee = db_page.db.employee("Dee", "Moss", "78", group_id=warehouse)
  for employee in (bob, dee):
    _shift(db_page, employee, 3, "08:00", "16:00")
  await db_page.user.open("/")
  await db_page.user.should_see("Dee Moss")
  _set(db_page, "filter-employee", bob)
  await db_page.user.should_not_see("Dee Moss")
  _set(db_page, "filter-group", warehouse)
  await db_page.user.should_see("Dee Moss")
  [select] = db_page.user.find(marker="filter-employee").elements
  assert isinstance(select, ui.select)
  assert select.value is None
  assert _cards(db_page) == [f"employee-{dee}"]
  # The same from the address: an employee outside the group there is dropped, not an empty list.
  await db_page.user.open(f"/?group={warehouse}&employee={bob}")
  await db_page.user.should_see(marker=f"employee-{dee}")
  assert _cards(db_page) == [f"employee-{dee}"]


async def test_a_role_narrows_the_employee_filter_with_the_group(db_page: DbPage) -> None:
  warehouse = db_page.db.group("Warehouse")
  cy = db_page.db.employee("Cy", "Adams", "56", group_id=warehouse, role="manager")
  dee = db_page.db.employee("Dee", "Moss", "78", group_id=warehouse)
  eve = db_page.db.employee("Eve", "Hart", "90", role="manager")
  for employee in (cy, dee, eve):
    _shift(db_page, employee, 3, "08:00", "16:00")
  await db_page.user.open("/")
  await db_page.user.should_see("Dee Moss")
  [select] = db_page.user.find(marker="filter-employee").elements
  assert isinstance(select, ui.select)
  _set(db_page, "filter-employee", dee)
  await db_page.user.should_not_see("Cy Adams")
  _set(db_page, "filter-role", "manager")  # Dee isn't one: dropped
  await db_page.user.should_see("Cy Adams")
  assert select.value is None
  assert list(select.options) == [None, cy, eve]
  assert _cards(db_page) == [f"employee-{cy}", f"employee-{eve}"]
  _set(db_page, "filter-group", warehouse)
  assert list(select.options) == [None, cy]
  _set(db_page, "filter-role", None)
  assert list(select.options) == [None, cy, dee]
  await db_page.user.open(f"/?role=manager&employee={dee}")
  await db_page.user.should_see(marker=f"employee-{eve}")
  assert _cards(db_page) == [f"employee-{cy}", f"employee-{eve}"]


async def test_your_own_shifts_are_locked(db_page: DbPage) -> None:
  ann = db_page.db.employees[0]
  _shift(db_page, ann, 2, "09:00", "17:30")
  await db_page.user.open("/")
  await db_page.user.should_see("You: another editor changes these")
  await db_page.user.should_see(marker=f"own-{ann}")


async def test_the_week_arrows_move_a_week(db_page: DbPage) -> None:
  _shift(db_page, db_page.db.employees[1], 27, "08:00", "16:00", month=10)
  await db_page.user.open("/")
  await db_page.user.should_not_see("Bob Lee")
  db_page.user.find(marker="week-back").click()
  await db_page.user.should_see("Oct 26 to Nov 1, 2026")
  await db_page.user.should_see("Bob Lee")
  db_page.user.find(marker="this-week").click()
  await db_page.user.should_see("Nov 2 to 8, 2026")
  db_page.user.find(marker="week-next").click()
  await db_page.user.should_see("Nov 9 to 15, 2026")


async def test_an_overnight_shift_shows_in_both_weeks(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  start = db_page.db.punch(bob, "clock_in", _ny(8, "22:00"))
  db_page.db.punch(bob, "clock_out", _ny(9, "06:00"))
  db_page.clock.now = _ny(12, "12:00")
  await sign_in(db_page, db_page.db.email)  # a week on, the fixture's sign-in has expired
  await db_page.user.open("/?week=2026-11-04")
  await db_page.user.should_see(marker=f"row-{start}")
  await db_page.user.should_see(marker=f"week-worked-{bob}", content="2:00")
  db_page.user.find(marker="week-next").click()
  await db_page.user.should_see("Nov 9 to 15, 2026")
  await db_page.user.should_see(marker=f"row-{start}")
  await db_page.user.should_see(marker=f"week-worked-{bob}", content="6:00")


async def test_technical_details_add_the_clock_and_punch_columns(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _shift(db_page, bob, 3, "07:01", None)
  db_page.db.punch(bob, "clock_in", _ny(3, "07:04"))
  db_page.db.punch(bob, "clock_out", _ny(3, "15:33"))
  await db_page.user.open("/")
  await db_page.user.should_not_see("Punches")
  db_page.user.find(marker="pref-technical").click()
  await db_page.user.should_see("Technical details on")
  await db_page.user.should_see("Punches")
  await db_page.user.should_see("3 (1 ignored)")
  await db_page.user.should_see(f"employee id {bob} · username 34 · group default (1) · role employee", retries=5)


async def test_24_hour_time(db_page: DbPage) -> None:
  _shift(db_page, db_page.db.employees[1], 3, "07:01", "15:33")
  await db_page.user.open("/")
  await db_page.user.should_see("3:33 PM")
  db_page.user.find(marker="pref-h24").click()
  await db_page.user.should_see("15:33")
  await db_page.user.should_see("07:01")


async def test_a_change_in_the_database_refreshes_the_open_list(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _shift(db_page, bob, 2, "08:00", "16:00")
  await db_page.user.open("/")
  await db_page.user.should_see("Mon, Nov 2")
  tuesday = _shift(db_page, bob, 3, "08:00", "16:00")
  await db_page.user.should_see(marker=f"row-{tuesday}", retries=50)


async def test_the_list_says_when_the_database_is_down(page: PageUnderTest) -> None:
  await sign_in(page)
  await page.user.should_see(text.DB_DOWN)


async def test_filters_in_the_address_open_filtered(db_page: DbPage) -> None:
  # Back to a filtered list, a reload or a bookmark; one that's gone since shows everyone.
  warehouse = db_page.db.group("Warehouse")
  bob = db_page.db.employees[1]
  dee = db_page.db.employee("Dee", "Moss", "78", group_id=warehouse)
  for employee in (bob, dee):
    _shift(db_page, employee, 3, "08:00", "16:00")
  await db_page.user.open(f"/?group={warehouse}")
  await db_page.user.should_see(marker=f"employee-{dee}")
  assert _cards(db_page) == [f"employee-{dee}"]
  await db_page.user.open(f"/?employee={bob}")
  await db_page.user.should_see(marker=f"employee-{bob}")
  assert _cards(db_page) == [f"employee-{bob}"]
  await db_page.user.open("/?group=999999&employee=999999")
  await db_page.user.should_see(marker=f"employee-{dee}")
  assert _cards(db_page) == [f"employee-{bob}", f"employee-{dee}"]


def _breaks_off(page: DbPage) -> None:
  with page.db.admin() as c:
    c.execute("UPDATE config.settings SET breaks_enabled = false")


async def test_breaks_off_hides_the_breaks_and_worked_columns_of_a_week_without_breaks(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  first = _shift(db_page, bob, 3, "08:00", "16:00")
  _breaks_off(db_page)
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"week-paid-{bob}", content="8:00")
  await db_page.user.should_see(marker=f"paid-{first}", content="8:00")
  for marker in (f"head-breaks-{bob}", f"head-worked-{bob}", f"week-worked-{bob}"):
    await db_page.user.should_not_see(marker=marker)


async def test_breaks_off_keeps_the_columns_when_a_shift_has_a_break(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _shift(db_page, bob, 2, "08:00", "16:00")
  _shift(db_page, bob, 3, "08:00", "16:00")
  db_page.db.punch(bob, "break_start", _ny(3, "10:00"))
  db_page.db.punch(bob, "break_end", _ny(3, "10:15"))
  _breaks_off(db_page)
  await db_page.user.open("/")
  for marker in (f"head-breaks-{bob}", f"head-worked-{bob}", f"week-worked-{bob}"):
    await db_page.user.should_see(marker=marker)


async def test_breaks_off_keeps_the_columns_for_a_stray_break_punch(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _shift(db_page, bob, 4, "07:00", "15:30")
  stray = db_page.db.punch(bob, "break_end", _ny(4, "17:02"))
  _breaks_off(db_page)
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"row-{stray}")
  await db_page.user.should_see(marker=f"head-breaks-{bob}")
  await db_page.user.should_see(marker=f"head-worked-{bob}")


async def test_breaks_on_keeps_the_columns(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _shift(db_page, bob, 3, "08:00", "16:00")
  await db_page.user.open("/")
  for marker in (f"head-breaks-{bob}", f"head-worked-{bob}", f"week-worked-{bob}"):
    await db_page.user.should_see(marker=marker)


def _lunches_off(page: DbPage) -> None:
  with page.db.admin() as c:
    c.execute("UPDATE config.settings SET lunches_enabled = false")


async def test_lunches_off_hides_the_lunch_column_of_a_week_without_lunches(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  first = _shift(db_page, bob, 3, "08:00", "16:00")
  _lunches_off(db_page)
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"paid-{first}", content="8:00")
  await db_page.user.should_not_see(marker=f"head-lunch-{bob}")


async def test_lunches_off_keeps_the_lunch_column_when_a_shift_has_a_lunch(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _shift(db_page, bob, 3, "08:00", "16:00")
  db_page.db.punch(bob, "lunch_start", _ny(3, "12:00"))
  db_page.db.punch(bob, "lunch_end", _ny(3, "12:30"))
  _lunches_off(db_page)
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"head-lunch-{bob}")


async def test_lunches_on_keeps_the_lunch_column(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _shift(db_page, bob, 3, "08:00", "16:00")
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"head-lunch-{bob}")


def _three_breaks(page: DbPage, employee: int) -> tuple[UUID, list[UUID]]:
  """Tuesday 8 to 4 with breaks at 9, 11 and 2, all written as a clock writes them (the owner's login counts as by hand)."""
  clock = "timeclock_clock_front"  # the owner's login counts as by hand, which would read as reviewed
  first = page.db.punch(employee, "clock_in", _ny(3, "08:00"), db_login=clock)
  starts = []
  for start, end in (("09:00", "09:10"), ("11:00", "11:10"), ("14:00", "14:10")):
    starts.append(page.db.punch(employee, "break_start", _ny(3, start), db_login=clock))
    page.db.punch(employee, "break_end", _ny(3, end), db_login=clock)
  page.db.punch(employee, "clock_out", _ny(3, "16:00"), db_login=clock)
  return first, starts


async def test_a_day_past_its_expected_breaks_needs_attention_until_marked_correct(db_page: DbPage) -> None:
  first, starts = _three_breaks(db_page, db_page.db.employees[1])
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"row-{first}")
  await db_page.user.should_see("3 breaks")
  await db_page.user.should_see(marker="attention-breaks", content="1 shift with too many breaks")
  db_page.user.find(marker="attention-breaks").click()
  await db_page.user.should_see(marker=f"row-{first}")
  # Marked as correct: an amend to the third break's own time.
  db_page.db.correct(starts[2], "amend", new_at=_ny(3, "14:00"))
  await db_page.user.open("/")
  await db_page.user.should_see("3 breaks, reviewed")
  await db_page.user.should_not_see(marker="attention-breaks")
  await db_page.user.should_not_see("Changed")  # the review says so alone


async def test_breaks_within_the_setting_need_nothing(db_page: DbPage) -> None:
  first, _ = _three_breaks(db_page, db_page.db.employees[1])
  for limit in (3, 0):  # 0: no limit
    with db_page.db.admin() as c:
      c.execute("UPDATE config.settings SET max_breaks_per_day = %s", (limit,))
    await db_page.user.open("/")
    await db_page.user.should_see(marker=f"row-{first}")
    await db_page.user.should_not_see("3 breaks")
    await db_page.user.should_not_see(marker="attention-breaks")


async def test_a_chosen_attention_count_stays_at_zero_to_turn_its_filter_off(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _, starts = _three_breaks(db_page, bob)
  monday = _shift(db_page, bob, 2, "08:00", "16:00")
  await db_page.user.open("/")
  db_page.user.find(marker="attention-breaks").click()
  await db_page.user.should_not_see(marker=f"row-{monday}")
  db_page.db.correct(starts[2], "amend", new_at=_ny(3, "14:00"))  # the last one reviewed while the list is filtered to it
  await db_page.user.should_see(marker="attention-breaks", content="0 shifts with too many breaks", retries=50)
  [chip] = db_page.user.find(marker="attention-breaks").elements
  assert "on" in chip.classes
  db_page.user.find(marker="attention-breaks").click()
  await db_page.user.should_see(marker=f"row-{monday}")
  await db_page.user.should_not_see(marker="attention-breaks")


async def test_clear_filters_drops_every_filter_but_the_week(db_page: DbPage) -> None:
  warehouse = db_page.db.group("Warehouse")
  bob = db_page.db.employees[1]
  dee = db_page.db.employee("Dee", "Moss", "78", group_id=warehouse, role="manager")
  rows = [_shift(db_page, employee, 27, "08:00", "16:00", month=10) for employee in (bob, dee)]
  await db_page.user.open("/?week=2026-10-26")
  await db_page.user.should_see(marker=f"row-{rows[0]}")
  [button] = db_page.user.find(marker="clear-filters").elements
  assert isinstance(button, ui.button)
  assert not button.enabled  # nothing to clear
  # An attention key the page doesn't know (an old bookmark) filters to nothing, with no count to click off.
  await db_page.user.open(f"/?week=2026-10-26&employee={dee}&group={warehouse}&role=manager&attention=bogus")
  await db_page.user.should_see("No shifts need attention this week.")
  [button] = db_page.user.find(marker="clear-filters").elements
  assert isinstance(button, ui.button)
  assert button.enabled
  _set(db_page, "filter-hours", "over")  # this week has no shifts at the line: the list empties until cleared
  _switch(db_page, value=True)
  [salaried] = db_page.user.find(marker="include-salaried").elements
  assert isinstance(salaried, ui.switch)
  db_page.user.find(marker="clear-filters").click()
  await db_page.user.should_see(marker=f"row-{rows[0]}")
  await db_page.user.should_see(marker=f"row-{rows[1]}")
  for marker in ("filter-employee", "filter-group", "filter-role", "filter-hours"):
    [select] = db_page.user.find(marker=marker).elements
    assert isinstance(select, ui.select)
    assert select.value is None
  assert not salaried.value
  assert not button.enabled


def _punches(page: DbPage, employee: int, day: int, *punches: tuple[str, str | datetime]) -> list[UUID]:
  """Punches on a November day at clock times or instants, by a clock's login (the owner's reads as by hand)."""
  return [
    page.db.punch(employee, kind, _ny(day, at) if isinstance(at, str) else at, db_login="timeclock_clock_front")
    for kind, at in punches
  ]


async def test_a_long_break_needs_attention_until_marked_correct(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  first, start, _, _ = _punches(
    db_page, bob, 3, ("clock_in", "08:00"), ("break_start", "10:00"), ("break_end", "10:30"), ("clock_out", "16:00")
  )
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"row-{first}")
  await db_page.user.should_see("Long break")
  await db_page.user.should_see(marker="attention-long_break", content="1 shift with a long break")
  db_page.db.correct(start, "amend", new_at=_ny(3, "10:00"))  # Mark as correct: an amend to its own time
  await db_page.user.open("/")
  await db_page.user.should_see("Long break, reviewed")
  await db_page.user.should_not_see(marker="attention-long_break")
  await db_page.user.should_not_see("Changed")  # the review says so alone


async def test_a_short_break_ended_at_the_clock_out_is_left_on_break(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  out = _ny(3, "16:00")
  # The clock writes the break's end 1 µs before a clock-out made on a break.
  pair = (("break_end", out - timedelta(microseconds=1)), ("clock_out", out))
  _punches(db_page, bob, 3, ("clock_in", "08:00"), ("break_start", "15:50"), *pair)
  await db_page.user.open("/")
  await db_page.user.should_see("Left on break")
  await db_page.user.should_see(marker="attention-left_on_break", content="1 shift ended on a break")


async def test_a_break_never_ended_shows_break_not_ended(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _punches(db_page, bob, 3, ("clock_in", "08:00"), ("break_start", "12:00"), ("clock_out", "16:00"))
  await db_page.user.open("/")
  await db_page.user.should_see("Break not ended")
  await db_page.user.should_see(marker="attention-break_not_ended", content="1 shift with a break not ended")


async def test_lunches_show_long_lunch_and_lunch_not_ended(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _punches(db_page, bob, 2, ("clock_in", "08:00"), ("lunch_start", "12:00"), ("lunch_end", "12:45"), ("clock_out", "16:00"))
  _punches(db_page, bob, 3, ("clock_in", "08:00"), ("lunch_start", "12:00"), ("clock_out", "16:00"))
  await db_page.user.open("/")
  await db_page.user.should_see("Long lunch")
  await db_page.user.should_see(marker="attention-long_lunch", content="1 shift with a long lunch")
  await db_page.user.should_see("Lunch not ended")
  await db_page.user.should_see(marker="attention-lunch_not_ended", content="1 shift with a lunch not ended")


async def test_two_long_breaks_count_on_one_chip(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  first, *_ = _punches(
    db_page,
    bob,
    3,
    *(("clock_in", "08:00"), ("break_start", "09:00"), ("break_end", "09:40")),
    *(("break_start", "13:00"), ("break_end", "13:40"), ("clock_out", "16:00")),
  )
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"row-{first}")
  await db_page.user.should_see("2 long breaks")
  await db_page.user.should_see(marker="attention-long_break", content="1 shift with a long break")


def _week(page: DbPage, employee: int, minutes: int, *, automatic: bool = False) -> None:
  """Closed shifts over the days up to the page's now (Thu 9:00 AM): 12 hours at most each, `minutes` in all (44:30 at most)."""
  for day, clock in ((2, "07:00"), (3, "07:00"), (4, "07:00"), (5, "00:30")):
    chunk = min(720, minutes)
    if chunk <= 0:
      return
    minutes -= chunk
    start = _ny(day, clock)
    page.db.punch(employee, "clock_in", start)
    page.db.punch(employee, "clock_out", start + timedelta(minutes=chunk), automatic=automatic and minutes == 0)


def _salaried(page: DbPage, employee: int) -> None:
  with page.db.admin() as c:
    c.execute("UPDATE employees SET overtime_emails_to_managers = false WHERE id = %s", (employee,))


def _switch(page: DbPage, *, value: bool) -> None:
  assert page.user.client is not None
  with page.user.client:
    [switch] = page.user.find(marker="include-salaried").elements
    assert isinstance(switch, ui.switch)
    switch.set_value(value)


async def test_the_hours_filter_keeps_people_at_or_past_the_chosen_line(db_page: DbPage) -> None:
  ann, bob = db_page.db.employees
  _week(db_page, ann, 39 * 60 + 45)
  _week(db_page, bob, 38 * 60)
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"employee-{bob}")
  _set(db_page, "filter-hours", "warning")
  await db_page.user.should_not_see(marker=f"employee-{bob}")
  assert _cards(db_page) == [f"employee-{ann}"]
  _set(db_page, "filter-hours", "over")
  await db_page.user.should_see("No shifts this week.")
  _shift(db_page, ann, 5, "05:00", "05:25")  # 40:10
  await db_page.user.open("/?hours=warning")
  await db_page.user.should_see(marker=f"employee-{ann}")
  assert _cards(db_page) == [f"employee-{ann}"]
  await db_page.user.open("/?hours=over")
  await db_page.user.should_see(marker=f"employee-{ann}")
  assert _cards(db_page) == [f"employee-{ann}"]


async def test_salaried_are_hidden_until_included(db_page: DbPage) -> None:
  ann, bob = db_page.db.employees
  _week(db_page, ann, 41 * 60)
  _week(db_page, bob, 41 * 60)
  _salaried(db_page, bob)
  await db_page.user.open("/")
  await db_page.user.should_not_see(marker="include-salaried")  # Hours is All
  _set(db_page, "filter-hours", "over")
  [switch] = db_page.user.find(marker="include-salaried").elements
  assert isinstance(switch, ui.switch)
  await db_page.user.should_not_see(marker=f"employee-{bob}")
  assert _cards(db_page) == [f"employee-{ann}"]
  _switch(db_page, value=True)
  await db_page.user.should_see(marker=f"employee-{bob}")
  assert _cards(db_page) == [f"employee-{ann}", f"employee-{bob}"]
  _set(db_page, "filter-hours", None)
  assert not switch.visible


async def test_salaried_show_while_hours_is_all(db_page: DbPage) -> None:
  bob = db_page.db.employees[1]
  _week(db_page, bob, 41 * 60)
  _salaried(db_page, bob)
  await db_page.user.open("/")
  await db_page.user.should_see(marker=f"employee-{bob}")


async def test_the_attention_bar_counts_only_the_filtered_employees(db_page: DbPage) -> None:
  ann, bob = db_page.db.employees
  _week(db_page, ann, 40 * 60 + 10, automatic=True)
  _week(db_page, bob, 30 * 60, automatic=True)
  await db_page.user.open("/")
  await db_page.user.should_see("2 shifts need attention this week:")
  _set(db_page, "filter-hours", "over")
  await db_page.user.should_see("1 shift needs attention this week:")
  assert _cards(db_page) == [f"employee-{ann}"]


async def test_an_open_shift_counts_to_the_read(db_page: DbPage) -> None:
  # The page's clock is Thu 9:00 AM; the shift opened 45 minutes before it. 39:30 closed alone is only at the warning.
  ann = db_page.db.employees[0]
  _week(db_page, ann, 39 * 60 + 30)
  db_page.db.punch(ann, "clock_in", _ny(5, "08:15"))
  await db_page.user.open("/?hours=warning")
  await db_page.user.should_see(marker=f"employee-{ann}")
  await db_page.user.open("/?hours=over")
  await db_page.user.should_see(marker=f"employee-{ann}")


async def test_the_lines_follow_the_settings(db_page: DbPage) -> None:
  ann = db_page.db.employees[0]
  with db_page.db.admin() as c:
    c.execute("UPDATE config.settings SET weekly_hours_alert = 37.5, overtime_warning_minutes = 60")
  _week(db_page, ann, 37 * 60)
  await db_page.user.open("/")
  [select] = db_page.user.find(marker="filter-hours").elements
  assert isinstance(select, ui.select)
  assert select.options == {None: "All hours", "warning": "At or past the warning (36:30)", "over": "At or over 37:30"}
  _set(db_page, "filter-hours", "warning")
  await db_page.user.should_see(marker=f"employee-{ann}")
  _set(db_page, "filter-hours", "over")
  await db_page.user.should_see("No shifts this week.")


async def test_the_hours_filter_opens_from_the_address(db_page: DbPage) -> None:
  ann, bob = db_page.db.employees
  _week(db_page, ann, 41 * 60)
  _week(db_page, bob, 41 * 60)
  _salaried(db_page, bob)
  await db_page.user.open("/?hours=over&salaried=1")
  await db_page.user.should_see(marker=f"employee-{bob}")
  [select] = db_page.user.find(marker="filter-hours").elements
  [switch] = db_page.user.find(marker="include-salaried").elements
  assert isinstance(select, ui.select)
  assert isinstance(switch, ui.switch)
  assert select.value == "over"
  assert switch.value
  assert _cards(db_page) == [f"employee-{ann}", f"employee-{bob}"]
  await db_page.user.open("/?hours=bogus&salaried=1")
  await db_page.user.should_see(marker=f"employee-{bob}")
  [select] = db_page.user.find(marker="filter-hours").elements
  assert isinstance(select, ui.select)
  assert select.value is None


async def test_all_hours_forgets_include_salaried_and_the_address_follows(db_page: DbPage, monkeypatch: pytest.MonkeyPatch) -> None:
  ann, bob = db_page.db.employees
  _week(db_page, ann, 41 * 60)
  _week(db_page, bob, 41 * 60)
  _salaried(db_page, bob)
  addresses: list[str] = []
  monkeypatch.setattr(ui.navigate.history, "replace", addresses.append)
  await db_page.user.open("/")
  _set(db_page, "filter-hours", "over")
  [switch] = db_page.user.find(marker="include-salaried").elements
  assert isinstance(switch, ui.switch)
  assert addresses[-1] == "/?hours=over"
  _switch(db_page, value=True)
  assert addresses[-1] == "/?hours=over&salaried=1"
  _set(db_page, "filter-hours", None)
  assert addresses[-1] == "/"
  assert not switch.value
  _set(db_page, "filter-hours", "over")
  assert not switch.value
  assert addresses[-1] == "/?hours=over"
  await db_page.user.should_not_see(marker=f"employee-{bob}")


async def test_a_total_exactly_on_a_line_is_at_it(db_page: DbPage) -> None:
  ann = db_page.db.employees[0]
  _week(db_page, ann, 39 * 60 + 30)  # the default warning line
  await db_page.user.open("/?hours=warning")
  await db_page.user.should_see(marker=f"employee-{ann}")
  await db_page.user.open("/?hours=over")
  await db_page.user.should_see("No shifts this week.")
  _shift(db_page, ann, 5, "05:00", "05:30")  # 40:00, the limit
  await db_page.user.open("/?hours=over")
  await db_page.user.should_see(marker=f"employee-{ann}")


async def test_hours_alone_enables_clear_filters(db_page: DbPage) -> None:
  ann, bob = db_page.db.employees
  _week(db_page, ann, 41 * 60)
  _week(db_page, bob, 30 * 60)
  await db_page.user.open("/?hours=over")
  [button] = db_page.user.find(marker="clear-filters").elements
  assert isinstance(button, ui.button)
  assert button.enabled
  db_page.user.find(marker="clear-filters").click()
  await db_page.user.should_see(marker=f"employee-{bob}")
  [select] = db_page.user.find(marker="filter-hours").elements
  assert isinstance(select, ui.select)
  assert select.value is None
  assert not button.enabled
