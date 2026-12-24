"""LINE自動予約：指名を取り下げる言い方を受ける（A4・D8・CD32・CD48）と、今日以外の日も指名の担当の枠だけを案内する（A4・D8）を、
本物の PostgreSQL で固定する。

オーナーの判断：
- A4・D8：本人が担当を指名したらそちら（ホームページ予約と同じ）。案内した担当で押さえる。
- 指名なし・いつもの担当・初回は、いつもの担当を先に、別の担当も並べる（CD32）。

Claude Code が決めたこと：
- 指名を取り下げる言い方（「誰でもいいので」「どなたでも大丈夫です」「どの先生でも」「先生は問いません」「指名はなし」
  「時田先生でなくても大丈夫です」「時田先生じゃなくていい」「時田先生以外でも」）は、指名を外して指名なしに戻す。担当は、指名する前と同じ
  （いつもの担当・初回の院長）に戻る。別の人の名指しと一緒（「誰でもいいけど上田先生で」）なら名指しが先。根拠：CD32・CD48（指名なしは別の担当も出す）。
- 確認（はい／いいえ）への返事に取り下げの言い方が入っていても、「大丈夫です」を「はい」と読まない（確認は出し直し）。
- A4 を今日以外の日にも当てはめる：指名の担当に枠が無いときは、その事実を伝えて、ほかの日時か担当の変更を聞く。別の担当の枠は並べない。

「いま」は 2026-12-22 10:15 に固定する。AI の読み取りは「正しく読めた」ときの値に固定する（Gemini は呼ばない）。
"""
from __future__ import annotations

import pytest

from app.models.practitioner import Practitioner
from app.services import confirmation
from app.api import line as line_api
from tests.test_line_change_cancel_real_db import clinic
from tests.test_line_confirm_and_buttons_real_db import _text
from tests.test_line_same_day_lead_real_db import TODAY, _now, _say_at, _state
from tests.test_line_shorten_real_db import TOMORROW
from tests.test_line_today_options_real_db import _ask, _candidates, _day_busy, _named, _ready, _usual

NAMES = ["時田", "上田"]


def _found(state: dict) -> list[tuple[int, str]]:
    return [(c["practitioner_id"], c["start"]) for c in _candidates(state)]


def _time_only(time_text: str, **extra) -> dict:
    return {"intent": "new", "has_reservation_intent": True, "time": time_text, "duration_minutes": 60, **extra}


async def _named_offer(sessions, ids, tokita_free, ueda_free, day=TODAY):
    """時田先生で今日の15時から60分と言い、案内が出た状態（案内の途中・指名あり）。"""
    uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
    await _day_busy(sessions, ids["tokita"], *tokita_free)
    await _day_busy(sessions, ids["ueda"], *ueda_free)
    await _ask(sessions, uid, _now(10, 15), "時田先生で今日の15時から60分お願いします", _named("15:00"))
    state = await _state(sessions, uid)
    assert state["mode"] == "adjusting", state["mode"]
    assert state["draft"].get("practitioner_named"), state["draft"]
    return uid


# ─── 部品：取り下げの見分け ───


@pytest.mark.parametrize(
    "text",
    [
        "誰でもいいので17時5分で",
        "どなたでも大丈夫です",
        "先生はどなたでも",
        "どの先生でも大丈夫です",
        "先生は問いません",
        "先生は誰でもいいです",
        "指名はなしで",
        "時田先生でなくても大丈夫です",
        "時田先生じゃなくていいです",
        "時田でなくても大丈夫です",
        "時田先生以外でも大丈夫です",
        "院長先生でなくても大丈夫です",
    ],
)
def test_release_phrases_are_read_as_withdrawing_the_nomination(text):
    assert confirmation.releases_nomination(text, NAMES), text
    # 名指しとは読まない・確認への「はい」とも読まない
    assert confirmation.nominated_name(text, NAMES) is None
    assert confirmation.read_answer(text, None, practitioner_names=NAMES) == confirmation.UNCLEAR, text


@pytest.mark.parametrize(
    "text",
    [
        "時田先生でお願いします",
        "上田先生がいいです",
        "誰でもいいけど上田先生で",
        "時田先生でも構いません",
        "上田先生に聞きたいことがあります",
        "17時でお願いします",
        "誰でも予約できますか？",
    ],
)
def test_other_phrases_are_not_withdrawals(text):
    assert not confirmation.releases_nomination(text, NAMES), text


@pytest.mark.parametrize("text", ["時田先生でないとだめです", "時田先生じゃないと嫌です", "時田でないと困ります"])
def test_insisting_on_the_name_is_not_a_withdrawal(text):
    """「時田先生でないとだめです」は、その人でなければ困る＝指名の強調。取り下げでも「指名ではない言い方」でもない。"""
    assert not confirmation.releases_nomination(text, NAMES), text
    assert not confirmation.mentions_without_nominating(text, NAMES), text


@pytest.mark.parametrize("text", ["時田先生でなくてもいいです", "上田先生以外でも大丈夫です"])
def test_a_name_with_a_withdrawing_tail_is_not_a_nomination(text):
    """AI が名前を返してきても、「でなくても」「以外でも」の名前は指名として取り出さない（_NOT_NOMINATING_TAIL）。"""
    assert confirmation.mentions_without_nominating(text, NAMES), text


def test_plain_agreement_is_still_a_yes():
    # 「大丈夫です」だけの文は、どちらとも読まない（正解 Q34・Q36）
    assert confirmation.read_answer("それで大丈夫です", None, practitioner_names=NAMES) == confirmation.YES
    assert confirmation.read_answer("大丈夫です", None, practitioner_names=NAMES) == confirmation.UNCLEAR


@pytest.mark.asyncio
async def test_the_ai_reading_the_name_does_not_make_a_nomination_out_of_a_withdrawal():
    """「時田先生でなくても大丈夫です」を AI が practitioner=時田 と読んでも、指名として取り出さない（旧の穴）。"""
    async with clinic() as (sessions, ids):
        async with sessions() as db:
            found = await line_api._extract_requested_practitioner(
                db, "時田先生でなくても大丈夫です", {"practitioner": "時田"}
            )
    assert found is None


# ─── 取り下げを受ける（今日） ───


@pytest.mark.asyncio
async def test_release_with_a_time_offers_the_other_practitioner_again():
    """時田先生で案内（時田は 17:05 が空き）のあと「誰でもいいので17時5分で」：指名を外す。上田の枠も並ぶ（CD32・CD48）。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("16:10", "16:40"), ("17:00", "18:05")], [("15:00", "19:00")])
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "誰でもいいので17時5分で", _time_only("17:05"))
        state = await _state(sessions, uid)

    assert not state["draft"].get("practitioner_named"), state["draft"]
    assert ids["ueda"] in {pid for pid, _s in _found(state)} or "上田" in _text(sent), (_found(state), _text(sent))


@pytest.mark.asyncio
async def test_release_without_a_time_searches_again_without_the_nomination():
    """「どなたでも大丈夫です」（時刻なし）：指名を外して、別の担当も入れて案内し直す。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("16:10", "16:40"), ("17:00", "18:05")], [("15:00", "19:00")])
        sent, _ = await _say_at(
            sessions, uid, _now(10, 16), "どなたでも大丈夫です", {"intent": "other", "polarity": "affirmative"}
        )
        state = await _state(sessions, uid)

    assert not state["draft"].get("practitioner_named"), state["draft"]
    # 案内し直した結果に、上田の枠も入っている（時田だけに戻っていない）
    assert ids["ueda"] in {pid for pid, _s in _found(state)}, (_found(state), _text(sent))
    assert "上田" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_release_with_the_name_negated_is_not_read_as_a_nomination():
    """「時田先生でなくても大丈夫です」（AI は practitioner=時田 と読む）：時田の指名ではなく、取り下げ。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("16:10", "16:40"), ("17:00", "18:05")], [("15:00", "19:00")])
        sent, _ = await _say_at(
            sessions,
            uid,
            _now(10, 16),
            "時田先生でなくても大丈夫です",
            {"intent": "new", "has_reservation_intent": True, "practitioner": "時田"},
        )
        state = await _state(sessions, uid)

    assert not state["draft"].get("practitioner_named"), state["draft"]
    assert ids["ueda"] in {pid for pid, _s in _found(state)} or "上田" in _text(sent), (_found(state), _text(sent))


@pytest.mark.asyncio
async def test_release_of_the_usual_practitioner_changes_nothing_and_does_not_break():
    """指名していない人（いつもの先生）が「誰でもいいので17時で」と言っても、いつものまま案内する（壊れない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], ("16:10", "16:40"))
        await _day_busy(sessions, ids["ueda"], ("15:00", "19:00"))
        await _ask(sessions, uid, _now(10, 15), "今日の15時から60分でお願いします", _usual("15:00"))
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "誰でもいいので17時で", _time_only("17:00"))
        state = await _state(sessions, uid)

    assert not state["draft"].get("practitioner_named"), state["draft"]
    assert ids["ueda"] in {pid for pid, _s in _found(state)} or "上田" in _text(sent), (_found(state), _text(sent))


@pytest.mark.asyncio
async def test_release_while_confirming_the_usual_is_not_a_yes():
    """「いつもの」の確認に「どなたでもいいです」：「いいです」を「はい」と読まない（確認は出し直し）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _say_at(sessions, uid, _now(10, 15), "今日の15時でお願いします", {"intent": "new", "date": TODAY.isoformat(), "time": "15:00"})
        before = await _state(sessions, uid)
        await _say_at(sessions, uid, _now(10, 16), "どなたでもいいです", {"intent": "other", "polarity": "affirmative"})
        after = await _state(sessions, uid)

    assert before["mode"] == "autopilot_confirm_usual", before["mode"]
    assert after["mode"] == "autopilot_confirm_usual", after["mode"]
    assert not after["draft"].get("usual_confirmed"), after["draft"]


@pytest.mark.asyncio
async def test_named_in_the_same_sentence_wins_over_the_release():
    """「誰でもいいけど上田先生で」：取り下げではなく名指し。上田の指名になる。"""
    async with clinic() as (sessions, ids):
        uid = await _named_offer(sessions, ids, [("16:10", "16:40"), ("17:00", "18:05")], [("15:00", "19:00")])
        await _say_at(
            sessions, uid, _now(10, 16), "誰でもいいけど上田先生で", {"intent": "new", "practitioner": "上田"}
        )
        state = await _state(sessions, uid)

    assert state["draft"].get("practitioner_named"), state["draft"]
    assert state["draft"].get("practitioner_id") == ids["ueda"], state["draft"]


# ─── 今日以外の日：指名の担当の枠だけ（A4・D8） ───


def _tomorrow(time_text: str | None, **extra) -> dict:
    parse = {**_named(time_text), "date": TOMORROW.isoformat(), **extra}
    return parse


@pytest.mark.asyncio
async def test_named_tomorrow_first_message_offers_only_that_practitioner():
    """時田先生で明日の15時（時田は 17:00 だけ空き・上田は一日空き）：時田の 17:00 だけ。上田を並べない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("17:00", "18:00"), day=TOMORROW)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "時田先生で明日の15時から60分お願いします", _tomorrow("15:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert {pid for pid, _s in _found(state)} <= {ids["tokita"]}, _found(state)
    assert _found(state), text


@pytest.mark.asyncio
async def test_named_tomorrow_with_no_slot_says_so_and_asks_for_another_day_or_practitioner():
    """時田先生で明日の15時：時田は明日ずっと埋まっている（上田は空き）。別の担当の枠は並べず、時田の空きが無いことを伝え、
    ほかの日時か担当の変更を聞く。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], day=TOMORROW)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "時田先生で明日の15時から60分お願いします", _tomorrow("15:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "空きがございません" in text and "時田" in text, text
    assert "上田" not in text, text
    assert "担当の変更" in text, text
    assert state["mode"] == "waiting_datetime", state["mode"]
    assert not _found(state), _found(state)


@pytest.mark.asyncio
async def test_named_tomorrow_date_only_offers_only_that_practitioner():
    """時田先生で「明日で」（時刻なし）：時田の明日の空きだけ（上田を並べない）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("11:00", "12:00"), day=TOMORROW)
        sent, _ = await _say_at(sessions, uid, _now(10, 15), "時田先生で明日お願いします", _tomorrow(None))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert "上田" not in text, text
    assert _found(state) and {pid for pid, _s in _found(state)} <= {ids["tokita"]}, (_found(state), text)


@pytest.mark.asyncio
async def test_named_tomorrow_other_time_after_an_offer_offers_only_that_practitioner():
    """時田先生で明日の15時（時田は 11:00 と 17:00 だけ空き・上田は一日空き）の案内のあと「12時で」：時田の近い枠だけ。上田を並べない。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("11:00", "12:00"), ("17:00", "18:00"), day=TOMORROW)
        await _say_at(sessions, uid, _now(10, 15), "時田先生で明日の15時から60分お願いします", _tomorrow("15:00"))
        before = await _state(sessions, uid)
        sent, _ = await _say_at(sessions, uid, _now(10, 16), "12時でお願いします", _time_only("12:00"))
        state = await _state(sessions, uid)

    text = _text(sent)
    assert before["mode"] == "adjusting", before["mode"]
    assert _found(state), (text, state["mode"])
    assert {pid for pid, _s in _found(state)} <= {ids["tokita"]}, (_found(state), text)
    assert "上田" not in text, text


@pytest.mark.asyncio
async def test_not_named_tomorrow_still_offers_another_practitioner_cd32():
    """指名なし（いつもの先生）の明日の話は今までどおり：時田が埋まっていれば別の担当（上田）の枠も出す（CD32）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids)
        await _day_busy(sessions, ids["tokita"], day=TOMORROW)
        sent, _ = await _say_at(
            sessions, uid, _now(10, 15), "明日の15時から60分でお願いします", _usual("15:00", date=TOMORROW.isoformat())
        )
        if (await _state(sessions, uid))["mode"] == "autopilot_confirm_usual":
            from tests.test_line_same_day_lead_real_db import _press_at

            sent, _ = await _press_at(sessions, uid, _now(10, 15), sent, "はい")
        state = await _state(sessions, uid)

    assert ids["ueda"] in {pid for pid, _s in _found(state)} or "上田" in _text(sent), (_found(state), _text(sent))


@pytest.mark.asyncio
async def test_named_tomorrow_window_with_no_slot_keeps_to_that_practitioner():
    """時田先生で明日の案内のあと「午前中で」（明日の午前は時田が埋まっている）：別の日を案内するときも時田の枠だけ。上田を並べない（A4・D8）。"""
    async with clinic() as (sessions, ids):
        uid, _patient_id, _ = await _ready(sessions, ids, usual=False)
        await _day_busy(sessions, ids["tokita"], ("15:00", "18:00"), day=TOMORROW)
        await _say_at(sessions, uid, _now(10, 15), "時田先生で明日の15時から60分お願いします", _tomorrow("15:00"))
        sent, _ = await _say_at(
            sessions,
            uid,
            _now(10, 16),
            "午前中でお願いします",
            {"intent": "new", "has_reservation_intent": True, "constraints": ["window:09:00-12:00"]},
        )
        state = await _state(sessions, uid)
    text = _text(sent)
    assert "上田" not in text, text
    assert {pid for pid, _s in _found(state)} <= {ids["tokita"]}, (_found(state), text)
