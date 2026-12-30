"""返信しなくてよい文と、前の日のリマインド（line_reminder.py）への返事の見分け。プログラムだけで決め、AI も DB も使わない（正解 N3・N4）。

- only_chimes_in：こちらが何もたずねていないときの「了解」「う〜ん…」「ありがとうございます」か。返信しない（A37・A43）
- only_acknowledges：リマインドのあとの、「はい」「明日10時に伺います」のように、用件の無い返事か。返信しない
- read_opt_out：「リマインドは要りません」か。スタッフに知らせる（外すのはスタッフ）

用件の無い返事は、知っている言葉だけでできている文に限る。知らない言葉が1つでもあれば、いつもどおり読む
（用件を黙って見落とす方を避ける。Claude Code が決めたこと）。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime, timedelta

from app.services.line_entry import without_courtesies

_LONGEST = 100
_WEEKDAYS = "月火水木金土日"

_THANKS = r"ありがと|有難|有り難|助か|感謝|嬉し|うれし|どうも|了解|承知|わかり|分かり|かしこまり"
_TIME = re.compile(r"(午前|午後|朝|夕方|夜)?の?(\d{1,2})(?::(\d{2})|時(?:(\d{1,2})分|(半))?)")
_DATE = re.compile(r"(?P<word>明日|あした|あす|今日|きょう|本日)(?:の?ご?予約(?:の件)?(?=(?:も|は)?(?:どうぞ|何卒)?(?:よろしく|宜しく)))?|(?P<month>\d{1,2})(?:/|月)(?P<day>\d{1,2})日?|(?P<only_day>\d{1,2})日")
_WEEKDAY = re.compile(r"([月火水木金土日])曜日?")

# 長音・句読点・絵文字を除いた文で比べるので、カタカナの言葉も長音なしで書く
_WORDS = tuple(re.compile(pattern) for pattern in (
    r"は+い+", r"はぁい", r"あ+(?!す|さ|し)", r"え(?:っ?と)", r"う+", r"へ[ぇえ]*", r"ほ(?:う|ほう)", r"そう(?:なん(?:だ|です)|(?:です)?か)?(?:ね|よ)*", r"そっか", r"ほんと(?:う)?(?:に)?", r"笑|w+",
    r"(?:良|よ)かった(?:です)?", r"安心(?:しました|です)?", r"失礼(?:しました|(?:いた)?します|(?:いた|致)しました)?", r"(?:すみ|すい)ません(?:でした)?", r"ごめん(?:なさい)?", r"申し訳(?:ありません|ございません|ない)(?:でした|です)?",
     r"うん", r"ええ", r"りょ(?:う?かい)?", r"了解", r"承知", r"かしこまり", r"(?:分|わ)か(?:り|った)", r"ok", r"[オお](?:ッ|っ)?[ケけ]",
    r"[ラら][ジじ][ャゃ]", r"大丈夫", r"だいじょうぶ", r"問題(?:ない|ありません|なし)", r"もちろん", r"そうで(?:す|した)", r"なるほど",
    r"(?:ご?予約(?:の|は|も)?)?確認(?:いた|致|でき|出来)?(?:しま|まし)し?た", r"変更(?:は|も)?(?:ありません|ないです|なし|無し|無いです)",
    r"(?:うっかり|すっかり)?忘れて(?:い)?(?:ました|た|ません|ない(?:です)?)", r"忘れるところ(?:で(?:す|した)|だった)", r"忘れずに", r"覚えて(?:い)?(?:ます|る)", r"思い出しました",
    # 語尾・つなぎ
    r"(?:いた|致)?しま(?:す|した)", r"(?:いた|致)しました", r"ました", r"ます", r"で(?:す|した)", r"だった?", r"なん", r"ん", r"した", r"っす", r"っ", r"よ", r"ね", r"な", r"わ",
    r"では", r"それで(?:は)?", r"じゃあ?", r"また", r"に", r"は", r"の", r"で", r"を", r"も", r"と", r"が", r"から", r"ごろ", r"ころ", r"頃", r"くらい", r"ぐらい", r"ちょうど",
    # お礼・挨拶
    r"(?:本日|今日|先日|昨日|先ほど|さきほど)は(?=ありがと|どうも|お?世話)",
    rf"(?:リマインダ?ド?|前日|ご?予約|ご?連絡|お?知らせ|ご?案内|ご?確認|ご?丁寧|メッセジ|通知|line|ライン|お?返信)(?:の|に|を|は|も)?(?=(?:の|に|を|は|も)?(?:リマインド|ご?連絡|お?知らせ|ご?案内|ご?確認|メッセジ|通知|件|いただき|頂き|くださ|下さ|本当に|ご?丁寧に)*(?:{_THANKS}))",
    r"(?:いただき|頂き|くださり|くださって|下さって|件|ご?丁寧に|わざわざ|いつも(?!の|と同じ|通|どお)|本当に|誠に|どうも)",
    r"ありがと(?:う)?(?:ござい(?:ます|ました))?", r"(?:有難|有り難)(?:う)?(?:ござい(?:ます|ました))?", r"あざ(?:っ)?す", r"サンキュ", r"thanks?(?:you)?", r"助か(?:ります|りました|る)", r"感謝", r"(?:嬉|うれ)しい",
    r"お?世話に(?:なって(?:い|お)?ります|なって(?:い)?ます|なります)", r"お疲れ(?:様|さま)", r"おつかれさま", r"こんにちは", r"こんばんは", r"おはよう(?:ございます)?", r"おやすみなさい", r"良いお年を(?:お迎え(?:ください|下さい))?",
    r"(?:あけまして|明けまして)おめでとうございます",
    r"(?:どうぞ|何卒)?(?:よろしく|宜しく|よろ)(?:どうぞ)?", r"(?:お願い|おねがい|お願)(?:(?:いた|致)?します|申し上げます)?", r"お伝え(?:ください|下さい)",
    r"(?:時田|上田)?(?:院長)?(?:先生|スタッフ)(?:の)?(?:方|皆さま|皆様|みなさん|皆さん)?(?=(?:方)?に?も?(?:どうぞ)?(?:よろしく|宜しく))", r"(?:皆|みな)(?:さま|様|さん)(?=に?も?(?:どうぞ)?(?:よろしく|宜しく))",
    r"楽しみ(?:にして(?:い|お)?(?:ます|ります|る))?", r"お?(?:返信|返事)(?:は|も)?(?:不要|(?:要|い)りません|結構)",
))
# 来院の返事。予約がある人だけ
_VISITS = tuple(re.compile(pattern) for pattern in (
    r"時間に(?=伺|うかが|お伺|行|参)",
    r"(?:お?(?:伺|うかが)い(?:さ)|(?:伺|うかが)わ|行か|参ら?)せて(?:いただき|頂き)ます",
    r"お?(?:伺|うかが)い(?:(?:いた|致)?します|ます)", r"(?:伺|うかが)(?:います|えます|う)", r"(?:行|い)(?:きます|く|けます|ける)", r"(?:参|まい)ります", r"来ます", r"お邪魔します", r"おじゃまします",
    r"(?:ご?予約|予定|時間)(?:の)?(?:通|どお|とお)り", r"必ず", r"ちゃんと", r"間違いなく", r"(?:気|き)をつけて", r"当日",
))


def _joined(text: str | None) -> str:
    """NFKC にして、空白・絵文字・句読点・長音を除く。「?」と時刻・日付の記号は残す。"""
    normalized = unicodedata.normalize("NFKC", text or "").lower()
    normalized = re.sub(r"(?<=\d)\s+(?=\d)", "の", normalized)  # 「1/7 10時」を「1/710時」とつなげない
    normalized = re.sub(r"m\(_+\s*_+\)m|\(笑\)|\(([月火水木金土日])\)", lambda m: f"{m[1]}曜" if m[1] else "", normalized)
    normalized = re.sub(r"(\d(?:時半?|分)?)\s*[~〜-]\s*\d{1,2}(?::\d{2}|時(?:\d{1,2}分|半)?)", r"\1", normalized)  # 「10:00〜11:00」は始まりだけ見る
    return re.sub(r"[^\w:/?]|[_ー]", "", normalized)


def only_acknowledges(text: str | None, today: date, slots: Sequence[tuple[datetime, str]]) -> bool:
    """用件の無い返事か。slots はリマインドした日の、いまの予約の（開始・担当の名前）。

    日にち・時刻・担当の名前は、その予約と同じときだけ認める。「11時に伺います」（予約は10時）は、いつもどおり読む。
    """
    joined = _joined(text)
    if not slots or len(joined) > _LONGEST or "?" in joined:
        return False
    if not joined:
        return bool((text or "").strip())  # 絵文字だけ
    names = re.compile("|".join(re.escape(_joined(name)) + r"(?:院長)?(?:先生|さん)?" for _start, name in slots))
    return _is_made_of(joined, (*_WORDS, *_VISITS, names), lambda at: (
        match if (match := _TIME.match(joined, at)) and _is_a_start(match, slots) else None,
        match if (match := _DATE.match(joined, at) or _WEEKDAY.match(joined, at))
        and _is_the_day(match, today, slots[0][0].date()) else None,
    ))


def only_chimes_in(text: str | None, *, booked: bool) -> bool:
    """こちらが何もたずねていないときの、お礼・了解・相づち・あいさつだけの文か（A03・A37・A43・A88）。

    日にち・時刻・担当の名前が入っていれば、希望かもしれないので含めない。「伺います」は、予約がある人（booked）だけ。
    """
    joined = _joined(text)
    if len(joined) > _LONGEST or "?" in joined:
        return False
    if not joined:
        return bool((text or "").strip())
    return _is_made_of(joined, (*_WORDS, *_VISITS) if booked else _WORDS)


def speaks_of_coming(text: str | None) -> bool:
    """「伺います」「行きます」など、来るという言葉のある短い文か。予約を調べる前に、文だけで分かる分をより分ける。"""
    joined = _joined(text)
    return len(joined) <= _LONGEST and "?" not in joined and any(visit.search(joined) for visit in _VISITS)


def only_says_will_come(text: str | None, today: date, slots: Sequence[tuple[datetime, str]]) -> bool:
    """「明日お伺いします」「17日10時に伺います」のように、いまの予約のとおりに来るという連絡だけの文か。slots は1日分。

    「明日10時でお願いします」は、来るという言葉が無いので含めない（予約の希望かもしれない）。
    """
    return speaks_of_coming(text) and only_acknowledges(text, today, slots)


def _is_made_of(joined: str, words: Sequence[re.Pattern], also: Callable[[int], Iterable[re.Match | None]] = lambda at: ()) -> bool:
    """文の頭から、知っている言葉をつないで終わりまで届くか。"""
    reached = [False] * (len(joined) + 1)
    reached[0] = True
    for at in range(len(joined)):
        if reached[at]:
            for match in (*(word.match(joined, at) for word in words), *also(at)):
                if match and match.end() > at:
                    reached[match.end()] = True
    return reached[-1]


def _is_a_start(match: re.Match, slots: Sequence[tuple[datetime, str]]) -> bool:
    part, hour = match[1], int(match[2])
    minute = int(match[3] or match[4] or 0) if not match[5] else 30
    hours = {hour + 12} if part in ("午後", "夕方", "夜") and hour < 12 else {hour} if part else {hour, hour + 12}
    return any(start.hour in hours and start.minute == minute for start, _name in slots)


def _is_the_day(match: re.Match, today: date, day: date) -> bool:
    if match.re is _WEEKDAY:
        return _WEEKDAYS[day.weekday()] == match[1]
    if match["word"]:
        return day == today + timedelta(days=match["word"] in ("明日", "あした", "あす"))
    if match["month"]:
        return (day.month, day.day) == (int(match["month"]), int(match["day"]))
    return day.day == int(match["only_day"])


_REMINDER = r"リマインダ?[ーァ]?ド?"
_BY_THE_DAY = r"(?:前日|前の日|(?:1|一)日前)の?(?:お?知らせ|ご?連絡|通知|メッセージ|line|ライン)"
_THIS_ONE = r"(?:(?:この|こういう|こういった|自動の?|\d{1,2}時の|夕方の|毎回の)?(?:お?知らせ|ご?連絡|通知|メッセージ))"
_BETWEEN = (
    r"(?:の?(?:お?知らせ|ご?連絡|通知|メッセージ|line|ライン|送信|設定|機能))?"
    r"(?:とか|だけ|自体|は|を|も|が|って|なら|、|,|\s)*(?:(?:もう|今後|これから|次から|次回から|特に|全部|すべて|正直|ちょっと)(?:は|も|\s)*)*"
)
_STOP = (
    r"(?:(?:要|い)(?:りません|らない|らん)|不要|必要(?:は|が)?(?:ない|ありません|なし|無い)"
    r"|(?:結構|けっこう)(?=です|だ|なの|で|[。!、\s]|$)|(?<=[はもう])(?:大丈夫|いい)です(?!よ?ね)"
    r"|(?:送|おく)ら(?:ない|なく)|(?:し|来|こ)?なく(?:て)?(?:も)?(?:いい|良い|よい|大丈夫|結構|ok)"
    r"|(?:止|や|辞|と)め(?!ました|ます)|停止|解除|オフ|外して|切って|うざ|うるさ|しつこ|迷惑|邪魔)"
)
_TAIL = r"[ぁ-ん頂]*(?:大丈夫|結構|願い|ok)?(?:です|し?ます)?か?"
_NAMED = re.compile(
    rf"(?:{_REMINDER}|{_BY_THE_DAY})(?:{_BETWEEN}{_STOP}|(?:を|は)?(?:取り?消|キャンセル)){_TAIL}|{_REMINDER}(?:は|も)?(?:なし|無し)で{_TAIL}",
    re.IGNORECASE,
)
_POINTED = re.compile(rf"{_THIS_ONE}{_BETWEEN}{_STOP}{_TAIL}", re.IGNORECASE)
_ASKS_US_TO = re.compile(r"もらえ|もらい|いただけ|頂け|くれ|くださ|でき|られ")
# 残りの文にまだ用件があるか。「忘れないので」「手帳に書いています」のような訳だけなら、無い
_ANOTHER_REQUEST = re.compile(
    r"[?]|(?:行|い|伺|うかが|来ら)[けえれ](?:な|ま?せん)|キャンセル|取り?消|変更|変え|ずら|遅れ|遅く|遅刻|早く|間に合"
    r"|\d(?:時|:\d|/|月|日|分)|たい(?!へん)|予約(?:し|を(?:し|取|お願い|入)|お願い|取|入れ)|ください|下さい|もらえ|いただけ|頂け|教えて"
    r"|来週|再来週|来月|痛|休"
)


# 「質問してもいいですか？」とだけ言っている文。中身はこのあと届く
_LEADS_TO_A_QUESTION = re.compile(
    r"(?:すみません|すいません|あの|ちょっと|少し|(?:1|一|ひと)つ|(?:1|一)点|いくつか|予約のことで|予約について|別件で|ところで|こんにちは|こんばんは|おはようございます|お世話になっております|お世話になります|[、。,.!\s])*"
    r"(?:ご?質問|お?(?:聞|き|尋|たず)[きいね]*(?=たい|し(?:たい|ても)|ても)"
    r"|お?(?:伺い|うかがい)(?=し?たい(?:こと|事)))"  # 「伺いたいです」は、来院の希望かもしれない
    r"(?:が|を|も|は|は|こと|事|し|し?たい|ても|で|の|ん|ある|あり|ござい|いい|良い|よい|よろしい|宜しい|大丈夫|可能|ます|です|でしょう|か|けど|が|よ|ね|[、。,.!?…\s])*"
)


def only_leads_to_a_question(text: str | None) -> bool:
    """「質問してもいいですか？」「聞きたいことがあります」のように、中身の無い前置きか。"""
    said = unicodedata.normalize("NFKC", text or "").strip()
    return len(said) <= _LONGEST and bool(_LEADS_TO_A_QUESTION.fullmatch(said))


def read_opt_out(text: str | None, *, just_reminded: bool) -> str | None:
    """リマインドは要らない、という文なら、ほかの用件が残っている部分（無ければ空の文字）。違えば None。

    「このお知らせ」「連絡」のような言い方は、リマインドを送ったあとだけ、リマインドのことと読む。
    「キャンセル」は、リマインドと言っているときだけ（「この連絡、キャンセルで」は予約の取り消しかもしれない）。
    """
    said = unicodedata.normalize("NFKC", text or "")
    match = _NAMED.search(said) or (just_reminded and _POINTED.search(said))
    if not match:
        return None
    asks = match[0].endswith("か") or said[match.end():].lstrip().startswith("?")
    if asks and not _ASKS_US_TO.search(match[0]):
        return None  # 「リマインドは要りませんか？」は、止めてほしいという話ではない
    rest = f"{said[: match.start()]} {said[match.end():].lstrip(' ?。、!')}".strip()
    return rest if _ANOTHER_REQUEST.search(without_courtesies(rest)) else ""
