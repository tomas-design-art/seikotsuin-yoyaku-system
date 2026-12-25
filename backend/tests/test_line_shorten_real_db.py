"""LINE自動予約：取れなかったあとの短縮（正解 D17）と、このあとすぐの短い施術（正解 D16）を、本物の PostgreSQL で固定する。

オーナーの判断（2026-12-19）：
- D17：言われた時刻が取れないと伝えたあとや、候補・確認の途中で、施術時間を短くしたい・変えたいと言われたら
  （「短い時間でもいいのでできませんか？」「30分でもだめですか？」）、言われた時刻を起点に、その施術時間が収まる枠を
  探し直して、開始時刻と施術時間をはっきり案内する（例：「15:30〜でしたら30分の施術が可能です」）。
  要望を読むのは AI、空きを探して時刻と分数を決めるのはプログラム。
- D16：今日このあとすぐの予約で、言われた施術時間が最早の開始（A11）から次の予約までに収まらないときは、その開始
  時刻を伝えて、収まる施術時間を案内して聞く（「10:30〜でしたら45分の施術が可能です。ご予約されますか？」）。
  それより短い施術時間（30分・20分）でも可能なことも添える。言われた施術時間のまま次の予約に重ねない。

見るのは返信の文面と、予約ボード（reservations）と会話の状態。AI の読み取りは「正しく読めた」ときの値に固定する
（Gemini は呼ばない）。「いま」は _received_at で固定する。決めごとの番号は Claude Code が決めたこと（CD）。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from urllib.parse import parse_qs

import pytest
from sqlalchemy import select

from app.api import line as line_api
from app.models.menu import Menu
from app.models.patient import Patient
from app.models.practitioner_unavailable_time import PractitionerUnavailableTime
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve, _setup
from tests.test_line_change_cancel_real_db import _buttons, _patient, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_time_date_real_db import _received_at
from tests.test_line_same_day_lead_real_db import (
    _CLOCK,
    TODAY,
    _now,
    _press_at,
    _say_at,
    _set_state_at,
    _start,
    _state,
    _tap_at,
)

TOMORROW = TODAY + timedelta(days=1)
# 空いている枠が無い・近すぎるときに「満席」と言わない（正解 D9）
_SAYS_FULL = ("満席", "いっぱい", "埋まって", "埋まり")
# 止めている理由は患者向けの文に書かない（正解 D15・CD22）
_REASONS = ("枠オサエ", "時間休", "休暇", "不在")


def _new(time_text: str | None, *, day: date = TODAY, **extra) -> dict:
    parse = {
        "intent": "new",
        "date": day.isoformat(),
        "duration_minutes": 60,
        "menu_name": "マッスルセラピー",
        "practitioner": "時田",
        **extra,
    }
    if time_text:
        parse["time"] = time_text
    return parse


async def _block(sessions, practitioner_id: int, day: date, start: str, end: str) -> None:
    """その人の start〜end を、別の患者の予約で埋める（スタッフが入れた予約）。"""
    begin = datetime.combine(day, time.fromisoformat(start), tzinfo=JST)
    finish = datetime.combine(day, time.fromisoformat(end), tzinfo=JST)
    await _reserve(sessions, None, practitioner_id, day, start, int((finish - begin).total_seconds() // 60))


async def _set_usual_practitioner(sessions, patient_id: int, menu_id: int, practitioner_id: int) -> None:
    """スタッフが個人管理に設定した「いつもの」（メニュー・担当）。"""
    async with sessions() as db:
        patient = (await db.execute(select(Patient).where(Patient.id == patient_id))).scalar_one()
        patient.default_menu_id = menu_id
        patient.default_duration = 60
        patient.preferred_practitioner_id = practitioner_id
        await db.commit()


async def _stop(sessions, practitioner_id: int, day: date, start: str, end: str, reason: str) -> None:
    """止めている時間（枠オサエ・時間休・休暇。正解 D15）。"""
    async with sessions() as db:
        db.add(
            PractitionerUnavailableTime(
                practitioner_id=practitioner_id, date=day, start_time=start, end_time=end, reason=reason
            )
        )
        await db.commit()


async def _tokita_only_gap(sessions, ids, day: date, gap: tuple[str, str] = ("15:30", "16:00")) -> None:
    """時田は gap の間だけ空き、上田は終日埋まっている（空いている枠を1つにする）。"""
    await _block(sessions, ids["tokita"], day, "09:00", gap[0])
    await _block(sessions, ids["tokita"], day, gap[1], "21:00")
    await _block(sessions, ids["ueda"], day, "09:00", "21:00")


def _booked(rows, day: date) -> list[str]:
    return sorted(
        f"{r.start_time.astimezone(JST):%H:%M}-{r.end_time.astimezone(JST):%H:%M}"
        for r in rows
        if r.start_time.astimezone(JST).date() == day
    )


async def _tomorrow_asked_and_refused(sessions, uid) -> list[dict]:
    """明日の15時から60分を頼む（時田は 15:00〜15:30 が埋まっていて取れない）→ 取れなかったと伝える返事。"""
    sent, _ = await _say_at(
        sessions, uid, _now(10, 15), "明日の15時から60分でお願いします", _new("15:00", day=TOMORROW)
    )
    return sent


# ─── D17：言われた分数で、言われた時刻を起点に探す ───


@pytest.mark.asyncio
async def test_thirty_minutes_after_a_refusal_is_offered_from_the_requested_time_with_start_and_minutes():
    """明日15:00の60分が取れない → 取れる短い枠を先に案内する（D21）。起点は言われた15:00（朝ではない）。
    案内が1つなら案内の文が確認を兼ねる：「もう15:30から30分しか空いておりません」「ご予約されますか？」（CD35・D23）。
    続けて「30分でもだめですか？」と言われたら、その枠の確認を出す。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TOMORROW)
        refused = await _tomorrow_asked_and_refused(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "30分でもだめですか？",
            # Gemini は日付・時刻を読まない（会話の履歴を渡していない）。質問と読んでも、分数は規則が拾う
            {"intent": "question", "has_reservation_intent": False, "duration_minutes": 30,
             "constraints": ["duration:30"]},
        )
        state = await _state(sessions, uid)
        before = _booked(await _reservations(sessions, patient_id), TOMORROW)

    offered, text = _text(refused), _text(sent)
    assert "もう15:30から30分しか空いておりません。申し訳ございません。" in offered, offered
    assert "15:30〜" in offered and "30分" in offered and "ご予約されますか" in offered, offered
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "15:30〜16:00" in text and "お取りしてよろしいですか" in text, text
    for said in (offered, text):
        assert "朝" not in said and "09:00" not in said and "9:00" not in said, said
    request = state["draft"]
    assert request["time"] == "15:30" and request["duration_minutes"] == 30
    assert before == [], "確認の「はい」の前に予約は作らない（D13）"


@pytest.mark.asyncio
async def test_yes_to_the_shortened_offer_books_exactly_that_start_and_length():
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TOMORROW)
        await _tomorrow_asked_and_refused(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "30分でもだめですか？",
            {"intent": "question", "has_reservation_intent": False, "duration_minutes": 30},
        )
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        rows = await _reservations(sessions, patient_id)

    assert _booked(rows, TOMORROW) == ["15:30-16:00"]


@pytest.mark.asyncio
async def test_a_stated_duration_beats_the_flexible_flag_and_is_not_shrunk_to_the_floor():
    """「短くてもいいので30分で」：duration_flexible が立っていても、言われた30分で探す（20分に縮めない）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TOMORROW)
        await _tomorrow_asked_and_refused(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "短くてもいいので30分でお願いします",
            {"intent": "new", "duration_minutes": 30, "constraints": ["duration_flexible", "duration:30"]},
        )
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        state = await _state(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    assert _booked(rows, TOMORROW) == ["15:30-16:00"], _text(sent)
    assert state["mode"] != "autopilot_booking_confirm"


@pytest.mark.asyncio
async def test_several_candidates_show_start_practitioner_and_minutes_and_start_after_the_requested_time():
    """案内が2つ以上なら候補ボタン。文・ボタンに開始時刻・担当・施術時間（分）が出る。先頭は希望の担当（D2）で、
    起点（15:00）より前を先頭にしない（CD34）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TOMORROW, "09:00", "15:30")
        await _block(sessions, ids["tokita"], TOMORROW, "16:00", "21:00")
        await _block(sessions, ids["ueda"], TOMORROW, "09:00", "17:00")
        await _tomorrow_asked_and_refused(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "30分でもだめですか？",
            {"intent": "question", "has_reservation_intent": False, "duration_minutes": 30},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    candidates = state["draft"]["autopilot_offer"]["candidates"]
    assert state["mode"] == "adjusting"
    assert candidates[0]["start"] == "15:30" and candidates[0]["practitioner_id"] == ids["tokita"], candidates
    assert all(c["start"] >= "15:00" for c in candidates), candidates
    assert all(c["duration_minutes"] == 30 for c in candidates), candidates
    assert "15:30" in text and "30分" in text, text
    labels = [button["label"] for button in _buttons(sent)]
    assert labels and all("30分" in label for label in labels), labels


@pytest.mark.asyncio
async def test_the_requested_time_itself_is_offered_first_when_the_shorter_length_fits_there():
    """時田が 15:00〜15:30 は空いている：「30分でも」→ 言われた15:00から30分（案内が1つ・確認を兼ねる）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TOMORROW, "09:00", "15:00")
        await _block(sessions, ids["tokita"], TOMORROW, "15:30", "21:00")
        await _block(sessions, ids["ueda"], TOMORROW, "09:00", "21:00")
        await _tomorrow_asked_and_refused(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "30分でもだめですか？",
            {"intent": "question", "has_reservation_intent": False, "duration_minutes": 30},
        )
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_booking_confirm", _text(sent)
    assert "15:00〜15:30" in _text(sent) and "お取りしてよろしいですか" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_asking_without_minutes_offers_the_longest_that_fits_and_mentions_shorter_ones():
    """「短い時間でもいいのでできませんか？」（分数なし）：起点15:00以降で最初に収まる15:30から、収まる最長の30分を案内。
    分数はプログラムが空きから決める。より短い20分でも可能と添える（CD36）。下限まで縮めて黙って入れない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TOMORROW)
        await _tomorrow_asked_and_refused(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "短い時間でもいいのでできませんか？",
            {"intent": "question", "has_reservation_intent": False, "constraints": ["duration_flexible"]},
        )
        state = await _state(sessions, uid)
        before = _booked(await _reservations(sessions, patient_id), TOMORROW)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "15:30" in text and "30分" in text and "20分でも" in text and "ご予約されますか" in text, text
    assert before == []
    assert state["draft"]["duration_minutes"] == 30


@pytest.mark.asyncio
async def test_asking_without_minutes_when_no_time_is_known_answers_with_the_longest_openings_of_the_day():
    """起点の時刻が無い（日だけ）で「短くてもいい」：何分かを聞き返さず、その日のいちばん長い空きを案内する（D22）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _set_usual_practitioner(sessions, patient_id, menus["muscle"], ids["tokita"])
        await _block(sessions, ids["tokita"], TOMORROW, "09:00", "14:40")
        await _block(sessions, ids["tokita"], TOMORROW, "15:10", "21:00")
        usual, _ = await _say_at(sessions, uid, _now(10, 15), "明日お願いします", _new(None, day=TOMORROW))
        await _press_at(sessions, uid, _now(10, 15), usual, "はい")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "短い時間でもいいのでできませんか？",
            {"intent": "question", "has_reservation_intent": False, "constraints": ["duration_flexible"]},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "14:40" in text and "30分" in text, text
    assert "何分" not in text, f"何分かを聞き返さない: {text}"
    assert state["draft"]["date"] == TOMORROW.isoformat()


@pytest.mark.asyncio
async def test_change_wording_with_minutes_is_a_restatement_not_a_change_of_an_existing_reservation():
    """確認の途中の「30分に変更できますか？」（AI が change と読んでも）：今ある予約の変更ではなく、いま取ろうとしている
    予約の施術時間の言い直し。同じ15:00で30分の確認を出し直す（R9）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "明日の15時から60分でお願いします", _new("15:00", day=TOMORROW))
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm"
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "30分に変更できますか？",
            {"intent": "change", "duration_minutes": 30, "has_reservation_intent": True},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "15:00" in text and "15:30" in text, text


@pytest.mark.asyncio
async def test_thirty_minutes_during_the_slot_confirmation_keeps_the_picked_start():
    """候補を選んだあとの確認（slot_confirm）で「30分にしてください」：選んだ枠の開始を動かさない（CD38）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TOMORROW, "15:00", "17:00")
        await _block(sessions, ids["ueda"], TOMORROW, "15:00", "17:00")
        await _tomorrow_asked_and_refused(sessions, uid)
        state = await _state(sessions, uid)
        first = state["draft"]["autopilot_offer"]["candidates"][0]
        sent = await _tap_at(
            sessions, uid, _now(10, 16),
            f"action=pick&offer={state['draft']['autopilot_offer']['offer_id']}&index=1",
        )
        sent, _ = await _say_at(
            sessions, uid, _now(10, 17), "30分にしてください", {"intent": "new", "duration_minutes": 30}
        )
        state = await _state(sessions, uid)

    assert state["mode"] == "autopilot_booking_confirm", _text(sent)
    assert state["draft"]["time"] == first["start"]
    assert f"{first['start']}" in _text(sent)


# ─── D16：このあとすぐ ───

_RIGHT_AWAY_TEXT = "今日このあとすぐ60分お願いします"


async def _right_away(sessions, uid, *, parse=None, text=_RIGHT_AWAY_TEXT):
    return await _say_at(sessions, uid, _now(10, 15), text, parse or _new(None))


@pytest.mark.asyncio
async def test_right_away_when_the_next_booking_is_45_minutes_away_offers_45_and_asks_to_confirm():
    """10:15 に「このあとすぐ60分」。最早は10:30、次の予約は11:15。60分は収まらない：「10:30〜でしたら45分」と案内し、
    30分・20分でも可能と添え、「ご予約されますか？」で確認を兼ねる。次の予約に重ねる60分は取らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "11:15"))
        sent, _ = await _right_away(sessions, uid)
        state = await _state(sessions, uid)
        before = _booked(await _reservations(sessions, patient_id), TODAY)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:30" in text and "45分" in text, text
    assert "30分" in text and "20分" in text and "ご予約されますか" in text, text
    assert "見本 時田先生" in text, text
    assert not any(word in text for word in _SAYS_FULL + ("空きがございません",)), text
    assert "あとで" not in text and "延び" not in text, "スタッフの調整を患者に約束しない（CD27）"
    assert before == []


@pytest.mark.asyncio
async def test_right_away_yes_books_45_minutes_from_the_earliest_start():
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "11:15"))
        sent, _ = await _right_away(sessions, uid)
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        rows = await _reservations(sessions, patient_id)

    assert _booked(rows, TODAY) == ["10:30-11:15"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("said", "expected"), [("30分で", "10:30-11:00"), ("20分で", "10:30-10:50")])
async def test_after_the_offer_a_shorter_length_keeps_the_same_start_and_practitioner(said, expected):
    """D16 のあとの「30分で」「20分で」：同じ開始・担当で確認を出し直し、「はい」でその分数の予約になる（CD18）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "11:15"))
        await _right_away(sessions, uid)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), said, {"intent": "new", "duration_minutes": int(said[:2])}
        )
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(sent)
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        rows = await _reservations(sessions, patient_id)

    assert _booked(rows, TODAY) == [expected]


@pytest.mark.asyncio
async def test_after_the_offer_the_offered_minutes_said_in_words_confirm_it():
    """案内した45分をそのまま言う答え（「45分でお願いします」）は「はい」と同じ（CD18）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "11:15"))
        await _right_away(sessions, uid)
        await _say_at(
            sessions, uid, _now(10, 16), "45分でお願いします",
            {"intent": "new", "polarity": "affirmative", "duration_minutes": 45},
        )
        rows = await _reservations(sessions, patient_id)

    assert _booked(rows, TODAY) == ["10:30-11:15"]


@pytest.mark.asyncio
async def test_after_the_offer_ten_minutes_becomes_twenty_with_an_acknowledgement():
    """「10分で」→ 20分（かしこまりました・X6'）。10分の予約は作らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "11:15"))
        await _right_away(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "10分で", {"intent": "new", "duration_minutes": 10})
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        rows = await _reservations(sessions, patient_id)

    assert "かしこまりました" in _text(sent), _text(sent)
    assert _booked(rows, TODAY) == ["10:30-10:50"]


@pytest.mark.asyncio
async def test_after_the_offer_going_back_to_60_minutes_offers_only_slots_that_fit_today():
    """D16 のあとの「やっぱり60分」：最早の開始では取らない。今日のうちに60分が収まる枠が無ければ、明日以降を出さず
    何日にするかを聞く（CD24・CD46）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "11:15"))
        await _right_away(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "やっぱり60分で", {"intent": "new", "duration_minutes": 60})
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert _booked(rows, TODAY) == []
    assert "何日" in text and "12/23" not in text, text
    assert not any(word in text for word in _SAYS_FULL), text


@pytest.mark.asyncio
async def test_right_away_books_the_full_length_when_it_fits_however_long_it_is_free():
    """最早から言われた60分が収まる（次の予約は遠い）：短縮の案内は出さず、10:30〜11:30 の60分を普通に確認する（A11）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "10:30")
        await _block(sessions, ids["tokita"], TODAY, "12:00", "13:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        sent, _ = await _right_away(sessions, uid)
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:30" in text and "11:30" in text, text
    assert "45分" not in text and "20分でも" not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize(("named", "expected"), [(False, [(1, 45), (2, 60)]), (True, [(1, 45)])])
async def test_usual_practitioner_short_but_another_practitioner_free_offers_both_unless_named(named, expected):
    """いつもの先生は45分しか入らないが、別の先生なら60分のまま入る（CD32）：指名が無ければどちらも案内し、
    いつもの先生が先。指名があれば、その先生だけ（A4・D8）。「いつもの」の確認に［はい］と答えたことは
    指名ではない（CD48）。いつもの の確認を通した流れは tests/test_line_nominate_midway_real_db.py で確かめる。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "10:30")
        await _block(sessions, ids["tokita"], TODAY, "11:15", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "10:30")
        await _block(sessions, ids["ueda"], TODAY, "12:00", "21:00")
        _CLOCK["now"] = _now(10, 15)
        with _received_at(_now(10, 15)):
            async with sessions() as db:
                patient = (await db.execute(select(Patient).where(Patient.id == patient_id))).scalar_one()
                menu = (await db.execute(select(Menu).where(Menu.id == menus["muscle"]))).scalar_one()
                handled = await line_api._offer_shorter_fit_today(
                    db, user_id=uid, reply_token=None, patient=patient,
                    draft={"menu_id": menu.id, "menu_name": menu.name}, menu=menu, duration=60,
                    preferred_practitioner_id=ids["tokita"], named=named, first_visit=False,
                    target_date=TODAY, target_time=time(10, 20), text="今日このあとすぐ60分お願いします",
                    parsed_intent={"intent": "new"}, request_id=None,
                )
                await db.commit()
        state = await _state(sessions, uid)

    assert handled is True
    if named:
        assert state["mode"] == "autopilot_booking_confirm"
        assert state["draft"]["duration_minutes"] == 45
    else:
        candidates = state["draft"]["autopilot_offer"]["candidates"]
        assert state["mode"] == "adjusting"
        assert [(c["practitioner_id"], c["duration_minutes"]) for c in candidates] == [
            (ids["tokita"], 45), (ids["ueda"], 60)
        ], candidates


@pytest.mark.asyncio
async def test_a_named_practitioner_is_the_only_one_offered():
    """指名（「時田先生で」）があるときは、その先生だけ。上田が60分空いていても出さない（A4・D8）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "10:30")
        await _block(sessions, ids["tokita"], TODAY, "11:15", "21:00")
        await _block(sessions, ids["ueda"], TODAY, "09:00", "10:30")
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "時田先生で今日このあとすぐ60分お願いします", _new(None)
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "45分" in text and "上田" not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["枠オサエ", "時間休", "休暇"])
async def test_a_stopped_time_is_treated_like_a_booking_and_its_reason_is_never_written(reason):
    """次の予約の代わりに、止めている時間（D15）が 11:15 から：同じ D16 の返事。理由の言葉は文に書かない（CD22）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _block(sessions, ids["tokita"], TODAY, "09:00", "10:30")
        await _stop(sessions, ids["tokita"], TODAY, "11:15", "21:00", reason)
        await _block(sessions, ids["ueda"], TODAY, "09:00", "21:00")
        sent, _ = await _right_away(sessions, uid)
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:30" in text and "45分" in text, text
    assert not any(word in text for word in _REASONS), text


@pytest.mark.asyncio
async def test_less_than_the_floor_is_not_offered_as_a_shorter_length():
    """収まるのが15分（下限の20分に満たない）：D16 は出さない。10分・15分の施術を案内しない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "10:45"))
        sent, _ = await _right_away(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert "分の施術が可能" not in text and "15分" not in text, text
    assert not any(word in text for word in _SAYS_FULL), text
    assert _booked(rows, TODAY) == []


@pytest.mark.asyncio
async def test_a_time_before_the_lead_with_a_short_gap_says_the_lead_and_offers_the_fitting_minutes():
    """10:15 に「今日の10時20分から60分」：10:20 は受けられない（A96）と短く伝え、最早10:30から収まる45分を案内する。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _start(sessions, ids)
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "11:15"))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "今日の10時20分から60分でお願いします", _new("10:20")
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:20" in text and "10:30" in text and "45分" in text, text
    assert not any(word in text for word in _SAYS_FULL + ("空きがございません",)), text


@pytest.mark.asyncio
async def test_a_menu_with_a_fixed_length_is_not_shortened_by_the_right_away_offer():
    """時間が決まっているメニュー（整体調整60分）は短縮しない（CD21・CD39）。45分の案内は出さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        async with sessions() as db:
            db.add(Menu(name="整体調整", duration_minutes=60, is_active=True, display_order=5, color_id=menus["self_pay_color"]))
            await db.commit()
        await _tokita_only_gap(sessions, ids, TODAY, ("10:30", "11:15"))
        sent, _ = await _right_away(
            sessions, uid, parse=_new(None, menu_name="整体調整"), text="今日このあとすぐ整体調整をお願いします"
        )
        rows = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert "45分" not in text, text
    assert _booked(rows, TODAY) == []


# ─── 時間が決まっているメニュー（CD44）・初回（CD45） ───


@pytest.mark.asyncio
async def test_a_fixed_length_menu_says_its_own_length_when_a_shorter_one_is_asked():
    """時間が決まっているメニュー（整体調整60分）で「30分で」：黙って60分にせず、「このメニューは60分でのご案内です」と
    伝えて、60分で案内する（CD44）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        async with sessions() as db:
            db.add(Menu(name="整体調整", duration_minutes=60, is_active=True, display_order=5, color_id=menus["self_pay_color"]))
            await db.commit()
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の15時から整体調整を30分でお願いします",
            _new("15:00", day=TOMORROW, menu_name="整体調整", duration_minutes=30),
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "このメニューは60分でのご案内です" in text, text
    assert state["mode"] == "autopilot_booking_confirm"
    assert "16:00" in text, text


@pytest.mark.asyncio
async def test_a_first_visit_keeps_60_minutes_and_says_so_when_a_shorter_one_is_asked():
    """初回の人が「30分で」：60分のまま、初回の断りの一言を添えて案内する（CD45）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _patient(sessions)
        await _setup(sessions)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の15時から30分でお願いします",
            _new("15:00", day=TOMORROW, duration_minutes=30, menu_name=None, practitioner=None),
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "60分" in text and "30分" not in text, text
