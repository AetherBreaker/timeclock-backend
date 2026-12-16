"""Helpers shared by the SourceAFIS tests: building employees, fingerprints and scans, and querying."""

# Standard library imports
import gzip
from datetime import UTC, datetime, timedelta
from functools import cache
from itertools import count
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

# Third party imports
from psycopg import sql

# First party imports
from timeclock_backend.databases import Database, connect

FIXTURES = Path(__file__).parent / "fixtures" / "afis"
WIDTH, HEIGHT = 384, 290
_pins = count(1000)


@cache
def pixels(name: str) -> bytes:
  return gzip.decompress((FIXTURES / f"{name}.raw.gz").read_bytes())


async def add_employee(db: Database) -> int:
  async with await connect(db.name) as conn:
    row = await (
      await conn.execute(
        "INSERT INTO employees (first_name, last_name, pin_username, pin_hash) VALUES ('Ann', 'Lee', %s, crypt('1234', gen_salt('bf'))) RETURNING id",
        (str(next(_pins)),),
      )
    ).fetchone()
  assert row is not None
  return row["id"]


async def add_fingerprint(db: Database, employee_id: int, finger: str = "right_index") -> UUID:
  fingerprint_id = uuid4()
  async with await connect(db.name) as conn:
    await conn.execute(
      "INSERT INTO fingerprints (id, employee_id, finger, template, registered_at, instance_id) VALUES (%s, %s, %s, '\\x00', now(), 'test')",
      (fingerprint_id, employee_id, finger),
    )
  return fingerprint_id


async def add_scan(  # each keyword is one way a scan can fail to qualify
  db: Database,
  employee_id: int,
  fingerprint_id: UUID,
  days_ago: float = 8,
  *,
  image: str = "ridges-0a",
  result: str = "matched",
  decided_by: str | None = None,
  old_best: tuple[UUID, int] | None = None,
  punch_employee: int | None = None,
  cleared: bool = False,
  corrected: bool = False,
) -> UUID:
  """A punched scan matched to `fingerprint_id`; under `decided_by='sourceafis'` that is its AFIS best, and `old_best` its old one."""
  # Under 28 days old: an insert clears older scans' images (prune_scan_biometrics).
  at = datetime.now(UTC) - timedelta(days=days_ago)
  scan_id, punch_id = uuid4(), uuid4()
  best = old_best if decided_by == "sourceafis" else (fingerprint_id, employee_id)
  afis_best = (fingerprint_id, employee_id) if decided_by == "sourceafis" else None
  async with await connect(db.name) as conn:
    await conn.execute(
      "INSERT INTO punches (id, employee_id, kind, at, instance_id) VALUES (%s, %s, 'clock_in', %s, 'test')",
      (punch_id, punch_employee or employee_id, at),
    )
    await conn.execute(
      "INSERT INTO fingerprint_scans (id, at, instance_id, result, best_fingerprint_id, best_employee_id, margin, outcome, punch_id,"
      " image, image_width, image_height, decided_by, afis_best_fingerprint_id, afis_best_employee_id)"
      " VALUES (%s, %s, 'test', %s, %s, %s, 0, 'punched', %s, %s, %s, %s, %s, %s, %s)",
      (
        scan_id,
        at,
        result,
        *(best or (None, None)),
        punch_id,
        None if cleared else pixels(image),
        WIDTH,
        HEIGHT,
        decided_by,
        *(afis_best or (None, None)),
      ),
    )
    if corrected:
      await conn.execute("INSERT INTO punch_corrections (punch_id, action, note) VALUES (%s, 'void', 'test')", (punch_id,))
  return scan_id


async def add_scans(db: Database, employee_id: int, fingerprint_id: UUID, images: list[str], first_day: int = 8) -> list[UUID]:
  """One qualifying scan per image, a day apart, the first `first_day` days old."""
  return [await add_scan(db, employee_id, fingerprint_id, first_day + i, image=image) for i, image in enumerate(images)]


async def set_settings(db: Database, **cols: object) -> None:
  assignments = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(name)) for name in cols)
  async with await connect(db.name) as conn:
    await conn.execute(sql.SQL("UPDATE config.settings SET {}").format(assignments), tuple(cols.values()))


async def query(db: Database, statement: str, params: tuple[object, ...] = ()) -> list[dict[str, Any]]:
  """The statement's rows; none for one that returns none."""
  async with await connect(db.name) as conn:
    cursor = await conn.execute(statement, params)  # pyright: ignore[reportArgumentType]
    return [] if cursor.description is None else await cursor.fetchall()
