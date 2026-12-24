"""LINE自動予約：患者さんに「スタッフからあとで連絡する」と約束する文が残っていないことと、日時の希望と一緒の料金の質問を固定する。

決めごと：
  - 料金は決まった文だけ。AI は料金を書かない（B6）
  - スタッフがあとから返す前提にしない。患者さんへの案内（やり直し・医院への電話）が本筋（A10・I2・I3）
  - 日時の希望と料金の質問が1通なら、希望を受けた確認・候補と、料金の決まった文を1つの返信にまとめる（A63・Q14・B6）
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.services import line_composer
from app.services.clinic_context import build_price_guidance_message
from tests.test_line_arrival_and_reshow_real_db import _ask_hours
from tests.test_line_change_cancel_real_db import _day, _patient, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_menu_real_db import _reservations
from tests.test_line_non_text_events_real_db import _choosing, _saved
from tests.test_line_price_no_dead_end_real_db import _notices, _stop_by_staff
from tests.test_line_shift_and_reshow_real_db import CHANGE, NEW, QUESTION, YES_NO, _confirming_new, _labels, _one_booking

APP = Path(line_composer.__file__).resolve().parents[1]
# 「スタッフから／担当者が あとで連絡・案内・返事をする」「お待ちください」と読める言い方
PROMISE = re.compile(
    r"(?:スタッフ|担当者?|院長|医院|当院|院)(?:から|より|が)[^。\n]{0,15}(?:連絡|案内|返信|返事|回答|お答え|お伝え|お電話|確認)(?!いただ|くださ)"
    r"|折り返し|(?:あらためて|改めて|のちほど|後ほど|追って)[^。\n]{0,8}(?:連絡|返信|返事|回答|お答え|お電話)(?!ください|いただ)"
    r"|(?:少々|しばらく)お待ち|担当者(?:対応|へ|に代わ)"
)
PHONE = "医院に直接お電話ください"


# ─── 約束の言い方が残っていない ───


async def _prompt_for(situation: str, context: dict, reply: str = "かしこまりました。ご希望をお知らせください。") -> tuple[str, str]:
    """Gemini へ渡す指示の全文と、患者さんへ送る文。通信はしない（決めた文を返す差し替え）。"""
    answered = Mock()
    answered.raise_for_status.return_value = None
    answered.json.return_value = {"candidates": [{"content": {"parts": [{"text": reply}]}}]}
    client = AsyncMock()
    client.post.return_value = answered
    client_context = AsyncMock()
    client_context.__aenter__.return_value = client
    with (
        patch("app.config.settings.gemini_api_key", "test-key"),
        patch("httpx.AsyncClient", return_value=client_context),
        patch("app.services.line_composer._notify_fallback", new=AsyncMock()),
    ):
        sent = await line_composer.compose_reply(situation, context)
    prompt = client.post.await_args.kwargs["json"]["contents"][0]["parts"][0]["text"] if client.post.await_args else ""
    return prompt, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("situation", sorted(line_composer.SITUATION_GUIDES))
async def test_the_ai_is_never_told_to_promise_a_reply_from_the_staff(situation):
    """どの場面の指示にも、場面ごとの予備の文にも、スタッフからの連絡を約束する言い方が無い（A10・I3）。"""
    context = {"patient_message": "料金はいくらですか"}
    prompt, _sent = await _prompt_for(situation, context)

    assert not PROMISE.search(prompt), PROMISE.search(prompt)
    assert not PROMISE.search(line_composer._fallback(situation, context))


@pytest.mark.asyncio
async def test_the_ai_is_told_not_to_write_about_prices():
    """料金は決まった文だけ（B6）。AI には、料金の話を書かないことだけを指示する。"""
    prompt, _sent = await _prompt_for("ask_datetime", {"patient_message": "料金はいくらですか"})
    lines = [row for row in prompt.splitlines() if row.startswith("- 料金")]

    assert len(lines) == 1 and "書かない" in lines[0] and "スタッフ" not in lines[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("promise", [
    "ご質問の件は、担当者からあらためてご連絡いたします。",
    "確認のうえ、折り返しご連絡いたします。",
    "料金についてはスタッフからご案内いたします。",
    "担当の者からご連絡いたします。",
    "担当者よりお知らせいたします。",
    "お調べして、後ほどお知らせします。",
    "追ってお知らせいたします。",
    "こちらからご連絡いたします。",
    "お電話にてご連絡差し上げます。",
    "確認のうえ、ご返信いたします。",
])
async def test_a_promise_written_by_the_ai_is_not_sent(promise):
    """AI が約束の文を書いても送らない。決まった文に戻す（判定はプログラム）。"""
    _prompt, sent = await _prompt_for("answer_question", {"patient_message": "駐車場はありますか"}, promise)

    assert sent == line_composer._fallback("answer_question", {}) and PHONE in sent


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    "担当者のご希望はございますか？",
    "当日はスタッフにお声がけください。",
    "お変わりがありましたら、このチャットでご連絡ください。",
    "別の日や時間帯を教えていただければ、あらためてお探しします。",
    "ご都合が分かりましたら、改めてご連絡をお願いいたします。",
    "お決まりになりましたら、のちほどお知らせください。",
    "お電話でのご連絡をお待ちしております。",
])
async def test_an_ordinary_sentence_is_not_taken_for_a_promise(reply):
    _prompt, sent = await _prompt_for("small_talk", {"patient_message": "わかりました"}, reply)

    assert sent == reply


def _written_sentences(path: Path) -> list[tuple[int, str]]:
    """プログラムに書いてある文字（説明の文〈docstring〉は除く）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    notes = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body and isinstance(node.body[0], ast.Expr)
    }
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in notes
    ]


@pytest.mark.parametrize("name", [
    "api/line.py", "services/line_composer.py", "services/reply_plan.py", "services/clinic_context.py", "services/line_facts.py",
])
def test_no_sentence_in_the_program_promises_a_reply_from_the_staff(name):
    """患者さんへ送る文を作るファイルに、約束の言い方が無い（A10・I3）。判定の言い回し（正規表現）は文ではないので除く。"""
    found = [
        (row, text) for row, text in _written_sentences(APP / name)
        if PROMISE.search(text) and "(?:" not in text and "前回の返信は" not in text
    ]

    assert found == []


@pytest.mark.asyncio
async def test_a_conversation_the_staff_stopped_is_not_told_to_wait():
    """スタッフが止めた会話に来た文。待たせる約束はせず、医院への電話を案内する。止めたまま・院への知らせは残る（A10・I3）。"""
    async with clinic() as (sessions, _ids):
        uid, _patient_id = await _patient(sessions)
        await _stop_by_staff(sessions, uid)
        sent, _ = await say(sessions, uid, "何時までやっていますか？", QUESTION)
        after = await _saved(sessions, uid)
        notices = await _notices(sessions)

    assert PHONE in _text(sent) and not PROMISE.search(_text(sent))
    assert after["mode"] == "manual" and len([n for n in notices if "手動対応中" in n]) == 1


def test_a_failed_cancellation_guides_to_the_phone():
    """取消が済まなかったとき（I2：医院に直接お電話ください）。"""
    failed = line_composer._fallback("cancel_failed", {})

    assert "完了できませんでした" in failed and PHONE in failed


# ─── 日時の希望と料金を1通で（A63） ───


async def _guidance(sessions) -> str:
    async with sessions() as db:
        return await build_price_guidance_message(db)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_as", ["new", "question"])
async def test_a_wish_and_the_price_are_answered_in_one_reply(read_as):
    """「◯日の15時でお願いします。料金もいくらですか？」。料金の決まった文と、希望を受けた返事を1つの返信で出す。"""
    async with clinic() as (sessions, ids):
        uid, _asked = await _choosing(sessions)
        day = _day(8)
        parse = {**NEW, "intent": read_as, "date": day.isoformat(), "time": "15:00"}
        sent, _ = await say(sessions, uid, f"{day.month}/{day.day}の15時でお願いします。料金もいくらですか？", parse)
        draft = (await _saved(sessions, uid))["draft"]
        guidance = await _guidance(sessions)

    assert guidance in _text(sent) and _text(sent).count(guidance) == 1, _text(sent)
    assert (draft.get("date"), draft.get("time")) == (day.isoformat(), "15:00")
    assert _text(sent).replace(guidance, "").strip(), "希望への返事が無い"


@pytest.mark.asyncio
async def test_a_new_wish_while_confirming_with_the_price_brings_one_confirmation():
    """確認の途中の「16時でお願いします。料金はいくらですか」（P20×A63）。料金の決まった文と、新しい時刻の確認を1回だけ。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, day = await _confirming_new(sessions, ids)
        sent, _ = await say(
            sessions, uid, "16時でお願いします。料金はいくらですか？", {**NEW, "date": None, "time": "16:00"}
        )
        guidance = await _guidance(sessions)
        await press(sessions, uid, sent, "はい")
        booked = await _reservations(sessions, patient_id)

    assert guidance in _text(sent) and "16:00" in _text(sent) and _labels(sent) == YES_NO, _text(sent)
    assert _text(sent).count("よろしい") == 1 and len(booked) == 1


@pytest.mark.asyncio
async def test_a_change_and_the_price_are_answered_in_one_reply():
    """「◯日の16時に変えたいです。料金も教えてください」（P01×A63）。料金の決まった文と、変更の確認を1つの返信で。"""
    async with clinic() as (sessions, ids):
        uid, patient_id, *_ = await _one_booking(sessions, ids)
        before = await _reservations(sessions, patient_id)
        day = before[0].start_time.date()
        sent, _ = await say(
            sessions, uid, f"{day.month}/{day.day}の16時に変えたいです。料金も教えてください",
            {**CHANGE, "date": day.isoformat(), "time": "16:00"},
        )
        guidance = await _guidance(sessions)
        after = await _reservations(sessions, patient_id)

    assert guidance in _text(sent) and "16:00" in _text(sent) and _labels(sent) == YES_NO, _text(sent)
    assert [r.start_time for r in before] == [r.start_time for r in after]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "自費で15時にお願いします",
    "15時でお願いします。いくらでも待ちます",
])
async def test_a_wish_without_a_price_question_gets_no_price_guidance(text):
    """「自費」（メニューの種類）や「いくらでも」は、料金の質問ではない。"""
    async with clinic() as (sessions, ids):
        uid, _asked = await _choosing(sessions)
        sent, _ = await say(sessions, uid, text, {**NEW, "date": None, "time": "15:00"})
        guidance = await _guidance(sessions)

    assert sent and guidance not in _text(sent)


def _asked(text: str, day, **read) -> tuple[str, dict]:
    """「{md}」を実際の日付に置きかえた文と、AI が文の全体を質問と読んだときの読み取り。"""
    parse = {**QUESTION, "polarity": "none", **read}
    if parse.get("date"):
        parse["date"] = day.isoformat()
    return text.format(md=f"{day.month}/{day.day}"), parse


@pytest.mark.asyncio
@pytest.mark.parametrize("said,read", [
    ("30分の料金はいくらですか", {"duration_minutes": 30}),
    ("{md}の料金はいくらですか", {"date": True}),
])
@pytest.mark.parametrize("scene", ["confirming", "choosing"])
async def test_a_day_or_minutes_inside_the_price_question_is_not_a_wish(scene, said, read):
    """「30分の料金は？」「◯日の料金は？」は料金だけの質問。決まった文で答え、今の確認・候補をそのまま出し直す（B6・Q27）。"""
    async with clinic() as (sessions, ids):
        if scene == "confirming":
            uid, *_ = await _confirming_new(sessions, ids)
        else:
            uid, _shown = await _choosing(sessions)
        before = (await _saved(sessions, uid))["draft"]
        sent, _ = await say(sessions, uid, *_asked(said, _day(8), **read))
        after = (await _saved(sessions, uid))["draft"]
        guidance = await _guidance(sessions)

    assert _text(sent).count(guidance) == 1, _text(sent)
    assert [after.get(k) for k in ("date", "time", "duration_minutes")] == [before.get(k) for k in ("date", "time", "duration_minutes")]
    assert (_labels(sent) == YES_NO) if scene == "confirming" else _labels(sent)


@pytest.mark.asyncio
async def test_new_minutes_beside_the_price_question_are_not_dropped():
    """確認の途中の「30分でお願いします。料金はいくらですか」を AI が質問と読んでも、30分の確認と料金の文を1つの返信で（A63・Q14）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _confirming_new(sessions, ids)
        sent, _ = await say(
            sessions, uid, *_asked("30分でお願いします。料金はいくらですか", _day(5), duration_minutes=30)
        )
        guidance = await _guidance(sessions)

    assert _text(sent).count(guidance) == 1 and "15:00〜15:30" in _text(sent) and _labels(sent) == YES_NO, _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("scene", ["new", "change"])
async def test_a_yes_beside_the_price_question_waits_for_the_next_yes(scene):
    """確認への「はい、お願いします。料金はいくらですか」。確定せず、料金の決まった文と同じ確認を1つの返信で出し、次の「はい」で
    確定する（B6・CD106・CD107。料金を伝える前に確定する古い受け方を改めた）。"""
    async with clinic() as (sessions, ids):
        if scene == "new":
            uid, patient_id, _d = await _confirming_new(sessions, ids)
        else:
            uid, patient_id, *_ = await _one_booking(sessions, ids)
            await say(sessions, uid, "16時に変更したいです", {**CHANGE, "time": "16:00"})
        before = [(r.start_time, r.status) for r in await _reservations(sessions, patient_id)]
        sent, _ = await say(
            sessions, uid, *_asked("はい、お願いします。料金はいくらですか", _day(5), polarity="affirmative")
        )
        waiting = [(r.start_time, r.status) for r in await _reservations(sessions, patient_id)]
        guidance = await _guidance(sessions)
        done, _ = await say(sessions, uid, *_asked("はい", _day(5), polarity="affirmative"))
        booked = await _reservations(sessions, patient_id)

    assert waiting == before, "料金を伝える前に、予約を入れた・動かした"
    assert _text(sent).count(guidance) == 1 and _labels(sent) == YES_NO, _text(sent)
    assert guidance not in _text(done), _text(done)
    # DB の時刻は UTC（15:00／16:00 が 6時／7時）
    assert len(booked) == 1 and booked[0].start_time.hour == (6 if scene == "new" else 7)


@pytest.mark.asyncio
@pytest.mark.parametrize("said,read,kept", [
    ("10分遅れます。料金は変わりますか", {}, "ご連絡ありがとうございます"),
    ("30分遅れます。料金は変わりますか", {"duration_minutes": 30}, "ご連絡ありがとうございます"),
    ("30分早めに行きます。料金はいくらですか", {}, "ご連絡ありがとうございます"),
    ("キャンセルしたいです。料金はかかりますか", {"intent": "cancel"}, "キャンセルしてよろしいですか"),
])
async def test_the_price_is_answered_beside_a_notice_or_a_cancel(said, read, kept):
    """遅れる・早く着く連絡や取消の依頼と一緒の料金の質問も、答えずに落とさない（B6・Q14）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        sent, _ = await say(sessions, uid, *_asked(said, _day(5), **read))
        guidance = await _guidance(sessions)

    assert _text(sent).count(guidance) == 1 and kept in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_the_price_text_is_not_repeated_when_the_question_is_shown_again():
    """希望と料金に答えたあと、別の質問のあとに出し直すのは確認だけ。料金の文はくり返さない（Q27・Q32）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _confirming_new(sessions, ids)
        await say(sessions, uid, "16時でお願いします。料金はいくらですか？", {**NEW, "date": None, "time": "16:00"})
        again = await _ask_hours(sessions, uid)
        guidance = await _guidance(sessions)

    assert guidance not in _text(again) and "16:00" in _text(again) and _labels(again) == YES_NO, _text(again)


@pytest.mark.asyncio
async def test_a_choice_beside_the_price_question_is_taken():
    """候補の番号と料金の質問を1通で（Q14・B6）。料金の文と、選んだ枠の確認を1つの返信で出す。"""
    async with clinic() as (sessions, _ids):
        uid, _shown = await _choosing(sessions)
        sent, _ = await say(sessions, uid, *_asked("2番。料金はいくらですか", _day(5)))
        guidance = await _guidance(sessions)

    assert _text(sent).count(guidance) == 1 and "10:00〜" in _text(sent) and _labels(sent) == YES_NO, _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("said,read,shown", [
    ("もっと遅い時間がいいです。料金はいくらですか", {"constraints": ["later"]}, "12:00〜"),
    ("ありがとうございます。料金はいくらですか", {}, "09:00〜"),
    ("肩こりなんですが、料金はいくらですか", {}, "09:00〜"),
])
async def test_only_a_wish_beside_the_price_question_moves_the_choices(said, read, shown):
    """候補の途中。希望が一緒なら探し直し、お礼や症状が一緒なら今の候補をそのまま出し直す。料金の文はどちらも1回（A63・Q27）。"""
    async with clinic() as (sessions, _ids):
        uid, _shown = await _choosing(sessions)
        sent, _ = await say(sessions, uid, *_asked(said, _day(5), **read))
        guidance = await _guidance(sessions)

    assert _text(sent).count(guidance) == 1 and shown in _text(sent).split("2. ")[0], _text(sent)


@pytest.mark.asyncio
async def test_a_shift_beside_the_price_question_while_confirming_a_change():
    """変更の確認の途中の「30分遅らせたいです。料金はいくらですか」。料金の文と、ずらした確認を1つの返信で（A63・F9・Q12）。"""
    async with clinic() as (sessions, ids):
        uid, *_ = await _one_booking(sessions, ids)
        await say(sessions, uid, "16時に変更したいです", {**CHANGE, "time": "16:00"})
        sent, _ = await say(sessions, uid, *_asked("30分遅らせたいです。料金はいくらですか", _day(5)))
        guidance = await _guidance(sessions)

    assert _text(sent).count(guidance) == 1 and "16:30〜17:30" in _text(sent) and _labels(sent) == YES_NO, _text(sent)
