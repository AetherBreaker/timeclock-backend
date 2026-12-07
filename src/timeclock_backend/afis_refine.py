"""SourceAFIS print refinement, database-free core: week pooling, agreement, the greedy pick and the screening check."""

# Standard library imports
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Final

# Third party imports
from timeclock_afis import Matcher, Template

if TYPE_CHECKING:
  # Standard library imports
  from collections.abc import Iterable, Mapping, Sequence
  from uuid import UUID
  from zoneinfo import ZoneInfo

LOGGER: Final = logging.getLogger(__name__)
SCAN_DPI: Final = 512.0
WEEK_CAP: Final = 6


@dataclass(frozen=True, slots=True)
class Candidate:
  """One confirmed scan of a person's finger, as a template."""

  scan_id: UUID
  at: datetime
  template: Template


def week_pool(scans: Sequence[Candidate], tz: ZoneInfo) -> list[Candidate]:
  """Per local Monday-start week, every k-th scan (k = n // WEEK_CAP, at least 1) up to WEEK_CAP, so one busy week can't dominate."""
  weeks: defaultdict[date, list[Candidate]] = defaultdict(list)
  for scan in sorted(scans, key=lambda c: c.at):
    local = scan.at.astimezone(tz).date()
    weeks[local - timedelta(days=local.weekday())].append(scan)
  pooled = [c for week in weeks.values() for c in week[:: max(1, len(week) // WEEK_CAP)][:WEEK_CAP]]
  return sorted(pooled, key=lambda c: c.at)


def agreement(templates: Sequence[Template]) -> list[list[float]]:
  """Pairwise agreement, the better of the two directions (matching is not exactly symmetric); the diagonal is 0."""
  matchers = [Matcher(t) for t in templates]
  size = len(templates)
  matrix = [[0.0] * size for _ in range(size)]
  for i in range(size):
    for j in range(i + 1, size):
      matrix[i][j] = matrix[j][i] = max(matchers[i].match(templates[j]), matchers[j].match(templates[i]))
  return matrix


def pick(agreement: Sequence[Sequence[float]], count: int) -> list[int] | None:
  """The replay's greedy rule, in pick order.

  First the row with the highest sum over all others, then repeatedly the unchosen row with the highest sum over the chosen.
  Ties go to the lowest index; None when there are fewer than `count`.
  """
  size = len(agreement)
  if size < count:
    return None
  if size == count:
    return list(range(size))
  chosen = [max(range(size), key=lambda i: (sum(agreement[i]), -i))]
  while len(chosen) < count:
    rest = (i for i in range(size) if i not in chosen)
    chosen.append(max(rest, key=lambda i: (sum(agreement[i][c] for c in chosen), -i)))
  return chosen


def screen(
  versions: Mapping[UUID, tuple[int, Sequence[Template]]], scans: Iterable[tuple[UUID, int, Template]], bar: float
) -> tuple[dict[UUID, tuple[UUID, int, float]], set[UUID]]:
  """Per version (keyed by fingerprint, with its employee), the highest-scoring other employee's scan at or above `bar`.

  Returns the hits, as (scan_id, employee_id, score) with the score the best over the version's templates, and the versions
  whose screening failed: those go unscreened, so they mustn't be written whatever their hits. The scan is the probe.
  One Matcher at a time, built once per scan: its size grows with the square of its minutiae, so holding every scan's costs
  gigabytes, and building them per version multiplies the builds by the fingers.
  """
  hits: dict[UUID, tuple[UUID, int, float]] = {}
  failed: set[UUID] = set()
  for scan_id, employee_id, template in scans:
    # Caught as BaseException (pyo3's PanicException is one), so one bad scan or version can't fail the whole run.
    try:
      matcher = Matcher(template)
    except KeyboardInterrupt, SystemExit:
      raise
    except BaseException:
      LOGGER.exception("scan %s can't make a SourceAFIS Matcher; the versions it screens fail", scan_id)
      failed.update(key for key, (owner, _) in versions.items() if owner != employee_id)
      continue
    for key, (owner, version) in versions.items():
      if owner == employee_id or key in failed:
        continue
      try:
        score = max(matcher.match(t) for t in version)
      except KeyboardInterrupt, SystemExit:
        raise
      except BaseException:
        LOGGER.exception("screening fingerprint %s's version against scan %s failed", key, scan_id)
        failed.add(key)
        continue
      if score >= bar and (key not in hits or score > hits[key][2]):
        hits[key] = (scan_id, employee_id, score)
    del matcher
  return hits, failed
