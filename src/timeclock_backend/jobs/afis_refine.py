"""SourceAFIS refinement (specs 2026-12-07 §4.6, 2026-12-16 §4.3): runs the rows of `backend.afis_refine_runs`, inserted by hand.

A run rebuilds the SourceAFIS version of each finger it names (`fingerprint_ids`) from that finger's own confirmed punch scans,
picking only scans that pass the SourceAFIS registration rules (own checks, no resemblance to another person's finger, mutual
agreement). It screens the result against everyone else's scans and writes it as the active version, keeping one previous
version for `backend.afis_undo`. The scans come from `afis_scan_templates`, which a run first brings up to date.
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
from psycopg.types.json import Jsonb
from timeclock_afis import Template
from timeclock_schema.models import Settings
from timeclock_schema.print_rules import SCAN_DAYS, Bars, OtherPrint, counting_pairs, failing, off_centre, press_failure

# First party imports
from timeclock_backend.afis_refine import SCAN_DPI, Candidate, agreement, both_ways, choose, screen, week_pool
from timeclock_backend.databases import Database, connect
from timeclock_backend.jobs.afis_scan_templates import keep_scan_templates
from timeclock_backend.scheduling import JobBase
from timeclock_backend.settings import SETTINGS

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Mapping, Sequence

  # Third party imports
  from psycopg.rows import DictRow
  from timeclock_schema.enums import Finger

LOGGER: Final = logging.getLogger(__name__)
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
# Every scan with a template, flagged for the wait (a candidate) and the resemblance window (its person's finger is checked against).
_TEMPLATES: Final = """
  SELECT id, fingerprint_id, employee_id, at, template,
         at <= now() - make_interval(days => %(wait)s) AS past_wait,
         %(window)s > 0 AND at >= now() - make_interval(days => %(window)s) AS in_window
  FROM afis_scan_templates WHERE template IS NOT NULL
"""
# Every active employee's finger with an active SourceAFIS version: who a candidate may resemble.
_VERSIONS: Final = """
  SELECT p.id, p.fingerprint_id, f.employee_id, f.finger, p.templates FROM afis_prints p
  JOIN fingerprints f ON f.id = p.fingerprint_id JOIN employees e ON e.id = f.employee_id WHERE p.active AND e.active
"""
# The active scan-built versions' images: candidates again, so a good version isn't lost as its scans age out.
_KEPT: Final = """
  SELECT p.fingerprint_id, i.scan_id AS id, i.image, i.width, i.height, s.at FROM afis_print_images i
  JOIN afis_prints p ON p.id = i.afis_print_id JOIN fingerprint_scans s ON s.id = i.scan_id
  WHERE p.active AND p.source = 'scans' AND p.fingerprint_id = ANY(%s)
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


def _read(data: bytes, label: str) -> Template | None:
  """Template bytes as a template, or None for ones SourceAFIS can't read; as `_extract`, one bad row mustn't fail a run."""
  try:
    return Template.from_bytes(data)
  except KeyboardInterrupt, SystemExit:
    raise
  except BaseException:  # logs the label, never the bytes
    LOGGER.exception("%s's template can't be read", label)
    return None


async def refine(db: Database, run_id: int) -> dict[str, object]:  # noqa: C901, PLR0912, PLR0915  # one pass: load, then per finger
  """One run over the fingers its row names, in the array's order; returns its results for `afis_refine_runs.results`.

  CPU work (extraction, scoring, agreement, screening) runs in threads, so the relay's event loop never blocks.
  """
  started = time.monotonic()
  await keep_scan_templates(db)
  async with await connect(db.name, autocommit=True) as conn:
    settings_row = await (await conn.execute("SELECT * FROM config.settings")).fetchone()
    assert settings_row is not None  # config.settings always holds its one row
    settings = Settings.model_validate(settings_row)
    bars = Bars.sourceafis(settings)
    run_row = await (await conn.execute("SELECT fingerprint_ids FROM backend.afis_refine_runs WHERE id = %s", (run_id,))).fetchone()
    assert run_row is not None  # the caller claimed it
    named: list[UUID] = run_row["fingerprint_ids"]
    fingers = {
      r["id"]: r["employee_id"]
      for r in await (await conn.execute("SELECT id, employee_id FROM fingerprints WHERE id = ANY(%s)", (named,))).fetchall()
    }
    held = {r["fingerprint_id"] for r in await (await conn.execute("SELECT fingerprint_id FROM afis_holds")).fetchall()}

    # Another person's finger: an active employee's with an active version, its window scans' templates beside it.
    covered: dict[UUID, tuple[UUID, int, Finger, list[Template]]] = {}
    for row in await (await conn.execute(_VERSIONS)).fetchall():
      read = [_read(data, f"version {row['id']}") for data in row["templates"]]
      covered[row["fingerprint_id"]] = (row["id"], row["employee_id"], row["finger"], [t for t in read if t is not None])
    screening: list[tuple[UUID, int, Template]] = []
    own_rows: defaultdict[UUID, list[Candidate]] = defaultdict(list)
    window: defaultdict[UUID, list[Template]] = defaultdict(list)
    for row in await (
      await conn.execute(
        _TEMPLATES, {"wait": settings.afis_refine_wait_days, "window": min(settings.afis_resemblance_days, SCAN_DAYS)}
      )
    ).fetchall():
      if (template := _read(row["template"], f"scan {row['id']}")) is None:
        continue
      screening.append((row["id"], row["employee_id"], template))
      if row["fingerprint_id"] in fingers and row["past_wait"]:
        own_rows[row["fingerprint_id"]].append(Candidate(row["id"], row["at"], template))
      if row["in_window"]:
        window[row["fingerprint_id"]].append(template)
    kept: defaultdict[UUID, list[Candidate]] = defaultdict(list)
    kept_ids: defaultdict[UUID, set[UUID]] = defaultdict(set)
    # A server-side cursor streams the kept images, keeping only templates, so pixels never pile up in memory.
    with ThreadPoolExecutor() as pool:
      async with conn.transaction(), conn.cursor(name="afis_refine_kept") as cursor:
        await cursor.execute(_KEPT, (named,))
        while rows := await cursor.fetchmany(_BATCH):
          for row, template in zip(rows, await asyncio.to_thread(list, pool.map(_extract, rows)), strict=True):
            kept_ids[row["fingerprint_id"]].add(row["id"])
            if template is not None:
              kept[row["fingerprint_id"]].append(Candidate(row["id"], row["at"], template))

    # Every named finger's candidate version first, so screening is one pass over the scans for all of them.
    tally = dict.fromkeys(("unchanged", "too_few", "held", "failed", "gone", "pruned"), 0)
    skipped: dict[str, int] = dict.fromkeys(("off_centre", "too_few_detail_points", "too_many_detail_points", "resembles"), 0)
    dropped = 0
    judged: dict[UUID, tuple[OtherPrint, frozenset[int]]] = {}  # each other finger's print, judged once on first need
    versions: dict[UUID, tuple[int, list[Template]]] = {}
    chosen_ids: dict[UUID, list[UUID]] = {}
    for fingerprint_id in named:
      if fingerprint_id in held:
        tally["held"] += 1
        continue
      if (employee_id := fingers.get(fingerprint_id)) is None:
        tally["gone"] += 1
        continue
      pooled = {c.scan_id: c for c in (*week_pool(own_rows[fingerprint_id], SETTINGS.tz), *kept[fingerprint_id])}
      candidates: list[Candidate] = []
      for candidate in sorted(pooled.values(), key=lambda c: c.at):
        t = candidate.template
        if (failure := press_failure(len(t.minutiae), off_centre(t.minutiae, t.width, t.height), bars)) is None:
          candidates.append(candidate)
        else:
          skipped[failure.value.replace(" ", "_")] += 1
      try:
        # Another person's finger: another employee's covered finger. A candidate with a counting pair to any is skipped.
        rivals = {f: found for f, found in covered.items() if found[1] != employee_id}
        flat = [t for f, found in rivals.items() for t in (*found[3], *window[f])]
        if len(candidates) >= settings.afis_refine_scans and flat:
          scores = await asyncio.to_thread(both_ways, [c.template for c in candidates], flat)
          resembling: set[int] = set()
          start = 0
          for f, (version_id, owner, finger, templates) in rivals.items():
            versions_end, end = start + len(templates), start + len(templates) + len(window[f])
            if any(x >= bars.resemblance_bar for row in scores for x in row[start:end]):
              if f not in judged:
                matrix = await asyncio.to_thread(agreement, templates)
                measures = tuple((len(t.minutiae), off_centre(t.minutiae, t.width, t.height)) for t in templates)
                other = OtherPrint(version_id, owner, finger, measures, tuple(tuple(r) for r in matrix))
                judged[f] = other, failing(other, bars)
              other, bad = judged[f]
              prints = {i: row[start:versions_end] for i, row in enumerate(scores)}
              scans = {i: max(row[versions_end:end]) for i, row in enumerate(scores) if end > versions_end}
              resembling.update(counting_pairs(other, bad, prints, scans, bars.resemblance_bar)[1])
            start = end
          skipped["resembles"] += len(resembling)
          candidates = [c for i, c in enumerate(candidates) if i not in resembling]
        chosen, drops = choose(await asyncio.to_thread(agreement, [c.template for c in candidates]), settings.afis_refine_scans, bars)
      except KeyboardInterrupt, SystemExit, asyncio.CancelledError:
        raise
      except BaseException:  # as in _extract: a panic on one finger's templates skips that finger
        LOGGER.exception("choosing fingerprint %s's version failed", fingerprint_id)
        tally["failed"] += 1
        continue
      dropped += drops
      if chosen is None:
        tally["too_few"] += 1
        continue
      ids = [candidates[i].scan_id for i in chosen]
      if set(ids) == kept_ids[fingerprint_id]:
        tally["unchanged"] += 1
        continue
      versions[fingerprint_id] = (employee_id, [candidates[i].template for i in chosen])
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
    "fingerprints": [str(f) for f in named],
    "scans": len(screening),
    "built": built,
    **tally,
    "skipped": skipped,
    "dropped": dropped,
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


async def listen_for_afis_refine(job: AfisRefineJob) -> None:
  """Run requests as they're pinged; runs until cancelled.

  Every (re)connect first fails the runs left `running` (the listener is its database's one runner, so they were stranded),
  then runs what is pending, since notifications sent while disconnected were missed.
  """
  db = job.db
  backoff = 1.0
  while True:
    try:
      async with await connect(db.name, autocommit=True) as conn:
        await conn.execute("LISTEN afis_refine_runs")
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
        # notifies() holds the connection's lock from its first notification until closed: aclosing releases it before the
        # connection's exit, whose rollback (on an error or a cancel) would otherwise wait on it forever.
        async with aclosing(conn.notifies()) as notifies:
          while True:
            await job.main(datetime.now(UTC))
            await anext(notifies)
    except psycopg.Error, OSError:
      LOGGER.warning("SourceAFIS refine listener for %s lost its connection; retrying in %.0f s", db.name, backoff, exc_info=True)
      await asyncio.sleep(backoff)
      backoff = min(backoff * 2, _MAX_BACKOFF)
