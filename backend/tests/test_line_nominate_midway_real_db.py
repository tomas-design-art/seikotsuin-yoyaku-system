"""LINE自動予約：案内の途中の担当の名指し（正解 D8・CD32・CD35・CD48）と、いつもの を確かめたあとの扱いを、本物の PostgreSQL で固定する。

オーナーの判断：
- D8：指名したら、その担当で案内して、その担当で押さえる。
- D17：施術時間を短くしたいと言われたら、言われた時刻を起点に収まる枠を探して、開始と施術時間を案内する。
- D18：今日の言われた時刻が取れないときは、今日のうちに取れる形を案内する。

Claude Code が決めたこと：
- CD48：担当を指名したときは別の担当を出さない。指名なし・いつもの担当・初回のときは別の担当も出す。あとから担当を言われたら
  （「時田先生で」「院長先生がいいです」）指名として扱い、別の担当を取り下げる。「いつもの」の確認に［はい］と答えたことは指名ではない。
- CD35：案内が1つなら、案内の文が確認（はい／いいえ）を兼ねる。
- どの施術者の名前でも同じ（院長だけにしない）。名前は施術者の表から読む。「◯◯先生に聞きたい」「◯◯先生でも構いません」は名指しではない。

「いま」は 2026-12-22(火) 10:15 に固定する。AI の読み取りは「正しく読めた」ときの値に固定する（Gemini は呼ばない）。
旅 J57・J58（本物の Gemini の結果）は、AI が返した値をまねた parse で再現する。
"""
from __future__ import annotations

import pytest

from app.api import line as line_api
from app.services import confirmation
from app.services.clinic_context import build_clinic_context, format_clinic_context_for_prompt
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve, _setup
from tests.test_line_change_cancel_real_db import _buttons, _day, _patient, clinic, send
from tests.test_line_change_cancel_real_db import _state as _plain_state
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import TODAY, _now, _press_at, _say_at, _state
from tests.test_line_today_options_real_db import (
    TOMORROW,
    _ask,
    _candidates,
    _day_busy,
    _named,
    _no_tomorrow,
    _ready,
    _usual,
)

# 旅 J57 の2通目：AI は担当と分数を返す（本物の結果の値）
_NOMINATE_TOKITA_30 = {
    "intent": "new",
    "has_reservation_intent": True,
    "practitioner": "時田",
    "duration_minutes": 30,
    "polarity": "affirmative",
}
# 旅 J58 の2通目：AI は担当を返さず、いつもの分数だけを返す（本物の結果の値）
_AI_NO_PRACTITIONER = {
    "intent": "new",
    "has_reservation_intent": True,
    "practitioner": None,
    "duration_minutes": 60,
    "polarity": "affirmative",
}


def _on_the_day(reservations) -> list:
    """今日（テストの固定日）の予約だけ。患者が前から持っている別の日の予約は数えない。"""
    return [r for r in reservations if r.start_time.astimezone(JST).date() == TODAY]


def _found(state: dict) -> list[tuple[int, str, int]]:
    return [(c["practitioner_id"], c["start"], c["duration_minutes"]) for c in _candidates(state)]


async def _j57_offered(sessions, ids):
    """J57：時田は 16:10〜16:40 だけ、上田は 15:00〜17:00 が空き。短縮（時田 16:10〜30分）と上田 15:00〜60分を案内された状態。"""
    uid, patient_id, _ = await _ready(sessions, ids)
    await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"))
    await _day_busy(sessions, ids["ueda"], ("15:00", "17:00"))
    sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
    state = await _state(sessions, uid)
    assert _found(state) == [(ids["tokita"], "16:10", 30), (ids["ueda"], "15:00", 60)], _found(state)
    return uid, patient_id, sent


async def _j58_offered(sessions, ids):
    """J58：時田は 18:00〜 だけ、上田は 15:00〜17:00 が空き。時田 18:00〜60分と上田 15:00〜60分を案内された状態。"""
    uid, patient_id, _ = await _ready(sessions, ids)
    await _day_busy(sessions, ids["tokita"], ("18:00", "21:00"))
    await _day_busy(sessions, ids["ueda"], ("15:00", "17:00"))
    sent = await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
    state = await _state(sessions, uid)
    assert _found(state) == [(ids["tokita"], "18:00", 60), (ids["ueda"], "15:00", 60)], _found(state)
    return uid, patient_id, sent


# ─── 旅 J57：「時田先生で30分で」（CD48・CD35・D8・D17） ───


@pytest.mark.asyncio
async def test_j57_naming_the_practitioner_with_minutes_after_the_today_offer_confirms_that_one_only():
    """今日の案内（時田 16:10〜30分・上田 15:00〜60分）のあとに「時田先生で30分で」：別の担当（上田）を取り下げ、
    時田 16:10〜30分の1つだけを、案内の文で確認する（はい／いいえ）。並べ直さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _j57_offered(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "時田先生で30分で", _NOMINATE_TOKITA_30)
        state = await _state(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "16:10" in text and "30分" in text and "時田" in text, text
    assert "上田" not in text, text
    assert [label for label in (str(b.get("label")) for b in _buttons(sent))] == ["はい", "いいえ"], _buttons(sent)
    assert state["draft"]["practitioner_id"] == ids["tokita"] and state["draft"]["duration_minutes"] == 30
    assert _no_tomorrow(text)
    assert _on_the_day(booked) == [], "［はい］の前に予約表が動いた"


@pytest.mark.asyncio
async def test_j57_yes_after_the_single_confirmation_books_that_start_length_and_practitioner():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _j57_offered(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "時田先生で30分で", _NOMINATE_TOKITA_30)
        await _press_at(sessions, uid, _now(10, 17), sent, "はい")
        booked = await _reservations(sessions, patient_id)

    today = [r for r in _on_the_day(booked) if r.practitioner_id == ids["tokita"]]
    assert len(today) == 1, [(r.practitioner_id, r.start_time) for r in booked]
    start, end = today[0].start_time.astimezone(JST), today[0].end_time.astimezone(JST)
    assert start.hour == 16
    assert (start.minute, int((end - start).total_seconds() // 60)) == (10, 30)


# ─── 旅 J58：「院長先生がいいです」 ───


@pytest.mark.asyncio
async def test_j58_naming_the_director_after_the_today_offer_withdraws_the_other_practitioner_and_keeps_the_minutes():
    """今日の案内（時田 18:00〜・上田 15:00〜）のあとに「院長先生がいいです」（AI は担当を返さない）：院長（時田）の
    18:00〜60分だけにして、分数も文に残す（D18・CD47・CD48）。同じ2つを並べ直さない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _j58_offered(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "院長先生がいいです", _AI_NO_PRACTITIONER)
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _found(state) == [(ids["tokita"], "18:00", 60)], _found(state)
    assert "18:00" in text and "60分" in text and "時田" in text, text
    assert "上田" not in text, text
    assert _no_tomorrow(text)
    assert state["draft"]["practitioner_id"] == ids["tokita"]


# ─── どの施術者の名前でも（院長だけにしない）・AI が担当を返さなくても ───


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["上田先生がいいです", "上田先生で", "やっぱり上田さんでお願いします", "上田先生にしてください"])
@pytest.mark.parametrize("ai_practitioner", [None, "上田"])
async def test_naming_another_practitioner_after_the_today_offer_keeps_only_that_one(said, ai_practitioner):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _j58_offered(sessions, ids)
        parse = {**_AI_NO_PRACTITIONER, "practitioner": ai_practitioner}
        sent, _ = await _say_at(sessions, uid, _now(10, 16), said, parse)
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _found(state) == [(ids["ueda"], "15:00", 60)], _found(state)
    assert "上田" in text and "15:00" in text and "60分" in text, text
    assert "時田" not in text and "18:00" not in text, text
    assert state["draft"]["practitioner_id"] == ids["ueda"]


@pytest.mark.asyncio
async def test_naming_the_practitioner_again_with_minutes_while_confirming_one_slot_keeps_that_one_only():
    """案内が1つ（時田 16:10〜30分）の確認の途中で「上田先生で」：上田だけで、今日のうちに探し直す。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _j57_offered(sessions, ids)
        await _say_at(sessions, uid, _now(10, 16), "時田先生で30分で", _NOMINATE_TOKITA_30)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 17), "上田先生で", {**_AI_NO_PRACTITIONER, "duration_minutes": 30}
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" in text and "時田" not in text, text
    assert state["draft"]["practitioner_id"] == ids["ueda"]
    assert _no_tomorrow(text)


# ─── 名指しではない文では担当を動かさない ───


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["上田先生に聞きたいことがあります", "上田先生でも構いません", "上田先生はどんな方ですか？"])
@pytest.mark.parametrize("ai_practitioner", [None, "上田"])
async def test_a_sentence_that_does_not_name_the_practitioner_names_nobody(said, ai_practitioner):
    """担当の取り出し：AI が担当を返しても、名指しでない文では、だれも名指ししない。"""
    async with clinic() as (sessions, _ids):
        async with sessions() as db:
            found = await line_api._extract_requested_practitioner(db, said, {"practitioner": ai_practitioner})
    assert found is None


@pytest.mark.asyncio
async def test_a_sentence_that_does_not_name_the_practitioner_keeps_the_usual_one_in_the_today_offer():
    """今日の案内のあとに「上田先生でも構いません」（AI は新しい予約と読む）：指名にならず、案内の担当も変わらない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _j58_offered(sessions, ids)
        await _say_at(sessions, uid, _now(10, 16), "上田先生でも構いません", {**_AI_NO_PRACTITIONER, "practitioner": "上田"})
        state = await _state(sessions, uid)

    assert state["draft"].get("practitioner_id") == ids["tokita"], state["draft"]
    assert not state["draft"].get("practitioner_named")


# ─── 確認の途中で、AI が担当を返さない名指しを「はい」と読まない（J21） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["上田先生がいいです", "上田先生でお願いします", "上田さんで"])
async def test_naming_another_practitioner_at_the_usual_confirmation_is_not_read_as_yes(said):
    """いつもの（時田）の確認に「上田先生がいいです」（AI は担当を返さず、肯定と読む）：「はい」ではなく、担当の言い直し。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual"
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), said,
            {"intent": "other", "polarity": "affirmative", "has_reservation_intent": False},
        )
        state = await _state(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    text = _text(sent)
    assert state["draft"].get("practitioner_id") == ids["ueda"], (state["draft"], text)
    assert "上田" in text and "時田" not in text, text
    assert _on_the_day(booked) == []


# ─── いつもの を確かめたあと（［はい］）は名指しではない（CD48・CD32）：D16・D17・D18 のどの道でも別の担当も出す ───


@pytest.mark.asyncio
async def test_d17_after_the_usual_confirmation_another_practitioner_is_still_offered_with_the_asked_minutes():
    """いつもの の確認に［はい］のあと、「30分で」（担当は言わない）：時田の短縮と、上田の30分も出す（指名ではない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _j57_offered(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "30分でもだめですか？",
            {"intent": "question", "has_reservation_intent": False, "duration_minutes": 30},
        )
        state = await _state(sessions, uid)

    assert (ids["ueda"]) in {c["practitioner_id"] for c in _candidates(state)}, _found(state)
    assert any(c["practitioner_id"] == ids["tokita"] for c in _candidates(state)), _found(state)


@pytest.mark.asyncio
async def test_d17_after_naming_the_practitioner_the_next_minutes_change_keeps_that_one_only():
    """時田先生を指名したあと「やっぱり20分で」：時田だけ（上田を出さない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _j57_offered(sessions, ids)
        await _say_at(sessions, uid, _now(10, 16), "時田先生で30分で", _NOMINATE_TOKITA_30)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 17), "やっぱり20分で",
            {"intent": "new", "has_reservation_intent": True, "duration_minutes": 20},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert state["draft"]["practitioner_id"] == ids["tokita"]


@pytest.mark.asyncio
async def test_every_bookable_practitioner_is_listed_for_the_ai_even_without_any_day_off():
    """AI に渡す院の情報に、予約を受けられる施術者の名前が全員載る（休みの登録が無い人も）。

    載っていないと、AI が「その先生はリストにいない」と読んで、指名を返さない（2026-12-25 旅 J109）。
    """
    async with clinic() as (sessions, _ids):
        async with sessions() as db:
            context = await build_clinic_context(db)
    prompt = format_clinic_context_for_prompt(context)

    listed = next(line for line in prompt.splitlines() if line.startswith("予約を受けられる施術者:"))
    assert "上田" in listed and "時田" in listed, prompt


# ─── 部品の単体：名指しの見分け ───


@pytest.mark.parametrize(
    "text",
    [
        "上田先生がいいです",
        "上田先生で",
        "上田さんでお願いします",
        "上田にしてください",
        "上田先生に変えてください",
        "やっぱり上田先生を希望します",
        "上田先生の方がいいです",
        "上田先生指名で",
        "時田 先生でお願いします",
        # 名前と日時を「の」でつなぐ言い方（2026-12-25 本物の Gemini の旅 J109）
        "じゃあ上田先生の15時でお願いします",
        "上田先生の15時で",
        "上田さんの明日の15時がいいです",
        "上田先生の12/18の11時にしてください",
        "上田先生の明後日の10:30に変更してください",
        "上田先生の15時からお願いします",
        "上田先生の15時から予約したいです",
        "上田先生の15時で予約してください",
        "上田先生の15時で予約しておいてください",
        "上田先生の15時で予約していただけますか",
        "上田先生の15時で60分お願いしたいです",
        "上田先生の午後でお願いします",
        "上田先生の土曜日の15時頃でお願いします",
        "上田先生の15時の枠でお願いします",
        "上田先生の15時半を希望します",
    ],
)
def test_names_practitioner_detects_a_nomination(text):
    assert confirmation.names_practitioner(text, ["上田", "時田"]) is True


@pytest.mark.parametrize(
    "text",
    [
        "上田先生に聞きたいことがあります",
        "上田先生でも構いません",
        "上田先生ですか？",
        "上田先生はいますか",
        "上田先生は何時からですか",
        # 名前と日時があっても、すでにある予約の話・質問・断りは名指しではない
        "上田先生の15時の予約をキャンセルで",
        "上田先生の15時をキャンセルしたいです",
        "上田先生の15時を16時に変更してください",
        "上田先生の15時から16時の予約を取り消してください",
        "上田先生の15時で取ってある予約をやめたいです",
        "上田先生の15時で予約しているのですが",
        "上田先生の15時から予約したのですが",
        "上田先生の15時でお願いしていた者です",
        "上田先生の15時は行けません",
        "上田先生の15時じゃなくて16時で",
        "上田先生の15時でもいいです",
        "上田先生の15時で合ってますか？",
        "上田先生の15時でしたっけ",
        "上田先生の電話でお願いします",
        "今日の15時でお願いします",
        "はい",
        "",
    ],
)
def test_names_practitioner_ignores_sentences_that_do_not_nominate(text):
    assert confirmation.names_practitioner(text, ["上田", "時田"]) is False


def test_names_practitioner_matches_surname_and_full_name_parts():
    assert confirmation.names_practitioner("見本 上田先生で", ["見本 上田"]) is True
    assert confirmation.names_practitioner("上田先生で", ["見本 上田"]) is True
    assert confirmation.names_practitioner("上田先生で", []) is False


def test_read_answer_does_not_read_a_nomination_as_yes_even_when_the_ai_returns_no_practitioner():
    parse = {"intent": "other", "polarity": "affirmative"}
    assert confirmation.read_answer("上田先生がいいです", parse, practitioner_names=["上田"]) == confirmation.UNCLEAR
    assert confirmation.read_answer("はい", parse, practitioner_names=["上田"]) == confirmation.YES
    # いつものメニューの確認でも同じ。「いいです」だけでは はい と読まない（正解 Q36）
    assert (
        confirmation.read_answer("上田先生がいいです", parse, kind=confirmation.USUAL, practitioner_names=["上田"])
        == confirmation.UNCLEAR
    )


# ─── 変更の流れの途中（変更先の確認中）の名指し ───


@pytest.mark.asyncio
@pytest.mark.parametrize("said, ai_practitioner", [("上田先生がいいです", None), ("上田さんでお願いします", "上田")])
async def test_naming_another_practitioner_while_confirming_a_change_asks_again_with_that_practitioner(said, ai_practitioner):
    """変更先（時田 14:00）の確認中に「上田先生がいいです」：上田も 14:00 に空いていれば、上田の 14:00 で確認し直す
    （正誤表 P34 の A20・オーナーの判断 2026-12-16。2026-12-23 に、候補を並べ直す形から直した）。
    AI が担当を返さなくても同じ。予約表は［はい］まで動かさない。"""
    async with clinic() as (sessions, ids):
        day = _day()
        uid, patient_id = await _patient(sessions)
        menus = await _setup(sessions)
        await _reserve(sessions, patient_id, ids["tokita"], day, "16:30", 60, menus["muscle"], menus["self_pay_color"])
        sent = await send(sessions, uid, "14時に変更したい", {"intent": "change", "date": day.isoformat(), "time": "14:00"})
        assert (await _plain_state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
        sent = await send(
            sessions, uid, said,
            {"intent": "change", "practitioner": ai_practitioner, "polarity": "affirmative"},
        )
        state = await _plain_state(sessions, uid)
        booked = await _reservations(sessions, patient_id)

    assert state["mode"] == "autopilot_change_confirm", _text(sent)
    assert state["draft"].get("autopilot_change_practitioner_id") == ids["ueda"], _text(sent)
    assert "14:00" in _text(sent) and "上田" in _text(sent), _text(sent)
    assert [r.practitioner_id for r in booked] == [ids["tokita"]], "［はい］の前に予約表が動いた"


# ─── D16：いつもの を確かめたあと（［はい］）は、名指しではない（CD48・CD32） ───

_RIGHT_AWAY = "今日このあとすぐ60分お願いします"


async def _right_away_world(sessions, ids):
    """時田は 10:30〜11:15 の45分だけ、上田は 10:30〜12:00 が空き（最早は10:30）。"""
    uid, patient_id, _ = await _ready(sessions, ids)
    await _day_busy(sessions, ids["tokita"], ("10:30", "11:15"))
    await _day_busy(sessions, ids["ueda"], ("10:30", "12:00"))
    return uid, patient_id


@pytest.mark.asyncio
async def test_d16_after_the_usual_confirmation_both_the_usual_practitioners_45_and_anothers_60_are_offered():
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _right_away_world(sessions, ids)
        sent = await _ask(sessions, uid, _now(10, 15), _RIGHT_AWAY, _usual(None))
        state = await _state(sessions, uid)

    assert _found(state) == [(ids["tokita"], "10:30", 45), (ids["ueda"], "10:30", 60)], (_found(state), _text(sent))


@pytest.mark.asyncio
async def test_d16_naming_the_practitioner_in_the_same_message_offers_only_that_one():
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _right_away_world(sessions, ids)
        sent = await _ask(sessions, uid, _now(10, 15), "時田先生で" + _RIGHT_AWAY, _usual(None, practitioner="時田"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "45分" in text and "上田" not in text, text


@pytest.mark.asyncio
async def test_d16_naming_the_practitioner_after_the_both_offer_keeps_only_that_one():
    """このあとすぐの案内（時田45分・上田60分）のあとに「時田先生で」：時田の45分だけ。上田を取り下げる。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _right_away_world(sessions, ids)
        await _ask(sessions, uid, _now(10, 15), _RIGHT_AWAY, _usual(None))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "時田先生で", {**_AI_NO_PRACTITIONER, "practitioner": "時田"})
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    # 言い直しの時刻（10:16）から15分あとが最早になるので、時田の空き（〜11:15）は40分（10:35〜）。上田の60分は出さない
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:35" in text and "40分" in text, text
    assert state["draft"]["practitioner_id"] == ids["tokita"]


# ─── 点検で見つかった穴：D18・D16 の案内ではない、ふつうの今日の候補のあとの名指し ───


@pytest.mark.asyncio
async def test_naming_after_an_ordinary_afternoon_offer_searches_that_practitioner_in_the_window_not_the_right_away_shorter_fit():
    """「今日の午後」の候補（時田 14:00〜）のあとに「上田先生がいいです」：D16（このあとすぐ）の短縮の案内（10:35〜40分）に
    しない。午後の枠を、上田だけで探し直す（言われた分数・時間帯を守る）。"""
    from tests.test_line_shorten_real_db import _block

    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _block(sessions, ids["ueda"], TODAY, "11:15", "12:00")
        await _ask(sessions, uid, _now(10, 15), "今日の午後お願いします", _usual(None, constraints=["window:14:00-18:00"]))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "上田先生がいいです", {**_AI_NO_PRACTITIONER, "practitioner": "上田"}
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "adjusting", text
    assert [(c["practitioner_id"], c["start"]) for c in _candidates(state)] == [
        (ids["ueda"], "14:00"),
        (ids["ueda"], "15:00"),
        (ids["ueda"], "16:00"),
    ], text
    assert "10:35" not in text and "40分" not in text, text


def test_a_negation_or_a_question_is_not_a_nomination():
    names = ["見本 時田", "見本 上田"]
    for said in ("上田先生に変えないで", "上田先生がいいですか", "上田先生の方がいいですか？", "上田先生でなくてもいいです"):
        assert confirmation.nominated_name(said, names) is None, said
    for said in ("上田先生にします", "上田先生がいいです", "上田さんでお願いします"):
        assert confirmation.nominated_name(said, names) == "見本 上田", said


@pytest.mark.asyncio
async def test_naming_with_a_time_after_the_today_offer_confirms_that_time_as_before():
    """今日の案内（時田 18:00〜・上田 15:00〜）のあとに「上田先生で15時で」：探し直さず、上田 15:00〜60分の確認（はい／いいえ）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _j58_offered(sessions, ids)
        sent, _ = await _say_at(
            sessions,
            uid,
            _now(10, 16),
            "上田先生で15時で",
            {"intent": "new", "has_reservation_intent": True, "practitioner": "上田", "time": "15:00",
             "duration_minutes": 60, "date": TODAY.isoformat()},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_slot_confirm", text
    assert "15:00" in text and "上田" in text and "空きがございません" not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["じゃあ上田先生の15時でお願いします", "上田先生の15時がいいです"])
async def test_naming_the_practitioner_joined_to_the_time_books_that_practitioner_even_when_the_ai_misses_the_name(said):
    """「上田先生の15時で」：AI が担当を返さず、前回の担当の希望（ref_practitioner:previous）を補っても、上田の 15:00 を案内して、上田で予約が入る（正解 D8・A4）。

    本物の Gemini の旅 J109：指名が消えて「時田の空きがございません」と答え、時田の別の時刻を先に並べた（2026-12-25）。
    """
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _ready(sessions, ids)
        # 明日の 15:00 は時田が埋まっていて、上田は空いている
        await _day_busy(sessions, ids["tokita"], ("10:00", "15:00"), ("16:00", "20:00"), day=TOMORROW)
        await _ask(sessions, uid, _now(10, 15), "明日の15時に時田先生でお願いします", _named("15:00", date=TOMORROW.isoformat()))
        await _say_at(sessions, uid, _now(10, 16), "担当は誰でもかまいません", {**_AI_NO_PRACTITIONER, "constraints": ["duration:60"]})
        sent, _ = await _say_at(
            sessions,
            uid,
            _now(10, 17),
            said,
            # AI は、日付も今日と読み違えて返す（本物の結果の値）
            {**_AI_NO_PRACTITIONER, "time": "15:00", "date": TODAY.isoformat(),
             "constraints": ["ref_practitioner:previous"]},
        )
        text = _text(sent)
        found = [(c["practitioner_id"], c["start"]) for c in _candidates(await _state(sessions, uid))]
        assert found[0] == (ids["ueda"], "15:00") and {who for who, _start in found} == {ids["ueda"]}, (found, text)
        assert "時田" not in text and "空きがございません" not in text, text

        sent, _ = await _say_at(sessions, uid, _now(10, 18), "1番でお願いします", {**_AI_NO_PRACTITIONER, "intent": "other"})
        assert "15:00" in _text(sent) and "上田" in _text(sent), _text(sent)
        await _press_at(sessions, uid, _now(10, 19), sent, "はい")
        booked = [
            (r.practitioner_id, r.start_time.astimezone(JST).strftime("%H:%M"))
            for r in await _reservations(sessions, patient_id)
            if r.start_time.astimezone(JST).date() == TOMORROW
        ]

    assert booked == [(ids["ueda"], "15:00")]


@pytest.mark.asyncio
async def test_naming_the_practitioner_who_is_free_at_the_asked_time_does_not_say_that_time_is_taken():
    """今日の案内のあとに「上田先生にします」：上田の 15:00〜60分は空いているので、「空きがございません」とは書かない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _j58_offered(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "上田先生にします", {**_AI_NO_PRACTITIONER, "practitioner": "上田"}
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert _found(state) == [(ids["ueda"], "15:00", 60)], (_found(state), text)
    assert "空きがございません" not in text, text
