"""The refinement core: week pooling, the agreement matrix, the greedy pick and the screening check."""

# Standard library imports
import gzip
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

# Third party imports
from timeclock_afis import Matcher, Template
from timeclock_schema.print_rules import Bars

# First party imports
from timeclock_backend import afis_refine
from timeclock_backend.afis_refine import SCAN_DPI, Candidate, agreement, both_ways, choose, pick, screen, week_pool

if TYPE_CHECKING:
  # Third party imports
  import pytest

FIXTURES = Path(__file__).parent / "fixtures" / "afis"
BAR = 40
BARS = Bars(centre_tolerance=80, min_detail_points=15, max_detail_points=80, agreement_bar=10, agreement_needed=1, resemblance_bar=35)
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
  flagged, clean, own, lookalike = uuid4(), uuid4(), uuid4(), uuid4()
  versions = {flagged: (1, [load("ridges-2a")]), clean: (2, [load("ridges-0a")]), own: (7, [load("ridges-2a")])}
  hits, failed = screen(versions, [(uuid4(), 8, load("ridges-0a")), (lookalike, 7, load("ridges-2a"))], BAR)
  assert failed == set()
  assert set(hits) == {flagged}  # `own` is employee 7's, like the lookalike, so it isn't screened against it
  assert hits[flagged][:2] == (lookalike, 7)
  assert hits[flagged][2] >= BAR


class Counted:
  """A Matcher that tracks how many are built and how many are alive at once."""

  built = alive = peak = 0

  def __init__(self, template: Template) -> None:
    self.inner = Matcher(template)
    Counted.built += 1
    Counted.alive += 1
    Counted.peak = max(Counted.peak, Counted.alive)

  def __del__(self) -> None:
    Counted.alive -= 1

  def match(self, candidate: Template) -> float:
    return self.inner.match(candidate)


def test_screen_builds_one_matcher_per_scan_and_holds_one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(afis_refine, "Matcher", Counted)
  Counted.built = Counted.alive = Counted.peak = 0
  versions = {uuid4(): (employee, [load("ridges-0a"), load("ridges-0b")]) for employee in (1, 1, 2)}
  others = [(uuid4(), employee, load(name)) for employee, name in ((3, "ridges-1a"), (1, "ridges-2a"), (2, "ridges-1a"))]
  screen(versions, others, BAR)
  assert Counted.built == len(others)
  assert Counted.peak == 1


class Boom(BaseException):
  """Stands in for pyo3's PanicException, a BaseException."""


def test_screen_fails_only_the_versions_a_failure_touches(monkeypatch: pytest.MonkeyPatch) -> None:
  """A failed match fails that version; a Matcher that can't be built fails every version it should have screened."""
  bad_scan, bad_candidate = load("ridges-2a").to_bytes(), load("ridges-1a").to_bytes()

  class Flaky:
    def __init__(self, template: Template) -> None:
      if template.to_bytes() == bad_scan:
        raise Boom
      self.inner = Matcher(template)

    def match(self, candidate: Template) -> float:
      if candidate.to_bytes() == bad_candidate:
        raise Boom
      return self.inner.match(candidate)

  monkeypatch.setattr(afis_refine, "Matcher", Flaky)
  match_fails, build_fails, own = uuid4(), uuid4(), uuid4()
  versions = {
    match_fails: (1, [load("ridges-0a"), load("ridges-1a")]),
    build_fails: (2, [load("ridges-0a")]),
    own: (3, [load("ridges-0a")]),  # the bad scan is its own employee's, so it isn't screened against it
  }
  others = [(uuid4(), 4, load("ridges-0b")), (uuid4(), 3, load("ridges-2a"))]
  hits, failed = screen(versions, others, 1000)
  assert failed == {match_fails, build_fails}
  assert hits == {}


def test_both_ways_takes_the_higher_direction(monkeypatch: pytest.MonkeyPatch) -> None:
  """A stub scores by direction, so a one-way both_ways fails; each other's Matcher is built once, the probes' held."""
  probes, others = [load("ridges-0a"), load("ridges-2a")], [load("ridges-0b"), load("ridges-1a")]
  rank = {t.to_bytes(): r for t, r in zip((*probes, *others), (5, 1, 2, 7), strict=True)}
  built: list[bytes] = []

  class Directional:
    def __init__(self, template: Template) -> None:
      self.probe = template.to_bytes()
      built.append(self.probe)

    def match(self, candidate: Template) -> float:
      return rank[self.probe] * 10.0 + rank[candidate.to_bytes()]

  monkeypatch.setattr(afis_refine, "Matcher", Directional)
  matrix = both_ways(probes, others)
  assert matrix == [[52.0, 75.0], [21.0, 71.0]]  # the probe direction wins at [0][0], the other direction elsewhere
  assert len(built) == len(probes) + len(others)


def matrix_of(pairs: dict[tuple[int, int], float], size: int) -> list[list[float]]:
  matrix = [[0.0] * size for _ in range(size)]
  for (i, j), score in pairs.items():
    matrix[i][j] = matrix[j][i] = score
  return matrix


def test_choose_keeps_an_agreeing_pick() -> None:
  matrix = matrix_of({(i, j): 20.0 for i in range(5) for j in range(i + 1, 5)}, 6)
  assert choose(matrix, 5, BARS) == ([0, 1, 2, 3, 4], 0)


def test_choose_drops_the_least_agreeing() -> None:
  # Row 4 is picked on its sum (9 against each of 0..3) but agrees with none of them at the bar; row 5, agreeing with row 0, replaces it.
  strong = {(i, j): 20.0 for i in range(4) for j in range(i + 1, 4)}
  strong[0, 5] = 20.0
  weak = {(i, 4): 9.0 for i in range(4)}
  assert choose(matrix_of({**strong, **weak}, 6), 5, BARS) == ([0, 1, 2, 3, 5], 1)


def test_choose_tie_goes_to_the_earlier_row() -> None:
  # Rows 0 and 1 are picked together and disagree identically; row 0 goes, so 5 (which agrees with 0) never enters.
  pairs = {(i, j): 20.0 for i in range(2, 5) for j in range(i + 1, 5)}
  pairs.update({(i, j): 5.0 for i in (0, 1) for j in (2, 3, 4)})
  pairs.update({(0, 1): 5.0, (0, 5): 12.0, (1, 6): 12.0})
  assert choose(matrix_of(pairs, 7), 5, BARS) == ([2, 3, 4, 1, 6], 1)


def test_choose_too_few_after_drops() -> None:
  chosen, dropped = choose(matrix_of({(i, j): 20.0 for i in range(4) for j in range(i + 1, 4)}, 5), 5, BARS)
  assert chosen is None
  assert dropped == 1
