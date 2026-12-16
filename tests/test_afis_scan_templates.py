"""Tests for the scan-template upkeep: which confirmed scans get a row, and when a row goes."""

# Standard library imports
from typing import Any

# Third party imports
import pytest
from afis_helpers import add_employee, add_fingerprint, add_scan, query

# First party imports
from timeclock_backend.bootstrap import bootstrap
from timeclock_backend.databases import DATABASES, Database
from timeclock_backend.jobs import afis_scan_templates
from timeclock_backend.jobs.afis_scan_templates import UPKEEP_CRON, keep_scan_templates
from timeclock_backend.schedule import STATIC
from timeclock_backend.scheduling import Cron


@pytest.fixture
async def migrated(fresh_database: Database) -> Database:
  await bootstrap([fresh_database])
  return fresh_database


async def test_adds_each_confirmed_scan(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  scan = await add_scan(migrated, e, f)
  assert await keep_scan_templates(migrated) == (1, 0)
  [row] = await query(migrated, "SELECT id, fingerprint_id, employee_id, template IS NOT NULL AS built FROM afis_scan_templates")
  assert row == {"id": scan, "fingerprint_id": f, "employee_id": e, "built": True}
  assert await keep_scan_templates(migrated) == (0, 0)


async def test_the_deciding_matchers_fingerprint_is_the_one_kept(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  old = await add_fingerprint(migrated, e, "left_index")
  await add_scan(migrated, e, f, decided_by="sourceafis", old_best=(old, e))
  await keep_scan_templates(migrated)
  [row] = await query(migrated, "SELECT fingerprint_id FROM afis_scan_templates")
  assert row["fingerprint_id"] == f


@pytest.mark.parametrize(
  "spoiler",
  [
    pytest.param({"corrected": True}, id="corrected punch"),
    pytest.param({"punch_employee": "other"}, id="punch by someone else"),
    pytest.param({"result": "too_weak"}, id="not matched"),
    pytest.param({"cleared": True}, id="image cleared"),
  ],
)
async def test_leaves_out_scans_that_do_not_qualify(migrated: Database, spoiler: dict[str, Any]) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  if spoiler.get("punch_employee") == "other":
    spoiler = {"punch_employee": await add_employee(migrated)}
  await add_scan(migrated, e, f, **spoiler)
  assert await keep_scan_templates(migrated) == (0, 0)
  assert await query(migrated, "SELECT id FROM afis_scan_templates") == []


async def test_removes_a_row_once_its_scan_is_corrected(migrated: Database) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  scan = await add_scan(migrated, e, f)
  await keep_scan_templates(migrated)
  await query(
    migrated,
    "INSERT INTO punch_corrections (punch_id, action, note) SELECT punch_id, 'void', 'x' FROM fingerprint_scans WHERE id = %s",
    (scan,),
  )
  assert await keep_scan_templates(migrated) == (0, 1)
  assert await query(migrated, "SELECT id FROM afis_scan_templates") == []


class _Panic(BaseException):
  """Stands in for pyo3's PanicException."""


async def test_an_unreadable_image_gets_a_null_template_once(migrated: Database, monkeypatch: pytest.MonkeyPatch) -> None:
  e = await add_employee(migrated)
  f = await add_fingerprint(migrated, e)
  await add_scan(migrated, e, f)
  calls = 0

  def panic(*_: object) -> None:
    nonlocal calls
    calls += 1
    raise _Panic

  monkeypatch.setattr(afis_scan_templates.Template, "from_image", panic)
  assert await keep_scan_templates(migrated) == (1, 0)
  [row] = await query(migrated, "SELECT template FROM afis_scan_templates")
  assert row["template"] is None
  assert await keep_scan_templates(migrated) == (0, 0)
  assert calls == 1


def test_upkeep_runs_every_five_minutes() -> None:
  by_name = {e.name: e for e in STATIC}
  for db in DATABASES:
    entry = by_name[f"afis_scan_templates:{db.name}"]
    assert entry.schedule == Cron("*/5 * * * *") == Cron(UPKEEP_CRON)
