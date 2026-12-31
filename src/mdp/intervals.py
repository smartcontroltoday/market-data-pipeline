"""Half-open UTC intervals that record which time ranges were fully downloaded."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import NamedTuple


class Interval(NamedTuple):
    """Every instant t with start <= t < end."""

    start: datetime
    end: datetime


class Coverage:
    """An immutable set of disjoint, sorted, non-touching intervals."""

    def __init__(self, intervals: Iterable[Interval] = ()) -> None:
        merged: list[Interval] = []
        for item in sorted(i for i in intervals if i.start < i.end):
            if merged and item.start <= merged[-1].end:
                merged[-1] = Interval(merged[-1].start, max(merged[-1].end, item.end))
            else:
                merged.append(item)
        self.intervals: tuple[Interval, ...] = tuple(merged)

    def add(self, start: datetime, end: datetime) -> Coverage:
        return Coverage([*self.intervals, Interval(start, end)])

    def missing(self, start: datetime, end: datetime) -> list[Interval]:
        """Return the parts of [start, end) that are not covered, in time order."""
        gaps: list[Interval] = []
        cursor = start
        for item in self.intervals:
            if item.end <= cursor:
                continue
            if item.start >= end:
                break
            if item.start > cursor:
                gaps.append(Interval(cursor, item.start))
            cursor = item.end
        if cursor < end:
            gaps.append(Interval(cursor, end))
        return gaps

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Coverage) and self.intervals == other.intervals

    def __hash__(self) -> int:
        return hash(self.intervals)

    def __repr__(self) -> str:
        return f"Coverage({list(self.intervals)!r})"
