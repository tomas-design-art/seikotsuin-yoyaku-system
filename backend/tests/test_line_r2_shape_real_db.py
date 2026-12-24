"""今日このあとすぐの案内（D16）・15分より前の時刻（A96・CD23）・変更の確認中の条件の言い直し（CD53）を、本物の PostgreSQL で固定する。

オーナーの判断（2026-12-19）：
- D16：今日このあとすぐの予約で、言われた施術時間が最早の開始から次の予約までに収まらないときは、その開始時刻を伝えたうえで、
  収まる施術時間を案内して聞く。それより短い施術時間（30分・20分）でも可能なことも添える。
- D18・F13：今日の予約・今日への変更が取れないときは、今日のうちに取れる形を探して聞き返す。患者さんが別の日を言うまで、
  明日以降は案内しない。

Claude Code が決めたこと：
- CD23：15分より前の時刻を言われたら、その時刻は受けられないことを短く伝え、最早の開始を1つ案内して確認する（案内が確認を兼ねる・
  CD35）。最早の開始に言われた施術時間が収まらなければ D16。
- CD53：変更の確認中に条件を言い直されたときも、変更先が今日なら今日のうちで探す。
- 「このあとすぐ」と言われたら、AI が補った時刻（院の事実の最早をそのまま返す等）ではなく、最早の開始（A11）で進める。
  本物の結果 J43 では AI が最早の 10:30 を返し、15分より前ではない時刻として D16 が落ちた。

見るのは返信の文面と、予約ボード（reservations）と会話の状態。AI の読み取りは「正しく読めた」ときの値に固定する（Gemini は呼ばない）。
「いま」は 2026-12-22(火) 10:15 に固定する。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _get, _reserve, _setup
from tests.test_line_change_cancel_real_db import _patient, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import TODAY, _now, _press_at, _say_at, _set_state_at, _state
from tests.test_line_shorten_real_db import _booked
from tests.test_line_today_options_real_db import _ask, _candidates, _day_busy, _ready, _usual

TOMORROW = TODAY + timedelta(days=1)

# 旅 J43 の1通目：AI は、院の事実にある今日の最早（10:30）をそのまま時刻として返す（本物の結果の値）
_J43_PARSE = {
    "intent": "new",
    "has_reservation_intent": True,
    "menu_hint": "マッスルセラピー",
    "practitioner": "時田",
    "date": TODAY.isoformat(),
    "time": "10:30",
    "duration_minutes": 60,
    "constraints": ["asap", "duration:60", "ref_practitioner:previous"],
    "polarity": "affirmative",
    "confidence": "high",
}
_RIGHT_AWAY = "このあとすぐ60分いけますか？"
_SHORTER_HINT = ("30分", "20分")


async def _j43_world(sessions, ids, *, ueda_free: tuple[str, str] | None = None):
    """時田は 10:30〜11:15 の45分と、12:15 以降だけ空き。上田は終日埋まっている（ueda_free があればその間だけ空き）。"""
    uid, patient_id, _menus = await _ready(sessions, ids)
    await _day_busy(sessions, ids["tokita"], ("10:30", "11:15"), ("12:15", "14:00"))
    if ueda_free:
        await _day_busy(sessions, ids["ueda"], ueda_free)
    else:
        await _day_busy(sessions, ids["ueda"])
    return uid, patient_id


# ─── D16：いつもの確認を通しても、このあとすぐの案内になる ───


@pytest.mark.asyncio
async def test_d16_right_away_after_the_usual_confirmation_confirms_the_longest_that_fits_and_mentions_shorter_ones():
    """J43：「このあとすぐ60分」→ いつもの［はい］。最早は10:30、次の予約は11:15：45分なら可能・30分・20分でも可能・
    ご予約されますか、を1通で聞く（案内が確認を兼ねる・CD35）。60分の別の枠（12:15〜）は並べない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _j43_world(sessions, ids)
        sent = await _ask(sessions, uid, _now(10, 15), _RIGHT_AWAY, _J43_PARSE)
        state = await _state(sessions, uid)
        before = _booked(await _reservations(sessions, patient_id), TODAY)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:30" in text and "45分" in text, text
    assert all(word in text for word in _SHORTER_HINT) and "ご予約されますか" in text, text
    assert "12:15" not in text and "空きがございません" not in text, text
    assert before == [], "「はい」の前に予約は作らない"


@pytest.mark.asyncio
async def test_d16_right_away_after_the_usual_confirmation_yes_books_the_45_minutes():
    async with clinic() as (sessions, ids):
        uid, patient_id = await _j43_world(sessions, ids)
        sent = await _ask(sessions, uid, _now(10, 15), _RIGHT_AWAY, _J43_PARSE)
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        booked = _booked(await _reservations(sessions, patient_id), TODAY)

    assert booked == ["10:30-11:15"]


@pytest.mark.asyncio
async def test_d16_with_two_offers_the_shorter_length_and_the_smaller_ones_are_in_the_text():
    """時田は45分、上田は60分が入る（CD32）：ボタンは2つのまま、骨格の文に「45分の施術が可能・30分・20分でも」を入れる。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id = await _j43_world(sessions, ids, ueda_free=("10:30", "12:00"))
        sent = await _ask(sessions, uid, _now(10, 15), _RIGHT_AWAY, _J43_PARSE)
        state = await _state(sessions, uid)

    text = _text(sent)
    assert [(c["practitioner_id"], c["duration_minutes"]) for c in _candidates(state)] == [
        (ids["tokita"], 45), (ids["ueda"], 60)
    ], text
    assert "10:30〜でしたら" in text and "45分の施術が可能" in text, text
    assert all(word in text for word in _SHORTER_HINT), text


@pytest.mark.asyncio
async def test_d16_note_is_kept_when_the_today_options_take_the_turn_instead():
    """最早の開始（10:30）は時田が終日埋まりで入らず、11:00〜11:30 の30分だけ空く：今日の案内（D18）の形で出るときも、
    「このあとすぐ」には短縮の案内に、収まる最長と、より短い施術時間（20分）でも可能なことを入れる。「空きがございません」とは書かない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("11:00", "11:30"))
        await _day_busy(sessions, ids["ueda"])
        sent = await _ask(sessions, uid, _now(10, 15), _RIGHT_AWAY, _J43_PARSE)
        state = await _state(sessions, uid)

    text = _text(sent)
    assert [(c["start"], c["duration_minutes"]) for c in _candidates(state)] == [("11:00", 30)], text
    assert "30分の施術が可能" in text and "20分でも" in text, text
    assert "空きがございません" not in text, text


# ─── A96・CD23：15分より前の時刻 ───


@pytest.mark.asyncio
async def test_cd23_a_time_before_the_lead_is_declined_shortly_and_the_earliest_start_is_offered_as_one_confirmation():
    """10:15 に「今日の10時20分から60分」：10:20 は受けられないと短く伝え、最早の 10:30〜 を1つだけ案内して確認する。
    候補ボタン（最大3つ）を並べない。「空きがございません」「満席」とは言わない。「はい」で 10:30 から60分の予約になる。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _menus = await _ready(sessions, ids)
        sent = await _ask(
            sessions, uid, _now(10, 15), "今日の10時20分から60分でお願いします", _usual("10:20", practitioner="時田")
        )
        state = await _state(sessions, uid)
        before = _booked(await _reservations(sessions, patient_id), TODAY)
        await _press_at(sessions, uid, _now(10, 16), sent, "はい")
        after = _booked(await _reservations(sessions, patient_id), TODAY)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "10:20" in text and "承れません" in text and "10:30〜" in text and "60分" in text, text
    assert "ご予約されますか" in text, text
    assert not any(word in text for word in ("空きがございません", "満席", "いっぱい", "埋まって")), text
    assert _candidates(state) == [], "候補ボタンは並べない"
    assert before == [] and after == ["10:30-11:30"]


@pytest.mark.asyncio
async def test_cd23_when_the_asked_length_does_not_fit_the_earliest_start_it_is_d16():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("10:30", "11:15"), ("12:15", "14:00"))
        await _day_busy(sessions, ids["ueda"])
        sent = await _ask(
            sessions, uid, _now(10, 15), "今日の10時20分から60分でお願いします", _usual("10:20", practitioner="時田")
        )

    text = _text(sent)
    assert "10:20" in text and "10:30〜" in text and "45分の施術が可能" in text, text
    assert all(word in text for word in _SHORTER_HINT) and "ご予約されますか" in text, text


@pytest.mark.asyncio
async def test_cd23_the_time_after_a_candidate_offer_is_handled_the_same_way():
    """候補を見たあとに「10時20分は？」と言われた（候補の途中の別の時刻）：同じく、最早の開始を1つ案内して確認する。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await _ask(sessions, uid, _now(10, 15), "今日の午後お願いします", _usual(None, constraints=["window:14:00-18:00"]))
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "10時20分はどうですか？", {"intent": "new", "time": "10:20", "date": TODAY.isoformat()}
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] == "autopilot_booking_confirm", text
    assert "承れません" in text and "10:35〜" in text and "ご予約されますか" in text, text
    assert "空きがございません" not in text, text


# ─── CD53：変更の確認中の条件の言い直し ───


async def _change_confirm_today_3pm(sessions, ids):
    """明日10:00の予約を「今日の15時に」→ 時田15:00 の確認まで進めた状態。時田は今日 15:00〜16:00 だけ、上田は終日埋まっている。"""
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    own = await _reserve(
        sessions, patient_id, ids["tokita"], TOMORROW, "10:00", 60, menus["muscle"], menus["self_pay_color"]
    )
    await _set_state_at(
        sessions, uid, _now(10, 14), "autopilot_change_datetime", {"autopilot_change_reservation_id": own}
    )
    await _day_busy(sessions, ids["tokita"], ("15:00", "16:00"))
    await _day_busy(sessions, ids["ueda"])
    sent, _ = await _say_at(
        sessions, uid, _now(10, 15), "今日の15時に変更したいです",
        {"intent": "change", "has_reservation_intent": True, "date": TODAY.isoformat(), "time": "15:00"},
    )
    assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
    return uid, own


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "parse"),
    [
        ("上田先生がいいです", {"intent": "change", "practitioner": "上田"}),
        ("夜の遅い時間がいいです", {"intent": "change", "constraints": ["window:19:00-21:00"]}),
    ],
)
async def test_cd53_a_changed_condition_while_confirming_a_change_to_today_searches_only_today(said, parse):
    """変更先が今日のとき、条件の言い直し（担当の名指し・時間帯）で今日に枠が無くても、明日以降を探して案内しない。
    今日のうちに無いと伝え、ほかのお時間・日を聞く。今の予約は動かさない。"""
    async with clinic() as (sessions, ids):
        uid, own = await _change_confirm_today_3pm(sessions, ids)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), said, {"has_reservation_intent": True, **parse})
        state = await _state(sessions, uid)
        unmoved = await _get(sessions, own)

    text = _text(sent)
    assert "本日" in text and "枠がございません" in text, text
    if parse.get("practitioner"):
        assert parse["practitioner"] in text, f"だれの枠が無いかを言っていない（D14）: {text}"
    assert "明日" not in text and "12/23" not in text and "12月23日" not in text, text
    assert state["mode"] == "autopilot_change_datetime", state["mode"]
    assert state["draft"].get("autopilot_offered_slots") in (None, [])
    assert unmoved.start_time.astimezone(JST).date() == TOMORROW, "今の予約は動かさない"


@pytest.mark.asyncio
async def test_cd53_a_changed_condition_for_another_day_is_searched_normally():
    """別の日を言われたら、その日を探す（D19 と同じく、日を言われたらふだんの予約として進む）。"""
    async with clinic() as (sessions, ids):
        uid, own = await _change_confirm_today_3pm(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "明日の夜がいいです",
            {"intent": "change", "has_reservation_intent": True, "date": TOMORROW.isoformat(), "constraints": ["window:18:00-21:00"]},
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "本日はご案内できる枠がございません" not in text, text


# ─── 点検で足した境目：CD23 の担当・初回・0件 ───


@pytest.mark.asyncio
async def test_cd23_a_named_practitioner_who_cannot_take_the_earliest_start_is_never_swapped_for_another():
    """時田を名指しで 10:20 と言われ、最早の 10:30 は時田が埋まり・上田は空き：担当を勝手に変えない（A4・F2）。
    上田の確認を出さない（従来の候補の道に任せる）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("13:00", "14:30"))
        sent = await _ask(
            sessions, uid, _now(10, 15), "今日の10時20分から60分、時田先生でお願いします", _usual("10:20", practitioner="時田")
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert state["mode"] != "autopilot_booking_confirm", text
    assert "上田" not in text, text
    assert "12/23" not in text and "明日" not in text, text


@pytest.mark.asyncio
async def test_cd23_first_visit_keeps_60_minutes_in_the_earliest_start_confirmation():
    """初回の人（予約の履歴なし）は60分のまま（CD45）：10:20 は受けられないことを短く伝え、最早の 10:30〜60分を1つ確認する。"""
    from tests.test_line_change_buttons_real_db import _setup

    async with clinic() as (sessions, ids):
        uid, _patient_id = await _patient(sessions)
        await _setup(sessions)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "今日の10時20分から予約したいです", _usual("10:20", duration_minutes=None)
        )
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "承れません" in text and "10:30〜" in text and "60分" in text, text
    assert "30分の施術" not in text and "空きがございません" not in text, text
    assert state["mode"] != "waiting_datetime", state["mode"]


@pytest.mark.asyncio
async def test_cd23_nothing_free_today_does_not_crash_and_never_says_full():
    """今日は全員が終日埋まり：15分より前の時刻を言われても、止まらず、「満席」「いっぱい」と言わない（D9・CD25）。明日以降を案内しない（D18）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _menus = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"])
        await _day_busy(sessions, ids["ueda"])
        sent = await _ask(
            sessions, uid, _now(10, 15), "今日の10時20分から60分でお願いします", _usual("10:20")
        )

    text = _text(sent)
    assert text, "返事が出る"
    assert not any(word in text for word in ("満席", "いっぱい", "埋まって")), text
    assert "12/23" not in text and "明日" not in text, text
