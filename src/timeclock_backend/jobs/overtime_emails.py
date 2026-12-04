"""Overtime hours emails (production only): when one is due (warning, reached, reset), what it says, and sending it.

The decision and wording are pure functions; `OvertimeEmailsJob.check` reads the week's totals, records each email with a
copy row per address, sends the unsent copies and says when the next check is due. Spec §4 gives the rules, §5 the text.
"""

# Standard library imports
import asyncio
import logging
import smtplib
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.errors import HeaderParseError
from email.headerregistry import Address
from typing import TYPE_CHECKING, Final, override

# Third party imports
import psycopg
from aeth_ext.errors.err_handling import alert
from aeth_ext.utils import batch_send_emails, prepare_email_message
from psycopg import sql
from pydantic import ValidationError
from timeclock_schema.enums import OvertimeEmailKind
from timeclock_schema.models import OvertimeEmail, Punch, PunchCorrection, Settings
from timeclock_schema.shifts import EmployeeState, apply_corrections, build_timeline, total_hours, week_bounds
from timeclock_schema.wire import NOTIFY_CHANNEL, Notification

# First party imports
from timeclock_backend.databases import Database, connect
from timeclock_backend.scheduling import At, Entry, JobBase
from timeclock_backend.settings import SETTINGS

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Callable, Sequence
  from email.message import EmailMessage

LOGGER: Final = logging.getLogger(__name__)

# Punches are read from this long before the week starts: a shift open across Monday's midnight, and the break allowance of
# the days it touches, count in the week.
LOOKBACK: Final = timedelta(days=14)
# After a failed send, and after a database error, the next check comes this much later.
SEND_RETRY: Final = timedelta(minutes=5)
RETRY_DELAY: Final = timedelta(minutes=5)
# SMTP codes from here are permanent failures.
PERMANENT_FAILURE: Final = 500
# While on a break the total can stall just under a line (past the paid allowance), so the next line is never "now + a second".
BREAK_MIN_WAIT: Final = timedelta(seconds=30)
# One check at a time: the listener's and the runner's would otherwise both record the same email.
_CHECK_LOCK: Final = asyncio.Lock()
# The tables whose changes can move a total, a recipient or a line (public tables arrive bare, others schema-qualified).
WATCHED: Final = frozenset({"punches", "punch_corrections", "employees", "groups", "config.settings"})
# A change waits this long before its check, so a burst (one transaction, one edit session's rows) costs one check.
CHANGE_DELAY: Final = 5.0
_MAX_BACKOFF: Final = 60.0

_WARNING = OvertimeEmailKind.WARNING
_REACHED = OvertimeEmailKind.REACHED
_RESET = OvertimeEmailKind.RESET
_ACCRUING = frozenset({EmployeeState.WORKING, EmployeeState.ON_BREAK})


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
    # Elapsed time added in UTC: wall-clock arithmetic is an hour off across a DST change.
    reach_local = (
      now_local + (lines.reached - total)
      if now_local.tzinfo is None
      else (now_local.astimezone(UTC) + (lines.reached - total)).astimezone(now_local.tzinfo)
    )
    reach_at = clock(reach_local)
    return (
      f"[Overtime Hours Warning] {name} will reach {reached_text} this week at about {reach_at}",
      (
        f"{name} has {total_text} of paid time this week ({week}), as of {at}. "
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


class OvertimeEmailsJob(JobBase):
  """One production database's overtime emails; its dynamic entry is re-planned by each check."""

  def __init__(
    self,
    db: Database,
    *,
    send: Callable[[EmailMessage], None] = batch_send_emails,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
  ) -> None:
    """The job for `db`, sending through `send` and reading the time from `now`.

    Raises:
      ValueError: `db` isn't production; the test database holds production's punches, so its emails would be real.
    """
    if not db.production:
      raise ValueError(f"overtime emails run on the production database only, not {db.name}")
    self.db = db
    self.send = send
    self.now = now
    self._outage_alerted = False

  async def check(self) -> datetime | None:  # noqa: C901, PLR0912, PLR0915 - one pass, read top to bottom
    """Record the emails now due, send every unsent copy, and return when the next check is due (None: none planned).

    Raises:
      psycopg.Error: On a database error; the first step's writes then commit as a whole or not at all.
    """
    async with _CHECK_LOCK:
      now = self.now()
      week_start, week_end = week_bounds(now, SETTINGS.tz)
      week_of = week_start.astimezone(SETTINGS.tz).date()
      earliest: list[datetime] = []

      async with await connect(self.db.name) as conn:
        row = await (await conn.execute("SELECT * FROM config.settings")).fetchone()
        assert row is not None  # config.settings always holds its one row
        settings = Settings.model_validate(row)
        lines = Lines.from_settings(settings)
        employees = await (
          await conn.execute(
            "SELECT e.id, concat_ws(' ', e.first_name, e.middle_name, e.last_name) AS name, e.email,"
            " e.overtime_emails_to_employee AS to_employee, e.overtime_emails_to_managers AS to_managers, g.name AS group_name"
            " FROM employees e LEFT JOIN groups g ON g.id = e.group_id WHERE e.active ORDER BY e.id"
          )
        ).fetchall()
        managers: defaultdict[str | None, list[str]] = defaultdict(list)
        for m in await (await conn.execute("SELECT group_name, email FROM backend.group_manager_emails ORDER BY email")).fetchall():
          managers[m["group_name"]].append(m["email"])
        punch_rows = await (
          await conn.execute(
            "SELECT id, employee_id, kind, at, instance_id, automatic, received_at, db_login FROM punches WHERE at >= %s",
            (week_start - LOOKBACK,),
          )
        ).fetchall()
        punches: defaultdict[int, list[Punch]] = defaultdict(list)
        for p in punch_rows:
          punches[p["employee_id"]].append(Punch.model_validate(p))
        corrections = [
          PunchCorrection.model_validate(c)
          for c in await (
            await conn.execute(
              "SELECT id, punch_id, action, new_at, new_kind, note, recorded_at FROM punch_corrections WHERE punch_id = ANY(%s)",
              ([p["id"] for p in punch_rows],),
            )
          ).fetchall()
        ]
        history: defaultdict[int, list[OvertimeEmail | Due]] = defaultdict(list)
        for h in await (
          await conn.execute(
            "SELECT id, employee_id, week_of, kind, warning_line, reached_line, resets, total, subject, body, created_at"
            " FROM backend.overtime_emails WHERE week_of = %s ORDER BY id",
            (week_of,),
          )
        ).fetchall():
          history[h["employee_id"]].append(OvertimeEmail.model_validate(h))

        for e in employees:
          mine = punches[e["id"]]
          state = build_timeline(mine, corrections, as_of=now).state
          totals = total_hours(mine, corrections, settings=settings, tz=SETTINGS.tz, start=week_start, end=week_end, now=now)
          status = Status(totals.worked + totals.paid_break, state is not EmployeeState.OFF, state in _ACCRUING)
          # Compared case-insensitively, first spelling kept: the employee's own address leads.
          addresses: dict[str, str] = {}
          if e["email"] and e["to_employee"]:
            addresses[e["email"].casefold()] = e["email"]
          if e["to_managers"]:
            for address in managers[e["group_name"]]:
              addresses.setdefault(address.casefold(), address)
          # `decide` reads only the stored rows: this check's own Dues are appended after it ran.
          stored = [h for h in history[e["id"]] if isinstance(h, OvertimeEmail)]
          for due in decide(status, stored, lines):
            subject, body = render(
              due, name=e["name"], total=status.total, lines=lines, week_start=week_of, now_local=now.astimezone(SETTINGS.tz)
            )
            inserted = await (
              await conn.execute(
                "INSERT INTO backend.overtime_emails (employee_id, week_of, kind, warning_line, reached_line, resets, total,"
                " subject, body) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                  e["id"],
                  week_of,
                  due.kind.value,
                  due.warning_line,
                  due.reached_line,
                  None if due.resets is None else sorted(k.value for k in due.resets),
                  status.total,
                  subject,
                  body,
                ),
              )
            ).fetchone()
            assert inserted is not None
            for address in addresses.values():
              await conn.execute(
                "INSERT INTO backend.overtime_email_copies (email_id, address) VALUES (%s, %s)", (inserted["id"], address)
              )
            history[e["id"]].append(due)
          if (when := next_due(status, done(history[e["id"]], lines), lines, now)) is not None:
            earliest.append(max(when, now + BREAK_MIN_WAIT) if state is EmployeeState.ON_BREAK else when)
        # A warning still unsent once its employee's reached email exists is stale; that email says it all.
        await conn.execute(
          "UPDATE backend.overtime_email_copies c SET error = 'superseded by the reached email'"
          " FROM backend.overtime_emails w WHERE c.email_id = w.id AND w.kind = 'warning' AND w.week_of = %s"
          " AND c.sent_at IS NULL AND c.error IS NULL AND EXISTS ("
          "SELECT FROM backend.overtime_emails r WHERE r.employee_id = w.employee_id AND r.week_of = w.week_of"
          " AND r.kind = 'reached' AND r.id > w.id)",
          (week_of,),
        )

      # A punch dated ahead takes effect then, so a line may be crossed at that moment.
      earliest.extend(
        effective.at
        for effective in apply_corrections([p for mine in punches.values() for p in mine], corrections)
        if effective.at > now
      )

      async with await connect(self.db.name) as conn:
        pending = await (
          await conn.execute(
            "SELECT c.email_id, c.address, m.subject, m.body FROM backend.overtime_email_copies c"
            " JOIN backend.overtime_emails m ON m.id = c.email_id"
            " WHERE c.sent_at IS NULL AND c.error IS NULL ORDER BY c.email_id, c.address"
          )
        ).fetchall()
      for copy in pending:
        error: str | None = None
        try:
          # An address that passes the database's and the page's checks can still fail to parse.
          message = prepare_email_message(
            {
              "subject": copy["subject"],
              "body": copy["body"],
              "from_addr": Address(display_name="SFT Timeclock", addr_spec=str(SETTINGS.alerts_email)),
              "to_addrs": [Address(addr_spec=copy["address"])],
            }
          )
        except (ValueError, HeaderParseError) as failure:
          error = str(failure)
          alert("Overtime email refused", f"{copy['address']}: {failure}", wait=False)
        else:
          try:
            # Blocking SMTP: a worker thread keeps the relay's loop free.
            await asyncio.to_thread(self.send, message)
          except (smtplib.SMTPException, OSError) as failure:
            # Permanent and this copy's own: it fails alone and the rest go, or one bad copy would block the queue. A
            # non-ASCII address alone needs SMTPUTF8; for an ASCII one, "not supported" is the server (STARTTLS, AUTH).
            if (
              (
                isinstance(failure, smtplib.SMTPRecipientsRefused)
                and all(code >= PERMANENT_FAILURE for code, _ in failure.recipients.values())
              )
              or (isinstance(failure, smtplib.SMTPDataError) and failure.smtp_code >= PERMANENT_FAILURE)
              or (isinstance(failure, smtplib.SMTPNotSupportedError) and not copy["address"].isascii())
            ):
              error = str(failure)
              alert("Overtime email refused", f"{copy['address']}: {failure}", wait=False)
            else:
              # Global (connection, sender, login, any 4xx): failing copies on it would drop every email.
              if not self._outage_alerted:
                alert("Overtime emails can't be sent", str(failure), wait=False)
                self._outage_alerted = True
              earliest.append(now + SEND_RETRY)
              break
          else:
            self._outage_alerted = False
        async with await connect(self.db.name) as conn:
          await conn.execute(
            "UPDATE backend.overtime_email_copies SET sent_at = CASE WHEN %(error)s::text IS NULL THEN now() END, error = %(error)s"
            " WHERE email_id = %(id)s AND address = %(address)s",
            {"error": error, "id": copy["email_id"], "address": copy["address"]},
          )
      else:
        self._outage_alerted = False  # a clean pass ends the outage even when nothing was left to send
      return min(earliest, default=None)

  @override
  async def main(self, scheduled_for: datetime) -> None:
    """One check, then plan the next at the time it returns (none: the entry goes idle); a database error retries later."""
    try:
      next_at = await self.check()
    except psycopg.Error as e:
      # wait=False: the default joins the send threads on the loop for up to ~21 s.
      alert("Overtime emails check failed", str(e), wait=False)
      next_at = self.now() + RETRY_DELAY
    if self.runner is None:  # the smoke test: nothing to schedule on
      LOGGER.info("overtime emails: no runner, so the next check (%s) isn't scheduled", next_at)
    elif next_at is None:
      self.runner.remove(self.name)
      LOGGER.info("overtime emails have nothing ahead; entry idle")
    else:
      self.runner.replace(self.name, Entry(self.name, At(next_at), self))
      LOGGER.info("next overtime emails check at %s", next_at)

  @override
  async def on_failure(
    self, scheduled_for: datetime, error: Exception, attempt: int, giving_up: bool, *, restart_before: datetime | None = None
  ) -> None:
    """Alert as every job does, then retry after `RETRY_DELAY`, so a bug can't end the emails."""
    await super().on_failure(scheduled_for, error, attempt, giving_up, restart_before=restart_before)
    runner = self.runner
    assert runner is not None  # only a runner calls this, after registering the job
    # A newer check already re-planned a superseded entry.
    if runner.stopping or runner.next_run(self.name) != scheduled_for:
      return
    runner.replace(self.name, Entry(self.name, At(self.now() + RETRY_DELAY), self))


async def listen_for_changes(job: OvertimeEmailsJob) -> None:
  """Check whenever a watched table changes, `CHANGE_DELAY` after the first of a burst; runs until cancelled.

  Every (re)connect checks too, since notifications sent while disconnected were missed.
  """
  db = job.db
  backoff = 1.0
  while True:
    try:
      async with await connect(db.name, autocommit=True) as conn:
        await conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(NOTIFY_CHANNEL)))
        await job.main(datetime.now(UTC))
        backoff = 1.0
        while True:
          watched = False
          # One `notifies()` at a time: each holds the connection's lock while iterating.
          async for n in conn.notifies(stop_after=1):
            try:
              watched = watched or Notification.model_validate_json(n.payload).table in WATCHED
            except ValidationError:
              # NOTIFY needs no privilege, so any login can send a malformed payload; it mustn't restart the process.
              LOGGER.warning("ignored a malformed %s notification in %s: %.200r", NOTIFY_CHANNEL, db.name, n.payload)
          if watched:
            await asyncio.sleep(CHANGE_DELAY)
            async for _ in conn.notifies(timeout=0):  # the burst: this check covers all of it
              pass
            await job.main(datetime.now(UTC))
    except psycopg.Error, OSError:
      LOGGER.warning("overtime emails listener for %s lost its connection; retrying in %.0f s", db.name, backoff, exc_info=True)
      await asyncio.sleep(backoff)
      backoff = min(backoff * 2, _MAX_BACKOFF)
