"""LINE自動予約：LINE で受けるのは、受け取った日から90日先まで（正解 D20・CD64）を、本物の PostgreSQL で固定する。

決めごと：
- D20：3か月先（受け取った日から90日先）まで。それより先の日を言われたら、いつまで受けられるかを伝えて別の日を聞く。
- CD64：受け取った日を0日目として数え、90日目の日は受ける。候補にも90日より先は出さない。変更の移し先も同じ。
  すでに90日より先に入っている予約の、日付を変えない変更（時刻・分数・担当）と取消は受ける。
- 正誤表「90日より先の日・時期」：「来年の4月」「半年後」「夏ごろ」のような時期も同じ。取らず、確認にも候補にも出さない。

「いま」は 2026-12-24(木) 10:15。90日目は 2027-03-24(水)、91日目は 2027-03-25(木)。
AI の読み取りは揺れるので、日付を言い当てられないとき（null・今日・その月の1日）の値を並べて、どれでも同じになることを見る。
見るのは予約ボードと会話の状態。文は「いつまで受けるか」の日付だけを見る。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from app.config import settings
from app.services.line_facts import next_open_dates
from app.services.slot_scorer import build_candidates_over_days
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _reserve, _setup
from tests.test_line_change_cancel_real_db import _at, _book, _buttons, _patient, _reservation, clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import _press_at, _say_at, _set_state_at, _state, _tap_at
from tests.test_line_time_date_real_db import _received_at

NOW = datetime(2026, 12, 24, 10, 15, tzinfo=JST)
LAST = date(2027, 3, 24)  # 90日目（水）
BEYOND = date(2027, 3, 25)  # 91日目（木）
LAST_WORDS = "3/24(水)まで"

YES = {"intent": "other", "polarity": "affirmative", "has_reservation_intent": False}


def _wish(day: str | None, time_text: str | None = None, **extra) -> dict:
    parse = {"intent": "new", "date": day, "menu_name": "マッスルセラピー", "practitioner": "時田", "duration_minutes": 40, **extra}
    if time_text:
        parse["time"] = time_text
    return parse


def _bare(day: str | None, time_text: str | None = None, **extra) -> dict:
    """日時のほかに何も言っていない1通。"""
    return {"intent": "new", "date": day, "time": time_text, **extra}


async def _start(sessions, ids):
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    await _reserve(sessions, patient_id, ids["tokita"], date(2026, 12, 1), "10:00", 60, menus["muscle"], menus["self_pay_color"])
    return uid, patient_id, menus


async def _future(sessions, patient_id) -> list[str]:
    """いま（12/24）より先の、生きている予約の開始。"""
    return sorted(
        r.start_time.astimezone(JST).strftime("%Y-%m-%d %H:%M")
        for r in await _reservations(sessions, patient_id)
        if r.start_time > NOW and r.status == "CONFIRMED"
    )


def _offered_days(draft: dict) -> set[str]:
    rows = (draft.get("autopilot_offer") or {}).get("candidates") or []
    return {str(row.get("date")) for row in rows}


def _assert_told_the_last_day(sent, state) -> None:
    text = _text(sent)
    assert LAST_WORDS in text and "3か月先" in text, text
    assert "?" in text or "？" in text or "お知らせください" in text, f"別の日を聞いていない: {text}"
    assert state["mode"] not in {
        "autopilot_booking_confirm", "autopilot_slot_confirm", "autopilot_change_confirm", "autopilot_confirm_usual",
    }, (state["mode"], text)
    assert not (state["draft"] or {}).get("date"), state["draft"]
    assert not any((b.get("data") or "").startswith("action=pick") for b in _buttons(sent)), "候補のボタンは出さない"


# ─── 新しい予約：境目 ───


@pytest.mark.asyncio
async def test_the_90th_day_is_confirmed_and_booked():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, NOW, "3月24日の15時から40分、時田先生でお願いします", _wish(LAST.isoformat(), "15:00"))
        state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_booking_confirm", _text(sent)
        assert "3か月先" not in _text(sent)
        await _press_at(sessions, uid, NOW + timedelta(minutes=1), sent, "はい")
        booked = await _future(sessions, patient_id)
    assert booked == ["2027-03-24 15:00"]


@pytest.mark.asyncio
async def test_the_91st_day_is_not_taken_and_what_else_was_said_is_kept():
    """取らない・確認にも候補にも出さない。担当・分数・時刻は残り、別の日を言えばそのまま確認になる。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, NOW, "3月25日の15時から40分、上田先生でお願いします", _wish(BEYOND.isoformat(), "15:00", practitioner="上田"))
        refused = await _state(sessions, uid)
        _assert_told_the_last_day(sent, refused)
        assert refused["mode"] == "waiting_datetime"
        assert refused["draft"].get("time") == "15:00", refused["draft"]
        assert refused["draft"].get("duration_minutes") == 40, refused["draft"]

        sent, _ = await _say_at(sessions, uid, NOW, "3月24日でお願いします", _bare(LAST.isoformat()))
        state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_booking_confirm", _text(sent)
        assert "3/24(水)" in _text(sent) and "15:00" in _text(sent) and "15:40" in _text(sent) and "上田" in _text(sent), _text(sent)
        await _press_at(sessions, uid, NOW + timedelta(minutes=1), sent, "はい")
        booked = await _future(sessions, patient_id)
    assert booked == ["2027-03-24 15:00"]


@pytest.mark.asyncio
async def test_a_day_beyond_without_a_time_gets_no_candidates():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, NOW, "4月2日にマッスルセラピーをお願いします", _wish("2027-04-02"))
        _assert_told_the_last_day(sent, await _state(sessions, uid))
        assert _offered_days((await _state(sessions, uid))["draft"]) == set()
        assert await _future(sessions, patient_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "read_as"),
    [
        ("来年の4月に予約したいです", [None, "2027-04-01", "2026-12-24"]),
        ("来年の4月2日の15時でお願いします", ["2027-04-02", "2026-04-02", None]),
        ("半年後に予約をお願いします", [None, "2027-06-24", "2026-12-24"]),
        ("半年後の15時でお願いします", [None, "2027-06-24"]),
        ("夏ごろに予約したいです", [None, "2027-07-01", "2026-12-24"]),
        ("1年後の今日の15時でお願いします", ["2026-12-24", "2027-12-24", None]),
        ("4か月後の予約をお願いします", [None, "2027-04-24", "2026-12-28"]),
        ("5月ごろでお願いします", [None, "2027-05-01"]),
        ("2028年の1月10日でお願いします", ["2028-01-10", "2027-01-10"]),
    ],
)
async def test_a_season_or_far_period_is_answered_with_the_last_day(said, read_as):
    """「来年の4月」「半年後」「夏ごろ」「1年後の今日」。AI が今日やその月の1日を返しても、その日の予約にしない。"""
    for value in read_as:
        async with clinic() as (sessions, ids):
            uid, patient_id, _ = await _start(sessions, ids)
            sent, _ = await _say_at(sessions, uid, NOW, said, _wish(value, "15:00" if "15時" in said else None))
            state = await _state(sessions, uid)
            _assert_told_the_last_day(sent, state)
            assert state["mode"] == "waiting_datetime", (value, state["mode"])
            assert await _future(sessions, patient_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", ["2027-01-01", "2026-12-24", None])
@pytest.mark.parametrize("said", ["来年の1月に予約したいです", "1月ごろの15時でお願いします", "来月でお願いします", "春ごろにお願いします"])
async def test_a_period_partly_within_reach_asks_which_day(said, read_as):
    """受けられる日が入っている時期は、断らず、日も決めつけない（1月1日や今日にしない）。何日かを聞く。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, NOW, said, _wish(read_as, "15:00" if "15時" in said else None))
        state = await _state(sessions, uid)
        text = _text(sent)
        assert state["mode"] == "waiting_datetime", (state["mode"], text)
        assert not state["draft"].get("date"), state["draft"]
        assert "3か月先" not in text, text
        assert "日" in text, text
        assert await _future(sessions, patient_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["1月6日の15時でお願いします", "来年の1月6日の15時でお願いします"])
async def test_january_said_in_december_is_next_january(said):
    """年をまたぐ日付の読み（今の動き）を守る。「来年の1月」は1か月後のことで、1年後ではない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, NOW, said, _wish("2027-01-06", "15:00"))
        state = await _state(sessions, uid)
    assert state["mode"] == "autopilot_booking_confirm", _text(sent)
    assert "1/6(水)" in _text(sent)


@pytest.mark.asyncio
async def test_words_about_a_season_that_are_not_a_wish_do_not_refuse_the_said_day():
    """「夏に腰を痛めて」「4月に引っ越すので」は時期の希望ではない。言われた日で進む。"""
    for said in ("夏に腰を痛めたので、1月6日の15時でお願いします", "4月に引っ越すので、1月6日の15時でお願いします"):
        async with clinic() as (sessions, ids):
            uid, _patient_id, _ = await _start(sessions, ids)
            sent, _ = await _say_at(sessions, uid, NOW, said, _wish("2027-01-06", "15:00"))
            state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_booking_confirm", (said, _text(sent))


# ─── いつもの・前回と同じ・話の途中 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["いつものメニューで3月25日の15時にお願いします", "前回と同じで3月25日の15時にお願いします"])
async def test_the_usual_and_the_same_as_before_are_also_held_to_the_last_day(said):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(sessions, uid, NOW, said, _bare(BEYOND.isoformat(), "15:00", menu_hint="usual"))
        for _ in range(2):  # 「いつもの」の確認が先に出ても、そのあとの「はい」で91日目の確認にならない
            state = await _state(sessions, uid)
            if not state["mode"].startswith("autopilot_confirm"):
                break
            sent, _ = await _press_at(sessions, uid, NOW, sent, "はい")
        state = await _state(sessions, uid)
        _assert_told_the_last_day(sent, state)
        assert await _future(sessions, patient_id) == []


@pytest.mark.asyncio
async def test_a_day_beyond_said_while_candidates_are_shown_is_refused():
    """候補を見せている途中で「4月2日は？」。その日の候補を出さず、受けられる最後の日を伝える。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _say_at(sessions, uid, NOW, "1月6日の午後にマッスルセラピー40分", _wish("2027-01-06", constraints=["window:12:00-18:00"]))
        assert (await _state(sessions, uid))["mode"] == "adjusting"
        for said, parse in (
            ("4月2日はどうですか？", {"intent": "question", "date": "2027-04-02"}),
            ("やっぱり4月2日がいいです", _bare("2027-04-02")),
        ):
            sent, _ = await _say_at(sessions, uid, NOW, said, parse)
            state = await _state(sessions, uid)
            assert LAST_WORDS in _text(sent), (said, _text(sent))
            assert "2027-04-02" not in _offered_days(state["draft"])
            assert state["draft"].get("date") != "2027-04-02"
        assert await _future(sessions, patient_id) == []


@pytest.mark.asyncio
async def test_a_day_beyond_said_at_the_confirmation_is_refused():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _say_at(sessions, uid, NOW, "1月6日の15時から40分、時田先生で", _wish("2027-01-06", "15:00"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm"
        sent, _ = await _say_at(sessions, uid, NOW, "やっぱり3月25日にしてください", _bare(BEYOND.isoformat()))
        state = await _state(sessions, uid)
        _assert_told_the_last_day(sent, state)
        assert state["draft"].get("time") == "15:00", state["draft"]
        assert await _future(sessions, patient_id) == []


@pytest.mark.asyncio
async def test_asking_for_openings_on_a_day_beyond_shows_none_and_tells_the_last_day():
    """「4月2日は空いてますか」（正誤表 A35）。空きは案内しない。90日目の質問には答える。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        ask = {"intent": "question", "has_reservation_intent": False}
        sent, _ = await _say_at(sessions, uid, NOW, "4月2日は空いてますか？", {**ask, "date": "2027-04-02"})
        assert LAST_WORDS in _text(sent) and "09:00" not in _text(sent), _text(sent)
        sent, _ = await _say_at(sessions, uid, NOW, "3月24日は空いてますか？", {**ask, "date": LAST.isoformat()})
        assert "3か月先" not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_a_question_about_closed_days_in_a_far_month_is_not_refused():
    """休診日の質問は予約の話ではない。「3か月先まで」で断らない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        sent, _ = await _say_at(
            sessions, uid, NOW, "4月の休診日はいつですか？", {"intent": "question", "date": None, "has_reservation_intent": False},
        )
    assert "3か月先" not in _text(sent), _text(sent)


# ─── 候補を先の日へ広げる所 ───


@pytest.mark.asyncio
async def test_widening_the_search_never_goes_past_the_last_day():
    async with clinic() as (sessions, ids):
        await _start(sessions, ids)
        with _received_at(NOW):
            for day in (date(2027, 3, 23), LAST):  # どちらの担当も一日ふさがっている
                for who in ("tokita", "ueda"):
                    await _book(sessions, None, ids[who], day, "09:00", 720)
            async with sessions() as db:
                found = await build_candidates_over_days(db, date(2027, 3, 23), time(10, 0), 60, search_days=7)
                near = await build_candidates_over_days(db, date(2027, 3, 16), time(10, 0), 60, search_days=7)
                opened = await next_open_dates(db, date(2027, 3, 22))
                none_left = await next_open_dates(db, LAST)
    assert found == []
    assert near, "範囲の中では、今までどおり広げる"
    assert opened == ["2027-03-23", "2027-03-24"]
    assert none_left == []


# ─── 変更の移し先 ───


@pytest.mark.asyncio
async def test_a_change_is_not_moved_beyond_the_last_day_but_is_moved_to_it():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], date(2027, 1, 6), "13:00")
        for said, parse in (
            ("3月25日の15時に変更したいです", {"intent": "change", "date": BEYOND.isoformat(), "time": "15:00"}),
            ("予約を3月25日に変更したいです", {"intent": "change", "date": BEYOND.isoformat()}),
            ("来年の4月に変更したいです", {"intent": "change", "date": None}),
            ("4月2日の午後に変更できますか", {"intent": "change", "date": "2027-04-02", "constraints": ["window:12:00-18:00"]}),
        ):
            sent, _ = await _say_at(sessions, uid, NOW, said, parse)
            state = await _state(sessions, uid)
            _assert_told_the_last_day(sent, state)
            assert state["mode"] == "autopilot_change_datetime", (said, state["mode"])
            assert state["draft"].get("autopilot_change_reservation_id") == own
            assert not state["draft"].get("autopilot_change_start_time_iso")
            assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(date(2027, 1, 6), "13:00")
        sent, _ = await _say_at(sessions, uid, NOW, "3月24日の15時で", {"intent": "change", "date": LAST.isoformat(), "time": "15:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
        await _press_at(sessions, uid, NOW, sent, "はい")
        moved = await _reservation(sessions, own)
    assert moved.start_time.astimezone(JST) == _at(LAST, "15:00")


@pytest.mark.asyncio
async def test_a_day_beyond_said_at_the_change_confirmation_is_refused():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], date(2027, 1, 6), "13:00")
        await _say_at(sessions, uid, NOW, "1月7日の15時に変更したい", {"intent": "change", "date": "2027-01-07", "time": "15:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm"
        sent, _ = await _say_at(sessions, uid, NOW, "やっぱり3月25日で", {"intent": "change", "date": BEYOND.isoformat()})
        state = await _state(sessions, uid)
        _assert_told_the_last_day(sent, state)
        assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(date(2027, 1, 6), "13:00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, parse",
    [
        ("3月25日の15時に、上田先生で30分に変更したいです", {"date": BEYOND.isoformat(), "time": "15:00"}),
        ("来年の4月の15時に、上田先生で30分に変更したいです", {"date": None, "time": "15:00"}),
        ("来月の15時に、上田先生で30分に変更したいです", {"date": "2027-01-24", "time": "15:00"}),
        ("3月下旬の15時に、上田先生で30分に変更したいです", {"date": "2027-03-21", "time": "15:00"}),
    ],
)
async def test_what_was_said_besides_the_day_is_used_once_the_day_is_said(said, parse):
    """変更で日付だけを聞き直したとき（受ける期間より先・日の決まらない時期）、時刻・担当・分数を言い直させない（D20）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], date(2027, 1, 6), "13:00")
        sent, _ = await _say_at(sessions, uid, NOW, said, {"intent": "change", "practitioner": "上田", "duration_minutes": 30, **parse})
        state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_change_datetime", (state["mode"], _text(sent))
        assert "日" in _text(sent), _text(sent)
        sent, _ = await _say_at(sessions, uid, NOW, "3月24日でお願いします", {"intent": "change", "date": LAST.isoformat()})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
        await _press_at(sessions, uid, NOW, sent, "はい")
        moved = await _reservation(sessions, own)
    assert (moved.start_time.astimezone(JST), moved.end_time.astimezone(JST), moved.practitioner_id) == (
        _at(LAST, "15:00"), _at(LAST, "15:30"), ids["ueda"],
    )


@pytest.mark.asyncio
async def test_the_time_of_day_said_with_a_far_day_is_used_once_the_day_is_said():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _book(sessions, patient_id, ids["tokita"], date(2027, 1, 6), "13:00")
        sent, _ = await _say_at(sessions, uid, NOW, "4月2日の夕方に変更できますか", {"intent": "change", "date": "2027-04-02"})
        _assert_told_the_last_day(sent, await _state(sessions, uid))
        sent, _ = await _say_at(sessions, uid, NOW, "では3月24日で", {"intent": "change", "date": LAST.isoformat()})
        rows = (await _state(sessions, uid))["draft"]["autopilot_offer"]["candidates"]
        assert {row["date"] for row in rows} == {LAST.isoformat()}, _text(sent)
        assert all(row["start"] >= "15:00" for row in rows), rows


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", [None, "2027-02-01", "2027-01-07"])
async def test_a_month_said_at_a_confirmation_asks_which_day(read_as):
    """確認の途中の「やっぱり再来月で」。確認中の日のまま進めず、月の初めの日とも決めつけず、何日かを聞く。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        confirm, _ = await _say_at(sessions, uid, NOW, "1月7日の15時から40分、時田先生で", _wish("2027-01-07", "15:00"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(confirm)
        sent, _ = await _say_at(sessions, uid, NOW, "やっぱり再来月でお願いします", _bare(read_as))
        state = await _state(sessions, uid)
        assert state["mode"] == "waiting_datetime" and not state["draft"].get("date"), (state["mode"], _text(sent))
        assert "日" in _text(sent) and "3か月先" not in _text(sent), _text(sent)
        sent, _ = await _say_at(sessions, uid, NOW, "2月9日です", _bare("2027-02-09"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm", _text(sent)
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert await _future(sessions, patient_id) == ["2027-02-09 15:00"]


@pytest.mark.asyncio
async def test_a_month_said_at_the_change_confirmation_asks_which_day():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], date(2027, 1, 6), "13:00")
        await _say_at(sessions, uid, NOW, "1月7日の15時に変更したい", {"intent": "change", "date": "2027-01-07", "time": "15:00"})
        sent, _ = await _say_at(sessions, uid, NOW, "やっぱり再来月で", {"intent": "change", "date": "2027-02-24"})
        state = await _state(sessions, uid)
        assert state["mode"] == "autopilot_change_datetime" and "何日" in _text(sent), (state["mode"], _text(sent))
        sent, _ = await _say_at(sessions, uid, NOW, "2月9日です", {"intent": "new", "date": "2027-02-09"})
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(date(2027, 2, 9), "15:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["やっぱり再来月がいいです", "再来月の15時がいいです", "再来月の午後は空いてますか？"])
async def test_a_month_said_while_candidates_are_shown_asks_which_day(said):
    """候補を見せた日の15時・午後の話にしない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _say_at(sessions, uid, NOW, "1月7日にマッスルセラピー40分", _wish("2027-01-07"))
        assert (await _state(sessions, uid))["mode"] == "adjusting"
        parse = _bare("2027-02-01", "15:00" if "15時" in said else None)
        if "午後" in said:
            parse = {**parse, "intent": "question", "constraints": ["window:12:00-18:00"]}
        sent, _ = await _say_at(sessions, uid, NOW, said, parse)
        state = await _state(sessions, uid)
        assert state["mode"] == "waiting_datetime" and not state["draft"].get("date"), (state["mode"], _text(sent))
        assert "日" in _text(sent) and "1/7" not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_a_booking_already_beyond_can_change_its_time_and_be_cancelled_but_not_move_to_another_far_day():
    """電話などで先に入っている4/23の予約（120日目）。時刻・分数・担当の変更と取消は受ける。別の遠い日へは受けない。"""
    far = date(2027, 4, 23)
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], far, "13:00")

        sent, _ = await _say_at(sessions, uid, NOW, "4月23日の予約を4月22日の13時に変更したい", {
            "intent": "change", "date": "2027-04-22", "time": "13:00", "current_date": far.isoformat(),
        })
        _assert_told_the_last_day(sent, await _state(sessions, uid))

        sent, _ = await _say_at(sessions, uid, NOW, "では15時に変更できますか", {"intent": "change", "time": "15:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
        assert "3か月先" not in _text(sent)
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(far, "15:00")

        sent, _ = await _say_at(sessions, uid, NOW, "もっと早い時間に変更したいです", {"intent": "change", "constraints": ["earlier"]})
        offered = (await _state(sessions, uid))["draft"].get("autopilot_offer") or {}
        assert {c["date"] for c in offered.get("candidates") or []} == {far.isoformat()}, _text(sent)

        sent, _ = await _say_at(sessions, uid, NOW, "やっぱりキャンセルしてください", {"intent": "cancel"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_confirm", _text(sent)
        await _press_at(sessions, uid, NOW, sent, "はい")
        assert (await _reservation(sessions, own)).status == "CANCELLED"


@pytest.mark.asyncio
async def test_the_month_of_the_booking_to_change_is_not_read_as_a_destination():
    """「4月の予約を…」は、今ある予約を指す言葉。動かす先の時期とは読まない。取消の「4月の予約」も同じ。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], date(2027, 4, 23), "13:00")
        sent, _ = await _say_at(sessions, uid, NOW, "4月の予約を1月7日の15時に変更したい", {
            "intent": "change", "date": "2027-01-07", "time": "15:00",
        })
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm", _text(sent)
        await _say_at(sessions, uid, NOW, "やめておきます", {"intent": "other", "polarity": "negative"})
        sent, _ = await _say_at(sessions, uid, NOW, "4月の予約をキャンセルしたいです", {"intent": "cancel"})
        assert "3か月先" not in _text(sent), _text(sent)
        assert (await _state(sessions, uid))["mode"] == "autopilot_cancel_confirm", _text(sent)
        assert (await _reservation(sessions, own)).status == "CONFIRMED"


# ─── 「はい」・候補のボタンの時点 ───


@pytest.mark.asyncio
async def test_yes_does_not_book_a_day_that_is_beyond_at_that_moment(monkeypatch):
    """確認を出したあとに受ける期間が短くなった（または前の版の確認が残っていた）ときも、書く直前に見て取らない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        confirm, _ = await _say_at(sessions, uid, NOW, "3月24日の15時から40分、時田先生で", _wish(LAST.isoformat(), "15:00"))
        assert (await _state(sessions, uid))["mode"] == "autopilot_booking_confirm"
        monkeypatch.setattr(settings, "rpa_horizon_days", 89)
        sent, _ = await _press_at(sessions, uid, NOW, confirm, "はい")
        state = await _state(sessions, uid)
        assert await _future(sessions, patient_id) == [], _text(sent)
        assert "3/23(火)まで" in _text(sent), _text(sent)
        assert state["mode"] == "waiting_datetime" and not state["draft"].get("date"), state


@pytest.mark.asyncio
async def test_a_candidate_button_beyond_the_last_day_is_not_confirmed_nor_booked(monkeypatch):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        offered, _ = await _say_at(sessions, uid, NOW, "3月24日の午後にマッスルセラピー40分", _wish(LAST.isoformat(), constraints=["window:12:00-18:00"]))
        assert (await _state(sessions, uid))["mode"] == "adjusting", _text(offered)
        pick = next(b["data"] for b in _buttons(offered) if b.get("data"))
        confirm = await _tap_at(sessions, uid, NOW, pick)
        assert (await _state(sessions, uid))["mode"] == "autopilot_slot_confirm", _text(confirm)

        monkeypatch.setattr(settings, "rpa_horizon_days", 89)
        sent, _ = await _press_at(sessions, uid, NOW, confirm, "はい")
        assert await _future(sessions, patient_id) == [], _text(sent)
        assert "3/23(火)まで" in _text(sent), _text(sent)

        monkeypatch.setattr(settings, "rpa_horizon_days", 90)
        offered, _ = await _say_at(sessions, uid, NOW, "3月24日の午後で", _bare(LAST.isoformat(), constraints=["window:12:00-18:00"]))
        pick = next(b["data"] for b in _buttons(offered) if b.get("data"))
        monkeypatch.setattr(settings, "rpa_horizon_days", 89)
        sent = await _tap_at(sessions, uid, NOW, pick)
        assert (await _state(sessions, uid))["mode"] != "autopilot_slot_confirm", _text(sent)
        assert "3/23(火)まで" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_yes_does_not_move_a_booking_beyond_at_that_moment(monkeypatch):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        own = await _book(sessions, patient_id, ids["tokita"], date(2027, 1, 6), "13:00")
        confirm, _ = await _say_at(sessions, uid, NOW, "3月24日の15時に変更したい", {"intent": "change", "date": LAST.isoformat(), "time": "15:00"})
        assert (await _state(sessions, uid))["mode"] == "autopilot_change_confirm"
        monkeypatch.setattr(settings, "rpa_horizon_days", 89)
        sent, _ = await _press_at(sessions, uid, NOW, confirm, "はい")
        state = await _state(sessions, uid)
        assert (await _reservation(sessions, own)).start_time.astimezone(JST) == _at(date(2027, 1, 6), "13:00")
    assert "3/23(火)まで" in _text(sent), _text(sent)
    assert state["mode"] == "autopilot_change_datetime", state["mode"]


@pytest.mark.asyncio
async def test_a_draft_left_from_before_with_a_far_day_is_not_offered():
    """前の話の残りに91日目以降の日付があっても、時刻だけの返事で候補・確認に進まない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _start(sessions, ids)
        await _set_state_at(sessions, uid, NOW, "waiting_datetime", {
            "date": BEYOND.isoformat(), "menu_name": "マッスルセラピー", "menu_id": menus["muscle"],
            "duration_minutes": 60, "usual_confirmed": True,
        })
        sent, _ = await _say_at(sessions, uid, NOW, "15時でお願いします", _bare(None, "15:00"))
        _assert_told_the_last_day(sent, await _state(sessions, uid))
        assert await _future(sessions, patient_id) == []
