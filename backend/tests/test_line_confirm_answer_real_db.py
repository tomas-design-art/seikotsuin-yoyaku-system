"""LINE自動予約：確認（はい／いいえ）に文字で答えたときの行き先。webhook の入口から流し、予約の状態まで見る。

決めごと（docs/line-autopilot/01_正解の一覧.md・03_場面と言い方の正誤表.md）：
  - Q07・Q34・Q36・CD09・CD71・CD72・CD83・CD84：はっきりした承知だけが はい。「大丈夫です」「はい？」・条件つきは同じ確認の出し直し
  - Q04・Q05・CD16：確認の途中の「行けなくなりました」「キャンセルしたい」。新しい予約は手続きをやめるだけ、変更はその予約の取消の確認
  - P34 A57：「キャンセルしないでください」は、同じ確認の出し直し
  - Q38・Q40・CD07：いいえ のあと、断られた日時だけを外す。メニュー・分数・担当は残す。一緒に言われた新しい希望も受ける
  - CD96・CD106・CD107・CD112：料金の質問・条件がついた はい では進めない。キャンセル料は院長が決めた文で答える（B8）
  - F12・CD93・P20 A27・P34 A27・P35 A27：「早めにお願いします」は、もっと早い時間の枠を探す話
  - CD73：これからの予約が1件だけの人の「両方キャンセルで」は、その1件への はい

AI の読み（polarity・constraints）が外れていても、予約を作る・動かす・消す方へは倒れないことを確かめる。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.api import line
from app.services.open_price import CANCEL_FEE_GUIDANCE
from app.utils.datetime_jst import JST
from tests import test_line_setup_wishes_real_db as setup_wishes
from tests.test_line_booked_replies_real_db import careless_wording  # noqa: F401  （言い回しの代わり。autouse の fixture）
from tests.test_line_change_buttons_real_db import _labels, _reservations_of, _reserve, _set_usual, _setup
from tests.test_line_change_cancel_real_db import _day, _patient, _reservation, _set_state, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say

BOOKING, SLOT, USUAL, PREVIOUS, DATE = "booking", "slot", "usual", "previous", "date"
CHANGE, SAME, CANCEL = "change", "same", "cancel"

# 確認の種類ごとの、待っている状態と、出し直したときの文
WAITS = {
    BOOKING: ("autopilot_booking_confirm", "こちらでご予約をお取りしてよろしいですか"),
    SLOT: ("autopilot_slot_confirm", "よろしいですか"),
    USUAL: ("autopilot_confirm_usual", "こちらの内容でお探ししてよろしいですか"),
    PREVIOUS: ("autopilot_confirm_previous", "前回と同じ施術時間（60分）でよろしいでしょうか"),
    DATE: ("autopilot_date_confirm", "のことでしょうか"),
    CHANGE: ("autopilot_change_confirm", "こちらで変更後のご予約をお取りしてよろしいですか"),
    SAME: ("autopilot_change_confirm", "よろしいですか"),
    CANCEL: ("autopilot_cancel_confirm", "キャンセルしてよろしいですか"),
}

AFFIRMATIVE = {"intent": "other", "polarity": "affirmative"}
NEGATIVE = {"intent": "other", "polarity": "negative"}
PLAIN = {"intent": "other"}
QUESTION = {"intent": "question", "has_reservation_intent": False}
CANCEL_YES = {"intent": "cancel", "polarity": "affirmative"}
CANCEL_NO = {"intent": "cancel", "polarity": "negative"}

MENU_BUTTONS = {"保険診療", "自費診療", "相談したい"}
PRICE = "「メニュー・料金」ページ"
STAYS = "そのまま残っております"


@dataclass
class Scene:
    uid: str
    patient_id: int
    own: int      # これからの予約（5日後 10:00〜11:00・時田・マッスルセラピー60分）
    day: date     # 新しい予約で話している日。時刻は 15:00（slot だけは、選んだ候補の時刻）
    sent: list[dict]


async def _scene(sessions, ids, kind: str) -> Scene:
    """その確認を送ったところまで進める。患者には、これからの予約が1件と、過去の来院が1件ある。"""
    uid, patient_id = await _patient(sessions)
    menus = await _setup(sessions)
    day = _day(9)
    muscle, color = menus["muscle"], menus["self_pay_color"]
    own = await _reserve(sessions, patient_id, ids["tokita"], _day(5), "10:00", 60, muscle, color)
    await _reserve(sessions, patient_id, ids["tokita"], _day(-14), "10:00", 60, muscle, color)
    said = {"intent": "new", "date": day.isoformat(), "duration_minutes": 60, "menu_name": "マッスルセラピー", "practitioner": "時田"}
    draft = {"menu_id": muscle, "menu_name": "マッスルセラピー", "duration_minutes": 60}
    sent: list[dict] = []
    if kind == BOOKING:
        sent, _ = await say(
            sessions, uid, f"{day.month}/{day.day}の15時から時田先生でマッスルセラピー60分で新しく予約したいです", {**said, "time": "15:00"}
        )
    elif kind == SLOT:
        await say(sessions, uid, f"{day.month}/{day.day}に時田先生でマッスルセラピー60分で新しく予約したいです", said)
        sent, _ = await say(sessions, uid, "1", PLAIN)
    elif kind == USUAL:
        await _set_usual(sessions, patient_id, muscle, 60, ids["tokita"])
        sent, _ = await say(sessions, uid, "新しく予約したいです", {"intent": "new", "date": day.isoformat(), "time": "15:00"})
    elif kind == PREVIOUS:
        await _set_state(
            sessions, uid, WAITS[kind][0],
            {**draft, "date": day.isoformat(), "time": "15:00", line._PREVIOUS_MINUTES_KEY: 60},
        )
    elif kind == DATE:
        await _set_state(sessions, uid, WAITS[kind][0], {**draft, "autopilot_pending_date": day.isoformat()})
    if kind in {PREVIOUS, DATE}:
        # 確認の文を一度送らせ、「いま聞いている質問」を本物と同じに覚えさせる。数えた回数は0に戻す
        sent, _ = await say(sessions, uid, "うーん", PLAIN)
        async with sessions() as db:
            await line.merge_user_draft(db, uid, {line._CONFIRM_UNCLEAR_KEY: 0})
            await db.commit()
    elif kind == CHANGE:
        sent, _ = await say(sessions, uid, "予約を15時からに変更したいです", {"intent": "change", "time": "15:00"})
    elif kind == SAME:
        sent, _ = await say(sessions, uid, "予約を10時からに変更したいです", {"intent": "change", "time": "10:00"})
    elif kind == CANCEL:
        sent, _ = await say(sessions, uid, "キャンセルしたい", {"intent": "cancel"})
    assert (await _state(sessions, uid))["mode"] == WAITS[kind][0], _text(sent)
    return Scene(uid, patient_id, own, day, sent)


async def _untouched(sessions, scene: Scene) -> bool:
    """予約が増えても、動いても、消えてもいない。"""
    own = await _reservation(sessions, scene.own)
    start = own.start_time.astimezone(JST)
    rows = await _reservations_of(sessions, scene.patient_id)
    return len(rows) == 2 and own.status == "CONFIRMED" and (start.date(), f"{start:%H:%M}") == (_day(5), "10:00")


async def _asked_again(sessions, scene: Scene, kind: str, sent: list[dict]) -> bool:
    """同じ確認を、［はい］［いいえ］をつけて出し直したか。"""
    mode, asks = WAITS[kind]
    state = await _state(sessions, scene.uid)
    return state["mode"] == mode and asks in _text(sent) and {"はい", "いいえ"} <= set(_labels(sent))


async def _went_ahead(sessions, scene: Scene, kind: str, sent: list[dict]) -> bool:
    """［はい］を押したときと同じ所まで進んだか。"""
    own = await _reservation(sessions, scene.own)
    rows = await _reservations_of(sessions, scene.patient_id)
    mode = (await _state(sessions, scene.uid))["mode"]
    if kind in {BOOKING, SLOT}:
        return len(rows) == 3 and "ご予約を確定しました" in _text(sent)
    if kind == CHANGE:
        return f"{own.start_time.astimezone(JST):%H:%M}" == "15:00" and own.status == "CONFIRMED"
    if kind == SAME:
        return await _untouched(sessions, scene) and "このままで承っております" in _text(sent)
    if kind == CANCEL:
        return own.status == "CANCELLED" and "キャンセルしました" in _text(sent)
    if kind == DATE:
        return mode == "adjusting" and len(rows) == 2
    return mode == "autopilot_booking_confirm" and len(rows) == 2 and "15:00〜16:00" in _text(sent)


def _saturday() -> date:
    day = _day(10)
    while day.weekday() != 5:
        day += timedelta(days=1)
    return day


def _starts(sent: list[dict]) -> list[str]:
    """候補のボタンの開始時刻。"""
    return [label.split()[1] for label in _labels(sent) if label[:2] in {"1.", "2.", "3."}]


async def _unclear(sessions, scene: Scene) -> int:
    return int((await _state(sessions, scene.uid))["draft"].get("autopilot_confirm_unclear") or 0)


# ─── はっきりした承知（CD09・CD71・CD84）。AI が何も読めていなくても進む ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, PREVIOUS, DATE, CHANGE])
@pytest.mark.parametrize("text", ["うん、お願いします", "問題ありません", "それにします", "はい、大丈夫です"])
async def test_a_clear_agreement_goes_ahead(kind, text):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, PLAIN)
        assert await _went_ahead(sessions, scene, kind, sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "text"),
    [
        (BOOKING, "予約します"), (BOOKING, "確定してください"), (BOOKING, "ええ"), (BOOKING, "それで進めてください"),
        (CHANGE, "それで大丈夫です"), (CHANGE, "変更してください"), (USUAL, "いいですよ"), (USUAL, "それでいいです"),
    ],
)
async def test_an_agreement_the_ai_read_as_a_refusal_goes_ahead(kind, text):
    """文字の全体が承知だけの文は、AI が否定と読んでも はい（CD71）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, NEGATIVE)
        assert await _went_ahead(sessions, scene, kind, sent), _text(sent)


# ─── 決まらない返事（Q34・Q36・CD83）。AI がどう読んでも、何も動かさず同じ確認を出し直す ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, PREVIOUS, DATE, CHANGE, SAME, CANCEL])
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("大丈夫です", AFFIRMATIVE), ("大丈夫です", NEGATIVE), ("いいです", AFFIRMATIVE), ("結構です", NEGATIVE),
        ("了解です", AFFIRMATIVE), ("はい？", AFFIRMATIVE), ("え？はい？", AFFIRMATIVE),
    ],
)
async def test_an_undecided_answer_asks_the_same_question_again(kind, text, parse):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        assert await _untouched(sessions, scene), _text(sent)
        assert await _asked_again(sessions, scene, kind, sent), _text(sent)
        assert await _unclear(sessions, scene) == 1
        sent, _ = await press(sessions, scene.uid, sent, "はい")
        assert await _went_ahead(sessions, scene, kind, sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, USUAL, CHANGE])
@pytest.mark.parametrize("text", ["はい、女性の先生で", "はい、短くしてください", "はい、保留で"])
async def test_a_request_the_ai_missed_beside_a_yes_does_not_confirm(kind, text):
    """「はい」に、AI が読み落とした頼みが並ぶ文では確定しない。同じ確認を出し直し、次の はい で進む。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, AFFIRMATIVE)
        assert await _untouched(sessions, scene), _text(sent)
        assert await _asked_again(sessions, scene, kind, sent), _text(sent)
        sent, _ = await press(sessions, scene.uid, sent, "はい")
        assert await _went_ahead(sessions, scene, kind, sent), _text(sent)


# ─── 確認の途中の取消の話（Q04・Q05・CD16） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, PREVIOUS, DATE])
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("行けなくなりました", PLAIN), ("行けなくなったのでお願いします", AFFIRMATIVE), ("都合が悪くなりました", NEGATIVE),
        ("キャンセルしたい", CANCEL_NO),
    ],
)
async def test_withdrawing_from_a_new_booking_only_ends_the_procedure(kind, text, parse):
    """新しい予約の手続きをやめるだけ。前からある予約には触れず、残っていることを伝える（Q05）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        state = await _state(sessions, scene.uid)
        assert await _untouched(sessions, scene), _text(sent)

    assert state["mode"] == "idle" and "取りやめました" in _text(sent) and STAYS in _text(sent), _text(sent)
    assert not state["draft"].get("menu_id") and not state["draft"].get("date")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [CHANGE, SAME])
@pytest.mark.parametrize(
    ("text", "parse"),
    [("行けなくなりました", PLAIN), ("行けなくなったのでお願いします", AFFIRMATIVE), ("キャンセルしたい", CANCEL_NO)],
)
async def test_withdrawing_from_a_change_asks_to_cancel_that_reservation(kind, text, parse):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        assert await _untouched(sessions, scene), _text(sent)
        assert await _asked_again(sessions, scene, CANCEL, sent), _text(sent)
        sent, _ = await press(sessions, scene.uid, sent, "はい")
        assert await _went_ahead(sessions, scene, CANCEL, sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, PREVIOUS, DATE, CHANGE, SAME, CANCEL])
@pytest.mark.parametrize(
    ("text", "parse"),
    [("キャンセルしないでください", CANCEL_NO), ("取り消さなくて大丈夫です", CANCEL_YES), ("取り消しは無しで", CANCEL_YES)],
)
async def test_asking_not_to_cancel_keeps_the_same_question(kind, text, parse):
    """取り消さないで、という文は、手続きを終わらせない・取り消さない・はい と読まない（Q07・P34 A57）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        assert await _untouched(sessions, scene), _text(sent)
        assert await _asked_again(sessions, scene, kind, sent), _text(sent)

    assert "取りやめました" not in _text(sent)


# ─── 希望のつかない いいえ（Q38・P11・P12・P19・P20） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT])
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("いいえ", NEGATIVE), ("どれも無理です", NEGATIVE), ("その時間は難しいです", PLAIN),
        ("いいえ、別の日で", {"intent": "new", "polarity": "negative"}),
    ],
)
async def test_refusing_the_shown_time_keeps_the_menu_and_asks_for_another_time(kind, text, parse):
    """断られたのは日時だけ。メニュー・分数・担当は聞き直さない。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        draft = (await _state(sessions, scene.uid))["draft"]
        assert await _untouched(sessions, scene), _text(sent)
        assert "日時" in _text(sent) and "施術時間" not in _text(sent) and "メニュー" not in _text(sent), _text(sent)
        assert not _starts(sent) and not draft.get("date") and not draft.get("time"), draft

        day = scene.day
        sent, _ = await say(
            sessions, scene.uid, f"{day.month}/{day.day}の16時でお願いします",
            {"intent": "new", "date": day.isoformat(), "time": "16:00", "polarity": "affirmative"},
        )
        assert await _asked_again(sessions, scene, BOOKING, sent), _text(sent)
        assert "16:00〜17:00（担当: 見本 時田・メニュー: マッスルセラピー）" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [USUAL, PREVIOUS])
@pytest.mark.parametrize(("text", "parse"), [("どれも無理です", NEGATIVE), ("その時間は難しいです", NEGATIVE), ("その時間は行けません", PLAIN)])
async def test_refusing_only_the_time_does_not_ask_the_menu_or_the_minutes(kind, text, parse):
    """いつもの・前回と同じ分数の確認で、時刻だけを断る（P11 A31・P12 A31）。日付と内容は残して、時刻を聞く。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        draft = (await _state(sessions, scene.uid))["draft"]
        assert await _untouched(sessions, scene), _text(sent)
        assert "時" in _text(sent) and not MENU_BUTTONS & set(_labels(sent)) and "何分" not in _text(sent), _text(sent)
        assert draft.get("date") == scene.day.isoformat() and not draft.get("time"), draft

        sent, _ = await say(sessions, scene.uid, "16時でお願いします", {"intent": "new", "time": "16:00", "polarity": "affirmative"})
        assert "16:00" in _text(sent) or await _asked_again(sessions, scene, kind, sent), _text(sent)
        while (await _state(sessions, scene.uid))["mode"] != WAITS[BOOKING][0]:  # いつもの・前回の確認が残っていれば、答える
            sent, _ = await press(sessions, scene.uid, sent, "はい")
        assert "16:00〜17:00" in _text(sent) and "マッスルセラピー" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_no_to_the_usual_menu_shows_the_menu_buttons():
    """「いいえ」だけは、いつもの内容を断っている（Q38・IN26）。日時の下書きは残す。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, USUAL)
        sent, _ = await say(sessions, scene.uid, "いいえ", NEGATIVE)
        draft = (await _state(sessions, scene.uid))["draft"]

    assert MENU_BUTTONS <= set(_labels(sent)), _labels(sent)
    assert (draft.get("date"), draft.get("time")) == (scene.day.isoformat(), "15:00")


# ─── いいえ と新しい希望が1通（Q40・CD07・P11・P12・P19・P20・P21・P34 の A47） ───


# 「土曜の午後」の AI の読み方。時間帯を範囲で返し、時刻を補うことがある。範囲を返さないこともある
READS_THE_PERIOD = [{"time": "14:00", "constraints": ["window:12:00-24:00"]}, {"constraints": ["window:12:00-18:00"]}, {}]


@pytest.mark.asyncio
@pytest.mark.parametrize("reading", READS_THE_PERIOD, ids=["range-and-time", "range", "nothing"])
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, DATE, CHANGE])
async def test_no_with_a_day_and_a_part_of_the_day_shows_the_candidates(kind, reading):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        saturday = _saturday()
        sent, _ = await say(
            sessions, scene.uid, "いいえ、土曜の午後で",
            {"intent": "change" if kind == CHANGE else "new", "date": saturday.isoformat(), "polarity": "negative", **reading},
        )
        draft = (await _state(sessions, scene.uid))["draft"]
        assert await _untouched(sessions, scene), _text(sent)

    assert _starts(sent) and all(start >= "12:00" for start in _starts(sent)), _text(sent)
    assert f"{saturday.month}/{saturday.day}" in _text(sent), _text(sent)
    assert "15:00" not in _starts(sent), "断られた時刻を候補に混ぜない"
    assert not MENU_BUTTONS & set(_labels(sent))
    if kind != CHANGE:
        assert draft.get("duration_minutes") == 60 and draft.get("menu_name") == "マッスルセラピー", draft


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, CHANGE])
@pytest.mark.parametrize("text", ["いえ、17時がいいです", "いいえ、17時でお願いします"])
async def test_no_with_another_time_shows_the_confirmation_of_that_time(kind, text):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(
            sessions, scene.uid, text, {"intent": "change" if kind == CHANGE else "new", "time": "17:00", "polarity": "negative"}
        )
        assert await _untouched(sessions, scene), _text(sent)
        assert await _asked_again(sessions, scene, CHANGE if kind == CHANGE else BOOKING, sent), _text(sent)

    assert "17:00〜18:00（担当: 見本 時田・メニュー: マッスルセラピー）" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse", "shown"),
    [
        ("いいえ、上田先生でお願いします", {"practitioner": "上田"}, "15:00〜16:00（担当: 見本 上田"),
        ("いいえ、30分で", {"duration_minutes": 30}, "15:00〜15:30（担当: 見本 時田"),
    ],
)
async def test_no_to_the_usual_with_another_person_or_length_keeps_the_rest(text, parse, shown):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, USUAL)
        sent, _ = await say(sessions, scene.uid, text, {"intent": "new", "polarity": "negative", **parse})
        assert await _untouched(sessions, scene) and await _asked_again(sessions, scene, BOOKING, sent), _text(sent)

    assert shown in _text(sent) and "マッスルセラピー" in _text(sent), _text(sent)


@pytest.mark.asyncio
async def test_no_with_a_time_to_the_day_question_asks_only_the_day():
    """日を聞き返している確認への「いいえ、17時で」。17時は覚え、日付だけを聞く（P21 A47）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, DATE)
        sent, _ = await say(sessions, scene.uid, "いいえ、17時で", {"intent": "new", "time": "17:00", "polarity": "negative"})
        draft = (await _state(sessions, scene.uid))["draft"]
        assert "希望日" in _text(sent) and "お時間" not in _text(sent), _text(sent)
        assert draft.get("time") == "17:00" and not draft.get("date"), draft

        day = scene.day
        sent, _ = await say(sessions, scene.uid, f"{day.month}/{day.day}で", {"intent": "new", "date": day.isoformat()})
        assert await _asked_again(sessions, scene, BOOKING, sent) and "17:00〜18:00" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("reading", READS_THE_PERIOD, ids=["range-and-time", "range", "nothing"])
async def test_no_with_a_new_day_to_the_previous_length_keeps_the_day(reading):
    """前回と同じ分数の確認への「いいえ、土曜の午後で」。土曜の午後は覚え、決まらない分数だけを聞く（P12 A47）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, PREVIOUS)
        saturday = _saturday()
        sent, _ = await say(
            sessions, scene.uid, "いいえ、土曜の午後で",
            {"intent": "new", "date": saturday.isoformat(), "polarity": "negative", **reading},
        )
        draft = (await _state(sessions, scene.uid))["draft"]
        assert "何分" in _text(sent), _text(sent)
        assert draft.get("date") == saturday.isoformat() and not draft.get("time") and not draft.get("duration_minutes"), draft

        sent, _ = await say(sessions, scene.uid, "60分", {"intent": "new", "duration_minutes": 60})
        assert _starts(sent) and all(start >= "12:00" for start in _starts(sent)), _text(sent)
        assert f"{saturday.month}/{saturday.day}" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("reading", READS_THE_PERIOD, ids=["range-and-time", "range", "nothing"])
async def test_a_part_of_the_day_said_to_the_usual_without_no_shows_the_candidates(reading):
    """いつもの確認への「土曜の午後でお願いします」。いつもの を聞き直さず、その時間帯の候補を出す（P11 A11）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, USUAL)
        saturday = _saturday()
        sent, _ = await say(
            sessions, scene.uid, "土曜の午後でお願いします",
            {"intent": "new", "date": saturday.isoformat(), "polarity": "affirmative", **reading},
        )
        draft = (await _state(sessions, scene.uid))["draft"]
        assert await _untouched(sessions, scene), _text(sent)

    assert _starts(sent) and all(start >= "12:00" for start in _starts(sent)), _text(sent)
    assert f"{saturday.month}/{saturday.day}" in _text(sent), _text(sent)
    assert draft.get("duration_minutes") == 60 and draft.get("menu_name") == "マッスルセラピー", draft


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [USUAL, PREVIOUS])
async def test_another_time_said_without_yes_or_no_is_kept_and_the_question_is_asked_again(kind):
    """「17時でお願いします」。言われた時刻だけを差し替え、ほかは残して同じ確認を出し直す（P11・P12 の A07）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(
            sessions, scene.uid, "17時でお願いします", {"intent": "new", "time": "17:00", "polarity": "affirmative"}
        )
        assert await _untouched(sessions, scene) and await _asked_again(sessions, scene, kind, sent), _text(sent)
        assert await _unclear(sessions, scene) == 0
        sent, _ = await press(sessions, scene.uid, sent, "はい")
        assert await _asked_again(sessions, scene, BOOKING, sent), _text(sent)

    assert f"{scene.day.month}/{scene.day.day}" in _text(sent) and "17:00〜18:00" in _text(sent), _text(sent)


# ─── 「別の日で」（A47・A53）。断られたのは日付だけ ───


ANOTHER_DAY = [
    ("いいえ、別の日で", {"intent": "new", "polarity": "negative"}),
    ("違います、別の日で", NEGATIVE),
    ("別の日でお願いします", AFFIRMATIVE),
    ("行けなくなったので別の日にしたいです", CANCEL_YES),
    ("急用で行けなくなりました。来週に回せますか", CANCEL_NO),
    ("その日は行けなくなりました", CANCEL_YES),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [CHANGE, SAME])
@pytest.mark.parametrize(("text", "parse"), ANOTHER_DAY)
async def test_another_day_at_the_change_confirmation_asks_the_day_and_keeps_the_rest(kind, text, parse):
    """何日に変えるかを聞く。4つのボタンも、取消の確認も出さない（P34・P35 の A47・A53）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        assert await _untouched(sessions, scene), _text(sent)
        assert "何日" in _text(sent) and not _labels(sent), (_text(sent), _labels(sent))
        assert "キャンセル" not in _text(sent)

        # 日を答えたら、確認に出していた時刻・担当・施術時間のまま、その日の確認を出す
        day = scene.day
        sent, _ = await say(
            sessions, scene.uid, f"{day.month}/{day.day}でお願いします", {"intent": "change", "date": day.isoformat()}
        )
        start, end = ("15:00", "16:00") if kind == CHANGE else ("10:00", "11:00")
        assert await _asked_again(sessions, scene, CHANGE, sent), _text(sent)
        assert f"{day.month}/{day.day}" in _text(sent) and f"{start}〜{end}（担当: 見本 時田" in _text(sent), _text(sent)
        assert await _untouched(sessions, scene)

        sent, _ = await press(sessions, scene.uid, sent, "はい")
        own = (await _reservation(sessions, scene.own)).start_time.astimezone(JST)
        assert (own.date(), f"{own:%H:%M}") == (day, start), _text(sent)


@pytest.mark.asyncio
async def test_a_day_answered_with_a_time_uses_the_time_just_said():
    """「何日に変更なさいますか？」に、時刻も添えて答えたとき。前の時刻より、いま言われた時刻を使う。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, CHANGE)
        await say(sessions, scene.uid, "いいえ、別の日で", {"intent": "change", "polarity": "negative"})
        day = scene.day
        sent, _ = await say(
            sessions, scene.uid, f"{day.month}/{day.day}の17時でお願いします",
            {"intent": "change", "date": day.isoformat(), "time": "17:00"},
        )
        assert await _untouched(sessions, scene) and await _asked_again(sessions, scene, CHANGE, sent), _text(sent)

    assert f"{day.month}/{day.day}" in _text(sent) and "17:00〜18:00" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("reading", READS_THE_PERIOD, ids=["range-and-time", "range", "nothing"])
async def test_a_day_answered_with_a_part_of_the_day_shows_the_candidates(reading):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, CHANGE)
        await say(sessions, scene.uid, "いいえ、別の日で", {"intent": "change", "polarity": "negative"})
        saturday = _saturday()
        sent, _ = await say(
            sessions, scene.uid, "土曜の午後で", {"intent": "change", "date": saturday.isoformat(), **reading}
        )
        assert await _untouched(sessions, scene), _text(sent)

    assert _starts(sent) and all(start >= "12:00" for start in _starts(sent)), _text(sent)
    assert f"{saturday.month}/{saturday.day}" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, PREVIOUS, DATE])
@pytest.mark.parametrize(("text", "parse"), ANOTHER_DAY)
async def test_another_day_in_a_new_booking_keeps_the_menu_and_the_length(kind, text, parse):
    """予約の手続きは続ける。メニューのボタンも、施術時間の質問も、取消の確認も出さない（P11・P12・P19・P20・P21 の A53）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        state = await _state(sessions, scene.uid)
        assert await _untouched(sessions, scene), _text(sent)
        assert "日" in _text(sent) and not MENU_BUTTONS & set(_labels(sent)), _text(sent)
        assert "何分" not in _text(sent) and "キャンセル" not in _text(sent) and "取りやめ" not in _text(sent), _text(sent)
        assert state["mode"] not in {"idle", *(mode for mode, _ in WAITS.values())}, state["mode"]
        assert not state["draft"].get("date"), state["draft"]
        assert state["draft"].get("duration_minutes") == 60 and state["draft"].get("menu_name") == "マッスルセラピー"

        day = scene.day + timedelta(days=1)
        sent, _ = await say(
            sessions, scene.uid, f"{day.month}/{day.day}の16時でお願いします",
            {"intent": "new", "date": day.isoformat(), "time": "16:00", "polarity": "affirmative"},
        )
        while (await _state(sessions, scene.uid))["mode"] == WAITS[PREVIOUS][0]:  # 前回と同じ分数かの確認は、まだ済んでいない
            sent, _ = await press(sessions, scene.uid, sent, "はい")
        assert await _asked_again(sessions, scene, BOOKING, sent), _text(sent)
        assert f"{day.month}/{day.day}" in _text(sent) and "16:00〜17:00" in _text(sent), _text(sent)


# ─── 会話をやめるかの AI の読み取りが、確認への返事を「やめる」「最初から」と読んでも、話していた中身を消さない ───


def _control(action: str) -> AsyncMock:
    return AsyncMock(return_value={"action": action, "confidence": "high"})


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["abandon_booking", "restart_booking"])
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, CHANGE, CANCEL])
@pytest.mark.parametrize("text", ["大丈夫です", "了解です", "はい？", "え？はい？", "うーん", "キャンセルしないでください"])
async def test_the_abandon_reading_does_not_drop_an_undecided_answer(kind, action, text):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        with patch("app.api.line.classify_conversation_control", new=_control(action)):
            sent, _ = await say(sessions, scene.uid, text, NEGATIVE)
        assert await _untouched(sessions, scene) and await _asked_again(sessions, scene, kind, sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["abandon_booking", "restart_booking"])
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL])
async def test_the_abandon_reading_does_not_drop_a_refusal_of_the_shown_time(kind, action):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        with patch("app.api.line.classify_conversation_control", new=_control(action)):
            sent, _ = await say(sessions, scene.uid, "その時間は難しいです", NEGATIVE)
            state = await _state(sessions, scene.uid)
            assert await _untouched(sessions, scene), _text(sent)
            assert state["mode"] == "waiting_datetime" and "時" in _text(sent), (state["mode"], _text(sent))
            assert state["draft"].get("menu_name") == "マッスルセラピー" and state["draft"].get("duration_minutes") == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["abandon_booking", "restart_booking"])
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, CHANGE])
async def test_the_abandon_reading_does_not_drop_the_new_wish(kind, action):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        saturday = _saturday()
        with patch("app.api.line.classify_conversation_control", new=_control(action)):
            sent, _ = await say(
                sessions, scene.uid, "いいえ、土曜の午後で",
                {"intent": "change" if kind == CHANGE else "new", "date": saturday.isoformat(), "polarity": "negative",
                 **READS_THE_PERIOD[0]},
            )
        assert await _untouched(sessions, scene), _text(sent)

    assert _starts(sent) and f"{saturday.month}/{saturday.day}" in _text(sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["今回は見送ります", "また今度にします", "後日にします"])
async def test_leaving_it_for_another_time_is_still_read_by_the_ai(text):
    """見送る・後日にする文は、今までどおり会話をやめる読み取りに聞く（正解 A42）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, BOOKING)
        control = _control("abandon_booking")
        with patch("app.api.line.classify_conversation_control", new=control):
            await say(sessions, scene.uid, text, NEGATIVE)
        assert control.await_count == 1 and await _untouched(sessions, scene)
        assert (await _state(sessions, scene.uid))["mode"] == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, PREVIOUS, DATE, CHANGE])
async def test_giving_up_the_procedure_still_ends_it(kind):
    """「やっぱりやめます」は、今までどおり手続きをやめて、前からある予約が残っていることを伝える（Q06）。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        with patch("app.api.line.classify_conversation_control", new=_control("abandon_booking")):
            sent, _ = await say(sessions, scene.uid, "やっぱりやめます", NEGATIVE)
        assert await _untouched(sessions, scene), _text(sent)
        assert (await _state(sessions, scene.uid))["mode"] == "idle"

    assert "残っております" in _text(sent), _text(sent)


# ─── 料金の質問・条件がついた はい（CD96・CD106・CD107） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, PREVIOUS, DATE, CHANGE, SAME, CANCEL])
@pytest.mark.parametrize(
    "text", ["はい、追加料金がかからないならお願いします", "はい。いくらですか？", "お願いします、料金はかかりますか？"]
)
async def test_yes_with_an_open_price_question_answers_the_price_and_asks_again(kind, text):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, AFFIRMATIVE)
        assert await _untouched(sessions, scene), _text(sent)
        assert PRICE in _text(sent) and await _asked_again(sessions, scene, kind, sent), _text(sent)
        assert await _unclear(sessions, scene) == 0  # 意味は分かっている
        sent, _ = await say(sessions, scene.uid, "はい", AFFIRMATIVE)
        assert await _went_ahead(sessions, scene, kind, sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, USUAL, CHANGE, CANCEL])
async def test_yes_that_only_mentions_the_price_goes_ahead(kind):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, "料金は分かっているのでお願いします", AFFIRMATIVE)
        assert await _went_ahead(sessions, scene, kind, sent), _text(sent)

    assert PRICE not in _text(sent), "尋ねていない料金の案内を付けない"


# ─── キャンセル料がかかるかの質問（CD112） ───


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [BOOKING, SLOT, USUAL, PREVIOUS, DATE, CHANGE, SAME, CANCEL])
@pytest.mark.parametrize(
    ("text", "parse"),
    [("キャンセル料はかかりますか？", QUESTION), ("はい。キャンセル料はいくらですか？", AFFIRMATIVE)],
)
async def test_a_question_about_the_cancellation_fee_points_to_the_clinic_phone(kind, text, parse):
    """決めが無い事実なので、かかるとも、かからないとも、料金のページとも答えない。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, parse)
        assert await _untouched(sessions, scene), _text(sent)
        assert CANCEL_FEE_GUIDANCE in _text(sent) and PRICE not in _text(sent), _text(sent)
        assert await _asked_again(sessions, scene, kind, sent), _text(sent)
        assert await _unclear(sessions, scene) == 0
        sent, _ = await say(sessions, scene.uid, "はい", AFFIRMATIVE)
        assert await _went_ahead(sessions, scene, kind, sent), _text(sent)


@pytest.mark.asyncio
async def test_the_cancellation_fee_question_outside_a_procedure_is_answered():
    async with clinic() as (sessions, ids):
        uid, _ = await _patient(sessions)
        await _setup(sessions)
        sent, _ = await say(sessions, uid, "キャンセル料はかかりますか？", QUESTION)
        state = await _state(sessions, uid)

    assert CANCEL_FEE_GUIDANCE in _text(sent) and PRICE not in _text(sent), _text(sent)
    assert state["mode"] == "idle"


@pytest.mark.asyncio
async def test_accepting_the_cancellation_fee_is_not_a_question():
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, CANCEL)
        sent, _ = await say(sessions, scene.uid, "キャンセル料は払いますので、お願いします", AFFIRMATIVE)
        assert await _went_ahead(sessions, scene, CANCEL, sent), _text(sent)


# ─── 「早めにお願いします」「遅めでお願いします」（F12・CD93）。AI が向きを返さなくても、はい と読まない ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "text", "before", "after"),
    [
        (CHANGE, "早めにお願いします", "15:00", None),
        (CHANGE, "遅めでお願いします", None, "15:00"),
        (BOOKING, "早めにお願いします", "15:00", None),
        (BOOKING, "遅めでお願いします", None, "15:00"),
        (SLOT, "遅めでお願いします", None, "09:00"),
        (SAME, "早めにお願いします", "10:00", None),
        (SAME, "遅めでお願いします", None, "10:00"),
    ],
)
async def test_earlier_or_later_looks_for_another_slot(kind, text, before, after):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, text, AFFIRMATIVE)
        assert await _untouched(sessions, scene), _text(sent)

    starts = _starts(sent)
    assert starts, _text(sent)
    assert all((before is None or start < before) and (after is None or start > after) for start in starts), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [USUAL, PREVIOUS])
async def test_earlier_is_not_a_yes_to_the_usual(kind):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, kind)
        sent, _ = await say(sessions, scene.uid, "早めにお願いします", AFFIRMATIVE)
        assert await _untouched(sessions, scene), _text(sent)
        assert (await _state(sessions, scene.uid))["mode"] != WAITS[BOOKING][0], _text(sent)

    assert not _starts(sent) or all(start < "15:00" for start in _starts(sent)), _text(sent)


# ─── 取消の確認（Q07・CD72・CD73） ───


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("キャンセルしたい", CANCEL_NO), ("取り消してください", NEGATIVE), ("行けなくなりました", NEGATIVE), ("お願いします", PLAIN),
        ("無理になりました", PLAIN), ("行くのをやめます", NEGATIVE), ("都合がつかなくなりました", PLAIN), ("行けそうにないです", NEGATIVE),
        ("はい、大丈夫です", NEGATIVE), ("OK, cancel it", PLAIN), ("キャンセルで", PLAIN), ("はい、キャンセルで", NEGATIVE),
        ("全部キャンセルで", CANCEL_YES), ("両方キャンセルで", CANCEL_NO),
    ],
)
async def test_a_clear_wish_to_cancel_cancels(text, parse):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, CANCEL)
        sent, _ = await say(sessions, scene.uid, text, parse)
        assert await _went_ahead(sessions, scene, CANCEL, sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "parse"),
    [
        ("日を改めます", NEGATIVE), ("日を改めます", CANCEL_YES), ("また今度で", NEGATIVE), ("やめておきます", CANCEL_YES),
        ("キャンセルできますか？", CANCEL_YES), ("キャンセルしなくていいです", CANCEL_YES), ("やっぱりキャンセルしません", CANCEL_YES),
        ("いいえ、キャンセルでお願いします", CANCEL_YES), ("はい、違います", PLAIN), ("はい、違います", CANCEL_YES),
        ("はい、駐車場を教えてください。よろしくお願いします", CANCEL_YES),
    ],
)
async def test_an_answer_that_does_not_say_which_keeps_the_cancel_question(text, parse):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, CANCEL)
        sent, _ = await say(sessions, scene.uid, text, parse)
        assert await _untouched(sessions, scene) and await _asked_again(sessions, scene, CANCEL, sent), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [PLAIN, CANCEL_YES, AFFIRMATIVE])
@pytest.mark.parametrize("text", ["はい、30分遅れます", "はい、もっと早い時間がいいです", "はい、上田先生でお願いします"])
async def test_yes_followed_by_another_matter_does_not_cancel(text, parse):
    """AI が別の話を読み落としても、取り消さない。どの受け方になるかは、その話による。"""
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, CANCEL)
        sent, _ = await say(sessions, scene.uid, text, parse)
        assert await _untouched(sessions, scene), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["いいえ", "やっぱりやめます", "いえ、結構です"])
async def test_no_to_the_cancel_question_keeps_the_reservation(text):
    async with clinic() as (sessions, ids):
        scene = await _scene(sessions, ids, CANCEL)
        sent, _ = await say(sessions, scene.uid, text, CANCEL_YES)
        assert await _untouched(sessions, scene), _text(sent)
        assert (await _state(sessions, scene.uid))["mode"] == "idle"

    assert "残っております" in _text(sent), _text(sent)


# ─── 新規登録として進めるか（P38・CD71・CD83）。患者の数まで見る ───


async def _at_registration(sessions) -> int:
    await _setup(sessions)
    await setup_wishes._enter(sessions, setup_wishes.CONFIRM_NEW)
    return await setup_wishes._patient_count(sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [PLAIN, NEGATIVE])
@pytest.mark.parametrize("text", ["はい、大丈夫です", "それで大丈夫です", "予約します", "確定してください", "それにします", "新しく登録してください"])
async def test_a_clear_agreement_registers_the_person(text, parse):
    async with clinic() as (sessions, _ids):
        before = await _at_registration(sessions)
        sent, _ = await say(sessions, setup_wishes.UID, text, parse)
        assert await setup_wishes._patient_count(sessions) == before + 1, _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [PLAIN, AFFIRMATIVE])
@pytest.mark.parametrize("text", ["はい？", "え？はい？", "大丈夫です", "いいです", "了解です"])
async def test_an_undecided_answer_does_not_register(text, parse):
    async with clinic() as (sessions, _ids):
        before = await _at_registration(sessions)
        sent, _ = await say(sessions, setup_wishes.UID, text, parse)
        assert await setup_wishes._patient_count(sessions) == before, _text(sent)
        assert (await _state(sessions, setup_wishes.UID))["mode"] == setup_wishes.CONFIRM_NEW
    assert setup_wishes._asks(sent, setup_wishes.CONFIRM_NEW), _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("parse", [PLAIN, AFFIRMATIVE, NEGATIVE])
@pytest.mark.parametrize("text", ["いいえ", "登録はしたくないです", "違います"])
async def test_a_refusal_does_not_register(text, parse):
    async with clinic() as (sessions, _ids):
        before = await _at_registration(sessions)
        sent, _ = await say(sessions, setup_wishes.UID, text, parse)
        assert await setup_wishes._patient_count(sessions) == before, _text(sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["はい。いくらですか？", "はい、追加料金がかからないならお願いします", "キャンセル料はかかりますか？"])
async def test_an_open_price_question_does_not_register_yet(text):
    """料金を尋ねている間は登録しない。案内のあと、次の はい で登録する（CD106・CD107 と同じ扱い）。"""
    async with clinic() as (sessions, _ids):
        before = await _at_registration(sessions)
        sent, _ = await say(sessions, setup_wishes.UID, text, AFFIRMATIVE)
        assert await setup_wishes._patient_count(sessions) == before, _text(sent)
        assert (await _state(sessions, setup_wishes.UID))["mode"] == setup_wishes.CONFIRM_NEW, _text(sent)
        sent, _ = await say(sessions, setup_wishes.UID, "はい", AFFIRMATIVE)
        assert await setup_wishes._patient_count(sessions) == before + 1, _text(sent)
