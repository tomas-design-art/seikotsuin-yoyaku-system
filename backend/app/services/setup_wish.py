"""本人確認（氏名・電話番号・読み仮名・生年月日）の途中で言われた予約の希望を、文から取り出す。AI には任せない。

正解は Q32・IN37：希望は覚えて本人確認の質問を続け、確認が済んでから、覚えた希望で確認を出す。
以前は「いつもの」と取消・変更しか覚えず、「明日の10時に予約したいです」は捨てていた。しかも希望の文を氏名と取り違えていた
（「明日 午前中」が氏名、プロフィールの名前が打たれた氏名の代わりになる）。

ここが返すのは「何を言われたか（種類）」と「覚える文」だけで、日付や時刻の値は決めない。値は、本人確認が済んだあとに
覚えた文をいつもの受け付けへ流して読む（読み方を2つ作らない）。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from app.services.confirmation import nomination_at, releases_nomination
from app.services.line_facts import PRICE_CATEGORY, RESERVATION_STATUS_CATEGORY, classify_question
from app.services.line_identity_match import EVERYDAY_WORDS
from app.services.party_request import PARTY as _SAYS_PARTY, read_party_request
from app.services.spoken_minutes import asked_lengths, without_lengths

DATE, TIME, MINUTES, SHORTER = "date", "time", "minutes", "shorter"
PRACTITIONER, MENU, USUAL, BOOKING, ANYONE = "practitioner", "menu", "usual", "booking", "anyone"
EXCEPT = "except"  # 「水曜以外で」。避けたい日の条件（正解 Q10）
PARTY = "party"  # 「2人で」「家族と一緒に」。予約の枠には入れず、あとの確認と確定に1名分と入れる（正解 A50）

#: 前に来たことがある人の言い方（「いつもの」「前回と同じ先生」「前回と同じ施術時間」・Q42）
ASKS_PREVIOUS_VISIT = re.compile(r"いつもの|いつも通り|いつもどおり|前回と同じ|前と同じ|同じ先生|同じ施術|いつもと同じ")
_PREVIOUS_VISIT_PHRASE = re.compile(
    r"(?:いつも|前回?|この前|こないだ)?(?:と|の)?(?:" + ASKS_PREVIOUS_VISIT.pattern + r")"
    r"(?:の|内容|先生|施術時間|時間|メニュー|感じ|施術)*(?:でお願いします|で|に|を|が)?"
)

# ─── 日付・時刻の言葉。読み取り（種類）と、言い直しで古い言葉を取り除くときの両方で、この並びだけを使う ───

_DAY = (
    r"明々後日|明後日|しあさって|あさって|明日|あした|今日|本日"
    r"|(?<![ぁ-ん])(?:あす|きょう)(?=[はのにでも、。\s\d]|$)"
    r"|(?:再来週|来週|今週|次|今度)の?(?:[月火水木金土日](?:曜日?)?(?![ぁ-ん一-龥曜]))|(?:再来週|来週|今週)末?|週末"
    r"|[月火水木金土日]曜日?|平日|土日|祝日"
    r"|(?:\d{1,2}|再来|来|今)\s*月(?:\s*\d{1,2}\s*日|の?(?:上旬|中旬|下旬|初め|末|中))?|月末|月初|年末|年始|年明け"
    r"|(?<!\d)\d{1,2}/\d{1,2}(?![\d/])|(?<!\d)\d{1,2}\s*日(?![間前後目本])"
)
_DATE = re.compile(r"(?:" + _DAY + r")(?!日?以外)(?:\([月火水木金土日]\))?(?:の|に|は|で|から|までに|までの|を|が)?")
_EXCEPT = re.compile(r"(?:" + _DAY + r")以外")
_PERIOD = r"(?:(?<![一-龥])|(?<=[日曜後週末]))(?:朝|お?昼|夕方|夜(?!分)|晩)(?:一番?|イチ|いち|前|過ぎ|すぎ)?(?![一-龥])"
_TIME = re.compile(
    r"(?:(?:午前|午後|" + _PERIOD + r")の?\s*)?(?<!\d)\d{1,2}\s*(?:時(?!間)\s*(?:半|\d{1,2}\s*分)?|:\d{2})"
    r"(?:\s*(?:頃|ごろ|くらい|ぐらい|過ぎ|すぎ|前))?(?:\s*(?:以降|以後|以前))?(?:の|に|は|で|から|まで(?:に)?|を|が)?"
    r"|(?:午前中?|午後一?|正午|今夜|今晩|" + _PERIOD + r")(?:の|に|は|で|を|が)?"
)
# 「今から行けますか」「これからお願いします」。「これからよろしくお願いします」は挨拶なので含めない
_RIGHT_AWAY = re.compile(
    r"(?:今|いま|これ|このあと|この後)(?:から|すぐに?)?\s*(?:でも)?(?=行|い[きけ]|伺|うかが|予約|お願い|取|と[れり]|空|施術|受け|診|見て|みて)"
    r"|(?:今|いま)すぐ(?:に)?"
)
_BOOKING = re.compile(
    r"予約(?:を|も|が|は|の)?\s*(?:し|取|と[りっれ]|入れ|お願い|おねがい|希望|でき|よろしく|/\s*変更)"
    r"|^\s*ご?予約(?:で|です|お願い)?[。!]?\s*$|(?:行|い)きたい|伺いたい|うかがいたい|通いたい|受けたい|(?:診|見|み)てもらいたい"
    r"|(?:取|と)りたい|施術(?:を)?(?:希望|お願い)"
)
_SHORTER = re.compile(r"短く(?:て|なって)も|短め(?:で|に)|短縮")
_MENU_KIND = re.compile(r"(?:保険|自費)(?:診療)?(?:で(?!受けられ|きま|き)|を(?:希望|お願い)|希望)|(?:メニュー|内容)は?相談")
_DIRECTOR = re.compile(r"院長(?:先生)?")
_PERSON_TAIL = r"(?:先生|さん|様)?(?:で(?:お願いします)?|に(?:お願いします)?|が(?:いい|良い|よい)(?:です)?|を(?:希望|指名)|希望|の)?"

# ─── 打たれた氏名 ───

# 漢字の並びでも氏名ではないもの（予約の話・体の話）
_NOT_NAME = re.compile(
    r"予約|希望|先生|院長|施術|診療|保険|自費|時間|午前|午後|電話|番号|初診|初回|新規|登録|変更|取消|曜|平日|祝日|土日|週|以降|以外"
    r"|以内|最短|家族|人数|友人|夫婦|親子|名前|氏名|生年|月日|症|痛|腰|肩|治療|整体|矯正|骨盤|相談|料金|担当|女性|男性|至急|本人|確認"
    r"|事故|捻挫|骨折|打撲|膝|肘|外科|会社"
    rf"|{EVERYDAY_WORDS}"
)
_DAY_WORDS_ONLY = re.compile(r"(?:明後日|明日|今日|本日|今夜|今晩|夕方|正午|来月|今月|月末|月初|年末|年始|朝|昼|夜|晩|今|後|前|頃|中|一番)+")
_KANJI = r"[一-龥々ヶ]"
_NAME_LABEL = re.compile(r"(?:お?名前|氏名)\s*(?:は|が|:)?\s*(" + _KANJI + r"{1,8}(?:\s+" + _KANJI + r"{1,8})?)(?:です|と申します|といいます|と言います)?")
_NAME_PAIR = re.compile(
    r"(?:(?<=[\s、。,:])|^)(" + _KANJI + r"{1,6})[ \t]+(" + _KANJI + r"{1,6})(?:です|と申します|といいます|と言います)?(?=[\s、。,!]|$)"
)
_NAME_WITH_COPULA = re.compile(r"(?:(?<=[\s、。,:])|^)(" + _KANJI + r"{2,16})(?:です|と申します|といいます|と言います)(?=[\s、。,!]|$)")
# 「見本次郎(みほんじろう)」の読み仮名
_READING_AFTER_NAME = re.compile(r"(?<=" + _KANJI + r")\s*\([ぁ-んァ-ヶー\s]+\)")
# 「私は見本次郎です」「見本次郎ですが、明日の10時に」「明日予約したい見本次郎です」。文の中で名乗った氏名。
# 「学生ですが」「原因は…です」を拾わないよう、4文字以上か、姓と名が分かれているものだけ
_NAME_IN_SENTENCE = re.compile(
    r"(?:^|(?<=[\s、。,:!てすたるいん])|(?<=んにちは)|(?<=んばんは))(?:(?:私|僕|俺|わたし|わたくし|ぼく)は\s*)?"
    r"(" + _KANJI + r"{1,6}[ \t]+" + _KANJI + r"{1,6}|" + _KANJI + r"{4,16})\s*"
    r"(?:(?:という(?:者|もの))?です|でございます|と申します|といいます|と言います)(?!か|よ|ね)(?:が|けれども?|けど|ので|から)?[、,。]?"
)
_NAME_ALONE = re.compile(r"(?:(?<=[\s、。,:])|^)(" + _KANJI + r"{3,16})(?=[\s、。,!]|$)")

# ─── 質問 ───

_ASKS = re.compile(r"[??]|(?:です|ます|でしょう|ません)か|教えて|知りたい|いくら|何円|かな(?:あ|ぁ)?\s*$")
_SENTENCE = re.compile(r"[^。!?\n]*[。!?\n]*")
_CLAUSE = re.compile(r".+?(?:[、,]|(?:です|ます)が[、,]?|けれども?[、,]?|けど[、,]?|ので[、,]?|$)")


_CHANGE_VERB = re.compile(r"(?:変更|変え|替え)(?:お願い|[ぁ-ん])*")


# ─── 日付や時刻が入っていても、来たい日時の話ではない部分 ───

# 連絡や入力をする時（「夜に送ります」「電話は夜なら出られます」）
_WHEN_TO_WRITE = re.compile(
    r"(?:連絡|電話|入力|記入|返信|返事|送信)(?:を|は|も)?(?:し(?:ます|たい|て)|いたします|致します|する|させて)|送(?:ります|りたい|る)"
    r"|(?:電話|連絡).{0,10}出ら?れ"
)
# すでに起きたこと（「今日腰を痛めました」）。前に言った希望や、決まった予定を言う文（「さっき10時と言いました」「休みが明日になりました」）は除く。
# 日にちと時刻がそろっている文（「明日の10時がいいと思いました」）は、来たい日時のことが多いので、起きたこととは見ない
_HAPPENED = re.compile(r"(?:まし|でし)た(?:が|けれども?|けど|ので|から|ね|よ)?[\s、,。!]*$")
_TELLS_THE_PLAN = re.compile(r"言[いわ]|伝え|送り|お願い|希望|決|なり|にし|空[いき]|予約")


def _nfkc(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _tidy(text: str) -> str:
    """氏名や質問を除いたあとに残る、行頭の句読点と空の行を取り除く。"""
    lines = [line.strip(" \u3000\t").lstrip("。、,. ") for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


@dataclass(frozen=True)
class SetupMessage:
    """本人確認の途中の1通から読んだもの。"""

    kinds: frozenset[str]  # 言われた希望の種類。空なら希望は無い
    wish: str  # 覚える文（氏名と質問を除いた残り）
    name: str | None  # この文に打たれた氏名（希望か質問が入っている文だけ。プロフィールの名前では補わない）
    question: str  # 質問の部分（料金・空き・営業時間など）。無ければ空
    question_category: str | None
    said: str  # 氏名だけを除いた全文（取消・変更の希望は、質問の形でもこの文のまま覚える）
    aside: bool = False  # 連絡や入力をする時・すでに起きたことの話があった（希望でも氏名でもない）


def _is_name(part: str) -> bool:
    return not _NOT_NAME.search(part) and not _DAY_WORDS_ONLY.fullmatch(part)


def _take_name(text: str) -> tuple[str | None, str]:
    """打たれた氏名と、それを除いた残り。「小林 明日香」の「明日」を日付と読まないよう、希望より先に取り出す。"""
    bare = _READING_AFTER_NAME.sub(" ", text)
    for pattern in (_NAME_LABEL, _NAME_PAIR, _NAME_WITH_COPULA, _NAME_IN_SENTENCE, _NAME_ALONE):
        for match in pattern.finditer(bare):
            parts = [part for group in match.groups() if group for part in group.split()]
            if parts and all(_is_name(part) for part in parts):
                return " ".join(parts), bare[:match.start()] + "\n" + bare[match.end():]
    return None, text


def _names_a_person(text: str, practitioners: Iterable[str]) -> bool:
    if _DIRECTOR.search(text) or nomination_at(text, practitioners) is not None:
        return True
    parts = [re.escape(part) for name in practitioners for part in _nfkc(name).split()]
    return bool(parts and re.search(r"(?:" + "|".join(parts) + r")\s*(?:先生|さん)", text))


def wish_kinds(text: str | None, *, practitioners: Iterable[str] = (), menus: Iterable[str] = ()) -> frozenset[str]:
    """この文で言われた、予約の希望の種類。"""
    body = _nfkc(text)
    practitioners = list(practitioners)
    kinds = set()
    if _DATE.search(body):
        kinds.add(DATE)
    if _EXCEPT.search(body):
        kinds.add(EXCEPT)
    if _TIME.search(body):
        kinds.add(TIME)
    if _RIGHT_AWAY.search(body):
        kinds |= {DATE, TIME}
    if asked_lengths(body):
        kinds.add(MINUTES)
    if _SHORTER.search(body):
        kinds.add(SHORTER)
    if ASKS_PREVIOUS_VISIT.search(body):
        kinds.add(USUAL)
    if _BOOKING.search(body):
        kinds.add(BOOKING)
    if _MENU_KIND.search(body) or any(_nfkc(name) in body for name in menus if name):
        kinds.add(MENU)
    if read_party_request(body) == _SAYS_PARTY:
        kinds.add(PARTY)
    if releases_nomination(body, practitioners):
        kinds.add(ANYONE)
    elif _names_a_person(body, practitioners):
        kinds.add(PRACTITIONER)
    return frozenset(kinds)


def _take_question(text: str, kinds_of) -> tuple[str, str | None, str]:
    """質問の部分・その種類・質問を除いた残り（正解 A35・A63・Q32）。

    空きを聞いているだけの文の日時は、覚える希望にしない（A35）。「予約したい」とはっきり言った文は、日時ごと覚える。
    「60分でもいいですか？」「明日予約してもいいですか？」のような、質問の形をした希望は質問にしない（A59）。
    """
    asked, category, rest = "", None, ""
    for sentence in _SENTENCE.findall(text):
        if not _ASKS.search(sentence):
            rest += sentence
            continue
        for clause in _CLAUSE.findall(sentence):
            found, kinds = classify_question(clause), kinds_of(clause)
            wishes = (found == "menu_info" and MINUTES in kinds) or (
                found == RESERVATION_STATUS_CATEGORY and kinds & {DATE, TIME}
            )
            if not found or wishes:
                rest += clause
                continue
            # 料金は決まった案内文だけを返すので、ほかの質問と一緒でも料金を先に答える（B6）
            if category is None or found == PRICE_CATEGORY:
                category = found
            asked += clause
    if category == "availability":
        # 「明日は空いてますか？10時に行きたいです」。質問の側にある日付も希望の一部
        wants = BOOKING in kinds_of(rest) or bool(kinds_of(rest) - {DATE, BOOKING})
        return text, category, text if wants else ""
    return asked, category, rest


def _take_asides(text: str, kinds_of) -> tuple[bool, str]:
    """連絡や入力をする時・すでに起きたことの話があったかと、それを除いた残り。日付・時刻のほかの希望がある部分は除かない。"""
    found, rest = False, ""
    for sentence in _SENTENCE.findall(text):
        kept, when = "", ""
        clauses = _CLAUSE.findall(sentence)
        for clause in clauses:
            kinds = kinds_of(clause)
            if len(kinds) == 1 and kinds <= {DATE, TIME} and re.search(r"[、,]\s*$", clause) and not when:
                when = clause  # 「今日、腰を痛めました」の「今日、」。何の日かは、次の部分で決まる
                continue
            aside = kinds <= {DATE, TIME} and (
                _WHEN_TO_WRITE.search(clause)
                or (kinds != {DATE, TIME} and _HAPPENED.search(clause) and not _TELLS_THE_PLAN.search(clause))
            )
            found = found or bool(aside)
            kept, when = kept if aside else kept + when + clause, ""
        kept += when
        rest += sentence if kept == "".join(clauses) else kept + "\n"
    return found, rest


def read_setup_message(
    text: str | None, *, practitioners: Iterable[str] = (), menus: Iterable[str] = ()
) -> SetupMessage:
    """本人確認の途中の1通。電話番号と生年月日は、呼び出した側で先に取り除いておく。"""
    practitioners, menus = list(practitioners), list(menus)

    def kinds_of(part: str) -> frozenset[str]:
        return wish_kinds(part, practitioners=practitioners, menus=menus)

    body = _nfkc(text)
    name, body = _take_name(body)
    question, category, wish = _take_question(body, kinds_of)
    aside, wish = _take_asides(wish, kinds_of)
    wish = _tidy(wish)
    return SetupMessage(kinds_of(wish), wish, name, question.strip(), category, _tidy(body), aside)


def merge_wishes(
    remembered: str | None, said: str, *, practitioners: Iterable[str] = (), menus: Iterable[str] = ()
) -> str:
    """前に覚えた希望に、あとから言われた希望を足す。同じ種類は、あとのものだけを残す（正解 A66・A87）。"""
    practitioners, menus = list(practitioners), list(menus)
    kinds = wish_kinds(said, practitioners=practitioners, menus=menus)
    lines = []
    for line in (remembered or "").split("\n"):
        if DATE in kinds:
            line = _DATE.sub("", line)
        if TIME in kinds:
            line = _TIME.sub("", line)
        if kinds >= {DATE, TIME}:
            line = _RIGHT_AWAY.sub("", line)
        if MINUTES in kinds:
            line = without_lengths(line, longer_than=0)
        if kinds & {PRACTITIONER, ANYONE}:
            people = [re.escape(part) for person in practitioners for part in _nfkc(person).split()]
            line = re.sub(r"(?:" + "|".join([*people, "院長"]) + r")\s*" + _PERSON_TAIL, "", line)
        if MENU in kinds:
            named = [re.escape(_nfkc(menu)) for menu in sorted(menus, key=len, reverse=True) if menu]
            line = re.sub(r"(?:" + "|".join([*named, r"(?:保険|自費)(?:診療)?"]) + r")(?:で|を|の|に)?", "", line)
        # 残った言葉に希望が無くなった行は、もう覚えておかない
        if wish_kinds(line, practitioners=practitioners, menus=menus):
            lines.append(line.strip())
    if said and said not in lines and kinds != {ANYONE}:
        lines.append(said)
    return "\n".join(lines)


def without_previous_visit(text: str | None) -> str:
    """「いつもの」「前回と同じ先生」を除いた残り。新しく登録した人には、その内容が無い（正解 Q33）。"""
    return _tidy(_PREVIOUS_VISIT_PHRASE.sub("", _nfkc(text)))


def as_restatement(text: str) -> str:
    """「やっぱり15時に変更したいです」→「やっぱり15時に」。まだ取っていない希望の言い直しを、今ある予約の変更として覚えない。"""
    return _tidy(_CHANGE_VERB.sub("", _nfkc(text)))


def looks_like_birth_date(text: str) -> bool:
    """「3月15日」「3/15」だけの文。読み仮名・生年月日を聞いているときは、年を書き忘れた生年月日として聞き直す。"""
    return bool(re.search(r"\d{1,2}\s*(?:月|/)\s*\d{1,2}|年\s*\d{1,2}\s*月", _nfkc(text)))


def asks_something(text: str | None) -> bool:
    """質問の文か（「え？」のように、記号だけのものは含めない）。"""
    return bool(re.search(r"(?:です|ます|でしょう|ません)か|教えて|知りたい", _nfkc(text)))
