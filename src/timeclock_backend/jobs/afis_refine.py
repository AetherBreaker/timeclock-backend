"""SourceAFIS refinement (spec 2026-12-07 §4.6): runs the rows of `backend.afis_refine_runs`, inserted by hand or weekly.

A run rebuilds each unheld finger's SourceAFIS version from that finger's own confirmed punch scans, screens it against
everyone else's scans, and writes it as the active version, keeping one previous version for `backend.afis_undo`.
"""

# Standard library imports
import asyncio
import logging
import time
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, override
from uuid import UUID, uuid4

# Third party imports
import psycopg
from aeth_ext.errors.err_handling import alert
from psycopg import sql
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from timeclock_afis import Template
from timeclock_schema.models import Settings
from timeclock_schema.wire import NOTIFY_CHANNEL, Notification

# First party imports
from timeclock_backend.afis_refine import SCAN_DPI, Candidate, agreement, pick, screen, week_pool
from timeclock_backend.databases import Database, connect
from timeclock_backend.scheduling import Cron, Entry, JobBase
from timeclock_backend.settings import SETTINGS

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Mapping, Sequence

  # Third party imports
  from psycopg.rows import DictRow

LOGGER: Final = logging.getLogger(__name__)
WEEKLY_CRON: Final = "0 3 * * 1"  # Monday 03:00 in the backend's zone
INTERRUPTED: Final = "interrupted by a restart"
_MAX_BACKOFF: Final = 60.0
# Scans extracted per thread-pool round: bounds the pixels held at once.
_BATCH: Final = 64
# Keeps one database's runs from overlapping (the listener's passes, and its stranded-row sweep).
_RUN_LOCKS: Final[defaultdict[str, asyncio.Lock]] = defaultdict(asyncio.Lock)
_CLAIM: Final = """
  UPDATE backend.afis_refine_runs SET status = 'running', started_at = now()
  WHERE id = (SELECT id FROM backend.afis_refine_runs WHERE status = 'pending' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
  RETURNING id
"""
# Confirmed scans: the decision matched, the punch stands as made, for the employee the deciding matcher named. Each counts
# for the print its deciding matcher picked; a null `decided_by` predates SourceAFIS, so the old matcher decided it.
_SCANS: Final = """
  SELECT s.id, s.at, s.image, s.image_width AS width, s.image_height AS height,
         CASE WHEN s.decided_by = 'sourceafis' THEN s.afis_best_fingerprint_id ELSE s.best_fingerprint_id END AS fingerprint_id,
         p.employee_id, s.at <= now() - make_interval(days => %s) AS candidate
  FROM fingerprint_scans s JOIN punches p ON p.id = s.punch_id
  WHERE s.result = 'matched' AND s.outcome = 'punched' AND s.image IS NOT NULL
    AND p.employee_id = CASE WHEN s.decided_by = 'sourceafis' THEN s.afis_best_employee_id ELSE s.best_employee_id END
    AND NOT EXISTS (SELECT FROM punch_corrections c WHERE c.punch_id = s.punch_id)
"""
# The active scan-built versions' images: candidates again, so a good version isn't lost as its scans age out.
_KEPT: Final = """
  SELECT p.fingerprint_id, i.scan_id AS id, i.image, i.width, i.height, s.at FROM afis_print_images i
  JOIN afis_prints p ON p.id = i.afis_print_id JOIN fingerprint_scans s ON s.id = i.scan_id
  WHERE p.active AND p.source = 'scans'
"""
# The image is the scan's own, or, once pruned, the copy the replaced version holds.
_COPY_IMAGE: Final = """
  INSERT INTO afis_print_images (afis_print_id, position, image, width, height, scan_id)
  SELECT %(version)s, %(position)s, image, width, height, %(scan)s FROM (
    SELECT image, image_width AS width, image_height AS height, 0 AS rank FROM fingerprint_scans WHERE id = %(scan)s AND image IS NOT NULL
    UNION ALL
    SELECT i.image, i.width, i.height, 1 FROM afis_print_images i JOIN afis_prints p ON p.id = i.afis_print_id
    WHERE p.fingerprint_id = %(fingerprint)s AND i.scan_id = %(scan)s
  ) AS found ORDER BY rank LIMIT 1
"""


def _extract(row: Mapping[str, Any]) -> Template | None:
  """The row's image as a template, or None for one SourceAFIS can't read.

  Anything but an exit is caught (pyo3's PanicException is a BaseException): one bad stored image would otherwise fail
  every run for as long as it is kept.
  """
  try:
    return Template.from_image(row["image"], row["width"], row["height"], SCAN_DPI)
  except ValueError:
    return None
  except KeyboardInterrupt, SystemExit:
    raise
  except BaseException:  # logs ids, never the bytes
    LOGGER.exception("scan %s's image can't make a SourceAFIS template (%dx%d)", row["id"], row["width"], row["height"])
    return None


async def write_version(
  conn: psycopg.AsyncConnection[DictRow], fingerprint_id: UUID, chosen: Sequence[UUID], templates: Sequence[bytes]
) -> Literal["built", "gone", "held", "pruned"]:
  """Make `chosen`'s templates the finger's active version in one transaction, and say how it went.

  The replaced version becomes the previous one and any older one is deleted with its images. Images go in pick order.
  Nothing is written when the print was deleted (`gone`) or held since loading, or when a chosen scan's image was pruned
  mid-run with no version holding a copy (`pruned`: the next run picks again from what is left).
  """
  outcome: Literal["built", "pruned"] = "pruned"  # stays so only when the Rollback below ends the block
  async with conn.transaction() as tx:
    # NO KEY UPDATE: excludes a concurrent delete of the print (FOR UPDATE) without blocking afis_undo's hold insert (its
    # foreign key check takes KEY SHARE). Undo locks the versions first, so FOR UPDATE here could deadlock with it.
    present = await conn.execute("SELECT 1 FROM fingerprints WHERE id = %s FOR NO KEY UPDATE", (fingerprint_id,))
    if await present.fetchone() is None:
      return "gone"
    # Waits out an undo in flight, so the hold check after it sees that undo's hold.
    await conn.execute("SELECT 1 FROM afis_prints WHERE fingerprint_id = %s FOR UPDATE", (fingerprint_id,))
    held = await conn.execute("SELECT 1 FROM afis_holds WHERE fingerprint_id = %s", (fingerprint_id,))
    if await held.fetchone() is not None:
      return "held"
    await conn.execute("DELETE FROM afis_prints WHERE fingerprint_id = %s AND NOT active", (fingerprint_id,))
    # Before the insert: the one-active unique index is checked row by row.
    await conn.execute("UPDATE afis_prints SET active = false WHERE fingerprint_id = %s AND active", (fingerprint_id,))
    version_id = uuid4()
    await conn.execute(
      "INSERT INTO afis_prints (id, fingerprint_id, templates, source, active, built_at, instance_id) "
      "VALUES (%s, %s, %s, 'scans', true, now(), 'backend')",
      (version_id, fingerprint_id, list(templates)),
    )
    for position, scan_id in enumerate(chosen):
      copied = await conn.execute(
        _COPY_IMAGE, {"version": version_id, "position": position, "scan": scan_id, "fingerprint": fingerprint_id}
      )
      if copied.rowcount != 1:
        LOGGER.warning("scan %s's image was pruned mid-run; fingerprint %s not rebuilt", scan_id, fingerprint_id)
        raise psycopg.Rollback(tx)  # caught by `tx` itself, which rolls the finger back
    await conn.execute(
      "INSERT INTO fingerprint_changes (id, employee_id, finger, action, at, instance_id) "
      "SELECT %s, employee_id, finger, 'rebuild', now(), 'backend' FROM fingerprints WHERE id = %s",
      (uuid4(), fingerprint_id),
    )
    outcome = "built"
  return outcome


async def refine(db: Database, run_id: int) -> dict[str, object]:  # noqa: C901, PLR0912, PLR0915  # one pass: load, then per finger
  """One whole run over `db`'s fingers; returns its results for `afis_refine_runs.results`.

  CPU work (extraction, agreement, screening) runs in threads, so the relay's event loop never blocks.
  """
  started = time.monotonic()
  async with await connect(db.name, autocommit=True) as conn:
    settings_row = await (await conn.execute("SELECT * FROM config.settings")).fetchone()
    assert settings_row is not None  # config.settings always holds its one row
    settings = Settings.model_validate(settings_row)
    fingerprints = await (await conn.execute("SELECT id, employee_id, finger FROM fingerprints")).fetchall()
    held = {r["fingerprint_id"] for r in await (await conn.execute("SELECT fingerprint_id FROM afis_holds")).fetchall()}
    screening: list[tuple[UUID, int, Template]] = []
    qualifying: defaultdict[UUID, list[Candidate]] = defaultdict(list)
    kept: defaultdict[UUID, list[Candidate]] = defaultdict(list)
    kept_ids: defaultdict[UUID, set[UUID]] = defaultdict(set)
    # Server-side cursors stream the scans and the kept images, keeping only templates, so pixels never pile up in memory.
    with ThreadPoolExecutor() as pool:
      async with conn.transaction():
        async with conn.cursor(name="afis_refine_scans") as cursor:
          await cursor.execute(_SCANS, (settings.afis_refine_wait_days,))
          while rows := await cursor.fetchmany(_BATCH):
            for row, template in zip(rows, await asyncio.to_thread(list, pool.map(_extract, rows)), strict=True):
              if template is not None:
                screening.append((row["id"], row["employee_id"], template))
                if row["candidate"]:
                  qualifying[row["fingerprint_id"]].append(Candidate(row["id"], row["at"], template))
        async with conn.cursor(name="afis_refine_kept") as cursor:
          await cursor.execute(_KEPT)
          while rows := await cursor.fetchmany(_BATCH):
            for row, template in zip(rows, await asyncio.to_thread(list, pool.map(_extract, rows)), strict=True):
              kept_ids[row["fingerprint_id"]].add(row["id"])
              if template is not None:
                kept[row["fingerprint_id"]].append(Candidate(row["id"], row["at"], template))

    # Every finger's candidate version first, so screening is one pass over the scans for all of them.
    tally = dict.fromkeys(("unchanged", "too_few", "held", "failed", "gone", "pruned"), 0)
    versions: dict[UUID, tuple[int, list[Template]]] = {}
    chosen_ids: dict[UUID, list[UUID]] = {}
    for fingerprint in fingerprints:
      fingerprint_id = fingerprint["id"]
      if fingerprint_id in held:
        tally["held"] += 1
        continue
      pooled = {c.scan_id: c for c in (*week_pool(qualifying[fingerprint_id], SETTINGS.tz), *kept[fingerprint_id])}
      candidates = sorted(pooled.values(), key=lambda c: c.at)
      if len(candidates) < settings.afis_refine_scans:
        tally["too_few"] += 1
        continue
      try:
        chosen = pick(await asyncio.to_thread(agreement, [c.template for c in candidates]), settings.afis_refine_scans)
      except KeyboardInterrupt, SystemExit, asyncio.CancelledError:
        raise
      except BaseException:  # as in _extract: a panic on one finger's templates skips that finger
        LOGGER.exception("choosing fingerprint %s's version failed", fingerprint_id)
        tally["failed"] += 1
        continue
      assert chosen is not None  # there are enough candidates
      ids = [candidates[i].scan_id for i in chosen]
      if set(ids) == kept_ids[fingerprint_id]:
        tally["unchanged"] += 1
        continue
      versions[fingerprint_id] = (fingerprint["employee_id"], [candidates[i].template for i in chosen])
      chosen_ids[fingerprint_id] = ids

    hits, failed = await asyncio.to_thread(screen, versions, screening, settings.afis_refine_screen_bar)
    built: list[str] = []
    rejected: list[dict[str, object]] = []
    for fingerprint_id, (employee_id, version) in versions.items():
      if fingerprint_id in failed:
        tally["failed"] += 1
        continue
      if hit := hits.get(fingerprint_id):
        scan_id, other_employee_id, score = hit
        rejected.append(
          {
            "fingerprint_id": str(fingerprint_id),
            "employee_id": employee_id,
            "other_employee_id": other_employee_id,
            "scan_id": str(scan_id),
            "score": score,
          }
        )
        continue
      outcome = await write_version(conn, fingerprint_id, chosen_ids[fingerprint_id], [t.to_bytes() for t in version])
      if outcome == "built":
        built.append(str(fingerprint_id))
      else:
        tally[outcome] += 1
  results: dict[str, object] = {
    "scans": len(screening),
    "built": built,
    **tally,
    "rejected": rejected,
    "seconds": round(time.monotonic() - started, 1),
  }
  LOGGER.info("SourceAFIS refine run %d in %s: %s", run_id, db.name, results)
  return results


class AfisRefineJob(JobBase):
  """One database's refine runs; its entry stays idle, since the listener drives it."""

  def __init__(self, db: Database) -> None:
    """The job for `db`."""
    self.db = db

  @override
  async def main(self, scheduled_for: datetime) -> None:
    """Claim and run the pending rows oldest first, one at a time; `scheduled_for` is unused, since the rows say what to run.

    A failed run is marked `failed` with its error and alerted, and the next row still runs.
    """
    db = self.db
    async with _RUN_LOCKS[db.name]:
      while True:
        async with await connect(db.name, autocommit=True) as conn:
          claimed = await (await conn.execute(_CLAIM)).fetchone()
        if claimed is None:
          return
        run_id = claimed["id"]
        try:
          results = await refine(db, run_id)
        except Exception as exc:
          LOGGER.exception("SourceAFIS refine run %d in %s failed", run_id, db.name)
          # wait=False: the default joins the senders, blocking the loop.
          details = f"Run {run_id} in {db.name}:\n\n{''.join(traceback.format_exception(exc))}"
          alert(f"SourceAFIS refine run {run_id} failed", details, wait=False, exc=exc)
          outcome = ("failed", None, str(exc) or type(exc).__name__)
        else:
          outcome = ("done", Jsonb(results), None)
        async with await connect(db.name, autocommit=True) as conn:
          await conn.execute(
            "UPDATE backend.afis_refine_runs SET status = %s, results = %s, error = %s, finished_at = now() WHERE id = %s",
            (*outcome, run_id),
          )


class AfisRefineWeeklyJob(JobBase):
  """One database's weekly request; the listener schedules its entry while `afis_refine_weekly` is on."""

  def __init__(self, db: Database) -> None:
    """The job for `db`."""
    self.db = db

  @override
  async def main(self, scheduled_for: datetime) -> None:
    """Request a run, as the owner does by hand; its ping starts it."""
    async with await connect(self.db.name, autocommit=True) as conn:
      await conn.execute("INSERT INTO backend.afis_refine_runs (requested_by) VALUES ('weekly')")


async def listen_for_afis_refine(job: AfisRefineJob, weekly: AfisRefineWeeklyJob) -> None:  # noqa: C901  # report_sends' loop plus the weekly entry
  """Run requests as they're pinged, and keep the weekly entry in step with `afis_refine_weekly`; runs until cancelled.

  Every (re)connect first fails the runs left `running` (the listener is its database's one runner, so they were stranded),
  then does both, since notifications sent while disconnected were missed.
  """
  db = job.db
  runner = weekly.runner
  assert runner is not None  # registered from schedule.DYNAMIC before the listeners start
  weekly_on: bool | None = None
  backoff = 1.0
  while True:
    try:
      async with await connect(db.name, autocommit=True) as conn:
        await conn.execute("LISTEN afis_refine_runs")
        await conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(NOTIFY_CHANNEL)))
        async with _RUN_LOCKS[db.name]:
          cursor = await conn.execute(
            "UPDATE backend.afis_refine_runs SET status = 'failed', error = %s, finished_at = now() WHERE status = 'running' RETURNING id",
            (INTERRUPTED,),
          )
          stranded = [r["id"] for r in await cursor.fetchall()]
        if stranded:
          alert(
            f"SourceAFIS refine run(s) interrupted in {db.name}", f"Runs {stranded} were marked failed: {INTERRUPTED}.", wait=False
          )
        backoff = 1.0
        settings_changed = requested = True
        # notifies() holds the connection's lock from its first notification until closed: the settings read takes a connection
        # of its own, and aclosing releases the lock before the connection's exit, whose rollback (on an error or a cancel)
        # would otherwise wait on it forever.
        async with aclosing(conn.notifies()) as notifies:
          while True:
            if settings_changed:
              async with await connect(db.name, autocommit=True) as reader:
                row = await (await reader.execute("SELECT afis_refine_weekly FROM config.settings")).fetchone()
              assert row is not None  # config.settings always holds its one row
              if row["afis_refine_weekly"] != weekly_on:
                weekly_on = row["afis_refine_weekly"]
                if weekly_on:
                  runner.replace(weekly.name, Entry(weekly.name, Cron(WEEKLY_CRON), weekly))
                else:
                  runner.remove(weekly.name)
                LOGGER.info("weekly SourceAFIS refine in %s %s", db.name, "on" if weekly_on else "off")
            if requested:
              await job.main(datetime.now(UTC))
            n = await anext(notifies)
            requested = n.channel == "afis_refine_runs"
            settings_changed = False
            if not requested:
              try:
                settings_changed = Notification.model_validate_json(n.payload).table == "config.settings"
              except ValidationError:
                # NOTIFY needs no privilege, so any login can send a malformed payload; it mustn't restart the listener.
                LOGGER.warning("ignored a malformed %s notification in %s: %.200r", NOTIFY_CHANNEL, db.name, n.payload)
    except psycopg.Error, OSError:
      LOGGER.warning("SourceAFIS refine listener for %s lost its connection; retrying in %.0f s", db.name, backoff, exc_info=True)
      await asyncio.sleep(backoff)
      backoff = min(backoff * 2, _MAX_BACKOFF)
