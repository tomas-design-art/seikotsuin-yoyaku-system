"""LINE自動予約：本物の Gemini が返した読み取りの値で、2026-12-24 の会話テストに出た間違いを固定する。

読み取りの値は、そのとき Gemini が実際に返した形（文に無いメニュー・担当・施術時間を、いつもの内容から補っている など）。
正解は、オーナーの判断（正解の一覧の番号）だけを使う。見るのは予約表と会話の場面。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models.patient import Patient
from app.models.practitioner import Practitioner
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _at, _book, _day, _patient, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _reservations

GIVES_UP = {"intent": "cancel", "has_reservation_intent": False, "polarity": "negative", "attendance": "unsure_absent"}
AI_FILLED = {
    "practitioner": "時田", "duration_minutes": 60, "menu_hint": "マッスルセラピー",
    "constraints": ["ref_practitioner:previous", "duration:60"], "polarity": "affirmative", "confidence": "high",
}


async def _booked(sessions, ids, *times: str, offset: int = 5):
    """1日1件ずつ、続く日に予約を持つ患者さん。"""
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    made = []
    for index, start in enumerate(times):
        day = _day(offset + index)
        rid = await _reserve(sessions, patient_id, ids["tokita"], day, start, 60, menus["muscle"], menus["self_pay_color"])
        made.append((rid, day))
    return uid, patient_id, made


async def _regular(sessions, ids):
    """いつもの（マッスルセラピー60分・時田）が登録してある患者さん。"""
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    async with sessions() as db:
        patient = await db.get(Patient, patient_id)
        patient.default_menu_id, patient.default_duration = menus["muscle"], 60
        patient.preferred_practitioner_id = ids["tokita"]
        await db.commit()
    return uid, patient_id


def _starts(reservations) -> list:
    return sorted(r.start_time.astimezone(JST) for r in reservations if r.status == "CONFIRMED")


# ─── 言い切った「行けなくなりました」（正解 Q03・Q05・Q07・G1） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["行けなくなりました", "すみません、無理になりました", "行けなくなってしまいました"])
async def test_a_flat_cannot_come_goes_to_the_cancel_confirmation(text):
    async with clinic() as (sessions, ids):
        uid, _pid, [(rid, _d)] = await _booked(sessions, ids, "11:00")
        await say(sessions, uid, text, GIVES_UP)
        mode = (await _state(sessions, uid))["mode"]
        status = (await _get(sessions, rid)).status
    assert mode == "autopilot_cancel_confirm"
    assert status == "CONFIRMED"


@pytest.mark.asyncio
async def test_a_flat_cannot_come_answers_the_cancel_confirmation():
    async with clinic() as (sessions, ids):
        uid, _pid, [(rid, _d)] = await _booked(sessions, ids, "11:00")
        await say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        await say(sessions, uid, "行けなくなりました", GIVES_UP)
        status = (await _get(sessions, rid)).status
    assert status == "CANCELLED"


# ─── AI がいつもの内容を補った「お願いします」（正解 Q36・Q27） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [
    {"intent": "other", "practitioner": "時田", "polarity": "affirmative", "reply_action": "no_reply"},
    {"intent": "new", **AI_FILLED},
])
@pytest.mark.parametrize("text", ["お願いします", "それでお願いします"])
async def test_agreeing_to_the_usual_is_taken_even_when_the_ai_fills_in_the_usual_values(text, parse):
    async with clinic() as (sessions, ids):
        uid, _pid = await _regular(sessions, ids)
        await say(sessions, uid, "予約したいです", {"intent": "new", **AI_FILLED})
        assert (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual"
        await say(sessions, uid, text, parse)
        state = await _state(sessions, uid)
    assert state["mode"] != "autopilot_confirm_usual"
    assert state["draft"].get("usual_confirmed") is True


@pytest.mark.asyncio
async def test_yes_with_a_question_beside_books_when_the_ai_fills_in_values():
    async with clinic() as (sessions, ids):
        uid, pid = await _regular(sessions, ids)
        day = _day()
        sent, _ = await say(sessions, uid, f"{day.month}/{day.day}の15時に予約したいです",
                            {"intent": "new", "date": day.isoformat(), "time": "15:00", **AI_FILLED})
        if (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual":
            await press(sessions, uid, sent, "はい")
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm"
        await say(sessions, uid, "はい、大丈夫です。駐車場はありますか？",
                  {"intent": "new", "date": (day - timedelta(days=1)).isoformat(), "time": "15:00", **AI_FILLED})
        starts = _starts(await _reservations(sessions, pid))
    assert _at(day, "15:00") in starts


# ─── 変更の途中の、新しい予約の頼み（原則2・IN45・CD01） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["candidates", "confirm", "ask"])
async def test_a_new_booking_said_during_a_change_does_not_move_the_existing_one(step):
    async with clinic() as (sessions, ids):
        uid, pid, [(rid, day)] = await _booked(sessions, ids, "15:00")
        if step == "candidates":
            to = _day(6)
            await say(sessions, uid, f"{day.month}/{day.day}の予約を{to.month}/{to.day}の午後に変更したいです",
                      {"intent": "change", "current_date": day.isoformat(), "date": to.isoformat(),
                       "constraints": ["window:12:00-24:00"]})
        elif step == "confirm":
            to = _day(6)
            await say(sessions, uid, f"{day.month}/{day.day}の予約を{to.month}/{to.day}の14時に変更したいです",
                      {"intent": "change", "current_date": day.isoformat(), "date": to.isoformat(), "time": "14:00"})
        else:
            await say(sessions, uid, "予約の日時を変更したいです", {"intent": "change"})
        assert (await _state(sessions, uid))["mode"].startswith("autopilot_change")
        new = _day(8)
        sent, _ = await say(sessions, uid, f"{new.month}/{new.day}の11時に新しく予約したいです",
                            {"intent": "new", "date": new.isoformat(), "time": "11:00", **AI_FILLED})
        for _ in range(2):
            if (await _state(sessions, uid))["mode"] in {"autopilot_confirm_usual", "autopilot_booking_confirm"}:
                sent, _asked = await press(sessions, uid, sent, "はい")
        starts = _starts(await _reservations(sessions, pid))
    assert starts == [_at(day, "15:00"), _at(new, "11:00")]


# ─── 遅刻・早い到着の案内のすぐあと（CD110・IN45・F9） ───

LATE = {"intent": "change", "constraints": ["later"], "polarity": "affirmative"}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["10分ほど遅れそうです", "20分早く着きそうです"])
async def test_asking_for_a_booking_after_the_notice_starts_a_new_one(first):
    async with clinic() as (sessions, ids):
        uid, _pid, _made = await _booked(sessions, ids, "15:00")
        await say(sessions, uid, first, LATE)
        await say(sessions, uid, "予約お願いします", {"intent": "new", "has_reservation_intent": True, **AI_FILLED})
        mode = (await _state(sessions, uid))["mode"]
    assert mode in {"autopilot_confirm_usual", "waiting_datetime", "waiting_menu"}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["10分ほど遅れそうです", "20分早く着きそうです"])
async def test_a_closing_word_about_the_booked_day_is_not_a_new_booking_and_the_shift_still_works(first):
    async with clinic() as (sessions, ids):
        uid, pid, [(rid, day)] = await _booked(sessions, ids, "15:00")
        await say(sessions, uid, first, LATE)
        await say(sessions, uid, f"{day.month}/{day.day}の予約お願いします",
                  {"intent": "new", "date": day.isoformat(), "has_reservation_intent": True, **AI_FILLED})
        assert (await _state(sessions, uid))["mode"] not in {"autopilot_confirm_usual", "autopilot_booking_confirm"}
        sent, _ = await say(sessions, uid, "30分遅らせてください。20分前に着きます",
                            {"intent": "change", "constraints": ["later", "after:00:20"], "polarity": "affirmative"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
        await press(sessions, uid, sent, "はい")
        starts = _starts(await _reservations(sessions, pid))
    assert starts == [_at(day, "15:30")]


# ─── 候補が出ている最中に担当だけを変える（正解 D1・D8・原則1） ───


@pytest.mark.asyncio
async def test_naming_a_practitioner_keeps_the_part_of_day():
    async with clinic() as (sessions, ids):
        uid, _pid = await _regular(sessions, ids)
        day = _day()
        sent, _ = await say(sessions, uid, f"{day.month}/{day.day}の午後は空いてますか？",
                            {"intent": "new", "date": day.isoformat(), **AI_FILLED,
                             "constraints": ["window:12:00-24:00", "ref_practitioner:previous"]})
        if (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual":
            await press(sessions, uid, sent, "はい")
        await say(sessions, uid, "上田先生の方がいいです", {"intent": "new", **AI_FILLED, "practitioner": "上田"})
        offered = (await _state(sessions, uid))["draft"]["autopilot_offer"]["candidates"]
    assert offered and {c["practitioner_id"] for c in offered} == {ids["ueda"]}
    assert all(c["start_time"] >= "12:00" for c in offered), offered


# ─── 日付を言った取消（正解 G1・G3） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("attendance", [None, "unsure_absent"])
async def test_a_cancel_naming_the_day_confirms_only_that_booking(attendance):
    async with clinic() as (sessions, ids):
        uid, _pid, [(first, day), (second, _other)] = await _booked(sessions, ids, "10:00", "10:00")
        sent, _ = await say(sessions, uid, f"{day.month}/{day.day}の予約をキャンセルしたいです",
                            {"intent": "cancel", "date": day.isoformat(), "attendance": attendance})
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_confirm"
        await press(sessions, uid, sent, "はい")
        statuses = [(await _get(sessions, first)).status, (await _get(sessions, second)).status]
    assert statuses == ["CANCELLED", "CONFIRMED"]


# ─── 分からない返事が続くときは、同じ一覧を出し続けない（正解 Q30） ───

NOT_UNDERSTOOD = {"intent": "other", "has_reservation_intent": False, "confidence": "low"}


@pytest.mark.asyncio
async def test_words_that_mean_nothing_do_not_repeat_the_change_list_forever():
    async with clinic() as (sessions, ids):
        uid, pid, made = await _booked(sessions, ids, "10:00", "10:00")
        await say(sessions, uid, "予約を変更したいです", {"intent": "change"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_select"
        first, _ = await say(sessions, uid, "ふがふが", NOT_UNDERSTOOD)
        second, _ = await say(sessions, uid, "ぴよぴよ", NOT_UNDERSTOOD)
        await say(sessions, uid, "予約を変更したいです", {"intent": "change"})
        await say(sessions, uid, "ふがふが", NOT_UNDERSTOOD)
        again, _ = await say(sessions, uid, "ぴよぴよ", NOT_UNDERSTOOD)
        starts = _starts(await _reservations(sessions, pid))
    assert "変更するご予約を選んでください" in _text(first)
    assert "変更するご予約を選んでください" not in _text(second)  # 2回目は、最初からやり直す案内
    assert "電話" in _text(again)  # やり直しても同じなら、電話をお願いする（正解 I2）
    assert starts == [_at(day, "10:00") for _rid, day in made]


@pytest.mark.asyncio
async def test_a_wish_said_at_the_change_list_is_not_counted_as_not_understood():
    async with clinic() as (sessions, ids):
        uid, _pid, _made = await _booked(sessions, ids, "10:00", "10:00")
        await say(sessions, uid, "予約を変更したいです", {"intent": "change"})
        for hour in (15, 16, 17):
            sent, _ = await say(sessions, uid, f"{hour}時にしたいです", {"intent": "change", "time": f"{hour}:00"})
    assert "変更するご予約を選んでください" in _text(sent)


# ─── 初回の人：院長が埋まっていれば他の施術者（正解 A4・D14） ───


@pytest.mark.asyncio
async def test_a_first_visit_is_offered_the_asked_time_with_another_practitioner():
    async with clinic() as (sessions, ids):
        uid, pid = await _patient(sessions)
        await _setup(sessions)
        async with sessions() as db:
            (await db.get(Practitioner, ids["tokita"])).role = "院長"
            await db.commit()
        day = _day()
        await _book(sessions, None, ids["tokita"], day, "11:00")
        sent, _ = await say(sessions, uid, f"{day.month}/{day.day}の11時から予約したいです",
                            {"intent": "new", "date": day.isoformat(), "time": "11:00"})
        offered = (await _state(sessions, uid))["draft"]["autopilot_offer"]["candidates"]
        assert (offered[0]["start_time"], offered[0]["practitioner_id"]) == ("11:00", ids["ueda"])
        assert {c["practitioner_id"] for c in offered[1:]} == {ids["tokita"]}
        assert "空きがございません" in _text(sent)
        sent, _ = await say(sessions, uid, "1番でお願いします", {"intent": "new"})
        if (await _state(sessions, uid))["mode"] in {"autopilot_booking_confirm", "autopilot_slot_confirm"}:
            await press(sessions, uid, sent, "はい")
        made = await _reservations(sessions, pid)
    assert [(r.start_time.astimezone(JST), r.practitioner_id) for r in made] == [(_at(day, "11:00"), ids["ueda"])]


# ─── メニューの無い前回の予約（正解 B1：登録に無い名前を案内しない） ───


@pytest.mark.asyncio
async def test_a_previous_booking_without_a_menu_does_not_show_a_made_up_menu_name():
    async with clinic() as (sessions, ids):
        uid, pid = await _patient(sessions)
        await _setup(sessions)
        await _book(sessions, pid, ids["tokita"], _day(4), "15:00")
        day = _day(5)
        shown = []
        sent, _ = await say(sessions, uid, f"{day.month}/{day.day}の15時に予約したいです",
                            {"intent": "new", "date": day.isoformat(), "time": "15:00"})
        shown.append(_text(sent))
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", shown
        sent, _ = await press(sessions, uid, sent, "はい")
        shown.append(_text(sent))
        made = await _reservations(sessions, pid)
    assert "前回メニュー" not in "\n".join(shown)
    assert _at(day, "15:00") in _starts(made)


# ─── 取消の確認への返事に、AI がいつもの担当を補ったとき（正解 E4・Q07・G1） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "left"),
    [("行けなくなりました", "CANCELLED"), ("無理になりました", "CANCELLED"), ("やっぱりやめます", "CONFIRMED")],
)
async def test_a_practitioner_the_ai_filled_in_does_not_hide_the_cancel_answer(text, left):
    async with clinic() as (sessions, ids):
        uid, _pid, [(rid, _d)] = await _booked(sessions, ids, "11:00")
        await say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        await say(sessions, uid, text, {**GIVES_UP, "practitioner": "時田"})
        mode = (await _state(sessions, uid))["mode"]
        status = (await _get(sessions, rid)).status
    assert (mode, status) == ("idle", left)


@pytest.mark.asyncio
async def test_another_practitioner_in_the_cancel_answer_is_not_read_as_yes():
    async with clinic() as (sessions, ids):
        uid, _pid, [(rid, _d)] = await _booked(sessions, ids, "11:00")
        await say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        await say(sessions, uid, "行けなくなりました", {**GIVES_UP, "practitioner": "上田"})
        status = (await _get(sessions, rid)).status
    assert status == "CONFIRMED"


@pytest.mark.asyncio
@pytest.mark.parametrize("said,intent,moved", [
    ("妻の予約をキャンセルして、私の予約を16時に変更してください", "change", True),
    ("私の予約を16時に変更して、妻の予約はキャンセルしてください", "change", True),
    ("娘ですが、父の{day}の予約をキャンセルしたいです", "cancel", False),
])
async def test_cancelling_someone_elses_booking_never_offers_to_cancel_ones_own(said, intent, moved):
    """妻や父の予約の取り消しを、ご本人の予約の取り消しとして確認に出さない（正解 A85）。ご本人の用件はそのまま進む。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, [(rid, day)] = await _booked(sessions, ids, "15:00")
        text = said.replace("{day}", f"{day.month}/{day.day}")
        sent, _ = await say(sessions, uid, text, {"intent": intent, "time": "16:00" if moved else None})
        shown = _text(sent)
        assert "ご本人以外の方のご予約は" in shown and "キャンセルしてよろしい" not in shown, shown
        assert ("16:00" in shown) is moved, shown
        await say(sessions, uid, "はい", {"intent": "other", "polarity": "affirmative"})
        row = await _get(sessions, rid)
    assert row.status == "CONFIRMED", row.status
    assert row.start_time.astimezone(JST).strftime("%H:%M") == ("16:00" if moved else "15:00")


NO_REPLY = {"intent": "other", "polarity": "affirmative", "reply_action": "no_reply"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("word", "replies"), [("はーい", True), ("うん", True), ("お願いします", True), ("ありがとうございます", False)])
async def test_a_yes_to_the_two_choices_is_never_met_with_silence(word, replies):
    """AI が返信不要と読んでも、2択への「はーい」は出し直す（正解 A04・Q30）。お礼だけなら返さない（Q29）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, [(_rid, day)] = await _booked(sessions, ids, "10:00")
        said = f"{day.month}/{day.day}の15時でお願いします"
        await say(sessions, uid, said, {"intent": "new", "date": day.isoformat(), "time": "15:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_entry_choice"
        sent, _ = await say(sessions, uid, word, NO_REPLY)
        assert bool(sent) is replies, _text(sent) if sent else "無言"
        assert (await _state(sessions, uid))["mode"] == "autopilot_entry_choice"


@pytest.mark.asyncio
@pytest.mark.parametrize(("word", "left"), [("行けそうにないです", "CANCELLED"), ("行けないかもしれません", "CONFIRMED")])
async def test_not_being_able_to_come_answers_the_cancel_question(word, left):
    """AI が迷いと読んでも、取消の確認への「行けそうにないです」は はい（正解 CD72）。言い切らない文では取り消さない（A92）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, [(rid, _day_)] = await _booked(sessions, ids, "11:00")
        await say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
        sent, _ = await say(sessions, uid, word, {"intent": "cancel", "polarity": "negative", "attendance": "unsure_absent"})
        assert (await _get(sessions, rid)).status == left, _text(sent)


NOTHING_READ = {"intent": "other", "has_reservation_intent": False, "polarity": "none", "confidence": "low"}


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["予約なし", "予約あり", "いつもの登録あり"])
async def test_unreadable_messages_without_a_question_end_with_the_phone_guidance(who):
    """1回目はご用件をお聞きする一言、2回目はやり直し、3回目は電話（正解 Q30）。いつもの の確認を始めて繰り返さない。"""
    async with clinic() as (sessions, ids):
        made = await (_regular(sessions, ids) if who == "いつもの登録あり" else _booked(sessions, ids, *(["10:00"] if who == "予約あり" else [])))
        uid = made[0] if isinstance(made, tuple) else made
        replies = [_text((await say(sessions, uid, word, NOTHING_READ))[0]) for word in ("あああ いいい", "ぱぷぺぽ", "ごにょごにょ")]
        assert "ご用件" in replies[0] and "やり直し" not in replies[0], replies
        assert "最初からやり直してください" in replies[1], replies
        assert "医院に直接お電話ください" in replies[2], replies
        # 電話を案内したら数え直す
        assert "ご用件" in _text((await say(sessions, uid, "ふがふが", NOTHING_READ))[0])


@pytest.mark.asyncio
async def test_unreadable_messages_are_counted_across_the_start_over_guidance():
    """質問の途中で2回読み取れず、やり直しを案内したあとの3回目は、電話の案内（正解 Q30）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, [(rid, _day_), _other] = await _booked(sessions, ids, "10:00", "11:00")
        await say(sessions, uid, "予約を変更したいです", {"intent": "change"})
        replies = [_text((await say(sessions, uid, word, NOTHING_READ))[0]) for word in ("ふがふが", "ぴよぴよ", "ぽぽぽ")]
        assert "最初からやり直してください" in replies[1], replies
        assert "医院に直接お電話ください" in replies[2], replies
        assert (await _get(sessions, rid)).status == "CONFIRMED"


@pytest.mark.asyncio
async def test_a_readable_message_after_the_business_question_starts_the_count_over():
    """ご用件をお聞きしたあとに予約の希望が来たら、予約として進め、数え直す（正解 Q30）。"""
    async with clinic() as (sessions, ids):
        uid = (await _regular(sessions, ids))[0]
        await say(sessions, uid, "あああ", NOTHING_READ)
        assert not (await _state(sessions, uid))["context_data"].get("draft"), "読み取れない文で、予約の下書きを作らない"
        sent, _ = await say(sessions, uid, "予約したいです", {**NOTHING_READ, "intent": "new", "has_reservation_intent": True})
        assert "ご用件" not in _text(sent) and "やり直し" not in _text(sent), _text(sent)
        async with sessions() as db:
            from app.services.line_state import get_user_state

            assert "autopilot_asked_business_at" not in ((await get_user_state(db, uid)).get("context_data") or {})
