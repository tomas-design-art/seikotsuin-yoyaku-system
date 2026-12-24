"""予約がある人が、日時・時刻・分数・担当だけを送ったときの2択［新しく予約する］［予約を変更する］（正解 Q19・Q21・IN03・IN45・F11）。

ここに置くのは、文の読み分けと、覚えた内容の形だけ（DB・LINE には触れない）。

- 新しい予約とも、今ある予約の話とも書いていない文を、プログラムがどちらかに決めない（原則2）。AI の intent にも決めさせない。
- 「どちらとも書いていない」は、言葉の表で当てるのではなく、新しい予約・変更・取消・たずねる文の **残り** として決める。
- 覚えた内容（kept）は1つの辞書で持ち、下書きの date・time には入れない（2択に答える前に、どちらの手続きにも混ぜない）。
  形：text（流し直す文）・parsed（読み取り）・fields（言われた内容の種類ごとの控え）・asked_on（聞いた日）

Claude Code が決めたこと（決めの行に書いていない境目。根拠は（ ）の中）：
- 分数だけの「30分にしてほしい」は2択、「予約の時間を30分に」は変更。境目は「予約」「変更」の言葉（IN15・A18・A59。F6 より新しい決め）
- 「12/29の13時です」のように、今ある予約と同じ日時だけの文は2択（どちらの予約の話とも書いていない・原則2）
- 変更を終えた・空きを答えた「すぐ後」は、次の1通・1時間以内（遅刻の案内のあとと同じ長さ・Q21・IN45・Q19）
- 新しい予約の入口（メニューのボタン・入口の2択）を出した日は、そのあとの日時だけの文を新しい予約と読む（P06・P07）
- 2択の前で「誰でもいいです」とだけ言われたら、指名なしとして覚えて2択を出し直す（A71）。日時・担当・メニュー・施術時間を
  言われたら、覚えた内容に足して新しい予約として進める（オーナーの判断・正解 Q13）
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Any

from app.services.reply_plan import ReplyPlan

NEW = "new"
CHANGE = "change"

# 言われた内容の種類と、2択の文に並べる順。値は {"label": 文に出す言い方（無ければ None）, "words": 組み直すときの言い方}
FIELD_ORDER = (
    "date", "days", "time", "period", "range", "right_away", "minutes", "shorter",
    "practitioner", "anyone", "previous", "menu", "people",
)
# それだけでは、2択を出す内容にならないもの（人数だけの文は別の決め・A50）
_SUPPLEMENTS = {"people"}
# 1つ言い直されたら、一緒に入れ替わる種類（「午後で」のあとの「16時で」）
_REPLACED_TOGETHER = (
    {"date", "days", "right_away"},
    {"time", "period", "range", "right_away"},
    {"minutes", "shorter"},
    {"practitioner", "anyone", "previous"},
    {"menu"},
    {"people"},
)
# 種類ごとの、AI の読み取りの鍵。範囲・以外の日・前回と同じ などの条件は constraints にまとまって入る
_PARSED_KEYS = {
    "date": ("date",),
    "days": ("date",),
    "time": ("time",),
    "right_away": ("date", "time"),
    "minutes": ("duration_minutes",),
    "practitioner": ("practitioner",),
    "menu": ("menu_hint", "menu_name"),
}
_CONSTRAINT_KIND = (
    (re.compile(r"^(?:window|after|before|end_by|earlier|later)"), "range"),
    (re.compile(r"^(?:exclude_|date_range|weekday|only_)"), "days"),
    (re.compile(r"^asap"), "right_away"),
    (re.compile(r"^duration"), "shorter"),
    (re.compile(r"^ref_"), "previous"),
)


def _body(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _joined(text: str | None) -> str:
    return re.sub(r"\s+", "", _body(text))


# ── 文の読み分け ──

# 新しく予約したい、という言い方（A81・A94）。「予約」の語があるだけの文（「予約の件」「予約日を…」）は含めない
_ASKS_TO_BOOK = re.compile(
    r"予約(?:を|も|で)?(?:お願い|おねがい|希望|し(?:たい|ます|て(?:くだ|下さ|ほし|欲し|もら|いただ|頂)|とき|ておき)|する"
    r"|取り?(?:たい|ます|って|れ)|とり(?:たい|ます)|とって|入れ(?:たい|て(?!い|る|ま)|ます)|いただ|頂)"
    r"|予約(?:を|で)(?:$|[。、!！])"
    r"|次(?:回)?の(?:ご)?予約(?:を|も)(?!.{0,6}(?:確認|教え|知り|見せ))"
)
_ASKS_TO_BOOK_FOREIGN = re.compile(
    r"(?<!my )\b(?:book|booking|reserve|reservation|appointment)\b|预约|預約|订(?:位|个)|訂(?:位|個)|예약", re.IGNORECASE
)
_NEW_DECLINED = re.compile(r"(?:新しく|新規|新しい(?:の|方|ほう|予約)?)(?:の?予約)?(?:じゃ|では|で(?:は)?)な[くい]て?")


def without_declined_new(text: str | None) -> str:
    """「新しくじゃなくて」のような打ち消しを除いた文。"""
    return _NEW_DECLINED.sub("", _body(text))


def without_day_words(text: str | None) -> str:
    """「明日」「1/2」「土曜」のような日付の言葉を除いた文（時刻・分数は残す）。"""
    return _DAY_WORDS.sub("", _joined(text))


def says_new_booking(text: str | None) -> bool:
    """新しい予約を指す言葉があるか。"""
    return bool(_ASKS_TO_BOOK.search(_joined(text)) or _ASKS_TO_BOOK_FOREIGN.search(_body(text)))


# 「いつもので」「前回と同じ感じで」＝いつもの内容での新しい予約（A26）。「前回と同じ先生で」「同じ時間で」は中身だけ（A72・A73）
_SAYS_THE_USUAL = re.compile(
    r"いつも(?:の|と同じ|通り|どおり)(?!先生|院長|担当|施術時間|時間|時刻|長さ|曜日|人)"
    r"|(?:前回|この前|こないだ|先日|前)と(?:同じ|おなじ)(?!の?(?:先生|院長|担当|施術時間|時間|時刻|長さ|曜日|人))"
)


def says_the_usual(text: str | None) -> bool:
    return bool(_SAYS_THE_USUAL.search(_joined(text)))


# 「13時を15時に」：今ある予約の日時を言って、別の日時を言っている。「変更」の語が無くても、動かす話
_FROM_ONE_TO_ANOTHER = re.compile(
    r"(?:[日曜時分半]|\d|今日|明日|明後日)(?:\([^)]*\))?(?:から)?を、?[^。、]{1,14}?(?:[日曜時分半]|\d|今日|明日|明後日)(?:\([^)]*\))?(?:に|へ)"
)


def moves_from_one_to_another(text: str | None) -> bool:
    return bool(_FROM_ONE_TO_ANOTHER.search(_joined(text)))


# 「別の日で」「違う日に」。日付の無い「別の日」は、今ある予約の日から動かす話（A65・Q03・IN27）
_TO_ANOTHER_DAY = re.compile(r"(?:別|違う|ちがう|ほか|他)の?(?:日にち|日|曜日)(?:で|に|の(?!予約))")


def after_another_day(text: str | None) -> str | None:
    """「別の日で」と言っていれば、その後ろの文。言っていなければ None。"""
    joined = _joined(text)
    found = None if _OPENINGS.search(joined) else _TO_ANOTHER_DAY.search(joined)
    return joined[found.end():] if found else None


def not_sure(text: str | None) -> bool:
    """「行けないかも」「行けるか分からない」のように、言い切っていない文か（I6・A92）。"""
    return bool(re.search(r"かも|かな|かどうか|わから|分から|微妙", _joined(text)))


_ASKING = re.compile(r"[?？]|(?:です|でしょう|ます|ません)か|でしょうか|ですかね|っけ|[のん]$")
_OPENINGS = re.compile(r"空[いき]|あいて|埋ま|\b(?:available|availability)\b|有空|有位", re.IGNORECASE)
_ASKS_A_FAVOR = re.compile(r"(?:お願い|おねがい)(?:でき|出来)|(?:もらえ|いただけ|頂け|くれ)(?:ます|ません|る|ない)")
_CAN_I_COME = re.compile(
    r"行け|いけ|伺え|うかがえ|来れ|来られ|取れ|とれ|入れ|でき|出来|可能|大丈夫|(?:いい|良い|よい|よろしい|だめ|ダメ|無理)(?:です|でしょう|$|[?？])|どうです"
)
_SLOT_KINDS = {"date", "days", "time", "period", "range", "practitioner"}


def asks(text: str | None) -> bool:
    """たずねる形の文か。"""
    return bool(_ASKING.search(_joined(text)))


def asks_a_favor(text: str | None) -> bool:
    """「お願いできますか」「入れてもらえますか」：たずねる形で頼んでいる文か。"""
    return bool(_ASKS_A_FAVOR.search(_joined(text)))


def asks_about_openings(text: str | None, kinds: set[str]) -> bool:
    """空き・予約できるかをたずねる文か（A35。2択を挟まず、今までどおり空きを答える）。

    「お願いできますか」は頼む文（A47 の例文）、「30分でもいいですか？」は分数だけの希望（A15・A59）、「このあとすぐ行けますか」は
    今すぐの希望（A95 の例文）なので、空きをたずねる文には数えない。
    """
    body = _joined(text)
    if _OPENINGS.search(_body(text)):
        return True
    if not _ASKING.search(body) or asks_a_favor(text) or "right_away" in kinds:
        return False
    return bool(kinds & _SLOT_KINDS and _CAN_I_COME.search(body))


# 予約の内容と一緒に書かれる、頼む言葉・助詞・前置き。AI が雑談と読んだ文に、これと内容のほかに何か残れば、希望とは読まない
_BESIDE_THE_WISH = re.compile(
    r"お願い(?:いた)?(?:します|したい(?:です)?|致します)?|おねがい(?:します)?|希望(?:です|します)?|やっぱり|やはり|では|じゃあ|それなら"
    r"|すみません|すいません|(?:が|で)?(?:いい|良い|よい)(?:です)?|ください|下さい|です|ます|から|より|くらい|ぐらい|ごろ|頃|あたり|先生|院長|担当"
    r"|[のにでがはをへとも、。,.!！?？・~〜\-\s]"
)
_DAY_WORDS = re.compile(
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}[月/]\d{1,2}日?|\d{1,2}日(?!間)|\([月火水木金土日]\)|[月火水木金土日]曜日?"
    r"|今日|本日|明後日|明日|あさって|あした|再来週|来週|今週|週末|来月|今月|月末"
)
_CLOCK_AND_MINUTES = re.compile(r"\d{1,2}時(?:\d{1,2}分|半)?|\d{1,2}:\d{2}|\d{1,3}分")


def only_the_wish(text: str | None, fields: dict[str, dict]) -> bool:
    """予約の内容と頼む言葉だけでできている文か（「明日は雨ですね」「明日よろしくお願いします」は False）。"""
    rest = _joined(text)
    # 担当の名前は、姓だけで言われることが多い（「上田先生で」）ので、語ごとに除く
    said = {part for f in fields.values() for part in re.split(r"\s+|先生", _body(f.get("words"))) if part}
    for words in sorted(said, key=len, reverse=True):
        rest = rest.replace(words, "")
    rest = _CLOCK_AND_MINUTES.sub("", without_day_words(rest))
    return not _BESIDE_THE_WISH.sub("", rest)


_PRICE_CLAUSE = re.compile(r"料金|値段|金額|いくら|費用|何円")
_ALSO = re.compile(r"^(?:あと|それと|それから|ちなみに|また|で|ついでに|あわせて|合わせて)$")


def without_price(text: str) -> str:
    """料金をたずねる節を落とした残り（A63：希望と料金が1通に入っている文）。落とすものが無ければ、そのまま返す。"""
    if not _PRICE_CLAUSE.search(_body(text)):
        return text
    parts = [part.strip() for part in re.split(r"[、。!！?？\n]+", _body(text))]
    return "、".join(part for part in parts if part and not _PRICE_CLAUSE.search(part) and not _ALSO.match(part))


# ── 文から、種類ごとの言葉を拾う ──

_CLOCK = r"(?:\d{1,2}時(?:\d{1,2}分|半)?|\d{1,2}:\d{2})"
FIELD_WORDS: dict[str, re.Pattern[str]] = {
    "period": re.compile(r"午前中?|午後(?:イチ|いち|一)?|お?昼(?:過ぎ|すぎ|前)?|夕方|夜|晩|朝(?:イチ|いち|一番?)?|morning|afternoon|evening|night", re.IGNORECASE),
    "range": re.compile(rf"{_CLOCK}から{_CLOCK}(?:の間|まで)?|{_CLOCK}\s*(?:以降|以後|以前|までに?|より(?:前|後|あと)|過ぎ|すぎ)"),
    "days": re.compile(
        r"(?:[月火水木金土日祝]曜?日?(?:と|や|・|、))*[月火水木金土日祝]曜?日?以外|\d{1,2}日以外|平日|土日祝?|祝日|週末|来週|再来週|今週|来月|今月中?|月末|いつでも"
        r"|[月火水木金土日]曜日?"
    ),
    "right_away": re.compile(r"このあとすぐ|この後すぐ|このあと|この後|今からすぐ|今から|いまから|今すぐ|いますぐ|すぐに|すぐ|直近"),
    "shorter": re.compile(
        r"短い時間(?:でも(?:いい|良い|大丈夫|可)|で)?|短時間(?:でも(?:いい|良い|大丈夫|可)|で)?|短く(?:なっ)?ても(?:いい|良い|大丈夫|構い?ません)?|短めで?も?"
        r"|時間を?短く|何分(?:なら|だったら|でしたら)|どの(?:くらい|ぐらい)の時間(?:なら|だったら|でしたら)"
    ),
    "anyone": re.compile(r"(?:誰|だれ|どなた|どの先生)でも(?:いい|良い|大丈夫|構い?ません)?|[^、。\s]{1,8}(?:以外|でなくて|じゃなくて|ではなくて)も?(?:いい|良い|大丈夫)?"),
    "previous": re.compile(
        r"(?:前回|この前|こないだ|前|いつも)(?:と|の)?(?:同じ|おなじ)?の?(?:先生|院長|担当(?:者)?|施術時間|時間|時刻|長さ|曜日|人)"
        r"|(?:同じ|おなじ)(?:先生|担当(?:者)?|施術時間|時間|時刻|長さ|曜日|人)"
    ),
    "people": re.compile(r"(?:\d{1,2}|[一二三四五六])\s*(?:人|名)(?:分|とも|一緒)?|ふたり|家族(?:で|と|も)|夫婦(?:で|と|も)|友達(?:と|も)|友人(?:と|も)"),
}


def words_of(kind: str, text: str | None) -> str | None:
    """その種類の内容を言っている言葉。無ければ None。"""
    found = FIELD_WORDS[kind].search(_body(text))
    return found.group(0) if found else None


def has_wish(fields: dict[str, dict]) -> bool:
    return bool(set(fields) - _SUPPLEMENTS)


def date_words(day: date) -> str:
    return f"{day.month}月{day.day}日"


def time_words(value: str) -> str:
    hour, minute = int(value[:2]), int(value[3:5])
    return f"{hour}時{minute}分" if minute else f"{hour}時"


# ── 覚えた内容 ──


def keep(text: str, parsed: dict | None, fields: dict[str, dict], today: date) -> dict:
    """2択に答えるまで覚えておく形。文に無い日付・時刻（AI が補った今日の日付など）は、覚えない（B2・Q19）。"""
    kept = {key: value for key, value in (parsed or {}).items() if value not in (None, "", [])}
    if not {"date", "days", "right_away"} & set(fields):
        kept.pop("date", None)
    if not {"time", "right_away"} & set(fields):
        kept.pop("time", None)
    for key in ("intent", "polarity", "current_date", "current_time", "reply_action", "attendance", "needs_human"):
        kept.pop(key, None)
    return {"text": text, "parsed": kept, "fields": fields, "asked_on": today.isoformat()}


def _constraint_kinds(constraint: str) -> set[str]:
    kinds = {kind for pattern, kind in _CONSTRAINT_KIND if pattern.search(str(constraint))}
    return kinds | ({"period"} if "range" in kinds else set())


def fold(kept: dict, text: str, parsed: dict | None, fields: dict[str, dict], today: date) -> dict:
    """覚えた内容に、言い足し・言い直しを合わせる（X8：言われていない内容は消さない）。

    同じ種類を言い直していなければ、文をつなぐだけ。言い直していれば、古いほうのその種類を捨て、残りを言葉に組み直してつなぐ
    （古い文を残すと、あとの読み取りが前の日付・時刻を拾う）。
    """
    added = keep(text, parsed, fields, today)
    old_fields = kept.get("fields") or {}
    replaced = {kind for group in _REPLACED_TOGETHER if group & set(fields) for kind in group}
    if "date" in fields and "date" not in old_fields and not {"days", "right_away"} & set(old_fields):
        replaced -= {"date", "days"}
    rest = {kind: value for kind, value in old_fields.items() if kind not in replaced}
    old_parsed = dict(kept.get("parsed") or {})
    if rest != old_fields:
        for kind in replaced:
            for key in _PARSED_KEYS.get(kind, ()):
                if kind in old_fields:
                    old_parsed.pop(key, None)
        old_text = "、".join(rest[kind]["words"] for kind in FIELD_ORDER if kind in rest and rest[kind].get("words"))
    else:
        old_text = str(kept.get("text") or "")
    constraints = [c for c in old_parsed.get("constraints") or [] if not _constraint_kinds(c) & replaced]
    merged_parsed = {**old_parsed, **added["parsed"]}
    merged_constraints = [*constraints, *(c for c in added["parsed"].get("constraints") or [] if c not in constraints)]
    merged_parsed.pop("constraints", None)
    if merged_constraints:
        merged_parsed["constraints"] = merged_constraints
    return {
        "text": "\n".join(part for part in (old_text, text) if part),
        "parsed": merged_parsed,
        "fields": {**rest, **fields},
        "asked_on": today.isoformat(),
    }


def as_reading(kept: dict, choice: str) -> dict:
    """2択に答えたあと、覚えた文をもう一度流すときの読み取り。意味はボタン（答え）が決めている（H3）。"""
    return {
        "constraints": [],
        "confidence": "high",
        **(kept.get("parsed") or {}),
        "intent": choice,
        "has_reservation_intent": True,
        "polarity": "none",
        "needs_human": False,
        "reply_action": "reply",
    }


# ── 2択の文 ──


def question_plan(fields: dict[str, dict], booked: list[str]) -> ReplyPlan:
    """2択の骨格。言われた内容と、今あるご予約の日時はコードが入れる（B2）。まだ何も決まっていないので「承りました」とは書かない。"""
    day = (fields.get("date") or {}).get("label")
    others = [fields[k]["label"] for k in FIELD_ORDER if k in fields and k != "date" and fields[k].get("label")]
    clock = {fields[k]["label"] for k in ("time", "period", "range") if k in fields and fields[k].get("label")}
    said = " ".join(part for part in (day, *(o for o in others if o in clock)) if part)
    said = "・".join(part for part in (said, *(o for o in others if o not in clock)) if part)
    facts = [f"{said} ですね。" if said else "ご希望、ありがとうございます。"]
    facts.append(f"今のご予約は {'、'.join(booked)} です。")
    keep_words = [label for k in FIELD_ORDER if (label := (fields.get(k) or {}).get("label"))]
    return ReplyPlan(
        facts=facts,
        ask="新しくご予約されますか、それとも今のご予約を変更されますか？",
        ask_about="ご予約",
        keep=[*keep_words, *booked, "新しく", "変更"],
        strict_times=True,
    )


# ── 2択への、ボタンでない答え ──

_TAIL = r"(?:の?(?:方|ほう)|のやつ|番目?|つ目)?(?:で|に|が)?(?:お願い(?:いた)?(?:します)?|おねがいします|いい(?:です)?|良い(?:です)?|します)?(?:です)?"
_FIRST = re.compile(rf"^(?:上|一番上|1|一|最初|左){_TAIL}$")
_SECOND = re.compile(rf"^(?:下|一番下|2|二|後|最後|右){_TAIL}$")
_SAYS_NEW = re.compile(r"新しく|新規|新しい|別の(?:ご)?予約|もう(?:1|一)(?:件|つ)")
_SAYS_CHANGE = re.compile(r"(?:今|いま|元|もと)の(?:ご)?予約(?!は?そのまま|とは別|は?残)")


def read_choice(text: str | None, *, wants_change: bool, wants_new: bool = False) -> str | None:
    """2択への文字の答え。両方に読める・どちらにも読めないときは None（分からない返事として数える・Q30）。

    wants_change は「変更」の言葉があるか（打ち消しは数えない）、wants_new は「予約したい」の言葉があるか。どちらも、会話の
    ほかの場面と同じ見方を呼び出し側で当てたもの。番号・上下は、文がそれだけのときに限る（「2人で」「1日で」を番号と読まない）。
    """
    body = re.sub(r"[\s、。,.!！?？()]+", "", _joined(text))
    if _FIRST.match(body):
        return NEW
    if _SECOND.match(body):
        return CHANGE
    new = bool(_SAYS_NEW.search(_NEW_DECLINED.sub("", body))) or wants_new
    change = wants_change or bool(_SAYS_CHANGE.search(body))
    if new == change:
        return None
    return NEW if new else CHANGE


_THANKS = re.compile(
    r"(?:了解|りょうかい|承知|わかり|分かり|ありがとう|有難う|(?:ござい)?ま(?:す|した)|です|いたし|致し|しました|よろしく|宜しく|お願い|どうも|はい(?=了解|ありがと|わか|分か|承知))+"
)


def only_thanks(text: str | None) -> bool:
    """お礼・了解だけの文か（A37・A43・A51：返信せず、状態も変えない）。「はい」「大丈夫です」は、分からない返事に数える（A04・A55）。"""
    words = re.sub(r"[\W_ー]+", "", _joined(text))
    return bool(_THANKS.fullmatch(words)) and bool(re.search(r"了解|りょうかい|承知|わかり|分かり|ありがとう|有難う", words))


def field(label: str | None, words: Any) -> dict:
    return {"label": label, "words": str(words)}
