"""LINE自動予約：変更の途中の言い足し・番号での選び直しの点検で見つけた穴。本物の PostgreSQL で固定する。

直す前の穴（2026-12-24 の点検）：
  - 確認の途中の「2番でお願いします」「はい、2番で」を「はい」と読み、選び直した枠ではなく、もとの枠で予約を作っていた・動かしていた
  - 変更の確認の途中で候補のボタンを押し直すと、変更ではなく新しい予約の確認が出ていた（「はい」で予約が二重になる）
  - 「はい、30分後に」「OKです、1時間後で」を「はい」と読み、もとの時刻のまま確定していた

決めごと：
  - A28（P19・P20・P34・P35）：確認の途中の番号は「はい」ではない。前に候補を出していれば、その枠で確認をやり直す。
    候補を出していなければ、同じ確認を出し直す
  - P19・P34 の A19・A47・CD92：確認と違う時刻が入った文は言い直し。言い直した日時で確認し直す
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.reservation import Reservation
from app.services import confirmation, offered_slots
from app.services.spoken_minutes import stated_length
from app.utils.datetime_jst import JST
from tests.test_line_change_cancel_real_db import _at, _buttons, _day, _reservation, _set_state, _state, clinic, tap
from tests.test_line_change_keep_real_db import (
    _asked_day,
    _begin,
    _finish_and_compare,
    _md,
    _other_day,
    _parse,
    _reach,
    _three_offered,
)
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_r5_confirm_real_db import _label, _ready
from tests.test_line_r5_misc_real_db import _candidates, _labels, _stop_all_day
from tests.test_line_shorten_real_db import _stop

_YES_NO = ["はい", "いいえ"]
_AGREES = {"intent": "other", "polarity": "affirmative", "has_reservation_intent": True}
_NO_POLARITY = {"intent": "other", "has_reservation_intent": True}


def _is_confirmation(sent) -> bool:
    return [b.get("label") for b in _buttons(sent)] == _YES_NO


async def _upcoming(sessions) -> list[Reservation]:
    """これからの予約だけ（見本の患者には、過去の来院が1件ある）。"""
    async with sessions() as db:
        found = (await db.execute(select(Reservation).order_by(Reservation.id))).scalars().all()
    return [r for r in found if r.start_time.astimezone(JST) >= _at(_day(), "00:00")]


async def _count(sessions) -> int:
    return len(await _upcoming(sessions))


def _shows(sent, candidate: dict) -> bool:
    return f"{candidate['start']}〜{candidate['end']}" in _text(sent) and candidate["practitioner_name"] in _text(sent)


# ─── 確認の途中で、番号の言葉・候補のボタンで選び直す（A28） ───

_REPICKS = [
    ("2番でお願いします", _NO_POLARITY),
    ("2番でお願いします", _AGREES),
    ("はい、2番で", _AGREES),
    ("やっぱり2番がいいです", _AGREES),
    ("やっぱり②で", {"intent": "change", "has_reservation_intent": True}),
    ("いいえ、2番で", {"intent": "other", "polarity": "negative", "has_reservation_intent": True}),
    ("いえ、二番でお願いします", {"intent": "new", "has_reservation_intent": True}),
    ("2番で", _NO_POLARITY),
]
_NUMBERS_LAST = ["2番でお願いします", "はい、2番で"]


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse", _REPICKS)
async def test_a_number_during_the_change_confirmation_confirms_that_candidate(words, parse):
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        day = _asked_day()
        offered, _ = await say(sessions, uid, f"{_md(day)}に変更したいです", _parse(day))
        candidates = _candidates(await _state(sessions, uid))
        await press(sessions, uid, offered, _labels(offered)[0])
        sent, _ = await say(sessions, uid, words, parse)
        assert _is_confirmation(sent) and _shows(sent, candidates[1]), _text(sent)
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=day, start=candidates[1]["start"], minutes=60,
            who="tokita" if candidates[1]["practitioner_id"] == ids["tokita"] else "ueda", menu="マッスルセラピー",
        )
        assert await _count(sessions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("again", [0, 1])
async def test_a_candidate_button_during_the_change_confirmation_stays_a_change(again):
    """変更の確認の途中で、前に出した候補のボタンが押された（二度押し・別のボタン）：変更の確認のまま。新しい予約の確認にしない（P34 の A28）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        day = _asked_day()
        offered, _ = await say(sessions, uid, f"{_md(day)}に変更したいです", _parse(day))
        candidates = _candidates(await _state(sessions, uid))
        await press(sessions, uid, offered, _labels(offered)[0])
        sent, _ = await press(sessions, uid, offered, _labels(offered)[again])
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=day, start=candidates[again]["start"], minutes=60,
            who="tokita" if candidates[again]["practitioner_id"] == ids["tokita"] else "ueda", menu="マッスルセラピー",
        )
        assert await _count(sessions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse", _REPICKS)
async def test_a_number_after_the_picked_slot_confirms_that_candidate(words, parse):
    """新しい予約で候補を選んだあとの番号：もとの枠で予約を作らず、選び直された枠で確認をやり直す（P19 の A28）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        offered, _ = await say(
            sessions, uid, f"{_md(_asked_day())}の午後にマッスルセラピー60分でお願いします",
            {"intent": "new", "date": _asked_day().isoformat(), "time": "14:00", "duration_minutes": 60,
             "menu_name": "マッスルセラピー"},
        )
        candidates = _candidates(await _state(sessions, uid))
        await press(sessions, uid, offered, _labels(offered)[0])
        sent, _ = await say(sessions, uid, words, parse)
        assert await _count(sessions) == 0, _text(sent)
        assert _is_confirmation(sent) and _shows(sent, candidates[1]), _text(sent)
        await press(sessions, uid, sent, "はい")
        (made,) = await _upcoming(sessions)

    assert (made.start_time.astimezone(JST), made.practitioner_id) == (
        _at(_asked_day(), candidates[1]["start"]), candidates[1]["practitioner_id"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["やっぱり②で", "2番に変更してください"])
async def test_a_number_read_as_a_change_still_picks_the_candidate(words):
    """候補を出しているところの番号を、AI が変更の依頼と読んだ：何を変えるか聞き返さず、その枠の確認へ（P17）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await say(
            sessions, uid, f"{_md(_asked_day())}の午後にマッスルセラピー60分でお願いします",
            {"intent": "new", "date": _asked_day().isoformat(), "time": "14:00", "duration_minutes": 60,
             "menu_name": "マッスルセラピー"},
        )
        candidates = _candidates(await _state(sessions, uid))
        sent, _ = await say(sessions, uid, words, {"intent": "change", "has_reservation_intent": True})

    assert _is_confirmation(sent) and _shows(sent, candidates[1]), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", _NUMBERS_LAST)
async def test_a_number_in_the_final_confirmation_confirms_that_candidate(words):
    """候補を選んだあと別の時刻を言って最終確認まで来た：番号なら、その候補で確認をやり直す（P20 の A28）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        offered, _ = await say(
            sessions, uid, f"{_md(_asked_day())}の午後にマッスルセラピー60分でお願いします",
            {"intent": "new", "date": _asked_day().isoformat(), "time": "14:00", "duration_minutes": 60,
             "menu_name": "マッスルセラピー"},
        )
        candidates = _candidates(await _state(sessions, uid))
        await press(sessions, uid, offered, _labels(offered)[0])
        first, _ = await say(sessions, uid, "やっぱり18時で", {"intent": "new", "time": "18:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(first)
        sent, _ = await say(sessions, uid, words, _AGREES)
        assert await _count(sessions) == 0, _text(sent)
        assert _is_confirmation(sent) and _shows(sent, candidates[1]), _text(sent)
        await press(sessions, uid, sent, "はい")
        (made,) = await _upcoming(sessions)

    assert (made.start_time.astimezone(JST), made.practitioner_id) == (
        _at(_asked_day(), candidates[1]["start"]), candidates[1]["practitioner_id"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["はい、1番でお願いします", "はい、1番で大丈夫です"])
async def test_yes_with_the_number_being_confirmed_is_still_yes(words):
    """確認している枠と同じ番号の「はい」は、今までどおり「はい」（「はい、14時で」と同じ・D13）。"""
    async with clinic() as (sessions, ids):
        uid, own, _menus = await _begin(sessions, ids)
        day = _asked_day()
        offered, _ = await say(sessions, uid, f"{_md(day)}に変更したいです", _parse(day))
        first = _candidates(await _state(sessions, uid))[0]
        await press(sessions, uid, offered, _labels(offered)[0])
        await say(sessions, uid, words, _AGREES)
        moved = await _reservation(sessions, own)

    assert moved.start_time.astimezone(JST) == _at(day, first["start"])


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["2番でお願いします", "はい、2番で", "はい、5番でお願いします"])
async def test_a_number_without_candidates_is_not_yes_to_the_change(words):
    """候補を出していない変更の確認の途中の番号：「はい」と読まず、同じ確認を出し直す（P34 の A28）。"""
    async with clinic() as (sessions, ids):
        uid, own, _menus, _ = await _reach(sessions, ids, "confirm")
        sent, _ = await say(sessions, uid, words, _AGREES)
        state = await _state(sessions, uid)
        untouched = await _reservation(sessions, own)

    assert state["mode"] == "autopilot_change_confirm" and _is_confirmation(sent) and "16:00" in _text(sent), _text(sent)
    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["2番でお願いします", "はい、2番で"])
@pytest.mark.parametrize("first,parse", [
    ("の14時にマッスルセラピー60分でお願いします",
     {"time": "14:00", "duration_minutes": 60, "menu_name": "マッスルセラピー"}),  # 最終確認（P20）
    ("の14時にいつものでお願いします", {"time": "14:00", "menu_hint": "いつもの"}),  # いつもの内容の確認（P11）
])
async def test_a_number_without_candidates_does_not_make_a_booking(words, first, parse):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await say(
            sessions, uid, f"{_md(_asked_day())}{first}",
            {"intent": "new", "date": _asked_day().isoformat(), **parse},
        )
        before = await _state(sessions, uid)
        sent, _ = await say(sessions, uid, words, _AGREES)
        after = await _state(sessions, uid)
        assert await _count(sessions) == 0, _text(sent)

    assert before["mode"].startswith("autopilot_") and after["mode"] == before["mode"], (before["mode"], after["mode"])
    assert _is_confirmation(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "はい、2番で", "2番でお願いします", "はい、1番で", "2番をキャンセルで", "やっぱり2番の予約をキャンセルしたいです", "1番と2番をキャンセルしてください",
])
async def test_a_number_during_the_cancel_confirmation_cancels_nothing(words):
    """取り消しの確認の途中の番号：「はい」と読んで取り消さず、一覧を出して選び直してもらう（P23 の A28・Q04）。"""
    from tests.test_line_booked_replies_real_db import CANCEL, _two, send

    async with clinic() as (sessions, ids):
        uid, (first, _d1), (second, _d2) = await _two(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        await send(sessions, uid, "1番", _NO_POLARITY)
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_confirm"
        await send(sessions, uid, words, _AGREES)
        state = await _state(sessions, uid)
        kept = [await _reservation(sessions, rid) for rid in (first, second)]

    assert [r.status for r in kept] == ["CONFIRMED", "CONFIRMED"]
    assert state["mode"] == "autopilot_cancel_select", state["mode"]
    assert set(state["draft"]["autopilot_cancel_candidate_ids"]) == {first, second}


@pytest.mark.asyncio
async def test_an_old_candidate_of_another_length_is_not_mixed_into_the_change():
    """候補を出したあとで施術時間を言い直し、別の長さの確認になっている：前の長さの候補は選び直しに使わない（D8・D13）。"""
    async with clinic() as (sessions, ids):
        uid, own, _menus = await _begin(sessions, ids)
        candidates = await _three_offered(sessions, uid)
        sent, _ = await say(
            sessions, uid, f"{_md(_asked_day())}の18時に30分でお願いします", _parse(_asked_day(), "18:00", duration_minutes=30)
        )
        state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_change_confirm" and "18:00〜18:30" in _text(sent), _text(sent)
        sent, _ = await say(sessions, uid, "はい、2番で", _AGREES)
        shown = _text(sent)
        untouched = await _reservation(sessions, own)

    assert untouched.start_time.astimezone(JST) == _at(_day(), "13:00"), shown
    assert "18:00〜18:30" in shown and f"{candidates[1]['start']}〜{candidates[1]['end']}" not in shown, shown


# ─── 「はい」「いいえ」が付いた「30分後に」（A19・A47・CD92） ───

_SHIFTS = [
    ("はい、30分後に", _AGREES, 30),
    ("はい、30分後でお願いします", _AGREES, 30),
    ("OKです、1時間後で", _AGREES, 60),
    ("いいえ、30分後で", {"intent": "other", "polarity": "negative", "has_reservation_intent": True}, 30),
    ("すみません、30分後にしてください", _parse(), 30),
    ("了解です。1時間前でお願いします", _AGREES, -60),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse,shift", _SHIFTS)
async def test_yes_with_a_shift_during_the_change_confirmation_is_confirmed_anew(words, parse, shift):
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _reach(sessions, ids, "confirm")
        sent, _ = await say(sessions, uid, words, parse)
        start = (_at(_asked_day(), "16:00") + timedelta(minutes=shift)).strftime("%H:%M")
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=_asked_day(), start=start, minutes=30, who="ueda", menu="保険延長",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse,shift", _SHIFTS)
@pytest.mark.parametrize("first,extra", [
    ("の16時にマッスルセラピー60分でお願いします", {"duration_minutes": 60, "menu_name": "マッスルセラピー"}),
    ("の16時にいつものでお願いします", {"menu_hint": "いつもの"}),
])
async def test_yes_with_a_shift_during_a_new_booking_is_confirmed_anew(words, parse, shift, first, extra):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await say(
            sessions, uid, f"{_md(_asked_day())}{first}",
            {"intent": "new", "date": _asked_day().isoformat(), "time": "16:00", **extra},
        )
        sent, _ = await say(sessions, uid, words, parse)
        assert await _count(sessions) == 0, _text(sent)
    start = (_at(_asked_day(), "16:00") + timedelta(minutes=shift)).strftime("%H:%M")
    assert _is_confirmation(sent) and start in _text(sent) and _label(_asked_day()) in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["はい、1時間前に電話します", "はい、30分後に行けます。16時でお願いします"])
async def test_yes_with_a_report_is_still_yes(words):
    """「30分前に着きます」は連絡で、時刻の言い直しではない。今までどおり「はい」。"""
    async with clinic() as (sessions, ids):
        uid, own, _menus, _ = await _reach(sessions, ids, "confirm")
        sent, _ = await say(sessions, uid, words, _AGREES)
        moved = await _reservation(sessions, own)

    assert moved.start_time.astimezone(JST) == _at(_asked_day(), "16:00"), _text(sent)


# ─── 候補の時刻を言ったとき、同じ文のほかの条件（日付・担当・施術時間）も見る（P30 の A06・A14・A20・D8） ───
# 直す前は時刻だけで候補を選び、「1/12の15時で」に 1/5 15:00、「時田先生で17時に」に上田の 17:00 の確認を出していた


async def _mixed_offered(sessions, ids):
    """担当を言わずに頼み、_asked_day() の 15:00 時田・16:00 上田・17:00 上田 が候補に出ているところ。"""
    uid, own, menus = await _begin(sessions, ids)
    day = _asked_day()
    await _stop(sessions, ids["tokita"], day, "16:00", "19:00", "枠オサエ")
    sent, _ = await say(sessions, uid, f"{_md(day)}の16時に変更してください", _parse(day, "16:00"))
    shown = [(c["start"], c["practitioner_id"]) for c in _candidates(await _state(sessions, uid))]
    assert shown == [("15:00", ids["tokita"]), ("16:00", ids["ueda"]), ("17:00", ids["ueda"])], _text(sent)
    return uid, own, menus, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse,day,start,minutes,who", [
    ("{other}の15時でお願いします", _parse(_other_day(), "15:00"), _other_day(), "15:00", 60, "tokita"),
    ("15時で上田先生がいいです", _parse(None, "15:00", practitioner="上田"), _asked_day(), "15:00", 60, "ueda"),
    ("15時で30分にしてください", _parse(None, "15:00", duration_minutes=30), _asked_day(), "15:00", 30, "tokita"),
    # 候補と同じ条件を添えただけ・時刻だけは、今までどおりその候補
    ("17時で上田先生でお願いします", _parse(None, "17:00", practitioner="上田"), _asked_day(), "17:00", 60, "ueda"),
    ("{asked}の15時で", _parse(_asked_day(), "15:00"), _asked_day(), "15:00", 60, "tokita"),
    ("15時で60分のままお願いします", _parse(None, "15:00", duration_minutes=60), _asked_day(), "15:00", 60, "tokita"),
    ("17時で", _parse(None, "17:00"), _asked_day(), "17:00", 60, "ueda"),
])
async def test_what_is_said_beside_the_offered_time_is_not_dropped(words, parse, day, start, minutes, who):
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _mixed_offered(sessions, ids)
        text = words.format(other=_md(_other_day()), asked=_md(_asked_day()))
        sent, _ = await say(sessions, uid, text, parse)
        assert _is_confirmation(sent), _text(sent)
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=day, start=start, minutes=minutes, who=who, menu="マッスルセラピー",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse", [
    ("時田先生で17時にお願いします", _parse(None, "17:00", practitioner="時田")),
    ("今の先生で17時がいいです", _parse(None, "17:00")),
    ("担当は今のままで17時に", _parse(None, "17:00")),
])
async def test_the_current_practitioner_with_an_offered_time_does_not_pick_another_one(words, parse):
    """17:00 の候補は上田。今の担当（時田）でと言われたら選ばず、時田の空きが無いことと近い枠を伝える（F2・D14・CD48・P30 の A07）。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus, _ = await _mixed_offered(sessions, ids)
        sent, _ = await say(sessions, uid, words, parse)
        candidates = _candidates(await _state(sessions, uid))

    text = _text(sent)
    assert "17:00〜" in text and "時田" in text and "空きがございません" in text, text
    assert candidates and {c["practitioner_id"] for c in candidates} == {ids["tokita"]}, candidates
    # 朝の枠ではなく、言われた 17:00 に近い枠（前は 9・10・11時を出していた）
    assert {"15:00", "19:00"} <= {c["start"] for c in candidates}, candidates


@pytest.mark.asyncio
@pytest.mark.parametrize("words,extra,day,who", [
    ("{other}の14時でお願いします", {"date": _other_day().isoformat()}, _other_day(), "tokita"),
    ("14時で上田先生がいいです", {"practitioner": "上田"}, _asked_day(), "ueda"),
])
async def test_what_is_said_beside_the_offered_time_is_not_dropped_in_a_new_booking(words, extra, day, who):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await say(
            sessions, uid, f"{_md(_asked_day())}の午後にマッスルセラピー60分でお願いします",
            {"intent": "new", "date": _asked_day().isoformat(), "time": "14:00", "duration_minutes": 60,
             "menu_name": "マッスルセラピー"},
        )
        assert "14:00" in {c["start"] for c in _candidates(await _state(sessions, uid))}
        sent, _ = await say(
            sessions, uid, words.format(other=_md(_other_day())), {"intent": "new", "time": "14:00", **extra}
        )
        if not _is_confirmation(sent):
            first = _candidates(await _state(sessions, uid))[0]
            assert (first["date"], first["start"], first["practitioner_id"]) == (day.isoformat(), "14:00", ids[who])
            sent, _ = await press(sessions, uid, sent, _labels(sent)[0])
        await press(sessions, uid, sent, "はい")
        (made,) = await _upcoming(sessions)

    assert (made.start_time.astimezone(JST), made.practitioner_id) == (_at(day, "14:00"), ids[who])


# ─── 「どなたでも」「担当は今のままで」（A71・Q18・CD48・CD57） ───
# 直す前は、担当を頼んでいない人の「どなたでも」に、候補も質問も消して日時を聞き直していた


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["どなたでも大丈夫です", "時田先生でなくても大丈夫です", "先生は誰でもいいです"])
async def test_anyone_while_choosing_shows_the_same_candidates_again(words):
    """担当は今のままと伝え、今の候補を出し直す（P30 の A71）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, offered = await _mixed_offered(sessions, ids)
        before = _candidates(await _state(sessions, uid))
        sent, _ = await say(sessions, uid, words, _parse())
        assert "担当は今のまま" in _text(sent), _text(sent)
        assert _labels(sent) == _labels(offered) and _candidates(await _state(sessions, uid)) == before, _text(sent)
        sent, _ = await press(sessions, uid, sent, _labels(sent)[1])
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=_asked_day(), start="16:00", minutes=60, who="ueda",
            menu="マッスルセラピー",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["担当は今のままでお願いします", "今の先生がいいです"])
async def test_the_current_practitioner_while_choosing_leaves_only_that_practitioner(words):
    """今の担当でと言われた：その担当の近い枠だけにして出し直す（CD48・F2）。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus, _ = await _mixed_offered(sessions, ids)
        sent, _ = await say(sessions, uid, words, _parse())
        candidates = _candidates(await _state(sessions, uid))

    assert "担当は今のまま" in _text(sent), _text(sent)
    assert candidates and {c["practitioner_id"] for c in candidates} == {ids["tokita"]}, _text(sent)
    assert "15:00" in {c["start"] for c in candidates} and "上田" not in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("item,again", [
    ("datetime", "日時"), ("duration", "何分"), ("menu", "メニューをお選び"), ("practitioner", "担当者をお選び"),
    (None, "どのようにご変更"),
])
async def test_anyone_asks_the_same_question_again(item, again):
    """変更の質問の途中の「どなたでも」：担当は今のままと伝え、今の質問を同じボタンで出し直す（P25〜P29 の A71）。"""
    async with clinic() as (sessions, ids):
        uid, own, _menus = await _begin(sessions, ids)
        await _set_state(sessions, uid, "idle", {})
        asked, _ = await say(sessions, uid, "予約を変更したいです", _parse())
        if item:
            asked = await tap(sessions, uid, f"action=change_item&item={item}")
        sent, _ = await say(sessions, uid, "どなたでも大丈夫です", _parse())
        kept = await _reservation(sessions, own)

    assert "担当は今のまま" in _text(sent) and again in _text(sent), _text(sent)
    assert _labels(sent) == _labels(asked), _labels(sent)
    assert kept.practitioner_id == ids["tokita"]


@pytest.mark.asyncio
async def test_anyone_after_the_refusal_asks_the_datetime_again():
    """変更先が取れなかったあと（P31 の A71）：担当は今のままと伝え、日時の聞き直しを出し直す。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus = await _begin(sessions, ids)
        await _stop_all_day(sessions, ids, _asked_day())
        await say(sessions, uid, f"{_md(_asked_day())}の16時で", _parse(_asked_day(), "16:00"))
        sent, _ = await say(sessions, uid, "どなたでも大丈夫です", _parse())

    assert "担当は今のまま" in _text(sent) and "日時を教えて" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_anyone_during_the_change_confirmation_shows_the_same_confirmation():
    """変更の確認中（P34 の A71）：担当は今のままと伝え、同じ確認を出し直す。"""
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        await say(sessions, uid, f"{_md(_asked_day())}の16時に変更してください", _parse(_asked_day(), "16:00"))
        sent, _ = await say(sessions, uid, "どなたでも大丈夫です", _parse())
        assert "担当は今のまま" in _text(sent) and _is_confirmation(sent), _text(sent)
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=_asked_day(), start="16:00", minutes=60, who="tokita",
            menu="マッスルセラピー",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("words,parse", [
    ("どなたでも大丈夫です", _parse()),
    ("はい、どなたでも大丈夫です", _AGREES),
])
async def test_anyone_does_not_undo_a_slot_picked_without_naming_a_practitioner(words, parse):
    """担当を頼まずに上田の枠を選んだ人の「どなたでも」は、指名の取り下げではない。同じ確認を出し直す（P34 の A71）。

    「どなたでも」の付いた「はい」では確定しない（P19・P20 の A71 の禁）。
    """
    async with clinic() as (sessions, ids):
        uid, own, menus, offered = await _mixed_offered(sessions, ids)
        await press(sessions, uid, offered, _labels(offered)[2])
        sent, _ = await say(sessions, uid, words, parse)
        assert "担当は今のまま" not in _text(sent), _text(sent)  # 確認しているのは上田の枠
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=_asked_day(), start="17:00", minutes=60, who="ueda",
            menu="マッスルセラピー",
        )


@pytest.mark.asyncio
async def test_the_current_practitioner_after_picking_another_one_searches_only_that_practitioner():
    """上田の枠の確認中に「担当は今のままで」：今の担当（時田）で調べ直し、上田の枠を並べない（CD48・F2・D14）。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus, offered = await _mixed_offered(sessions, ids)
        await press(sessions, uid, offered, _labels(offered)[2])
        sent, _ = await say(sessions, uid, "担当は今のままでお願いします", _parse())
        candidates = _candidates(await _state(sessions, uid))

    assert "17:00〜は時田の空きがございません" in _text(sent).replace("見本 ", ""), _text(sent)
    assert candidates and {c["practitioner_id"] for c in candidates} == {ids["tokita"]}, candidates


@pytest.mark.asyncio
async def test_releasing_the_nomination_does_not_say_only_the_current_practitioner():
    """今の担当を名指ししたあとの「どなたでも」：ほかの担当の枠も並べるので、「時田で承ります」と言い切らない（CD57・D9）。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus = await _begin(sessions, ids)
        day = _asked_day()
        await _stop(sessions, ids["tokita"], day, "16:00", "19:00", "枠オサエ")
        await say(
            sessions, uid, f"{_md(day)}の16時に時田先生で変更してください", _parse(day, "16:00", practitioner="時田")
        )
        sent, _ = await say(sessions, uid, "どなたでも大丈夫です", _parse())
        candidates = _candidates(await _state(sessions, uid))

    assert ids["ueda"] in {c["practitioner_id"] for c in candidates}, candidates
    assert "担当は今のまま" in _text(sent) and "時田で承ります" not in _text(sent), _text(sent)


# ─── 言い直した施術時間（「30分じゃなくて60分」）は、あとに言ったほう（P30・P31 の A14） ───


@pytest.mark.parametrize("words,minutes", [
    ("30分じゃなくて60分がいいです", 60),
    ("60分じゃなくて30分でお願いします", 30),
    ("60分ではなく30分で", 30),
    ("60分はやめて30分にします", 30),
    ("60分から30分に変更したいです", 30),
    ("30分から60分へ延長してください", 60),
    ("30分だと短いので60分で", 60),
    ("60分だとちょっと長いので、30分にしてください", 30),
    ("1時間じゃなくて90分でお願いします", 90),
    ("30分より60分がいいです", 60),
    # 言い直しではない：今までどおり、はじめに言った長さ
    ("60分でお願いします", 60),
    ("30分がいいです。60分じゃなくて", 30),
    ("60分が無理なら30分でもいいです", 60),
    ("30分から60分くらいでお願いします", 30),
    ("60分じゃなくて大丈夫です", 60),
])
def test_the_length_said_last_in_a_correction_is_the_wish(words, minutes):
    assert stated_length(words, shortest=20, longest=180) == minutes


@pytest.mark.asyncio
@pytest.mark.parametrize("words,minutes", [
    ("60分じゃなくて30分がいいです", 30), ("30分じゃなくて60分がいいです", 60),
])
async def test_a_corrected_length_while_choosing_is_searched_with_the_last_one(words, minutes):
    async with clinic() as (sessions, ids):
        uid, _own, _menus, _ = await _mixed_offered(sessions, ids)
        sent, _ = await say(sessions, uid, words, _parse(None, duration_minutes=minutes))
        said = (await _state(sessions, uid))["draft"].get("autopilot_change_said") or {}

    # 取れなかった日に収めるための30分は fitted_minutes に入る（F13）
    assert (said.get("minutes") or said.get("fitted_minutes")) == minutes, said
    assert minutes == 60 or "（30分）" in _text(sent), _text(sent)


# ─── 「他の先生でも大丈夫です」は「どなたでも」と同じ／「5時で」は候補の17:00 ───


@pytest.mark.parametrize("words,releases", [
    ("他の先生でも大丈夫です", True),
    ("別の先生でもいいです", True),
    ("ほかの担当の方でも構いません", True),
    ("今の先生じゃなくてもいいです", True),
    ("担当は今のままじゃなくて大丈夫です", True),
    ("担当は変わっても大丈夫です", True),
    ("他の先生でも大丈夫ですか？", False),
    ("別の先生がいいです", False),
    ("別の先生でお願いします", False),
    ("担当が変わったら教えてください", False),
    ("今じゃなくてもいいです", False),
    ("別の日でも大丈夫です", False),
    ("担当は今のままでお願いします", False),
])
def test_another_practitioner_being_fine_is_the_same_as_anyone(words, releases):
    assert confirmation.releases_nomination(words, ["時田", "上田"]) is releases
    if releases:
        assert confirmation.read_answer(words, None, practitioner_names=["時田", "上田"]) == confirmation.UNCLEAR


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["他の先生でも大丈夫です", "担当は今のままじゃなくて大丈夫です"])
async def test_another_practitioner_being_fine_does_not_change_the_reservation(words):
    """変更の確認への「他の先生でも大丈夫です」は「はい」ではない。同じ確認を出し直す（P34 の A71）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus = await _begin(sessions, ids)
        await say(sessions, uid, f"{_md(_asked_day())}の16時に変更してください", _parse(_asked_day(), "16:00"))
        sent, _ = await say(sessions, uid, words, _parse())
        assert "担当は今のまま" in _text(sent) and _is_confirmation(sent), _text(sent)
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=_asked_day(), start="16:00", minutes=60, who="tokita",
            menu="マッスルセラピー",
        )


@pytest.mark.asyncio
async def test_what_is_said_about_the_practitioner_is_told_once():
    """出し直す質問が残っていないときの「担当は今のままで」：同じ一言を2回重ねない。"""
    async with clinic() as (sessions, ids):
        uid, _own, _menus = await _begin(sessions, ids)
        sent, _ = await say(sessions, uid, "担当は今のままで", _parse())

    assert _text(sent).count("担当は今のまま") == 1 and "日時" in _text(sent), _text(sent)


def _offer_at(*starts):
    return offered_slots.new_offer([
        {"date": "2027-01-05", "start": start, "end": f"{int(start[:2]) + 1:02d}:{start[3:]}",
         "practitioner_id": 1, "practitioner_name": "時田"}
        for start in starts
    ], duration_minutes=60)


@pytest.mark.parametrize("words,starts,expected", [
    ("5時で", ("15:00", "16:00", "17:00"), 3),
    ("夕方5時でお願いします", ("15:00", "16:00", "17:00"), 3),
    ("夕方の5時半で", ("15:00", "17:30"), 2),
    ("3:30でお願いします", ("15:00", "15:30"), 2),
    ("15時で", ("15:00", "17:00"), 1),
    # 出していない時刻・時刻でないもの・朝の話は、選んだことにしない
    ("5時で", ("15:00", "17:30"), None),
    ("5時間寝たので", ("15:00", "17:00"), None),
    ("朝の8時で", ("18:00", "20:00"), None),
    ("午前8時で", ("18:00", "20:00"), None),
    ("9時で", ("20:00", "21:00"), None),
    ("8時で", ("08:00", "20:00"), 1),
    ("5時以降で", ("15:00", "17:00"), None),
])
def test_an_afternoon_hour_said_on_the_twelve_hour_clock_picks_the_candidate(words, starts, expected):
    assert offered_slots.selected_index_by_time(words, _offer_at(*starts)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["5時で", "夕方5時でお願いします"])
async def test_five_oclock_picks_the_offered_seventeen(words):
    """候補に上田の17:00を出しているときの「5時で」。以前は時田の17:00を調べ直し、同じ候補を何度も出していた（A28・D4）。"""
    async with clinic() as (sessions, ids):
        uid, own, menus, _ = await _mixed_offered(sessions, ids)
        sent, _ = await say(sessions, uid, words, _parse(None, "17:00"))
        await _finish_and_compare(
            sessions, uid, own, menus, ids, sent, day=_asked_day(), start="17:00", minutes=60, who="ueda",
            menu="マッスルセラピー",
        )


# ─── 確定・変更を伝えた直後の「はい」「ありがとうございます」 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["はい", "了解です", "ありがとうございます！よろしくお願いします"])
@pytest.mark.parametrize("done", ["booked", "changed"])
async def test_a_thank_you_right_after_it_is_done_starts_nothing(done, words):
    """P02・P03 の A03・A37：返信しない・新しい予約を始めない。以前は、日時まで言った新しい予約の確定のあとだけ、
    お礼に「ご希望日とご希望のお時間を教えていただけますか？」と返していた。"""
    async with clinic() as (sessions, ids):
        if done == "booked":
            uid, _patient, _menus = await _ready(sessions, ids)
            text, parse = "にマッスルセラピー60分でお願いします", {"duration_minutes": 60, "menu_name": "マッスルセラピー"}
        else:
            uid, _own, _menus = await _begin(sessions, ids)
            text, parse = "に変更してください", {}
        asked = {**_parse(_asked_day(), "14:00", **parse), "intent": "new" if done == "booked" else "change"}
        sent, _ = await say(sessions, uid, f"{_md(_asked_day())}の14時{text}", asked)
        await press(sessions, uid, sent, "はい")
        before = await _count(sessions)
        sent, _ = await say(
            sessions, uid, words,
            {"intent": "other", "polarity": "affirmative", "has_reservation_intent": False, "reply_action": "no_reply"},
        )
        assert not sent and (await _state(sessions, uid))["mode"] == "idle", _text(sent)
        assert await _count(sessions) == before == 1
