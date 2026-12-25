"""いま患者に提示している候補の、唯一の置き場。

2026-09-07 の実機で、画面に「1. 14:00〜15:00（担当: 時田）」と出ていたのに、
「1」と答えたら 10:00〜11:00（担当: 上田）で予約が確定した（本番DB #2572）。

原因は、番号と枠の対応が **LLMの書いた文章を経由していた** こと。

- 候補の文面はLLMが整える。番号の並びが入れ替わっても検査は通っていた
- 候補が0件のときは、LLMが「その日の空き」から別の担当の時刻を並べていた
- 一方で番号選択は、別の場所に保存された古い候補を読んでいた

ここでは対応を文章から切り離す。

1. 提示するたびに `offer_id` を振り、候補を **表示順のまま** 保存する
2. 患者にはボタン（postback）で選ばせる。ボタンが `offer_id` と何番目かを持つ
3. 予約を作る直前に、選ばれた枠と実際に作る枠が一致するか検算する

文字で「1」と返されたときも、保存した候補にだけ照合する。
本文が番号だけのときに限る（「1日の午後で」「1時間で」を選択と読まないため）。
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.services.confirmation import only_bounds_the_wish
from app.utils.datetime_jst import now_jst
from app.utils.normalize import kanji_digits_to_ascii, normalize_input_text

# 会話状態(draft)での保存キー。
#
# ★draft に候補めいたキーは3つある。役割が違うので取り違えないこと。
#   「候補はここ以外に置かない」と書いてあったが、事実ではなかった（2026-09-08 訂正）。
#
# 1. autopilot_offer（このモジュール）
#    = **患者に見せた候補そのもの。唯一の正。**
#    番号の照合・ボタン・予約直前の検算は、ここだけを見る。
#
# 2. autopilot_offered_slots（app/api/line.py）
#    = 候補の写しではなく **交渉のための覚え書き**。date/start/end/practitioner_id の
#    4項目に間引いた別表現で、読者は3つだけ:
#      - line.py の starts_new_search 判定 … 前回提示の「日付」だけを使う。
#        別の日を言われたら古い autopilot_filters を引き継がないため
#      - line.py の _offered_slot_bounds … 「もっと早く/遅く」の検索窓と
#        target_date の固定に、提示済みの最早/最遅を使う
#      - line.py の再検索への分岐 … 「候補提示済み」フラグ。
#        **autopilot_slot_confirm 等、モード集合に無い状態から再検索へ逃がす唯一の道**
#    **ここから予約を作ってはいけない。**
#
# 3. autopilot_change_offered_slots（変更フロー専用だった旧方式）
#    = **2026-10-07 に廃止。** 変更の候補も 1 の autopilot_offer に入れ、ボタンで選ばせ、
#    動かす直前に突き合わせる（line.py の _offer_change_candidates / _confirm_change_pick）。
#    変更中の候補か新しい予約の候補かは、会話の場面（autopilot_change_datetime か adjusting か）で分ける。
#
# 2 を全廃してよくなる条件（次にやる人へ）:
#   - 候補0件のとき旧キーを [] で上書きしないこと（2026-09-08 に修正済み）
#   - 候補生成の max_results が 5 以下であること
#     （旧キーは [:5] に切るので、超えると _offered_slot_bounds の窓が広がる。
#      現状は全経路 max_results=3 なので一度も切っていない）
#   - test_autopilot_negotiation_reoffers_earlier_shorter_slot_without_handoff の
#     フィクスチャを offer.to_draft() へ寄せられること
DRAFT_KEY = "autopilot_offer"

# 番号の言い方（正解 A28）。候補・取消の一覧・変更の一覧で、同じ部品を使う
_UNIT = r"(?:番目|番め|番|ばんめ|ばん|つ目|つめ|個目|件目|件め)"
_CALLED = r"(?:候補の?|選択肢|(?:番号|キャンセル|取り?消し|変更)は|no\.?|#)\s*"
_THAT_ONE = r"\s*の\s*(?:方|ほう|時間|枠|候補|ご?予約|やつ|もの)"
_A_NUMBER = re.compile(
    rf"(?:上から\s*)?(?:{_CALLED})?(?<!\d)([1-9])(?!\d)\s*{_UNIT}?(?:{_THAT_ONE}|\s*の(?=[でがにを]))?", re.IGNORECASE
)
# 番号のすぐあとに来てよいもの。「一番早いので」「一番いいので」（いちばんの意味）は、ここで外れる
_GOES_ON = re.compile(r"\s*(?:$|で|に|が|を|なら|だ|お願い|おねがい|希望|よろしく|ありがとう|ください|下さい|ね|よ)")
# 番号の返事に付く、頼む言葉・あいさつ。ここに無い言葉（別の日時・分数・質問・断り）が1つでも残った文は、番号の返事と読まない（正解 D8）
_BESIDE_THE_NUMBER = re.compile(
    r"\s|じゃあ|じゃ|それ|それなら|でしたら|では|やっぱり|やはり|はい|うん|ええ|えっ?と|あの|すみません|すいません|ごめんなさい|恐れ入ります|お手数です"
    r"|どうも|ありがとうございます|ありがとう|了解|承知しました|わかりました|分かりました|どうぞ|よろしく|宜しく"
    r"|お願い|おねがい|(?:いた|致)します|できますか|できれば|できます|希望|予約|変更|決定|確定|選択|(?:取|と)って|選び(?:ます|たい)|決め(?:ます|ました|たい)"
    r"|して|します|したい|する|ください|下さい|いい|良い|よい|ok|オッケー|オーケー|おっけ|大丈夫|結構|助かります|嬉しい|うれしい|(?:行|い)(?:け|き)ます|伺います"
    r"|んです|のです|です|ます|でしょうか|けど|なら|だと|だ|で|に|が|を|も|か|な|ね|よ|笑",
    re.IGNORECASE,
)
# 前の確認を断ってから番号を言う文（「いいえ、2番で」）の、断りの言葉
_DECLINES_FIRST = re.compile(r"^\W*(?:いいえ|いえ|いや|違います|ちがいます)(?=\W|\d)")
# 取消・変更の一覧から選ぶ文の中の番号。「2番の予約をキャンセルしたい」のように、番号だと分かる形の数字だけ。
# 打ち消し（「2番じゃなくて」）・残す番号（「2番は残して」「2番は行きます」）は、選んだ番号ではない（取り違えた取消は戻せない）
_NOT_THE_ONE = (
    rf"(?!\s*(?:じゃ|では)\s*な|\s*以外|(?:{_THAT_ONE})?\s*(?:だけ)?\s*(?:は|を|も)?\s*"
    r"(?:残|そのまま|行き(?:ます|たい)|伺います|(?:キャンセル|取り?消し?)(?:は|を)?(?:し?な[いく]|せず|さない|しません)))"
)
_NUMBER_IN_LIST = re.compile(
    # 下から数えた番号・「一番早い予約」（いちばんの意味）は、一覧の番号ではない
    rf"(?<!下から)(?<!後ろから)(?<!最後から)(?<![\d十])(?!1\s*番(?=[^\W\dめ目のをでにがはもとだかキ取変消おく下希残以じ行無]))([1-9])\s*{_UNIT}{_NOT_THE_ONE}"
)
_BARE_NUMBER_IN_LIST = re.compile(
    rf"(?:{_CALLED}([1-9])(?=\s*(?:$|[^\w]|{_UNIT}|です|で|を|の|が|に|と))"
    rf"|(?<![\d/:.])([1-9])\s*(?=を|と|、|,|・|だけ|(?:で|の)?\s*(?:キャンセル|取り?消|変更)|で\s*お願い|{_THAT_ONE})){_NOT_THE_ONE}",
    re.IGNORECASE,
)


@dataclass
class Offer:
    """いま提示している候補の一式。"""

    offer_id: str
    candidates: list[dict] = field(default_factory=list)
    duration_minutes: int | None = None
    # 患者へ案内を出した時刻（ISO）。「はい」で確定する直前に、今日の枠が案内の時点で
    # 15分以上先だったかを数えるため（正解 A11・CD31）。古い会話の状態には無い（None）。
    offered_at: str | None = None

    def __len__(self) -> int:
        return len(self.candidates)

    def at(self, index: int) -> dict | None:
        """1始まりの番号で枠を返す。範囲外は None。"""
        if 1 <= index <= len(self.candidates):
            return self.candidates[index - 1]
        return None

    def to_draft(self) -> dict:
        return {
            DRAFT_KEY: {
                "offer_id": self.offer_id,
                "candidates": self.candidates,
                "duration_minutes": self.duration_minutes,
                "offered_at": self.offered_at,
            }
        }


# 一度に出す候補（＝押して選ぶボタン）は3つまで（正解 D11・オーナー 2026-10-07）。
# 文面の番号とボタンが必ず同じ数になるよう、提示そのものをここで3つに切る。
MAX_CANDIDATES = 3


def new_offer(candidates: list[dict], duration_minutes: int | None = None) -> Offer:
    """提示のたびに新しい offer_id を振る。古いボタンを見分けるため。"""
    return Offer(
        offer_id=uuid.uuid4().hex[:12],
        candidates=[dict(candidate) for candidate in (candidates or []) if isinstance(candidate, dict)][
            :MAX_CANDIDATES
        ],
        duration_minutes=duration_minutes,
        offered_at=now_jst().isoformat(),
    )


def from_draft(draft: dict | None) -> Offer | None:
    stored = (draft or {}).get(DRAFT_KEY)
    if not isinstance(stored, dict):
        return None
    candidates = [c for c in (stored.get("candidates") or []) if isinstance(c, dict)]
    if not candidates:
        return None
    return Offer(
        offer_id=str(stored.get("offer_id") or ""),
        candidates=candidates,
        duration_minutes=stored.get("duration_minutes"),
        offered_at=stored.get("offered_at"),
    )


def quick_reply_items(offer: Offer) -> list[dict]:
    """候補をボタンで選ばせる。

    文字の番号を解釈しないので、文面がどう整えられても対応がずれない。
    """
    items: list[dict] = []
    for index, candidate in enumerate(offer.candidates, 1):
        label = f"{index}. {short_label(candidate)}"[:20]
        items.append(
            {
                "type": "action",
                "action": {
                    "type": "postback",
                    "label": label,
                    "data": f"action=pick&offer={offer.offer_id}&index={index}",
                    "displayText": label,
                },
            }
        )
    return items


def short_label(candidate: dict) -> str:
    start = str(candidate.get("start") or "")
    name = str(candidate.get("practitioner_name") or "")
    # 言われた施術時間と同じか短い分数で探した候補（正解 D16・D17）は、ボタンにも分数を出す。
    # ボタンは20字までなので、切れても分数が残るよう担当の前に置く。
    minutes = candidate.get("duration_minutes") if candidate.get("shortened") is not None else None
    return " ".join(part for part in (start, f"{minutes}分" if minutes else "", name) if part)


def _plain_words(text: str) -> str:
    """字幅をそろえ、数字の絵文字（2️⃣）を数字にする。"""
    return re.sub("[\ufe0f\u20e3]", "", normalize_input_text(text))


def selected_index(text: str) -> int | None:
    """本文が「番号だけ」なら、その番号を返す。

    以前は本文から最初の孤立した1桁を拾っていたため、
    「1日の午後で」「1時間でお願いします」まで候補選択として扱っていた。

    入口で字幅だけ揃える。日本語キーボードで全角の「１」と打たれても
    半角と同じに読む（2026-09-08: 全角の選択が無視され、再提示ループに落ちていた）。
    間違った枠を選ばせない保証は「本文が番号だけのときに限る」「保存した候補にだけ
    照合する」「そのあと必ず確認を1回挟む」の3つで、いずれも数字の字幅とは無関係。

    漢数字も同じ理由で受ける。フリック入力では「2」のつもりが「二」になる。
    「本文が番号だけ」の条件が先にあるので、「二人で行きます」は選択にならない。

    番号のほかに入ってよいのは、頼む言葉とあいさつだけ（「すみません、2番で予約お願いします」）。
    """
    words = kanji_digits_to_ascii(_plain_words(text))
    # 「お願いしまーす」「2番で〜」の伸ばしと顔文字は、言葉ではない。記号と絵文字は、数字にはさまれたもの（「2-1」「1.5」）だけ残す
    words = re.sub(r"(?<=[ぁ-ん])[ー~〜]+|m\(_ ?_\)m", "", words)
    words = _DECLINES_FIRST.sub("", re.sub(r"(?<!\d)\W+|\W+(?!\d)", " ", words))
    found = _A_NUMBER.search(words)
    if found is None:
        return None
    before, after = words[: found.start()], words[found.end():]
    if not _GOES_ON.match(after) or _BESIDE_THE_NUMBER.sub("", before + after):
        return None
    return int(found.group(1))


def numbers_named(text: str) -> set[int]:
    """文が指している番号のすべて。番号だけの文はその番号、ほかの言葉が入った文は、番号だと分かる形の数字だけ。"""
    index = selected_index(text)
    if index is not None:
        return {index}
    words = _plain_words(text)
    named = {int(number) for number in _NUMBER_IN_LIST.findall(kanji_digits_to_ascii(words))}
    return named | {int(called or bare) for called, bare in _BARE_NUMBER_IN_LIST.findall(words)}


def listed_index(text: str, count: int) -> int | None:
    """番号を付けて出した count 件の一覧から、文が指した番号。決まらなければ None。

    番号だけの文は selected_index と同じ読み方。取消・変更の言葉などが一緒に入った文は、番号だと分かる形の数字が
    1つに決まるときだけ採る（取り違えた取消は戻せない）。
    """
    named = numbers_named(text)
    index = named.pop() if len(named) == 1 else None
    return index if index is not None and index <= count else None


# 断る理由・都合の悪さを言う文の中の時刻（「18時から予定があるので」）は、その候補を選んだのではない（正解 D19・CD63）
_REASON_NOT_A_PICK = re.compile(
    r"予定|無理|むり|難し|むずかし|だめ|ダメ|駄目|都合(?:が|は)?(?:悪|わる|つかな)|行けな|いけな|行けませ|来られな|厳しい"
    r"|あるので|ありまして|入っていて|入っており|仕事"
)


# 「30分でもだめですか」「15時でも無理ですか？」：その分数・時刻を頼む言い方で、断る理由ではない（正解 F13）
_EVEN_THAT_IMPOSSIBLE = re.compile(
    r"でも(?:無理|むり|だめ|ダメ|駄目|難しい?|むずかしい?|厳しい?)(?:(?:です|でしょう)?か|[?？])"
)


def gives_a_reason(text: str) -> bool:
    """断る理由・都合の悪さを言う文か（その中の時刻は、頼んだ時刻ではない・正解 D19・CD63）。"""
    return bool(_REASON_NOT_A_PICK.search(_EVEN_THAT_IMPOSSIBLE.sub("", normalize_input_text(text))))


def _minute_words(minute: int) -> str:
    """「N時」のあとの、分の言い方。0分の候補だけが「N時」で当たる。"""
    if minute == 0:
        return r"時(?:0{1,2}分?)?(?!半|間)"
    if minute == 30:
        return r"時(?:30分?|半)"
    return rf"時0?{minute}分?"


def _names_clock(text: str, hour: int, minute: str, *, before: str = "") -> bool:
    """この時刻を、始まりの希望として言っているか。before は、時刻の前にあってはいけない言葉。"""
    pattern = rf"{before}(?<!\d)0?{hour}(?:[:：]{minute}|{_minute_words(int(minute))})(?!\d)"
    return any(not only_bounds_the_wish(text[m.end():]) for m in re.finditer(pattern, text))


# 「朝8時」「午前8時」は、夜の20時のことではない
_NOT_IN_THE_MORNING = r"(?<!午前)(?<!朝)(?<!朝の)(?<!午前の)"


def selected_index_by_time(text: str, offer: "Offer") -> int | None:
    """本文が指した開始時刻から、提示した候補の番号を返す。

    「19:30からお願いします」のような答え方を受けるため。
    ただし **保存した候補にだけ** 照合し、1つに絞れたときしか採らない。
    断る理由として時刻を言った文（「18時から予定があるので」）は、選んだ答えと読まない。
    「13時で」が当たるのは 13:00 の候補だけ。13:30 の候補は「13:30」「13時30分」「13時半」で当てる
    （旅 S25：13:00 が空いているのに「13時で」で 13:30 の確認が出た）。当たらなければ、呼び出し側が
    言われた時刻そのものを調べ直す（正解 D4・D10）。
    「13時 30分」（間に空白）は13時30分と読む。「14時まで」「14時以降」「14時じゃなくて」の14時は、選んだ時刻ではない。
    「5時で」「夕方5時で」は 17:00 の候補（言ったとおりの時刻の候補が無いときだけ・13時〜20時台）。
    """
    normalized = re.sub(r"\s+時|時\s+(?=\d{1,2}分|半)", "時", normalize_input_text(text))
    if _REASON_NOT_A_PICK.search(normalized):
        return None
    starts = [
        (index, *str(candidate["start"]).split(":", 1))
        for index, candidate in enumerate(offer.candidates, 1)
        if ":" in str(candidate.get("start") or "")
    ]
    hits = [index for index, hour, minute in starts if _names_clock(normalized, int(hour), minute)]
    if not hits:
        hits = [
            index
            for index, hour, minute in starts
            if 13 <= int(hour) <= 20 and _names_clock(normalized, int(hour) - 12, minute, before=_NOT_IN_THE_MORNING)
        ]
    return hits[0] if len(hits) == 1 else None


def picked_record(offer: Offer, index: int) -> dict | None:
    """選ばれた枠に「どの提示の何番目か」を添えて返す。

    枠だけを保存すると、予約を作る直前に突き合わせる相手が
    自分自身しか無くなる。出どころを一緒に持たせて、後から
    提示そのものを引き直せるようにする。

    別のキーに分けないのは、選択を捨てる操作を
    `{"autopilot_picked_slot": {}}` の1回で終わらせるため
    （draft はキーを削除できず、上書きしかできない）。
    """
    candidate = offer.at(index)
    if candidate is None:
        return None
    return {**candidate, "offer_id": offer.offer_id, "index": index}


def verify_pick(offer: Offer | None, picked: dict | None) -> str | None:
    """保存した選択が、いまの提示の同じ番号と一致するか。

    ずれていれば理由を返す。合格なら None。
    bool ではなく理由を返すのは、止めた理由を記録と通知に載せるため。
    """
    if not isinstance(picked, dict) or not picked.get("offer_id") or not picked.get("index"):
        return "提示の記録が無い"
    if offer is None:
        return "提示が残っていない"
    if offer.offer_id != picked.get("offer_id"):
        return "提示が入れ替わっている"
    current = offer.at(int(picked["index"]))
    if current is None:
        return "番号が範囲外"
    for field_name in ("date", "start", "end", "practitioner_id"):
        if str(current.get(field_name)) != str(picked.get(field_name)):
            return "枠が入れ替わっている"
    return None


def matches_slot(candidate: dict | None, *, practitioner_id: Any, start_iso: str, end_iso: str) -> bool:
    """これから予約する枠が、患者が選んだ枠と同じか。

    予約を作る直前の最後の検算。

    **`candidate` には、患者が選んだ枠そのものを渡してはいけない。**
    draft から読み直した提示（`offer.at(index)`）を渡し、右辺には実際に
    予約へ渡す値を渡す。同じ dict の別表現を比べても、防ぎたい食い違いは
    原理的に検出できない（2026-09-08: 4引数すべてが同じ値から作られていた）。
    """
    if not isinstance(candidate, dict):
        return False
    try:
        if int(candidate.get("practitioner_id")) != int(practitioner_id):
            return False
    except (TypeError, ValueError):
        return False
    return (
        str(candidate.get("date")) == str(start_iso)[:10]
        and str(candidate.get("start")) == str(start_iso)[11:16]
        and str(candidate.get("end")) == str(end_iso)[11:16]
    )
