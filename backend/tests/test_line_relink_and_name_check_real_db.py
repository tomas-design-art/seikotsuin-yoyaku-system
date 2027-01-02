"""LINE自動予約：別の LINE からの登録と、名前も照らす本人確認。本物の PostgreSQL で固定する。

オーナーの判断（docs/line-autopilot/01_正解の一覧.md の A9・A12・A13、03 の Q32・Q42・CD66）：
  - 本人確認は電話番号だけでなく名前も照らす。電話番号は合うが名前が違うとき（家族の番号など）はつながず、
    読み仮名と生年月日の2段目へ進む（CD66）
  - 登録済みの患者さんが別の LINE から登録しようとしたら、自動ではつながず医院への電話を案内する。
    スタッフが前の LINE を外したあとは登録できる（A13）
  - つながらなかったときに、新しい患者さんの行を残さない（CD66）
  - 自動の返事を止めた患者さんは、「新規登録」と言って進んでも、別の行で自動の返事が動き出さない（A12・CD65）
  - 本人確認の途中で言われた希望は、2段目に進んでも消えない（Q32・CD17）
Claude Code が決めたことは services/line_identity_match.py の頭書きに根拠と一緒に書いてある。
"""
from __future__ import annotations

import asyncio
from datetime import date
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.api import line
from app.models.patient import Patient
from tests.test_line_change_cancel_real_db import _set_state, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, say
from tests.test_line_identity_wish_real_db import _USUAL_PARSE, _registered_regular
from tests.test_line_identity_wish_real_db import _PHONE as REGULAR_PHONE
from tests.test_line_staff_stop_real_db import STOP, _rows, _webhook, deliver, event, outside_world, press

# 実在しない氏名・電話・生年月日（見本）。say の LINE の表示名は「記録 太郎」、deliver は「見本 花子」
PHONE, BIRTH = "09000000000", date(1990, 4, 1)
OTHER = {"intent": "other", "has_reservation_intent": False}
NAME_PHONE, READING_BIRTH, CONFIRM_NEW = (
    "autopilot_setup_name_phone", "autopilot_setup_reading_birth", "autopilot_setup_confirm_new",
)
NOT_FOUND_BY_PHONE = "電話番号では照合できませんでした"
CALL_US = "医院に直接お電話ください"
LINKED = "LINE連携が完了しました"

HANAKO = dict(name="見本 花子", last_name="見本", first_name="花子", reading="みほん はなこ", birth_date=BIRTH)
HANAKO_KANJI_ONLY = dict(name="見本 花子", last_name="見本", first_name="花子")


async def _add(sessions, *, line_id: str | None = None, phone: str | None = PHONE, **fields) -> int:
    async with sessions() as db:
        patient = Patient(phone=phone, line_id=line_id, line_autopilot_enabled=bool(line_id), **fields)
        db.add(patient)
        await db.commit()
        return patient.id


async def _links(sessions) -> list[tuple]:
    return [(p.id, p.line_id, bool(p.line_autopilot_enabled)) for p in await _rows(sessions, Patient)]


async def _talk(sessions, uid: str, *lines: str) -> str:
    """合言葉で本人確認を始めて、続けて言う。最後の返事を返す。"""
    await say(sessions, uid, line.AUTOPILOT_SETUP_KEYWORD, OTHER)
    sent = []
    for words in lines:
        sent, _ = await say(sessions, uid, words, OTHER)
    return _text(sent)


def _uid() -> str:
    return f"U-{uuid4().hex}"


# ─── (1) 名前も照らす ───

# 登録の側の書き方 → LINE で書いた文。どれも本人
SAME_PERSON = {
    "そのまま": (HANAKO, f"見本 花子 {PHONE}"),
    "空白なし": (HANAKO, f"見本花子 {PHONE}"),
    "登録が空白なし": (dict(name="見本花子"), f"見本　花子です {PHONE}"),
    "登録が全角の空白": (dict(name="見本　花子"), f"見本花子と申します。{PHONE}です。"),
    "登録に敬称": (dict(name="見本 花子 様"), f"見本 花子 {PHONE}"),
    "文の中の名前": (HANAKO, f"予約をお願いします。見本花子です。電話は{PHONE}です"),
    "ひらがなで書いた": (HANAKO, f"みほん はなこ {PHONE}"),
    "半角カナで書いた": (HANAKO, f"ﾐﾎﾝ ﾊﾅｺ {PHONE}"),
    "読みと電話番号の間に言葉": (HANAKO, f"名前はみほんはなこです、電話番号は{PHONE}です"),
    "姓と名のフリガナで登録": (
        dict(name="見本 花子", last_name="見本", first_name="花子", last_name_kana="ミホン", first_name_kana="ハナコ"),
        f"みほんはなこ {PHONE}",
    ),
    "登録の名前がカナ": (dict(name="ミホン ハナコ"), f"みほん はなこ {PHONE}"),
    "名がひらがな": (dict(name="見本 さくら", last_name="見本", first_name="さくら"), f"見本 さくら {PHONE}"),
    "旧字で登録": (dict(name="髙橋 花子"), f"高橋 花子 {PHONE}"),
    "旧字で書いた": (dict(name="山崎 花子"), f"山﨑 花子 {PHONE}"),
    "さいとう": (dict(name="斉藤 花子"), f"齋藤 花子 {PHONE}"),
    "姓だけの登録": (dict(name="見本", last_name="見本"), f"見本 花子 {PHONE}"),
    "姓だけの登録・空白なし": (dict(name="見本", last_name="見本"), f"見本花子 {PHONE}"),
    "英字で姓名が逆": (dict(name="Hanako Mihon"), f"MIHON HANAKO {PHONE}"),
    "読み仮名も添えた": (HANAKO_KANJI_ONLY, f"見本 花子（みほん はなこ） {PHONE}"),
}


@pytest.mark.parametrize("case", list(SAME_PERSON))
@pytest.mark.asyncio
async def test_the_same_person_is_linked_however_the_name_is_written(case):
    registered, words = SAME_PERSON[case]
    async with clinic() as (sessions, _ids):
        uid = _uid()
        patient_id = await _add(sessions, **registered)
        reply = await _talk(sessions, uid, words)
        links = await _links(sessions)

    assert links == [(patient_id, uid, True)], reply
    assert LINKED in reply


@pytest.mark.parametrize("name", ["見本 花子", "みほん はなこ"])
@pytest.mark.asyncio
async def test_the_name_and_the_phone_may_come_in_two_messages(name):
    """名前を先に、電話番号をあとから。先に書いた名前（仮名でも）で照らす。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        patient_id = await _add(sessions, **HANAKO)
        reply = await _talk(sessions, uid, name, f"電話番号は{PHONE}です")
        links = await _links(sessions)

    assert links == [(patient_id, uid, True)], reply


@pytest.mark.asyncio
async def test_a_person_who_only_sends_the_phone_is_checked_by_the_line_display_name():
    """電話番号だけを送った人は、今までどおり LINE の表示名（記録 太郎）を名前として使う。「いつもの」は名前と数えない。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        patient_id = await _add(sessions, name="記録 太郎")
        reply = await _talk(sessions, uid, "いつものでお願いします", PHONE)
        links = await _links(sessions)

    assert links == [(patient_id, uid, True)], reply


# 登録の側 → LINE で書いた文。別の人、または同じ人と言い切れない
NOT_SURELY_THE_SAME = {
    "家族（漢字）": (HANAKO, f"見本 太郎 {PHONE}"),
    "家族（仮名）": (HANAKO, f"みほん たろう {PHONE}"),
    "家族・姓も違う": (HANAKO, f"記録 次郎 {PHONE}"),
    "本人の母": (HANAKO, f"見本花子の母です {PHONE}"),
    "本人の夫（名乗りつき）": (HANAKO, f"見本 花子の夫の見本 太郎です {PHONE}"),
    "一字ちがい": (dict(name="小林 一", last_name="小林", first_name="一"), f"小林一郎 {PHONE}"),
    "姓だけ書いた": (HANAKO, f"見本 {PHONE}"),
    "仮の名前・不明": (dict(name="不明"), f"見本 花子 {PHONE}"),
    "仮の名前・LINE患者": (dict(name="LINE患者"), f"見本 花子 {PHONE}"),
    "名前が空": (dict(name=""), f"見本 花子 {PHONE}"),
    "登録に読みが無く仮名で書いた": (HANAKO_KANJI_ONLY, f"みほん はなこ {PHONE}"),
    "一字の姓だけの登録": (dict(name="林", last_name="林"), f"林田花子 {PHONE}"),
    "表示名しか無く別の名前": (HANAKO, PHONE),
    "表示名は本人・書いた名前は別": (dict(name="記録 太郎", reading="きろく たろう"), f"きろく はなこ {PHONE}"),
}


@pytest.mark.parametrize("case", list(NOT_SURELY_THE_SAME))
@pytest.mark.asyncio
async def test_a_different_or_unsure_name_goes_to_the_second_question(case):
    """つながず、2段目（読み仮名と生年月日）へ。返事は、番号の登録が無い人と同じ文＝登録の有無も名前も教えない。"""
    registered, words = NOT_SURELY_THE_SAME[case]
    async with clinic() as (sessions, _ids):
        uid, stranger = _uid(), _uid()
        patient_id = await _add(sessions, **registered)
        reply = await _talk(sessions, uid, words)
        links = await _links(sessions)
        state = await _state(sessions, uid)
        unknown_number = await _talk(sessions, stranger, "見本 次郎 09000000009")

    assert links == [(patient_id, None, False)], reply
    assert state["mode"] == READING_BIRTH
    assert NOT_FOUND_BY_PHONE in reply and reply == unknown_number


@pytest.mark.asyncio
async def test_the_second_question_still_finds_the_person():
    """姓だけ書いて2段目に進んだ本人は、読み仮名と生年月日でつながる。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        patient_id = await _add(sessions, **HANAKO)
        reply = await _talk(sessions, uid, f"見本 {PHONE}", "みほん はなこ 1990-04-01")
        links = await _links(sessions)

    assert links == [(patient_id, uid, True)], reply


# ─── (3) 家族で同じ番号を使っている本当の新規の人は、今までどおり登録できる ───

FAMILY = {
    "登録に読みと生年月日": (HANAKO, ("見本 太郎 " + PHONE, "みほん たろう 1988-05-05", "はい")),
    "登録は漢字の名前だけ": (HANAKO_KANJI_ONLY, ("見本 太郎 " + PHONE, "みほん たろう 1988-05-05", "はい")),
    "仮名で書いた": (HANAKO, ("みほん たろう " + PHONE, "みほん たろう 1988-05-05", "はい")),
    "名がひらがな": (HANAKO, ("見本 さくら " + PHONE, "みほん さくら 1988-05-05", "はい")),
    "登録の名がひらがな": (
        dict(name="見本 さくら", last_name="見本", first_name="さくら"),
        ("見本 太郎 " + PHONE, "みほん たろう 1988-05-05", "はい"),
    ),
    "新規登録と言って": (HANAKO, ("新規登録したいです 見本 太郎 " + PHONE, "はい")),
    "姓も違う": (HANAKO, ("記録 次郎 " + PHONE, "きろく じろう 1988-05-05", "はい")),
}


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("case", list(FAMILY))
@pytest.mark.asyncio
async def test_a_family_member_on_the_same_phone_is_registered_as_a_new_patient(case, linked):
    registered, lines = FAMILY[case]
    async with clinic() as (sessions, _ids):
        first, uid = (_uid() if linked else None), _uid()
        family = await _add(sessions, line_id=first, **registered)
        reply = await _talk(sessions, uid, *lines)
        links = await _links(sessions)
        phones = [p.phone for p in await _rows(sessions, Patient)]

    assert links[0] == (family, first, linked), "家族の行は動かさない"
    assert [link[1:] for link in links[1:]] == [(uid, True)], reply
    assert LINKED in reply
    assert phones == [PHONE, PHONE]


@pytest.mark.asyncio
async def test_the_same_name_on_another_phone_is_another_person():
    """同姓同名（番号が違う）は、名前だけでは結び付けない（A9 は名前と電話番号）。今までどおり登録できる。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        other = await _add(sessions, phone="09000000005", **HANAKO)
        reply = await _talk(sessions, uid, f"見本 花子 {PHONE}", "みほん はなこ 1971-11-11", "はい")
        links = await _links(sessions)

    assert links[0] == (other, None, False)
    assert [link[1:] for link in links[1:]] == [(uid, True)], reply


# ─── (2)(3)(7) 登録済みの人が「新規登録」と言って進んでも、行は増えない ───

WAYS_TO_NEW = {
    "新規登録と言って": (f"新規登録したいです 見本 花子 {PHONE}", "はい"),
    "仮名で新規登録と言って": (f"新規登録したいです みほん はなこ {PHONE}", "はい"),
    "名前を先に言って": ("見本 花子", f"新規登録で {PHONE}", "はい"),
}


@pytest.mark.parametrize("way", list(WAYS_TO_NEW))
@pytest.mark.asyncio
async def test_a_patient_on_another_line_is_not_registered_twice(way):
    async with clinic() as (sessions, _ids):
        first, second = _uid(), _uid()
        patient_id = await _add(sessions, line_id=first, **HANAKO)
        reply = await _talk(sessions, second, *WAYS_TO_NEW[way])
        links = await _links(sessions)
        state = await _state(sessions, second)

    assert links == [(patient_id, first, True)], reply
    assert CALL_US in reply and LINKED not in reply
    assert state["mode"] == "idle" and not state["draft"]


@pytest.mark.parametrize("way", list(WAYS_TO_NEW))
@pytest.mark.parametrize("unlinked", [True, False])
@pytest.mark.asyncio
async def test_a_stopped_patient_does_not_get_a_second_row_that_answers(way, unlinked):
    """止めた人（A12）が別の LINE から「新規登録」：新しい行も、自動の返事が動く LINE も作らない。"""
    async with clinic() as (sessions, _ids):
        first, second = _uid(), _uid()
        patient_id = await _add(sessions, line_id=first, **HANAKO)
        await press(sessions, patient_id, STOP)
        if unlinked:
            await press(sessions, patient_id, "line-unlink")
        reply = await _talk(sessions, second, *WAYS_TO_NEW[way])
        links = await _links(sessions)
        thanks, _ = await say(sessions, second, "ありがとうございました", {"intent": "greeting"})
        later, parsed = await say(sessions, second, "明日の10時に予約したいです", {"intent": "new"})
        links_later = await _links(sessions)

    assert links == [(patient_id, None, False) if unlinked else (patient_id, first, True)], reply
    assert CALL_US in reply
    assert thanks == [], "お名前と電話番号を聞いたばかりの人のお礼には、何もしない（A15）"
    assert "お名前" in later[0]["text"] and not parsed, "予約の話なら、もう一度はじめから本人確認をする（A14）"
    assert links_later == links


@pytest.mark.asyncio
async def test_a_stopped_patient_who_was_removed_from_the_list_is_still_stopped():
    """止めたまま一覧から外した（無効にした）患者さんも、「新規登録」で自動の返事が動き出さない。"""
    async with clinic() as (sessions, _ids):
        first, second = _uid(), _uid()
        patient_id = await _add(sessions, line_id=first, **HANAKO)
        await press(sessions, patient_id, STOP)
        async with sessions() as db:
            (await db.get(Patient, patient_id)).is_active = False
            await db.commit()
        reply = await _talk(sessions, second, f"新規登録したいです 見本 花子 {PHONE}", "はい")
        links = await _links(sessions)

    assert links == [(patient_id, first, True)] and CALL_US in reply


@pytest.mark.parametrize("way", list(WAYS_TO_NEW))
@pytest.mark.asyncio
async def test_a_registered_patient_who_says_new_is_linked_to_the_existing_row(way):
    """どの LINE ともつながっていない登録済みの人が「新規登録」：同じ人なので、今ある行につなぐ（二重に作らない）。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        patient_id = await _add(sessions, **HANAKO)
        reply = await _talk(sessions, uid, *WAYS_TO_NEW[way])
        links = await _links(sessions)

    assert links == [(patient_id, uid, True)], reply
    assert LINKED in reply


@pytest.mark.asyncio
async def test_new_registration_needs_a_phone_number():
    """「新規登録」だけでは作らない。電話番号が無いと、今ある患者さんと照らせない（A9 は名前と電話番号）。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        asked = await _talk(sessions, uid, "新規登録したいです")
        state = await _state(sessions, uid)
        await _set_state(sessions, uid, CONFIRM_NEW, {"setup_name": "見本 花子"})
        yes, _ = await say(sessions, uid, "はい", OTHER)
        rows = await _rows(sessions, Patient)

    assert state["mode"] == NAME_PHONE and "電話番号" in asked, asked
    assert "新規登録さん" not in asked
    assert rows == [] and "電話番号" in _text(yes) and LINKED not in _text(yes)


@pytest.mark.parametrize(
    "registered",
    [dict(name="LINE患者"), dict(name="不明"), dict(name="見本 花子", birth_date=date(1971, 11, 11)), HANAKO_KANJI_ONLY],
    ids=["仮の名前", "不明", "名前は同じで生年月日が違う", "登録に読みが無く仮名で書いた"],
)
@pytest.mark.asyncio
async def test_when_it_is_not_clear_whether_the_person_is_new_no_row_is_added(registered):
    """同じ電話番号の登録が、本人か別の人か言い切れない：つながず、行も作らず、電話を案内する。"""
    kana_only = registered is HANAKO_KANJI_ONLY
    async with clinic() as (sessions, _ids):
        uid = _uid()
        patient_id = await _add(sessions, **registered)
        reply = await _talk(
            sessions, uid, f"新規登録 {'みほん はなこ' if kana_only else '見本 花子'} {PHONE}", "はい"
        ) if kana_only else await _talk(sessions, uid, f"見本 次郎 {PHONE}")
        if not kana_only:
            await _set_state(sessions, uid, CONFIRM_NEW, {
                "setup_name": "見本花子", "setup_typed_name": "見本 花子", "setup_phone": PHONE,
                "setup_reading": "みほん はなこ", "setup_birth_date": BIRTH.isoformat(),
            })
            sent, _ = await say(sessions, uid, "はい", OTHER)
            reply = _text(sent)
        links = await _links(sessions)

    assert links == [(patient_id, None, False)], reply
    assert CALL_US in reply


@pytest.mark.asyncio
async def test_one_of_two_people_on_the_same_phone_is_found_before_a_third_row_is_made():
    """同じ番号の登録が2人いて読みも生年月日も無い：2段目では見つからないが、作る直前に名前で本人と分かる。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        hanako = await _add(sessions, name="見本 花子")
        taro = await _add(sessions, name="見本 太郎")
        reply = await _talk(sessions, uid, f"見本 花子 {PHONE}", "みほん はなこ 1990-04-01", "はい")
        links = await _links(sessions)

    assert sorted(links) == [(hanako, uid, True), (taro, None, False)], reply


@pytest.mark.asyncio
async def test_a_person_already_registered_twice_does_not_get_a_third_row():
    """同じ読み仮名・生年月日の行が2つある（番号は別）：どちらか決められないので、作らずに電話を案内する。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        both = [await _add(sessions, phone=f"0900000000{n}", **HANAKO) for n in (5, 6)]
        reply = await _talk(sessions, uid, f"見本 花子 {PHONE}", "みほん はなこ 1990-04-01", "はい")
        links = await _links(sessions)

    assert links == [(patient_id, None, False) for patient_id in both] and CALL_US in reply


@pytest.mark.asyncio
async def test_a_line_that_belongs_to_someone_else_leaves_no_row_behind():
    """この LINE が別の患者さんとつながっているとき：電話の案内で終わり、作りかけの行を残さない（今までは残っていた）。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        taro = await _add(sessions, line_id=uid, phone="09000000005", name="見本 太郎", reading="みほん たろう")
        reply = await _talk(sessions, uid, f"見本 花子 {PHONE}", "みほん はなこ 1990-04-01", "はい")
        links = await _links(sessions)

    assert links == [(taro, uid, True)], reply
    assert CALL_US in reply


# ─── (2) 電話の案内の文 ───


@pytest.mark.asyncio
async def test_the_phone_guidance_does_not_tell_why():
    """番号と名前を知っている他人にも、「別の LINE とつながっている」「止めてある」ことを教えない。どの終わり方も同じ文。"""
    async with clinic() as (sessions, _ids):
        first = _uid()
        linked = await _add(sessions, line_id=first, **HANAKO)
        by_phone = await _talk(sessions, _uid(), f"見本 花子 {PHONE}")
        by_reading = await _talk(sessions, _uid(), "見本 花子 09000000001", "みほん はなこ 1990-04-01")
        by_new = await _talk(sessions, _uid(), f"新規登録 見本 花子 {PHONE}", "はい")
        await press(sessions, linked, STOP)
        stopped = await _talk(sessions, _uid(), f"見本 花子 {PHONE}")

    assert by_phone == by_reading == by_new == stopped
    assert CALL_US in by_phone
    for hint in ("LINE", "連携", "つなが", "登録", "別の", "止め", "見本", "花子"):
        assert hint not in by_phone, by_phone


# ─── (4) 前の LINE を外したあと ───


@pytest.mark.parametrize("rollout", ["legacy", "autopilot", "all"])
@pytest.mark.asyncio
async def test_the_new_line_is_linked_after_the_staff_unlinks_the_old_one(rollout):
    """A13 の通し：合言葉 → 名前と番号 → 電話の案内 → スタッフが前の LINE を外す → もう一度同じ手順 → つながる。行は1つのまま。"""
    async with clinic() as (sessions, _ids):
        first, second = _uid(), _uid()
        patient_id = await _add(sessions, line_id=first, **HANAKO)
        for words in (line.AUTOPILOT_SETUP_KEYWORD, f"見本 花子 {PHONE}"):
            refused = await deliver(sessions, event(second, "text", words), rollout=rollout, parse=OTHER)
        before = await _links(sessions)
        await press(sessions, patient_id, "line-unlink")
        for words in (line.AUTOPILOT_SETUP_KEYWORD, f"見本 花子 {PHONE}"):
            done = await deliver(sessions, event(second, "text", words), rollout=rollout, parse=OTHER)
        links = await _links(sessions)

    assert CALL_US in refused.text and before == [(patient_id, first, True)]
    assert LINKED in done.text and links == [(patient_id, second, True)]


# ─── (5) 途中で言われた希望 ───


@pytest.mark.parametrize(
    "lines",
    [
        (f"見本 {REGULAR_PHONE}", "みほん はなこ 1990-04-01"),
        (f"見本 {REGULAR_PHONE}", "いつものでお願いします", "みほん はなこ 1990-04-01"),
        (f"新規登録 見本 花子 {REGULAR_PHONE}", "はい"),
    ],
    ids=["2段目でつながる", "2段目の途中でも言う", "新規登録と言って今ある行につながる"],
)
@pytest.mark.asyncio
async def test_the_wish_is_kept_until_the_person_is_found(lines):
    async with clinic() as (sessions, ids):
        patient = await _registered_regular(sessions, ids)
        uid = _uid()
        await _set_state(sessions, uid, NAME_PHONE, {})
        await say(sessions, uid, "いつもので予約したいです", {"intent": "new"})
        for words in lines:
            sent, _ = await say(sessions, uid, words, {**_USUAL_PARSE, "has_reservation_intent": True})
        state = await _state(sessions, uid)
        links = await _links(sessions)

    assert links == [(patient.id, uid, True)]
    assert LINKED in _text(sent), _text(sent)
    assert state["draft"].get("usual_confirmed") is True and state["mode"] == "waiting_datetime", state
    assert "setup_wish_text" not in state["context_data"]


# ─── (6) 同時・やり直し・二度押し ───

NEWCOMER = {"setup_name": "見本花子", "setup_typed_name": "見本 花子", "setup_phone": PHONE}


def _slow(function):
    """作る・探すの直後で少し止め、もう1通が同じ所へ追いつけるようにする。"""

    async def slowed(*args, **kwargs):
        found = await function(*args, **kwargs)
        await asyncio.sleep(0.4)
        return found

    return slowed


@pytest.mark.asyncio
async def test_two_lines_registering_the_same_newcomer_at_once_make_one_row():
    async with clinic() as (sessions, _ids):
        uids = [_uid(), _uid()]
        for uid in uids:
            await _set_state(sessions, uid, CONFIRM_NEW, dict(NEWCOMER))
        with patch("app.api.line.create_new_patient", new=_slow(line.create_new_patient)):
            async with outside_world(sessions, "legacy") as world:
                await asyncio.gather(*(_webhook(sessions, event(uid, "text", "はい")) for uid in uids))
        links = await _links(sessions)

    assert len(links) == 1 and links[0][1] in uids and links[0][2] is True, links
    assert world.text.count(LINKED) == 1 and world.text.count(CALL_US) == 1, world.text


@pytest.mark.asyncio
async def test_two_lines_claiming_the_same_registered_patient_at_once_link_only_one():
    """どちらにも「完了しました」と言って、あとの方が前の方を上書きする、を起こさない。"""
    async with clinic() as (sessions, _ids):
        uids = [_uid(), _uid()]
        patient_id = await _add(sessions, **HANAKO)
        for uid in uids:
            await _set_state(sessions, uid, NAME_PHONE, {})
        with patch("app.api.line.find_unique_patient_by_phone", new=_slow(line.find_unique_patient_by_phone)):
            async with outside_world(sessions, "legacy") as world:
                await asyncio.gather(*(_webhook(sessions, event(uid, "text", f"見本 花子 {PHONE}")) for uid in uids))
        links = await _links(sessions)

    assert len(links) == 1 and links[0][0] == patient_id and links[0][1] in uids
    assert world.text.count(LINKED) == 1 and world.text.count(CALL_US) == 1, world.text


@pytest.mark.parametrize("rollout", ["legacy", "autopilot", "all"])
@pytest.mark.asyncio
async def test_yes_pressed_twice_at_once_makes_one_row(rollout):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _set_state(sessions, uid, CONFIRM_NEW, dict(NEWCOMER))
        with patch("app.api.line.create_new_patient", new=_slow(line.create_new_patient)):
            async with outside_world(sessions, rollout) as world:
                await asyncio.gather(*(_webhook(sessions, event(uid, "text", "はい")) for _ in range(2)))
                await line.process_pending_line_events()
        links = await _links(sessions)

    assert [link[1:] for link in links] == [(uid, True)], links
    assert LINKED in world.text and CALL_US not in world.text, world.text


@pytest.mark.parametrize("rollout", ["legacy", "autopilot", "all"])
@pytest.mark.parametrize("step", ["new", "phone"])
@pytest.mark.asyncio
async def test_the_same_event_delivered_again_changes_nothing(step, rollout):
    async with clinic() as (sessions, _ids):
        uid = _uid()
        if step == "phone":
            await _add(sessions, **HANAKO)
        await _set_state(sessions, uid, *((CONFIRM_NEW, dict(NEWCOMER)) if step == "new" else (NAME_PHONE, {})))
        one = event(uid, "text", "はい" if step == "new" else f"見本 花子 {PHONE}")
        await deliver(sessions, one, rollout=rollout, parse=OTHER)
        once = await _links(sessions)
        await deliver(sessions, one, rollout=rollout, parse=OTHER)
        twice = await _links(sessions)

    assert [link[1:] for link in once] == [(uid, True)]
    assert twice == once


@pytest.mark.asyncio
async def test_a_failure_in_the_middle_leaves_no_row_and_the_retry_makes_one():
    """作ったあと、つなぎ終わる前に落ちた：行は残らない。やり直しの1通で、つながった行が1つだけできる。"""
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _set_state(sessions, uid, CONFIRM_NEW, dict(NEWCOMER))
        one = event(uid, "text", "はい")
        with patch("app.api.line.clear_user_draft", side_effect=RuntimeError("見本の不調")):
            await deliver(sessions, one, rollout="legacy", parse=OTHER)
        failed = await _links(sessions)
        await deliver(sessions, one, rollout="legacy", parse=OTHER)
        links = await _links(sessions)

    assert failed == []
    assert [link[1:] for link in links] == [(uid, True)]


@pytest.mark.asyncio
async def test_the_row_is_already_linked_when_it_is_created():
    """作る行とつなぐことは1回の書き込み。つながっていない新しい行が、少しの間も存在しない。"""
    made = []

    async def spy(db, **fields):
        patient = await real(db, **fields)
        made.append(patient.line_id)
        return patient

    real = line.create_new_patient
    async with clinic() as (sessions, _ids):
        uid = _uid()
        await _set_state(sessions, uid, CONFIRM_NEW, dict(NEWCOMER))
        with patch("app.api.line.create_new_patient", new=spy):
            await say(sessions, uid, "はい", OTHER)

    assert made == [uid]
