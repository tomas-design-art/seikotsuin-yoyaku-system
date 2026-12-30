"""LINE自動予約：手続きの外の、返信しなくてよい文と、用件の前置き・やめる言葉・痛みの訴え。本物の PostgreSQL で固定する。

  - こちらが何もたずねていないときの「了解」「う〜ん…」「ありがとうございます」：返信しない・AI に渡さない・予約の手続きを始めない
    （オーナー 2026-12-16 原則4・正誤表 A03・A37・A43・A88）
  - たずねているとき（確認・入口の質問・聞き返し）の「はい」は、今までどおりその質問への答え
  - 「質問してもいいですか？」：電話の案内ではなく「どうぞ」と受ける（Claude Code が決めたこと）
  - 「やっぱやめた」：やめる言葉（正解 Q08）
  - 「腰が痛いです」：電話の案内（A45）に、いたわりの一言を付ける（Claude Code が決めたこと）
受け口は /webhook から通す。
"""
from __future__ import annotations

import re

import pytest

from app.api import line
from app.models.line_autopilot_log import LineAutopilotLog
from app.models.notification_log import NotificationLog
from app.models.reservation import Reservation
from app.services import line_state
from app.services.reminder_reply import only_chimes_in, only_leads_to_a_question
from app.utils.datetime_jst import now_jst
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import _book, _day, _set_state, clinic
from tests.test_line_reminder_real_db import _linked
from tests.test_line_staff_stop_real_db import NAME, _rows, _saved_state, deliver, event, outside_world, recording_on

_ = recording_on, outside_world  # fixture
READ_AS_BOOKING = {"intent": "new", "has_reservation_intent": True, "confidence": "high"}
CHIMES = ["了解", "ラジャ", "う〜ん…", "なるほど", "はい", "よろしくお願いします", "ありがとうございます😊", "こんにちは", "👍"]


async def _says(sessions, uid: str, text: str, parse: dict | None = None):
    return await deliver(sessions, event(uid, "text", text), rollout="autopilot", parse=parse or READ_AS_BOOKING)


# ─── 返信しない ───


@pytest.mark.parametrize("booked", [False, True])
@pytest.mark.parametrize("text", CHIMES)
@pytest.mark.asyncio
async def test_a_chime_outside_any_talk_gets_no_answer(recording_on, text, booked):
    """AI が「新しい予約」と読んでも、予約の確認を始めない（12/29 の記録：「了解」で いつもの の確認が出た）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        recording_on(sessions)
        uid, patient_id = await _linked(sessions)
        if booked:
            await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00")
        world = await _says(sessions, uid, text)
        mode, _context = await _saved_state(sessions, uid)
        reservations = await _rows(sessions, Reservation)
        (record,) = await _rows(sessions, LineAutopilotLog)
        notices = await _rows(sessions, NotificationLog)

    assert world.sent == [] and world.parsed == 0, world.text
    assert mode in {None, "idle"} and len(reservations) == booked
    assert record.received_text == text, "あとから確かめられるように、記録には残す"
    assert notices == []


@pytest.mark.parametrize(("booked", "silent"), [(True, True), (False, False)])
@pytest.mark.asyncio
async def test_i_will_come_is_a_chime_only_for_someone_with_a_booking(booked, silent):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _linked(sessions)
        if booked:
            await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00")
        world = await _says(sessions, uid, "お伺いします")

    assert (world.sent == []) is silent, world.text


@pytest.mark.parametrize(("text", "silent"), [
    ("{day}お伺いします", True),
    ("{day}10時に伺います。よろしくお願いします", True),
    ("{day}行きます！", True),
    ("{day}11時に伺います", False),  # 予約は10時。時間を変えたいのかもしれない
    ("{other}伺います", False),  # 予約の無い日
    ("{day}10時でお願いします", False),  # 来るという連絡とは言い切れない
])
@pytest.mark.asyncio
async def test_i_will_come_with_the_day_of_the_booking_is_a_chime(text, silent):
    """予約の日と合う「17日に伺います」に「新しくご予約されますか」と返さない（リマインドのあとでなくても同じ）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _linked(sessions)
        day, other = _day(3), _day(5)
        await _book(sessions, patient_id, ids["tokita"], day, "10:00")
        said = text.format(day=f"{day.month}月{day.day}日", other=f"{other.month}月{other.day}日")
        world = await _says(sessions, uid, said, {**READ_AS_BOOKING, "date": (day if "{day}" in text else other).isoformat()})

    assert (world.sent == []) is silent, world.text


LATE = "施術時間が短くなる場合"
READ_LATE = [
    {"intent": "other", "attendance": "unsure", "needs_human": True, "confidence": "high"},
    {"intent": "change", "attendance": "unsure", "confidence": "high"},
    {"intent": "change", "confidence": "high"},
]


@pytest.mark.parametrize("parse", READ_LATE, ids=["other-unsure", "change-unsure", "change"])
@pytest.mark.parametrize("text", [
    "明日10分くらい遅れるかもしれません", "明日少し遅れるかもしれないのですが大丈夫ですか？", "明日の予約、10分ほど遅刻しそうです",
])
@pytest.mark.asyncio
async def test_a_late_notice_with_the_day_gets_the_late_notice_answer(text, parse):
    """前の日のリマインドへの「明日10分くらい遅れるかもしれません」も、遅刻の連絡（正解 I4）。変更したいのかを聞き返さない。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _linked(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(1), "10:00")
        world = await _says(sessions, uid, text, parse)
        rows = await _rows(sessions, Reservation)

    assert LATE in world.text and "このチャットで承れます" in world.text, world.text
    assert [row.status for row in rows] == ["CONFIRMED"]


@pytest.mark.parametrize(("text", "parse"), [
    ("10分ほど遅れそうです", READ_LATE[0]),
    ("料金はいくらですか？", {"intent": "question", "asks_price": True}),
    ("前日のお知らせは要りません", {"intent": "other"}),
    ("領収書の宛名を会社にできますか？", {"intent": "question", "confidence": "high"}),
])
@pytest.mark.asyncio
async def test_a_notice_to_the_staff_says_who_it_is(text, parse):
    """スタッフへの通知は、患者さんのお名前で出す。内部の番号では、画面を見ても誰のことか分からない。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _linked(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(1), "10:00")
        await _says(sessions, uid, text, parse)
        notices = [row.message for row in await _rows(sessions, NotificationLog) if row.event_type == "line_manual_mode"]
        records = await _rows(sessions, LineAutopilotLog)

    assert len(notices) == 1 and f"{NAME}様" in notices[0], notices
    assert not re.search(r"\d", notices[0]), notices
    assert all(NAME not in str(record.__dict__) for record in records), "会話の記録には名前を残さない"


@pytest.mark.asyncio
async def test_being_late_as_the_reason_for_another_day_is_not_a_late_notice():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _linked(sessions)
        await _book(sessions, patient_id, ids["tokita"], _day(1), "10:00")
        world = await _says(sessions, uid, "明日は仕事で遅くなるので、別の日にしたいです", {"intent": "change", "confidence": "high"})

    assert world.sent and LATE not in world.text, world.text


# ─── 用件のある文・こちらの質問への答えは、いつもどおり ───


@pytest.mark.asyncio
async def test_a_chime_with_a_wish_is_still_a_booking_request():
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid, _patient_id = await _linked(sessions)
        world = await _says(
            sessions, uid, "了解です。では明日の10時でお願いします", {**READ_AS_BOOKING, "date": _day(1).isoformat(), "time": "10:00"}
        )

    assert "10:00" in world.text, world.text


@pytest.mark.asyncio
async def test_a_yes_to_a_confirmation_still_books():
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid, _patient_id = await _linked(sessions)
        offer = await _says(
            sessions, uid, "明日の10時に予約したいです", {**READ_AS_BOOKING, "date": _day(1).isoformat(), "time": "10:00"}
        )
        mode, _context = await _saved_state(sessions, uid)
        assert mode not in {None, "idle"}, offer.text
        done = await _says(sessions, uid, "はい")

    assert done.sent, "確認への「はい」に黙った"


@pytest.mark.asyncio
async def test_a_yes_to_the_question_asked_back_is_not_swallowed():
    """「行けないかも」への聞き返し（I6）のあとの「お願いします」は、相づちではない。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _linked(sessions)
        reservation_id = await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00")
        async with sessions() as db:
            await line_state.set_context_value(
                db, uid, "i6_pending",
                {"kind": "reservation", "reservation_ids": [reservation_id], "asked_at": now_jst().isoformat()},
            )
            await db.commit()
        world = await _says(sessions, uid, "お願いします", {"intent": "other"})

    assert world.sent, "聞き返しへの返事に黙った"


@pytest.mark.parametrize("text", ["はい", "お願いします"])
@pytest.mark.asyncio
async def test_a_yes_to_a_question_asked_before_any_talk_is_read_as_usual(text):
    """入口の質問（メニューのボタン）を出しているあいだの「はい」は、いつもどおり読む。お礼・了解には返信しない。"""
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid, _patient_id = await _linked(sessions)
        asked = await _says(sessions, uid, "予約/変更")
        assert asked.sent
        thanked = await _says(sessions, uid, "了解です")
        answered = await _says(sessions, uid, text)

    assert thanked.sent == [], thanked.text
    assert answered.sent, "入口の質問への返事に黙った"


# ─── 質問の前置き ───


@pytest.mark.parametrize("text", ["質問してもいいですか？", "質問です", "すみません、ちょっと聞きたいことがあるんですが"])
@pytest.mark.asyncio
async def test_a_question_to_come_is_welcomed(text):
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid, _patient_id = await _linked(sessions)
        world = await _says(sessions, uid, text, {"intent": "question", "needs_human": True})
        notices = await _rows(sessions, NotificationLog)

    assert "はい、どうぞ" in world.text and "お電話" not in world.text, world.text
    assert world.parsed == 0 and notices == []


@pytest.mark.asyncio
async def test_a_question_to_come_during_a_confirmation_keeps_the_confirmation():
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid, _patient_id = await _linked(sessions)
        await _says(sessions, uid, "明日の10時に予約したいです", {**READ_AS_BOOKING, "date": _day(1).isoformat(), "time": "10:00"})
        before = await _saved_state(sessions, uid)
        world = await _says(sessions, uid, "質問してもいいですか？")
        after = await _saved_state(sessions, uid)

    assert "はい、どうぞ" in world.text, world.text
    assert (after[0], after[1].get("draft"), after[1].get("last_prompt")) == (
        before[0], before[1].get("draft"), before[1].get("last_prompt")
    ), "出している確認が消えた"


def test_a_question_shown_again_does_not_greet_again():
    """関係性の挨拶は、その日のうち1回（正解 B4）。答えのあとに出し直す確認には付けない。"""
    question = "マッスルセラピー・60分・担当: 見本\n\nこちらの内容でお探ししてよろしいですか？"
    buttons = {"items": [{"type": "action"}]}
    saved = [{"type": "text", "text": f"いつも当院をご利用いただき、ありがとうございます。\n\n{question}", "quickReply": buttons}]
    state = {"mode": "autopilot_confirm_usual", "last_activity_at": now_jst().isoformat(), "context_data": {"last_prompt": saved}}

    assert line._question_being_asked(state) == [{"type": "text", "text": question, "quickReply": buttons}]


# ─── やめる言葉・痛みの訴え ───


@pytest.mark.parametrize("text", ["やっぱやめた", "やっぱりやめました", "やめとくわ", "今回はやめておこうかな"])
@pytest.mark.asyncio
async def test_never_mind_ends_the_talk(text):
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid, _patient_id = await _linked(sessions)
        await _set_state(sessions, uid, "autopilot_confirm_usual", {"menu_name": "保険診療"})
        world = await _says(sessions, uid, text, {"intent": "cancel", "attendance": "unsure_absent"})
        mode, _context = await _saved_state(sessions, uid)
        idle = await _says(sessions, uid, text, {"intent": "cancel", "attendance": "unsure_absent"})

    for told in (world, idle):
        assert "承知いたしました" in told.text and "大変ですね" not in told.text, told.text
    assert mode == "idle"


@pytest.mark.parametrize("booked", [False, True])
@pytest.mark.parametrize(("text", "in_pain"), [("腰が痛いです。ぎっくり腰かも", True), ("寝違えたみたいです", True), ("領収書ってもらえますか", False)])
@pytest.mark.asyncio
async def test_someone_in_pain_gets_a_kind_word_with_the_phone_guidance(text, in_pain, booked):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        uid, patient_id = await _linked(sessions)
        if booked:
            await _book(sessions, patient_id, ids["tokita"], _day(3), "10:00")
        world = await _says(sessions, uid, text, {"intent": "other", "needs_human": True, "has_reservation_intent": False})

    assert "お電話" in world.text, world.text
    assert ("お辛い" in world.text) is in_pain, world.text
    assert not (in_pain and "申し訳" in world.text), "痛みの訴えに、いきなりお詫びで返した"


# ─── 見分け（知っている言葉だけの文に限る） ───


@pytest.mark.parametrize("text", [
    *CHIMES, "了解です", "ラジャー！", "うーん", "へぇ", "そっか", "そうなんですね", "はーい", "お願いします", "助かります🙏", "先日はありがとうございました！",
    "こんばんは🙂", "おはようございます", "OK", "おけ", "りょーかいです", "わかりました", "承知しました", "あ、はい", "笑", "よかったです", "すみません",
    "失礼しました", "大丈夫です", "ありがとう！またお願いします", "お疲れ様です",
])
def test_words_without_a_request(text):
    assert only_chimes_in(text, booked=False)


@pytest.mark.parametrize("text", [
    "いつもので", "いつものお願いします", "予約お願いします", "予約", "明日お願いします", "今日お願いします", "10時でお願いします", "10時", "朝",
    "時田先生でお願いします", "キャンセル", "変更お願いします", "確認お願いします", "空いてますか", "大丈夫ですか", "はい？", "行けません", "やめます",
    "いいえ", "違います", "腰が痛いです", "あと30分", "無理です", "電話", "お問い合わせ", "質問です", "駐車場", "助けて", "あいてる", "伺います", "",
])
def test_words_that_may_carry_a_request(text):
    assert not only_chimes_in(text, booked=False)


@pytest.mark.parametrize("text", [
    "質問してもいいですか？", "質問です", "質問があります", "すみません、質問いいですか", "聞きたいことがあります", "お聞きしたいことがあります",
    "お聞きしてもよろしいでしょうか", "一つ質問してもいいですか？", "質問があるのですが", "質問！", "聞いてもいいですか？", "お尋ねしたいことがあります",
    "予約のことで聞きたいことがあります", "お伺いしたいことがあります",
])
def test_words_before_a_question(text):
    assert only_leads_to_a_question(text)


@pytest.mark.parametrize("text", [
    "質問ですが駐車場はありますか", "料金を聞きたい", "空きを聞きたいです", "質問です。何時までですか", "聞いてください", "明日の予約について質問です",
    "予約したい", "来てもいいですか", "伺ってもいいですか", "伺いたいです", "お伺いします", "明日お伺いしたいのですが", "お伺いしたいのですが",
    "お問い合わせ", "問い合わせたけど返事がない", "",
])
def test_words_that_are_not_only_a_lead(text):
    assert not only_leads_to_a_question(text)
