"""The overtime emails check against a database: who is told, what is stored and sent, and when the next check is."""
# Counts of messages and copies are the assertions themselves.
# ruff: noqa: PLR2004

# Standard library imports
import asyncio
import smtplib
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from itertools import count
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

# Third party imports
import pytest
from timeclock_schema.wire import NOTIFY_CHANNEL, Notification

# First party imports
from timeclock_backend.bootstrap import bootstrap
from timeclock_backend.databases import Database, connect
from timeclock_backend.jobs import overtime_emails
from timeclock_backend.jobs.overtime_emails import BREAK_MIN_WAIT, SEND_RETRY, OvertimeEmailsJob, listen_for_changes

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Callable
  from email.message import EmailMessage

NY = ZoneInfo("America/New_York")
MONDAY = date(2026, 11, 30)
NOW = datetime(2026, 12, 3, 14, 14, tzinfo=NY)  # a Thursday
_pins = count(2000)


def hm(hours: int, minutes: int = 0) -> timedelta:
  return timedelta(hours=hours, minutes=minutes)


class Clock:
  """A settable `now`."""

  def __init__(self, at: datetime = NOW) -> None:
    self.at = at

  def __call__(self) -> datetime:
    return self.at


class Outbox:
  """A fake sender: records messages, and raises `failure` for the `fail_on`th message (1-based) until cleared."""

  def __init__(self) -> None:
    self.sent: list[EmailMessage] = []
    self.failure: Exception | None = None
    self.fail_on = 1
    self.attempts = 0

  def __call__(self, message: EmailMessage) -> None:
    self.attempts += 1
    if self.failure is not None and self.attempts >= self.fail_on:
      raise self.failure
    self.sent.append(message)

  @property
  def to(self) -> list[str]:
    return sorted(str(m["To"]) for m in self.sent)


@pytest.fixture
async def migrated(fresh_database: Database) -> Database:
  await bootstrap([fresh_database])
  async with await connect(fresh_database.name) as conn:
    await conn.execute(
      "INSERT INTO backend.group_manager_emails (group_name, email) VALUES ('default', 'boss@example.com'), ('default', 'lead@example.com')"
    )
  return fresh_database


@pytest.fixture(autouse=True)
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
  recorded: list[tuple[str, str]] = []

  def record(reason: str, details: str, **kwargs: Any) -> None:
    assert kwargs.get("wait") is False
    recorded.append((reason, details))

  monkeypatch.setattr(overtime_emails, "alert", record)
  return recorded


def job(db: Database, outbox: Outbox, clock: Clock | None = None) -> OvertimeEmailsJob:
  return OvertimeEmailsJob(db, send=outbox, now=clock or Clock())


async def add_employee(db: Database, first: str, email: str | None = None, **switches: bool) -> int:
  async with await connect(db.name) as conn:
    row = await (
      await conn.execute(
        "INSERT INTO employees (first_name, last_name, pin_username, pin_hash, email, overtime_emails_to_employee,"
        " overtime_emails_to_managers) VALUES (%s, 'Lee', %s, crypt('1234', gen_salt('bf')), %s, %s, %s) RETURNING id",
        (first, str(next(_pins)), email, switches.get("employee", True), switches.get("managers", True)),
      )
    ).fetchone()
  assert row is not None
  return row["id"]


async def add_punch(db: Database, employee_id: int, kind: str, at: datetime) -> UUID:
  punch_id = uuid4()
  async with await connect(db.name) as conn:
    await conn.execute(
      "INSERT INTO punches (id, employee_id, kind, at, instance_id) VALUES (%s, %s, %s, %s, 'test')", (punch_id, employee_id, kind, at)
    )
  return punch_id


async def give(db: Database, employee: int, total: timedelta, *, on_clock: bool = True) -> UUID:
  """Punches that make `total` at NOW; returns today's clock-in when on the clock, else the last shift's.

  On the clock: two hours today, open. The rest fills Monday to Wednesday (12 h each, 06:00 start), then Thursday morning.
  """
  today = hm(2) if on_clock else timedelta()
  earlier = total - today
  first_in: UUID | None = None
  for offset in range(4):
    chunk = min(earlier, hm(12))
    if chunk <= timedelta():
      break
    start = datetime.combine(MONDAY + timedelta(days=offset), time(6), NY)
    punch = await add_punch(db, employee, "clock_in", start)
    await add_punch(db, employee, "clock_out", start + chunk)
    first_in = first_in or punch
    earlier -= chunk
  if on_clock:
    return await add_punch(db, employee, "clock_in", NOW - today)
  assert first_in is not None
  return first_in


async def email_rows(db: Database) -> list[dict]:
  async with await connect(db.name) as conn:
    return await (await conn.execute("SELECT * FROM backend.overtime_emails ORDER BY id")).fetchall()


async def copy_rows(db: Database) -> list[dict]:
  async with await connect(db.name) as conn:
    return await (await conn.execute("SELECT * FROM backend.overtime_email_copies ORDER BY email_id, address")).fetchall()


async def test_warning_goes_to_the_employee_and_each_manager_separately(migrated: Database) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com")
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  await job(migrated, outbox).check()
  assert outbox.to == ["ann@example.com", "boss@example.com", "lead@example.com"]
  assert {m["Subject"] for m in outbox.sent} == {"[Overtime Hours Warning] Ann Lee will reach 40 hours this week at about 2:44 PM"}
  assert {str(m["From"]) for m in outbox.sent} == {"SFT Timeclock <" + str(overtime_emails.SETTINGS.alerts_email) + ">"}
  [email] = await email_rows(migrated)
  assert (email["kind"], email["total"], email["week_of"]) == ("warning", hm(39, 30), MONDAY)
  copies = await copy_rows(migrated)
  assert len(copies) == 3
  assert all(c["sent_at"] is not None and c["error"] is None for c in copies)


@pytest.mark.parametrize(
  ("switches", "expected"),
  [
    ({"employee": False}, ["boss@example.com", "lead@example.com"]),
    ({"managers": False}, ["ann@example.com"]),
    ({"employee": False, "managers": False}, []),
  ],
)
async def test_switches_choose_the_recipients(migrated: Database, switches: dict[str, bool], expected: list[str]) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com", **switches)
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  await job(migrated, outbox).check()
  assert outbox.to == expected
  assert len(await email_rows(migrated)) == 1
  assert len(await copy_rows(migrated)) == len(expected)


async def test_no_email_on_file_still_tells_the_managers(migrated: Database) -> None:
  bob = await add_employee(migrated, "Bob")
  await give(migrated, bob, hm(39, 30))
  outbox = Outbox()
  await job(migrated, outbox).check()
  assert outbox.to == ["boss@example.com", "lead@example.com"]


async def test_an_address_on_both_lists_gets_one_copy(migrated: Database) -> None:
  async with await connect(migrated.name) as conn:
    await conn.execute("DELETE FROM backend.group_manager_emails WHERE email = 'lead@example.com'")
    await conn.execute("INSERT INTO backend.group_manager_emails (group_name, email) VALUES ('default', 'ann@example.com')")
  ann = await add_employee(migrated, "Ann", "Ann@Example.com")
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  await job(migrated, outbox).check()
  assert outbox.to == ["Ann@Example.com", "boss@example.com"]  # ann@ on both lists is one address
  assert len(await copy_rows(migrated)) == 2


async def test_inactive_employees_get_nothing(migrated: Database) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com")
  await give(migrated, ann, hm(39, 30))
  async with await connect(migrated.name) as conn:
    await conn.execute("UPDATE employees SET active = false WHERE id = %s", (ann,))
  outbox = Outbox()
  await job(migrated, outbox).check()
  assert outbox.sent == []
  assert await email_rows(migrated) == []


async def test_a_drop_resets_and_the_line_sends_again(migrated: Database) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com", managers=False)
  today = await give(migrated, ann, hm(40))
  outbox, clock = Outbox(), Clock()
  checker = job(migrated, outbox, clock)
  await checker.check()
  assert [r["kind"] for r in await email_rows(migrated)] == ["reached"]
  # Her clock-in moves an hour later: 39 hours, under both lines.
  async with await connect(migrated.name) as conn:
    await conn.execute(
      "INSERT INTO punch_corrections (punch_id, action, new_at, note) VALUES (%s, 'amend', %s, 'test')", (today, NOW - hm(1))
    )
  await checker.check()
  rows = await email_rows(migrated)
  assert [r["kind"] for r in rows] == ["reached", "reset"]
  assert sorted(rows[1]["resets"]) == ["reached", "warning"]
  clock.at = NOW + timedelta(minutes=45)  # 39 h 45 m
  await checker.check()
  assert [r["kind"] for r in await email_rows(migrated)] == ["reached", "reset", "warning"]
  assert len(outbox.sent) == 3


def test_a_job_on_the_test_database_is_refused() -> None:
  with pytest.raises(ValueError, match="production"):
    OvertimeEmailsJob(Database("timeclock_test", "timeclock_test_clocks", production=False))


async def test_an_outage_resends_only_the_unsent_copies(migrated: Database, alerts: list[tuple[str, str]]) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com")
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  outbox.failure, outbox.fail_on = OSError("down"), 2
  checker = job(migrated, outbox)
  assert await checker.check() == NOW + SEND_RETRY
  copies = await copy_rows(migrated)
  assert sum(c["sent_at"] is not None for c in copies) == 1
  assert sum(c["sent_at"] is None and c["error"] is None for c in copies) == 2
  assert [a[0] for a in alerts] == ["Overtime emails can't be sent"]
  outbox.failure = None
  await checker.check()
  assert len(outbox.sent) == 3
  assert len(await email_rows(migrated)) == 1
  assert all(c["sent_at"] is not None for c in await copy_rows(migrated))


async def test_a_refused_address_fails_that_copy_alone(migrated: Database, alerts: list[tuple[str, str]]) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com")
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  real = outbox.__call__
  boss_attempts: list[None] = []

  def refuse_boss(message: EmailMessage) -> None:
    if str(message["To"]) == "boss@example.com":
      boss_attempts.append(None)
      raise smtplib.SMTPRecipientsRefused({"boss@example.com": (550, b"no such user")})
    real(message)

  checker = OvertimeEmailsJob(migrated, send=refuse_boss, now=Clock())
  await checker.check()
  by_address = {c["address"]: c for c in await copy_rows(migrated)}
  assert by_address["boss@example.com"]["error"] is not None
  assert by_address["boss@example.com"]["sent_at"] is None
  assert by_address["ann@example.com"]["sent_at"] is not None
  assert by_address["lead@example.com"]["sent_at"] is not None
  assert len(alerts) == 1
  assert alerts[0][0] == "Overtime email refused"
  assert "boss@example.com" in alerts[0][1]
  await checker.check()
  assert len(boss_attempts) == 1  # the refused copy isn't tried again
  assert len(alerts) == 1


async def test_an_unparseable_address_fails_that_copy_alone(migrated: Database, alerts: list[tuple[str, str]]) -> None:
  ann = await add_employee(migrated, "Ann", "ann,lee@example.com")  # passes the database's checks, not the address parser
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  await job(migrated, outbox).check()
  assert outbox.to == ["boss@example.com", "lead@example.com"]
  by_address = {c["address"]: c for c in await copy_rows(migrated)}
  assert by_address["ann,lee@example.com"]["error"] is not None
  assert all(c["sent_at"] is not None for a, c in by_address.items() if a != "ann,lee@example.com")
  assert [a[0] for a in alerts] == ["Overtime email refused"]


async def test_a_permanent_data_error_fails_that_copy_alone(migrated: Database, alerts: list[tuple[str, str]]) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com")
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()

  def reject_boss(message: EmailMessage) -> None:
    if str(message["To"]) == "boss@example.com":
      raise smtplib.SMTPDataError(550, b"rejected")
    outbox(message)

  await OvertimeEmailsJob(migrated, send=reject_boss, now=Clock()).check()
  assert outbox.to == ["ann@example.com", "lead@example.com"]
  by_address = {c["address"]: c for c in await copy_rows(migrated)}
  assert by_address["boss@example.com"]["error"] is not None
  assert [a[0] for a in alerts] == ["Overtime email refused"]


async def test_a_temporary_data_error_is_an_outage(migrated: Database, alerts: list[tuple[str, str]]) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com", managers=False)
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  outbox.failure = smtplib.SMTPDataError(451, b"try later")
  assert await job(migrated, outbox).check() == NOW + SEND_RETRY
  [copy] = await copy_rows(migrated)
  assert copy["sent_at"] is None
  assert copy["error"] is None
  assert [a[0] for a in alerts] == ["Overtime emails can't be sent"]


async def test_a_pending_warning_is_superseded_by_reached(migrated: Database) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com", managers=False)
  await give(migrated, ann, hm(39, 30))
  outbox, clock = Outbox(), Clock()
  outbox.failure = OSError("down")
  checker = job(migrated, outbox, clock)
  await checker.check()
  outbox.failure = None
  clock.at = NOW + timedelta(minutes=30)  # 40 h
  await checker.check()
  rows = await email_rows(migrated)
  assert [r["kind"] for r in rows] == ["warning", "reached"]
  by_email = {c["email_id"]: c for c in await copy_rows(migrated)}
  assert by_email[rows[0]["id"]]["error"] == "superseded by the reached email"
  assert by_email[rows[0]["id"]]["sent_at"] is None
  assert by_email[rows[1]["id"]]["sent_at"] is not None
  assert len(outbox.sent) == 1


async def test_next_check_is_the_earliest_line(migrated: Database) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com")
  bob = await add_employee(migrated, "Bob")
  await give(migrated, ann, hm(39))
  await give(migrated, bob, hm(38))
  checker = job(migrated, Outbox())
  assert await checker.check() == NOW + timedelta(minutes=30)  # Ann reaches 39:30 first


async def test_next_check_is_none_when_nobody_is_gaining_time(migrated: Database) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com")
  bob = await add_employee(migrated, "Bob")
  await give(migrated, ann, hm(39))
  await add_punch(migrated, ann, "lunch_start", NOW - timedelta(minutes=1))
  await give(migrated, bob, hm(39), on_clock=False)
  assert await job(migrated, Outbox()).check() is None


async def test_a_punch_dated_ahead_plans_a_check_at_its_time(migrated: Database) -> None:
  bob = await add_employee(migrated, "Bob")
  await give(migrated, bob, hm(39, 45), on_clock=False)
  ahead = NOW + timedelta(seconds=3)
  await add_punch(migrated, bob, "clock_in", ahead)
  outbox = Outbox()
  assert await job(migrated, outbox).check() == ahead
  assert outbox.sent == []


async def test_only_this_weeks_emails_count(migrated: Database) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com", managers=False)
  await give(migrated, ann, hm(39, 30))
  async with await connect(migrated.name) as conn:
    await conn.execute(
      "INSERT INTO backend.overtime_emails (employee_id, week_of, kind, warning_line, reached_line, total, subject, body)"
      " VALUES (%s, %s, 'reached', '39:30', '40:00', '40:00', 's', 'b')",
      (ann, MONDAY - timedelta(days=7)),
    )
  outbox = Outbox()
  await job(migrated, outbox).check()
  assert [r["kind"] for r in await email_rows(migrated)] == ["reached", "warning"]
  assert len(outbox.sent) == 1


async def wait_for(condition: Callable[[], bool], seconds: float = 2) -> None:
  async with asyncio.timeout(seconds):
    while not condition():  # noqa: ASYNC110 - polling a plain list
      await asyncio.sleep(0.02)


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[None]:
  """Shorten the change delay to 0.2 s; one entry per `check` the listener runs."""
  monkeypatch.setattr(overtime_emails, "CHANGE_DELAY", 0.2)
  return []


async def listening(db: Database, checks: list[None]) -> tuple[asyncio.Task[None], OvertimeEmailsJob]:
  """A listener on `db`, up once its connect check has run."""
  listened = job(db, Outbox())
  real = listened.check

  async def counted() -> datetime | None:
    checks.append(None)
    return await real()

  listened.check = counted
  task = asyncio.create_task(listen_for_changes(listened))
  await wait_for(lambda: len(checks) == 1)
  await asyncio.sleep(0.3)  # LISTEN is issued before the connect check; let the loop reach its wait
  return task, listened


async def test_a_punch_triggers_one_check_after_the_delay(migrated: Database, checks: list[None]) -> None:
  ann = await add_employee(migrated, "Ann")
  task, _ = await listening(migrated, checks)
  try:
    async with await connect(migrated.name) as conn:
      for minute in range(3):
        await conn.execute(
          "INSERT INTO punches (id, employee_id, kind, at, instance_id) VALUES (%s, %s, 'clock_in', %s, 'test')",
          (uuid4(), ann, NOW - timedelta(hours=10, minutes=minute)),
        )
    await wait_for(lambda: len(checks) == 2)
    await asyncio.sleep(0.6)
    assert len(checks) == 2
  finally:
    task.cancel()
    with suppress(asyncio.CancelledError):
      await task


async def test_unwatched_tables_trigger_nothing(migrated: Database, checks: list[None]) -> None:
  task, _ = await listening(migrated, checks)
  try:
    async with await connect(migrated.name) as conn:
      await conn.execute(
        "SELECT pg_notify(%s, %s)", (NOTIFY_CHANNEL, Notification(table="rules", op="INSERT", id="1").model_dump_json())
      )
      await conn.execute("SELECT pg_notify(%s, 'x')", (NOTIFY_CHANNEL,))
    await asyncio.sleep(0.8)
    assert len(checks) == 1
    assert not task.done()
  finally:
    task.cancel()
    with suppress(asyncio.CancelledError):
      await task


async def test_a_header_parse_error_fails_that_copy_alone(migrated: Database, alerts: list[tuple[str, str]]) -> None:
  ann = await add_employee(
    migrated, "Ann", "ann@example..com"
  )  # passes the database's check; the address parser raises HeaderParseError
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  await job(migrated, outbox).check()
  assert outbox.to == ["boss@example.com", "lead@example.com"]
  by_address = {c["address"]: c for c in await copy_rows(migrated)}
  assert by_address["ann@example..com"]["error"] is not None
  assert [a[0] for a in alerts] == ["Overtime email refused"]


@pytest.mark.parametrize(
  ("failure", "alone"),
  [
    (smtplib.SMTPRecipientsRefused({"ann@example.com": (550, b"no such user")}), True),
    (smtplib.SMTPRecipientsRefused({"ann@example.com": (451, b"try later")}), False),
    (smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server."), False),
  ],
)
async def test_only_permanent_refusals_fail_a_copy(
  migrated: Database, alerts: list[tuple[str, str]], failure: Exception, alone: bool
) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com", managers=False)
  await give(migrated, ann, hm(39, 30))
  outbox = Outbox()
  outbox.failure = failure
  next_at = await job(migrated, outbox).check()
  [copy] = await copy_rows(migrated)
  if alone:
    assert next_at == NOW + timedelta(minutes=30)  # no retry: only the reached line is ahead
    assert copy["error"] is not None
    assert [a[0] for a in alerts] == ["Overtime email refused"]
  else:
    assert next_at == NOW + SEND_RETRY
    assert copy["error"] is None
    assert copy["sent_at"] is None
    assert [a[0] for a in alerts] == ["Overtime emails can't be sent"]


async def test_an_outage_alerts_once_until_a_clean_check(migrated: Database, alerts: list[tuple[str, str]]) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com", managers=False)
  await give(migrated, ann, hm(39, 30))
  outbox, clock = Outbox(), Clock()
  outbox.failure = OSError("down")
  checker = job(migrated, outbox, clock)
  await checker.check()
  await checker.check()
  assert len(alerts) == 1
  outbox.failure = None
  await checker.check()  # the warning goes out
  outbox.failure = OSError("down again")
  clock.at = NOW + timedelta(minutes=30)  # the reached email, which can't be sent
  await checker.check()
  assert [a[0] for a in alerts] == ["Overtime emails can't be sent"] * 2


async def test_a_break_waits_at_least_the_minimum_for_the_next_check(migrated: Database) -> None:
  ann = await add_employee(migrated, "Ann", "ann@example.com")
  await give(migrated, ann, hm(39, 29) + timedelta(seconds=50))  # 10 s under the warning line
  await add_punch(migrated, ann, "break_start", NOW - timedelta(minutes=1))
  assert await job(migrated, Outbox()).check() == NOW + BREAK_MIN_WAIT


async def test_a_punch_and_an_unwatched_notification_together_trigger_a_check(migrated: Database, checks: list[None]) -> None:
  ann = await add_employee(migrated, "Ann")
  task, _ = await listening(migrated, checks)
  try:
    async with await connect(migrated.name) as conn:
      await conn.execute(
        "INSERT INTO punches (id, employee_id, kind, at, instance_id) VALUES (%s, %s, 'clock_in', %s, 'test')",
        (uuid4(), ann, NOW - timedelta(hours=10)),
      )
      await conn.execute(
        "SELECT pg_notify(%s, %s)", (NOTIFY_CHANNEL, Notification(table="rules", op="INSERT", id="1").model_dump_json())
      )
    await wait_for(lambda: len(checks) == 2)
    await asyncio.sleep(0.6)
    assert len(checks) == 2
  finally:
    task.cancel()
    with suppress(asyncio.CancelledError):
      await task
