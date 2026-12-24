"""LINE自動予約：「院長先生がいいです」「院長で」を院長（役職が院長の施術者）の指名として受ける（正解 A5・C4・K40・旅 J20・J28）。

院長がだれかは名前で決め打ちせず、施術者の表の役職（role=院長）で引く。
AI（Gemini）が「時田」と読み替えてくれるかに頼らない：AIが担当を返さなくても、返しても、同じ結果になる。
"""
from __future__ import annotations

import pytest

from tests.test_line_change_cancel_real_db import UEDA, _buttons, _day, _patient, _state, clinic
from tests.test_line_confirm_and_buttons_real_db import _text, press, say
from tests.test_line_change_buttons_real_db import _setup
from tests.test_line_e2e_findings_real_db import _usual_patient
from tests.test_line_menu_real_db import _reservations


def _ask(day) -> str:
    return f"{day.month}/{day.day}の11時から上田先生で予約したいです"


_ASK_PARSE = {"intent": "new", "time": "11:00", "practitioner": UEDA}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "say_it, ai_practitioner",
    [
        ("院長先生がいいです", None),
        ("院長がいいです", None),
        ("やっぱり院長でお願いします", None),
        ("えーと院長先生に変えてください", None),
        ("院長先生がいいです", "院長"),
        ("院長がいいです", "院長先生"),
    ],
)
@pytest.mark.parametrize("kind", ["first_visit", "usual"])
async def test_director_is_taken_as_the_practitioner_the_director_role_holds(say_it, ai_practitioner, kind):
    """上田先生で始め、確定の前に「院長」と言う → 確認が時田先生（院長）に作り直る。盤はまだ動かない（K18）。"""
    async with clinic() as (sessions, ids):
        day = _day()
        if kind == "usual":
            uid, _patient_id, _menus = await _usual_patient(sessions, ids)
        else:
            uid, _patient_id = await _patient(sessions)
            await _setup(sessions)
        sent, _ = await say(sessions, uid, _ask(day), {**_ASK_PARSE, "date": day.isoformat()})
        assert "上田" in _text(sent), _text(sent)

        parse = {"intent": "new"}
        if ai_practitioner:
            parse["practitioner"] = ai_practitioner
        sent, _ = await say(sessions, uid, say_it, parse)
        state = await _state(sessions, uid)
        shown = _text(sent)

        assert state["draft"].get("practitioner_id") == ids["tokita"], state["draft"]
        assert "時田" in shown and "上田" not in shown, shown
        assert await _reservations(sessions, _patient_id) == [], "［はい］の前に予約表が動いた（K18）"

        # いつもの の人は、いつもの の確認のあとに予約の確認が出る。［はい］を押していって予約が入るまで進める
        for _ in range(3):
            labels = [str(b.get("label")) for b in _buttons(sent)]
            wanted = "はい" if "はい" in labels else next(label for label in labels if "11:00" in label)
            sent, _ = await press(sessions, uid, sent, wanted)
            booked = await _reservations(sessions, _patient_id)
            if booked:
                break
        assert len(booked) == 1 and booked[0].practitioner_id == ids["tokita"]

