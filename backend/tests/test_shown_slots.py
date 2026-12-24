"""見せた候補の先を探す順（app/services/shown_slots.py）。空きの並びを変えながら、決めごとが崩れないことを確かめる。

決めごと（正解 F12・Q20・Q39）：
- 見せた開始をくり返さない
- 「もっと遅い」には最後に見せた候補より遅い枠、「もっと早い」には早い枠（端まで見せ終わって戻るときだけ別）
- 「◯時より遅いお時間は空きがございません」と言うなら、その先に空きは本当に無い
"""
import random
from datetime import date

import pytest

from app.services import shown_slots

DAY = date(2026, 12, 25)
OPEN, CLOSE = 9 * 60, 21 * 60


def _finder(free: set[int], minutes: int):
    """slot_scorer.build_same_day_candidates と同じ選び方（空の範囲を渡すと1日全部を見る所まで同じ）。"""

    async def find(first, end, begin, shown, gap):
        first, end = max(first, OPEN), min(end, CLOSE)
        if first >= end:
            first, end = OPEN, CLOSE
        begin = min(max(begin, first), end)
        starts = [
            start
            for start in range(first, end - minutes + 1, 5)
            if start in free and not any(abs(start - seen) < gap for seen in shown)
        ]
        chosen: list[int] = []
        for start in [s for s in starts if s >= begin] + [s for s in starts if s < begin][::-1]:
            if len(chosen) < 3 and all(abs(start - taken) >= minutes for taken in chosen):
                chosen.append(start)
        return [{"date": DAY.isoformat(), "start": f"{s // 60:02d}:{s % 60:02d}"} for s in sorted(chosen)]

    return find


def _shown(starts, *, minutes=60, origin=None, window=(None, None)):
    return shown_slots.ShownSlots("new", DAY, minutes, None, list(starts), list(starts), origin=origin, window=window)


def _hours(*hours):
    return [hour * 60 for hour in hours]


async def _next(free, shown, direction):
    step = await shown_slots.next_slots(_finder(free, shown.minutes), shown, direction)
    return step, [shown_slots.start_minutes(c) for c in step.candidates]


ALL_DAY = set(range(OPEN, CLOSE - 60 + 1, 5))


@pytest.mark.asyncio
async def test_goes_on_from_the_last_ones_and_ends_with_the_latest_time():
    shown = _shown(_hours(9, 10, 11))
    rounds = []
    while True:
        step, starts = await _next(ALL_DAY, shown, "later")
        if not starts:
            break
        rounds.append(starts)
        shown = shown.with_shown(step.candidates, "x")
    assert rounds == [_hours(12, 13, 14), _hours(15, 16, 17), _hours(18, 19, 20)]
    assert step.edge == 20 * 60


@pytest.mark.asyncio
async def test_the_last_step_is_the_latest_time_when_a_full_step_does_not_fit():
    step, starts = await _next(ALL_DAY, _shown(_hours(17, 18, 19) + [19 * 60 + 5]), "later")
    assert starts == _hours(20)


@pytest.mark.asyncio
async def test_after_the_earliest_time_the_ones_before_the_booking_come_next():
    """18:00 の予約の「もっと早い時間」。9時から見せ終わったら、まだ見せていない今の予約より早い枠へ戻る。"""
    shown = _shown(_hours(9, 10, 11), origin=18 * 60)
    step, starts = await _next(ALL_DAY, shown, "earlier")
    assert starts == _hours(12, 13, 14) and step.turned_back and step.edge == 9 * 60
    step, starts = await _next(ALL_DAY, shown.with_shown(step.candidates, "x"), "earlier")
    assert starts == _hours(15, 16, 17) and step.turned_back


@pytest.mark.asyncio
async def test_the_first_time_around_is_measured_from_the_booking():
    """13:00 の予約の変更で 15〜17時を見せたあとの「もっと早い時間」は、今の予約より早い枠（F12）。"""
    _step, starts = await _next(ALL_DAY, _shown(_hours(15, 16, 17), origin=13 * 60), "earlier")
    assert starts == _hours(10, 11, 12)


@pytest.mark.asyncio
async def test_stays_inside_the_hours_that_were_asked():
    shown = _shown(_hours(14, 15), window=(14 * 60, 17 * 60))
    step, starts = await _next(ALL_DAY, shown, "later")
    assert starts == _hours(16)
    step, starts = await _next(ALL_DAY, shown.with_shown(step.candidates, "x"), "later")
    assert starts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(60))
async def test_never_repeats_and_never_says_there_is_nothing_while_there_is(seed):
    rng = random.Random(seed)
    minutes = rng.choice([20, 40, 60, 90])
    grid = range(OPEN, CLOSE - minutes + 1, 5)
    free = {start for start in grid if rng.random() < rng.choice([0.05, 0.4, 0.95])}
    origin = rng.choice([None, rng.choice(list(grid))])
    first = sorted(rng.sample(sorted(free), min(3, len(free)))) if free else []
    if not first:
        return
    shown = _shown(first, minutes=minutes, origin=origin)
    for _ in range(25):
        direction = rng.choice(["earlier", "later"])
        later = direction == "later"
        step, starts = await _next(free, shown, direction)
        last = max(shown.last) if later else min(shown.last)
        assert len(starts) <= 3 and not set(starts) & set(shown.starts)
        if starts and step.turned_back:
            assert all((s > origin) if later else (s < origin) for s in starts)
        elif starts:
            assert all((s > last) if later else (s < last) for s in starts)
        if step.turned_back or not starts:
            assert not [s for s in free if ((s > step.edge) if later else (s < step.edge))]
        if starts:
            shown = shown.with_shown(step.candidates, "x")
