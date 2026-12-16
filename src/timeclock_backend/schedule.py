"""The registry (spec §3): every scheduled entry the backend runs. Nothing else declares entries."""

# Standard library imports
from datetime import timedelta
from typing import Final

# First party imports
from timeclock_backend.databases import DATABASES
from timeclock_backend.jobs.afis_refine import AfisRefineJob, AfisRefineWeeklyJob
from timeclock_backend.jobs.afis_scan_templates import UPKEEP_CRON, AfisScanTemplatesJob
from timeclock_backend.jobs.auto_clock_out import AutoClockOutJob
from timeclock_backend.jobs.overtime_emails import OvertimeEmailsJob
from timeclock_backend.jobs.payroll_report import PayrollReportJob
from timeclock_backend.scheduling import Cron, Entry, Retry

# The scan-template upkeep runs on a fixed cron; the payroll report's time is a row of production's backend.report_schedules, so
# its entry is dynamic. A run still going at the next time is skipped (logged), and the per-database lock covers the rest.
STATIC: Final[tuple[Entry, ...]] = (
  *(Entry(f"afis_scan_templates:{db.name}", Cron(UPKEEP_CRON), AfisScanTemplatesJob(db)) for db in DATABASES),
)

# Idle until a listener's first pass schedules each one: startup's report schedule listener the payroll report (its
# recipients are backend.report_recipients rows), its settings listeners the clock-outs, its changes listener the overtime
# emails (production only: the test database holds production's punches), its SourceAFIS refine listeners the weekly
# refines (the refine entries themselves stay idle: request rows drive them).
DYNAMIC: Final[tuple[Entry, ...]] = (
  Entry(
    "payroll_report",
    None,
    PayrollReportJob(next(db for db in DATABASES if db.production)),
    catch_up=True,
    retry=Retry(timedelta(minutes=15), 4),
  ),
  Entry("overtime_emails", None, OvertimeEmailsJob(next(db for db in DATABASES if db.production))),
  *(Entry(f"auto_clock_out:{db.name}", None, AutoClockOutJob(db)) for db in DATABASES),
  *(Entry(f"afis_refine:{db.name}", None, AfisRefineJob(db)) for db in DATABASES),
  *(Entry(f"afis_refine_weekly:{db.name}", None, AfisRefineWeeklyJob(db)) for db in DATABASES),
)
