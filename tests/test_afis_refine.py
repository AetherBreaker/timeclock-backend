"""Tests for the SourceAFIS refinement job: what qualifies, what gets written, holds, and how runs are requested."""

# Standard library imports
import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from itertools import count
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

# Third party imports
import psycopg
import pytest
from afis_helpers import HEIGHT, WIDTH, add_employee, add_fingerprint, add_scan, add_scans, pixels, query, set_settings
from timeclock_afis import Template

# First party imports
from timeclock_backend import afis_refine as afis_refine_core
from timeclock_backend.bootstrap import bootstrap
from timeclock_backend.databases import Database, connect
from timeclock_backend.jobs import afis_refine, afis_scan_templates
from timeclock_backend.jobs.afis_refine import AfisRefineJob, listen_for_afis_refine, write_version
from timeclock_backend.schedule import DYNAMIC
from timeclock_backend.scheduling import Entry, Runner, jobs as scheduling_jobs

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import AsyncGenerator, Callable


@pytest.fixture
async def migrated(fresh_database: Database) -> Database:
  await bootstrap([fresh_database])
  return fresh_database


@pytest.fixture(autouse=True)
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
  """Record `alert` calls; every call must pass `wait=False` so it can't block the loop."""
  recorded: list[tuple[str, str, dict[str, Any]]] = []

  def record(reason: str, details: str, **kwargs: Any) -> None:
    assert kwargs.get("wait") is False
    recorded.append((reason, details, kwargs))

  monkeypatch.setattr(afis_refine, "alert", record)
  monkeypatch.setattr(scheduling_jobs, "alert", record)
  return recorded


async def request(db: Database, *fingerprint_ids: UUID) -> int:
  [row] = await query(db, "INSERT INTO backend.afis_refine_runs (fingerprint_ids) VALUES (%s) RETURNING id", (list(fingerprint_ids),))
  return row["id"]


async def relax(db: Database, **cols: object) -> None:
  """The fixtures' templates have 3 to 5 detail points and score under 45, so the bars are lowered; `cols` override per test."""
  await set_settings(db, **{"afis_min_detail_points": 3, "afis_agreement_needed": 0, "afis_resemblance_bar": 1000, **cols})


async def run(db: Database, *fingerprint_ids: UUID) -> dict[str, Any]:
  """Request a run for these fingers, run it, and return its row."""
  run_id = await request(db, *fingerprint_ids)
  await AfisRefineJob(db).main(datetime.now(UTC))
  [row] = await query(
    db, "SELECT status, requested_by, results, error, started_at, finished_at FROM backend.afis_refine_runs WHERE id = %s", (run_id,)
  )
  return row


async def add_version(db: Database, fingerprint_id: UUID, images: list[str], *, active: bool = True) -> UUID:
  """An active SourceAFIS version holding one template per image."""
  version_id = uuid4()
  templates = [Template.from_image(pixels(image), WIDTH, HEIGHT, afis_refine.SCAN_DPI).to_bytes() for image in images]
  await query(
    db,
    "INSERT INTO afis_prints (id, fingerprint_id, templates, source, active, built_at, instance_id)"
    " VALUES (%s, %s, %s, 'registration', %s, now(), 'test')",
    (version_id, fingerprint_id, templates, active),
  )
  return version_id


async def versions(db: Database, fingerprint_id: UUID) -> list[dict[str, Any]]:
  return await query(
    db,
    "SELECT id, active, source, cardinality(templates) AS templates, instance_id FROM afis_prints WHERE fingerprint_id = %s ORDER BY built_at",
    (fingerprint_id,),
  )


async def images(db: Database, version_id: UUID) -> list[dict[str, Any]]:
  return await query(
    db, "SELECT position, scan_id, width, height FROM afis_print_images WHERE afis_print_id = %s ORDER BY position", (version_id,)
  )


async def changes(db: Database) -> list[str]:
  return [r["action"] for r in await query(db, "SELECT action::text FROM fingerprint_changes ORDER BY at")]


async def test_builds_a_version_from_qualifying_scans(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  scans = await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a", "ridges-0a", "ridges-0b"])
  await relax(migrated)
  row = await run(migrated, f)
  assert row["status"] == "done"
  assert row["started_at"] <= row["finished_at"]
  assert row["results"]["built"] == [str(f)]
  assert row["results"]["scans"] == len(scans)
  [version] = await versions(migrated, f)
  assert version["active"]
  assert version["source"] == "scans"
  assert version["templates"] == 5  # noqa: PLR2004  # afis_refine_scans
  assert version["instance_id"] == "backend"
  kept = await images(migrated, version["id"])
  assert [i["position"] for i in kept] == [0, 1, 2, 3, 4]
  assert {i["scan_id"] for i in kept} < set(scans)
  assert all((i["width"], i["height"]) == (WIDTH, HEIGHT) for i in kept)
  assert await changes(migrated) == ["rebuild"]
  [change] = await query(migrated, "SELECT employee_id, finger::text, approved_by, instance_id FROM fingerprint_changes")
  assert change == {"employee_id": e, "finger": "right_index", "approved_by": None, "instance_id": "backend"}


@pytest.mark.parametrize(
  "spoiler",
  [
    pytest.param({}, id="control: qualifies"),
    pytest.param({"corrected": True}, id="corrected punch"),
    pytest.param({"days_ago": 3}, id="within the wait"),
    pytest.param({"punch_employee": "other"}, id="punch by someone else"),
    pytest.param({"result": "too_weak"}, id="not matched"),
    pytest.param({"cleared": True}, id="image cleared"),
  ],
)
async def test_scans_that_do_not_qualify_are_left_out(migrated: Database, spoiler: dict[str, Any]) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a"])
  if spoiler.get("punch_employee") == "other":
    spoiler = {"punch_employee": await add_employee(migrated)}
  await add_scan(migrated, e, f, **{"days_ago": 20, **spoiler})
  await relax(migrated)
  row = await run(migrated, f)
  if not spoiler:
    assert row["results"]["built"] == [str(f)]
    return
  assert row["results"]["too_few"] == 1
  assert row["results"]["built"] == []
  assert await versions(migrated, f) == []


async def test_each_matcher_counts_for_its_own_print(migrated: Database) -> None:
  """Pre-migration and old-decided scans count for `best_fingerprint_id`; SourceAFIS-decided ones for `afis_best_fingerprint_id`."""
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  g = await add_fingerprint(migrated, e, "left_index")
  mine = [
    await add_scan(migrated, e, f, 8, decided_by=None),
    await add_scan(migrated, e, f, 9, decided_by=None, image="ridges-0b"),
    await add_scan(migrated, e, f, 10, decided_by="old", image="ridges-1a"),
    await add_scan(migrated, e, f, 11, decided_by="sourceafis", old_best=(g, e), image="ridges-2a"),
    await add_scan(migrated, e, f, 12, decided_by="sourceafis", old_best=(g, e)),
  ]
  await add_scan(migrated, e, g, 13, decided_by="sourceafis", old_best=(f, e))  # G's, though the old matcher named F
  await relax(migrated)
  row = await run(migrated, f, g)
  assert row["results"]["built"] == [str(f)]
  assert row["results"]["too_few"] == 1  # G
  [version] = await versions(migrated, f)
  assert {i["scan_id"] for i in await images(migrated, version["id"])} == set(mine)
  assert await versions(migrated, g) == []


async def test_a_held_finger_is_not_rebuilt(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a", "ridges-0a"])
  await relax(migrated)
  assert (await run(migrated, f))["results"]["built"] == [str(f)]
  [undone] = await query(migrated, "SELECT backend.afis_undo(%s) AS outcome", (f,))
  assert undone["outcome"] == "uncovered"
  await add_scans(migrated, e, f, ["ridges-1a", "ridges-2a"], first_day=20)
  row = await run(migrated, f)
  assert row["results"]["held"] == 1
  assert row["results"]["built"] == []
  [version] = await versions(migrated, f)
  assert not version["active"]
  assert await changes(migrated) == ["rebuild", "undo"]


async def test_rejects_a_version_that_scores_on_someone_else(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, ["ridges-2a"] * 5)
  other = await add_employee(migrated)
  g = await add_fingerprint(migrated, other)
  lookalike = await add_scan(migrated, other, g, 1, image="ridges-2a")  # within the wait: screened, though no candidate
  await relax(migrated)
  row = await run(migrated, f)
  [rejected] = row["results"]["rejected"]
  assert rejected["fingerprint_id"] == str(f)
  assert rejected["employee_id"] == e
  assert rejected["other_employee_id"] == other
  assert rejected["scan_id"] == str(lookalike)
  assert rejected["score"] >= 40  # noqa: PLR2004  # afis_refine_screen_bar
  assert row["results"]["built"] == []
  assert await versions(migrated, f) == []
  assert await changes(migrated) == []


async def test_rebuilding_keeps_one_previous_version(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a", "ridges-0a"])
  await relax(migrated)
  assert (await run(migrated, f))["results"]["built"] == [str(f)]
  [first] = await versions(migrated, f)
  for n, day in ((6, 20), (7, 21)):  # one more scan and one more pick each time, so each set differs
    await add_scan(migrated, e, f, day, image="ridges-1a")
    await set_settings(migrated, afis_refine_scans=n)
    assert (await run(migrated, f))["results"]["built"] == [str(f)]
  previous, current = await versions(migrated, f)
  assert (previous["active"], current["active"]) == (False, True)
  assert (previous["templates"], current["templates"]) == (6, 7)
  assert first["id"] not in {previous["id"], current["id"]}
  assert await images(migrated, first["id"]) == []
  [total] = await query(migrated, "SELECT count(*) AS n FROM afis_print_images")
  assert total["n"] == 6 + 7


async def test_an_unchanged_set_writes_nothing(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a", "ridges-0a"])
  await relax(migrated)
  await run(migrated, f)
  [before] = await versions(migrated, f)
  row = await run(migrated, f)
  assert row["results"]["unchanged"] == 1
  assert row["results"]["built"] == []
  assert await versions(migrated, f) == [before]
  assert await changes(migrated) == ["rebuild"]


async def test_a_version_keeps_its_images_after_the_scans_are_cleared(migrated: Database) -> None:
  """A rebuild copies a carried-over scan's image from the previous version once the scan's own has been pruned."""
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  first = await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a", "ridges-0a"])
  await relax(migrated)
  await run(migrated, f)
  await query(migrated, "UPDATE fingerprint_scans SET image = NULL WHERE id = ANY(%s)", (first,))
  added = await add_scan(migrated, e, f, 20, image="ridges-1a")
  await set_settings(migrated, afis_refine_scans=6)
  assert (await run(migrated, f))["results"]["built"] == [str(f)]
  _, current = await versions(migrated, f)
  assert {i["scan_id"] for i in await images(migrated, current["id"])} == {*first, added}


async def test_write_version_skips_a_deleted_fingerprint(migrated: Database) -> None:
  async with await connect(migrated.name, autocommit=True) as conn:
    assert await write_version(conn, uuid4(), [uuid4()], [b"template"]) == "gone"
  assert await query(migrated, "SELECT id FROM afis_prints") == []
  assert await changes(migrated) == []


async def test_write_version_skips_a_finger_held_since_loading(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  scan = await add_scan(migrated, e, f)
  await query(migrated, "INSERT INTO afis_holds (fingerprint_id) VALUES (%s)", (f,))
  async with await connect(migrated.name, autocommit=True) as conn:
    assert await write_version(conn, f, [scan], [b"template"]) == "held"
  assert await versions(migrated, f) == []
  assert await changes(migrated) == []


async def test_a_pruned_image_skips_only_that_finger(migrated: Database, monkeypatch: pytest.MonkeyPatch) -> None:
  """A chosen scan's image pruned between loading and writing skips its finger; the run finishes and builds the rest."""
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  g = await add_fingerprint(migrated, e, "left_index")
  await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a", "ridges-0a"])
  g_scans = await add_scans(migrated, e, g, ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a", "ridges-0a"], first_day=14)
  write = afis_refine.write_version

  async def prune_first(conn: Any, fingerprint_id: UUID, chosen: Any, templates: Any) -> str:
    if fingerprint_id == g:
      await query(migrated, "UPDATE fingerprint_scans SET image = NULL WHERE id = %s", (g_scans[0],))
    return await write(conn, fingerprint_id, chosen, templates)

  monkeypatch.setattr(afis_refine, "write_version", prune_first)
  await relax(migrated)
  row = await run(migrated, f, g)
  assert row["status"] == "done"
  assert row["results"]["built"] == [str(f)]
  assert row["results"]["pruned"] == 1
  assert len(await versions(migrated, f)) == 1
  assert await versions(migrated, g) == []
  assert await changes(migrated) == ["rebuild"]


FIVE = ["ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a", "ridges-0a"]


async def test_screening_builds_one_matcher_per_scan(migrated: Database, monkeypatch: pytest.MonkeyPatch) -> None:
  """Agreement builds one per candidate; screening one per scan, however many fingers it screens."""
  built: list[None] = []
  real = afis_refine_core.Matcher

  def counted(template: Any) -> Any:
    built.append(None)
    return real(template)

  monkeypatch.setattr(afis_refine_core, "Matcher", counted)
  e, other = await add_employee(migrated), await add_employee(migrated)
  named = []
  for employee, finger in ((e, "right_index"), (e, "left_index"), (other, "right_index")):
    named.append(await add_fingerprint(migrated, employee, finger))
    await add_scans(migrated, employee, named[-1], FIVE)
  await relax(migrated)
  row = await run(migrated, *named)
  assert row["status"] == "done"
  assert len(built) == 15 + 15  # agreement's 3 x 5, then the 15 scans once each


class Boom(BaseException):
  """Stands in for pyo3's PanicException, a BaseException."""


async def test_an_unreadable_image_skips_only_that_scan(migrated: Database, monkeypatch: pytest.MonkeyPatch) -> None:
  real = afis_scan_templates.Template
  calls = count()

  class Flaky:
    @staticmethod
    def from_image(*args: Any) -> Any:
      if next(calls) == 0:
        raise Boom
      return real.from_image(*args)

  monkeypatch.setattr(afis_scan_templates, "Template", Flaky)
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, [*FIVE, "ridges-0b"])
  await relax(migrated)
  row = await run(migrated, f)
  assert row["status"] == "done"
  assert row["results"]["scans"] == 5  # noqa: PLR2004
  assert row["results"]["built"] == [str(f)]


async def test_a_failed_pick_skips_only_that_finger(migrated: Database, monkeypatch: pytest.MonkeyPatch) -> None:
  real = afis_refine.agreement
  calls = count()

  def flaky(templates: Any) -> Any:
    if next(calls) == 0:
      raise Boom
    return real(templates)

  monkeypatch.setattr(afis_refine, "agreement", flaky)
  e = await add_employee(migrated)
  f, g = await add_fingerprint(migrated, e), await add_fingerprint(migrated, e, "left_index")
  await add_scans(migrated, e, f, FIVE)
  await add_scans(migrated, e, g, FIVE, first_day=14)
  await relax(migrated)
  row = await run(migrated, f, g)
  assert row["status"] == "done"
  assert row["results"]["failed"] == 1
  assert len(row["results"]["built"]) == 1


async def test_a_failed_screen_leaves_that_candidate_unwritten(migrated: Database, monkeypatch: pytest.MonkeyPatch) -> None:
  """Matching a scan against one candidate fails: that candidate is never written unscreened; the other is built."""
  real = afis_refine_core.Matcher
  e, other = await add_employee(migrated), await add_employee(migrated)
  f, g = await add_fingerprint(migrated, e), await add_fingerprint(migrated, other)
  await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b"] * 2 + ["ridges-0a"])
  await add_scans(migrated, other, g, ["ridges-2a"] * 5)
  target = afis_refine.Template.from_image(pixels("ridges-2a"), WIDTH, HEIGHT, afis_refine.SCAN_DPI).to_bytes()

  class Flaky:
    def __init__(self, template: Any) -> None:
      self.probe = template.to_bytes()
      self.inner = real(template)

    def match(self, candidate: Any) -> float:
      if candidate.to_bytes() == target != self.probe:  # g's candidate against e's scans; never agreement's own 2a pairs
        raise Boom
      return self.inner.match(candidate)

  monkeypatch.setattr(afis_refine_core, "Matcher", Flaky)
  await relax(migrated)
  row = await run(migrated, f, g)
  assert row["status"] == "done"
  assert row["results"]["failed"] == 1
  assert row["results"]["built"] == [str(f)]
  assert row["results"]["rejected"] == []
  assert await versions(migrated, g) == []


class FrozenClock:
  """The runner's clock, stopped: a scheduled wait never ends, so its next time stays readable."""

  def __init__(self, t: datetime) -> None:
    self.t = t

  def now(self) -> datetime:
    return self.t

  async def sleep(self, seconds: float) -> None:
    await asyncio.Event().wait()


@asynccontextmanager
async def listening(db: Database) -> AsyncGenerator[AfisRefineJob]:
  """`db`'s refine job declared idle on a runner, as in `schedule.DYNAMIC`, with the listener running."""
  job = AfisRefineJob(db)
  runner = Runner((), (Entry(f"afis_refine:{db.name}", None, job),), clock=FrozenClock(datetime.now(UTC)))
  await runner.start()
  task = asyncio.create_task(listen_for_afis_refine(job))
  try:
    yield job
  finally:
    task.cancel()
    async with asyncio.timeout(5):  # a listener stuck on its connection's lock fails here, rather than hanging the suite
      with suppress(asyncio.CancelledError):
        await task
    await runner.stop(1.0)


async def eventually(check: Callable[[], Any]) -> None:
  async with asyncio.timeout(10):
    while not await check():  # noqa: ASYNC110  # polls the database; there is nothing to await
      await asyncio.sleep(0.05)


async def test_a_request_row_drives_a_run(migrated: Database) -> None:
  f = await add_fingerprint(migrated, await add_employee(migrated))
  async with listening(migrated):
    run_id = await request(migrated, f)

    async def done() -> bool:
      [row] = await query(migrated, "SELECT status FROM backend.afis_refine_runs WHERE id = %s", (run_id,))
      return row["status"] == "done"

    await eventually(done)


async def test_a_database_error_mid_pass_reconnects(migrated: Database, monkeypatch: pytest.MonkeyPatch) -> None:
  """An error while handling a ping leaves the listener's connection usable for its exit, and the listener reconnects."""
  f = await add_fingerprint(migrated, await add_employee(migrated))
  calls: list[datetime] = []

  async def flaky(_job: AfisRefineJob, scheduled_for: datetime) -> None:
    calls.append(scheduled_for)
    if len(calls) == 2:  # noqa: PLR2004  # the first ping's pass; the first call is the connect's
      raise psycopg.OperationalError("connection lost")

  monkeypatch.setattr(AfisRefineJob, "main", flaky)
  async with listening(migrated):
    await eventually(lambda: asyncio.sleep(0, bool(calls)))
    await request(migrated, f)
    await eventually(lambda: asyncio.sleep(0, len(calls) >= 3))  # noqa: PLR2004  # the reconnect's pass


async def test_interrupted_runs_fail_on_connect(migrated: Database, alerts: list[tuple[str, str, dict[str, Any]]]) -> None:
  run_id = await request(migrated, await add_fingerprint(migrated, await add_employee(migrated)))
  await query(migrated, "UPDATE backend.afis_refine_runs SET status = 'running', started_at = now() WHERE id = %s", (run_id,))
  async with listening(migrated):

    async def failed() -> bool:
      [row] = await query(migrated, "SELECT status, error, finished_at FROM backend.afis_refine_runs WHERE id = %s", (run_id,))
      return row["status"] == "failed" and row["error"] == "interrupted by a restart" and row["finished_at"] is not None

    await eventually(failed)
  assert len(alerts) == 1


async def test_a_failed_run_alerts_and_records_its_error(
  migrated: Database, alerts: list[tuple[str, str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
  async def broken(_db: Database, _run_id: int) -> dict[str, object]:
    raise RuntimeError("boom")

  monkeypatch.setattr(afis_refine, "refine", broken)
  row = await run(migrated, await add_fingerprint(migrated, await add_employee(migrated)))
  assert row["status"] == "failed"
  assert row["error"] == "boom"
  assert row["finished_at"] is not None
  assert len(alerts) == 1


async def test_only_named_fingers_are_rebuilt(migrated: Database) -> None:
  e = await add_employee(migrated)
  f, g = await add_fingerprint(migrated, e), await add_fingerprint(migrated, e, "left_index")
  await add_scans(migrated, e, f, FIVE)
  await add_scans(migrated, e, g, FIVE, first_day=14)
  await relax(migrated)
  row = await run(migrated, f)
  assert row["results"]["built"] == [str(f)]
  assert len(await versions(migrated, f)) == 1
  assert await versions(migrated, g) == []


async def test_an_uncovered_named_finger_gets_a_version(migrated: Database) -> None:
  e = await add_employee(migrated)
  f, g = await add_fingerprint(migrated, e), await add_fingerprint(migrated, e, "left_index")
  await add_version(migrated, f, ["ridges-2a"])
  await add_scans(migrated, e, g, FIVE)
  await relax(migrated)
  assert (await run(migrated, g))["results"]["built"] == [str(g)]
  [version] = await versions(migrated, g)
  assert version["source"] == "scans"


async def test_a_named_held_finger_is_still_skipped(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, FIVE)
  await query(migrated, "INSERT INTO afis_holds (fingerprint_id) VALUES (%s)", (f,))
  await relax(migrated)
  row = await run(migrated, f)
  assert row["results"]["held"] == 1
  assert row["results"]["built"] == []
  assert await versions(migrated, f) == []


async def test_a_deleted_named_finger_counts_as_gone(migrated: Database) -> None:
  row = await run(migrated, uuid4())
  assert row["status"] == "done"
  assert row["results"]["gone"] == 1


@pytest.mark.parametrize(
  ("settings", "images", "reason", "count"),
  [
    pytest.param({"afis_centre_tolerance": 30}, FIVE, "off_centre", 1, id="off centre"),
    pytest.param({"afis_min_detail_points": 4}, FIVE, "too_few_detail_points", 4, id="too few"),
    pytest.param({"afis_max_detail_points": 4}, FIVE, "too_many_detail_points", 1, id="too many"),
  ],
)
async def test_candidates_failing_their_own_checks_are_skipped(
  migrated: Database, settings: dict[str, Any], images: list[str], reason: str, count: int
) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, images)
  await relax(migrated, **settings)
  row = await run(migrated, f)
  assert row["results"]["skipped"][reason] == count
  assert sum(row["results"]["skipped"].values()) == count


async def two_people(migrated: Database, other_version: list[str]) -> tuple[UUID, int, UUID]:
  """X's finger with five `0a` scans, and another active employee's finger holding the given version."""
  e, other = await add_employee(migrated), await add_employee(migrated)
  f, g = await add_fingerprint(migrated, e), await add_fingerprint(migrated, other)
  await add_scans(migrated, e, f, ["ridges-0a"] * 5)
  await add_version(migrated, g, other_version)
  await relax(migrated, afis_resemblance_bar=20)
  return f, other, g


async def test_a_candidate_resembling_another_persons_print_is_skipped(migrated: Database) -> None:
  f, _, _ = await two_people(migrated, ["ridges-0b"] * 5)
  row = await run(migrated, f)
  assert row["results"]["skipped"]["resembles"] == 5  # noqa: PLR2004
  assert row["results"]["too_few"] == 1
  assert await versions(migrated, f) == []


async def test_resemblance_is_counted_when_too_few_candidates_pass(migrated: Database) -> None:
  e, other = await add_employee(migrated), await add_employee(migrated)
  f, g = await add_fingerprint(migrated, e), await add_fingerprint(migrated, other)
  await add_scans(migrated, e, f, ["ridges-0a", "ridges-2a", "ridges-2a"])  # fewer than afis_refine_scans; only the 0a resembles
  await add_version(migrated, g, ["ridges-0b"] * 5)
  await relax(migrated, afis_resemblance_bar=20)
  row = await run(migrated, f)
  assert row["results"]["skipped"]["resembles"] == 1
  assert row["results"]["too_few"] == 1


async def test_a_candidate_resembling_another_persons_scan_is_skipped(migrated: Database) -> None:
  f, other, g = await two_people(migrated, ["ridges-2a"] * 5)
  await add_scan(migrated, other, g, 5, image="ridges-0b")
  row = await run(migrated, f)
  assert row["results"]["skipped"]["resembles"] == 5  # noqa: PLR2004
  assert await versions(migrated, f) == []


async def test_resemblance_days_zero_ignores_scans(migrated: Database) -> None:
  f, other, g = await two_people(migrated, ["ridges-2a"] * 5)
  await add_scan(migrated, other, g, 5, image="ridges-0b")
  await set_settings(migrated, afis_resemblance_days=0)
  row = await run(migrated, f)
  assert row["results"]["skipped"]["resembles"] == 0
  assert row["results"]["built"] == [str(f)]


async def test_a_stray_template_in_anothers_print_does_not_block(migrated: Database) -> None:
  """Four of the other version's five templates fail their checks, so its one resembling template doesn't count."""
  f, _, _ = await two_people(migrated, ["ridges-0b", *["ridges-1a"] * 4])
  await set_settings(migrated, afis_centre_tolerance=30)  # 1a is ~41 off centre, 0a and 0b are not
  row = await run(migrated, f)
  assert row["results"]["skipped"]["resembles"] == 0
  assert row["results"]["built"] == [str(f)]


async def test_an_inactive_employees_print_is_not_another_person(migrated: Database) -> None:
  f, other, _ = await two_people(migrated, ["ridges-0b"] * 5)
  await query(migrated, "UPDATE employees SET active = false WHERE id = %s", (other,))
  row = await run(migrated, f)
  assert row["results"]["skipped"]["resembles"] == 0
  assert row["results"]["built"] == [str(f)]


async def test_a_disagreeing_pick_is_dropped(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scans(migrated, e, f, ["ridges-0a", "ridges-0b", "ridges-0a", "ridges-0b", "ridges-1a", "ridges-2a"])
  await relax(migrated, afis_agreement_bar=20, afis_agreement_needed=1)  # 0a and 0b agree; 1a and 2a agree with none
  row = await run(migrated, f)
  assert row["results"]["dropped"] >= 1
  assert row["results"]["built"] == []


async def test_results_name_the_fingers(migrated: Database) -> None:
  e = await add_employee(migrated)
  f, g = await add_fingerprint(migrated, e), await add_fingerprint(migrated, e, "left_index")
  await add_scans(migrated, e, f, FIVE)
  await relax(migrated)
  row = await run(migrated, g, f)
  assert row["results"]["fingerprints"] == [str(g), str(f)]
  assert row["results"]["scans"] == 5  # noqa: PLR2004  # the table's rows
  assert set(row["results"]["skipped"]) == {"off_centre", "too_few_detail_points", "too_many_detail_points", "resembles"}
  assert row["results"]["dropped"] == 0


def test_no_weekly_entry() -> None:
  assert not any(e.name.startswith("afis_refine_weekly") for e in DYNAMIC)
