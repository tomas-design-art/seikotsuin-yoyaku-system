"""LINE自動予約：取消の確認への文字の答え・取消と変更の行き来で落ちていた希望・遅刻の連絡の読み違い。

決めごと（docs/line-autopilot/01_正解の一覧.md・03_場面と言い方の正誤表.md）：
  - Q07・CD16・CD02（旅 J65）：取消の確認の最中の「はい」「キャンセルしたい」「行けなくなりました」は［はい］と同じ。
    否定の言葉が混ざる文は取り消さず、同じ確認を出し直す
  - Q07・Q34・Q36（旅 J66）：「大丈夫です」「いいです」「結構です」「了解です」だけの文は はい とも いいえ とも読まない
  - Q01・Q03・Q14：取消の途中で変更・新しい予約の話が来たら乗り換える。1通で言われた内容（日時・担当・分数）は全部反映する
  - Q06：変更の最中の「変更はやめます」は手続きをやめるだけ（予約はそのまま。取消の確認は出さない）
  - I4・Q31・G1：遅刻の言葉があっても、取り消したいと言っていれば取消の確認。予約が無い人の来られる時刻は、新しい予約の希望

取消は元に戻せないので、AI の読み取り（polarity・intent）が外れても、取り消す方へは倒れないことを確かめる。
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from tests.test_line_booked_replies_real_db import (
    CANCEL,
    STILL,
    _count,
    _new_draft,
    _text,
    _two,
    careless_wording,  # noqa: F401  （事実を落とす言い回しの代わり。autouse の fixture）
)
from tests.test_line_change_cancel_real_db import (
    TOKITA,
    UEDA,
    YES,
    _at,
    _book,
    _buttons,
    _day,
    _dispatch,
    _patient,
    _reservation,
    _set_state,
    _state,
    clinic,
    send,
)
from tests.test_line_non_text_events_real_db import _all, _event, _receive

ASKS_CANCEL = "キャンセルしてよろしいですか"
NOT_DONE = "キャンセルはいたしません"
AFFIRMATIVE = {"intent": "other", "polarity": "affirmative"}
NEGATIVE = {"intent": "other", "polarity": "negative"}
CANCEL_YES = {"intent": "cancel", "polarity": "affirmative"}
CANCEL_NO = {"intent": "cancel", "polarity": "negative"}


async def _one(sessions, ids, minutes: int = 60):
    uid, patient_id = await _patient(sessions)
    day = _day(5)
    return uid, await _book(sessions, patient_id, ids["tokita"], day, "10:00", minutes), day


# ─── 取消の確認への文字の答え（Q07・J65・J66） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        # 否定の言葉が混ざる文（J65 とその言い換え）
        ("取り消さなくて大丈夫です", CANCEL_YES),
        ("取り消さなくて大丈夫です", AFFIRMATIVE),
        ("やっぱり取り消さないでください", CANCEL_NO),
        ("キャンセルはやめておきます", CANCEL),
        ("キャンセルしなくて大丈夫です。お願いします", CANCEL_YES),
        ("キャンセルは結構です", CANCEL),
        ("キャンセルなしでお願いします", CANCEL_YES),
        ("キャンセルせずにお願いします", CANCEL_YES),
        ("キャンセルの取り消しをお願いします", CANCEL_YES),
        ("行けないことはないです", CANCEL_YES),
        ("はい、そのままでお願いします", AFFIRMATIVE),
        # 残してほしい・行けるようになった（否定の語は無い）
        ("そのままで大丈夫です", AFFIRMATIVE),
        ("予約はそのままでお願いします", AFFIRMATIVE),
        ("やっぱり行けそうです", AFFIRMATIVE),
        ("行けることになったので、よろしくお願いします", AFFIRMATIVE),
        ("予約どおりでお願いします", AFFIRMATIVE),
        ("間違えてキャンセルしてしまいました", CANCEL_YES),
        ("キャンセルお願いしましたが、やっぱり行くことにします", CANCEL_YES),
        ("行けないと思っていましたが、大丈夫になりました", CANCEL_YES),
        # 「大丈夫です」だけ（J66 とその言い換え）。はい とも いいえ とも読まない
        ("大丈夫です", AFFIRMATIVE),
        ("結構です", NEGATIVE),
        ("いいです", AFFIRMATIVE),
        ("了解です", AFFIRMATIVE),
        ("ありがとうございます、大丈夫です", AFFIRMATIVE),
        # 尋ねている・決めきっていない
        ("キャンセルしたほうがいいですか", CANCEL),
        ("行けないかもしれません", CANCEL),
        ("うーん", AFFIRMATIVE),
        ("はい？", AFFIRMATIVE),
    ],
)
async def test_unclear_words_at_the_cancel_confirmation_keep_the_reservation_and_ask_again(text, parse):
    async with clinic() as (sessions, ids):
        uid, reservation_id, day = await _one(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(sessions, uid, text, parse)
        reservation = await _reservation(sessions, reservation_id)
        state = await _state(sessions, uid)

    assert reservation.status == "CONFIRMED", _text(sent)
    assert ASKS_CANCEL in _text(sent) and f"{day:%Y/%m/%d} 10:00" in _text(sent), _text(sent)
    assert [button["label"] for button in _buttons(sent)] == ["はい", "いいえ"]
    assert state["mode"] == "autopilot_cancel_confirm", state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("はい", YES),
        ("はい、お願いします", YES),
        ("お願いします", YES),
        ("よろしくお願いします", YES),
        ("それで大丈夫です", YES),
        ("OKです", YES),
        ("はい、大丈夫です", YES),
        # 取り消したい・行けない、ともう一度言った（ボタンの［はい］と同じ）。AI の polarity が無くても・否定でも同じ
        ("キャンセルしたいです", CANCEL),
        ("すみません、キャンセルでお願いします", CANCEL),
        ("行けなくなりました", CANCEL),
        ("行けなくなりました", NEGATIVE),
        ("仕事が入って行けなくなりました。申し訳ありません", CANCEL_NO),
        ("取り消してください", CANCEL),
        ("キャンセルで大丈夫です", CANCEL_YES),
        ("予約を取り消してもらえますか", CANCEL),
        ("予約はやめます", CANCEL_NO),
        ("キャンセルしないといけなくなりました", CANCEL),
        # はい のあとに、これからの話が続いている（取り消したうえで、また来る）
        ("はい。また改めて予約したいです", {"intent": "new", "polarity": "affirmative"}),
        ("はい、後日また予約します", AFFIRMATIVE),
    ],
)
async def test_plain_agreement_at_the_cancel_confirmation_cancels_once(text, parse):
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(sessions, uid, text, parse)
        reservation = await _reservation(sessions, reservation_id)
        state = await _state(sessions, uid)

    assert reservation.status == "CANCELLED", _text(sent)
    assert NOT_DONE not in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle"), state


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["いいえ", "いいえ、大丈夫です", "いいえ、キャンセルしません", "やっぱりやめます", "違います"])
async def test_a_clear_no_ends_the_cancel_procedure_and_says_the_booking_remains(text):
    async with clinic() as (sessions, ids):
        uid, reservation_id, day = await _one(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(sessions, uid, text, NEGATIVE)
        reservation = await _reservation(sessions, reservation_id)
        state = await _state(sessions, uid)

    assert reservation.status == "CONFIRMED"
    assert f"{day:%Y/%m/%d} 10:00" in _text(sent) and STILL in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle"), state


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["予約お願いします", "はい、予約お願いします", "はい、新しく予約したいです"])
async def test_a_request_for_a_booking_is_never_read_as_agreeing_to_cancel(text):
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        await send(sessions, uid, text, {"intent": "new", "polarity": "affirmative"})
        reservation = await _reservation(sessions, reservation_id)

    assert reservation.status == "CONFIRMED"


# ─── 取消をやめて変更へ（Q01） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["cancel", "change"])
@pytest.mark.parametrize("text", ["キャンセルじゃなくて変更したいです", "キャンセルはやめて、日にちを変えたいです", "キャンセルしないで日時を変更したい"])
async def test_change_instead_of_cancel_goes_to_the_change_entrance_whatever_the_ai_reads(text, intent):
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(sessions, uid, text, {"intent": intent})
        reservation = await _reservation(sessions, reservation_id)
        state = await _state(sessions, uid)

    assert reservation.status == "CONFIRMED"
    assert NOT_DONE in _text(sent) and ASKS_CANCEL not in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_change_datetime", state
    assert state["draft"]["autopilot_change_reservation_id"] == reservation_id


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["変更じゃなくてキャンセルしたいです", "変更はやめてキャンセルでお願いします"])
async def test_cancel_instead_of_change_stays_in_the_cancel_procedure(text):
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        await send(sessions, uid, "変更したいです", {"intent": "change"})
        sent = await send(sessions, uid, text, CANCEL)
        reservation = await _reservation(sessions, reservation_id)

    assert reservation.status == "CONFIRMED"
    assert ASKS_CANCEL in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("wording", ["の15時のほうがいいです", "の15時の方が都合がいいです"])
async def test_preferring_another_time_during_the_cancel_confirmation_becomes_a_change(wording):
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        new_day = _day(12)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(
            sessions, uid, f"{new_day.month}/{new_day.day}{wording}",
            {"intent": "new", "date": new_day.isoformat(), "time": "15:00"},
        )
        reservation = await _reservation(sessions, reservation_id)
        state = await _state(sessions, uid)

    assert reservation.status == "CONFIRMED" and reservation.start_time == _at(_day_, "10:00")
    assert state["mode"] == "autopilot_change_confirm", (_text(sent), state)
    assert "15:00" in _text(sent), _text(sent)


# ─── 予約を選んでもらうあいだに落ちていた希望（Q14・Q02） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("from_cancel", [False, True])
async def test_the_practitioner_said_with_the_new_time_survives_choosing_the_reservation(from_cancel):
    async with clinic() as (sessions, ids):
        uid, (first, _d1), (second, _d2) = await _two(sessions, ids)
        new_day = _day(12)
        if from_cancel:
            await send(sessions, uid, "キャンセルしたい", CANCEL)
        await send(
            sessions, uid, f"{new_day.month}/{new_day.day}の15時に上田先生で変更したい",
            {"intent": "change", "date": new_day.isoformat(), "time": "15:00", "practitioner": "上田"},
        )
        sent = await send(sessions, uid, "1", {"intent": "other"})
        await send(sessions, uid, "はい", YES)
        moved, other = await _reservation(sessions, first), await _reservation(sessions, second)
        count = await _count(sessions)

    assert UEDA in _text(sent) and "15:00" in _text(sent), _text(sent)
    assert moved.practitioner_id == ids["ueda"] and moved.start_time == _at(new_day, "15:00")
    assert other.start_time == _at(_d2, "11:00") and count == 2


@pytest.mark.asyncio
async def test_the_minutes_said_with_the_new_time_survive_choosing_the_reservation():
    async with clinic() as (sessions, ids):
        uid, (first, _d1), _second = await _two(sessions, ids)
        new_day = _day(12)
        await send(
            sessions, uid, f"{new_day.month}/{new_day.day}の15時に30分で変更したい",
            {"intent": "change", "date": new_day.isoformat(), "time": "15:00", "duration_minutes": 30},
        )
        sent = await send(sessions, uid, "1", {"intent": "other"})
        await send(sessions, uid, "はい", YES)
        moved = await _reservation(sessions, first)

    assert "15:30" in _text(sent), _text(sent)
    assert (moved.start_time, moved.end_time) == (_at(new_day, "15:00"), _at(new_day, "15:30"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse", "shown"),
    [
        ("上田先生に変更したい", {"intent": "change", "practitioner": "上田"}, UEDA),
        # 「予約を」＝変更の言葉がある文（分数だけの文は、先に新しい予約か変更かを聞く。正解 Q21・IN15・A18）
        ("予約を30分に短くしたい", {"intent": "change", "duration_minutes": 30}, "10:30"),
    ],
)
async def test_a_change_without_a_new_time_is_not_asked_again_after_choosing_the_reservation(text, parse, shown):
    async with clinic() as (sessions, ids):
        uid, (first, _d1), _second = await _two(sessions, ids)
        await send(sessions, uid, text, parse)
        sent = await send(sessions, uid, "1", {"intent": "other"})
        state = await _state(sessions, uid)

    assert shown in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_change_confirm", state


# ─── 変更をやめる（Q06） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("text", ["変更はやめます", "変更をキャンセルしたいです", "やっぱり変更はキャンセルで", "変更はしなくて大丈夫です"])
async def test_giving_up_the_change_does_not_open_the_cancel_procedure(text, count):
    async with clinic() as (sessions, ids):
        if count == 1:
            uid, first, _d = await _one(sessions, ids)
        else:
            uid, (first, _d), _second = await _two(sessions, ids)
        await send(sessions, uid, "変更したいです", {"intent": "change"})
        sent = await send(sessions, uid, text, CANCEL)
        reservation = await _reservation(sessions, first)
        state = await _state(sessions, uid)

    assert reservation.status == "CONFIRMED"
    assert STILL in _text(sent) and "キャンセル" not in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle"), state


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [CANCEL, CANCEL_YES, AFFIRMATIVE])
@pytest.mark.parametrize("text", ["やっぱりキャンセルじゃなくてそのままで", "変更しなくて大丈夫です"])
async def test_declining_at_the_change_confirmation_neither_changes_nor_cancels(text, parse):
    """変更の確認の最中：取消・変更を打ち消す文で、変更を実行しない・取消の確認も出さない（Q06）。"""
    async with clinic() as (sessions, ids):
        uid, reservation_id, day = await _one(sessions, ids)
        new_day = _day(12)
        await send(
            sessions, uid, f"{new_day.month}/{new_day.day}の15時に変更したい",
            {"intent": "change", "date": new_day.isoformat(), "time": "15:00"},
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm"
        sent = await send(sessions, uid, text, parse)
        reservation = await _reservation(sessions, reservation_id)
        state = await _state(sessions, uid)

    assert reservation.status == "CONFIRMED" and reservation.start_time == _at(day, "10:00"), _text(sent)
    assert ASKS_CANCEL not in _text(sent), _text(sent)
    assert f"{day:%Y/%m/%d} 10:00" in _text(sent) and STILL in _text(sent), _text(sent)
    assert state["mode"] in (None, "idle"), state


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [CANCEL, CANCEL_YES, AFFIRMATIVE])
@pytest.mark.parametrize("text", ["キャンセルしないで大丈夫です", "キャンセルしないでください"])
async def test_only_refusing_the_cancellation_shows_the_change_confirmation_again(text, parse):
    """変更の確認の最中に、取消だけを打ち消す文。変更をやめるとは言っていないので、同じ変更の確認を出し直す（P34 A57）。"""
    async with clinic() as (sessions, ids):
        uid, reservation_id, day = await _one(sessions, ids)
        new_day = _day(12)
        asked = await send(
            sessions, uid, f"{new_day.month}/{new_day.day}の15時に変更したい",
            {"intent": "change", "date": new_day.isoformat(), "time": "15:00"},
        )
        sent = await send(sessions, uid, text, parse)
        reservation = await _reservation(sessions, reservation_id)
        state = await _state(sessions, uid)

    assert reservation.status == "CONFIRMED" and reservation.start_time == _at(day, "10:00"), _text(sent)
    assert "変更後のご予約をお取りしてよろしいですか" in _text(sent) and "15:00〜16:00" in _text(sent), _text(sent)
    assert ASKS_CANCEL not in _text(sent) and _text(asked).splitlines()[-1] in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_change_confirm", state


@pytest.mark.asyncio
async def test_not_cancel_but_change_during_the_change_keeps_the_change_going():
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        new_day = _day(12)
        await send(sessions, uid, "変更したいです", {"intent": "change"})
        sent = await send(
            sessions, uid, f"キャンセルじゃなくて、{new_day.month}/{new_day.day}の15時に変更したいです",
            {"intent": "cancel", "date": new_day.isoformat(), "time": "15:00"},
        )
        state = await _state(sessions, uid)

    assert ASKS_CANCEL not in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_change_confirm", (_text(sent), state)
    assert state["draft"]["autopilot_change_reservation_id"] == reservation_id


# ─── 遅刻の連絡の読み違い（I4・Q31・G1） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["遅刻しそうなのでキャンセルしたいです", "電車が遅れていて間に合わないのでキャンセルでお願いします"])
async def test_a_cancel_request_with_the_word_late_is_a_cancel_request(text):
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        sent = await send(sessions, uid, text, CANCEL)
        reservation = await _reservation(sessions, reservation_id)

    assert reservation.status == "CONFIRMED"
    assert ASKS_CANCEL in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["行けるのは15時になります", "明日なら15時になります"])
async def test_a_patient_without_reservations_telling_the_possible_time_is_booking(text):
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        sent = await send(sessions, uid, text, {"intent": "new", "time": "15:00"})
        state = await _state(sessions, uid)

    assert "お電話" not in _text(sent), _text(sent)
    assert "15:00" in _text(sent) and state["mode"] == "waiting_datetime", (_text(sent), state)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["返信が遅くなりすみません。予約をお願いしたいです", "連絡遅くなりました。予約お願いします"])
async def test_apologising_for_a_late_reply_is_not_a_late_arrival(text):
    async with clinic() as (sessions, ids):
        uid, _reservation_id, _day_ = await _one(sessions, ids)
        sent = await send(sessions, uid, text, {"intent": "new"})

    assert "施術時間が短くなる" not in _text(sent), _text(sent)


# ─── 取消する予約の一覧の最中の質問（Q01） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["first", "other"])
async def test_asking_for_openings_on_the_cancel_list_does_not_choose_a_reservation(which):
    """日を言った質問は、取り消す予約の選びではない。予約の日と同じ日を尋ねても、取消の確認へ進まない。"""
    async with clinic() as (sessions, ids):
        uid, (_first, d1), _second = await _two(sessions, ids)
        asked = d1 if which == "first" else _day(12)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        sent = await send(
            sessions, uid, f"{asked.month}/{asked.day}は空いてますか", {"intent": "question", "date": asked.isoformat()}
        )
        state = await _state(sessions, uid)

    assert ASKS_CANCEL not in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_cancel_select", state


# ─── 新しい予約の途中の「変えたい」（Q09・Q12・Q41・CD10） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("booked", [False, True])
@pytest.mark.parametrize("mode", ["waiting_datetime", "autopilot_booking_confirm"])
async def test_midway_anyone_is_fine_is_not_asked_who(mode, booked):
    """指名を取り下げている文に、担当を選ぶボタンを出さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        if booked:
            await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00")
        await _set_state(sessions, uid, mode, _new_draft(_day(9)))
        sent = await send(sessions, uid, "日時を変えたい。先生は誰でもいい", {"intent": "change"})

    assert sent and "担当者をお選び" not in _text(sent) and "お電話" not in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["waiting_datetime", "autopilot_booking_confirm"])
@pytest.mark.parametrize("text", ["別の日にします", "日にちを変えたいです", "時間を早めたいです"])
async def test_midway_changing_the_day_without_reservations_is_asked_for_the_day(mode, text):
    """予約が無い人の途中の「別の日に」：変えたいのは日時だと言っているので、どの点かは聞き返さない。下書きは残す。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _set_state(sessions, uid, mode, _new_draft(_day(9)))
        sent = await send(sessions, uid, text, {"intent": "change"})
        state = await _state(sessions, uid)

    assert "日時" in _text(sent) and "どの点" not in _text(sent) and "お電話" not in _text(sent), _text(sent)
    assert state["draft"].get("duration_minutes") == 60, state


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["今の予約の担当を変えたい", "いまの予約の担当を変更したいです"])
async def test_midway_my_present_booking_without_reservations_is_the_draft(text):
    """予約が無い人が途中で言う「今の予約」は、今作っている予約のこと。電話へ回さず、担当を選んでもらう。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _set_state(sessions, uid, "waiting_datetime", _new_draft(_day(9)))
        sent = await send(sessions, uid, text, {"intent": "change"})
        state = await _state(sessions, uid)

    assert [button["label"] for button in _buttons(sent)] == [TOKITA, UEDA], _text(sent)
    assert state["mode"] == "waiting_datetime" and state["draft"].get("time") == "15:00", state


@pytest.mark.asyncio
async def test_midway_my_present_booking_with_a_reservation_is_that_reservation():
    """予約がある人の「今の予約の担当を変えたい」は、今ある予約の話（新しい予約の担当は聞かない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        own = await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00")
        await _set_state(sessions, uid, "waiting_datetime", _new_draft(_day(9)))
        sent = await send(sessions, uid, "今の予約の担当を変えたい", {"intent": "change"})
        state = await _state(sessions, uid)

    assert "担当者をお選び" not in _text(sent), _text(sent)
    assert "10:00" in _text(sent) and state["draft"].get("autopilot_change_reservation_id") == own, (_text(sent), state)


# ─── 続けて送った2通 ───


async def _send_at(sessions, uid: str, text: str, parse: dict, timestamp: int) -> list[dict]:
    event = {
        "type": "message", "webhookEventId": f"ev-{uuid4().hex}", "replyToken": "reply-token",
        "source": {"userId": uid}, "timestamp": timestamp, "message": {"type": "text", "text": text},
    }
    return await _dispatch(sessions, event, parse)


@pytest.mark.asyncio
@pytest.mark.parametrize(("offset_ms", "status"), [(-800, "CONFIRMED"), (5000, "CANCELLED")])
async def test_a_request_written_before_seeing_the_confirmation_does_not_cancel(offset_ms, status):
    """確認が届く前に書いた言い直し（続けて2通）では取り消さない。確認を見たあとの同じ文は［はい］と同じ（Q07・Q35 の考え方）。"""
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        await send(sessions, uid, "キャンセルしたい", CANCEL)
        asked_at = (await _state(sessions, uid))["draft"]["autopilot_cancel_asked"]["at_ms"]
        sent = await _send_at(sessions, uid, "予約をキャンセルしたいです", CANCEL, asked_at + offset_ms)
        reservation = await _reservation(sessions, reservation_id)

    assert reservation.status == status, _text(sent)
    assert status == "CANCELLED" or ASKS_CANCEL in _text(sent), _text(sent)


# ─── 受け口から通す（受信の2つの経路：その場で処理する legacy・受信箱を通す autopilot） ───


@pytest.fixture(params=["legacy", "autopilot"])
def by_webhook(request):
    """受け口（webhook）に1回の通知を渡し、患者さんへ送った文を返す。続けて送った文は1回の通知にまとめて渡す。"""

    async def deliver(sessions, uid: str, *messages: tuple[str, dict]) -> str:
        parses = {text: parse for text, parse in messages}

        async def fake_parse(message, *_args, **_kwargs):
            base = {"confidence": "high", "constraints": [], "has_reservation_intent": True,
                    "polarity": "none", "needs_human": False, "reply_action": "reply"}
            return {**base, **parses[str(message).strip()]}

        with patch("app.api.line.parse_line_message", new=fake_parse), patch(
            "app.api.line._get_line_display_name", new=AsyncMock(return_value="記録 太郎")
        ):
            events = [_event(uid, "text", text=text) for text, _ in messages]
            out = await _receive(sessions, events, request.param, rounds=len(messages))  # 受信箱は1人1通ずつ処理する
        return "\n".join(str(m.get("text") or "") for m in _all(out))

    return deliver


@pytest.mark.asyncio
async def test_two_requests_in_a_row_ask_once_more_and_yes_cancels(by_webhook):
    """続けて送った「キャンセルしたい」2通では取り消さない。確認を見たあとの「はい」で取り消す（Q07）。

    2通目は分からない返事に数えない（Q30）。次の読めない1通で「最初からやり直し」にならず、確認を出し直す。
    """
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        sent = await by_webhook(sessions, uid, ("キャンセルしたい", CANCEL), ("予約をキャンセルしたいです", CANCEL_YES))
        kept = (await _reservation(sessions, reservation_id)).status
        declined = await by_webhook(sessions, uid, ("取り消さなくて大丈夫です", CANCEL_YES))
        still_kept = (await _reservation(sessions, reservation_id)).status
        done = await by_webhook(sessions, uid, ("はい", AFFIRMATIVE))
        status = (await _reservation(sessions, reservation_id)).status

    assert kept == "CONFIRMED" and ASKS_CANCEL in sent, sent
    assert still_kept == "CONFIRMED" and ASKS_CANCEL in declined, declined
    assert status == "CANCELLED" and "キャンセルしました" in done, done


@pytest.mark.asyncio
async def test_change_after_cancel_carries_the_practitioner_through_the_list(by_webhook):
    """取消の一覧 → 変更へ乗り換え → 番号。言われた日時と担当が変更の確認まで残る（Q01・Q04・Q14）。"""
    async with clinic() as (sessions, ids):
        uid, (first, _), (second, _) = await _two(sessions, ids)
        target = _day(12)
        await by_webhook(sessions, uid, ("キャンセルしたい", CANCEL))
        wish = {"intent": "change", "date": target.isoformat(), "time": "15:00", "practitioner": UEDA}
        listed = await by_webhook(sessions, uid, (f"{target.month}/{target.day}の15時に上田先生で変更したい", wish))
        asked = await by_webhook(sessions, uid, ("1", {"intent": "other"}))
        statuses = [(await _reservation(sessions, rid)).status for rid in (first, second)]

    assert NOT_DONE in listed and "変更するご予約" in listed, listed
    assert "15:00〜16:00" in asked and UEDA in asked, asked
    assert statuses == ["CONFIRMED", "CONFIRMED"]


@pytest.mark.asyncio
async def test_late_and_cancel_in_one_message_asks_to_cancel(by_webhook):
    """「遅刻しそうなのでキャンセルしたい」は取消の依頼。遅刻の案内で終えない（G1）。"""
    async with clinic() as (sessions, ids):
        uid, reservation_id, _day_ = await _one(sessions, ids)
        sent = await by_webhook(sessions, uid, ("遅刻しそうなのでキャンセルしたいです", CANCEL))
        status = (await _reservation(sessions, reservation_id)).status

    assert ASKS_CANCEL in sent and "施術時間が短くなる" not in sent, sent
    assert status == "CONFIRMED"
