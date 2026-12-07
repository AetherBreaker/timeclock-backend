"""The registry's tables."""

# First party imports
from timeclock_backend.databases import DATABASES
from timeclock_backend.jobs.overtime_emails import OvertimeEmailsJob
from timeclock_backend.schedule import DYNAMIC, STATIC


def test_registry_names_are_unique_and_cover_every_database() -> None:
  names = [e.name for e in (*STATIC, *DYNAMIC)]
  assert len(names) == len(set(names))
  assert {f"auto_clock_out:{db.name}" for db in DATABASES} <= set(names)


def test_registry_holds_the_overtime_entry() -> None:
  entry = next(e for e in DYNAMIC if e.name == "overtime_emails")
  assert entry.schedule is None
  assert isinstance(entry.job, OvertimeEmailsJob)
  assert entry.job.db.production


def test_registry_holds_the_afis_refine_entries() -> None:
  names = {e.name for e in DYNAMIC}
  for db in DATABASES:
    assert {f"afis_refine:{db.name}", f"afis_refine_weekly:{db.name}"} <= names
