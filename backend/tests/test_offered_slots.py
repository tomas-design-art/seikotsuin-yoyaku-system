"""提示した候補と、選ばれる枠が必ず一致することを固定する。

2026-09-07 実機: 画面に「1. 14:00〜15:00（担当: 時田）」と出ていたのに、
「1」と答えたら 10:00〜11:00（担当: 上田）で確定した（本番DB #2572）。
"""
from __future__ import annotations

import pytest

from app.services import offered_slots


def _candidates() -> list[dict]:
    return [
        {
            "date": "2026-09-07",
            "start": "14:00",
            "end": "15:00",
            "practitioner_id": 1,
            "practitioner_name": "時田",
            "label": "9/7(月) 14:00〜15:00（担当: 時田）",
        },
        {
            "date": "2026-09-07",
            "start": "15:00",
            "end": "16:00",
            "practitioner_id": 1,
            "practitioner_name": "時田",
            "label": "9/7(月) 15:00〜16:00（担当: 時田）",
        },
    ]


def test_the_offer_keeps_the_order_it_was_shown_in():
    offer = offered_slots.new_offer(_candidates(), duration_minutes=60)
    assert offer.at(1)["start"] == "14:00"
    assert offer.at(2)["start"] == "15:00"
    assert offer.at(0) is None
    assert offer.at(3) is None


def test_the_offer_survives_a_round_trip_through_the_conversation_state():
    offer = offered_slots.new_offer(_candidates(), duration_minutes=60)
    restored = offered_slots.from_draft(offer.to_draft())
    assert restored is not None
    assert restored.offer_id == offer.offer_id
    assert [c["start"] for c in restored.candidates] == ["14:00", "15:00"]
    # 候補が無ければ「提示していない」として扱う
    assert offered_slots.from_draft({}) is None
    assert offered_slots.from_draft({offered_slots.DRAFT_KEY: {"candidates": []}}) is None


def test_the_buttons_carry_which_offer_and_which_slot():
    offer = offered_slots.new_offer(_candidates())
    items = offered_slots.quick_reply_items(offer)
    assert [item["action"]["data"] for item in items] == [
        f"action=pick&offer={offer.offer_id}&index=1",
        f"action=pick&offer={offer.offer_id}&index=2",
    ]
    # ボタンの見た目にも枠が分かる情報を残す
    assert "14:00" in items[0]["action"]["label"]


@pytest.mark.parametrize("text,expected", [
    ("1", 1),
    ("２", 2),             # 日本語キーボードの全角。半角と同じに読む
    ("１番", 1),
    ("３でお願いします", 3),
    ("　２　", 2),          # 全角スペースで囲まれていても
    (" 2 ", 2),
    ("1番", 1),
    ("3でお願いします", 3),
    ("2にします", 2),
])
def test_a_bare_number_is_treated_as_a_choice(text, expected):
    """全角で答えた選択も、半角と同じに読む。

    2026-09-08: 全角の「１」が候補選択として読まれず、同じ候補一覧を
    返し続けるループの一因になっていた。半角を通して全角を落とす理屈はない
    ―― 間違った枠を選ばせない保証（本文が番号だけのときに限る／保存した候補に
    だけ照合する／そのあと必ず確認を1回挟む）は、どれも数字の字幅に依存しない。
    """
    assert offered_slots.selected_index(text) == expected


@pytest.mark.parametrize("text", [
    "1日の午後で",
    "1時間でお願いします",
    "２日の午後で",          # 全角を通しても、文中の数字は選択にしない
    "１時間でお願いします",
    "2人で行きます",
    "3日は空いてますか",
    "明日の15時で",
    "60分で",
    "時田先生がいい",
    "",
])
def test_a_number_inside_a_sentence_is_not_a_choice(text):
    """本文に数字が混じっているだけで候補選択にしない。

    以前は本文から最初の孤立した1桁を拾っていたため、
    「1日の午後で」が候補1の選択として処理されていた。

    2026-09-08 に全角を読むようにしたが、門を広げ過ぎていないことをここで押さえる。
    """
    assert offered_slots.selected_index(text) is None


@pytest.mark.parametrize("text,expected", [
    ("14:00", 1),
    ("１４：００", 1),        # 全角の時刻
    ("15時でお願いします", 2),
    ("１５時でお願いします", 2),
    ("16:00", None),        # 提示していない時刻
    ("１６：００", None),
])
def test_the_clock_time_in_the_reply_picks_the_slot_it_names(text, expected):
    """時刻での答え方も、全角のまま届くことがある。

    照合先はあくまで保存した候補だけ。絞れないときは採らない。
    """
    offer = offered_slots.new_offer(_candidates())
    assert offered_slots.selected_index_by_time(text, offer) == expected


def _half_hour_offer(*starts: str) -> offered_slots.Offer:
    return offered_slots.new_offer(
        [
            {"date": "2026-12-21", "start": start, "end": f"{int(start[:2]) + 1:02d}:{start[3:]}",
             "practitioner_id": 1, "practitioner_name": "時田"}
            for start in starts
        ],
        duration_minutes=60,
    )


@pytest.mark.parametrize("text,expected", [
    ("13時でお願いします", None),      # 13:00 は出していない。13:30 と読まない（D8・D10）
    ("13:00でお願いします", None),
    ("１３時がいいです", None),
    ("13:30でお願いします", 2),
    ("13：30で", 2),
    ("13時30分でお願いします", 2),
    ("13時30でお願いします", 2),
    ("13時半でお願いします", 2),
    ("１３時半", 2),
    ("12時半からお願いします", 1),
    ("12時がいいです", None),
    ("14時半", 3),
    ("15時半", None),
])
def test_an_hour_alone_does_not_pick_the_half_hour_candidate(text, expected):
    """12:30・13:30・14:30 を出しているときの「13時で」は 13:00 のこと。13:30 を選んだことにしない（旅 S25）。

    2026-12-20 の通しのテスト：13:00 が空いているのに「13時でお願いします」で 13:30〜14:30 の確認が出た。
    「N時」だけで当てるのは、分が0の候補だけ。
    """
    offer = _half_hour_offer("12:30", "13:30", "14:30")
    assert offered_slots.selected_index_by_time(text, offer) == expected


@pytest.mark.parametrize("text,expected", [
    ("13時でお願いします", 1),
    ("13時00分で", 1),
    ("13:00", 1),
    ("13時半でお願いします", 2),       # 13:00 も 13:30 も出している。どちらを言ったかは決まる
    ("13時30分で", 2),
    ("13時15分で", None),
])
def test_the_hour_and_the_half_hour_are_told_apart_when_both_are_offered(text, expected):
    offer = _half_hour_offer("13:00", "13:30", "14:00")
    assert offered_slots.selected_index_by_time(text, offer) == expected


@pytest.mark.parametrize("text", ["13時半でお願いします", "13時半", "13時30分で"])
def test_half_past_does_not_pick_the_candidate_on_the_hour(text):
    """13:00 だけを出しているときの「13時半」は 13:00 ではない。"""
    assert offered_slots.selected_index_by_time(text, _half_hour_offer("13:00", "15:00")) is None


@pytest.mark.parametrize("text,expected", [("10時40分で", 1), ("10:40", 1), ("10時でお願いします", None), ("10時4分", None)])
def test_other_minutes_need_the_minutes_said(text, expected):
    assert offered_slots.selected_index_by_time(text, _half_hour_offer("10:40", "15:00")) == expected


def test_the_slot_about_to_be_booked_must_match_the_one_that_was_chosen():
    """予約を作る直前の検算。ここが構造的な最後の砦。"""
    chosen = _candidates()[0]  # 14:00 時田

    assert offered_slots.matches_slot(
        chosen,
        practitioner_id=1,
        start_iso="2026-09-07T14:00:00+09:00",
        end_iso="2026-09-07T15:00:00+09:00",
    ) is True

    # 実機で起きた食い違い：担当も時刻も違う枠
    assert offered_slots.matches_slot(
        chosen,
        practitioner_id=2,
        start_iso="2026-09-07T10:00:00+09:00",
        end_iso="2026-09-07T11:00:00+09:00",
    ) is False

    # 時刻だけ違う／担当だけ違う／日付だけ違う
    assert offered_slots.matches_slot(
        chosen, practitioner_id=1,
        start_iso="2026-09-07T15:00:00+09:00", end_iso="2026-09-07T16:00:00+09:00",
    ) is False
    assert offered_slots.matches_slot(
        chosen, practitioner_id=2,
        start_iso="2026-09-07T14:00:00+09:00", end_iso="2026-09-07T15:00:00+09:00",
    ) is False
    assert offered_slots.matches_slot(
        chosen, practitioner_id=1,
        start_iso="2026-09-08T14:00:00+09:00", end_iso="2026-09-08T15:00:00+09:00",
    ) is False
    assert offered_slots.matches_slot(
        None, practitioner_id=1,
        start_iso="2026-09-07T14:00:00+09:00", end_iso="2026-09-07T15:00:00+09:00",
    ) is False


def test_a_pick_records_which_offer_and_which_index_it_came_from():
    """枠だけを保存すると、予約直前に突き合わせる相手が自分自身しか無くなる。"""
    offer = offered_slots.new_offer(_candidates(), duration_minutes=60)
    record = offered_slots.picked_record(offer, 2)

    assert record["offer_id"] == offer.offer_id
    assert record["index"] == 2
    assert record["start"] == "15:00"
    assert record["practitioner_id"] == 1
    assert offered_slots.picked_record(offer, 9) is None


def test_a_pick_that_matches_the_offer_it_came_from_is_accepted():
    offer = offered_slots.new_offer(_candidates())
    assert offered_slots.verify_pick(offer, offered_slots.picked_record(offer, 1)) is None


@pytest.mark.parametrize("picked,reason", [
    (None, "提示の記録が無い"),
    ({"date": "2026-09-07", "start": "14:00"}, "提示の記録が無い"),  # 旧形式
])
def test_a_pick_without_its_provenance_is_rejected(picked, reason):
    """出どころの無い選択で予約を作らない。"""
    offer = offered_slots.new_offer(_candidates())
    assert offered_slots.verify_pick(offer, picked) == reason


def test_a_pick_from_a_replaced_offer_is_rejected():
    """選んだあとに別の候補を提示していたら、その選択は使わない。"""
    first = offered_slots.new_offer(_candidates())
    picked = offered_slots.picked_record(first, 1)
    second = offered_slots.new_offer(_candidates())

    assert offered_slots.verify_pick(second, picked) == "提示が入れ替わっている"
    assert offered_slots.verify_pick(None, picked) == "提示が残っていない"


def test_a_pick_whose_slot_no_longer_matches_the_offer_is_rejected():
    """同じ提示・同じ番号でも、中身が差し替わっていたら止める。

    #2572 の形。これを検出できることが、この検算の存在理由。
    """
    offer = offered_slots.new_offer(_candidates())
    picked = offered_slots.picked_record(offer, 1)  # 14:00 時田

    # 提示の1番目だけが別の枠に差し替わった
    offer.candidates[0] = {
        "date": "2026-09-07", "start": "10:00", "end": "11:00",
        "practitioner_id": 2, "practitioner_name": "上田",
    }
    assert offered_slots.verify_pick(offer, picked) == "枠が入れ替わっている"

    # 番号が範囲外になった
    shrunk = offered_slots.new_offer(_candidates()[:1])
    shrunk.offer_id = offer.offer_id
    assert offered_slots.verify_pick(shrunk, offered_slots.picked_record(offer, 2)) == "番号が範囲外"


def test_each_offer_gets_its_own_id():
    """新しく提示したら、古いボタンと見分けられること。"""
    first = offered_slots.new_offer(_candidates())
    second = offered_slots.new_offer(_candidates())
    assert first.offer_id != second.offer_id


@pytest.mark.parametrize("text,expected", [
    ("二", 2),
    ("三", 3),
    ("一番", 1),
    ("二でお願いします", 2),
    ("三にします", 3),
])
def test_a_kanji_number_is_treated_as_a_choice(text, expected):
    """フリック入力では「2」のつもりが「二」になる。

    2026-09-08 オーナー指摘: 入力は人間の指なので、タップ次第で十分起こりうる。
    """
    assert offered_slots.selected_index(text) == expected


@pytest.mark.parametrize("text", [
    "二人で行きます",
    "三日は空いてますか",
    "一度伺いたいです",
    "十",          # 候補は数件しか出さないので十以上は扱わない
    "二十三",
])
def test_a_kanji_number_inside_a_sentence_is_not_a_choice(text):
    """「本文が番号だけ」の条件が先に効く。ここが無いと「二人で行きます」が候補2になる。"""
    assert offered_slots.selected_index(text) is None


@pytest.mark.parametrize("text,expected", [
    ("13時 30分でお願いします", 2),
    ("13時　半でお願いします", 2),
    ("13 時でお願いします", 1),
    ("12/21 13時で", 1),
])
def test_a_space_around_the_hour_does_not_change_the_slot(text, expected):
    """「13時 30分で」（間に空白）は 13:30。空白で「13時」だけに読み、13:00 を選んだことにしない（正解 D8）。"""
    offer = _half_hour_offer("13:00", "13:30", "14:00")
    assert offered_slots.selected_index_by_time(text, offer) == expected


@pytest.mark.parametrize("text", [
    "13時から14時まで",
    "14時までに終わりたいです",
    "14時以降でお願いします",
    "14時過ぎでお願いします",
    "14時より後がいいです",
    "14時前がいいです",
    "14時以外でお願いします",
])
def test_a_time_that_only_bounds_the_wish_is_not_a_pick(text):
    """「13時から14時まで」「14時以降」の14時は、14:00 の候補を選んだのではない（正解 D8・D10）。"""
    offer = _half_hour_offer("13:30", "14:00")
    assert offered_slots.selected_index_by_time(text, offer) is None


def test_the_time_after_a_refused_one_is_the_pick():
    offer = _half_hour_offer("13:30", "14:00", "15:00")
    assert offered_slots.selected_index_by_time("14時じゃなくて15時でお願いします", offer) == 3


def test_saying_one_can_come_at_a_time_is_a_pick_not_a_reason():
    """「15時なら行けます」は希望、「15時は行けません」は断る理由（正解 D19・CD63）。"""
    assert not offered_slots.gives_a_reason("15時なら行けます")
    assert offered_slots.gives_a_reason("15時は行けません")


# ─── 番号の言葉（正誤表 A28）。候補・取消の一覧・変更の一覧で同じ関数を使う ───

_NUMBER_WORDS = [
    ("2番でお願いします", 2), ("二番で", 2), ("2つ目で", 2), ("②で", 2), ("2でお願いします", 2), ("上から2番目", 2),
    ("２番目の方でお願いします", 2), ("じゃあ1番で", 1), ("3番がいいです", 3), ("2番の時間でお願いします", 2),
]
_NOT_NUMBER_WORDS = ["2時で", "2日で", "2人で", "20分で", "2時でお願いします", "2人でお願いします", "12", "2人で行きます", "二人で", "2回目です"]


@pytest.mark.parametrize("text,expected", _NUMBER_WORDS)
def test_the_words_for_a_number_name_that_candidate(text, expected):
    assert offered_slots.selected_index(text) == expected
    assert offered_slots.listed_index(text, 3) == expected


@pytest.mark.parametrize("text", _NOT_NUMBER_WORDS)
def test_an_hour_a_day_people_and_minutes_are_not_a_number(text):
    assert offered_slots.selected_index(text) is None
    assert offered_slots.listed_index(text, 3) is None


@pytest.mark.parametrize("text,count,expected", [
    ("2番の予約をキャンセルしたい", 2, 2),
    ("1番を3時に", 2, 1),
    ("2番を取り消してください", 2, 2),
    # 一覧の件数より大きい番号
    ("3番でお願いします", 2, None),
    ("3番の予約をキャンセルしたい", 2, None),
    # 番号が2つ・否定・順番の話は、1つに決めつけない（取り違えた取消は戻せない）
    ("1番と2番をキャンセル", 2, None),
    ("2番じゃなくて", 2, None),
    ("2番以外", 2, None),
    ("一番早い予約", 2, None),
    ("2人で行く予約", 2, None),
])
def test_a_number_beside_other_words_picks_from_the_list_only_when_it_is_settled(text, count, expected):
    assert offered_slots.listed_index(text, count) == expected


# ─── 点検で足した番号の言い方（正誤表 A28）。頼む言葉・あいさつ・絵文字が付いても、番号の返事は番号の返事 ───

@pytest.mark.parametrize("text", [
    "2番で予約お願いします", "2番で予約してください", "2番でお願いできますか？", "2番でOKです", "2番でよろしくお願いします",
    "すみません、2番でお願いします", "ありがとうございます。2番でお願いします", "えっと2番で", "2番でお願いします🙏", "2番でお願いしまーす",
    "2番でお願いしますm(_ _)m", "2番に変更してください", "2番だと助かります", "2番なら大丈夫です", "2番で行けます", "2番でいいですか？",
    "2番にしたいです", "2番に", "2番を選びます", "2番で取ってください", "2番のでお願いします", "候補2で", "候補の2番で", "No.2", "(2)", "⑵",
    "番号は2です", "2件目でお願いします", "2ばんで", "2番めで", "2でお願いできますか", "2がいいかな", "2番でお願いします。よろしくお願いします。",
    "2番でおねがいします", "2️⃣で", "2番がいいんですけど",
])
def test_a_number_with_polite_words_is_still_a_pick(text):
    """「2番で予約お願いします」に同じ候補をもう一度出さない。選んだあとに確認を1回挟むのは今までどおり。"""
    assert offered_slots.selected_index(text) == 2
    assert offered_slots.listed_index(text, 3) == 2


@pytest.mark.parametrize("text", [
    # 質問・断り・打ち消し・話の途中
    "2番は空いてますか？", "2番の先生は女性ですか？", "2番は無理です", "2番じゃない方で", "2番にしないでください", "2番か3番で", "2番も3番も無理です",
    "2番で60分でお願いします", "2番の先生で", "2番で予約を取り消してください",
    # 「いちばん」の意味の1番
    "1番早い時間で", "一番早いのでお願いします", "1番最後で", "一番いいのでお願いします", "一番の希望は15時です", "一番上で",
    # 下から数えた番号・日時・分数・人数
    "下から2番目で", "2/1で", "2-1", "1.5", "2:00", "2週間後で", "2名です", "2時間で", "2か月後", "2階ですか",
])
def test_a_number_beside_another_topic_is_not_a_pick(text):
    """番号の返事でできている文だけを番号と読む。別の話が1つでも入っていれば、選んだことにしない（正解 D8）。"""
    assert offered_slots.selected_index(text) is None


@pytest.mark.parametrize("text,expected", [
    ("1件目", 1), ("2件目をキャンセル", 2), ("2件目の予約を変更したいです", 2), ("2ばんをキャンセル", 2), ("2のやつをキャンセルで", 2),
    ("候補2をキャンセル", 2), ("二番の予約をキャンセルしたいです", 2), ("二件目を取り消してください", 2), ("上から2番目の予約をキャンセル", 2),
    ("1番だけキャンセルして、あとは残してください", 1), ("2番は無理になったのでキャンセルで", 2), ("2でキャンセルお願いします", 2),
    ("キャンセルは2です", 2), ("2のご予約をキャンセル", 2), ("2️⃣をキャンセル", 2),
    # 残す・来ると言った番号は、取り消す番号ではない（取り違えた取消は戻せない）
    ("2番は残してください", None), ("2番だけ残して", None), ("2番の予約はそのままで", None), ("2番はキャンセルしないで", None), ("2番は行きます", None),
    # 番号が2つ
    ("1と2をキャンセル", None), ("1、2番をキャンセル", None), ("1番も2番もキャンセル", None),
    # 「いちばん」・下から数えた番号・件数・人数・日時
    ("1番早い予約をキャンセル", None), ("一番最近の予約", None), ("下から1番目をキャンセル", None), ("2件ともキャンセル", None), ("2つともキャンセル", None),
    ("キャンセルは2件とも", None), ("変更は2日の予約です", None),
    ("2名の予約をキャンセル", None), ("2回目の予約", None), ("2人の予約をキャンセル", None),
])
def test_a_number_is_read_from_the_list_only_when_it_names_that_reservation(text, expected):
    assert offered_slots.listed_index(text, 3) == expected
