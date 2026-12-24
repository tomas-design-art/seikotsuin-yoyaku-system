"""LINE自動予約：受ける期間（D20・CD64）と時刻の読み（CD56）を直したことで、前は通っていた言い方が崩れないことを固定する。

点検で見つけた穴（2026-12-24）。決めごと：
- D13・D8：確認への「はい」は、その枠で取る。あいさつの「来月もよろしく」は、日の言い直しではない。
- D20：断るのは、90日より先の日を希望として言われたときだけ。「10月に手術した膝」「8月に来た者です」は希望の日ではない。
- X1・Q01・Q04：予約が2件以上のとき、本人が言った予約だけを動かす・取り消す。動かす先の時刻（「3時に」）や、
  電話してほしい時刻（「3時までに」）を、たまたま15時にある別の予約と読まない。
- CD56：「午後0時半」は 12:30。診療時間に合うほうで読むのは、0時台も同じ。

「いま」は 2026-12-24(木) 10:15。90日目は 2027-03-24(水)。
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.services import clock_reading, said_period
from app.utils.datetime_jst import JST
from tests.test_line_change_cancel_real_db import _book, _buttons, _reservation, clinic
from tests.test_line_clock_reading_real_db import BOOK, NOW, SATURDAY, TOMORROW, _confirmed_start, _say, _start
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_menu_real_db import _reservations
from tests.test_line_same_day_lead_real_db import _press_at

TODAY = date(2026, 12, 24)
LAST = date(2027, 3, 24)
OPEN = (9 * 60, 20 * 60)
YES = {"intent": "other", "polarity": "affirmative", "has_reservation_intent": False}
CHANGE = {"intent": "change"}
CANCEL = {"intent": "cancel"}


async def _future(sessions, patient_id) -> list[str]:
    return sorted(
        r.start_time.astimezone(JST).strftime("%m-%d %H:%M")
        for r in await _reservations(sessions, patient_id)
        if r.start_time > NOW and r.status == "CONFIRMED"
    )


async def _two_bookings(sessions, ids, patient_id) -> tuple[int, int]:
    """12/25(金) 10:00 と 12/26(土) 15:00。"""
    first = await _book(sessions, patient_id, ids["tokita"], TOMORROW, "10:00")
    second = await _book(sessions, patient_id, ids["tokita"], SATURDAY, "15:00")
    return getattr(first, "id", first), getattr(second, "id", second)


async def _confirm_tomorrow_at_3(sessions, uid) -> None:
    _, state, _ = await _say(
        sessions, uid, "明日の15時からマッスルセラピー40分、時田先生で", {**BOOK, "date": TOMORROW.isoformat(), "time": "15:00"}
    )
    assert state["mode"] == "autopilot_booking_confirm"


# ─── 時期の言葉：希望の日か、そうでないか ───


@pytest.mark.parametrize(
    "said",
    [
        # あいさつ
        "来月もよろしくお願いします", "来年度もよろしくお願いします", "来年はよろしくお願いします", "1月もよろしくお願いします",
        "来月もまたよろしくお願いいたします", "4月もどうぞ宜しくお願いします",
        # その時期にあったこと
        "10月に手術した膝を診てほしいです", "10月に手術した膝を診てほしいです。予約お願いします", "9月に骨折した足首を診てもらえますか",
        "8月に来た者です。また予約したいです", "8月に伺いました。また予約したいです", "夏に痛めた腰で予約したいです",
        "4月から通っている者ですが予約したいです", "10月に予約した田中ですが、空きありますか", "5月に産んだばかりですが予約できますか",
        "11月に作った回数券で予約できますか", "秋に転んだところを診てほしいです", "9月に診てもらって以来です。予約お願いします",
        "10月から腰が痛くて予約したいです", "10月から腰痛で予約したいです", "8月の事故のことで予約したいです",
        "10月、膝を手術しました。予約お願いします", "9月にお願いした田中です。予約お願いします",
        # 生まれた日・過ぎた日
        "2015年4月10日生まれの娘の予約をお願いします", "7月生まれの娘の予約をお願いします",
        # 期限（その月に来たいのではない）
        "4月までに予約したいです", "はい、4月までに何回か通いたいです", "夏までに治したいので予約したいです",
        # あいさつ・これからの話
        "来月またよろしくお願いします", "来月にまたよろしくお願いいたします",
        # 日付と曜日を続けて書いた「1/5月曜」の「5月」、「第一月曜」の「1月」は、月の名前ではない
        "1/5月曜の3時でお願いします", "第一月曜の3時でお願いします",
    ],
)
def test_words_that_are_not_the_wished_day(said):
    """読まなければ、日付は今までの読み取りのまま。決まらなければ日を聞き、決まれば90日の判定を必ず通る。"""
    assert said_period.said_period(said, TODAY) is None


@pytest.mark.parametrize(
    ("said", "first", "last"),
    [
        ("来月でお願いします", "2027-01-01", "2027-01-31"), ("来月も同じ時間でお願いします", "2027-01-01", "2027-01-31"),
        ("来月また予約したいです", "2027-01-01", "2027-01-31"), ("来月も予約したいです", "2027-01-01", "2027-01-31"),
        ("来月に入ったら予約お願いします", "2027-01-01", "2027-01-31"), ("来月の空いている日でお願いします", "2027-01-01", "2027-01-31"),
        ("来月から通いたいです", "2027-01-01", "2027-01-31"), ("来月、時田先生でお願いします", "2027-01-01", "2027-01-31"),
        ("4月から通いたいです", "2027-04-01", "2027-04-30"), ("4月の平日に予約したいです", "2027-04-01", "2027-04-30"),
        ("10月に予約したいです", "2027-10-01", "2027-10-31"), ("10月の予約をお願いします", "2027-10-01", "2027-10-31"),
        ("4月の中旬で", "2027-04-01", "2027-04-30"), ("5月のどこかでお願いします", "2027-05-01", "2027-05-31"),
        ("4月に時田先生でお願いします", "2027-04-01", "2027-04-30"), ("来年の4月に予約したいです", "2027-04-01", "2027-04-30"),
        ("1〜2月でお願いします", "2027-01-01", "2027-02-28"), ("1、2月でお願いします", "2027-01-01", "2027-02-28"),
        ("3〜4月で予約したいです", "2027-03-01", "2027-04-30"),
        ("10月に手術しました。4月に予約したいです", "2027-04-01", "2027-04-30"),
        ("来月にしてください", "2027-01-01", "2027-01-31"), ("来月にしてもらえますか", "2027-01-01", "2027-01-31"),
        ("来月に延期してもらえますか", "2027-01-01", "2027-01-31"), ("来月いけますか", "2027-01-01", "2027-01-31"),
        ("来月まで延ばしたいです", "2027-01-01", "2027-01-31"), ("4月まで延期したいです", "2027-04-01", "2027-04-30"),
        ("4月の分を予約したいです", "2027-04-01", "2027-04-30"), ("1月の三連休でお願いします", "2027-01-01", "2027-01-31"),
        ("4月から週1で通いたいです", "2027-04-01", "2027-04-30"), ("2月から3月で予約したいです", "2027-02-01", "2027-03-31"),
        ("1月2月でお願いします", "2027-01-01", "2027-02-28"), ("4月に次の予約も取りたいです", "2027-04-01", "2027-04-30"),
        ("夏ごろに予約したいです", "2027-06-01", "2027-08-31"), ("半年後に診てほしいです", "2027-06-24", "2027-06-24"),
    ],
)
def test_words_that_are_the_wished_period(said, first, last):
    period = said_period.said_period(said, TODAY)
    assert period is not None and (period.first.isoformat(), period.last.isoformat()) == (first, last), period


@pytest.mark.parametrize(
    ("said", "read_as", "expected"),
    [
        ("1月5日の3時でお願いします", "2026-01-05", "2027-01-05"),  # 12月に言う「1月5日」は来年
        ("1/5の3時でお願いします", "2026-01-05", "2027-01-05"),
        ("1月5日でお願いします", "2027-01-05", "2027-01-05"),
        # 90日より先になっても来年のその日。受ける期間の判定が、いつまで受けられるかを伝える
        ("4/1の3時でお願いします", "2026-04-01", "2027-04-01"), ("12/20の3時で", "2026-12-20", "2027-12-20"),
        ("20日の3時でお願いします", "2026-12-20", "2027-01-20"),  # 月を言わない日は、次に来るその日
        # 過ぎた日の話。希望の日にしない（来年の12月1日にもしない）
        ("12/1に伺った者です。また予約したいです", "2026-12-01", None), ("昨日電話した者です。予約したいです", "2026-12-23", None),
        ("はい。生年月日は1985年4月10日です", "1985-04-10", None), ("4月10日生まれの娘の予約です", "2026-04-10", None),
        ("この前の12/20はありがとうございました。予約したいです", "2026-12-20", None),
        # 期限の「4月までに」を、AI がその月の1日と読んだとき
        ("4月までに予約したいです", "2027-04-01", None),
    ],
)
def test_a_day_that_has_passed_is_never_the_wished_day(said, read_as, expected):
    parsed = said_period.settle_said_period(said, {"intent": "new", "date": read_as}, today=TODAY, last_day=LAST)
    assert parsed["date"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "read_as", "refused"),
    [
        ("4/1の3時でお願いします", "2026-04-01", True), ("12/20の3時でお願いします", "2026-12-20", True),
        ("4月までに予約したいです", "2027-04-01", False), ("昨日電話した者です。3時で予約したいです", "2026-12-23", False),
    ],
)
async def test_a_day_that_has_passed_is_not_confirmed(said, read_as, refused):
    """過ぎた日の確認を出さない。来年のその日なら、いつまで受けられるかを伝えて別の日を聞く。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, said, {**BOOK, "date": read_as, "time": "15:00" if "3時" in said else None})
        assert state["mode"] == "waiting_datetime" and not state["draft"].get("date"), (state, text)
        assert ("3か月先" in text) is refused, text


@pytest.mark.asyncio
async def test_the_day_to_change_to_that_has_passed_is_not_offered():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _book(sessions, patient_id, ids["tokita"], SATURDAY, "13:00")
        text, state, _ = await _say(sessions, uid, "予約を4/1の3時に変更したい", {**CHANGE, "date": "2026-04-01", "time": "15:00"})
        assert "3か月先" in text and state["mode"] == "autopilot_change_datetime", (state, text)
        assert await _future(sessions, patient_id) == ["12-26 13:00"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "parse", "moved_to"),
    [
        ("1/5の予約を4時に変更したい", {"date": "2026-01-05", "time": "16:00"}, "2027-01-05 16:00"),
        ("1/5の予約を4時に変更したい", {"current_date": "2026-01-05", "time": "16:00"}, "2027-01-05 16:00"),
        ("1月5日の予約を1月7日の4時に変更したい", {"current_date": "2026-01-05", "date": "2026-01-07", "time": "16:00"}, "2027-01-07 16:00"),
    ],
)
async def test_the_own_booking_in_the_new_year_read_as_the_old_year(said, parse, moved_to):
    """12月に「1/5の予約」と言えば、来年の1月5日。過ぎた1月5日への変更の確認を出さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        booked = await _book(sessions, patient_id, ids["tokita"], date(2027, 1, 5), "15:00")
        await _book(sessions, patient_id, ids["tokita"], SATURDAY, "13:00")
        text, state, _ = await _say(sessions, uid, said, {**CHANGE, **parse})
        if state["mode"] == "autopilot_change_select":
            text, state, _ = await _say(sessions, uid, "2番です", {"intent": "other"})
        assert (state["draft"] or {}).get("autopilot_change_reservation_id") == getattr(booked, "id", booked), text
        assert _confirmed_start(state) == moved_to, (state, text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    [
        "10月に手術した膝を診てほしいです。予約お願いします", "8月に来た者です。また予約したいです", "夏に痛めた腰で予約したいです",
        "4月から通っている者ですが予約したいです", "2015年4月10日生まれの娘の予約をお願いします",
    ],
)
async def test_what_happened_in_a_past_month_is_not_refused(said):
    """「3か月先まで」と断らず、過ぎた日の候補も出さない。希望の日を聞く。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, sent = await _say(sessions, uid, said, {"intent": "new", "date": None})
        assert "3か月先" not in text, text
        assert not (state["draft"] or {}).get("date"), (text, state["draft"])
        assert not any((b.get("data") or "").startswith("action=pick") for b in _buttons(sent)), text


# ─── 確認への「はい」に添えたあいさつ・これからの話（D13・D8） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    [
        "はい、お願いします。来月もよろしくお願いします", "はい。来年度もよろしくお願いします", "はい、お願いします。1月もよろしくお願いします",
        "お願いします。来年はよろしくお願いします", "はい、お願いします。来年もよろしくお願いします", "はい、お願いします。4月もよろしくお願いします",
        "はい、お願いします。また来月も予約します", "はい、お願いします。4月も予約したいです", "はい。来月も同じ時間でお願いしたいです",
        "はい、来月またよろしくお願いします", "はい、4月までに何回か通いたいです", "はい。1月になったらまた予約します",
        "はい。4月に次の予約も取りたいです", "はい。来月は空いてますか？", "はい、お願いします。4月の空きはありますか",
        "はい、来月分もお願いします",
    ],
)
async def test_yes_with_a_word_about_the_months_to_come_books_the_slot(said):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _confirm_tomorrow_at_3(sessions, uid)
        text, state, _ = await _say(sessions, uid, said, YES)
        assert await _future(sessions, patient_id) == ["12-25 15:00"], (state["mode"], text)


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["はい、お願いします。来月もよろしくお願いします", "はい、お願いします。また来月も予約します", "はい。4月も予約したいです"])
async def test_yes_to_a_change_with_a_word_about_the_months_to_come_moves_it(said):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _book(sessions, patient_id, ids["tokita"], SATURDAY, "13:00")
        _, state, _ = await _say(
            sessions, uid, "12/26の予約を1月7日の15時に変更したい", {**CHANGE, "date": "2027-01-07", "time": "15:00"}
        )
        assert state["mode"] == "autopilot_change_confirm"
        text, state, _ = await _say(sessions, uid, said, YES)
        assert await _future(sessions, patient_id) == ["01-07 15:00"], (state["mode"], text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    [
        "やっぱり来月でお願いします", "来月に変えてください", "はい、でもやっぱり来月がいいです", "来月にしてください", "来月にしてもらえますか",
        "来月に延期してもらえますか", "来月は空いてますか？",
    ],
)
async def test_a_month_instead_of_the_shown_day_still_withdraws_it(said):
    """あいさつを通すために、本当の言い直しまで「はい」にしない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _confirm_tomorrow_at_3(sessions, uid)
        text, state, _ = await _say(sessions, uid, said, {"intent": "new", "date": None})
        assert await _future(sessions, patient_id) == [], text
        assert state["mode"] == "waiting_datetime" and not state["draft"].get("date"), (state, text)


@pytest.mark.asyncio
@pytest.mark.parametrize(("said", "read_as"), [("三時半にしてください", "03:30"), ("三時半がいいです", "15:30"), ("3じはんにしてください", "03:30")])
async def test_the_time_restated_in_words_is_what_gets_confirmed(said, read_as):
    """漢数字・かなの言い直しも、確認し直した時刻で取る。見せた時刻（15:00）と、覚えた時刻（15:30）を食い違わせない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _confirm_tomorrow_at_3(sessions, uid)
        text, state, sent = await _say(sessions, uid, said, {"intent": "new", "time": read_as})
        assert state["mode"] == "autopilot_booking_confirm" and "15:30" in text and "15:00" not in text, (state, text)
        await _press_at(sessions, uid, NOW + timedelta(minutes=1), sent, "はい")
        assert await _future(sessions, patient_id) == ["12-25 15:30"]


# ─── 2件の予約のどちらか（X1・Q01・Q02・Q04） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "parse", "moved"),
    [
        ("10時の予約を3時に変更したい", {"current_time": "10:00", "time": "15:00"}, 0),
        ("10時の予約を3時に変更したい", {"time": "15:00"}, 0),
        ("10時の予約を3時に変更したい", {"time": "03:00"}, 0),
        ("10時の予約を15時に変更したい", {"time": "15:00"}, 0),
        ("10時の予約、3時以降にできますか", {"time": "15:00"}, 0),
        ("12/25の予約を3時に", {"date": "2026-12-25", "time": "15:00"}, 0),
        ("25日のを3時に", {"date": "2026-12-25", "time": "15:00"}, 0),
        ("明日の予約を3時にしてほしい", {"date": "2026-12-25", "time": "15:00"}, 0),
        ("3時の予約を10時にしてほしい", {"time": "10:00"}, 1),
        ("3時の予約を10時にしてほしい", {"current_time": "03:00", "time": "10:00"}, 1),
        ("3時のほうです", {"time": "03:00"}, 1),
        ("15時の予約です", {"time": "15:00"}, 1),
        ("2番を10時に", {"time": "10:00"}, 1),
        ("12/25のを1/7の3時に", {"date": "2027-01-07", "time": "15:00"}, 0),
        ("25日のを1月7日の15時に", {"date": "2027-01-07", "time": "15:00"}, 0),
        ("12/25のを1/8(金)の3時に", {"date": "2027-01-08", "time": "15:00"}, 0),
        ("12/25のを次の次の金曜の3時に", {"date": "2027-01-08", "time": "15:00"}, 0),
    ],
)
async def test_the_booking_named_in_the_change_list_is_the_one_that_moves(said, parse, moved):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        booked = await _two_bookings(sessions, ids, patient_id)
        _, state, _ = await _say(sessions, uid, "予約を変更したいです", CHANGE)
        assert state["mode"] == "autopilot_change_select"
        text, state, _ = await _say(sessions, uid, said, {**CHANGE, **parse})
        assert (state["draft"] or {}).get("autopilot_change_reservation_id") == booked[moved], (state["mode"], text)
        if moved == 0:  # 動かす先の15時は、同じ文で言われている。聞き直さない（Q02・Q14）
            day = parse.get("date") or "2026-12-25"
            assert _confirmed_start(state) == f"{day} 15:00" or "3時以降" in said, (state["mode"], text)
        elif parse["time"] == "10:00":
            assert _confirmed_start(state) == "2026-12-26 10:00", (state["mode"], text)
        else:  # 予約を選んだだけ。15時を動かす先と読まない
            assert state["mode"] == "autopilot_change_datetime", (state["mode"], text)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", ["15:30", "03:30"])
async def test_half_past_three_is_not_the_three_oclock_booking(read_as):
    """「12/25のを12/28の3時半に」。15:00 の予約のことと読んで、どちらの予約かを聞き直さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        first, _second = await _two_bookings(sessions, ids, patient_id)
        await _say(sessions, uid, "予約を変更したいです", CHANGE)
        text, state, _ = await _say(
            sessions, uid, "12/25のを12/28の3時半に", {**CHANGE, "date": "2026-12-28", "time": read_as}
        )
        assert state["draft"].get("autopilot_change_reservation_id") == first, (state["mode"], text)
        assert _confirmed_start(state) == "2026-12-28 15:30", (state, text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "day"),
    [("明日のを明後日の10時に", "2026-12-26"), ("12/25のを1/7の10時に", "2027-01-07"), ("12/25の10時のを1/7の10時に", "2027-01-07")],
)
async def test_the_time_to_move_to_is_kept_when_it_is_the_same_as_now(said, day):
    """10時の予約を、別の日の10時へ。動かす先の10時を、元の予約の時刻の言い直しと読んで捨てない（Q02・Q14）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        first, _second = await _two_bookings(sessions, ids, patient_id)
        await _say(sessions, uid, "予約を変更したいです", CHANGE)
        text, state, _ = await _say(sessions, uid, said, {**CHANGE, "date": day, "time": "10:00"})
        assert state["draft"].get("autopilot_change_reservation_id") == first, (state["mode"], text)
        assert _confirmed_start(state) == f"{day} 10:00", (state["mode"], text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "parse"),
    [
        ("1/7の10時に", {"date": "2027-01-07", "time": "10:00"}),
        ("1/7の3時に", {"date": "2027-01-07", "time": "03:00"}),
        ("12/27の3時の予約を4時に", {"date": "2026-12-27", "time": "16:00"}),
        ("来週の月曜の3時に", {"date": "2026-12-28", "time": "15:00"}),
        ("来週の土曜の3時に", {"date": "2027-01-02", "time": "15:00"}),
    ],
)
async def test_the_time_on_another_day_does_not_pick_a_booking(said, parse):
    """予約の日ではない日の10時・3時。たまたま同じ時刻の、別の日の予約を選んだことにしない（X1・Q02）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        first, _second = await _two_bookings(sessions, ids, patient_id)
        await _say(sessions, uid, "予約を変更したいです", CHANGE)
        text, state, _ = await _say(sessions, uid, said, {**CHANGE, **parse})
        assert state["mode"] == "autopilot_change_select", (state["mode"], text)
        if "予約" in said:
            return
        text, state, _ = await _say(sessions, uid, "1番です", {"intent": "other"})
        assert state["draft"].get("autopilot_change_reservation_id") == first
        hour = "10:00" if "10時" in said else "15:00"
        assert _confirmed_start(state) == f"{parse['date']} {hour}", (state, text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "parse", "asked"),
    [
        ("1/7の3時のをキャンセル", {"date": "2027-01-07", "time": "15:00"}, None),
        ("12/27の3時の予約をキャンセル", {"date": "2026-12-27", "time": "03:00"}, None),
        ("月曜の3時のをキャンセル", {"date": "2026-12-28", "time": "15:00"}, None),
        ("明日の3時のをキャンセル", {"date": "2026-12-25", "time": "15:00"}, None),
        ("3時半の予約をキャンセル", {"time": "15:30"}, None),
        ("来週の土曜の3時のをキャンセル", {"date": "2027-01-02", "time": "15:00"}, None),
        ("再来週土曜3時のをキャンセル", {"date": "2027-01-09", "time": "03:00"}, None),
        ("今週の土曜の3時のをキャンセル", {"date": "2026-12-26", "time": "15:00"}, "12/26"),
        ("12/26の3時のをキャンセル", {"date": "2026-12-26", "time": "15:00"}, "12/26"),
        ("26日の3時のをキャンセル", {"date": "2026-12-26", "time": "03:00"}, "12/26"),
        ("明後日の3時のをキャンセル", {"date": "2026-12-26", "time": "15:00"}, "12/26"),
        ("土曜の3時のをキャンセル", {"date": "2026-12-26", "time": "15:00"}, "12/26"),
        ("3時の予約をキャンセル", {"time": "03:00"}, "12/26"),
        ("金曜の10時のをキャンセル", {"date": "2026-12-25", "time": "10:00"}, "12/25"),
    ],
)
async def test_the_time_on_another_day_does_not_cancel_a_booking(said, parse, asked):
    """予約の無い日の3時を、別の日の15時の予約の取消にしない。当たる予約が無ければ、どれかを聞く（X1・Q04）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _two_bookings(sessions, ids, patient_id)
        await _say(sessions, uid, "予約をキャンセルしたいです", CANCEL)
        text, state, _ = await _say(sessions, uid, said, {**CANCEL, **parse})
        if asked is None:
            assert state["mode"] == "autopilot_cancel_select", (state["mode"], text)
        else:
            shown = [day for day in ("12/25", "12/26") if day in text]
            assert state["mode"] == "autopilot_cancel_confirm" and shown == [asked], (state["mode"], text)


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["12/20の予約を4時に", "20日の予約を4時に変更したい"])
async def test_a_booking_named_by_a_day_that_has_passed_is_not_moved_to_that_day(said):
    """予約は 1/5 だけ。過ぎた12/20 を、動かす先として確認しない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _book(sessions, patient_id, ids["tokita"], date(2027, 1, 5), "15:00")
        text, state, _ = await _say(sessions, uid, said, {**CHANGE, "date": "2026-12-20", "time": "16:00"})
        assert "12/20" not in text and not (_confirmed_start(state) or "9").startswith("2026-12-20"), (state, text)
        assert await _future(sessions, patient_id) == ["01-05 15:00"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", ["15:00", "03:00"])
async def test_only_the_time_to_move_to_does_not_pick_a_booking(read_as):
    """「3時に変更したい」は動かす先。15時の予約のことと読まず、どちらかを聞く。言われた時刻は覚えておく（Q02）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        first, _second = await _two_bookings(sessions, ids, patient_id)
        await _say(sessions, uid, "予約を変更したいです", CHANGE)
        text, state, _ = await _say(sessions, uid, "3時に変更したい", {**CHANGE, "time": read_as})
        assert state["mode"] == "autopilot_change_select", text
        text, state, _ = await _say(sessions, uid, "1番です", {"intent": "other"})
        assert state["draft"].get("autopilot_change_reservation_id") == first
        assert _confirmed_start(state) == "2026-12-25 15:00", (state, text)


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize(
    ("said", "parse", "kept"),
    [
        ("両方キャンセルで。3時までに電話ください", {}, []),
        ("両方キャンセルでお願いします。3時ごろ電話します", {}, []),
        ("10時の予約をキャンセルで。3時に電話ください", {"time": "10:00"}, ["12-26 15:00"]),
        ("3時の予約をキャンセルで。10時までに電話ください", {"time": "03:00"}, ["12-25 10:00"]),
    ],
)
async def test_the_time_to_call_does_not_change_what_is_cancelled(said, parse, kept, listed):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _two_bookings(sessions, ids, patient_id)
        if listed:
            await _say(sessions, uid, "予約をキャンセルしたいです", CANCEL)
        text, state, sent = await _say(sessions, uid, said, {**CANCEL, **parse})
        if state["mode"] == "autopilot_cancel_select":
            assert not listed and kept, text  # 入口の1件の名指しは、今までどおり一覧で確かめる
            return
        assert state["mode"] == "autopilot_cancel_confirm", text
        await _press_at(sessions, uid, NOW + timedelta(minutes=1), sent, "はい")
        assert await _future(sessions, patient_id) == kept, text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ("2番で", ["12-25 10:00"]),
        ("1番ではなく2番", ["12-25 10:00"]),
        ("1番の予約は残して2番をキャンセル", ["12-25 10:00"]),
        ("1番はそのままで2番", ["12-25 10:00"]),
        ("1番と2番", None),
        ("1番はキャンセルしないで", None),
        ("1番は行きます", None),
    ],
)
async def test_the_number_to_keep_is_not_the_one_to_cancel(said, kept):
    """残すと言った番号の取消を確認しない。どれを取り消すかが1つに決まらなければ、決めつけない（kept が None）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        first, second = await _two_bookings(sessions, ids, patient_id)
        await _say(sessions, uid, "予約をキャンセルしたいです", CANCEL)
        text, state, sent = await _say(sessions, uid, said, CANCEL if "キャンセル" in said else {"intent": "other"})
        if kept is None:
            asked = set((state["draft"] or {}).get("autopilot_cancel_asked", {}).get("ids") or [])
            assert state["mode"] != "autopilot_cancel_confirm" or "12/25" not in text or "12/26" in text, (asked, text)
            return
        assert state["mode"] == "autopilot_cancel_confirm", text
        await _press_at(sessions, uid, NOW + timedelta(minutes=1), sent, "はい")
        assert await _future(sessions, patient_id) == kept, text


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [{"time": "15:00"}, {"time": "03:00"}, {"current_time": "10:00", "time": "03:00"}])
async def test_the_time_to_move_to_is_kept_while_asking_which_booking(parse):
    """最初の1通で「10時の予約を3時に変更したい」。どの予約かを確かめたあと、動かす先を聞き直さない（Q02・Q31）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        first, _second = await _two_bookings(sessions, ids, patient_id)
        text, state, _ = await _say(sessions, uid, "10時の予約を3時に変更したい", {**CHANGE, **parse})
        if state["mode"] == "autopilot_change_select":
            text, state, _ = await _say(sessions, uid, "1番です", {"intent": "other"})
        assert state["draft"].get("autopilot_change_reservation_id") == first, (state, text)
        assert _confirmed_start(state) == "2026-12-25 15:00", (state, text)


# ─── 時刻の期限・長さ・英語（CD56） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", ["03:00", "15:00"])
async def test_the_time_to_be_done_by_is_not_the_start(read_as):
    """「3時までに終わりたい」を、3時に始まる予約の確認にしない。3時までに終わる枠を出す。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(
            sessions, uid, "明日、3時までに終わりたいです", {**BOOK, "date": TOMORROW.isoformat(), "time": read_as}
        )
        assert state["mode"] == "adjusting" and "15:00〜" not in text and "03:00" not in text, (state["mode"], text)


READ_END = [{"time": "16:00"}, {"time": "04:00"}, {"constraints": ["end_by:16:00"]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", READ_END)
@pytest.mark.parametrize("said", ["4時までに終わりますか？", "4時までに終わりたいです", "はい、4時までに終わるなら"])
async def test_the_shown_slot_that_ends_in_time_is_not_withdrawn(said, read_as):
    """確認中の 15:00〜15:40 は、4時までに終わる。取り下げて、ほかの枠を並べない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _confirm_tomorrow_at_3(sessions, uid)
        parse = YES if said.startswith("はい") else {"intent": "question"} if "？" in said else {"intent": "new"}
        text, state, _ = await _say(sessions, uid, said, {**parse, **read_as})
        if said.startswith("はい"):
            assert await _future(sessions, patient_id) == ["12-25 15:00"], (state["mode"], text)
        else:
            assert state["mode"] == "autopilot_booking_confirm" and "15:00〜15:40" in text, (state["mode"], text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "parse"),
    [
        ("4時までに出たいので早い時間にしてください", {"constraints": ["end_by:16:00"]}),
        ("4時までに出たいので早い時間にしてください", {"time": "16:00"}),
        ("4時までに終わりたいので、もう少し早くできますか", {"constraints": ["end_by:16:00"]}),
    ],
)
async def test_an_earlier_time_asked_with_the_end_is_looked_for(said, parse):
    """15:00〜15:40 は4時までに終わるが、もっと早い枠を頼まれている。同じ確認を出し直さない（F12・A27）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        await _confirm_tomorrow_at_3(sessions, uid)
        text, state, _ = await _say(sessions, uid, said, {"intent": "new", **parse})
        assert state["mode"] == "adjusting" and "15:00〜" not in text, (state["mode"], text)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", READ_END)
@pytest.mark.parametrize(
    ("said", "start"), [("4時までに終わるよう30分早めてください", "14:30"), ("30分早めなくても4時までに終わりますか？", "15:00")]
)
async def test_the_shift_asked_with_the_end_is_the_one_that_counts(said, start, read_as):
    """ずらす量を言われていれば、ずらした枠を確かめる。ずらさなくてよいなら、今の枠のまま（A19・D8）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        await _confirm_tomorrow_at_3(sessions, uid)
        text, state, _ = await _say(sessions, uid, said, {"intent": "new", **read_as})
        assert state["mode"] == "autopilot_booking_confirm" and f"{start}〜" in text, (state["mode"], text)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", READ_END)
@pytest.mark.parametrize(("said", "minutes"), [("60分で4時までに終わりますか？", 60), ("30分なら4時までに終わりますか？", 30)])
async def test_the_minutes_and_the_end_asked_together_do_not_end_the_talk(said, minutes, read_as):
    """確認中の枠について、分数と終わりの時刻を聞かれた。「最初からやり直してください」で会話を捨てない（D17・CD42）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        await _confirm_tomorrow_at_3(sessions, uid)
        text, state, _ = await _say(sessions, uid, said, {"intent": "question", "duration_minutes": minutes, **read_as})
        assert state["mode"] in {"autopilot_booking_confirm", "adjusting"}, (state["mode"], text)
        assert state["draft"].get("duration_minutes") == minutes and "16:00〜" not in text, (state, text)


@pytest.mark.asyncio
async def test_the_shown_slot_that_ends_too_late_is_replaced():
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        await _confirm_tomorrow_at_3(sessions, uid)
        text, state, _ = await _say(sessions, uid, "はい、でも3時半までに終わりたいです", {**YES, "time": "15:30"})
        assert state["mode"] == "adjusting" and "15:00〜" not in text and "15:30〜" not in text, (state["mode"], text)
        assert await _future(sessions, patient_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["明日の早い時間でお願いします", "明日、始発で行きます。予約お願いします"])
async def test_an_early_time_not_said_as_a_number_does_not_become_the_evening(said):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, said, {**BOOK, "date": TOMORROW.isoformat(), "time": "06:00"})
        assert "18:00" not in text and (state["draft"] or {}).get("time") != "18:00", (state, text)


@pytest.mark.parametrize(
    ("said", "read_as"), [("3時間後に変更したい", "03:00"), ("1時間半後ろにずらしたい", "01:30"), ("午後に2時間でお願いします", "02:00")]
)
def test_a_length_read_as_a_time_before_opening_is_dropped(said, read_as):
    assert clock_reading.is_only_a_length(said, read_as)


@pytest.mark.parametrize(("said", "read_as"), [("3時間後に行きたいです", "13:15"), ("1時間遅らせたい", "16:00"), ("3時間後にお願いします", "15:00")])
def test_a_time_counted_from_a_length_is_kept(said, read_as):
    assert not clock_reading.is_only_a_length(said, read_as)


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["Tomorrow at half past 3 please", "Tomorrow at half past three please", "3:30 tomorrow please"])
@pytest.mark.parametrize("read_as", ["03:30", "15:30"])
async def test_half_past_three_in_english(said, read_as):
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _start(sessions, ids)
        text, state, _ = await _say(sessions, uid, said, {**BOOK, "date": TOMORROW.isoformat(), "time": read_as})
        assert state["mode"] == "autopilot_booking_confirm" and "15:30" in text, (state["mode"], text)


# ─── 0時台・夜の12時（CD56） ───


@pytest.mark.parametrize(
    ("said", "read_as", "expected"),
    [
        ("午後0時半", "12:30", "12:30"), ("午後0時半", "00:30", "12:30"), ("0時半", "12:30", "12:30"), ("0時半", "00:30", "12:30"),
        ("午後0時", "00:00", "12:00"), ("午前0時", "00:00", "00:00"), ("夜の12時", "00:00", "00:00"), ("夜0時", "00:00", "00:00"),
        ("昼の12時半", "12:30", "12:30"), ("12時", "12:00", "12:00"), ("24時", "00:00", "00:00"),
        ("3じでお願いします", "03:00", "15:00"), ("3じはんで", "03:30", "15:30"),
    ],
)
def test_the_hours_around_twelve(said, read_as, expected):
    assert (clock_reading.as_said(said, read_as, OPEN) or read_as) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["明日の午後0時半でお願いします", "明日の0時半でお願いします"])
@pytest.mark.parametrize("read_as", ["12:30", "00:30"])
async def test_half_past_twelve_is_confirmed_as_1230(said, read_as):
    async with clinic() as (sessions, ids):
        uid, patient_id, _ = await _start(sessions, ids)
        text, state, sent = await _say(sessions, uid, said, {**BOOK, "date": TOMORROW.isoformat(), "time": read_as})
        assert state["mode"] == "autopilot_booking_confirm" and "12:30" in text, (state["mode"], text)
        await _press_at(sessions, uid, NOW + timedelta(minutes=1), sent, "はい")
        assert await _future(sessions, patient_id) == ["12-25 12:30"]
