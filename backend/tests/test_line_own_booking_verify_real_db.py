"""LINE自動予約：ご自身の別の予約との重なり（CD58）を伝えたあとの、まぎらわしい返事と隣の経路の点検。本物の PostgreSQL で固定する。

決めごと：
- CD58・D9：ご自身の予約が塞いでいる時間を「埋まっている」と言わない。その時間を「空いている」とも言わない。二重の予約は作らない。
- Q20（オーナー 2026-12-16）：新しい予約の途中でも、すでにある予約を指す言葉（その日時・「今の予約」）があれば、すでにある予約の話。
  Q41（オーナー 2026-12-19）：指す言葉が無く、日時・分数・担当がついた「変更」は、新しい予約の言い直し。
- G5・G1 と 03 の A41（新しい予約の途中の取消）：すでにある予約を指していれば、その予約の取消の確認。指していなければ手続きを
  やめるだけで、予約は消えない（残っていることの伝え方は別のテストで固定する）。
- 原則：「はい」の前に、予約は増えない・消えない・動かない。返事は必ずある。

「いま」は 2026-12-22(火) 10:15 に固定する。AI の読み取りは「正しく読めた」ときの値に固定する（Gemini は呼ばない）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest

from app.api import line
from app.services.line_facts import collect_question_facts
from app.services.slot_scorer import build_day_availability_summary
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve
from tests.test_line_change_cancel_real_db import _buttons, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_non_text_events_real_db import ROUTES, _all, _event, _receive
from tests.test_line_same_day_lead_real_db import _now, _press_at, _received_at, _say_at, _set_state_at, _state
from tests.test_line_shorten_real_db import TODAY, TOMORROW, _block, _new
from tests.test_line_today_options_real_db import _ask, _candidates, _ready, _usual

_DAY = TOMORROW.isoformat()
_NEXT_DAY = (TOMORROW + timedelta(days=1)).isoformat()
_CHANGE = {"intent": "change", "has_reservation_intent": True}
_NEW = {"intent": "new", "has_reservation_intent": True}
_ASKS = {"intent": "question"}
# ご自身の予約と重なるだけのときに使ってはいけない言い方（正解 D9・CD25・CD29・CD58）
_SAYS_TAKEN = ("満席", "いっぱい", "埋まって", "埋まり", "空きがなくなり", "空いておりません")
_CHANGING = {"autopilot_change_datetime", "autopilot_change_confirm", "autopilot_change_select"}


@asynccontextmanager
async def _fixed(moment):
    with _received_at(moment):
        yield


def _labels(sent: list[dict]) -> list[str]:
    return [item.get("label") for item in _buttons(sent)]


def _spans(rows) -> list[tuple[int, str, str]]:
    """これから先の、生きている予約（番号・開始・終了）。いつもの内容を作るための前回の来院は数えない。"""
    return sorted(
        (r.id, f"{r.start_time.astimezone(JST):%m/%d %H:%M}", f"{r.end_time.astimezone(JST):%m/%d %H:%M}")
        for r in rows
        if r.start_time.astimezone(JST).date() >= TODAY
        and r.status in {"CONFIRMED", "HOLD", "PENDING", "CHANGE_REQUESTED", "CANCEL_REQUESTED"}
    )


def _overlaps(spans: list[tuple[int, str, str]]) -> list:
    return [(a, b) for i, a in enumerate(spans) for b in spans[i + 1:] if a[1] < b[2] and b[1] < a[2]]


def _on_own_time(candidates: list[dict], spans: list[tuple[int, str, str]], moving: int | None) -> list:
    return [
        c
        for c in candidates
        for number, start, end in spans
        if number != moving
        and f"{c['date'][5:7]}/{c['date'][8:10]} {c['start']}" < end
        and f"{c['date'][5:7]}/{c['date'][8:10]} {c['end']}" > start
    ]


async def _told_of_the_overlap(sessions, ids, *, own=(("ueda", "15:00", 60),), own_day=TOMORROW):
    """上田の明日 15:00〜16:00 に予約がある人が「明日の15時から60分」と言い、重なると伝えられたところ。"""
    uid, patient_id, menus = await _ready(sessions, ids)
    numbers = [
        await _reserve(sessions, patient_id, ids[who], own_day, start, minutes, menus["muscle"])
        for who, start, minutes in own
    ]
    # 日時だけの文は、予約がある人には新しい予約か変更かを先に聞く（正解 Q19・Q21）。ここは新しい予約の話なので「予約」と言う
    sent = await _ask(
        sessions, uid, _now(10, 15), "明日の15時から60分で予約をお願いします", _usual("15:00", date=_DAY)
    )
    return uid, patient_id, numbers, sent


# ─── 1. 重なりを伝えた直後の、すでにある予約を指す言い方（Q20）───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, parse, moved_to",
    [
        ("今の予約を16時に変更したいです", {**_CHANGE, "time": "16:00"}, "12/23 16:00"),
        ("今のご予約を16時に変更したいです", {**_CHANGE, "time": "16:00"}, "12/23 16:00"),
        ("すでにある予約を18時に変更してください", {**_CHANGE, "time": "18:00"}, "12/23 18:00"),
        ("今のご予約を30分遅らせたいです", _CHANGE, "12/23 15:30"),
        ("今の予約の担当を時田先生に変更したい", {**_CHANGE, "practitioner": "時田"}, "12/23 15:00"),
        ("今の予約を明後日の15時に変更できますか？", {**_CHANGE, "date": _NEXT_DAY, "time": "15:00"}, "12/24 15:00"),
    ],
)
async def test_a_change_that_points_at_the_existing_reservation_moves_that_reservation(said, parse, moved_to):
    """院が「今のご予約の変更をご希望でしたら」と伝えた直後に、その予約を指して変更を頼まれた。
    新しい予約の確認を出すと、「はい」で2件目ができ、元の予約も残る（Q20・X1）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, [number], _ = await _told_of_the_overlap(sessions, ids)
        sent, _calls = await _say_at(sessions, uid, _now(10, 16), said, parse)
        state = await _state(sessions, uid)
        before = _spans(await _reservations(sessions, patient_id))
        assert "はい" in _labels(sent), _text(sent)
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        after = _spans(await _reservations(sessions, patient_id))

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert [n for n, *_ in before] == [number] and before[0][1] == "12/23 15:00", "はい の前に動かさない"
    assert [(n, start) for n, start, _ in after] == [(number, moved_to)], "動くのは今の予約で、2件目はできない"


@pytest.mark.asyncio
async def test_a_change_pointing_at_the_existing_reservation_asks_which_one_when_there_are_two():
    """今の予約が2件あるときは、どれのことかを本人に選ばせる（X1・Q20）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, numbers, _ = await _told_of_the_overlap(
            sessions, ids, own=(("ueda", "15:00", 60), ("ueda", "18:00", 60))
        )
        sent, _calls = await _say_at(
            sessions, uid, _now(10, 16), "今の予約を16時に変更したいです", {**_CHANGE, "time": "16:00"}
        )
        state = await _state(sessions, uid)
        after = _spans(await _reservations(sessions, patient_id))

    assert state["mode"] == "autopilot_change_select", _text(sent)
    assert [n for n, *_ in after] == numbers


@pytest.mark.asyncio
async def test_a_change_with_a_time_that_does_not_point_at_a_reservation_restates_the_new_booking():
    """指す言葉が無い「16時に変更して」は、新しい予約の言い直しのまま（Q41）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, [number], _ = await _told_of_the_overlap(sessions, ids)
        sent, _calls = await _say_at(
            sessions, uid, _now(10, 16), "やっぱり16時に変更してください", {**_CHANGE, "time": "16:00"}
        )
        state = await _state(sessions, uid)

    assert state["mode"] in {"autopilot_slot_confirm", "autopilot_booking_confirm"}, _text(sent)
    assert "16:00〜17:00" in _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    [
        "今のご予約はそのままで、新しいほうを16時に変更してください",
        "今ある予約は残して、16時に変更でお願いします",
        "今の予約は動かさないで、16時に変更してください",
        "今の予約とは別に、16時に変更で取りたいです",
    ],
)
async def test_keeping_the_existing_reservation_is_not_a_request_to_move_it(said):
    """「今の予約はそのままで」は、すでにある予約を動かす話ではない。新しい予約の言い直しとして受ける（Q41）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, [number], _ = await _told_of_the_overlap(sessions, ids)
        sent, _calls = await _say_at(sessions, uid, _now(10, 16), said, {**_CHANGE, "time": "16:00"})
        state = await _state(sessions, uid)
        assert state["mode"] in {"autopilot_slot_confirm", "autopilot_booking_confirm"}, _text(sent)
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        after = _spans(await _reservations(sessions, patient_id))

    assert [(start, end) for _n, start, end in after] == [
        ("12/23 15:00", "12/23 16:00"), ("12/23 16:00", "12/23 17:00")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("confirming", [True, False], ids=["確認の途中", "候補の途中"])
async def test_the_time_of_the_booking_being_made_is_not_a_reservation_on_another_day(confirming):
    """12/24 の 15:00 に予約がある人が、12/23 の 15:00 を新しく取ろうとしている途中の「15時を16時に変更してください」。
    いま話している 12/23 のことで、12/24 の予約を動かす話ではない（Q41）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        number = await _reserve(
            sessions, patient_id, ids["ueda"], TOMORROW + timedelta(days=1), "15:00", 60, menus["muscle"]
        )
        if not confirming:  # 時田の15時をふさぎ、近い候補を出させる
            await _block(sessions, ids["tokita"], TOMORROW, "15:00", "16:00")
        sent = await _ask(
            sessions, uid, _now(10, 15), "明日の15時から時田先生で60分、予約をお願いします",
            _new("15:00", day=TOMORROW),
        )
        assert ((await _state(sessions, uid))["mode"] == "adjusting") is not confirming, _text(sent)
        sent, _calls = await _say_at(
            sessions, uid, _now(10, 16), "15時を16時に変更してください",
            {**_CHANGE, "time": "16:00", "current_time": "15:00"},
        )
        state = await _state(sessions, uid)
        after = _spans(await _reservations(sessions, patient_id))

    assert state["mode"] in {"autopilot_slot_confirm", "autopilot_booking_confirm"}, _text(sent)
    assert "12/23(水) 16:00〜17:00" in _text(sent), _text(sent)
    assert [n for n, *_ in after] == [number]


@pytest.mark.asyncio
@pytest.mark.parametrize("own_day", [TOMORROW + timedelta(days=1), TOMORROW], ids=["ほかの日の16時に予約", "同じ日の16時に予約"])
async def test_the_time_to_move_to_is_not_read_as_the_reservation_at_that_time(own_day):
    """12/23 の 14:00 の確認の途中の「16時に変更してください」。16時は動かす先で、たまたま16時にある予約を指していない（Q41）。
    同じ日ならご自身の予約と重なるので、そのことを伝える（CD58）。「今のご予約と同じ内容です」とは答えない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], own_day, "16:00", 60, menus["muscle"])
        before = _spans(await _reservations(sessions, patient_id))
        await _ask(
            sessions, uid, _now(10, 15), "明日の14時から時田先生で60分、予約をお願いします", _new("14:00", day=TOMORROW)
        )
        sent, _calls = await _say_at(
            sessions, uid, _now(10, 16), "16時に変更してください", {**_CHANGE, "time": "16:00"}
        )
        state = await _state(sessions, uid)
        assert _spans(await _reservations(sessions, patient_id)) == before

    text = _text(sent)
    if own_day == TOMORROW:
        assert "ご自身のご予約" in text and state["mode"] == "adjusting", text
    else:
        assert "12/23(水) 16:00〜17:00" in text and state["mode"] == "autopilot_booking_confirm", text


@pytest.mark.asyncio
async def test_a_question_about_changing_does_not_drop_the_new_booking():
    """「今の予約の変更はいつまでできますか？」は質問。何も言い直していないので、新しい予約の候補は残す。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _numbers, _ = await _told_of_the_overlap(sessions, ids)
        before = _candidates(await _state(sessions, uid))
        sent, _calls = await _say_at(sessions, uid, _now(10, 16), "今の予約の変更はいつまでできますか？", _ASKS)
        after = _candidates(await _state(sessions, uid))

    assert _text(sent).strip() and before and after == before, _text(sent)


# ─── 2. 重なりを伝えた直後の取消（G5・G1・A41）───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    ["今の予約をキャンセルしてください", "今のご予約はキャンセルで", "15時の予約をキャンセルしてください"],
)
async def test_a_cancellation_that_points_at_the_existing_reservation_asks_to_confirm_it(said):
    async with clinic() as (sessions, ids):
        uid, patient_id, [number], _ = await _told_of_the_overlap(sessions, ids)
        parse = {"intent": "cancel", **({"time": "15:00"} if "15時" in said else {})}
        sent, _calls = await _say_at(sessions, uid, _now(10, 16), said, parse)
        state = await _state(sessions, uid)
        before = _spans(await _reservations(sessions, patient_id))
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        after = _spans(await _reservations(sessions, patient_id))

    assert state["mode"] == "autopilot_cancel_confirm", _text(sent)
    assert [n for n, *_ in before] == [number], "はい の前に取り消さない"
    assert after == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    [
        "その予約をキャンセルして新しく取りたい",
        "キャンセルでお願いします",
        "やっぱりキャンセルで",
        "今の予約はそのままで、こちらはキャンセルでお願いします",
        "今ある予約は残して新しいほうをキャンセル",
    ],
)
async def test_a_cancellation_that_does_not_point_at_the_reservation_only_stops_the_new_booking(said):
    """指していない・残すと言っているときは、手続きをやめるだけ。すでにある予約の取消の確認には進まない（G5・03 の A41）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, [number], _ = await _told_of_the_overlap(sessions, ids)
        sent, _calls = await _say_at(sessions, uid, _now(10, 16), said, {"intent": "cancel"})
        after = _spans(await _reservations(sessions, patient_id))

        state = await _state(sessions, uid)

    assert [n for n, *_ in after] == [number]
    assert "取りやめました" in _text(sent) and state["mode"] not in {"autopilot_cancel_confirm", "autopilot_cancel_select"}


# ─── 3. 変更の動かし先：別の担当を頼まれたとき ───


@pytest.mark.asyncio
async def test_moving_to_another_practitioner_over_own_reservation_does_not_say_the_first_one_is_full():
    """時田の10時を「上田先生で15時に」。15時は上田にご自身の予約がある。候補は上田の枠なので、探していない時田を
    「空きがございませんでした」とは言わない（時田は14時も空いている。D9）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        moving = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "10:00", 60, menus["muscle"])
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        await _set_state_at(
            sessions, uid, _now(10, 14), "autopilot_change_datetime", {"autopilot_change_reservation_id": moving}
        )
        sent, _calls = await _say_at(
            sessions, uid, _now(10, 15), "上田先生で15時に",
            {**_CHANGE, "practitioner": "上田", "date": _DAY, "time": "15:00"},
        )
        found = _candidates(await _state(sessions, uid))

    text = _text(sent)
    assert found and {c["practitioner_id"] for c in found} == {ids["ueda"]}, text
    assert "ご自身のご予約" in text and "空きがございません" not in text, text


# ─── 4. 空きを聞かれたとき・AI に渡すその日の空き ───


@pytest.mark.asyncio
async def test_the_free_time_told_to_a_patient_leaves_out_the_time_of_their_own_reservation():
    """質問への事実と、その日の空きの一覧に、ご自身の予約の時間を「空き」として入れない（CD58）。予約のない人には今までどおり。"""
    async with clinic() as (sessions, ids):
        _uid, patient_id, menus = await _ready(sessions, ids)
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "09:00", 120, menus["muscle"])
        async with sessions() as db, _fixed(_now(10, 15)):
            parsed = {"intent": "question", "date": _DAY}
            own = await collect_question_facts(db, "明日空いてますか？", parsed, patient_id=patient_id)
            other = await collect_question_facts(db, "明日空いてますか？", parsed)
            own_day = await build_day_availability_summary(db, TOMORROW, 60, avoid_patient_id=patient_id)
            other_day = await build_day_availability_summary(db, TOMORROW, 60)

    assert own["available_candidates"] and all(c["start"] >= "11:00" for c in own["available_candidates"]), own
    assert any(c["start"] < "11:00" for c in other["available_candidates"]), other
    first = [p["open_blocks"][0] for p in own_day["practitioners"] if p.get("open_blocks")]
    assert first and all(block >= "11:00" for block in first), own_day
    assert any(p["open_blocks"][0] < "11:00" for p in other_day["practitioners"] if p.get("open_blocks")), other_day


# ─── 5. まぎらわしい言い方：重なりを伝えた直後（新しい予約の途中）───

_AFTER_NEW = [
    ("30分でもだめですか？", {**_ASKS, "duration_minutes": 30}),
    ("30分ならどうですか", {**_NEW, "duration_minutes": 30}),
    ("90分でお願いします", {**_NEW, "duration_minutes": 90}),
    ("もっと早い時間は？", {**_ASKS, "constraints": ["earlier"]}),
    ("もう少し遅い時間がいいです", {**_NEW, "constraints": ["later"]}),
    ("午前中は空いてますか？", _ASKS),
    ("夕方以降でお願いします", _NEW),
    ("その前後なら何時でもいいです", _NEW),
    ("重なっていても大丈夫です", {"intent": "other", "polarity": "affirmative"}),
    ("重なってもいいので15時で取ってください", {**_NEW, "time": "15:00"}),
    ("家族の分なので15時でお願いします", {**_NEW, "time": "15:00"}),
    ("15時の予約は覚えています。その後でお願いします", {**_NEW, "time": "15:00"}),
    ("15時半なら行けます", {**_NEW, "time": "15:30"}),
    ("14時半はどうですか？", {**_ASKS, "time": "14:30"}),
    ("16時ちょうどから入れますか？", {**_ASKS, "time": "16:00"}),
    ("じゃあ16時でお願いします", {**_NEW, "time": "16:00"}),
    ("上田先生でお願いします", {**_NEW, "practitioner": "上田"}),
    ("時田先生の15時は？", {**_ASKS, "practitioner": "時田", "time": "15:00"}),
    ("どなたでもいいので15時で", {**_NEW, "time": "15:00"}),
    ("明後日の同じ時間は？", {**_ASKS, "date": _NEXT_DAY, "time": "15:00"}),
    ("明後日の15時にしてください", {**_NEW, "date": _NEXT_DAY, "time": "15:00"}),
    ("予約はそのままで、別の日にします", _NEW),
    ("いつの予約ですか？", _ASKS),
    ("そんな予約してません", {"intent": "other"}),
    ("え、予約入ってましたっけ", {"intent": "other"}),
    ("予約を変更したい", _CHANGE),
    ("予約変更でお願いします", _CHANGE),
    ("16時に変更してください", {**_CHANGE, "time": "16:00"}),
    ("30分に変更してください", {**_CHANGE, "duration_minutes": 30}),
    ("その予約を1時間ずらしてください", _CHANGE),
    ("今の予約をもっと早くして、新しい予約はやめます", _CHANGE),
    ("はい", {"intent": "other", "polarity": "affirmative"}),
    ("お願いします", {"intent": "other", "polarity": "affirmative"}),
    ("いいえ", {"intent": "other", "polarity": "negative"}),
    ("やめておきます", {"intent": "other", "polarity": "negative"}),
    ("1", {"intent": "other"}),
    ("2番で", {"intent": "other"}),
    ("それで", {"intent": "other"}),
    ("うーん", {"intent": "other"}),
    ("ありがとうございます", {"intent": "other"}),
]


async def _check_one_reply(sessions, uid, patient_id, sent, before, context: str, *, moving: int | None = None):
    """1通ぶんの見張り：返事がある・予約は動かない・事実と違う言い方が無い・案内した枠がご自身の予約と重ならない。
    確認が出ていれば「はい」まで押して、二重の予約ができないこと・言ったとおりに1件だけ動くことを見る。"""
    text = _text(sent)
    state = await _state(sessions, uid)
    now = _spans(await _reservations(sessions, patient_id))
    assert text.strip(), f"{context}：返事が無い"
    assert now == before, f"{context}：「はい」の前に予約が動いた {before} → {now}"
    assert not [word for word in _SAYS_TAKEN if word in text], f"{context}：{text}"
    assert "お電話" not in text, f"{context}：電話に回した：{text}"
    asked_about = moving if state["mode"] in _CHANGING else None
    assert _on_own_time(_candidates(state) or [], now, asked_about) == [], f"{context}：重なる候補 {_candidates(state)}"
    if "はい" not in _labels(sent):
        return
    mode = state["mode"]
    done, _calls = await _press_at(sessions, uid, _now(10, 30), sent, "はい")
    after = _spans(await _reservations(sessions, patient_id))
    expected = {"autopilot_change_confirm": 0, "autopilot_cancel_confirm": -1}.get(mode, 1)
    assert len(after) - len(before) == expected, f"{context}：{mode} の「はい」で {before} → {after}：{_text(done)}"
    assert _overlaps(after) == [], f"{context}：二重の予約 {after}"


@pytest.mark.asyncio
@pytest.mark.parametrize("said, parse", _AFTER_NEW, ids=[said for said, _ in _AFTER_NEW])
async def test_what_a_patient_may_say_after_being_told_of_the_overlap(said, parse):
    async with clinic() as (sessions, ids):
        uid, patient_id, [number], _ = await _told_of_the_overlap(sessions, ids)
        before = _spans(await _reservations(sessions, patient_id))
        sent, _calls = await _say_at(sessions, uid, _now(10, 16), said, parse)
        await _check_one_reply(sessions, uid, patient_id, sent, before, said, moving=number)


# ─── 6. まぎらわしい言い方：変更の動かし先が別のご自身の予約と重なった直後 ───

_AFTER_MOVE = [
    ("30分でもだめですか？", {**_ASKS, "duration_minutes": 30}),
    ("もう一つの予約のほうを動かしたいです", _CHANGE),
    ("15時の予約のほうを17時に変えてください", {**_CHANGE, "time": "17:00", "current_time": "15:00"}),
    ("重なっていても大丈夫です", {"intent": "other", "polarity": "affirmative"}),
    ("じゃあ16時で", {**_CHANGE, "time": "16:00"}),
    ("14時でお願いします", {**_NEW, "time": "14:00"}),
    ("15時半は？", {**_ASKS, "time": "15:30"}),
    ("やっぱり15時で", {**_CHANGE, "time": "15:00"}),
    ("時田先生で15時に", {**_CHANGE, "practitioner": "時田", "time": "15:00"}),
    ("明後日の15時に", {**_CHANGE, "date": _NEXT_DAY, "time": "15:00"}),
    ("やっぱりこのままでいいです", {"intent": "other", "polarity": "negative"}),
    ("1", {"intent": "other"}),
    ("2番でお願いします", {"intent": "other"}),
    ("はい", {"intent": "other", "polarity": "affirmative"}),
    ("もう少し遅くして", {**_CHANGE, "constraints": ["later"]}),
    ("120分にして", {**_CHANGE, "duration_minutes": 120}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("said, parse", _AFTER_MOVE, ids=[said for said, _ in _AFTER_MOVE])
async def test_what_a_patient_may_say_after_the_new_time_overlaps_another_reservation(said, parse):
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        moving = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "10:00", 60, menus["muscle"])
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        await _set_state_at(
            sessions, uid, _now(10, 14), "autopilot_change_datetime", {"autopilot_change_reservation_id": moving}
        )
        told, _calls = await _say_at(
            sessions, uid, _now(10, 15), "明日の15時に", {**_CHANGE, "date": _DAY, "time": "15:00"}
        )
        assert "ご自身のご予約" in _text(told), _text(told)
        before = _spans(await _reservations(sessions, patient_id))
        sent, _calls = await _say_at(sessions, uid, _now(10, 16), said, parse)
        await _check_one_reply(sessions, uid, patient_id, sent, before, said, moving=moving)


# ─── 7. 受け口から通す（以前の受け方・受信キューの両方）───


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_both_ways_of_receiving_tell_the_overlap_and_never_double_book(route):
    """受け口（webhook）から、重なる時刻 → 今の予約の変更 → 「はい」 を通す。返事は1通に1つ、予約は1件のまま動く。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        number = await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, "15:00", 60, menus["muscle"])
        await _set_state_at(sessions, uid, _now(10, 14), "idle", {})
        texts = []
        for minute, said, parse in (
            (15, "明日の15時からマッスルセラピー60分、時田先生で予約したいです",
             {**_NEW, "date": _DAY, "time": "15:00", "duration_minutes": 60, "menu_name": "マッスルセラピー",
              "practitioner": "時田"}),
            (17, "今の予約を16時に変更したいです", {**_CHANGE, "time": "16:00"}),
            (19, "はい", {"intent": "other", "polarity": "affirmative"}),
        ):
            moment = _now(10, minute)
            event = {**_event(uid, "text", text=said), "timestamp": int(moment.timestamp() * 1000)}

            async def parsed(*_args, **_kwargs):
                return dict(parse)

            with _received_at(moment), patch("app.api.line.parse_line_message", new=parsed):
                out = await _receive(sessions, [event], route)
            assert len(out) == 1, (said, out)
            texts.append(_text(_all(out)))
        after = _spans(await _reservations(sessions, patient_id))

    assert "ご自身のご予約" in texts[0] and "埋ま" not in texts[0], texts
    assert "現在のご予約は12/23(水) 15:00〜16:00" in texts[1], texts
    assert [(n, start) for n, start, _ in after] == [(number, "12/23 16:00")], (texts, after)
    assert "12/23(水) 16:00〜17:00" in texts[2] and "60分" in texts[2] and "上田" in texts[2], texts


# ─── 8. 「はい」の時点で、隣り合わせ（重ならない）と食い込み ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start, minutes, moves", [("15:00", 60, True), ("17:00", 60, True), ("16:30", 30, False), ("15:30", 45, False)]
)
async def test_yes_to_a_change_next_to_or_over_a_reservation_made_meanwhile(start, minutes, moves):
    """変更の確認のあいだに、院がご自身の別の予約を入れた。隣り合わせなら動かし、重なれば動かさずに伝える。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        moving = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "10:00", 60, menus["muscle"])
        await _set_state_at(
            sessions, uid, _now(10, 14), "autopilot_change_datetime", {"autopilot_change_reservation_id": moving}
        )
        sent, _calls = await _say_at(
            sessions, uid, _now(10, 15), "明日の16時に", {**_CHANGE, "date": _DAY, "time": "16:00"}
        )
        await _reserve(sessions, patient_id, ids["ueda"], TOMORROW, start, minutes, menus["muscle"])
        sent, _calls = await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        after = _spans(await _reservations(sessions, patient_id))

    text = _text(sent)
    assert ("変更しました" in text) is moves and ("ご自身のご予約" in text) is not moves, text
    assert dict((n, s) for n, s, _ in after)[moving] == ("12/23 16:00" if moves else "12/23 10:00")
    assert _overlaps(after) == [], after
