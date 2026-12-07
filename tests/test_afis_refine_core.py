"""The refinement core: week pooling, the agreement matrix, the greedy pick and the screening check."""

# Standard library imports
import gzip
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

# Third party imports
from timeclock_afis import Template

# First party imports
from timeclock_backend.afis_refine import SCAN_DPI, Candidate, agreement, pick, screen, week_pool

FIXTURES = Path(__file__).parent / "fixtures" / "afis"
BAR = 40
NEW_YORK = ZoneInfo("America/New_York")


def load(name: str) -> Template:
  """Build a template from an invented ridge-pattern fixture (384x290, 8-bit grey)."""
  return Template.from_image(gzip.decompress((FIXTURES / f"{name}.raw.gz").read_bytes()), 384, 290, SCAN_DPI)


def test_week_pool_spreads_and_caps() -> None:
  template = load("ridges-0a")
  start = datetime(2026, 12, 7, 15, tzinfo=UTC)  # a Monday, 10:00 in New York

  def scans(count: int) -> list[Candidate]:
    return [Candidate(uuid4(), start + timedelta(hours=i), template) for i in range(count)]

  thirteen = scans(13)
  assert week_pool(thirteen, NEW_YORK) == [thirteen[i] for i in (0, 2, 4, 6, 8, 10)]
  three = scans(3)
  assert week_pool(three, NEW_YORK) == three

  # Sunday 23:59 local sits in the previous week; merged with the 12 scans after it, k would be 2 over 13 and give 6, not 7.
  sunday = Candidate(uuid4(), datetime(2026, 12, 6, 23, 59, tzinfo=NEW_YORK), template)
  monday = [Candidate(uuid4(), datetime(2026, 12, 7, 0, i, tzinfo=NEW_YORK), template) for i in range(12)]
  pooled = week_pool([sunday, *monday], NEW_YORK)
  assert pooled == [sunday, *(monday[i] for i in (0, 2, 4, 6, 8, 10))]


def test_pick_follows_the_replay_rule() -> None:
  size = 7
  cluster = (1, 3, 4, 5, 6)
  matrix = [[0.0] * size for _ in range(size)]
  for i in range(size):
    for j in range(size):
      if i != j:
        matrix[i][j] = 10.0 if i in cluster and j in cluster else 1.0
  for x in (1, 4, 5, 6):  # row 3 has the highest sum, so it goes first
    matrix[3][x] = matrix[x][3] = 12.0
  assert pick(matrix, 5) == [3, 1, 4, 5, 6]

  flat = [[0.0 if i == j else 5.0 for j in range(6)] for i in range(6)]
  assert pick(flat, 3) == [0, 1, 2]

  assert pick([[0.0] * 5 for _ in range(5)], 5) == [0, 1, 2, 3, 4]
  assert pick([[0.0] * 4 for _ in range(4)], 5) is None


def test_agreement_is_symmetric_with_a_zero_diagonal() -> None:
  matrix = agreement([load("ridges-0a"), load("ridges-0b"), load("ridges-1a")])
  assert len(matrix) == len(matrix[0])
  for i in range(3):
    assert matrix[i][i] == 0
    for j in range(3):
      assert matrix[i][j] == matrix[j][i]
  assert matrix[0][1] > 0


def test_screen_flags_a_version_that_scores_on_someone_else() -> None:
  version = [load("ridges-2a")]
  same, other_id = uuid4(), uuid4()
  hit = screen(version, [(uuid4(), 8, load("ridges-0a")), (same, 7, load("ridges-2a"))], BAR)
  assert hit is not None
  assert hit[:2] == (same, 7)
  assert hit[2] >= BAR
  assert screen(version, [(other_id, 7, load("ridges-0a"))], BAR) is None
