"""返信の骨格とその契約。

これまでは LLM が全文を書き、コードが後から場面ごとの規則で検査していた。
穴を1つ塞ぐたびに LLM は別の言い方で同じことをするため、規則が増え続けていた
（2026-09-04〜09-06 の実機で3回起きた）。

ここでは向きが逆になっている。コードが骨格を決め、LLM は言い回しだけを整える。
検査する内容は骨格そのものから決まるので、場面ごとの規則を足す必要がない。
"""
from __future__ import annotations

import pytest

from app.services.reply_plan import ReplyPlan


def _cancel_confirmation() -> ReplyPlan:
    return ReplyPlan(
        facts=["2026/09/06 15:00からのご予約（担当: 時田）"],
        ask="こちらのご予約をキャンセルしてよろしいですか？",
        ask_about="キャンセル",
        yes_no=True,
        keep=["2026/09/06", "15:00", "時田"],
    )


def test_the_skeleton_is_a_message_that_can_be_sent_as_is():
    """LLMが使えなくても会話が止まらないこと。"""
    rendered = _cancel_confirmation().render()
    assert "2026/09/06 15:00からのご予約（担当: 時田）" in rendered
    assert "キャンセルしてよろしいですか？" in rendered
    assert rendered.endswith("はい / いいえ")


def test_a_reworded_skeleton_is_accepted():
    """言い回しを整えただけなら通す。ここを止めると機械的な文面に戻ってしまう。"""
    polished = (
        "2026/09/06 15:00からのご予約（担当: 時田）ですね。\n"
        "こちらのご予約をキャンセルしてよろしいでしょうか？\n"
        "はい / いいえ"
    )
    assert _cancel_confirmation().rejects(polished) is None


@pytest.mark.parametrize(
    "polished,expected",
    [
        # 実機で起きた事故そのもの：質問が別の話へ差し替わり、「いいえ」の意味が反転した
        (
            "2026/09/06 15:00（担当: 時田）のキャンセルを承ります。\n"
            "続けて次回のご予約もお取りしましょうか？\nはい / いいえ",
            "質問が別の話",
        ),
        # 質問を足す
        (
            "2026/09/06 15:00（担当: 時田）をキャンセルしてよろしいですか？\n"
            "次回のご予約もお取りしましょうか？\nはい / いいえ",
            "質問が増えている",
        ),
        # 確定事実を落とす
        ("ご予約をキャンセルしてよろしいですか？\nはい / いいえ", "確定事実が消えている"),
        # はい/いいえの案内を落とす
        ("2026/09/06 15:00（担当: 時田）のご予約をキャンセルしますね。", "「はい/いいえ」の案内"),
        # 実行していない完了を伝える
        (
            "2026/09/06 15:00（担当: 時田）でご予約を承りました。\n"
            "キャンセルしてよろしいですか？\nはい / いいえ",
            "骨格に無い完了",
        ),
        ("", "空の返信"),
    ],
)
def test_a_polished_reply_that_breaks_the_skeleton_is_rejected(polished, expected):
    reason = _cancel_confirmation().rejects(polished)
    assert reason is not None
    assert expected in reason


def test_a_plan_without_a_question_must_not_be_turned_into_one():
    """聞いていない場面で「はい/いいえ」を作らせない。

    2026-09-06 実機: 確認を受け付けられないのに確認文を出し、
    患者の「はい」に「うまく聞き取れず申し訳ありません」と返した。
    """
    plan = ReplyPlan(
        facts=["2026/09/06 15:00のご予約をキャンセルしました。"],
        keep=["2026/09/06", "15:00"],
    )
    assert plan.rejects("2026/09/06 15:00のご予約をキャンセルしました。") is None
    assert "はい/いいえ" in (
        plan.rejects("2026/09/06 15:00のご予約をキャンセルしました。\n続けて予約しますか？\nはい / いいえ") or ""
    )
    assert "質問が増えている" in (
        plan.rejects("2026/09/06 15:00のご予約をキャンセルしました。\n次回のご予約もお取りしましょうか？") or ""
    )


def test_numbered_options_keep_their_numbers():
    plan = ReplyPlan(
        facts=["9/6(日) の空き状況です。"],
        options=["17:00〜18:00（担当: 出口）", "18:00〜19:00（担当: 出口）"],
        ask="ご希望の番号を教えていただけますか？",
        ask_about="番号",
        keep=["17:00", "18:00", "出口"],
    )
    rendered = plan.render()
    assert "1. 17:00〜18:00（担当: 出口）" in rendered
    assert "2. 18:00〜19:00（担当: 出口）" in rendered
    assert plan.rejects(rendered) is None
    assert "候補の番号が消えている" in (
        plan.rejects("17:00〜18:00（担当: 出口）と 18:00〜19:00（担当: 出口）が空いています。どちらがよいですか？") or ""
    )


def test_a_completed_action_may_be_reported_when_the_skeleton_says_so():
    """骨格が完了を伝えている場面では、完了を書いてよい。"""
    plan = ReplyPlan(
        facts=["2026/09/06 15:00のご予約をキャンセルしました。"],
        keep=["2026/09/06", "15:00"],
    )
    assert plan.rejects("2026/09/06 15:00のご予約をキャンセルしました。ご連絡ありがとうございました。") is None


# ─────────────────────────────────────────────────────────────
# 候補提示・質問の骨格（旧来の場面別チェックの代わり）
# ─────────────────────────────────────────────────────────────


def _offer_context() -> dict:
    return {
        "alternatives": [
            {
                "date": "2026-09-07",
                "start": "17:00",
                "end": "18:00",
                "practitioner_id": 3,
                "practitioner_name": "出口",
                "label": "17:00〜18:00（担当: 出口）",
            },
            {
                "date": "2026-09-07",
                "start": "18:00",
                "end": "19:00",
                "practitioner_id": 3,
                "practitioner_name": "出口",
                "label": "18:00〜19:00（担当: 出口）",
            },
        ],
        "preferred_practitioner": {"name": "時田", "has_candidate": False},
    }


def test_the_offer_states_who_could_not_be_offered():
    """希望した担当を出せないなら、その事実を候補と同じ重みで伝える。"""
    from app.services.reply_plan import plan_for

    plan = plan_for("offer_alternatives", _offer_context())
    rendered = plan.render()
    assert "時田" in rendered
    assert "1. 17:00〜18:00（担当: 出口）" in rendered
    assert "2. 18:00〜19:00（担当: 出口）" in rendered
    assert plan.rejects(rendered) is None


@pytest.mark.parametrize(
    "polished,expected",
    [
        # 指名された担当に触れずに別の担当だけ並べる
        (
            "空いているお時間をご案内します。\n1. 17:00〜18:00（担当: 出口）\n"
            "2. 18:00〜19:00（担当: 出口）\nご希望の番号を教えていただけますか？",
            "確定事実が消えている",
        ),
        # 同じ日の候補なのに「別の日」と言う
        (
            "時田は空きがございませんでした。別の日をご案内します。\n"
            "1. 17:00〜18:00（担当: 出口）\n2. 18:00〜19:00（担当: 出口）\nご希望の番号は？"
            "ほかのお時間をご希望でしたらお知らせください。",
            "別日の案内",
        ),
        # 候補を出しているだけなのに予約を取ったと言う
        (
            "時田は空きがございませんでした。1. 17:00〜18:00（担当: 出口）"
            "2. 18:00〜19:00（担当: 出口）でご予約を承りました。ほかのお時間もどうぞ。",
            "完了",
        ),
    ],
)
def test_the_offer_cannot_be_turned_into_something_else(polished, expected):
    from app.services.reply_plan import plan_for

    reason = plan_for("offer_alternatives", _offer_context()).rejects(polished)
    assert reason is not None
    assert expected in reason


def _nearest_first_offer() -> ReplyPlan:
    """言われた 15:00 を1番に、近い順に並べた候補（ボタンの番号も、会話の箱の番号も、この順）。"""
    from app.services.reply_plan import plan_for

    def candidate(start: str, end: str, name: str = "時田") -> dict:
        return {"date": "2026-12-17", "start": start, "end": end, "label": f"12/17(木) {start}〜（担当: {name}）"}

    return plan_for(
        "offer_alternatives",
        {"alternatives": [candidate("15:00", "16:00"), candidate("15:00", "16:00", "上田"), candidate("14:00", "15:00")]},
    )


_OFFER_TAIL = "\n\nご希望の番号を教えていただけますか？ほかのお時間をご希望でしたら、お時間をお知らせください。"


@pytest.mark.parametrize(
    "lines",
    [
        # 時刻の早い順に並べ替える（番号は 1・2・3 のまま。2026-12-25 本物の AI で起きた形）
        ["1. 12/17(木) 14:00〜（担当: 時田）", "2. 12/17(木) 15:00〜（担当: 時田）", "3. 12/17(木) 15:00〜（担当: 上田）"],
        # 同じ時刻どうしで、担当だけを入れ替える
        ["1. 12/17(木) 15:00〜（担当: 上田）", "2. 12/17(木) 15:00〜（担当: 時田）", "3. 12/17(木) 14:00〜（担当: 時田）"],
        # 番号ごと並べ替える（読む順が変わるだけだが、ボタンの順と違う）
        ["3. 12/17(木) 14:00〜（担当: 時田）", "1. 12/17(木) 15:00〜（担当: 時田）", "2. 12/17(木) 15:00〜（担当: 上田）"],
        # 日付を書き換える
        ["1. 12/15(木) 15:00〜（担当: 時田）", "2. 12/17(木) 15:00〜（担当: 上田）", "3. 12/17(木) 14:00〜（担当: 時田）"],
    ],
)
def test_a_number_must_stay_on_the_same_candidate(lines):
    """「1」と答えた患者さんの予約が、本文の1番と別の時刻・担当で進まないこと（正解 D8）。"""
    polished = "現在、以下のお時間に空きがございます。\n\n" + "\n".join(lines) + _OFFER_TAIL
    assert "候補の番号と中身が違う" in (_nearest_first_offer().rejects(polished) or "")


@pytest.mark.parametrize(
    "lines",
    [
        ["1. 12/17(木) 15:00〜（担当: 時田）", "2. 12/17(木) 15:00〜（担当: 上田）", "3. 12/17(木) 14:00〜（担当: 時田）"],
        # 書き方だけの違い（月日・全角の記号）は止めない
        ["1．12月17日（木） 15:00〜（担当：時田）", "2．12月17日（木） 15:00〜（担当：上田）", "3．12月17日（木） 14:00〜（担当：時田）"],
    ],
)
def test_the_same_candidates_in_another_notation_are_accepted(lines):
    polished = "現在、以下のお時間に空きがございます。\n\n" + "\n".join(lines) + _OFFER_TAIL
    assert _nearest_first_offer().rejects(polished) is None


def test_a_question_asks_only_for_what_is_missing():
    """受け取った項目は事実として置き、足りない項目だけを尋ねる。"""
    from app.services.reply_plan import plan_for

    plan = plan_for(
        "ask_time_for_date",
        {
            "date": "9/7(月)",
            "booking_form": {"filled": {"date": "2026-09-07"}, "missing": ["time"]},
        },
    )
    rendered = plan.render()
    assert "9/7(月)" in rendered
    assert "お時間" in rendered
    assert "はい" not in rendered  # 聞いていない「はい/いいえ」を作らない
    assert plan.rejects(rendered) is None
    # 受け取った日付を落として聞き直すのは通さない
    assert "確定事実が消えている" in (plan.rejects("ご希望の日時を教えていただけますか？") or "")


def test_situations_that_are_not_migrated_have_no_skeleton():
    """骨格を組み立てられない場面は None を返し、従来どおりLLMが書く。"""
    from app.services.reply_plan import plan_for

    assert plan_for("answer_question", {}) is None
    assert plan_for("small_talk", {}) is None
    assert plan_for("offer_alternatives", {"alternatives": []}) is None


# ─── 骨格に無い数字（日付・時刻・分数）を足さない（2026-10-07 夜の実機） ───
# 引き継ぎの骨格は「理解できなかった場合、お手数ですが最初からやり直してください。」の1文だけだったのに、
# 整えたAIが「ご予約内容の確認です。日付：2024年5月20日／時刻：10:00／担当者：佐藤／
# メニュー：全身調整コース／施術時間：60分」という存在しない予約を書き足し、そのまま送られた。


def test_a_polished_reply_that_adds_dates_or_times_not_in_the_skeleton_is_rejected():
    plan = ReplyPlan(facts=["理解できなかった場合、お手数ですが最初からやり直してください。"], keep=["最初からやり直して"])
    polished = (
        "お疲れ様です。いつも当院をご利用いただきありがとうございます。\n\n"
        "ご予約内容の確認です。以下の内容でお間違いございませんか。\n\n"
        "日付：2024年5月20日\n時刻：10:00\n担当者：佐藤\nメニュー：全身調整コース\n施術時間：60分\n\n"
        "理解できなかった場合、お手数ですが最初からやり直してください。"
    )

    assert plan.rejects(polished)


@pytest.mark.parametrize(
    "polished",
    [
        "10/8(木) 13:00〜14:00（担当: 時田）ですね。\nこちらでご予約をお取りしてよろしいでしょうか？\nはい / いいえ",
        # 書き方を変えても、骨格にある数字だけなら通す（10/8 → 10月8日、13:00 → 13時）
        "10月8日（木）13時〜14時（担当: 時田）でお取りしてよろしいでしょうか？\nはい / いいえ",
        # 全角の数字も同じ数字として見る
        "１０/８(木) １３:００〜１４:００（担当: 時田）でお取りしてよろしいですか？\nはい / いいえ",
    ],
)
def test_a_polished_reply_with_only_the_skeleton_numbers_is_accepted(polished):
    plan = ReplyPlan(
        facts=["10/8(木) 13:00〜14:00（担当: 時田）"],
        ask="こちらでご予約をお取りしてよろしいですか？",
        ask_about="よろしい",
        yes_no=True,
        keep=["時田"],
    )

    assert plan.rejects(polished) is None


# ─── 骨格に無い項目を書き足さない（2026-12-14 本番の複製のテスト） ───


def _booking_confirmation_without_menu() -> ReplyPlan:
    """メニューの無い予約（相談したい・前回がホームページの人）の確認。"""
    return ReplyPlan(
        facts=["12/17(木) 11:00〜12:00（担当: 時田）"],
        ask="こちらでご予約をお取りしてよろしいですか？",
        ask_about="よろしい",
        yes_no=True,
        keep=["12/17(木)", "11:00", "12:00", "時田"],
    )


def test_a_menu_line_the_skeleton_does_not_have_is_rejected():
    """メニューの無い予約の確認に「メニュー：施術時間」の行を足して送った（正解 B1）。"""
    polished = (
        "ご予約の確認をさせていただきます。\n\n12/17(木) 11:00〜12:00（担当: 時田）\nメニュー：施術時間\n\n"
        "こちらでご予約をお取りしてよろしいですか？\nはい / いいえ"
    )
    assert "メニュー" in (_booking_confirmation_without_menu().rejects(polished) or "")


def test_the_same_confirmation_without_an_added_line_is_accepted():
    polished = (
        "ご予約の確認をさせていただきます。\n\n12/17(木) 11:00〜12:00（担当：時田）\n\n"
        "こちらでご予約をお取りしてよろしいですか？\nはい / いいえ"
    )
    assert _booking_confirmation_without_menu().rejects(polished) is None


def test_offer_plan_puts_the_lead_note_before_the_candidates():
    """今日の15分後より前の時刻を言われたときの断り（lead_note）は、候補の前に事実として置く（正解 A11）。
    「空きがございません」とは書かない（空いていないのではなく、受けられない時刻）。"""
    from app.services.reply_plan import plan_for

    plan = plan_for(
        "offer_alternatives",
        {
            "alternatives": [{"label": "12/22(火) 10:30〜（担当: 時田）", "start": "10:30", "end": "11:30"}],
            "lead_note": "12/22(火) 10:20〜は直前のため承れません。本日は10:30以降のお時間でご案内しております。",
        },
    )
    rendered = plan.render()
    assert rendered.index("直前のため承れません") < rendered.index("1. ")
    assert "空きがございません" not in rendered
    assert plan.rejects(rendered) is None
    # AI が骨格に無い時刻を足したら弾く
    assert plan.rejects(rendered.replace("10:30以降", "10:15以降")) is not None
