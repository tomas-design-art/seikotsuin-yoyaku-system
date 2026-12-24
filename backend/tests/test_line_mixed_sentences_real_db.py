"""LINE自動予約：1通に別の内容が混ざる文を、本物の PostgreSQL と実際のメッセージ処理で固定する。

決めごと：
  - 1通に2つ以上の内容があれば、両方を反映した確認（または候補）を1回だけ出す（Q14）。ずらす量はコードが計算する（F9）
  - 料金の決まった文は、料金をたずねられたときだけ（B6）。「いくら遅くても」「いくら探しても」は料金の話ではない
  - 取消は元に戻せない。料金しだい・料金をたずねる文が混ざっていたら、料金に答えて取消の確認を出し直す（Claude Code が決めたこと）
  - 早く着く連絡は、予約の時刻を動かさない（I4 と同じ役目・F9）
  - 言われた時刻があれば、その時刻で探す（A13・F12・Q14）。「18時より遅い」は、18時から後ろを見る
  - 本人確認の入力の途中で料金と一緒に言われた氏名・「いつもの」は落とさない（Q14・Q32・Q42）
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest

from app.services.line_facts import PRICE_CATEGORY, classify_question
from app.services.open_price import CANCEL_FEE_GUIDANCE
from app.utils.datetime_jst import now_jst
from tests.test_line_arrival_and_reshow_real_db import _guidance
from tests.test_line_change_buttons_real_db import _reserve
from tests.test_line_change_cancel_real_db import UEDA, _at, _day, _set_state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _reservations
from tests.test_line_non_text_events_real_db import (
    ROUTES,
    _all,
    _event,
    _receive,
    _saved,
    _forget_recent_messages,  # noqa: F401  （重複除けの記録を、テストごとに空にする）
)
from tests.test_line_own_booking_verify_real_db import _spans
from tests.test_line_same_day_lead_real_db import _now, _received_at, _set_state_at
from tests.test_line_shift_and_reshow_real_db import (
    CHANGE,
    NEW,
    OTHER,
    QUESTION,
    YES_NO,
    _choosing_new,
    _confirming_new,
    _labels,
    _offered,
    _one_booking,
    _pending,
    _starts,
)
from tests.test_line_shorten_real_db import TOMORROW
from tests.test_line_today_options_real_db import _ready

YES = {**OTHER, "polarity": "affirmative"}
EARLIER = ["earlier"]
LATER = ["later"]


def _md(offset: int) -> str:
    day = _day(offset)
    return f"{day.month}/{day.day}"


async def _confirming_change(sessions, ids, to="16:00"):
    """13:00 のご予約を to へ動かす確認の途中。"""
    uid, patient_id, *_ = await _one_booking(sessions, ids)
    await say(sessions, uid, f"{int(to[:2])}時に変更したいです", {**CHANGE, "time": to})
    assert _pending(await _saved(sessions, uid))[0] == to
    return uid, patient_id


async def _confirming_cancel(sessions, ids):
    uid, patient_id, *_ = await _one_booking(sessions, ids)
    sent, _ = await say(sessions, uid, "予約をキャンセルしたいです", {"intent": "cancel"})
    assert _labels(sent) == YES_NO and (await _saved(sessions, uid))["mode"] == "autopilot_cancel_confirm"
    return uid, patient_id


async def _statuses(sessions, patient_id) -> list[str]:
    return [reservation.status for reservation in await _reservations(sessions, patient_id)]


# ─── 「いくら」が料金の話ではない文 ───

NOT_ABOUT_THE_PRICE = [
    "いくら遅くても17時には出たいので、30分でお願いします",
    "いくら早くても15時になりそうです",
    "いくら遅くなっても大丈夫です",
    "いくら探しても都合の合う日がありません",
    "時間はいくらあっても足りないので30分でお願いします",
    "いくらなんでも遅いので明日に変えてください",
    "いくら何でも早すぎます",
    "いくらでも待ちます",
    "いくらか早い時間がいいです",
]
ABOUT_THE_PRICE = [
    "いくらですか",
    "おいくらになりますか？",
    "お金はいくら用意すればいいですか",
    "いくら持っていけばいいですか？カードでも大丈夫ですか？",
    "いくらかかりますか、30分でも同じですか",
    "いくらで診てもらえますか",
    "金額を教えてください",
    "施術の値段が知りたいです",
]


@pytest.mark.parametrize("text", NOT_ABOUT_THE_PRICE)
def test_the_word_ikura_without_asking_the_price(text):
    assert classify_question(text) != PRICE_CATEGORY


@pytest.mark.parametrize("text", ABOUT_THE_PRICE)
def test_the_word_ikura_asking_the_price(text):
    assert classify_question(text) == PRICE_CATEGORY


@pytest.mark.asyncio
@pytest.mark.parametrize("text, read", [
    ("いくら遅くても17時には出たいので、30分でお願いします", {**NEW, "duration_minutes": 30}),
    ("時間はいくらあっても足りないので、30分でお願いします", {**NEW, "duration_minutes": 30}),
    ("いくらなんでも遅いので、もう少し早い時間にしてください", {**NEW, "constraints": EARLIER}),
])
async def test_ikura_without_asking_the_price_gets_no_price_guidance(text, read):
    async with clinic() as (sessions, ids):
        uid, *_ = await _confirming_new(sessions, ids)
        sent, _ = await say(sessions, uid, text, read)
        guidance = await _guidance(sessions)

    assert sent and guidance not in _text(sent)


# ─── 取消の確認の途中の料金 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text, read, about", [
    # キャンセル料は、決まりが書かれていない事実なので、料金ページでなく医院への電話を案内する（正解 CD112）
    ("はい、キャンセル料金はかかりますか？", {**QUESTION, "polarity": "affirmative"}, "fee"),
    ("はい、キャンセル料金はかかりますか？", QUESTION, "fee"),
    ("お願いします。料金はかかりますか？", YES, "price"),
    ("キャンセルでお願いします。料金はかかりませんよね？", {"intent": "cancel", "polarity": "affirmative"}, "price"),
    ("料金がかからないならキャンセルでお願いします", {"intent": "cancel", "polarity": "affirmative"}, "fee"),
    ("お金がいくらかかるか教えてもらってから、キャンセルでお願いします", {"intent": "cancel"}, "price"),
    ("はい。キャンセル料はかかりますか？", YES, "fee"),
    ("キャンセル料がかからなければはい", YES, "fee"),
])
async def test_the_price_beside_a_yes_to_the_cancellation_asks_again_before_cancelling(text, read, about):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _confirming_cancel(sessions, ids)
        sent, _ = await say(sessions, uid, text, read)
        answers = {"fee": CANCEL_FEE_GUIDANCE, "price": await _guidance(sessions)}
        kept = await _statuses(sessions, patient_id)
        after = await _saved(sessions, uid)
        again = _labels(sent)
        await press(sessions, uid, sent, "はい")
        ended = await _statuses(sessions, patient_id)

    assert kept == ["CONFIRMED"], _text(sent)
    assert _text(sent).count(answers.pop(about)) == 1 and "キャンセルしてよろしいですか" in _text(sent)
    assert not any(other in _text(sent) for other in answers.values()), _text(sent)
    assert again == YES_NO and after["mode"] == "autopilot_cancel_confirm"
    assert ended == ["CANCELLED"]  # 料金を見たあとの［はい］で取り消せる


@pytest.mark.asyncio
@pytest.mark.parametrize("text, read", [
    ("キャンセル料は払いますけど、やっぱり行けそうです", YES),
    ("キャンセル料は払いますので、明日に変更してください", {"intent": "change", "date": "2026-12-23"}),
])
async def test_agreeing_to_the_fee_alone_does_not_cancel(text, read):
    """料金を承知した一言のほかに、残したい・変えたいと言っていれば取り消さない（CD72）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id = await _confirming_cancel(sessions, ids)
        await say(sessions, uid, text, read)
        kept = await _statuses(sessions, patient_id)

    assert kept == ["CONFIRMED"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text, read, ends", [
    ("はい", YES, ["CANCELLED"]),
    ("はい、お願いします", YES, ["CANCELLED"]),
    ("料金が高いのでキャンセルでお願いします", {"intent": "cancel", "polarity": "affirmative"}, ["CANCELLED"]),
    ("キャンセル料は払いますのでお願いします", YES, ["CANCELLED"]),
    ("キャンセル料はお支払いしますので、取り消してください", {"intent": "cancel"}, ["CANCELLED"]),
    ("いいえ、料金を聞きたかっただけです", {**OTHER, "polarity": "negative"}, ["CONFIRMED"]),
])
async def test_a_clear_answer_to_the_cancellation_is_taken_at_once(text, read, ends):
    async with clinic() as (sessions, ids):
        uid, patient_id = await _confirming_cancel(sessions, ids)
        await say(sessions, uid, text, read)
        ended = await _statuses(sessions, patient_id)
        after = await _saved(sessions, uid)

    assert ended == ends and after["mode"] == "idle"


# ─── ずらす量と一緒に言われた日 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "{md8}に変更して、30分遅らせてください",
    "{md8}で、30分遅らせてください",
    "30分遅らせて、{md8}にしてください",
])
@pytest.mark.parametrize("scene", ["from_nothing", "confirming_a_change"])
async def test_a_shift_with_another_day_moves_both(text, scene):
    """1通に日の変更とずらす量（Q14）。その日の、元の開始から30分後ろ。"""
    async with clinic() as (sessions, ids):
        if scene == "from_nothing":
            uid, *_ = await _one_booking(sessions, ids)
            start = "13:30"
        else:
            uid, _ = await _confirming_change(sessions, ids)
            start = "16:30"
        sent, _ = await say(
            sessions, uid, text.format(md8=_md(8)), {**CHANGE, "date": _day(8).isoformat(), "duration_minutes": 30}
        )
        after = await _saved(sessions, uid)

    assert after["draft"]["autopilot_change_start_time_iso"][:16] == f"{_day(8).isoformat()}T{start}", _text(sent)
    assert _pending(after)[1] == f"{int(start[:2]) + 1}:30" and _labels(sent) == YES_NO


@pytest.mark.asyncio
@pytest.mark.parametrize("text, day", [
    ("{md5}の予約を30分遅らせてください", 5),
    ("{md8}の予約を30分遅らせてください", 8),  # 日の言いまちがい。その日へは動かさない
    ("今日は残業なので、30分遅らせてください", 0),
    ("{md5}に予約しているのですが、30分遅らせてください", 5),
])
async def test_a_day_that_is_not_a_new_day_does_not_move_the_booking_to_it(text, day):
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        said = {**CHANGE, "date": _day(day).isoformat() if day else now_jst().date().isoformat()}
        sent, _ = await say(sessions, uid, text.format(md5=_md(5), md8=_md(8)), said)
        after = await _saved(sessions, uid)

    assert after["draft"]["autopilot_change_start_time_iso"][:16] == f"{_day(5).isoformat()}T13:30", _text(sent)


@pytest.mark.asyncio
async def test_a_shift_of_the_new_booking_with_another_day_keeps_the_day():
    async with clinic() as (sessions, ids):
        uid, patient_id, _day5 = await _confirming_new(sessions, ids)
        sent, _ = await say(
            sessions, uid, f"{_md(8)}で、30分遅らせてください", {**NEW, "date": _day(8).isoformat(), "duration_minutes": 30}
        )
        for _ in range(3):
            if not await _reservations(sessions, patient_id):
                sent, _ = await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)

    assert [reservation.start_time for reservation in booked] == [_at(_day(8), "15:30")]
    assert booked[0].end_time - booked[0].start_time == timedelta(minutes=60)


# ─── ずらす量と、担当・分数だけの言い方 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["30分遅らせて、上田先生で40分", "上田先生で40分、30分遅らせてください"])
async def test_minutes_right_after_the_practitioner_are_the_treatment_time(text):
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        sent, _ = await say(sessions, uid, text, {**CHANGE, "practitioner": UEDA, "duration_minutes": 40})
        after = await _saved(sessions, uid)

    assert _pending(after) == ("13:30", "14:10", ids["ueda"]), _text(sent)


@pytest.mark.asyncio
async def test_minutes_right_after_the_practitioner_are_kept_in_a_new_booking():
    async with clinic() as (sessions, ids):
        uid, patient_id, day = await _confirming_new(sessions, ids)
        sent, _ = await say(
            sessions, uid, "30分遅らせて、上田先生で40分", {**NEW, "practitioner": UEDA, "duration_minutes": 40}
        )
        for _ in range(3):
            if not await _reservations(sessions, patient_id):
                sent, _ = await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)

    assert [(r.start_time, r.end_time - r.start_time, r.practitioner_id) for r in booked] == [
        (_at(day, "15:30"), timedelta(minutes=40), ids["ueda"])
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "上田先生で20分くらい遅れそうなので、30分遅らせてください",
    "30分遅らせてください。電車の遅れが20分",
    "30分遅らせてください、渋滞で20分",
])
async def test_minutes_of_a_delay_are_not_the_treatment_time(text):
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, text, {**CHANGE, "duration_minutes": 20})
        after = await _saved(sessions, uid)

    assert _pending(after)[:2] == ("13:30", "14:30")


# ─── 早く着いてもよいかの質問は、予約の時刻を動かさない ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["10分早く着いてもいいですか？", "10分早く着きそうですが大丈夫ですか？"])
@pytest.mark.parametrize("scene", ["new", "change"])
async def test_asking_to_arrive_early_keeps_the_time_being_confirmed(text, scene):
    async with clinic() as (sessions, ids):
        if scene == "new":
            uid, patient_id, day = await _confirming_new(sessions, ids)
            begins = _at(day, "15:00")
        else:
            uid, patient_id = await _confirming_change(sessions, ids)
            begins = _at(_day(5), "16:00")
        sent, _ = await say(sessions, uid, text, QUESTION)
        assert "14:50" not in _text(sent) and "15:50" not in _text(sent), _text(sent)
        await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)

    assert [reservation.start_time for reservation in booked if reservation.status == "CONFIRMED"] == [begins]


# ─── 時刻つきの「もっと早い／遅い」 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("text, time, starts", [
    ("18時より遅い時間がいいです", "18:00", ["18:00", "19:00"]),
    ("もっと遅い時間、18時以降がいいです", "18:00", ["18:00", "19:00"]),
])
async def test_new_booking_later_than_a_named_time_starts_there(text, time, starts):
    """9〜11時の候補を見せたあと。AI が時刻と「もっと遅い」だけを返しても、言われた時刻から後ろを出す。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _choosing_new(sessions, ids)
        sent, _ = await say(sessions, uid, text, {**NEW, "time": time, "constraints": LATER})
        after = await _saved(sessions, uid)

    assert _starts(after)[:2] == starts and min(_starts(after)) >= time, _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, time, starts", [
    ("17時より遅い時間はありますか", "17:00", ["17:00", "18:00", "19:00"]),
    ("12時より早い時間はありますか", "12:00", ["09:00", "10:00", "11:00"]),
    ("12時台より早い時間はありますか", "12:00", ["09:00", "10:00", "11:00"]),
    ("17時台より遅い時間はありますか", "17:00", ["18:00", "19:00", "20:00"]),
])
async def test_new_booking_a_bound_while_confirming_is_kept(text, time, starts):
    async with clinic() as (sessions, ids):
        uid, *_ = await _confirming_new(sessions, ids)
        sent, _ = await say(
            sessions, uid, text, {**NEW, "time": time, "constraints": LATER if "遅い" in text else EARLIER}
        )
        after = await _saved(sessions, uid)

    assert sorted(_starts(after)) == starts, _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, time, read", [
    ("もっと早い11時でお願いします", "11:00", EARLIER),
    ("もっと遅い時間、18時とかどうですか", "18:00", LATER),
])
async def test_new_booking_a_named_time_is_the_time_asked(text, time, read):
    """時刻を1つ言っていれば、「もっと」が付いていても、その時刻の話（空いていればその時刻の確認）。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, day = await _confirming_new(sessions, ids)
        sent, _ = await say(sessions, uid, text, {**NEW, "time": time, "constraints": read})
        for _ in range(3):
            if not await _reservations(sessions, patient_id):
                sent, _ = await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)

    assert [reservation.start_time for reservation in booked] == [_at(day, time)]


@pytest.mark.asyncio
async def test_new_booking_a_named_time_after_going_the_other_way():
    async with clinic() as (sessions, ids):
        uid, *_ = await _choosing_new(sessions, ids)
        await say(sessions, uid, "もっと遅い時間はありますか？", {**NEW, "constraints": LATER})
        sent, _ = await say(
            sessions, uid, "もう少し早い時間、11時とかはどうですか", {**NEW, "time": "11:00", "constraints": EARLIER}
        )

    assert "11:00" in _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, time, first", [
    ("18時より遅い時間はありますか", "18:00", "18:00"),
    ("もっと遅い18時がいいです", "18:00", "18:00"),
    ("もっと早い11時がいいです", "11:00", "11:00"),
])
async def test_change_with_a_named_time_while_confirming(text, time, first):
    async with clinic() as (sessions, ids):
        uid, _ = await _confirming_change(sessions, ids)
        sent, _ = await say(
            sessions, uid, text, {**CHANGE, "time": time, "constraints": LATER if "遅い" in text else EARLIER}
        )
        after = await _saved(sessions, uid)
        shown = [_pending(after)[0]] if after["mode"] == "autopilot_change_confirm" else _starts(after)

    assert shown[0] == first, _text(sent)
    assert "17:00" not in _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "10時は仕事なので、もっと遅い時間はありますか？",
    "11時だと早いので、もっと遅い時間がいいです",
])
async def test_a_time_said_as_a_reason_is_not_the_time_asked(text):
    """断る理由の中の時刻は、頼んだ時刻ではない（D19・CD63）。見せた候補の先を出す。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _choosing_new(sessions, ids)
        before = _starts(await _saved(sessions, uid))
        await say(sessions, uid, text, {**NEW, "time": text[:2] + ":00", "constraints": LATER})
        after = _starts(await _saved(sessions, uid))

    assert after and min(after) > max(before)


# ─── 本人確認の入力の途中の、料金と氏名・「いつもの」 ───


@pytest.mark.asyncio
async def test_a_name_beside_the_price_question_is_remembered():
    uid = "U-name-beside-price"
    async with clinic() as (sessions, _ids):
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        sent, _ = await say(sessions, uid, "見本 太郎です。料金はいくらですか？", QUESTION)
        guidance = await _guidance(sessions)
        after = await _saved(sessions, uid)

    assert guidance in _text(sent) and "お電話番号" in _text(sent)
    assert after["draft"].get("setup_name") == "見本太郎"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["料金はいくらですか？", "明日の午後に予約したいです。料金はいくらですか？"])
async def test_a_sentence_without_a_name_does_not_become_the_name(text):
    uid = "U-no-name-beside-price"
    async with clinic() as (sessions, _ids):
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        sent, _ = await say(sessions, uid, text, QUESTION)
        after = await _saved(sessions, uid)

    assert not after["draft"].get("setup_name") and "お名前をフルネームで" in _text(sent)


@pytest.mark.asyncio
async def test_the_usual_beside_the_price_question_is_remembered():
    from app.api import line

    uid = "U-usual-beside-price"
    async with clinic() as (sessions, _ids):
        await _set_state(sessions, uid, "autopilot_setup_name_phone", {})
        sent, _ = await say(sessions, uid, "いつものでお願いします。料金はいくらですか？", QUESTION)
        after = await _saved(sessions, uid)

    assert "いつもの" in (after["context"].get(line._SETUP_WISH_KEY) or "")
    assert "「いつもの」のご希望を承りました" in _text(sent)


# ─── 受け口から通す（以前の受け方・受信キューの両方） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_both_ways_of_receiving_answer_a_mixed_sentence_once(route):
    """担当とずらす量 → 料金つきの「はい」 → 取消の確認で料金しだいの「はい」 → 「はい」。返事は1通に1つ、予約は1件のまま。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, menus = await _ready(sessions, ids)
        number = await _reserve(sessions, patient_id, ids["tokita"], TOMORROW, "15:00", 60, menus["muscle"])
        await _set_state_at(sessions, uid, _now(10, 14), "idle", {})
        texts, spans = [], []
        for minute, said, parse in (
            (15, "上田先生で30分遅らせたいです", {**CHANGE, "practitioner": "上田"}),
            (17, "はい", YES),
            (19, "その予約をキャンセルしたいです", {"intent": "cancel"}),
            (21, "キャンセル料がかからなければはい", YES),
            # 同じ文の重複除けは実際の時計で数える（テストでは数秒しか空かない）ので、2回目は言い方を変える
            (23, "はい、お願いします", YES),
        ):
            moment = _now(10, minute)
            event = {**_event(uid, "text", text=said), "timestamp": int(moment.timestamp() * 1000)}

            async def parsed(*_args, **_kwargs):
                return dict(parse)

            with _received_at(moment), patch("app.api.line.parse_line_message", new=parsed):
                out = await _receive(sessions, [event], route)
            assert len(out) == 1, (said, out)
            texts.append(_text(_all(out)))
            spans.append(_spans(await _reservations(sessions, patient_id)))

    moved = [(number, "12/23 15:30", "12/23 16:30")]
    assert "15:30〜16:30" in texts[0] and "上田" in texts[0], texts
    assert spans[0] == [(number, "12/23 15:00", "12/23 16:00")]
    assert spans[1] == spans[2] == spans[3] == moved, (texts, spans)
    # キャンセル料は、医院への電話を案内する（正解 CD112）
    assert CANCEL_FEE_GUIDANCE in texts[3] and "キャンセルしてよろしいですか" in texts[3], texts
    assert spans[4] == [], texts
