"""LINE自動予約：お知らせへの返事など、予約の話でない1通からも本人確認を始める（正解 A15）。本物の PostgreSQL で固定する。

オーナーの判断 2026-12-31：自動受付を始めるお知らせを院から送り、返ってきた文が何であっても、お名前と電話番号を聞く。
予約を取りたいその場で本人確認を挟まずに済むようにするため。
Claude Code が決めたこと：
  - まだつながっていない人の1通なら、中身を問わず聞く（お知らせへの返事かどうかは、LINE から届く情報では見分けられない）。スタンプも同じ
  - 遅れる・向かっている・着いた の連絡、画像など、友だち追加、古いボタン、グループのトークには、今までどおり何もしない
  - 断っている人（不要です・間違えました・もう通っていません）には聞かない
  - 続けて聞かない：一度聞いた人の予約の話でない文には30日間何もしない。予約の話と、お名前と電話番号の両方が書かれた文は、いつでも受ける
  - 予約の話でない文は、予約の希望として扱わない。質問・症状・頼みごとは覚えて、本人確認のあとに答える
  - まだつながっていない人の文は、見分けのために AI に送らない
"""
from __future__ import annotations

import unicodedata
from unittest.mock import patch

import pytest

from app.models.line_autopilot_log import LineAutopilotLog
from app.models.patient import Patient
from app.models.reservation import Reservation
from app.api import line
from app.services import line_entry
from app.services.line_identity_match import written_name
from app.services.setup_wish import read_setup_message
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import _set_state, clinic
from tests.test_line_day_boundary_real_db import _age
from tests.test_line_open_to_all_real_db import (
    CONFIRM_NEW, NAME_PHONE, WISH, _asks_who, _nothing_left, _says, _tomorrow_at_ten, _uid,
)
from tests.test_line_staff_stop_real_db import (
    ALL_ROUTES, NAME, PHONE, STOP, _registered, _rows, _saved_state, deliver, event, press, recording_on,
)

_ = recording_on  # fixture
GREETING = "LINEでご予約・変更・キャンセルがいつでもできるようになりました"
LINKED = "LINE連携が完了しました"
AFTERWARDS = "ご本人の確認が済みましたら、続けてご案内します"


async def _sticker(sessions, uid: str, rollout: str = "autopilot"):
    return await deliver(sessions, event(uid, "sticker"), rollout=rollout)


# ─── 何と返ってきても、お名前と電話番号を聞く ───


ANY_REPLY = [
    "はい", "了解です", "りょうかいです", "わかりました", "ありがとうございます", "OKです", "登録お願いします", "お願いします", "登録したいです",
    "連携お願いします", "返信しました", "こんにちは", "あけましておめでとうございます。今年もよろしくお願いします", "謹賀新年", "楽しみです", "便利ですね",
    "お疲れ様です", "なるほど", "😊", "10時で大丈夫です", "これは何ですか？", "腰が痛いです", "駐車場はありますか？", "Hello",
]


@pytest.mark.parametrize("text", ANY_REPLY)
@pytest.mark.asyncio
async def test_any_reply_is_answered_by_asking_the_name_and_the_phone(text):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        world = await _says(sessions, uid, text)
        mode, context = await _saved_state(sessions, uid)
        left = [await _rows(sessions, model) for model in (Reservation, Patient)]

    assert _asks_who(world) and GREETING in world.text, world.text
    assert "自動受付" in world.text and "はじめの1回だけ" in world.text and "はじめての方" in world.text
    assert "ご希望を承りました" not in world.text and "さんですね" not in world.text, world.text
    assert len([c for c in world.calls if c.startswith("POST")]) == 1, "返事は1回"
    assert mode == NAME_PHONE and not (context.get("draft") or {}).get("setup_name"), "書かれていない名前を覚えた"
    assert world.parsed == 0, "見分けに AI を使った"
    assert left == [[], []]


@ALL_ROUTES
@pytest.mark.parametrize("way", ["text", "sticker"])
@pytest.mark.asyncio
async def test_every_route_answers_and_leaves_a_record(recording_on, way, rollout):
    async with clinic() as (sessions, _ids):
        recording_on(sessions)
        uid = _uid()
        world = await deliver(sessions, event(uid, way, "了解です"), rollout=rollout)
        mode, _context = await _saved_state(sessions, uid)
        records = await _rows(sessions, LineAutopilotLog)

    assert _asks_who(world) and GREETING in world.text, world.text
    assert mode == NAME_PHONE and len(records) == 1
    assert "はじめての方" in world.text


@pytest.mark.parametrize("old_mode", ["manual", "shadow_pending_admin", "shadow_drafting", "idle"])
@pytest.mark.parametrize("way", ["text", "sticker"])
@pytest.mark.asyncio
async def test_someone_left_in_an_old_mode_is_asked_too(way, old_mode):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _set_state(sessions, uid, old_mode, {"customer_name": "記録 花子", "time": "18:00"})
        world = await deliver(sessions, event(uid, way, "了解です"), rollout="autopilot")
        mode, context = await _saved_state(sessions, uid)

    assert _asks_who(world) and mode == NAME_PHONE, world.text
    assert "18:00" not in str(context.get("draft"))


@pytest.mark.asyncio
async def test_a_patient_whose_line_is_known_but_not_yet_automatic_is_asked_and_linked():
    async with clinic() as (sessions, _ids):
        uid = _uid()
        patient_id = await _registered(sessions, uid, enabled=False)
        first = await _says(sessions, uid, "了解です")
        linked = await _says(sessions, uid, f"{NAME} {PHONE}")
        (patient,) = await _rows(sessions, Patient)

    assert _asks_who(first)
    assert patient.id == patient_id and patient.line_autopilot_enabled
    assert LINKED in linked.text, linked.text


# ─── 1通で名前と電話番号まで書いてきた人は、そのままつながる ───


@pytest.mark.parametrize("text", [
    f"{NAME} {PHONE}", f"了解です。{NAME} {PHONE}", f"はい、お願いします。\n{NAME}\n{PHONE}", f"登録お願いします。{NAME}です。{PHONE}",
    f"名前 {NAME} 電話 {PHONE}", f"{PHONE} {NAME}", f"遅くなりました。{NAME} {PHONE}", f"あけましておめでとうございます。{NAME} {PHONE} です。よろしくお願いします",
])
@pytest.mark.asyncio
async def test_the_name_and_the_phone_in_the_first_message_are_enough(text):
    async with clinic() as (sessions, _ids):
        patient_id = await _registered(sessions, None, enabled=False)
        uid = _uid()
        world = await _says(sessions, uid, text)
        (patient,) = await _rows(sessions, Patient)

    assert patient.id == patient_id and patient.line_id == uid and patient.line_autopilot_enabled, world.text
    assert LINKED in world.text and not _asks_who(world), world.text


@pytest.mark.asyncio
async def test_only_the_name_is_kept_and_the_phone_is_asked():
    async with clinic() as (sessions, _ids):
        await _registered(sessions, None, enabled=False)
        uid = _uid()
        first = await _says(sessions, uid, f"登録お願いします。{NAME}です")
        linked = await _says(sessions, uid, PHONE)

    assert "見本花子さんですね" in first.text and GREETING in first.text, first.text
    assert LINKED in linked.text, linked.text


@pytest.mark.asyncio
async def test_a_name_written_only_in_kana_or_with_a_foreign_order_is_read_beside_the_phone():
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid = _uid()
        world = await _says(sessions, uid, f"スミス ジョン {PHONE}")
        mode, context = await _saved_state(sessions, uid)

    assert "読み仮名" in world.text and mode == "autopilot_setup_reading_birth", world.text
    assert context["draft"]["setup_typed_name"] == "スミス ジョン"


def test_everyday_words_are_not_read_as_a_name():
    """途中の人の「楽しみです」を、お名前にして「楽しみさんですね」と返さない。"""
    for text in ("了解です", "りょうかいです", "楽しみです", "便利ですね", "お疲れ様です", "10時で大丈夫です", "腰が痛いです", "結構です",
                 "謹賀新年", "新年です", "最高です", "助かります", "嬉しいです", "感謝です", "なるほどです", "便利です", "心配です", "残念です", "無事です"):
        assert written_name(text, with_phone=False) is None, text
        assert read_setup_message(text, practitioners=[], menus=[]).name is None, text
    for text, name in ((f"{NAME}です", NAME), ("楽山 花子", "楽山 花子"), ("助川 太郎です", "助川 太郎"), ("やまだ たろう", "やまだ たろう"),
                       ("安心院 太郎です", "安心院 太郎"), ("山田 元気です", "山田 元気"), ("うれしの たろう", "うれしの たろう")):
        assert written_name(text, with_phone=False) == name, text


# ─── 覚えること・覚えないこと ───


@pytest.mark.parametrize("text", [
    "10時で大丈夫です", "登録お願いします", "お願いします", "はい、お願いします", "これは何ですか？", "先日は急なキャンセルすみませんでした", "楽しみです",
])
@pytest.mark.asyncio
async def test_a_reply_is_not_taken_as_a_wish(text):
    """「10時で大丈夫です」は、スタッフが手で送った問いへの答え。希望として受けると、二重の予約になる。"""
    async with clinic() as (sessions, _ids):
        await _registered(sessions, None, enabled=False)
        uid = _uid()
        first = await _says(sessions, uid, text)
        _mode, context = await _saved_state(sessions, uid)
        linked = await _says(sessions, uid, f"{NAME} {PHONE}", _tomorrow_at_ten())
        booked = await _rows(sessions, Reservation)

    assert GREETING in first.text and AFTERWARDS not in first.text, first.text
    assert "お取り消し" not in first.text and not context.get("setup_wish_text")
    assert LINKED in linked.text and "以後は" in linked.text, linked.text
    assert linked.parsed == 0 and booked == []


@pytest.mark.parametrize("text", ["駐車場はありますか？", "腰が痛いです", "領収書をください", "保険は使えますか"])
@pytest.mark.asyncio
async def test_a_question_or_a_symptom_is_kept_and_taken_up_after_the_identity(text):
    async with clinic() as (sessions, _ids):
        await _registered(sessions, None, enabled=False)
        uid = _uid()
        first = await _says(sessions, uid, text)
        _mode, context = await _saved_state(sessions, uid)

    assert _asks_who(first) and AFTERWARDS in first.text, first.text
    assert unicodedata.normalize("NFKC", context.get("setup_wish_text") or "") == unicodedata.normalize("NFKC", text)


@pytest.mark.asyncio
async def test_the_parking_question_is_answered_right_after_the_identity():
    async with clinic() as (sessions, _ids):
        await _registered(sessions, None, enabled=False)
        uid = _uid()
        await _says(sessions, uid, "駐車場はありますか？")
        linked = await _says(
            sessions, uid, f"{NAME} {PHONE}",
            {"intent": "question", "has_reservation_intent": False, "faq": [{"topic": "parking", "quote": "駐車場はありますか"}]},
        )

    assert LINKED in linked.text and "駐車場" in linked.text, linked.text


@pytest.mark.asyncio
async def test_a_newcomer_who_only_answered_the_notice_is_not_pushed_to_book():
    """予約の話をしていない人には、登録が済んだらそこで終える。いきなり日時を聞かない。"""
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid = _uid()
        await _says(sessions, uid, "了解です")
        await _says(sessions, uid, f"見本 次郎 {PHONE}")
        await _says(sessions, uid, "みほん じろう 1985-03-15")
        assert (await _saved_state(sessions, uid))[0] == CONFIRM_NEW
        done = await _says(sessions, uid, "はい")
        mode, _context = await _saved_state(sessions, uid)
        (patient,) = await _rows(sessions, Patient)

    assert patient.line_id == uid and patient.line_autopilot_enabled
    assert LINKED in done.text and "以後は" in done.text and "ご希望" not in done.text, done.text
    assert mode == "idle"


@pytest.mark.parametrize("wish", ["予約したいです", "いつものでお願いします"])
@pytest.mark.asyncio
async def test_a_newcomer_who_asks_to_book_on_the_way_goes_on_to_the_booking(wish):
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        uid = _uid()
        await _says(sessions, uid, "了解です")
        await _says(sessions, uid, f"見本 次郎 {PHONE}")
        await _says(sessions, uid, wish)
        await _says(sessions, uid, "みほん じろう 1985-03-15")
        done = await _says(sessions, uid, "はい")

    assert LINKED in done.text and "以後は" not in done.text, done.text


@pytest.mark.asyncio
async def test_after_the_notice_the_next_booking_is_taken_without_asking_who_they_are():
    """この決めごとの目的：予約を取りたいときに、直前で名前と番号を聞かれない。"""
    async with clinic() as (sessions, _ids):
        await _setup(sessions)
        await _registered(sessions, None, enabled=False)
        uid = _uid()
        await _says(sessions, uid, "了解です")
        await _says(sessions, uid, f"{NAME} {PHONE}")
        offer = await _says(sessions, uid, WISH, _tomorrow_at_ten())

    assert "10:00" in offer.text and not _asks_who(offer), offer.text


# ─── 続けて聞かない ───


CHAT = [
    "ありがとうございます", "了解です", "すみません、10分遅れます", "はい", "はい😊", "👍", "あとで送ります", "帰ったら登録します", "あとでやります", "あとで", "不要です", "登録はしません", "結構です",
]


@pytest.mark.parametrize("text", CHAT)
@pytest.mark.asyncio
async def test_a_thank_you_right_after_the_question_is_left_alone(recording_on, text):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, "了解です")
        recording_on(sessions)
        before = await _saved_state(sessions, uid)
        world = await _says(sessions, uid, text)
        after = await _saved_state(sessions, uid)
        records = await _rows(sessions, LineAutopilotLog)
        sticker = await _sticker(sessions, uid)
        linked = await _says(sessions, uid, f"見本 次郎 {PHONE}")

    assert world.calls == [] and world.parsed == 0, world.text
    assert after == before and records == []
    assert sticker.calls == []
    assert "読み仮名" in linked.text, "そのあとの入力は受ける"


@pytest.mark.parametrize("text", [*CHAT, "駐車場はありますか？", "こんにちは"])
@pytest.mark.parametrize("days", [1, 29])
@pytest.mark.asyncio
async def test_someone_already_asked_is_not_asked_again_for_a_month(recording_on, days, text):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, "了解です")
        await _age_asked(sessions, uid, days=days)
        recording_on(sessions)
        before = await _saved_state(sessions, uid)
        world = await _says(sessions, uid, text)
        sticker = await _sticker(sessions, uid)
        after = await _saved_state(sessions, uid)
        records = await _rows(sessions, LineAutopilotLog)

    assert world.calls == [] and world.parsed == 0 and sticker.calls == [], world.text
    assert after == before and records == []


async def _age_asked(sessions, uid: str, *, days: int) -> None:
    """聞いた日と会話の最後の動きを、days 日前に戻す。"""
    from datetime import timedelta

    from sqlalchemy import select

    from app.models.line_user_state import LineUserState
    from app.utils.datetime_jst import now_jst

    await _age(sessions, uid, days=days)
    async with sessions() as db:
        row = (await db.execute(select(LineUserState).where(LineUserState.line_user_id == uid))).scalar_one()
        context = dict(row.context_data)
        assert context.get("setup_asked"), "聞いた日が残っていない"
        context["setup_asked"] = {**context["setup_asked"], "on": (now_jst() - timedelta(days=days)).date().isoformat()}
        row.context_data = context
        await db.commit()


@pytest.mark.parametrize("way", ["text", "sticker"])
@pytest.mark.asyncio
async def test_a_month_later_the_notice_can_be_sent_again(way):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, "了解です")
        await _age_asked(sessions, uid, days=30)
        world = await deliver(sessions, event(uid, way, "了解です"), rollout="autopilot")

    assert _asks_who(world) and GREETING in world.text, world.text


@pytest.mark.parametrize("days", [0, 1, 5])
@pytest.mark.asyncio
async def test_a_booking_talk_is_taken_at_any_time(days):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, "了解です")
        if days:
            await _age_asked(sessions, uid, days=days)
        world = await _says(sessions, uid, WISH)
        _mode, context = await _saved_state(sessions, uid)

    assert _asks_who(world) and "ご希望を承りました" in world.text, world.text
    assert context.get("setup_wish_text") == WISH


@pytest.mark.parametrize("text", ["登録したいです", "登録お願いします", "連携お願いします", "どうすればいいですか？", "名前と電話番号を送ればいいですか？"])
@pytest.mark.parametrize("days", [1, 29])
@pytest.mark.asyncio
async def test_someone_who_asks_to_register_is_answered_even_within_the_month(days, text):
    """続けて聞かないのは、頼まれていないとき。登録したい・しかたを知りたいという人には、もう一度お名前と電話番号を聞く。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, "了解です")
        await _age_asked(sessions, uid, days=days)
        world = await _says(sessions, uid, text)
        _mode, context = await _saved_state(sessions, uid)

    assert _asks_who(world) and AFTERWARDS not in world.text, world.text
    assert not context.get("setup_wish_text"), "登録のしかたを、確認のあとに答える質問として覚えない"


@pytest.mark.asyncio
async def test_someone_who_stopped_can_ask_to_register_the_same_day():
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, "了解です")
        await _says(sessions, uid, "やっぱりやめます")
        world = await _says(sessions, uid, "やっぱり登録したいです")

    assert _asks_who(world), world.text


@pytest.mark.parametrize("text", ["検査用太郎です", "名前は検査用太郎です", "検査用太郎と申します。よろしくお願いします", "氏名：検査用 太郎"])
@pytest.mark.asyncio
async def test_a_name_sent_the_next_day_is_taken(text):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _says(sessions, uid, "了解です")
        await _age_asked(sessions, uid, days=1)
        world = await _says(sessions, uid, text)

    assert "検査用太郎さんですね" in world.text and "お電話番号" in world.text, world.text


@pytest.mark.parametrize("stop", ["やっぱりやめます", None])
@pytest.mark.asyncio
async def test_the_name_and_the_phone_are_taken_even_after_giving_up(stop):
    """やめた人・放っておいた人が、あとからお名前と電話番号を送ってきたら、無言にしない。"""
    async with clinic() as (sessions, _ids):
        await _registered(sessions, None, enabled=False)
        uid = _uid()
        await _says(sessions, uid, "了解です")
        if stop:
            await _says(sessions, uid, stop)
            assert (await _saved_state(sessions, uid))[0] == "idle"
        else:
            await _age_asked(sessions, uid, days=3)
        world = await _says(sessions, uid, f"{NAME} {PHONE}")

    assert LINKED in world.text, world.text


# ─── 今までどおり、何もしないもの ───


LEFT_TO_THE_STAFF = {
    "late": ("text", "すみません、10分遅れます"),
    "coming": ("text", "今から行きます"),
    "arrived": ("text", "着きました"),
    "image": ("image", ""),
    "location": ("location", ""),
    "follow": ("follow", ""),
    "old_button": ("button", "action=confirm&form=booking&answer=yes"),
}


@ALL_ROUTES
@pytest.mark.parametrize("way", list(LEFT_TO_THE_STAFF))
@pytest.mark.asyncio
async def test_what_the_staff_answers_by_hand_stays_silent(recording_on, way, rollout):
    async with clinic() as (sessions, _ids):
        recording_on(sessions)
        world = await deliver(sessions, event(_uid(), *LEFT_TO_THE_STAFF[way]), rollout=rollout)
        await _nothing_left(sessions)

    assert world.calls == [] and world.parsed == 0


@pytest.mark.parametrize("text", ["遅くなりました。登録お願いします", f"遅くなりました。{NAME} {PHONE}"])
@pytest.mark.asyncio
async def test_a_late_reply_to_the_notice_is_not_a_late_arrival(text):
    async with clinic() as (sessions, _ids):
        world = await _says(sessions, _uid(), text)

    assert GREETING in world.text, world.text


@pytest.mark.parametrize("text", ["不要です", "登録はしません", "お知らせは要りません", "すみません、間違えて送りました", "配信停止してください", "間違えました",
                                  "もう通っていません", "もう行きません", "ブロックします"])
@pytest.mark.asyncio
async def test_someone_who_declines_is_not_asked(text):
    """断っている人に、名前と電話番号を聞かない。"""
    async with clinic() as (sessions, _ids):
        world = await _says(sessions, _uid(), text)
        await _nothing_left(sessions)

    assert world.calls == [] and world.parsed == 0


@pytest.mark.parametrize("text", ["了解です", WISH])
@pytest.mark.parametrize("room", ["group", "room"])
@pytest.mark.asyncio
async def test_a_group_chat_gets_nothing(text, room):
    """名前や電話番号を、ほかの人も見ているトークで聞かない。"""
    async with clinic() as (sessions, _ids):
        one = event(_uid(), "text", text)
        one["source"] |= {"type": room, f"{room}Id": "C-1"}
        world = await deliver(sessions, one, rollout="autopilot")
        await _nothing_left(sessions)

    assert world.calls == [] and world.parsed == 0


@pytest.mark.parametrize("way", ["text", "sticker"])
@pytest.mark.asyncio
async def test_with_the_entry_put_back_to_the_keyword_nothing_is_asked(way):
    async with clinic() as (sessions, _ids):
        with patch("app.api.line.settings.line_autopilot_open_to_all", False):
            world = await deliver(sessions, event(_uid(), way, "了解です"), rollout="autopilot")
        await _nothing_left(sessions)

    assert world.calls == []


@pytest.mark.parametrize("way", ["text", "sticker"])
@pytest.mark.asyncio
async def test_a_patient_the_staff_stopped_is_not_asked(way):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        patient_id = await _registered(sessions, uid, enabled=False)
        await press(sessions, patient_id, STOP)
        world = await deliver(sessions, event(uid, way, "了解です"), rollout="autopilot")

    assert world.calls == []


@pytest.mark.parametrize("way", ["text", "sticker"])
@pytest.mark.asyncio
async def test_a_linked_patient_is_not_greeted_like_a_stranger(way):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _registered(sessions, uid)
        world = await deliver(sessions, event(uid, way, "了解です"), rollout="autopilot")

    assert GREETING not in world.text and not _asks_who(world)


def test_what_is_kept_for_an_answer_after_the_identity():
    for text in ("？", "え？", "本物ですか？", "迷惑メールですか？", "自動返信ですか？", "AIですか？", "登録しないとだめですか？", "先生によろしくお伝えください"):
        assert not line_entry.wants_answer_later(text), text
    for text in ("領収書ください", "お金はかかりますか？", "電話ください", "家族も登録できますか？", "いつから営業ですか？"):
        assert line_entry.wants_answer_later(text), text
        assert not line_entry.needs_no_answer(text), text


def test_a_greeting_to_the_therapist_is_not_a_reservation():
    assert not line._talks_about_booking("時田先生によろしくお伝えください", practitioners=["時田", "上田"], menus=["保険診療"])
    assert line._talks_about_booking("時田先生でお願いします", practitioners=["時田", "上田"], menus=["保険診療"])


@pytest.mark.parametrize("text", [f"間違えました。{NAME} {PHONE}", f"ありがとうございます。{NAME} {PHONE}", f"家族の分は不要です。{NAME} {PHONE}"])
@pytest.mark.asyncio
async def test_the_name_and_phone_after_the_question_are_taken_whatever_is_written_beside_them(text):
    async with clinic() as (sessions, _ids):
        await _registered(sessions, None, enabled=False)
        uid = _uid()
        await _says(sessions, uid, "了解です")
        world = await _says(sessions, uid, text)

    assert LINKED in world.text, world.text
