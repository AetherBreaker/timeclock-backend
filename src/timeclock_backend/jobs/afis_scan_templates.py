"""Keeps `afis_scan_templates` (one SourceAFIS template per confirmed scan, for the clocks' registration check) in step."""

# Standard library imports
import asyncio
import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Final, override

# Third party imports
from timeclock_afis import Template

# First party imports
from timeclock_backend.afis_refine import SCAN_DPI
from timeclock_backend.databases import Database, connect
from timeclock_backend.scheduling import JobBase

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Mapping
  from datetime import datetime

LOGGER: Final = logging.getLogger(__name__)
UPKEEP_CRON: Final = "*/5 * * * *"
# Scans extracted per thread-pool round: bounds the pixels held at once.
_BATCH: Final = 64
_LOCKS: Final[defaultdict[str, asyncio.Lock]] = defaultdict(asyncio.Lock)
# Confirmed scans: the decision matched, the punch stands as made, for the employee the deciding matcher named. `d.fingerprint_id`
# is the print that matcher picked; a null `decided_by` predates SourceAFIS, so the old matcher decided it. The one copy of the
# rule: the refine job builds on it too. It leaves the image out, so a scan whose image was pruned keeps its row until it ages out.
_CONFIRMED: Final = """
  FROM fingerprint_scans s JOIN punches p ON p.id = s.punch_id
  CROSS JOIN LATERAL (
    SELECT CASE WHEN s.decided_by = 'sourceafis' THEN s.afis_best_fingerprint_id ELSE s.best_fingerprint_id END AS fingerprint_id
  ) d
  WHERE s.result = 'matched' AND s.outcome = 'punched'
    AND p.employee_id = CASE WHEN s.decided_by = 'sourceafis' THEN s.afis_best_employee_id ELSE s.best_employee_id END
    AND NOT EXISTS (SELECT FROM punch_corrections c WHERE c.punch_id = s.punch_id)
"""
_DELETE: Final = f"DELETE FROM afis_scan_templates t WHERE NOT EXISTS (SELECT 1 {_CONFIRMED} AND s.id = t.id)"
_MISSING: Final = f"""
  SELECT s.id, s.at, s.image, s.image_width AS width, s.image_height AS height, d.fingerprint_id, p.employee_id
  {_CONFIRMED} AND s.image IS NOT NULL AND NOT EXISTS (SELECT FROM afis_scan_templates t WHERE t.id = s.id)
"""
# The EXISTS guard: a scan deleted since the cursor's snapshot has no row to hang this one on.
_INSERT: Final = """
  INSERT INTO afis_scan_templates (id, fingerprint_id, employee_id, at, template)
  SELECT %(id)s, %(fingerprint_id)s, %(employee_id)s, %(at)s, %(template)s WHERE EXISTS (SELECT FROM fingerprint_scans WHERE id = %(id)s)
  ON CONFLICT (id) DO NOTHING
"""


def _extract(row: Mapping[str, Any]) -> bytes | None:
  """The row's image as template bytes, or None for one SourceAFIS can't read.

  Anything but an exit is caught (pyo3's PanicException is a BaseException): the NULL row stops the next run retrying it.
  """
  try:
    return Template.from_image(row["image"], row["width"], row["height"], SCAN_DPI).to_bytes()
  except ValueError:
    return None
  except KeyboardInterrupt, SystemExit:
    raise
  except BaseException:  # logs ids, never the bytes
    LOGGER.exception("scan %s's image can't make a SourceAFIS template (%dx%d)", row["id"], row["width"], row["height"])
    return None


async def keep_scan_templates(db: Database) -> tuple[int, int]:
  """Delete the rows of scans no longer confirmed, then add the confirmed scans with an image and no row; `(added, deleted)`."""
  added = 0
  async with _LOCKS[db.name], await connect(db.name, autocommit=True) as conn:
    deleted = (await conn.execute(_DELETE)).rowcount
    with ThreadPoolExecutor() as pool:
      async with conn.transaction(), conn.cursor(name="afis_scan_templates_missing") as cursor:
        await cursor.execute(_MISSING)
        while rows := await cursor.fetchmany(_BATCH):
          templates = await asyncio.to_thread(list, pool.map(_extract, rows))
          inserted = conn.cursor()
          await inserted.executemany(_INSERT, [{**row, "template": t} for row, t in zip(rows, templates, strict=True)])
          added += inserted.rowcount
  return added, deleted


class AfisScanTemplatesJob(JobBase):
  """One database's upkeep of its scan templates."""

  def __init__(self, db: Database) -> None:
    """The job for `db`."""
    self.db = db

  @override
  async def main(self, scheduled_for: datetime) -> None:
    """Bring the templates in step; `scheduled_for` is unused, since the scans say what to do."""
    added, deleted = await keep_scan_templates(self.db)
    if added or deleted:
      LOGGER.info("scan templates in %s: %d added, %d deleted", self.db.name, added, deleted)
