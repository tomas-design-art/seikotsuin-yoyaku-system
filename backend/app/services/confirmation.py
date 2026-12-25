"""「はい/いいえ」の読み取り。分からないときは実行しない側へ倒す。

2026-09-08 に実コードで測った結果：

    "ありがとうございます！よろしくお願いします" → 肯定
    "15時でお願いします"                        → 肯定（提示済みの14:00が確定する）
    "16時に変更でお願いします"                   → 肯定（変更したいのに確定する）
    "やっぱり明日にできますか"                    → 肯定でも否定でもない → 同じ確認を無限に返す

原因は判定が bool だったこと。「わからない」を表現できないので、
分からない返事が必ず「肯定でない」＝ 何も起きない側か、
マーカーの部分一致（"お願い" が肯定語）で「肯定」＝ 実行する側かのどちらかに落ちる。

ここでは三値で答える。

- YES     … 実行してよい
- NO      … 実行しない。前の段階へ戻す
- UNCLEAR … **実行しない。もう一度尋ねる。それでも分からなければ人へ渡す**

確認の種類（取消・新しい予約・変更・いつもの・新規登録）で、同じ言葉の意味が変わる。種類は `kind` で受け取り、
読むのは `read_answer` の1か所だけにする（正解 Q07・Q36・CD16）。何と言っているかの言葉の表は `confirm_words`。

- YES に倒すのは、文字がはっきり承知しているときだけ（取消の確認では、取り消す意思がはっきりしていて打ち消しが無いとき）
- AI の読み取り（polarity・intent）は、文字だけではどちらとも決まらないときの手がかり。YES にする側には使わない

判定の順番そのものが仕様なので、`read_answer` の中の順序を入れ替えないこと。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from datetime import date
from typing import Any

from app.services import confirm_words
from app.services.confirm_words import BOOKING, CANCEL, CHANGE, KEEP, REGISTER, USUAL
from app.utils.normalize import normalize_input_text

YES = "yes"
NO = "no"
UNCLEAR = "unclear"

# 否定を先に判定するので「いいえ」が肯定の「いい」に誤爆しない。
NEGATIVE_MARKERS = (
    "いいえ", "いや", "やだ", "やめ", "だめ", "ちがう", "違う", "結構", "けっこう",
    "取りやめ", "とりやめ", "no", "nope",
)
# 「はい」は部分一致で拾わない（下の _HAI）。「保険証はいりますか」にも入っているため
AFFIRMATIVE_MARKERS = (
    "うん", "ええ", "いいよ", "いいですよ", "いいです", "それでいい", "それで",
    "おねがい", "お願い", "だいじょうぶ", "大丈夫", "了解", "りょうかい", "りょ",
    "よろしく", "オッケー", "おっけー", "おけ", "ok", "okay", "yes", "yeah", "yep",
    "sure", "please", "네", "예", "응", "好",
)

# ボタン（postback）は本文を「はい」「いいえ」に差し替えて入り直してくる。「はい？」は聞き返しなので含めない（正解 CD83）
_BUTTON_ANSWERS = {"はい": YES, "いいえ": NO}

# 患者が「今回このメッセージで述べたこと」の箱。
# 解析が Gemini でも正規表現フォールバックでも、ここには今回の発話の分しか入らない
# （履歴からの引き継ぎは date_inherited / time_inherited へ逃がされている）。
_WISH_FIELDS = ("time", "date", "practitioner", "duration_minutes")

# 「いつもの（メニュー）」の確認だけは、同じ文に日時が入っていても構わない。
# 確認しているのはメニュー・施術時間・担当であって、枠ではないため。
# （「うん、それでいいよ。明日の午後どう？」の日時は後段が拾う）
MENU_WISH_FIELDS = ("practitioner", "duration_minutes")


# 施術者の名指しの言い方。名前（または「院長」）の後ろに「先生・さん」があってもよい。
# 「がいいです」「でお願いします」は肯定の語を含むので、確認への「はい」と取り違えないための見分けにも使う。
# 「に聞きたいことがあります」「でも構いません」「ですか？」のような名指しでない文は拾わない（正解 A5・C4・D8）。
# 名前と日時を「の」でつなぐ言い方（「上田先生の15時でお願いします」「上田さんの明日の午後がいいです」・2026-12-25 旅 J109）。
# 日時のすぐ後ろが頼む言い方のときだけ拾う。「上田先生の15時の予約を」「上田先生の15時は」「上田先生の15時を16時に」は、
# すでにある予約の話や質問なので拾わない。「15時で取ってある」「15時から予約したのですが」も同じ。
_NAMED_WHEN = (
    r"(?:今日|本日|きょう|明日|あした|明後日|あさって|今週|来週|再来週|[月火水木金土日]曜日?|\d{1,2}/\d{1,2}|\d{1,2}月\d{1,2}日|\d{1,2}日"
    r"|\d{1,2}:\d{2}|\d{1,2}時(?:半|\d{1,2}分)?|午前中?|午後|お?昼|夕方|夜)"
)
_ALREADY_BOOKED = (
    r"(?!.{0,10}(?:(?:し|取っ|とっ|入れ|入っ)て(?:い(?:る|て|た(?!だ)|ま)|あ|お(?:り|いた(?!だ))|る|た|ま)|(?:し|取っ|とっ|入れ)た(?!い)"
    r"|キャンセル|取り?消|やめ|合って))"
)
_NOMINATION_WITH_WHEN = (
    rf"の\s*{_NAMED_WHEN}(?:\s*の?\s*{_NAMED_WHEN})*\s*(?:頃|ごろ|くらい|ぐらい)?\s*(?:の(?:枠|ところ|時間))?\s*"
    r"(?:が(?:いい|良い|よい)|(?:で(?![もはなすし])|から(?=お願い|で|予約))" + _ALREADY_BOOKED +
    r"|に(?:し(?:て|ま)|変え|変更(?:して|したい|お願い|を|で)|お願い)|を(?:お願い|希望)|希望|お願い" + _ALREADY_BOOKED + r")"
)
_NOMINATION_TAIL = (
    r"\s*(?:先生|さん|様)?\s*"
    r"(?:が(?:いい|良い|よい)|の方が(?:いい|良い|よい)|で(?![もはなすし])"
    r"|に(?:し(?:て|ま)|変え|替え|代え|お願い|見て|診て|みて)|を(?:お願い|希望|指名)|希望|指名"
    rf"|{_NOMINATION_WITH_WHEN})"
    # 否定（「上田先生に変えないで」）・質問（「上田先生がいいですか」）は名指しではない
    r"(?!(?:です|でしょう|ます)?か|ない|なくて|ません|わけ)"
)
DIRECTOR_NOMINATION = re.compile("院長" + _NOMINATION_TAIL)
# 名前が出ていても、その人を指名してはいない言い方（AI が担当を返してきても、担当を動かさない）
_NOT_NOMINATING_TAIL = (
    r"\s*(?:先生|さん|様)?\s*"
    r"(?:に(?:聞|訊|尋|相談|質問)|でも(?:構|かま|いい|良い|よい|大丈夫)|はどんな|ってどんな"
    # 「時田先生でなくても大丈夫です」は指名を外す言い方（下の _RELEASE_NAME_TAIL）。名前が出ていても指名ではない
    r"|(?:で|じゃ|では)(?:なく|ない(?![とん]))|以外|にこだわ)"
)

# 指名を取り下げる言い方（正解 A4・D8・CD48：指名なしは別の担当も出す）。範囲は Claude Code が決めたこと（fix_r4）。
# ① 担当を問わない：「誰でも」「どなたでも」「どの先生でも」「先生は問いません」「指名はなし」
_ANY_PERSON = r"(?:誰|だれ|どなた|どの(?:先生|施術者|スタッフ|方|人|担当者?))"
_RELEASE_ANY = re.compile(
    _ANY_PERSON + r"(?:でも|であれば|なら)(?!.{0,8}(?:利用|予約でき|受け|入れ|使え|行け|見られ))"
    r"|(?:先生|担当者?|施術者|スタッフ|指名|こだわり)(?:は|の方は|には|も)?(?:特に|別に|全く|まったく)?"
    r"(?:問い?(?:ません|ない|わず)|問わ(?:ない|ず)|不問|こだわ(?:り)?(?:ません|ない|は(?:ありません|ない))"
    r"|気にし(?:ません|ない)|いらない|いりません|なし|無し|どちらでも)"
    r"|指名(?:は|も)?(?:特に|別に)?(?:ありません|ない(?!でく|で下)|しません|しない)"
)
# ほかの人でもよい・今の人でなくてもよい：「他の先生でも大丈夫です」「今の先生じゃなくてもいいです」「担当は変わっても大丈夫です」。
# 尋ねる文（「他の先生でも大丈夫ですか」）は含めない。Claude Code が決めたこと：「どなたでも」と同じに扱う（正誤表 P34 の A71）
_ANOTHER_IS_FINE = re.compile(
    r"(?:(?:他|ほか|別|違う)の?(?:先生|施術者|スタッフ|担当者?)(?:の方)?でも"
    r"|今の(?:先生|施術者|担当者?)(?:の方)?(?:で|じゃ|では)なくて?も?"
    r"|(?:先生|施術者|担当者?)(?:は|が)?今の(?:まま|人|方)(?:で|じゃ|では)なくて?も?"
    r"|(?:先生|施術者|担当者?)(?:は|が)?(?:変|替|代|か)わって(?:しまって)?も)"
    r"(?:いい|良い|よい|大丈夫|だいじょうぶ|構い?ません|かまいません|構わない|かまわない|ok)(?!(?:です)?か)",
    re.IGNORECASE,
)
# ② 名前の人でなくてもよい：「時田先生でなくても大丈夫です」「時田先生じゃなくていい」「時田先生以外でも」
_RELEASE_NAME_TAIL = (
    r"\s*(?:先生|さん|様)?\s*"
    r"(?:(?:で|じゃ|では)(?:なく|ない(?![とん]))|以外でも|にこだわ(?:り)?(?:ません|ない|は(?:ありません|ない)))"
)
DIRECTOR_RELEASE = re.compile("院長" + _RELEASE_NAME_TAIL)


def names_director(text: str | None) -> bool:
    return bool(DIRECTOR_NOMINATION.search(normalize_input_text(text)))


def _name_parts(names: Iterable[str]) -> dict[str, list[str]]:
    """施術者の名前ごとの、名指しに使える語。空白で分けた各部分（姓・名）と全体。
    ほかの施術者の名前にも入っている部分（例：全員に共通の語）は、だれのことか分からないので使わない。"""
    names = [str(name).strip() for name in names if name and str(name).strip()]
    all_parts: dict[str, list[str]] = {}
    for name in names:
        all_parts[name] = [name, *name.split()] if len(name.split()) > 1 else [name]
    counts: dict[str, int] = {}
    for parts in all_parts.values():
        for part in set(parts):
            counts[part] = counts.get(part, 0) + 1
    return {
        name: [part for part in dict.fromkeys(parts) if counts[part] == 1 or part == name]
        for name, parts in all_parts.items()
    }


def nomination_at(text: str | None, names: Iterable[str]) -> tuple[int, str] | None:
    """文が名指ししている施術者の（言った位置, 名前）。名指しが無ければ None。2人以上なら、あとに言った人。

    名前は施術者の表から読む（決め打ちしない）。「院長」は役職なので、ここでは扱わない（names_director）。
    """
    body = normalize_input_text(text)
    if not body:
        return None
    found: tuple[int, str] | None = None
    for name, parts in _name_parts(names).items():
        for part in parts:
            for match in re.finditer(re.escape(normalize_input_text(part)) + _NOMINATION_TAIL, body):
                if found is None or match.start() > found[0]:
                    found = (match.start(), name)
    return found


def nominated_name(text: str | None, names: Iterable[str]) -> str | None:
    found = nomination_at(text, names)
    return found[1] if found else None


def director_nomination_at(text: str | None) -> int | None:
    """「院長（先生）がいいです」を言った位置。無ければ None。"""
    positions = [m.start() for m in DIRECTOR_NOMINATION.finditer(normalize_input_text(text))]
    return max(positions) if positions else None


# 「時田先生の空いてる時間ある？」「時田先生、一日空いてないの？」「院長は何時なら取れますか」：その人の空きを尋ねている。
# 「上田先生しか空いてないの？」「時田先生以外で空いてる？」「時田先生が空いてなければ」は、その人を頼んでいない
_OPENINGS_TAIL = (
    r"\s*(?!(?:先生|さん|様)?\s*(?:しか|だけ|以外|じゃ|では|でな|でも|が))[^。！!\n]{0,16}?"
    r"(?:空[いき]|あいて|取れ(?:る|ます|ない|ません)|埋ま)(?!てな(?:けれ|かった|きゃ)|ていな(?:けれ|かった|きゃ)|なければ|なかったら)"
)


def asked_openings_of(text: str | None, names: Iterable[str]) -> str | None:
    """だれの空きを尋ねているか（施術者の名前。院長は「院長」）。だれとも決まらない・2人以上なら None。"""
    body = normalize_input_text(text)
    if not body:
        return None
    asked = {
        name
        for name, parts in _name_parts(names).items()
        if any(re.search(re.escape(normalize_input_text(part)) + _OPENINGS_TAIL, body) for part in parts)
    }
    if re.search("院長" + _OPENINGS_TAIL, body):
        asked.add("院長")
    return next(iter(asked)) if len(asked) == 1 else None


def names_practitioner(text: str | None, names: Iterable[str]) -> bool:
    return nominated_name(text, names) is not None


def releases_nomination(text: str | None, names: Iterable[str]) -> bool:
    """指名を取り下げる言い方か（「誰でもいいので」「どなたでも大丈夫です」「時田先生でなくても大丈夫です」）。

    別の人を名指ししている文（「誰でもいいけど上田先生で」）は、取り下げではなく名指し（そちらを採る）。
    """
    body = normalize_input_text(text)
    if not body:
        return False
    if nomination_at(body, names) is not None or director_nomination_at(body) is not None:
        return False
    if _RELEASE_ANY.search(body) or DIRECTOR_RELEASE.search(body) or _ANOTHER_IS_FINE.search(body):
        return True
    return any(
        re.search(re.escape(normalize_input_text(part)) + _RELEASE_NAME_TAIL, body)
        for parts in _name_parts(names).values()
        for part in parts
    )


def mentions_without_nominating(text: str | None, names: Iterable[str]) -> bool:
    """名前は出ているが、指名ではない文（「上田先生に聞きたいことがあります」「上田先生でも構いません」）か。"""
    body = normalize_input_text(text)
    if not body:
        return False
    for parts in _name_parts(names).values():
        for part in parts:
            if re.search(re.escape(normalize_input_text(part)) + _NOT_NOMINATING_TAIL, body):
                return True
    return False


def _squash(text: str | None) -> str:
    """字幅を揃え、空白と句読点を落とす。ボタンの答えを見分けるためだけに使う。"""
    return re.sub(r"[\s　,，!！。､、]+", "", normalize_input_text(text).lower())


def looks_negative(text: str | None) -> bool:
    t = (text or "").lower()
    # 英字の語は単語で見る（「now」を no と読まない）
    return any(
        re.search(rf"(?<![a-z]){marker}(?![a-z])", t) if marker.isascii() else marker in t for marker in NEGATIVE_MARKERS
    )


# 返事の「はい」：文の頭か切れ目のあとにあるもの、またはそのすぐあとで切れるもの。
# 「料金はいくらですか」「保険証はいりますか」「先生はいますか」のように、助詞の「は」と次の語の頭が並んだだけのものや、
# 「はいる」の活用（「はいれますか」）は返事ではない。拾い損ねても、同じ確認をもう一度出すだけで済む（Claude Code が決めたこと）
_HAI = re.compile(
    r"(?:^|\W)はい(?!く[らつ]|つ|かが|[らりるれろたて]|って|った|っぱ)"
    r"|はい(?=$|\W|です|ー|っ(?:$|\W))"
)
# 「いいですか」「大丈夫ですか」は聞いている言い方で、承知の返事ではない。「ええと」「りょうきん」も同じ字が並んだだけ
_NOT_AN_ANSWER = re.compile(
    r"(?:いい|大丈夫|だいじょうぶ|ok|オッケー|おっけー|おけ)(?:です)?か(?=$|\W|な|ね|しら|ー)"
    r"|ええっ?と|りょ(?=う(?!かい))"
)


_THIS_NUMBER = re.compile(r"[0-9一二三四五六七八九]\s*番目?(?:で|の(?:枠|時間|ほう|方)で)?")


def says_hai(text: str | None) -> bool:
    """返事の「はい」が入っているか。"""
    return bool(_HAI.search((text or "").lower()))


def looks_affirmative(text: str | None) -> bool:
    if looks_negative(text):
        return False
    t = _NOT_AN_ANSWER.sub(" ", (text or "").lower())
    return says_hai(t) or any(marker in t for marker in AFFIRMATIVE_MARKERS)


def names_a_different_wish(
    parsed: dict | None,
    expected: dict | None = None,
    wish_fields: tuple[str, ...] = _WISH_FIELDS,
) -> bool:
    """患者が、いま確認している内容とは別の希望を述べているか。

    材料は解析結果の4欄だけ。**新しい正規表現は書かない。**
    「15時でお願いします」は "お願い" があるので肯定語としては通るが、
    time=15:00 を述べているので、いま確認している枠への同意ではない。

    `expected`（いま確認している枠。`{"date": "2026-09-07", "start": "14:00"}`）を
    渡すと、述べた日時がそれと同じ場合だけ「別の希望ではない」と見なす。
    「はい、14時でお願いします」を無用に聞き返さないため。
    """
    if not isinstance(parsed, dict):
        return False

    stated = {key: (parsed.get(key) if key in wish_fields else None) for key in _WISH_FIELDS}
    if not any(value not in (None, "") for value in stated.values()):
        return False

    expected = expected or {}
    # 確認している施術時間と同じ分数を言うだけの返事（「45分でお願いします」）は、同意（正解 D16・CD18）。
    # 別の分数は別の希望（言い直し）
    if (
        stated["duration_minutes"]
        and expected.get("duration_minutes") is not None
        and str(stated["duration_minutes"]) == str(expected["duration_minutes"])
    ):
        stated["duration_minutes"] = None

    # 担当や施術時間を述べているなら、枠そのものへの同意ではない。
    if stated["practitioner"] or stated["duration_minutes"]:
        return True

    expected_date = expected.get("date")
    expected_start = expected.get("start")

    # 比較する幅が違う。時刻は "14:00" の5文字、日付は "2026-09-07" の10文字。
    for value, matches, width in (
        (stated["time"], expected_start, 5),
        (stated["date"], expected_date, 10),
    ):
        if value in (None, ""):
            continue
        # 確認中の枠が分からない、または述べた値と食い違う → 別の希望
        if not matches or str(value)[:width] != str(matches)[:width]:
            return True
    return False


# 文に書いてある施術時間・日付・時間帯。「10分前に着きます」「夜分にすみません」は、確認している値の話ではない
_MINUTES_SAID = re.compile(r"(?<!\d)(?:(\d{1,2})時間(?:(半)|(\d{1,2})分)?|(\d{1,3})分間?)(?!(?:くらい|ぐらい|ほど|程度|だけ|も)?(?:前|後|早|遅))")
_DATE_SAID = re.compile(
    r"(?:(?<!\d)(?:\d{4}[年/-])?(\d{1,2})(?:月|/)(\d{1,2})(?!\d)日?|(?<![\d時])(\d{1,2})日(?!前|後|間|以内|中))(?:の?[(]?([月火水木金土日])(?:曜日?)?[)])?"
    r"|([月火水木金土日])曜日?"
)
_NEAR_DATE = re.compile(r"明後日|あさって|明日|あした|(?:今日|本日)(?!は)|(?:再来|来|今)週(?:の|末)?|来月|今月|平日|土日|週末")
_PART_OF_DAY = re.compile(r"午前中?|午後|お?昼(?:過ぎ|すぎ|ごろ|頃)?|朝(?!早く|から)|夕方|夜(?!分|中|遅く)")
_PART_HOURS = {"午前": (0, 12), "朝": (0, 11), "午後": (12, 24), "昼": (11, 16), "夕": (15, 20), "夜": (17, 24)}
_TAKES_IT = re.compile(r"\s*(?:で|に|の|が|から|まで|以|過|す|前|とか|か)")


_CLOCK_SAID = re.compile(r"(?<!\d)(\d{1,2})(?::(\d{2})(?!\d)|時(?!間)(?:(半)|(\d{1,2})(?!\d)分?)?)")
# 「4時までに終わるなら」「16時までに終わるのであれば」
_IF_DONE_BY = re.compile(
    rf"{_CLOCK_SAID.pattern}まで(?:に)?(?:は)?終(?:わ|え)(?:る|れる|られる)(?:の|ん)?(?:なら(?!な)ば?|であれば|だったら|でしたら)"
)


def _mark_values(text: str | None, parsed: dict | None, expected: dict | None, kind: str) -> str:
    """文の中の日付・時刻・施術時間を、いま確認している値と「同じ」「違う」の印に置きかえる。

    比べるのは文に書いてある数字。「明日」のような言い方だけ、AI が読んだ日付と比べる。
    メニューの確認（いつもの）・新規登録では日時を聞いていないので、比べずに「一緒に言われた日時」とする。
    """
    body = normalize_input_text(text)
    expected = expected or {}
    asks_when = kind not in (USUAL, REGISTER)
    day = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(expected.get("date") or "")[:10])
    shown = date(*map(int, day.groups())) if day else None
    minutes = expected.get("duration_minutes")
    begin = _clock_minutes(expected.get("start"))
    finish = begin + int(minutes) if begin is not None and minutes else None
    seen: list[int] = []

    def drop_met_end(match: re.Match[str]) -> str:
        # 「はい、4時までに終わるなら」：確認している枠がもう満たしている条件は、付いていないのと同じ（正解 D8・D13）
        limit = int(match.group(1)) * 60 + (30 if match.group(3) else int(match.group(2) or match.group(4) or 0))
        if begin is None or finish is None:
            return match.group()
        return "" if finish <= (limit if limit > begin else limit + 12 * 60) else match.group()

    def mark(same: bool) -> str:
        return (confirm_words.SAME if same else confirm_words.OTHER) if asks_when else confirm_words.WHEN

    def mark_clock(match: re.Match[str]) -> str:
        minute = 30 if match.group(3) else int(match.group(2) or match.group(4) or 0)
        value = int(match.group(1)) * 60 + minute
        targets = [begin, finish] if seen else [begin]
        seen.append(value)
        same = any(target is not None and (value - target) % (12 * 60) == 0 for target in targets)
        return mark(same and not only_bounds_the_wish(body[match.end():] if len(seen) == 1 else ""))

    def mark_minutes(match: re.Match[str]) -> str:
        hours, half, rest, only = match.groups()
        value = int(only) if only else int(hours) * 60 + (30 if half else int(rest or 0))
        same = minutes is not None and value == int(minutes)
        return confirm_words.SAME if same else confirm_words.OTHER

    def mark_date(match: re.Match[str]) -> str:
        month, of_month, alone, week, weekday = match.groups()
        said = (int(month), int(of_month)) if month else None
        same = shown is not None and (
            (said is None or said == (shown.month, shown.day))
            and (alone is None or int(alone) == shown.day)
            and ((week or weekday) is None or "月火水木金土日"[shown.weekday()] == (week or weekday))
        )
        return mark(same)

    def mark_near(match: re.Match[str]) -> str:
        said = str((parsed or {}).get("date") or "")[:10]
        if asks_when and shown is not None and said:
            return mark(said == shown.isoformat())
        # 日付が読めていない「来週よろしくお願いします」は、日を頼んだ文ではない。「来週でお願いします」は頼んでいる
        return mark(False) if _TAKES_IT.match(match.string, match.end()) else confirm_words.WHEN

    def mark_part(match: re.Match[str]) -> str:
        hours = next(span for word, span in _PART_HOURS.items() if word in match.group())
        return mark(begin is not None and hours[0] * 60 <= begin < hours[1] * 60)

    body = _IF_DONE_BY.sub(drop_met_end, body)
    body = _MINUTES_SAID.sub(mark_minutes, body)
    body = re.sub(rf"(?:{_PART_OF_DAY.pattern})の?\s*(?=\d{{1,2}}(?::\d|時))", "", body)
    body = _CLOCK_SAID.sub(mark_clock, body)
    body = _DATE_SAID.sub(mark_date, body)
    return _PART_OF_DAY.sub(mark_part, _NEAR_DATE.sub(mark_near, body))


def read_answer(
    text: str,
    parsed: dict | None = None,
    *,
    kind: str = BOOKING,
    expected: dict | None = None,
    practitioner_names: Iterable[str] = (),
    wants_other: bool = False,
    wants_new_booking: bool = False,
    sent_before_question: bool = False,
    confirming_number: int | None = None,
) -> str:
    """確認への返事を YES / NO / UNCLEAR で読む。どの確認でも、文字の答えを読むのはここ。

    kind は確認の種類、expected はいま確認している内容（日付・開始・施術時間）。
    wants_other は、確認とは別の希望（もっと早い時間・日時の変更）を言っていると、呼び出した側が読んだとき。
    wants_new_booking と sent_before_question は取消の確認だけが使う（_read_cancel_answer）。
    confirming_number は、確認している枠の、候補の中での番号。

    この順番が仕様。入れ替えないこと。

    1. ボタンの答えを先に確定する（判定をいくら厳しくしてもボタンは壊れない）
    2. 取り消したい・行けなくなった・取り消さないで は、この確認への はい／いいえ ではない（正解 CD16・Q05）
    3. 断りの言葉。NO は何も実行しない
    4. AI が否定と読んだ文。文字の全体が承知のときと、迷い・相づちだけのときは、AI に合わせない（正解 Q34・Q36）
    5. 別の希望を述べているなら、承知の言葉があっても YES にしない
    6. はっきりした承知なら YES
    7. それ以外は UNCLEAR
    """
    button = _BUTTON_ANSWERS.get(_squash(text))
    if button:
        return button
    text = confirm_words.without_the_message_to_staff(text)
    # 番号の入った返事（「2番でお願いします」「はい、2番で」）は選び直しで、確認への「はい」ではない（正誤表 A28 の P19・P20・P23・P34）。
    # 確認している枠と同じ番号に「はい」が付いた文（「はい、1番でお願いします」）だけは、「はい、14時で」と同じに読む
    from app.services.offered_slots import numbers_named  # offered_slots がこのファイルを読むので、使うときに読む

    numbers = numbers_named(text)
    names_other_number = bool(numbers) and not (says_hai(text) and numbers == {confirming_number})
    if kind == CANCEL:
        answer = _read_cancel_answer(
            text, parsed, wants_other=wants_other, wants_new_booking=wants_new_booking, sent_before_question=sent_before_question
        )
        # 「2番をキャンセルで」：確認しているのとは別の予約のことがある。取り消さずに同じ確認を出し直す（P23）
        return UNCLEAR if names_other_number and answer == YES else answer

    if numbers and not names_other_number:
        text = _THIS_NUMBER.sub("", unicodedata.normalize("NFKC", text))  # 確認している枠の番号。残りの「はい、お願いします」を読む
    parsed = parsed or {}
    polarity = parsed.get("polarity")
    is_question = parsed.get("intent") == "question" and polarity != "affirmative"
    heard = confirm_words.hear(_mark_values(text, parsed, expected, kind), kind, is_question=is_question)
    if heard.withdraws:
        return UNCLEAR
    if heard.refuses:
        return UNCLEAR if heard.says_yes else NO
    if polarity == "negative" and not heard.only_agrees:
        return UNCLEAR if heard.says_yes or heard.undecided else NO

    wish_fields = MENU_WISH_FIELDS if kind == USUAL else _WISH_FIELDS
    # 「お願いします」だけの文に、AI が いつもの担当・分数や話していた日時を補ってくることがある（2026-12-24 本物の Gemini）。
    # 文の全体が承知の言葉なら、AI が返した値は本人の別の希望ではない（正解 Q36・E4）
    names_wish = names_a_different_wish(parsed, expected, wish_fields) and not agrees_only(text, kind)
    # 施術者の名指し（院長・どの施術者の名前でも）は担当の言い直し。AIが担当を返さなくても、「がいいです」を「はい」と読まない
    # （旅 J20・J21）。施術者の名前は呼び出した側が表から読んで渡す。
    # 指名を取り下げる言い方（「どなたでも大丈夫です」「時田先生でなくても大丈夫です」）の「大丈夫」も、確認への「はい」ではない
    if (
        wants_other
        or names_other_number
        or heard.another
        or names_wish
        or names_director(text)
        or names_practitioner(text, practitioner_names)
        or releases_nomination(text, practitioner_names)
    ):
        return UNCLEAR
    return YES if heard.agrees else UNCLEAR


def agrees_only(text: str | None, kind: str) -> bool:
    """承知の返事だけの文か（「はい」「お願いします」「はい、大丈夫です」）。希望や質問は入っていない。"""
    body = _mark_values(text, None, None, kind)
    heard = confirm_words.hear(body, kind)
    beside = heard.another or heard.refuses or heard.withdraws or confirm_words.WHEN in body
    return heard.only_agrees and not beside


def leaves_it_undecided(text: str | None, kind: str) -> bool:
    """聞き返し・言いよどみ・質問だけで、まだ答えていない文か（正解 Q30・CD72・CD83）。「後日にします」は、見送る話なので含めない。"""
    joined = confirm_words.joined_text(text)
    if confirm_words.LATER.search(joined):
        return False
    if kind == CANCEL:
        return confirm_words.asks_or_supposes(text) or confirm_words.HESITATES.search(joined) is not None
    heard = confirm_words.hear(text, kind)
    return heard.undecided and not heard.agrees


def _read_cancel_answer(
    text: str, parsed: dict | None, *, wants_other: bool, wants_new_booking: bool, sent_before_question: bool
) -> str:
    """取消の確認への答え。取消は元に戻せないので、この確認だけ順番が違う（正解 Q07・CD16・CD72）。

    - YES：「はい、お願いします」のような承知の返事だけの文・「キャンセルしたい」「行けなくなりました」「行くのをやめます」
    - NO：断りの言葉（「いいえ」「やっぱりやめます」）
    - UNCLEAR：打ち消し・残してほしい・別の話（変更・新しい予約・別の日時）・迷い・質問が混ざる文、「大丈夫です」だけの文、
      何をやめるのか決まらない文（「やめておきます」「また今度で」「日を改めます」・正解 Q06・IN07）
    AI の polarity だけでは YES にしない（「やっぱり行けそうです」を affirmative と読むと、予約が消える）。
    sent_before_question は、確認を見る前に送られた2通目の「キャンセルしたいです」。確認への答えとは読まない。
    """
    text = confirm_words.without_the_accepted_fee(text)
    words = confirm_words.answer_words(text)
    joined = confirm_words.joined_text(text)
    if words in _BUTTON_ANSWERS and "?" not in joined:
        return _BUTTON_ANSWERS[words]
    # 断りから始まる文。続きが別の話・取り消したい話なら決めつけない
    says_no = re.match(r"いいえ|いえ|いや|違います|ちがいます", joined) is not None
    if confirm_words.keeps_reservation(text) or confirm_words.HESITATES.search(joined):
        return NO if says_no else UNCLEAR
    hai = says_hai(text)
    later = confirm_words.LATER.search(joined) is not None
    if (
        wants_other
        or (names_a_different_wish(parsed) and not confirm_words.only_agrees_to_cancel(text))
        or ((wants_new_booking or confirm_words.ASKS_TO_BOOK.search(joined)) and not later)
        or (confirm_words.ANOTHER_DAY.search(joined) and not (later and hai))
    ):
        return UNCLEAR
    if confirm_words.asks_or_supposes(text):
        return NO if says_no else UNCLEAR  # 「はい？」「それで合ってますか」「キャンセルできますか？」
    states_cancel = confirm_words.states_cancel(text)
    agrees = confirm_words.only_agrees_to_cancel(text) or (hai and confirm_words.only_says_yes_to_cancelling(text))
    if says_no:
        return UNCLEAR if states_cancel or hai or agrees else NO
    if states_cancel:
        return UNCLEAR if sent_before_question and not hai else YES
    declines = looks_negative(text)
    polarity = (parsed or {}).get("polarity")
    if hai:
        # 「はい、大丈夫です」は、AI が否定と読んでも承知の返事だけの文（CD72）。「はい、結構です」は決まらない
        why = confirm_words.tells_why_to_cancel(text) and _speaks_of_the_shown_one(text) and polarity != "negative"
        return YES if not declines and (agrees or why) else UNCLEAR
    if agrees:
        return YES
    if confirm_words.only_acknowledges(text) or confirm_words.leaves_it_open(text) or (later and not declines):
        return UNCLEAR
    return NO if declines or polarity == "negative" else UNCLEAR


def _speaks_of_the_shown_one(text: str) -> bool:
    """担当の名指し・指名の取り下げ・「〜以外で」が入っていない文か。"""
    return not (names_director(text) or releases_nomination(text, ()) or re.search(r"以外[でがのをに]", normalize_input_text(text)))


# ─── 確認と同じ時刻を言い直しただけの文か（回数を数えるかどうかだけに使う。YES／NO の判定には使わない） ───

# 「12時以降」「12時過ぎ」「12時より早く」は、12時を頼んだ文ではない（「12時より」だけなら「12時から」と同じ）
_AROUND_THAT_TIME = re.compile(
    r"(?:頃|ごろ|くらい|ぐらい)?(?:以降|以後|以前|すぎ|過ぎ|前|後|より[^\d。、]{0,6}?(?:早|遅|前|後))"
)
# 言った値から離れたい文。「40分に変えてください」は、40分にしたい文なので入れない（旅 J28）
_LEAVES_IT = re.compile(
    r"以外|(?:で|じゃ|では)な[いくか]|(?:から|を)(?:ずら|変更|変え|かえ|やめ)|は(?:ちょっと|やめ)|間に(?:合|あ)[わい]"
)


# 時刻のあとに来ると、始まりの希望ではなくなる言葉（「14時まで」「14時以外」「14時じゃなくて15時で」）
_NOT_THE_START = re.compile(r"(?:頃|ごろ|くらい|ぐらい)?(?:まで|以外|(?:で|じゃ|では)な[いく])")


def only_bounds_the_wish(rest: str) -> bool:
    """時刻のすぐあとの言葉（rest）が、範囲・終わり・除く言い方か。その時刻は、頼んだ開始時刻ではない（正解 D8・D10）。"""
    rest = rest.lstrip()
    return bool(_AROUND_THAT_TIME.match(rest) or _NOT_THE_START.match(rest))


def leaves_what_it_names(text: str | None) -> bool:
    """「12時以外で」「40分じゃなくて」「12時からずらしたい」「12時はちょっと」のように、言った値から離れたい文か。"""
    return bool(_LEAVES_IT.search(normalize_input_text(text)))


def _clock_minutes(value: Any) -> int | None:
    match = re.match(r"(\d{1,2}):(\d{2})", str(value or ""))
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def asks_for_time(text: str | None, value: Any) -> bool:
    """文がその時刻を始まりとして言っているか。「15時以降」「15時まで」「15時以外」は違う。12時間のずれは同じとみなす。"""
    target = _clock_minutes(value)
    body = normalize_input_text(text)
    if target is None:
        return False
    for match in _CLOCK_SAID.finditer(body):
        minute = 30 if match.group(3) else int(match.group(2) or match.group(4) or 0)
        same = (int(match.group(1)) * 60 + minute - target) % (12 * 60) == 0
        if same and not only_bounds_the_wish(body[match.end():]):
            return True
    return False


def said_clock_matches(text: str | None, start: Any, end: Any = None) -> bool | None:
    """文に出てくる時刻が、確認している枠の時刻と同じか。時刻を言っていなければ None。

    最初に言った時刻は開始と、そのあとの時刻は開始か終わりと比べる（「12時から12時40分で」）。「〜時まで」は終わりと比べる。
    1つでも違えば False。「午後1時」と 13:00 は同じ（12時間のずれは同じ時刻とみなす。営業時間の中では取り違えない）。
    """
    body = normalize_input_text(text)
    said = list(_CLOCK_SAID.finditer(body))
    if not said:
        return None
    begin, finish = _clock_minutes(start), _clock_minutes(end)
    for index, match in enumerate(said):
        minute = 30 if match.group(3) else int(match.group(2) or match.group(4) or 0)
        value = int(match.group(1)) * 60 + minute
        rest = body[match.end():].lstrip()
        if _AROUND_THAT_TIME.match(rest):
            return False
        if rest.startswith("まで"):
            targets = [finish]
        else:
            targets = [begin] if index == 0 else [begin, finish]
        if not any(target is not None and (value - target) % (12 * 60) == 0 for target in targets):
            return False
    return True


def expected_slot(date_value: Any, start_value: Any, minutes: Any = None) -> dict | None:
    """`read_answer` に渡す「いま確認している枠」を組み立てる。minutes は確認している施術時間（分）。"""
    if not date_value or not start_value:
        return None
    slot = {"date": str(date_value)[:10], "start": str(start_value)[:5]}
    if minutes:
        slot["duration_minutes"] = minutes
    return slot
