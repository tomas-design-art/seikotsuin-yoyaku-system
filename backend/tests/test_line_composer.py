"""返信の言い回しに関する決定的な後処理。

2026-09-08 実機: プロンプトに「毎回の挨拶は不要」と書いてあるのに、
Gemini が全メッセージの頭へ「いつも当院をご利用いただきありがとうございます。」を
足していた。3通続けて並ぶと、対話ではなく定型文の連投に見える。

お願いで守らせるのをやめ、2通目以降は決定的に削る。
ただし骨格ごと差し替える（rejects で弾く）形にはしない。弾くと LLM が整えた文が
丸ごと捨てられて骨格の直文が出るので、かえってテンプレ臭くなる。
"""
from __future__ import annotations

import pytest

from app.services.line_composer import strip_opening_greeting


@pytest.mark.parametrize("message,expected_head", [
    (
        "いつも当院をご利用いただきありがとうございます。\n空いているお時間をご案内いたします。",
        "空いているお時間",
    ),
    (
        "いつも当院をご利用いただきありがとうございます。ご予約の確認をさせていただきます。",
        "ご予約の確認",
    ),
    (
        "いつもご利用いただきありがとうございます。9/10(木) 15:00でお取りします。",
        "9/10(木)",
    ),
    (
        "お世話になっております。ご予約を確定しました。",
        "ご予約を確定",
    ),
])
def test_the_opening_greeting_is_dropped_after_the_first_reply(message, expected_head):
    assert strip_opening_greeting(message).startswith(expected_head)


@pytest.mark.parametrize("message", [
    # 何度言っても自然な相槌は落とさない
    "承知いたしました。またいつでもお気軽にご連絡くださいね。",
    "かしこまりました。9/10(木) 15:00でお取りします。",
    "ありがとうございます。ご来院をお待ちしております。",
    # 事実だけの文
    "9/10(木) 15:00〜16:00（担当: 時田）でよろしいですか？\nはい / いいえ",
])
def test_acknowledgements_are_not_dropped(message):
    """落とすのは関係性の挨拶だけ。相槌まで消すと今度は冷たくなる。"""
    assert strip_opening_greeting(message) == message


def test_a_reply_that_is_only_a_greeting_is_kept():
    """削った結果が空になるなら、消さずに残す。"""
    only_greeting = "いつも当院をご利用いただきありがとうございます。"
    assert strip_opening_greeting(only_greeting) == only_greeting


@pytest.mark.parametrize("message", ["", None])
def test_empty_input_does_not_raise(message):
    assert strip_opening_greeting(message) == (message or "")


def test_the_facts_after_the_greeting_survive():
    """候補の番号・日時・担当は1文字も落とさない。"""
    message = (
        "いつも当院をご利用いただきありがとうございます。\n"
        "空いているお時間をご案内いたします。\n\n"
        "1. 9/10(木) 14:00〜15:00（担当: 時田）\n"
        "2. 9/10(木) 15:00〜16:00（担当: 時田）\n\n"
        "ご希望の番号を教えていただけますか？"
    )
    result = strip_opening_greeting(message)
    for kept in ("1.", "2.", "9/10(木)", "14:00", "15:00", "16:00", "時田", "ご希望の番号"):
        assert kept in result
    assert "いつも当院" not in result


# ─────────────────────────────────────────────────────────────
# 繰り返し検出が、挨拶のせいで誤爆しないこと
# ─────────────────────────────────────────────────────────────


def _history_with_previous_reply(previous: str) -> dict:
    return {
        "recent_history": [
            {"role": "patient", "content": "明日の午後は？"},
            {"role": "assistant", "content": previous},
        ]
    }


def test_the_greeting_alone_does_not_make_two_replies_look_repeated():
    """挨拶は正規化すると23文字あり、先頭24文字の比較では中身の1文字目しか見ていなかった。

    会話履歴が保存されるようになると（2026-09-16）この検出が初めて動き出し、
    「挨拶＋ご予約の確認…」の次の「挨拶＋ご希望の番号…」が繰り返し扱いになる。
    すると作り直し→定型文へ落ちて院長へ通知が飛び、かえってテンプレ臭くなる。
    """
    from app.services.line_composer import _has_repeated_reply_opening

    context = _history_with_previous_reply(
        "いつも当院をご利用いただきありがとうございます。\nご予約の確認をさせていただきます。"
    )
    reply = "いつも当院をご利用いただきありがとうございます。\nご希望の番号を教えていただけますか？"
    assert _has_repeated_reply_opening(context, reply) is False


def test_a_reply_that_really_repeats_the_previous_one_is_still_caught():
    """挨拶を外しても、中身が同じ書き出しなら従来どおり止める。"""
    from app.services.line_composer import _has_repeated_reply_opening

    # 比較は先頭24文字。中身の書き出しを24文字以上そろえる
    previous = (
        "いつも当院をご利用いただきありがとうございます。\n"
        "空いているお時間をご案内いたします。ご希望の番号を教えてください。1. 9/9(水) 14:00"
    )
    reply = "空いているお時間をご案内いたします。ご希望の番号を教えてください。2. 9/9(水) 15:00"
    assert _has_repeated_reply_opening(_history_with_previous_reply(previous), reply) is True


@pytest.mark.parametrize("message", [
    # プロンプトが勧める「いつもの◯◯」。挨拶ではないので1文字も削らない
    "いつもの 全身・60分・時田でよろしいですか？ご連絡ありがとうございます。\nはい / いいえ",
    "いつもの内容で承りました、ありがとうございます。ご希望日時を教えてください。",
    "いつものメニューでよろしいですか？",
    # 挨拶が無ければ前後の空白も含めて変えない
    "ご希望の日時を教えてください。 ",
])
def test_a_sentence_that_starts_with_itsumo_is_not_mistaken_for_a_greeting(message):
    """2026-09-16 レビュー指摘: 以前は「いつも」から最初の「ありがとうございます」までを
    何でも削っていたので、確認の中身（メニュー・時間・担当）が消えて「はい / いいえ」だけが残った。
    """
    from app.services.line_composer import has_opening_greeting

    assert strip_opening_greeting(message) == message
    assert has_opening_greeting(message) is False


@pytest.mark.parametrize("message,expected", [
    ("いつも当院をご利用いただき、誠にありがとうございます。ご予約の確認です。", "ご予約の確認です。"),
    ("いつもお世話になっております。ご予約を確定しました。", "ご予約を確定しました。"),
    ("平素より当院をご利用いただきありがとうございます。空きをご案内します。", "空きをご案内します。"),
])
def test_common_variants_of_the_greeting_are_still_dropped(message, expected):
    assert strip_opening_greeting(message) == expected


@pytest.mark.parametrize("message,expected", [
    # 10/7 23:21 の実機の返信の頭（返信のたびに付いていた）
    ("お疲れ様です。施術時間は何分をご希望でしょうか？", "施術時間は何分をご希望でしょうか？"),
    ("お疲れ様です。いつも当院をご利用いただきありがとうございます。\n\nご希望のメニューを教えてください。",
     "ご希望のメニューを教えてください。"),
    ("この度はご予約のご検討をいただき、誠にありがとうございます。\n恐れ入りますが、ご希望日を教えていただけますでしょうか。",
     "恐れ入りますが、ご希望日を教えていただけますでしょうか。"),
    ("お疲れさまです！ご予約を確定しました。", "ご予約を確定しました。"),
])
def test_otsukaresama_and_konotabi_openings_count_as_the_greeting(message, expected):
    """挨拶はその日1回（正解 B4）。「お疲れ様です」「この度は…ありがとうございます」も挨拶として数える。"""
    from app.services.line_composer import has_opening_greeting

    assert has_opening_greeting(message) is True
    assert strip_opening_greeting(message) == expected


def test_itsumo_otsukaresama_counts_as_the_greeting():
    """「いつもお疲れ様です。」が2通目にも付いていた（2026-12-14 本番の複製のテスト・正解 B4）。"""
    from app.services.line_composer import has_opening_greeting

    message = "いつもお疲れ様です。こちらのご予約をどのようにご変更されますか？"
    assert has_opening_greeting(message) is True
    assert strip_opening_greeting(message) == "こちらのご予約をどのようにご変更されますか？"


@pytest.mark.parametrize("message,expected", [
    # 2026-12-14 本番の複製のテスト：頭でなく2文目以降に置かれた挨拶が、2通目以降にも残った（正解 B4）
    ("ご連絡ありがとうございます。いつもお世話になっております。\n\n後のご予約の状況によっては、施術時間が短くなる場合がございます。",
     "ご連絡ありがとうございます。\n\n後のご予約の状況によっては、施術時間が短くなる場合がございます。"),
    ("承知いたしました。\n12/17(木) 13:00〜14:00（担当: 時田）のご予約ですね。\nいつもお疲れ様です。こちらのご予約をどのようにご変更されますか？",
     "承知いたしました。\n12/17(木) 13:00〜14:00（担当: 時田）のご予約ですね。\nこちらのご予約をどのようにご変更されますか？"),
    ("いつも当院をご利用いただき、ありがとうございます。\n\nご予約を確定しました。", "ご予約を確定しました。"),
])
def test_a_greeting_anywhere_in_the_reply_is_dropped_after_the_first_of_the_day(message, expected):
    from app.services.line_composer import has_greeting, strip_greetings

    assert has_greeting(message) is True
    assert strip_greetings(message) == expected


@pytest.mark.parametrize("message", [
    "いつもの マッスルセラピー・60分・担当: 時田でよろしいですか？\nはい / いいえ",
    "ご連絡ありがとうございます。ご予約を確定しました。",
    "いつもお疲れ様です",  # 挨拶しか無い返信は消さない
])
def test_text_that_is_not_a_greeting_sentence_is_kept(message):
    from app.services.line_composer import strip_greetings

    assert strip_greetings(message) == message


# ─────────────────────────────────────────────────────────────
# 挨拶の語の前に、修飾語が付いた挨拶（2026-12-20 の通しのテスト S36・正解 B4）
# ─────────────────────────────────────────────────────────────

# 「いつも」の直後の語を並べて見ていたので、間に「大変」が入ると挨拶と数えなかった。
# 「お世話になって（おります／います）」と「お疲れ様（です など）」で終わる1文は、前の修飾語に関わらず挨拶。
_MODIFIED_GREETINGS = [
    "いつも大変お世話になっております。",  # S36 の2通目に残った実物
    "いつも本当にお世話になっております。",
    "いつも、大変お世話になっております。",
    "大変お世話になっております。",
    "日頃より大変お世話になっております。",
    "平素より大変お世話になっております。",
    "こちらこそいつもお世話になっています！",
    "見本 太郎様、いつも大変お世話になっております。",
    "いつも大変お疲れ様です。",
    "本日もお疲れさまです。",
    "お仕事お疲れ様です。",
    "お疲れ様でございます。",
    "本日もお疲れ様でした。",
]

# 挨拶のあとに続く本文。どの文面でも、挨拶だけが落ちて本文は1文字も変わらない
_BODIES = {
    "予約の確認": "12/21(月) 13:00〜14:00（担当: 上田）\nこちらでご予約をお取りしてよろしいですか？\nはい / いいえ",
    "予約確定": "ご予約を確定しました。\n2026/12/21 13:00〜14:00（担当: 上田）\nご来院をお待ちしております。",
    "キャンセル": "ご予約をキャンセルしました。\n2026/12/21 13:00〜14:00（担当: 上田）\nまたのご利用をお待ちしております。",
}


@pytest.mark.parametrize("body", _BODIES.values(), ids=_BODIES.keys())
@pytest.mark.parametrize("greeting", _MODIFIED_GREETINGS)
def test_a_greeting_with_words_in_front_of_it_is_still_the_greeting(greeting, body):
    """頭でも途中でも、その日の挨拶として数え、2通目以降では落とす。4つの判定がそろって同じに見る。"""
    from app.services.line_composer import has_greeting, has_opening_greeting, strip_greetings

    opening = f"{greeting}\n{body}"
    assert has_greeting(opening) is True
    assert strip_greetings(opening) == body
    assert has_opening_greeting(opening) is True
    assert strip_opening_greeting(opening) == body

    middle = f"承知いたしました。{greeting}\n{body}"
    assert has_greeting(middle) is True
    assert strip_greetings(middle) == f"承知いたしました。\n{body}"


def test_the_second_reply_of_s36_keeps_everything_but_the_greeting():
    """S36 の2通目の実物。落とすのは「お世話になっております」の1文だけ（お礼の言い方は決め待ちなので残す）。"""
    from app.services.line_composer import has_greeting, strip_greetings

    rest = (
        "ご予約のご希望をいただき、ありがとうございます。\n\n"
        "12/21(月) 13:00〜14:00（担当: 上田）\n\nこちらでご予約をお取りしてよろしいですか？"
    )
    message = f"いつも大変お世話になっております。\n{rest}"
    assert has_greeting(message) is True
    assert strip_greetings(message) == rest


@pytest.mark.parametrize("message", [
    # 挨拶のあとに用件が続く1文。文ごと消すと用件が消え、挨拶だけ消すと「、12/21…」が残る
    "いつも大変お世話になっております、12/21(月) 13:00〜でお取りします。\nよろしいですか？",
    "いつも大変お世話になっておりますが、ご希望のお時間は何時でしょうか。\nご返信をお待ちしております。",
    # 用件のあとに挨拶が続く1文。日時・担当の入った文は消さない
    "12/21(月) 13:00〜14:00のご予約ですね、いつもお疲れ様です。\nどのようにご変更されますか？",
    "時田でお探しします、いつも大変お世話になっております。\n少々お待ちください。",
    # 挨拶の語を含むだけの文
    "いつもの マッスルセラピー・60分・担当: 時田でよろしいですか？お疲れのところも丁寧に見ます。",
    "お疲れの場所を教えてください。ご予約の時間をお取りします。",
    # 挨拶に数えるかがまだ決まっていない言い方（オーナーの決め待ち）。広げない
    "毎度お世話になっております。\nご予約の確認です。",
    "いつも助かっております。\nご予約の確認です。",
    "ご予約のご希望をいただき、ありがとうございます。\nご予約の確認です。",
])
def test_sentences_with_facts_or_undecided_wording_are_left_alone(message):
    from app.services.line_composer import has_greeting, has_opening_greeting, strip_greetings

    assert strip_greetings(message) == message
    assert has_greeting(message) is False
    assert strip_opening_greeting(message) == message
    assert has_opening_greeting(message) is False


@pytest.mark.parametrize("greeting", _MODIFIED_GREETINGS)
def test_a_reply_that_is_only_a_modified_greeting_is_kept(greeting):
    from app.services.line_composer import has_greeting, strip_greetings

    assert strip_greetings(greeting) == greeting
    assert strip_opening_greeting(greeting) == greeting
    assert has_greeting(greeting) is False
