"""院長の名指しの見分け（正解 A5・C4。旅 J20・J28）。院長がだれかは名前でなく役職（role=院長）で引く。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import confirmation


@pytest.mark.parametrize(
    "text",
    ["院長先生がいいです", "院長がいいです", "院長で", "やっぱり院長でお願いします", "えーと院長先生に変えてください", "院長先生をお願いします", "院長先生でお願いします"],
)
def test_director_nomination_is_seen(text):
    assert confirmation.names_director(text)


@pytest.mark.parametrize(
    "text", ["院長に聞きたいことがあります", "院長先生によろしくお伝えください", "上田先生がいいです", "はい", "院長でも構いません"],
)
def test_other_sentences_are_not_a_nomination(text):
    assert not confirmation.names_director(text)


def test_a_director_nomination_is_never_read_as_yes():
    """「がいいです」「でお願いします」は肯定の語を含むが、担当の言い直し。確認の「はい」ではない。"""
    assert confirmation.read_answer("院長先生がいいです", {"polarity": "affirmative"}) == confirmation.UNCLEAR
    assert confirmation.read_answer("はい、院長でお願いします", None) == confirmation.UNCLEAR
    assert confirmation.read_answer("はい", None) == confirmation.YES
    # 「いつもの」の確認でも同じ（担当は言い直しの対象）
    assert (
        confirmation.read_answer("院長がいいです", None, kind=confirmation.USUAL)
        == confirmation.UNCLEAR
    )


@pytest.mark.asyncio
async def test_the_director_is_found_by_role_not_by_name():
    from app.api.line import _extract_requested_practitioner

    boss = SimpleNamespace(id=7, name="山田 一郎", role="院長")
    staff = SimpleNamespace(id=8, name="佐藤 花子", role="施術者")

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return [staff, boss]

    class _DB:
        async def execute(self, _q):
            return _Result()

    assert (await _extract_requested_practitioner(_DB(), "院長先生がいいです")).id == 7
    # AIが別の人を返していても、本文が院長を名指ししていれば院長
    assert (await _extract_requested_practitioner(_DB(), "院長でお願いします", {"practitioner": "佐藤"})).id == 7
    assert (await _extract_requested_practitioner(_DB(), "院長に聞きたいことがあります")) is None
    assert (await _extract_requested_practitioner(_DB(), "佐藤先生でお願いします")).id == 8


@pytest.mark.parametrize(
    "text", ["院長ではなくて上田先生で", "院長でなくても大丈夫です", "院長ですか？", "院長でした"],
)
def test_negation_or_question_about_director_is_not_a_nomination(text):
    assert not confirmation.names_director(text)


@pytest.mark.parametrize("text", ["院長の方がいいです", "院長先生に見てほしいです"])
def test_more_ways_to_name_the_director(text):
    assert confirmation.names_director(text)
