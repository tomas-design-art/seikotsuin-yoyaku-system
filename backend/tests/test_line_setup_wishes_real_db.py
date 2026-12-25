"""LINE自動予約：本人確認の途中で言われた予約の希望（正解 Q32・IN37・Q33・P36〜P38 の A01・A06〜A17・A35・A47・A48・A55・A63・A66・A87）。

決めごと：
  - 本人確認の最中に予約の希望（日時・担当・メニュー・施術時間・「いつもの」）が来たら、受け取ったことを一言伝え、希望は覚えて、
    本人確認の質問を続ける。それまで予約は作らない。本人確認が済んだら、覚えた希望で確認を出す（日時を聞き直さない）
  - 新しく登録した人も同じ。担当は院長・60分（A4）。希望が無ければ日時を聞く（Q33・P38 A01）
  - 言い直しは、あとに言ったものを使う。別の種類の希望は足していく
  - 上限を超える施術時間は、上限を伝えて覚えない（Q11）。空き・営業時間・料金の質問は、事実で答えてから本人確認の質問に戻る
  - 本人確認が通らず電話の案内で終わったら、覚えた希望も捨てる（Q42）
見るのは会話の状態（覚えた希望・下書き・場面）と、予約・患者の行と、返信の文。
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.api.line import _split_reading_and_birth_date
from app.models.practitioner import Practitioner
from app.models.reservation import Reservation
from app.services import line_state, setup_wish
from app.utils.datetime_jst import JST
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_change_cancel_real_db import _buttons, _day, _set_state, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_identity_wish_real_db import _PHONE, _patient_count, _registered_regular, _set_context

UID = "U-setup-wishes"
NAME_PHONE, READING_BIRTH, CONFIRM_NEW = (
    "autopilot_setup_name_phone", "autopilot_setup_reading_birth", "autopilot_setup_confirm_new"
)
_DRAFTS = {
    NAME_PHONE: {},
    READING_BIRTH: {"setup_name": "見本 次郎", "setup_phone": "09000000456"},
    CONFIRM_NEW: {
        "setup_name": "見本 次郎", "setup_phone": "09000000456",
        "setup_reading": "みほん じろう", "setup_birth_date": "1985-03-15",
    },
}
#: いまの質問に必ずある言葉
_QUESTION = {NAME_PHONE: ["お名前", "電話番号"], READING_BIRTH: ["読み仮名", "生年月日"], CONFIRM_NEW: ["はい", "入力をやり直す"]}
_MODES = [NAME_PHONE, READING_BIRTH, CONFIRM_NEW]
_NOTHING = {"intent": "other", "has_reservation_intent": False}


async def _enter(sessions, mode: str) -> None:
    await _set_state(sessions, UID, mode, dict(_DRAFTS[mode]))


async def _reservations(sessions) -> list[Reservation]:
    async with sessions() as db:
        return list((await db.execute(select(Reservation).order_by(Reservation.id))).scalars().all())


def _wish(state: dict) -> str | None:
    return state["context_data"].get("setup_wish_text")


def _asks(sent, mode: str) -> bool:
    return all(word in _text(sent) for word in _QUESTION[mode])


def _tomorrow(time_text: str | None = "10:00", **extra) -> dict:
    return {"intent": "new", "date": _day(1).isoformat(), "time": time_text, **extra}


def _asks_date_and_time(sent) -> bool:
    """日時だけを聞いているか。初回は60分・院長で、施術時間・メニュー・担当は聞かない（A4・Q33）。"""
    text = _text(sent)
    return "ご希望日" in text and "お時間" in text and not any(w in text for w in ("施術時間", "メニュー", "担当"))


async def _register_as_new(sessions, parse: dict | None = None):
    """氏名・電話番号 → 読み仮名・生年月日 → 新しく登録する、の3通。最後の返信を返す。"""
    await say(sessions, UID, "見本 次郎 090-0000-0456", _NOTHING)
    await say(sessions, UID, "みほん じろう 1985-03-15", _NOTHING)
    assert (await _state(sessions, UID))["mode"] == CONFIRM_NEW
    return (await say(sessions, UID, "はい", parse or _NOTHING))[0]


# ─── J80：初めての人が、本人確認の途中で日時を言う ───


@pytest.mark.asyncio
async def test_a_newcomer_who_says_the_time_first_gets_the_confirmation_after_registering():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await say(sessions, UID, "#autopilot-setup", _NOTHING)
        sent, _ = await say(sessions, UID, "明日の10時に予約したいです", _tomorrow())
        state = await _state(sessions, UID)
        assert _asks(sent, NAME_PHONE), _text(sent)
        assert "ご希望" in _text(sent) and "本人確認" in _text(sent), "希望を受けたことが無い: " + _text(sent)
        assert _wish(state) == "明日の10時に予約したいです"
        assert not state["draft"].get("setup_name"), "LINE の表示名を、打たれた氏名として覚えた"

        confirm = await _register_as_new(sessions, _tomorrow())
        assert "LINE連携が完了しました" in _text(confirm) and "10:00" in _text(confirm), _text(confirm)
        assert await _reservations(sessions) == [], "はい をもらう前に予約を作った"
        assert _wish(await _state(sessions, UID)) is None, "反映したあとも希望が残っている"

        await press(sessions, UID, confirm, "はい", {})
        (booked,) = await _reservations(sessions)
        async with sessions() as db:
            practitioner = await db.get(Practitioner, booked.practitioner_id)

    assert booked.start_time.astimezone(JST).strftime("%Y-%m-%d %H:%M") == f"{_day(1).isoformat()} 10:00"
    assert practitioner.id == ids["tokita"], "初回は院長（A4）"
    assert (booked.end_time - booked.start_time).total_seconds() == 60 * 60 and booked.menu_id is None


@pytest.mark.asyncio
async def test_a_newcomer_who_said_nothing_is_asked_for_the_date_after_registering():
    """希望が無い人には、完了の一言のあとに日時を聞く（Q33・P38 A01）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        sent = await _register_as_new(sessions)

    assert "LINE連携が完了しました" in _text(sent) and _asks_date_and_time(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("wish", ["予約したいです", "予約/変更", "予約"])
async def test_a_newcomer_who_only_said_they_want_to_book_is_asked_for_the_date(wish):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        first, _ = await say(sessions, UID, wish, {"intent": "new"})
        sent = await _register_as_new(sessions, {"intent": "new"})

    assert _asks(first, NAME_PHONE) and "ご希望" in _text(first), _text(first)
    assert "LINE連携が完了しました" in _text(sent) and _asks_date_and_time(sent), _text(sent)


@pytest.mark.asyncio
async def test_a_newcomer_who_said_the_usual_is_told_there_is_none_and_asked_for_the_date():
    """初回の人の「いつもの」は、その内容が無いことを伝えて日時を聞く（Q33）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        await say(sessions, UID, "いつもので予約したいです", {"intent": "new"})
        sent = await _register_as_new(sessions, {"intent": "new"})
        state = await _state(sessions, UID)

    assert "LINE連携が完了しました" in _text(sent), _text(sent)
    assert "いつもの" in _text(sent) and "ございません" in _text(sent) and _asks_date_and_time(sent), _text(sent)
    assert _wish(state) is None


@pytest.mark.asyncio
async def test_the_time_said_with_the_usual_is_still_used_for_a_newcomer():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        await say(sessions, UID, "いつもので明日の10時に予約したいです", _tomorrow())
        sent = await _register_as_new(sessions, _tomorrow())

    assert "いつもの" in _text(sent) and "ございません" in _text(sent) and "10:00" in _text(sent), _text(sent)


# ─── どの入力の途中でも、どの言い方でも、覚えて今の質問を続ける ───


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "wish",
    [
        "明日の10時に予約したいです",  # A06
        "明日の午前中でお願いします",  # A07・A08
        "来週の月曜がいいです",
        "15時でお願いします",
        "上田先生でお願いします",  # A11
        "院長先生がいいです",
        "60分でお願いします",  # A14
        "マッスルセラピーでお願いします",  # A20
        "保険診療でお願いします",
        "今から行けますか",  # A95
        "予約したいです",  # A81
        "明日予約してもいいですか？",  # A59
        "短くてもいいので明日お願いします",
    ],
)
async def test_a_wish_during_the_identity_entry_is_remembered_and_the_question_continues(mode, wish):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, mode)
        patients = await _patient_count(sessions)
        sent, _ = await say(sessions, UID, wish, _tomorrow())
        state = await _state(sessions, UID)
        assert await _reservations(sessions) == [] and await _patient_count(sessions) == patients

    assert state["mode"] == mode, state["mode"]
    assert _asks(sent, mode), _text(sent)
    assert "承りました" in _text(sent) and "本人確認" in _text(sent), _text(sent)
    assert _wish(state) == wish.replace("？", "?")
    assert {k: v for k, v in state["draft"].items() if k.startswith("setup_")} == _DRAFTS[mode], "入力できた分が変わった"
    assert not state["context_data"].get("identity_unclear"), "希望を、分からない返事に数えた"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, name, wish",
    [
        ("明日 午前中", None, "明日 午前中"),
        ("来週月曜午前中", None, "来週月曜午前中"),
        ("見本 次郎 明日の10時に予約したいです", "見本次郎", "明日の10時に予約したいです"),
        ("見本次郎です。明日の10時に予約したいです", "見本次郎", "明日の10時に予約したいです"),
        ("小林 明日香", "小林明日香", None),
        ("小林明日香です", "小林明日香", None),
        ("朝倉 太郎", "朝倉太郎", None),
        ("今泉 晴夜", "今泉晴夜", None),
    ],
)
async def test_the_name_and_the_wish_are_not_mixed_up(said, name, wish):
    """希望が混ざった文でも、打たれた氏名だけを採る。氏名の形は今までの読み方のまま（空白を詰める）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        await say(sessions, UID, said, _tomorrow())
        state = await _state(sessions, UID)

    assert state["draft"].get("setup_name") == name
    assert _wish(state) == wish


@pytest.mark.parametrize(
    "said, name, wish",
    [
        ("私は見本次郎です。予約をお願いします", "見本次郎", "予約をお願いします"),
        ("見本次郎ですが、明日の10時に予約したいです", "見本次郎", "明日の10時に予約したいです"),
        ("見本 次郎ですけど明日の10時に予約したいです", "見本 次郎", "明日の10時に予約したいです"),
        ("見本次郎です明日の10時に予約したいです", "見本次郎", "明日の10時に予約したいです"),
        ("見本次郎と申しますが、明日の10時に予約したいです", "見本次郎", "明日の10時に予約したいです"),
        ("見本次郎でございます。明日の10時に予約したいです", "見本次郎", "明日の10時に予約したいです"),
        ("はじめまして見本次郎です。明日の10時に予約したいです", "見本次郎", "はじめまして\n明日の10時に予約したいです"),
        ("明日予約したい見本次郎です", "見本次郎", "明日予約したい"),
        ("見本次郎(みほんじろう)です。明日の10時に", "見本次郎", "明日の10時に"),
        ("見本 次郎（みほん じろう） 明日の10時に予約したいです", "見本 次郎", "明日の10時に予約したいです"),
        ("見本次郎という者です。明日の10時に予約したいです", "見本次郎", "明日の10時に予約したいです"),
        # 氏名ではない漢字の並び
        ("捻挫ですが、明日の10時に予約したいです", None, "捻挫ですが、明日の10時に予約したいです"),
        ("交通事故ですが、明日の10時に予約したいです", None, "交通事故ですが、明日の10時に予約したいです"),
        ("交通事故です。明日の10時に予約したいです", None, "交通事故です。明日の10時に予約したいです"),
        ("原因は交通事故です。明日の10時でお願いします", None, "原因は交通事故です。明日の10時でお願いします"),
        ("大丈夫です。明日の10時でお願いします", None, "大丈夫です。明日の10時でお願いします"),
        ("了解です。明日の10時でお願いします", None, "了解です。明日の10時でお願いします"),
        ("私は会社員です。明日の10時でお願いします", None, "私は会社員です。明日の10時でお願いします"),
        ("学生ですが、明日の10時に予約したいです", None, "学生ですが、明日の10時に予約したいです"),
    ],
)
def test_the_name_said_in_a_sentence_with_a_wish(said, name, wish):
    """氏名と希望を1通で言った人に、氏名をもう一度聞かない（Q32。希望を覚えるようにしたら、前は通っていたこの言い方が落ちた）。"""
    read = setup_wish.read_setup_message(said, practitioners=["見本 時田"], menus=["マッスルセラピー"])
    assert (read.name, read.wish) == (name, wish)


@pytest.mark.asyncio
async def test_the_name_in_a_sentence_is_kept_and_only_the_phone_is_asked():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        sent, _ = await say(sessions, UID, "見本次郎ですが、明日の10時に予約したいです", _tomorrow())
        state = await _state(sessions, UID)

    assert state["draft"].get("setup_name") == "見本次郎" and "10時" in (_wish(state) or ""), state
    assert "見本次郎さん" in _text(sent) and "電話番号" in _text(sent) and "フルネーム" not in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_the_reading_is_taken_out_of_a_message_with_a_wish():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, READING_BIRTH)
        sent, _ = await say(sessions, UID, "みほん じろう 1985-03-15 明日の10時に予約したいです", _tomorrow())
        state = await _state(sessions, UID)

    assert state["mode"] == CONFIRM_NEW and _asks(sent, CONFIRM_NEW) and "承りました" in _text(sent), _text(sent)
    assert state["draft"]["setup_reading"] == "みほん じろう" and state["draft"]["setup_birth_date"] == "1985-03-15"
    assert _wish(state) == "明日の10時に予約したいです"


@pytest.mark.parametrize(
    "said, reading, rest",
    [
        ("みほんじろう、1985年3月15日です。明日の10時で", "みほんじろう", "明日の10時で"),
        ("みほんじろうです。1985年3月15日生まれです。予約をお願いします", "みほんじろう", "予約をお願いします"),
        ("みほん じろうです。生年月日は1985年3月15日です。明日の10時で", "みほん じろう", "明日の10時で"),
        ("ミホンジロウと申します、1985/3/15、明日の10時で", "ミホンジロウ", "明日の10時で"),
        ("みほんじろう\n1985-03-15\n明日の10時で", "みほんじろう", "明日の10時で"),
        ("ふりがなはみほんじろうです。1985年3月15日です。明日の10時で", "みほんじろう", "明日の10時で"),
        # 読み仮名ではない、ひらがなの並び
        ("えっと、1985年3月15日です。明日の10時で", None, "えっと、\n明日の10時で"),
        ("よろしくおねがいします。1985年3月15日です。明日の10時で", None, "よろしくおねがいします。\n明日の10時で"),
        ("はい、1985年3月15日です。明日の10時で", None, "はい、\n明日の10時で"),
        ("予約したいです。1985年3月15日です", None, "予約したいです。\n"),
    ],
)
def test_the_reading_said_in_a_sentence_with_a_wish(said, reading, rest):
    """読み仮名と生年月日を文の形で言い、希望も添えた人に、同じことをもう一度聞かない。"""
    found, birth_date, left = _split_reading_and_birth_date(said)
    assert (found, str(birth_date)) == (reading, "1985-03-15")
    assert left.strip() == rest.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["みほん じろう 3月15日", "3/15", "昭和60年3月"])
async def test_an_incomplete_birth_date_is_not_a_wish(said):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, READING_BIRTH)
        sent, _ = await say(sessions, UID, said, _NOTHING)
        state = await _state(sessions, UID)

    assert _wish(state) is None and "承りました" not in _text(sent) and _asks(sent, READING_BIRTH), _text(sent)


@pytest.mark.asyncio
async def test_a_registered_person_who_sends_everything_at_once_gets_the_confirmation():
    """氏名・電話番号・希望を1通で送った、登録済みの人。電話番号のすぐあとの時刻を、電話番号の一部と読まない。"""
    async with clinic() as (sessions, ids):
        await _registered_regular(sessions, ids)
        await _enter(sessions, NAME_PHONE)
        sent, _ = await say(sessions, UID, "見本 花子 090-0000-0123 10時に明日予約したいです", _tomorrow())
        state = await _state(sessions, UID)

    assert "LINE連携が完了しました" in _text(sent), _text(sent)
    assert state["mode"] not in _MODES and _wish(state) is None
    assert _PHONE not in _text(sent) and "0123" not in str(state["context_data"]), "電話番号を希望の文と一緒に覚えた"


# ─── 日付や時刻が入っていても、来たい日時の話ではない文 ───


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "said",
    [
        "明日入力します",
        "今仕事中なので夜に送ります",
        "電話は夜なら出られます",
        "明日の昼に電話番号を送ります",
        "今日腰を痛めました",
        "今日、腰を痛めました。",
        "去年の12月に受けました",
        "はい、明日入力します",
    ],
)
async def test_when_to_write_or_what_happened_is_not_a_wish(mode, said):
    """入力や連絡をする時・すでに起きたことの日付は、予約の希望として覚えない。氏名とも読まず、今の質問を続ける。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, mode)
        patients = await _patient_count(sessions)
        sent, _ = await say(sessions, UID, said, _NOTHING)
        state = await _state(sessions, UID)
        assert await _patient_count(sessions) == patients, "入力の話を、登録への同意と読んだ"

    assert _wish(state) is None and "承りました" not in _text(sent), _text(sent)
    assert state["mode"] == mode and _asks(sent, mode), _text(sent)
    assert {k: v for k, v in state["draft"].items() if k.startswith("setup_")} == _DRAFTS[mode], "氏名と取り違えた"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said, wish",
    [
        ("今日腰を痛めました。明日の10時でお願いします", "明日の10時でお願いします"),
        ("今日腰を痛めたので、明日の10時でお願いします", "今日腰を痛めたので、明日の10時でお願いします"),
        ("明日の10時でお願いします。電話番号は夜に送ります", "明日の10時でお願いします。"),
        ("明日の10時で、電話番号はあとで送ります", "明日の10時で、"),
        ("さっき明日の10時と言いました", "さっき明日の10時と言いました"),
        ("休みが明日になりました", "休みが明日になりました"),
        ("明日の10時に決めました", "明日の10時に決めました"),
        ("明日にしました", "明日にしました"),
        ("明日の10時がいいと思いました", "明日の10時がいいと思いました"),
        ("明日の10時", "明日の10時"),
    ],
)
async def test_the_wish_next_to_such_a_sentence_is_still_remembered(said, wish):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        sent, _ = await say(sessions, UID, said, _tomorrow())
        state = await _state(sessions, UID)

    assert _wish(state) == wish and "承りました" in _text(sent) and _asks(sent, NAME_PHONE), _text(sent)
    assert not state["draft"].get("setup_name")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("said", ["明日また連絡します", "また明日連絡します", "明日、連絡します", "夜にまた連絡します"])
async def test_saying_when_they_will_write_again_ends_the_entry(mode, said):
    """「また連絡します」に、いつかが付いただけの文（正解 Q08）。入力と希望を捨てて、一言返して終える。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, mode)
        await say(sessions, UID, "明日の10時に予約したいです", _tomorrow())
        sent, _ = await say(sessions, UID, said, _tomorrow(None))
        state = await _state(sessions, UID)

    assert "承知いたしました" in _text(sent) and "承りました" not in _text(sent), _text(sent)
    assert state["mode"] == "idle" and _wish(state) is None


# ─── 言い直し・足し算 ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "messages, has, has_not",
    [
        (["明日の10時に予約したいです", "やっぱり15時でお願いします"], ["明日", "15時"], ["10時"]),
        (["明日の10時に予約したいです", "やっぱり明後日でお願いします"], ["明後日", "10時"], ["明日"]),
        (["明日の10時に予約したいです", "上田先生がいいです"], ["明日", "10時", "上田先生"], []),
        (["上田先生でお願いします", "やっぱり院長先生がいいです"], ["院長"], ["上田"]),
        (["明日の10時に60分でお願いします", "90分でお願いします"], ["明日", "10時", "90分"], ["60分"]),
        (["明日の10時に予約したいです", "やっぱり15時に変更したいです"], ["明日", "15時"], ["10時", "変更"]),
        (["予約をキャンセルしたいです", "明日の10時に予約したいです"], ["明日", "10時"], ["キャンセル"]),
        (["明日の10時に予約したいです", "予約をキャンセルしたいです"], ["キャンセル"], ["10時"]),
        (["明日の10時に予約したいです", "水曜以外でお願いします"], ["明日", "10時", "水曜以外"], []),
        (["上田先生でお願いします", "誰でもいいです"], [], ["上田"]),
    ],
)
async def test_a_restated_wish_replaces_only_the_same_kind(messages, has, has_not):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, NAME_PHONE)
        for message in messages:
            sent, _ = await say(sessions, UID, message, _tomorrow())
        state = await _state(sessions, UID)

    remembered = _wish(state) or ""
    assert all(word in remembered for word in has), remembered
    assert not any(word in remembered for word in has_not), remembered
    assert _asks(sent, NAME_PHONE), _text(sent)


@pytest.mark.asyncio
async def test_a_restatement_is_not_read_as_restarting_the_identity_entry(monkeypatch):
    """「やっぱり15時で」を、AI が本人確認のやり直しと読んでも、入力した氏名を捨てない。"""
    from app.api import line as line_api

    async def restart(*args, **kwargs):
        return {"action": "restart_identity", "confidence": "high"}

    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, READING_BIRTH)
        monkeypatch.setattr(line_api, "classify_conversation_control", restart)
        await say(sessions, UID, "やっぱり15時でお願いします", _tomorrow("15:00"))
        state = await _state(sessions, UID)
        assert state["mode"] == READING_BIRTH and state["draft"].get("setup_name") == "見本 次郎"

        await say(sessions, UID, "最初からやり直したいです", _NOTHING)
        assert (await _state(sessions, UID))["mode"] == NAME_PHONE


# ─── 上限を超える施術時間（Q11・A16） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
async def test_minutes_over_the_limit_are_told_and_not_remembered(mode):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, mode)
        first, _ = await say(sessions, UID, "明日の10時に3時間でお願いします", _tomorrow(duration_minutes=180))
        state = await _state(sessions, UID)
        second, _ = await say(sessions, UID, "3時間でお願いします", _tomorrow(None, duration_minutes=180))
        after = await _state(sessions, UID)

    assert "120分まで" in _text(first) and _asks(first, mode), _text(first)
    assert "明日" in _wish(state) and "10時" in _wish(state) and "3時間" not in _wish(state), _wish(state)
    assert "医院に直接お電話ください" not in _text(first)
    assert "120分まで" in _text(second) and "医院に直接お電話ください" in _text(second) and _asks(second, mode), _text(second)
    assert after["mode"] == mode and "3時間" not in _wish(after) and "明日" in _wish(after)


# ─── 質問（Q32・A32〜A35・A63） ───


def _capture_facts(monkeypatch) -> list[tuple[str, dict]]:
    from app.api import line as line_api

    seen: list[tuple[str, dict]] = []

    async def compose(situation, ctx, parsed=None, *args, **kwargs):
        seen.append((situation, ctx))
        return f"[{situation}]"

    monkeypatch.setattr(line_api, "_compose_autopilot_reply", compose)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "question, category",
    [
        ("明日は空いてますか？", "availability"),
        ("明日の10時に予約できますか？", "availability"),
        ("何時からやってますか？", "business_hours"),
    ],
)
async def test_a_question_is_answered_with_the_facts_and_the_entry_continues(monkeypatch, mode, question, category):
    tomorrow = _day(1)  # 聞く前に呼ぶ。明日が祝日でも、ふだんの日として答えさせる
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, mode)
        seen = _capture_facts(monkeypatch)
        sent, _ = await say(sessions, UID, question, {"intent": "question", "has_reservation_intent": False})
        state = await _state(sessions, UID)

    ((situation, facts),) = seen
    assert situation == "answer_question" and facts["category"] == category, seen
    if category == "availability":
        assert facts["date"] == tomorrow.isoformat() and facts["available_candidates"], facts
    assert "[answer_question]" in _text(sent) and _asks(sent, mode), _text(sent)
    assert state["mode"] == mode and _wish(state) is None, "空きを聞いただけの日時を、希望として覚えた"
    assert {k: v for k, v in state["draft"].items() if k.startswith("setup_")} == _DRAFTS[mode]
    assert not state["context_data"].get("identity_unclear")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "said, remembered",
    [
        ("料金はいくらですか？", None),
        ("明日の15時に予約したいです。料金はいくらですか？", "明日の15時に予約したいです。"),
    ],
)
async def test_a_price_question_gets_the_fixed_guidance_and_the_wish_is_remembered(mode, said, remembered):
    from app.api import line as line_api

    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, mode)
        async with sessions() as db:
            guidance = await line_api.build_price_guidance_message(db)
        sent, _ = await say(sessions, UID, said, _tomorrow("15:00", intent="question"))
        state = await _state(sessions, UID)

    assert guidance in _text(sent) and _asks(sent, mode), _text(sent)
    assert _wish(state) == remembered and ("承りました" in _text(sent)) == bool(remembered), _text(sent)
    assert state["mode"] == mode


@pytest.mark.asyncio
async def test_asking_for_the_own_reservation_gets_not_found_and_the_question():
    """自分の予約を聞かれても、本人が分かるまでは答えられない。見つからないことと電話、そして今の質問（A83）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, READING_BIRTH)
        sent, _ = await say(sessions, UID, "予約は入っていますか？", {"intent": "question"})
        state = await _state(sessions, UID)

    assert "お電話" in _text(sent) and _asks(sent, READING_BIRTH), _text(sent)
    assert state["mode"] == READING_BIRTH and _wish(state) is None


# ─── 新しい登録の確認（P38）への文字の答え ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    ["はい", "お願いします", "よろしくお願いします", "それでお願いします", "OK", "それで大丈夫です", "はい、お願いします。",
     "うん", "ええ", "問題ありません", "それで進めてください", "新規登録でお願いします"],
)
async def test_an_agreeing_answer_registers_the_person(answer):
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, CONFIRM_NEW)
        before = await _patient_count(sessions)
        sent, _ = await say(sessions, UID, answer, _NOTHING)
        assert await _patient_count(sessions) == before + 1, _text(sent)

    assert "LINE連携が完了しました" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["大丈夫です", "いいです", "結構です", "了解です"])
async def test_an_answer_that_could_mean_either_shows_the_same_confirmation_again(answer):
    """はい とも いいえ とも取れる返事（A55・A37）。登録もやり直しもしない。分からない返事として数える。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, CONFIRM_NEW)
        before = await _patient_count(sessions)
        sent, _ = await say(sessions, UID, answer, _NOTHING)
        state = await _state(sessions, UID)
        assert await _patient_count(sessions) == before

    assert state["mode"] == CONFIRM_NEW and _asks(sent, CONFIRM_NEW), _text(sent)
    assert state["context_data"].get("identity_unclear") == 1


@pytest.mark.asyncio
async def test_no_with_a_new_wish_goes_back_to_the_entry_and_keeps_the_wish():
    """「いいえ」と一緒に言われた希望は覚える（A47）。登録はしない。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, CONFIRM_NEW)
        sent, _ = await say(sessions, UID, "いいえ、明日の10時でお願いします", _tomorrow())
        state = await _state(sessions, UID)

    assert state["mode"] == NAME_PHONE and _asks(sent, NAME_PHONE), _text(sent)
    assert "10時" in (_wish(state) or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["予約をキャンセルしたいです", "予約を変更したいです"])
async def test_cancel_or_change_at_the_new_registration_ends_with_not_found(said):
    """見つからなかった人の取消・変更は、見つからないことと電話を伝えて終える（P38 A17・A48）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, CONFIRM_NEW)
        before = await _patient_count(sessions)
        sent, _ = await say(sessions, UID, said, {"intent": "cancel"})
        state = await _state(sessions, UID)
        assert await _patient_count(sessions) == before

    assert "見つかりません" in _text(sent) and "お電話" in _text(sent), _text(sent)
    assert state["mode"] == "idle" and _wish(state) is None


@pytest.mark.asyncio
async def test_the_wish_is_dropped_when_the_identity_ends_with_the_phone_guidance():
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, CONFIRM_NEW)
        await say(sessions, UID, "明日の10時に予約したいです", _tomorrow())
        await _set_context(sessions, UID, "identity_retry", 1)
        sent, _ = await say(sessions, UID, "いいえ", _NOTHING)
        state = await _state(sessions, UID)

    assert "お電話" in _text(sent) and state["mode"] == "idle" and _wish(state) is None, _text(sent)


@pytest.mark.asyncio
async def test_the_wish_of_another_day_is_not_used_after_registering():
    """前の日に言った希望は使わない（Q43）。"""
    async with clinic() as (sessions, ids):
        await _setup(sessions)
        await _enter(sessions, CONFIRM_NEW)
        async with sessions() as db:
            await line_state.set_context_value(db, UID, "setup_wish_text", "明日の10時に予約したいです")
            await line_state.set_context_value(db, UID, "setup_wish_on", _day(-1).isoformat())
            await db.commit()
        sent, _ = await say(sessions, UID, "はい", _tomorrow())

    assert "10:00" not in _text(sent) and _asks_date_and_time(sent), _text(sent)
