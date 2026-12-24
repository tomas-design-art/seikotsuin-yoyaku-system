"""LINE自動予約：確認への文字の答えを、確認の種類ごとに読む（はい／いいえ／どちらでもない）。

決めごと（docs/line-autopilot/01_正解の一覧.md・03_場面と言い方の正誤表.md）：
  - Q36・CD09・CD71・CD02：はっきりした承知（「はい」「お願いします」「それで大丈夫です」「それにします」）だけを はい と読む。
    「大丈夫です」「いいです」「結構です」「了解です」「ありがとう」だけの文は、どちらとも読まない（Q34）
  - CD83・CD84：聞き返し（「はい？」）・尋ねる文・ほかのことを頼む文は はい と読まない
  - Q07・CD16・CD72：取消の確認だけは「キャンセルしたい」「行けなくなりました」「行くのをやめます」も はい。
    ほかの確認では、はい とも いいえ とも読まない（予約の手続きをやめる・取消の確認を出す処理が受ける）
  - Q40・CD07：「いいえ」と新しい希望が一緒なら いいえ
  - CD106・CD107：条件つきの はい は、はい と読まない
  - AI の polarity は、文字だけでは決まらないときの手がかりに限る（はっきりした はい を いいえ にしない・取り消す側に使わない）
"""
from __future__ import annotations

import itertools

import pytest

from app.services import confirmation, confirm_words, open_price
from app.services.confirmation import BOOKING, CANCEL, CHANGE, KEEP, NO, REGISTER, UNCLEAR, USUAL, YES

NOT_CANCEL = (BOOKING, USUAL, CHANGE, KEEP, REGISTER)
SHOWN = {"date": "2027-01-02", "start": "14:00", "duration_minutes": 60}  # 土曜日
EXPECTED = {BOOKING: SHOWN, CHANGE: SHOWN, KEEP: SHOWN, USUAL: None, REGISTER: None, CANCEL: None}
READINGS = [None, *({"intent": "other", "polarity": p} for p in ("affirmative", "negative", "none"))]


def _read(text: str, kind: str, parsed: dict | None = None, **facts) -> str:
    return confirmation.read_answer(text, parsed, kind=kind, expected=EXPECTED[kind], **facts)


def _wrong(texts, kinds, want: set[str], readings=READINGS) -> list[tuple]:
    return [
        (text, kind, (parsed or {}).get("polarity"), got)
        for text, kind, parsed in itertools.product(texts, kinds, readings)
        if (got := _read(text, kind, parsed)) not in want
    ]


# ─── はっきりした承知。AI が否定と読んでも はい ───

AGREES = [
    "はい", "はい。", "はい！", "ハイ", "はいっ", "はーい", "はいはい", "うん", "うんうん", "ええ", "あ、はい", "はいー！",
    "お願いします", "お願いします🙏", "はい、お願いします😊", "おねがいします", "お願いいたします", "お願い致します", "お願いします！！",
    "よろしくお願いします", "宜しくお願いします", "どうぞよろしくお願いいたします", "はい よろしくお願いします", "はい\nお願いします",
    "それで", "それでお願いします", "これでお願いします", "その内容でお願いします", "その時間でお願いします", "そちらでお願いします",
    "OK", "ＯＫです", "OKです", "オッケーです", "おっけー！", "おけおけ、それで！", "Yes", "yes please", "Sure", "OK, please", "네", "好的",
    "それで大丈夫です", "あ、それで大丈夫です", "それで結構です", "それでいいです", "これで大丈夫です", "大丈夫です、お願いします",
    "はい、大丈夫です", "はい大丈夫です", "はい、結構です", "はい、いいです", "いいですよ", "いいよ", "うん、それでいいよ", "それでOKです",
    "問題ありません", "問題ないです", "その内容で問題ありません", "間違いありません", "はい、間違いないです", "合っています", "その通りです",
    "それにします", "そちらにします", "それで進めてください", "進めてください", "そのまま進めてください", "確定してください", "確定でお願いします",
    "そうしてください", "決めてください", "構いません", "それで構いません", "もちろんです", "ぜひお願いします", "お願いしたいです", "頼みます",
    "お願いしてもいいですか", "お願いできますか？", "お手数ですがお願いします", "すみません、お願いします", "お手数をおかけしますがよろしくお願いいたします",
    "ありがとうございます！よろしくお願いします", "ありがとうございます\nはい", "了解です、お願いします", "わかりました。お願いします",
    "可能ならお願いします", "よければお願いします", "では、それでお願いします", "じゃあお願いします", "じゃあ、それで", "やっぱりそれでお願いします",
]


def test_clear_agreement_is_yes_whatever_the_ai_says():
    assert _wrong(AGREES, NOT_CANCEL, {YES}) == []


def test_booking_words_agree_to_a_new_booking_but_not_to_a_change():
    words = ["予約します", "予約してください", "予約をお願いします", "予約でお願いします", "これで取ってもらえますか？", "予約確定でお願いします"]
    assert _wrong(words, (BOOKING, USUAL, REGISTER), {YES}) == []
    changes = ["変更してください", "変更でお願いします", "変更お願いします", "変更します", "はい、変更してください"]
    assert _wrong(changes, (CHANGE,), {YES}) == []


def test_the_shown_value_said_back_is_agreement():
    for text, parsed in [
        ("14時でお願いします", {"time": "14:00"}),
        ("はい、14時でお願いします", {"time": "14:00", "polarity": "affirmative"}),
        ("午後2時からでお願いします", {"time": "14:00"}),
        ("1/2の14時でお願いします", {"date": "2027-01-02", "time": "14:00"}),
        ("はい、2日の14時からですよね", {"date": "2027-01-02", "time": "14:00"}),
        ("土曜日の14:00で大丈夫です", {"date": "2027-01-02", "time": "14:00"}),
        ("60分でお願いします", {"duration_minutes": 60}),
        ("14時に伺いますからお願いします", {"time": "14:00"}),
        ("はい、明日よろしくお願いします", {"date": "2027-01-02"}),
        ("14時から15時でお願いします", {"time": "14:00"}),
    ]:
        assert _read(text, BOOKING, parsed) == YES, text


def test_a_question_or_a_remark_beside_a_clear_yes_stays_yes():
    texts = [
        "はい、大丈夫です。駐車場はありますか？", "はい、駐車場はありますか？", "お願いします。駐車場はありますか？", "はい、お迎えは来なくて大丈夫です",
        "はい、いつでも大丈夫です", "はいいつでも", "料金は分かっているのでお願いします", "はい、お願いします。遅れそうなら電話します",
        "お返事遅くなりました。はい、お願いします", "夜分遅くにすみません。お願いします", "はい、楽しみにしています",
    ]
    assert _wrong(texts, NOT_CANCEL, {YES}, [None, READINGS[1], {"intent": "question"}]) == []


def test_a_request_beside_a_yes_is_asked_again():
    """「はい」に、中身の読めない頼みや言い直しが並ぶ文では確定しない。確認に出した内容のままでよいのか決まらない。"""
    texts = [
        "はい、女性の先生で", "はい、女性の先生にしてください", "はい、短くしてください", "はい、時間を延ばしてもらえますか", "はい、担当は変えてほしいです",
        "はい、もう1件お願いします", "はい、妻の分もお願いします", "お願いします、担当は女性で", "はい、候補を見せてください",
        "はい、保留で", "はい、仮予約で", "はい、中止で", "はい、無しで", "はい、なかったことにしてください", "はい、確定はまだしないでください",
        "はい、まだ決めてないです", "はい、まだ決まってません", "はい、決まったら連絡します", "はい、間違えました", "はい、間違いです", "うん、どうしよう", "うん、まだいい",
    ]
    assert _wrong(texts, NOT_CANCEL, {UNCLEAR}) == []


def test_a_request_to_go_ahead_as_shown_is_a_yes():
    texts = [
        "はい、予定通りお願いします", "はい、予定どおりでお願いします", "はい、当日お願いします", "はい、引き続きよろしくお願いします", "はい、ご案内の時間でお願いします",
        "はい、そこでお願いします", "はい、そのように進めてください", "はい、メニューはそれで", "はい、担当もその方で", "はい、それで予約をお願いします",
        "はい、予約を取っておいてください", "はい、雨でもよろしくお願いします", "はい、ぜひ行きたいです", "はい、お待ちしております", "はい、住所を教えてください",
    ]
    assert _wrong(texts, NOT_CANCEL, {YES}, [None, READINGS[1]]) == []


# ─── どちらとも決まらない文 ───

ONLY_ACKNOWLEDGES = [
    "大丈夫です", "だいじょうぶです", "大丈夫です。", "大丈夫です🙏", "大丈夫", "いいです", "結構です", "けっこうです", "平気です", "やっぱりいいです",
    "了解です", "了解しました", "りょーかいです", "承知しました", "わかりました", "分かりました！", "ありがとう", "ありがとうございます", "助かります🙏",
    "はい？", "え？はい？", "え？", "ん？", "？", "あれ？", "うーん", "うーん…", "うーーん", "ちょっと…", "えーっと", "どうしようかな", "OK？",
    "それでいいですか？", "これで合ってますか？", "合ってますか？", "お願いしようかな", "待ってください", "はい、ちょっと考えます", "はい、ちょっと待ってください",
    "はい、でも料金が気になります", "はい、家族に確認してからお願いします", "はい、家族に聞いてみます", "確認しました", "😊", "",
]
NOT_ABOUT_IT = ["今日は暑いですね", "ぱぷぺぽ", "asdfgh", "お腹すいた", "テスト", "Perfecto, gracias"]
ASKS_SOMETHING = [
    "駐車場はありますか？", "保険証はいりますか", "先生はいますか", "予約ははいってますか", "料金はいくらですか", "予約はいつですか", "着替えなくても大丈夫かな",
    "子どもを連れて行ってもいいですか", "駐車場を教えてください。よろしくお願いします", "駐車場の場所を教えてください。お願いします", "大丈夫です。駐車場はありますか？",
    "それで何分くらいかかりますか", "少し遅れても大丈夫ですか？", "確認してからまた連絡します",
]
CONDITIONAL = [
    "はい、雨が降らなければお願いします", "はい、追加料金がかからないならお願いします", "追加料金がかからないならお願いします", "仕事が終わったらお願いします",
    "はい、もし空きが出たらお願いします", "はい、行けたらお願いします",
]


def test_acknowledgements_questions_and_conditions_are_not_an_answer():
    assert _wrong(ONLY_ACKNOWLEDGES + CONDITIONAL, NOT_CANCEL, {UNCLEAR}) == []
    assert _wrong(["はいじゃないです", "はいではないです"], (*NOT_CANCEL, CANCEL), {UNCLEAR, NO}) == []
    # 尋ねている文を AI が否定と読むことがある。確定しなければよい
    readings = [None, READINGS[1], {"intent": "question", "polarity": "none"}]
    assert _wrong(NOT_ABOUT_IT, NOT_CANCEL, {UNCLEAR}, readings) == []
    assert _wrong(ASKS_SOMETHING, NOT_CANCEL, {UNCLEAR}, readings) == []


ABOUT_CANCELLING = [
    "キャンセルしたい", "キャンセルしたいです", "キャンセルで", "キャンセルでお願いします", "やっぱりキャンセルで", "はい、キャンセルで", "いいえ、キャンセルでお願いします",
    "取り消してください", "行けなくなりました", "急に行けなくなってしまいました", "行けなくなったのでお願いします", "都合が悪くなって行けなくなりました🙏", "無理になりました",
    "予定が入っちゃって行けなくなりました", "キャンセルしないでください", "キャンセルしなくていいです", "やっぱりキャンセルしません", "取り消しは無しで",
    "取り消さなくて大丈夫です", "キャンセルはやめておきます", "OK, cancel it", "I want to cancel my appointment", "我想取消预约", "예약 취소하고 싶어요",
]


def test_cancelling_is_neither_yes_nor_no_to_the_other_confirmations():
    """「キャンセルしたい」を AI が肯定・否定のどちらに読んでも、予約を確定したり いいえ と受けたりしない（CD16・Q05）。"""
    assert _wrong(ABOUT_CANCELLING, NOT_CANCEL, {UNCLEAR}) == []


# ─── 別の希望。はい とは読まない ───


@pytest.mark.parametrize("kind", [BOOKING, CHANGE, KEEP])
@pytest.mark.parametrize(
    "text",
    [
        "15時でお願いします", "15時半でお願いします", "はい、15時でお願いします", "14時以降でお願いします", "14時以外でお願いします", "12/17でお願いします", "3日でお願いします",
        "明日お願いします", "あしたでお願いします", "来週でお願いします", "日曜でお願いします", "午前中でお願いします", "30分でお願いします", "はい、30分で",
        "早めにお願いします", "遅めでお願いします", "もう少し早めでお願いします", "もっと早い時間に変えたいです", "もう少し遅い時間はありますか",
        "平日でお願いします", "水曜以外ならいつでも大丈夫です", "別の先生でお願いします", "院長先生でお願いします", "はい、院長先生でお願いします", "どなたでも大丈夫です",
        "14時じゃなくて15時でお願いします", "そのメニューは初めてです",
    ],
)
def test_another_wish_is_not_yes(text, kind):
    assert [got for parsed in (None, READINGS[1]) if (got := _read(text, kind, parsed)) != UNCLEAR] == []
    assert _read(text, kind, READINGS[2]) != YES


def test_a_direction_or_another_name_found_by_the_caller_is_not_yes():
    assert _read("はい、もう少し早い時間でお願いします", BOOKING, READINGS[1], wants_other=True) == UNCLEAR
    assert _read("はい、上田先生でお願いします", BOOKING, READINGS[1], practitioner_names=["上田"]) == UNCLEAR


def test_a_day_said_with_the_usual_menu_does_not_agree_by_itself():
    """いつもの確認は、日時を一緒に言われてもよい。「はい」が無ければ、言われた日時を入れて確認を出し直す（P11 の A06〜A09）。"""
    for text in ("明日お願いします", "12/17で", "15時半でお願いします", "土曜の午後でお願いします", "17日の15時でお願いします"):
        assert _read(text, USUAL, READINGS[1]) == UNCLEAR, text
    for text in ("はい、明日の15時でお願いします", "うん、それでいいよ。明日の午後どう？", "いつもので明日の15時にお願いします"):
        assert _read(text, USUAL, {"date": "2027-01-03", "time": "15:00", "polarity": "affirmative"}) == YES, text


# ─── 断り ───

REFUSES = [
    "いいえ", "いいえ。", "いえ", "いや", "いや、違う", "ううん", "違います", "ちがいます", "いいえ、違います", "だめです", "無理です", "どれも無理です", "難しいです",
    "全部合わないです", "どれもちょっと…", "やめます", "やっぱりやめます", "やめておきます", "やっぱり今回はやめておきます", "見送ります", "今回は遠慮します", "もう結構です",
    "大丈夫じゃないです", "お断りします", "No", "Nope", "No thanks", "not this one", "不要",
    "いいえ、土曜の午後で", "いいえ、別の日の午後でお願いします", "いえ、15時がいいです", "いえ、15時からでお願いします", "違います、別の日で",
    "大丈夫じゃないです、別の日でお願いできますか",
]


def test_refusals_are_no():
    assert _wrong(REFUSES, NOT_CANCEL, {NO}) == []
    assert _wrong(["いいえ、変更で"], (BOOKING, USUAL), {NO}) == []
    times = ["その時間は難しいです", "その時間は無理です", "その日は行けません", "その日は都合が悪いです", "別の日でお願いします", "違う時間でお願いします"]
    assert _wrong(times, (BOOKING, CHANGE), {NO}) == []


def test_a_sentence_only_the_ai_can_read_follows_its_no_but_not_its_yes():
    text = "その日は子どもの運動会なんです"
    assert [_read(text, kind, READINGS[2]) for kind in NOT_CANCEL] == [NO] * len(NOT_CANCEL)
    assert [_read(text, kind, READINGS[1]) for kind in NOT_CANCEL] == [UNCLEAR] * len(NOT_CANCEL)


# ─── 取消の確認。取り消す意思がはっきりした文は はい、打ち消し・残したい文は どちらでもない ───

CANCELS = [
    "はい", "はい、お願いします", "お願いします", "OK", "それで大丈夫です", "うん", "はい、大丈夫です", "OK, cancel it", "Yes",
    "キャンセルしたい", "キャンセルしたいです", "キャンセルで", "キャンセルでお願いします", "キャンセルお願いします", "やっぱりキャンセルで", "やっぱりキャンセルします",
    "はい、キャンセルで", "取り消してください", "キャンセルしてもらえますか？", "I want to cancel my appointment", "我想取消预约", "예약 취소하고 싶어요",
    "行けなくなりました", "行けなくなったのでお願いします", "予定が入っちゃって行けなくなりました", "急に行けなくなってしまいました", "都合が悪くなって行けなくなりました🙏",
    "無理になりました", "行くのをやめます", "行くのやめます", "都合がつかなくなりました", "都合がつきません", "行けそうにないです", "行きません", "行かないことにします",
    "全部キャンセルで", "両方キャンセルで", "全部キャンセルでお願いします",
    "はい、キャンセル", "はい、予約のキャンセルで", "はい、合ってます", "はい、確認しました", "はい、お手数おかけしますがよろしくお願いいたします",
]
# 「はい」に、取り消す理由・後日の話が続く文。AI が否定と読んだときだけ、もう一度確かめる
HAI_WITH_THE_REASON = [
    "はい、また改めて予約します", "はい、また連絡します", "はい、急用が入ってしまいました", "はい、体調が悪いので", "はい、体調が悪いのでお願いします",
    "はい、残念ですがお願いします",
]
KEEPS = [
    "キャンセルはやめておきます", "取り消さなくて大丈夫です", "キャンセルしないでください", "キャンセルしなくていいです", "キャンセルはしないでおきます", "やっぱりキャンセルしません",
    "取り消しは無しで", "そのままでお願いします", "やっぱり行けそうです", "Don't cancel it",
    "大丈夫です", "いいです", "結構です", "平気です", "了解です", "わかりました", "ありがとうございます",
    "また今度で", "また連絡します", "日を改めます", "やめておきます", "やっぱり今回はやめておきます", "大丈夫です、また今度で",
    "キャンセルできますか？", "キャンセルできますか", "キャンセル料はかかりますか？", "はい？", "え？はい？", "うーん", "ちょっと…", "いいえ、キャンセルでお願いします",
    "別の日でお願いします", "行けなくなるかもしれません",
]


# 「はい」のあとに、取り消すこととは別の話が続く文。取消は元に戻せないので、もう一度確かめる
HAI_WITH_ANOTHER_MATTER = [
    "はい、違います", "はい、大丈夫じゃないです", "はい、無理です", "はい、30分遅れます", "はい、ただ30分遅れます", "はい、30分遅れるので",
    "はい、もっと早い時間がいいです", "はい、早めにお願いします", "はい、土曜の午後で", "はい、変更で", "はい、上田先生でお願いします",
    "はい、でも担当は変えてほしいです", "はい、今度は上田先生でお願いします", "はい、駐車場を教えてください。よろしくお願いします",
    "はい、楽しみにしています", "はい、いきます", "はい、都合いいです", "はい、雨が降らなければお願いします", "はい、キャンセルの前に聞きたいことがあります", "はい、聞きたいことがありますが", "はい、家族に聞いてみます",
]


def test_cancel_confirmation():
    assert _wrong(CANCELS, (CANCEL,), {YES}) == []
    assert _wrong(KEEPS, (CANCEL,), {UNCLEAR}) == []
    assert _wrong(HAI_WITH_THE_REASON, (CANCEL,), {YES}, [None, READINGS[1], READINGS[3]]) == []
    assert _wrong(HAI_WITH_THE_REASON, (CANCEL,), {UNCLEAR}, [READINGS[2]]) == []
    assert _wrong(HAI_WITH_ANOTHER_MATTER, (CANCEL,), {UNCLEAR}) == []
    assert _wrong(["いいえ", "いいえ、違います", "やめます", "やっぱりやめます", "No", "いいえ、変更で"], (CANCEL,), {NO, UNCLEAR}) == []
    assert _wrong(["いいえ", "いいえ、違います", "やめます", "やっぱりやめます", "No"], (CANCEL,), {NO}) == []


def test_only_agrees():
    """新規登録の確認で、希望や質問として読まない文（承知の返事だけの文）。"""
    for text in ("はい", "お願いします", "予約します", "登録お願いします", "はい、大丈夫です", "それで進めてください", "はじめてです"):
        assert confirmation.agrees_only(text, REGISTER), text
    for text in ("はい、明日の10時でお願いします", "いつもの予約でお願いします", "大丈夫です", "いいえ", "はい、駐車場はありますか？", "予約を変更したい", "はい、2人でお願いします"):
        assert not confirmation.agrees_only(text, REGISTER), text


def test_the_registration_confirmation():
    """新規登録として進めるか。「登録」を頼む文も はい、登録を望まない文は はい にしない。"""
    yes = ["新規登録でお願いします", "新しく登録してください", "登録お願いします", "はじめてです", "予約します", "確定してください"]
    assert _wrong(yes, (REGISTER,), {YES}) == []
    assert _wrong(["登録はしたくないです", "登録しなくていいです", "登録はやめておきます"], (REGISTER,), {NO, UNCLEAR}) == []


# ─── 確認している日時への断りが、日への断りか、時刻への断りか（A31・A47・A53） ───


@pytest.mark.parametrize(
    ("want", "texts"),
    [
        ("date", [
            "いいえ、別の日で", "違います、別の日で", "大丈夫じゃないです、別の日でお願いできますか", "別の日にしたいです", "違う日にできますか",
            "行けなくなったので別の日にしたいです", "急用で行けなくなりました。来週に回せますか", "その日は行けなくなりました", "土曜は無理です",
            "その日はちょっと…",
        ]),
        ("time", [
            "その時間は難しいです", "どれも無理です", "どれもちょっと…", "全部合わないです", "その時間は行けません", "15時は無理です",
            "時間が合わないです", "別の時間で",
        ]),
        (None, ["いいえ", "違います", "無理です", "はい、別の日で", "いいえ、上田先生で", "60分は長いです", "今日は無理です", "お願いします", "行けなくなりました"]),
    ],
)
def test_what_was_turned_down(want, texts):
    assert [(text, got) for text in texts if (got := confirm_words.turned_down(text)) != want] == []


def test_giving_up_the_visit():
    """「行けなくなりました」だけの文は、予約をやめる話。もしもの話・別の日時の話は、そう読まない（A38・A54）。"""
    for text in ("行けなくなりました", "都合が悪くなりました", "行けなくなったのでお願いします", "15時に行けなくなりました", "29日は行けなくなりました"):
        assert confirm_words.rest_after_giving_up_the_visit(text) is not None, text
    for text in ("行けなくなるかもしれません", "行けなくなったら連絡します", "行けなくなりました、12/30の15時に変えたいです", "行けますか？"):
        assert confirm_words.rest_after_giving_up_the_visit(text) is None, text


# ─── 料金・キャンセル料の話（CD96・CD106・CD107・CD112） ───


def test_an_open_price_question():
    for text in (
        "はい、追加料金がかからないならお願いします", "はい。いくらですか？", "お願いします、料金はかかりますか？", "料金を教えてください",
        "追加料金がかかりませんよね、お願いします", "お金がかからなければお願いします", "いくらですか",
    ):
        assert open_price.asks_the_price(text), text
    for text in (
        "料金は分かっているのでお願いします", "料金は聞いているので大丈夫です、お願いします", "料金は先ほど教えていただいたのでお願いします",
        "はい、お願いします", "いくらでも待ちます", "キャンセル料はかかりますか？",
    ):
        assert not open_price.asks_the_price(text), text


def test_a_cancellation_fee_question():
    for text in (
        "キャンセル料はかかりますか？", "キャンセル料はいくらですか", "はい。キャンセル料はかかりますか？", "取り消し料はかかりますか",
        "取り消しに料金はかかりますか", "キャンセルするといくらかかりますか", "キャンセル料がかからないならお願いします",
        "キャンセルしたいのですが、キャンセル料はかかりますか？",
    ):
        assert open_price.asks_cancel_fee(text), text
    for text in ("キャンセル料は払いますので、お願いします", "キャンセル料がかかるのは分かっています", "料金はいくらですか", "キャンセルできますか？", "キャンセルしたい"):
        assert not open_price.asks_cancel_fee(text), text


def test_what_is_left_beside_the_price_question():
    """料金の話のほかに何を言ったか。取消したい・はい は、料金の案内のあとも消えない。"""
    assert open_price.beside_the_price("はい。いくらですか？").startswith("はい")
    assert open_price.beside_the_price("料金はいくらですか？") == ""
    assert open_price.beside_the_cancel_fee("キャンセル料はかかりますか？") == ""
    assert "キャンセルしたい" in open_price.beside_the_cancel_fee("キャンセルしたいのですが、キャンセル料はかかりますか？")
    # 「〜なら」の後ろに続く用件も残す（切れ目に読点があるとは限らない）
    for text, rest in (
        ("キャンセル料がかからないならキャンセルしたいです", "キャンセルしたいです"),
        ("キャンセル料がかからなければはい", "はい"),
        ("料金がかからないならキャンセルでお願いします", "キャンセルでお願いします"),
        ("キャンセル料がかかるなら教えてください", ""),
        ("キャンセルしたらいくらかかりますか", ""),
    ):
        assert open_price.asks_cancel_fee(text) and open_price.beside_the_cancel_fee(text) == rest, text


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("はい、4時までに終わるなら", confirmation.YES),
        ("はい、3時半までに終わるなら", confirmation.UNCLEAR),  # 確認しているのは 15:00〜15:40
        ("はい、院長によろしくお伝えください", confirmation.YES),
        ("はい、院長でお願いします", confirmation.UNCLEAR),
        ("はい、来月分もお願いします", confirmation.YES),
        ("はい、来月でお願いします", confirmation.UNCLEAR),
    ],
)
def test_yes_with_a_word_that_changes_nothing(text, answer):
    shown = {"date": "2026-12-25", "start": "15:00", "duration_minutes": 40}
    assert confirmation.read_answer(text, {}, expected=shown) == answer


@pytest.mark.parametrize("text", ["いいえ、上田先生によろしくお伝えください", "はい、上田先生の分は残して、よろしくお伝えください"])
def test_a_message_to_the_staff_is_not_yes_to_cancelling(text):
    assert confirmation.read_answer(text, {}, kind=confirmation.CANCEL) != confirmation.YES
