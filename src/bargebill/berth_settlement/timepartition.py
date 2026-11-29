"""Interval arithmetic for stoppage deduction and chargeable-time attribution.

The business question is not "how long did the barge stop", but "how much of
the recorded occupancy may be charged to the work crew".  A stoppage only
relieves the crew where the barge was actually held up: the window has to be
evidenced, and it has to fall inside the actual occupancy.  Where a stoppage
overlaps recorded unloading the two claims collide:

* deducting the whole overlap would excuse ordinary unloading time and hide
  the real slow handling the crew is answerable for;
* deducting nothing would hand a genuine stoppage to the crew.

The overlap is therefore charged only up to the slow-unloading excess, i.e.
the amount by which the recorded unloading outran the declared workload
``2 * silt_m3 / unload_rate``.  Normal-pace unloading stays chargeable even
inside a stoppage, while a delay the stoppage can explain is excused once and
only once.  Overlapping stoppage reports are merged so an hour is never
counted twice.
"""
from dataclasses import dataclass
from datetime import datetime

SECONDS_PER_HALF_HOUR = 1800.0


@dataclass(frozen=True, slots=True)
class Interval:
    start: datetime
    end: datetime

    def __post_init__(self):
        if self.end < self.start:
            raise ValueError('inverted_interval')

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


def merge(intervals):
    """Union of half-open intervals; touching windows are joined."""
    ordered = sorted(intervals, key=lambda item: (item.start, item.end))
    merged = []
    for interval in ordered:
        if merged and interval.start <= merged[-1].end:
            merged[-1] = Interval(merged[-1].start, max(merged[-1].end, interval.end))
        else:
            merged.append(interval)
    return merged


def intersection(left: Interval, right: Interval) -> Interval | None:
    start, end = max(left.start, right.start), min(left.end, right.end)
    if end <= start:
        return None
    return Interval(start, end)


def clip(interval: Interval, window: Interval) -> Interval | None:
    return intersection(interval, window)


def subtract(intervals, cutters):
    """Portions of ``intervals`` that fall outside every cutter interval."""
    remaining = []
    cutter_book = merge(cutters)
    for interval in merge(intervals):
        segments = [interval]
        for cutter in cutter_book:
            split = []
            for segment in segments:
                if cutter.end <= segment.start or cutter.start >= segment.end:
                    split.append(segment)
                    continue
                if segment.start < cutter.start:
                    split.append(Interval(segment.start, cutter.start))
                if segment.end > cutter.end:
                    split.append(Interval(cutter.end, segment.end))
            segments = split
        remaining.extend(segments)
    return remaining


def total_seconds(intervals) -> float:
    return sum(interval.seconds for interval in merge(intervals))


def half_hours(seconds) -> float:
    return seconds / SECONDS_PER_HALF_HOUR
