import random

from backend.services import intervals


def test_merge_sorts_joins_touching_and_drops_empty():
    assert intervals.merge([(5, 8), (1, 3), (3, 4), (7, 10), (12, 12)]) == [(1, 4), (5, 10)]


def test_subtract_multiple_cuts():
    base = [(0, 100), (200, 300)]
    cuts = [(10, 20), (15, 30), (90, 210), (250, 260), (400, 500)]
    assert intervals.subtract(base, cuts) == [(0, 10), (30, 90), (210, 250), (260, 300)]


def test_subtract_cut_covers_everything():
    assert intervals.subtract([(10, 20)], [(0, 30)]) == []


def test_shrink_and_clip():
    assert intervals.shrink([(0, 60), (100, 110)], 15, 10) == [(15, 50)]
    assert intervals.clip([(0, 60), (100, 200)], 30, 150) == [(30, 60), (100, 150)]


def test_subtract_matches_set_difference_on_random_inputs():
    rng = random.Random(7)
    for _ in range(300):
        base = [(a, a + rng.randint(1, 20)) for a in (rng.randint(0, 80) for _ in range(rng.randint(0, 5)))]
        cuts = [(a, a + rng.randint(1, 20)) for a in (rng.randint(0, 80) for _ in range(rng.randint(0, 5)))]
        expect = {m for s, e in base for m in range(s, e)} - {m for s, e in cuts for m in range(s, e)}
        got = intervals.subtract(base, cuts)
        assert {m for s, e in got for m in range(s, e)} == expect
        assert got == intervals.merge(got)  # sorted, non-overlapping, non-touching
