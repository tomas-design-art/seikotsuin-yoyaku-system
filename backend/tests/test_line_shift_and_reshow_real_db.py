"""LINE自動予約：開始をずらす文・別の時間を頼む文・早く着く連絡と、料金や別の質問のあとの出し直しを、
本物の PostgreSQL と実際のメッセージ処理で固定する。

決めごと：
  - 1通に2つ以上の内容があれば、全部を反映した確認を1回だけ出す（Q14）。ずらす量はコードが計算し、
    施術時間は言われない限り変えない（F9）。確認の途中の言い直しは、言われた項目だけ差し替える（Q12・Q23）
  - 「もっと早い／遅い時間」は、もう見せた候補をくり返さず、その先を出す。無ければ事実を伝えて聞き直す（F12・Q39・Q20）
  - 早く着く連絡は、予約・変更の依頼ではなく、ただの連絡として受ける（I4 と同じ役目）
  - 料金・別の質問・画像のあとは、今の質問・確認・候補・入口のボタンをそのまま出し直す（Q27・B6・Q32・I6）
  - 料金は決まった文だけ。あとから連絡する・スタッフが返す、とは約束しない（B6・A10・I3・CD59・CD74）
"""
from __future__ import annotations

import pytest

from app.api import line
from tests.test_line_change_buttons_real_db import _reserve
from tests.test_line_change_cancel_real_db import (
    UEDA,
    _at,
    _buttons,
    _day,
    _patient,
    clinic,
)
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_e2e_findings_real_db import _usual_patient
from tests.test_line_menu_real_db import _reservations
from tests.test_line_non_text_events_real_db import (
    _saved,
    _forget_recent_messages,  # noqa: F401  （重複除けの記録を、テストごとに空にする）
)

CHANGE = {"intent": "change"}
NEW = {"intent": "new"}
OTHER = {"intent": "other", "has_reservation_intent": False}
QUESTION = {"intent": "question", "has_reservation_intent": False}
YES_NO = ["はい", "いいえ"]


def _labels(sent) -> list[str]:
    return [button.get("label") or "" for button in _buttons(sent)]


def _pending(saved) -> tuple[str, str, int]:
    """確認を待っている変更先（開始・終了・担当の番号）。"""
    draft = saved["draft"]
    return (
        draft["autopilot_change_start_time_iso"][11:16],
        draft["autopilot_change_end_time_iso"][11:16],
        draft["autopilot_change_practitioner_id"],
    )


async def _one_booking(sessions, ids, *, who="tokita", start="13:00", minutes=60, offset=5):
    """いつもの内容がある患者さんの、これからの予約1件。"""
    uid, patient_id, menus = await _usual_patient(sessions, ids)
    reservation_id = await _reserve(
        sessions, patient_id, ids[who], _day(offset), start, minutes, menus["muscle"], menus["self_pay_color"]
    )
    return uid, patient_id, reservation_id, menus


async def _confirming_new(sessions, ids, start="15:00"):
    """いつもの内容がある患者さんの、新しい予約の最終確認の途中（60分・時田）。"""
    uid, patient_id, _menus = await _usual_patient(sessions, ids)
    day = _day(5)
    sent, _ = await say(
        sessions, uid, f"{day.month}/{day.day}の{int(start[:2])}時から60分でお願いします",
        {**NEW, "date": day.isoformat(), "time": start, "duration_minutes": 60},
    )
    for _ in range(3):
        if (await _saved(sessions, uid))["mode"] == "autopilot_booking_confirm":
            break
        sent, _ = await press(sessions, uid, sent, "はい")
    assert (await _saved(sessions, uid))["mode"] == "autopilot_booking_confirm", sent
    return uid, patient_id, day


# ─── (1) ずらす量と一緒に、担当・施術時間も言われた（Q14） ───


@pytest.mark.asyncio
async def test_a_shift_with_a_practitioner_keeps_both():
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        sent, _ = await say(sessions, uid, "上田先生で30分遅らせたいです", {**CHANGE, "practitioner": UEDA})
        after = await _saved(sessions, uid)

    assert after["mode"] == "autopilot_change_confirm"
    assert _pending(after) == ("13:30", "14:30", ids["ueda"])
    assert "13:30" in _text(sent) and "上田" in _text(sent) and _labels(sent) == YES_NO


@pytest.mark.asyncio
@pytest.mark.parametrize("read_minutes", [40, 30, None], ids=["ai_read_40", "ai_read_the_shift", "ai_read_nothing"])
@pytest.mark.parametrize(
    "text", ["30分遅らせて、施術は40分でお願いします", "施術は40分で、開始を30分遅らせてください"]
)
async def test_a_shift_with_treatment_minutes_keeps_both_whatever_the_ai_read(text, read_minutes):
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        sent, _ = await say(sessions, uid, text, {**CHANGE, "duration_minutes": read_minutes})
        after = await _saved(sessions, uid)

    assert _pending(after) == ("13:30", "14:10", ids["tokita"]), _text(sent)
    assert _labels(sent) == YES_NO


@pytest.mark.asyncio
async def test_a_shift_with_a_practitioner_and_minutes_after_asking_what_to_change():
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, "予約を変更したいです", CHANGE)
        assert (await _saved(sessions, uid))["mode"] == "autopilot_change_datetime"
        await say(
            sessions, uid, "上田先生で30分早めて、施術は40分でお願いします",
            {**CHANGE, "practitioner": UEDA, "duration_minutes": 40},
        )
        after = await _saved(sessions, uid)

    assert _pending(after) == ("12:30", "13:10", ids["ueda"])


@pytest.mark.asyncio
@pytest.mark.parametrize("in_progress", [False, True], ids=["from_nothing", "while_changing"])
async def test_what_was_said_with_a_shift_without_an_amount_is_not_lost(in_progress):
    """「上田先生で遅らせたいです」→「何分ほど」→「30分です」。担当は、先に言われたとおり上田。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        if in_progress:
            await say(sessions, uid, "予約を変更したいです", CHANGE)
        asked, _ = await say(sessions, uid, "上田先生で遅らせたいです", {**CHANGE, "practitioner": UEDA})
        assert "何分" in _text(asked)
        await say(sessions, uid, "30分です", {**CHANGE, "duration_minutes": 30})
        after = await _saved(sessions, uid)

    assert _pending(after) == ("13:30", "14:30", ids["ueda"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "30分遅らせたいです",
        "仕事が20分長引くので30分遅らせたいです",
        "電車で30分かかるので30分遅らせたいです",
        "30分遅らせてください。20分前に着きます",
    ],
)
async def test_other_minutes_in_the_sentence_do_not_become_the_treatment_time(text):
    """施術時間は、言われない限り変えない（F9）。理由・到着の分数は施術時間の希望ではない。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, text, {**CHANGE, "duration_minutes": 30})
        after = await _saved(sessions, uid)

    assert _pending(after) == ("13:30", "14:30", ids["tokita"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, parse, expected",
    [
        ("やっぱり30分遅らせたいです", {}, ("15:30", "16:30", "tokita")),
        ("やっぱり30分早めたいです", {"constraints": ["earlier"]}, ("14:30", "15:30", "tokita")),
        ("上田先生で30分早めたいです", {"practitioner": UEDA}, ("14:30", "15:30", "ueda")),
        ("30分遅らせて、施術は40分で", {"duration_minutes": 40}, ("15:30", "16:10", "tokita")),
    ],
)
@pytest.mark.parametrize("intent", ["change", "new"])
async def test_a_shift_while_a_change_is_being_confirmed_starts_from_what_is_being_confirmed(
    text, parse, expected, intent
):
    """15時への変更を確認している途中。起点は、今の予約（13時）ではなく確認している15時（F9・Q12・P34×A19）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, _rid, _menus = await _one_booking(sessions, ids)
        await say(sessions, uid, "15時に変更したいです", {**CHANGE, "time": "15:00"})
        assert _pending(await _saved(sessions, uid))[0] == "15:00"
        sent, _ = await say(sessions, uid, text, {"intent": intent, **parse})
        after = await _saved(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    assert after["mode"] == "autopilot_change_confirm"
    assert _pending(after) == (expected[0], expected[1], ids[expected[2]]), _text(sent)
    assert expected[0] in _text(sent) and _labels(sent) == YES_NO
    assert len(rows) == 1 and rows[0].start_time == _at(_day(5), "13:00"), "「はい」までは動かさない"


@pytest.mark.asyncio
async def test_a_shift_keeps_the_practitioner_and_minutes_already_being_confirmed():
    """確認しているのが「上田・40分」なら、ずらしても上田・40分のまま（Q12・Q23）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(
            sessions, uid, "上田先生で15時、40分に変更したいです",
            {**CHANGE, "practitioner": UEDA, "time": "15:00", "duration_minutes": 40},
        )
        assert _pending(await _saved(sessions, uid)) == ("15:00", "15:40", ids["ueda"])
        sent, _ = await say(sessions, uid, "30分遅らせてください", CHANGE)
        after = await _saved(sessions, uid)
        await press(sessions, uid, sent, "はい")
        async with sessions() as db:
            moved = await db.get(line.Reservation, after["draft"]["autopilot_change_reservation_id"])

    assert _pending(after) == ("15:30", "16:10", ids["ueda"])
    assert (moved.start_time, moved.end_time, moved.practitioner_id) == (
        _at(_day(5), "15:30"), _at(_day(5), "16:10"), ids["ueda"]
    )


@pytest.mark.asyncio
async def test_a_shift_while_confirming_onto_a_taken_time_offers_nearby_times():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _rid, menus = await _one_booking(sessions, ids)
        other_uid, other_patient = await _patient(sessions)
        await _reserve(sessions, other_patient, ids["tokita"], _day(5), "16:00", 60, menus["muscle"], None)
        await say(sessions, uid, "15時に変更したいです", {**CHANGE, "time": "15:00"})
        sent, _ = await say(sessions, uid, "30分遅らせたいです", CHANGE)
        after = await _saved(sessions, uid)

    assert after["mode"] == "autopilot_change_datetime"
    assert _buttons(sent) and "15:30" in _text(sent), "言われた時刻が取れなかったことを書く"
    assert not any("15:30" in label for label in _labels(sent))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, parse, expected",
    [
        ("上田先生で30分遅らせたいです", {"practitioner": UEDA}, ("15:30", 60, "ueda")),
        ("30分遅らせて、施術は40分でお願いします", {"duration_minutes": 40}, ("15:30", 40, "tokita")),
        ("30分遅らせて、施術は40分でお願いします", {"duration_minutes": 30}, ("15:30", 40, "tokita")),
        ("30分遅らせたいです", {"duration_minutes": 30}, ("15:30", 60, "tokita")),
        ("上田先生で半分にしてください", {"practitioner": UEDA}, ("15:00", 30, "ueda")),
    ],
)
async def test_a_shift_of_the_new_booking_keeps_everything_that_was_said(text, parse, expected):
    async with clinic() as (sessions, ids):
        uid, patient_id, day = await _confirming_new(sessions, ids)
        sent, _ = await say(sessions, uid, text, {**NEW, **parse})
        for _ in range(3):
            if await _reservations(sessions, patient_id):
                break
            assert "はい" in _labels(sent), _text(sent)
            sent, _ = await press(sessions, uid, sent, "はい")
        rows = await _reservations(sessions, patient_id)

    assert len(rows) == 1
    minutes = int((rows[0].end_time - rows[0].start_time).total_seconds() // 60)
    assert (rows[0].start_time, minutes, rows[0].practitioner_id) == (
        _at(day, expected[0]), expected[1], ids[expected[2]]
    )


# ─── (2) 「もっと遅い／早い時間」を続けて言われた（F12・Q39・Q20） ───

LATER = {"constraints": ["later"]}
EARLIER = {"constraints": ["earlier"]}


def _offered(saved) -> list[tuple[str, str, int]]:
    """いま出している候補（日・開始・担当の番号）。"""
    offer = saved["draft"].get("autopilot_offer") or {}
    return [(c["date"], c["start"], c["practitioner_id"]) for c in offer.get("candidates") or []]


def _starts(saved) -> list[str]:
    return sorted(start for _day_, start, _who in _offered(saved))


async def _ask_until_there_is_no_more(sessions, uid, text, parse, limit=8):
    """同じ言い方を、候補が出なくなるまで続ける。出た候補の開始（1回ごと）と、最後の返事を返す。"""
    rounds: list[list[str]] = []
    for _ in range(limit):
        sent, _ = await say(sessions, uid, text, parse)
        assert sent, "無返信にしない"
        if not _buttons(sent):
            return rounds, sent
        saved = await _saved(sessions, uid)
        assert len(_buttons(sent)) == len(_offered(saved)) <= 3
        rounds.append(_starts(saved))
    raise AssertionError(f"いつまでも候補が続く: {rounds}")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["もっと遅い時間がいいです", "もう少し遅い時間でお願いします"])
async def test_change_later_again_goes_on_from_what_was_shown(text):
    async with clinic() as (sessions, ids):
        uid, patient_id, *_ = await _one_booking(sessions, ids, start="10:00")
        rounds, last = await _ask_until_there_is_no_more(sessions, uid, text, {**CHANGE, **LATER})
        after = await _saved(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    assert len(rounds) >= 3
    for before, following in zip(rounds, rounds[1:]):
        assert min(following) > max(before), rounds
    assert "より遅いお時間" in _text(last) and "空きがございません" in _text(last)
    assert "ほかの日" in _text(last) and "今のご予約はそのまま" in _text(last)
    assert after["mode"] == "autopilot_change_datetime", "変更の話のまま、別の日時を待つ"
    assert [row.start_time for row in rows] == [_at(_day(5), "10:00")]


@pytest.mark.asyncio
async def test_change_earlier_again_does_not_repeat_and_stays_before_the_booking():
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids, start="18:00")
        seen: list[str] = []
        for _ in range(3):
            sent, _ = await say(sessions, uid, "もっと早い時間がいいです", {**CHANGE, **EARLIER})
            starts = _starts(await _saved(sessions, uid))
            assert _buttons(sent) and len(starts) == 3
            assert not set(starts) & set(seen), "断られた候補をくり返した"
            assert max(starts) < "18:00"
            seen += starts

    assert len(seen) == 9


@pytest.mark.asyncio
async def test_change_asked_the_other_way_shows_times_in_between():
    """遅い側へ2回進んだあとの「もう少し早い時間」。見せたことの無い、いまの候補より早い枠を出す。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids, start="10:00")
        await say(sessions, uid, "もっと遅い時間がいいです", {**CHANGE, **LATER})
        first = _starts(await _saved(sessions, uid))
        await say(sessions, uid, "もっと遅い時間がいいです", {**CHANGE, **LATER})
        second = _starts(await _saved(sessions, uid))
        sent, _ = await say(sessions, uid, "もう少し早い時間でお願いします", {**CHANGE, **EARLIER})
        third = _starts(await _saved(sessions, uid))

    assert _buttons(sent)
    assert not set(third) & {*first, *second}
    assert max(first) < min(third) and max(third) < min(second)


@pytest.mark.asyncio
async def test_change_later_stays_on_the_day_being_talked_about():
    """候補を見せた日が今の予約の日と違えば、その日の中で探す（話している日を動かさない・E4）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids, start="10:00")
        day = _day(7)
        await say(sessions, uid, f"{day.month}/{day.day}に変更したいです", {**CHANGE, "date": day.isoformat()})
        first = await _saved(sessions, uid)
        await say(sessions, uid, "もっと遅い時間がいいです", {**CHANGE, **LATER})
        second = await _saved(sessions, uid)

    assert {d for d, _s, _w in _offered(first)} == {day.isoformat()}
    assert {d for d, _s, _w in _offered(second)} == {day.isoformat()}
    assert min(_starts(second)) > max(_starts(first))


@pytest.mark.asyncio
async def test_change_later_keeps_the_practitioner_and_minutes_that_were_asked():
    async with clinic() as (sessions, ids):
        uid, _patient_id, _rid, menus = await _one_booking(sessions, ids, start="10:00")
        _other_uid, other_patient = await _patient(sessions)
        await _reserve(sessions, other_patient, ids["ueda"], _day(5), "15:00", 60, menus["muscle"], None)
        await say(
            sessions, uid, "上田先生で15時、40分に変更したいです",
            {**CHANGE, "practitioner": UEDA, "time": "15:00", "duration_minutes": 40},
        )
        first = await _saved(sessions, uid)
        assert first["mode"] == "autopilot_change_datetime" and _offered(first)
        await say(sessions, uid, "もっと遅い時間がいいです", {**CHANGE, **LATER})
        second = await _saved(sessions, uid)

    assert min(_starts(second)) > max(_starts(first))
    assert {who for _d, _s, who in _offered(second)} == {ids["ueda"]}
    assert second["draft"]["autopilot_offer"]["duration_minutes"] == 40


@pytest.mark.asyncio
async def test_change_later_while_confirming_starts_from_what_is_being_confirmed():
    """P34×A27。確認している 15:00・上田・40分より遅い枠を、上田・40分のまま3つ。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, *_ = await _one_booking(sessions, ids, start="10:00")
        await say(
            sessions, uid, "上田先生で15時、40分に変更したいです",
            {**CHANGE, "practitioner": UEDA, "time": "15:00", "duration_minutes": 40},
        )
        assert _pending(await _saved(sessions, uid)) == ("15:00", "15:40", ids["ueda"])
        sent, _ = await say(sessions, uid, "もっと遅い時間はありますか", {**CHANGE, **LATER})
        after = await _saved(sessions, uid)
        rows = await _reservations(sessions, patient_id)
        picked, _ = await press(sessions, uid, sent, _labels(sent)[0])
        confirming = _pending(await _saved(sessions, uid))

    assert after["mode"] == "autopilot_change_datetime"
    assert len(_starts(after)) == 3 and min(_starts(after)) > "15:00"
    assert {(day, who) for day, _s, who in _offered(after)} == {(_day(5).isoformat(), ids["ueda"])}
    assert after["draft"]["autopilot_offer"]["duration_minutes"] == 40
    assert [row.start_time for row in rows] == [_at(_day(5), "10:00")]
    assert _labels(picked) == YES_NO and confirming[2] == ids["ueda"]


@pytest.mark.asyncio
async def test_change_later_than_the_last_time_while_confirming_says_so_and_goes_on():
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids, start="10:00")
        await say(sessions, uid, "20時に変更したいです", {**CHANGE, "time": "20:00"})
        assert _pending(await _saved(sessions, uid))[0] == "20:00"
        for _ in range(2):
            sent, _ = await say(sessions, uid, "もっと遅い時間はありますか", {**CHANGE, **LATER})
            assert "20:00より遅いお時間" in _text(sent) and "空きがございません" in _text(sent)
            assert not _buttons(sent)
            assert (await _saved(sessions, uid))["mode"] == "autopilot_change_datetime"
        await say(sessions, uid, "もう少し早い時間でお願いします", {**CHANGE, **EARLIER})
        starts = _starts(await _saved(sessions, uid))

    assert len(starts) == 3 and max(starts) < "20:00"


@pytest.mark.asyncio
async def test_change_candidates_shown_before_can_still_be_chosen_after_there_is_no_more():
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids, start="17:00")
        _rounds, _last = await _ask_until_there_is_no_more(
            sessions, uid, "もっと遅い時間がいいです", {**CHANGE, **LATER}
        )
        start = _starts(await _saved(sessions, uid))[-1]
        sent, _ = await say(sessions, uid, f"{start}でお願いします", {**CHANGE, "time": start})
        after = await _saved(sessions, uid)

    assert _labels(sent) == YES_NO and _pending(after)[0] == start


async def _choosing_new(sessions, ids, *, offset=5, text="", **parse):
    """いつもの内容がある患者さんの、新しい予約の候補選びの途中（60分・時田）。"""
    uid, patient_id, _menus = await _usual_patient(sessions, ids)
    day = _day(offset)
    sent, _ = await say(
        sessions, uid, f"{day.month}/{day.day}に60分で予約したいです{text}",
        {**NEW, "date": day.isoformat(), "duration_minutes": 60, **parse},
    )
    for _ in range(3):
        if _offered(await _saved(sessions, uid)):
            break
        sent, _ = await press(sessions, uid, sent, "はい")
    assert _offered(await _saved(sessions, uid)), _text(sent)
    return uid, patient_id, day


@pytest.mark.asyncio
async def test_new_booking_later_again_goes_on_from_what_was_shown():
    async with clinic() as (sessions, ids):
        uid, patient_id, day = await _choosing_new(sessions, ids)
        first = _starts(await _saved(sessions, uid))
        rounds, last = await _ask_until_there_is_no_more(
            sessions, uid, "もっと遅い時間がいいです", {**NEW, **LATER}
        )
        after = await _saved(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    for before, following in zip([first, *rounds], rounds):
        assert min(following) > max(before), (first, rounds)
    assert [len(starts) for starts in rounds[:3]] == [3, 3, 3], rounds
    assert f"{day.month}/{day.day}" in _text(last)
    assert "より遅いお時間" in _text(last) and "空きがございません" in _text(last) and "ほかの日" in _text(last)
    assert "お電話" not in _text(last)
    assert after["mode"] == "adjusting" and rows == []


@pytest.mark.asyncio
async def test_new_booking_asked_the_other_way_shows_times_in_between():
    async with clinic() as (sessions, ids):
        uid, *_ = await _choosing_new(sessions, ids)
        seen = _starts(await _saved(sessions, uid))
        for _ in range(3):
            await say(sessions, uid, "もっと遅い時間がいいです", {**NEW, **LATER})
            latest = _starts(await _saved(sessions, uid))
            seen += latest
        sent, _ = await say(sessions, uid, "もう少し早い時間でお願いします", {**NEW, **EARLIER})
        between = _starts(await _saved(sessions, uid))

    declined = [start for start in seen if start not in latest]
    assert _buttons(sent) and not set(between) & set(seen), (between, seen)
    assert max(declined) < min(between) and max(between) < min(latest)


@pytest.mark.asyncio
async def test_new_booking_there_is_no_more_is_not_an_unreadable_answer():
    """「無い」と伝えたあとに同じことを何度言われても、電話の案内で終わらせない（意味の分かる返事・Q30）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _choosing_new(sessions, ids)
        await _ask_until_there_is_no_more(sessions, uid, "もっと遅い時間がいいです", {**NEW, **LATER})
        for _ in range(4):
            sent, _ = await say(sessions, uid, "もっと遅い時間がいいです", {**NEW, **LATER})
            assert "空きがございません" in _text(sent) and "お電話" not in _text(sent)
        start = _starts(await _saved(sessions, uid))[-1]
        sent, _ = await say(sessions, uid, f"{start}でお願いします", {**NEW, "time": start})

    assert "はい" in _labels(sent) and start in _text(sent)


@pytest.mark.asyncio
async def test_new_booking_with_a_named_practitioner_stays_with_that_practitioner():
    """指名の担当だけで探し、無いときは誰の空きが無いかを書く（A4・D8・D9）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _choosing_new(sessions, ids, text="。上田先生で", practitioner=UEDA)
        assert {who for _d, _s, who in _offered(await _saved(sessions, uid))} == {ids["ueda"]}
        for _ in range(8):
            sent, _ = await say(sessions, uid, "もっと遅い時間がいいです", {**NEW, **LATER})
            if not _buttons(sent):
                break
            assert {who for _d, _s, who in _offered(await _saved(sessions, uid))} == {ids["ueda"]}

    assert not _buttons(sent) and "上田" in _text(sent) and "空きがございません" in _text(sent)


@pytest.mark.asyncio
async def test_new_booking_later_while_confirming_starts_from_what_is_being_confirmed():
    """P20×A27。確認している 15:00 より遅い枠を出す。朝の枠に戻さない。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, day = await _confirming_new(sessions, ids)
        sent, _ = await say(sessions, uid, "もっと遅い時間はありますか", {**NEW, **LATER})
        after = await _saved(sessions, uid)
        rows = await _reservations(sessions, patient_id)

    assert _buttons(sent) and len(_starts(after)) == 3 and min(_starts(after)) > "15:00"
    assert {d for d, _s, _w in _offered(after)} == {day.isoformat()}
    assert after["draft"]["autopilot_offer"]["duration_minutes"] == 60 and rows == []


@pytest.mark.asyncio
async def test_new_booking_later_stays_inside_the_hours_that_were_asked():
    """「14時から17時の間で」と言われた枠の中だけで先へ進む。中に無くなったら「ご希望の条件では」と伝える。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _choosing_new(sessions, ids, text="。14時から18時の間で", constraints=["window:14:00-18:00"])
        first = _starts(await _saved(sessions, uid))
        assert first and min(first) >= "14:00" and max(first) <= "17:00"
        rounds, last = await _ask_until_there_is_no_more(
            sessions, uid, "もっと遅い時間がいいです", {**NEW, **LATER}
        )

    assert all(start <= "17:00" for starts in rounds for start in starts), rounds
    assert "ご希望の条件では" in _text(last)


@pytest.mark.asyncio
async def test_change_after_the_earliest_time_says_so_and_shows_the_rest():
    """朝の枠から見せて、もう一度「もっと早い時間」。それより早い枠が無いことを伝えて、残りの早い枠を出す。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids, start="18:00")
        await say(sessions, uid, "もっと早い時間がいいです", {**CHANGE, **EARLIER})
        first = _starts(await _saved(sessions, uid))
        sent, _ = await say(sessions, uid, "もっと早い時間がいいです", {**CHANGE, **EARLIER})

    assert first[0] == "09:00"
    assert "09:00より早いお時間は空きがございません" in _text(sent) and len(_buttons(sent)) == 3


@pytest.mark.asyncio
async def test_change_later_today_does_not_bring_up_other_days():
    """今日の話のあいだは、別の日を持ち出さない。15分後より前の枠も出さない（D18・CD46・A11）。"""
    from tests.test_line_same_day_lead_real_db import TODAY, _now, _say_at

    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _usual_patient(sessions, ids)
        await _reserve(sessions, patient_id, ids["tokita"], TODAY, "19:00", 60, menus["muscle"], menus["self_pay_color"])
        moment = _now(16, 2)
        sent, _ = await _say_at(sessions, uid, moment, "もっと早い時間に変更したいです", {**CHANGE, **EARLIER})
        first = _starts(await _saved(sessions, uid))
        seen = list(first)
        for _ in range(6):
            sent, _ = await _say_at(sessions, uid, moment, "もっと早い時間がいいです", {**CHANGE, **EARLIER})
            if not _buttons(sent):
                break
            starts = _starts(await _saved(sessions, uid))
            assert not set(starts) & set(seen)
            seen += starts

    assert min(seen) >= "16:17" and max(seen) < "19:00"
    assert not _buttons(sent) and "本日は、" in _text(sent) and "空きがございません" in _text(sent)
    assert "ほかの日" not in _text(sent) and "ほかのお時間" in _text(sent)
