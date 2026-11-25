"""Half-open interval algebra on integers (minutes of a local day, or epoch seconds).

All functions take and return lists of `(start, end)` with `start < end`, sorted and
non-overlapping. Sorting is O(n log n); merge and subtraction are linear after sorting.
"""

from collections.abc import Iterable

Interval = tuple[int, int]


def merge(intervals: Iterable[Interval]) -> list[Interval]:
    """Union of intervals. Touching intervals ([1,3) and [3,5)) are joined."""
    out: list[Interval] = []
    for start, end in sorted(i for i in intervals if i[1] > i[0]):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def subtract(intervals: Iterable[Interval], cuts: Iterable[Interval]) -> list[Interval]:
    """`intervals` minus the union of `cuts`, using a two-pointer sweep."""
    base = merge(intervals)
    remove = merge(cuts)
    out: list[Interval] = []
    j = 0
    for start, end in base:
        cursor = start
        while j < len(remove) and remove[j][1] <= cursor:
            j += 1
        k = j
        while k < len(remove) and remove[k][0] < end:
            cut_start, cut_end = remove[k]
            if cut_start > cursor:
                out.append((cursor, cut_start))
            cursor = max(cursor, cut_end)
            if cursor >= end:
                break
            k += 1
        if cursor < end:
            out.append((cursor, end))
    return out


def shrink(intervals: Iterable[Interval], before: int, after: int) -> list[Interval]:
    """Trim `before` from each start and `after` from each end; drop what disappears.

    Used for buffers: an activity with preparation/travel time needs room on both sides.
    """
    return [(s + before, e - after) for s, e in intervals if e - after > s + before]


def clip(intervals: Iterable[Interval], lo: int, hi: int) -> list[Interval]:
    return [(max(s, lo), min(e, hi)) for s, e in intervals if min(e, hi) > max(s, lo)]


def overlaps(a: Interval, b: Interval) -> bool:
    return a[0] < b[1] and b[0] < a[1]
