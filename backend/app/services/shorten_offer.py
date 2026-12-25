"""取れなかったあとの短縮（正解 D17）と、このあとすぐの短い施術（正解 D16）の、文の骨格とことばの決めごと。

オーナーの判断（2026-12-19）：
- D16：今日このあとすぐの予約で、言われた施術時間が最早の開始から次の予約までに収まらないときは、その開始
  時刻を伝えて、収まる施術時間を案内して聞く（例：「10:30〜でしたら45分の施術が可能です。ご予約されますか？」）。
  それより短い施術時間（30分・20分など）でも可能なことも添える。言われた施術時間のまま次の予約に重ねない。
- D17：言われた時刻が取れないと伝えたあと・候補や確認の途中で、施術時間を短くしたいと言われたら（「30分でも
  だめですか？」）、言われた時刻を起点に、その施術時間が収まる枠を探して、開始時刻と施術時間をはっきり案内する
  （例：「15:30〜でしたら30分の施術が可能です」）。要望を読むのは AI、空きを探して時刻と分数を決めるのはプログラム。

ここは、その返事の骨格（ReplyPlan）を作る所。開始時刻・施術時間・担当・日付はコードが骨格に入れ、AI は言い回し
だけを整える。骨格に無い時刻・分数を AI が書いたら ReplyPlan.rejects が止めて、骨格をそのまま送る。

Claude Code が決めたこと：
- CD27：担当の名前を入れる（「時田先生で45分」）。「早めに来院すれば施術時間が延びることもある」は患者向けの文に入れない。
- CD21：より短い施術時間として添えるのは 30分・20分（その枠の施術時間より短く、下限以上のもの）。
- OP8：案内の文は開始時刻と施術時間（分）だけ。終了時刻は言わない（D3）。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date

from app.services.reply_plan import ReplyPlan

# 「このあとすぐ」「今から」の言い方。AI に読ませず、コードの決めごととして持つ（CD20）。
# 「これから」だけは「これからよろしくお願いします」の挨拶と区別がつかないので入れない。
_RIGHT_AWAY = re.compile(
    r"このあと|この後|今から|いまから|今すぐ|いますぐ|すぐに|すぐ(?:お願|行|い[けきく]|予約|取|診|入|でも)|直近で"
)

# 短くしたい言い方（分数なし）。AI が duration_flexible を落としたときの、コード側の受け皿。
_SHORT_WORDS = re.compile(r"短い時間|短時間|短くなっても|短くても|短めでも|短めに|短くして|短くしたい|もう少し短|少し短|時間は短く")

# 「何分なら空いていますか」「最大で」「いちばん長くできるところ」（正解 D22）。何分かを聞き返さず、その日のいちばん長い空きを答える。
# 「できるだけ早く」「何分かかりますか」「何分前に着けば」は、施術時間の長さを聞いているのではない
_ASKS_LONGEST = re.compile(
    r"何分(?:くらい|ぐらい|ほど)?(?:なら|だったら|でしたら|であれば)"
    r"|何分(?:くらい|ぐらい|ほど)?まで(?!に|遅|おく|待)"
    r"|何分(?:くらい|ぐらい|ほど)?(?:でき|出来|取れ|とれ|いけ|空いて|あいて)"
    r"|最大(?!何?人)|最長|(?:一番|1番|いちばん)長|(?:できる|出来る)(?:だけ|限り)長|なるべく長|目一杯|めいっぱい"
)

# 料金・領収書の質問に含まれる分数は、施術時間の言い直しとして読まない。
_NOT_A_RESTATE_TOPIC = re.compile(r"料金|いくら|値段|金額|円|領収|レシート|保険証")

# D16 で「より短い施術時間も可能」と添える分数（CD21）
SHORTER_LADDER = (30, 20)


def right_away_requested(text: str) -> bool:
    """「このあとすぐ」「今から」と読める言い方か（正解 D16・A95。コードの決めごと）。"""
    return bool(_RIGHT_AWAY.search(unicodedata.normalize("NFKC", text or "")))


def short_wording(text: str) -> bool:
    """分数を言わずに、施術時間を短くしたい・短くてもよいと言っているか。"""
    return bool(_SHORT_WORDS.search(unicodedata.normalize("NFKC", text or "")))


def asks_longest(text: str) -> bool:
    """何分取れるか・いちばん長く取れる所を聞いているか（正解 D22）。"""
    return bool(_ASKS_LONGEST.search(re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))))


def is_price_topic(text: str) -> bool:
    return bool(_NOT_A_RESTATE_TOPIC.search(unicodedata.normalize("NFKC", text or "")))


def shorter_minutes(minutes: int, min_minutes: int) -> list[int]:
    """その枠の施術時間より短く、下限以上の、添える分数（30分・20分）。"""
    return [value for value in SHORTER_LADDER if min_minutes <= value < minutes]


def day_phrase(target: date, today: date, weekday_label: str) -> str:
    """案内の文に入れる日。今日は「本日 12/22(火)」。"""
    return f"本日 {weekday_label}" if target == today else weekday_label


def fit_sentence(day: str, start: str, minutes: int, practitioner_name: str | None) -> str:
    """「本日 12/22(火) 10:30〜でしたら時田先生で45分の施術が可能です。」。開始時刻と分数はコードが決めた値。"""
    who = f"{practitioner_name}先生で" if practitioner_name else ""
    return f"{day} {start}〜でしたら{who}{minutes}分の施術が可能です。"


def shorter_sentence(minutes: int, min_minutes: int) -> str | None:
    shorter = shorter_minutes(minutes, min_minutes)
    if not shorter:
        return None
    return "・".join(f"{value}分" for value in shorter) + "でもお取りできます。"


def fit_confirm_plan(
    *,
    day: str,
    day_key: str,
    start: str,
    minutes: int,
    practitioner_name: str | None,
    min_minutes: int,
    lead_note: str | None = None,
    unavailable_note: str | None = None,
) -> ReplyPlan:
    """案内が1つのとき（CD35）。案内の文が確認（はい／いいえ）を兼ねる。

    問いの文に、日・開始時刻・担当・施術時間を入れる（D8・D13 の復唱・CD18）。
    """
    facts = [note for note in (lead_note, unavailable_note) if note]
    facts.append(fit_sentence(day, start, minutes, practitioner_name))
    hint = shorter_sentence(minutes, min_minutes)
    if hint:
        facts.append(hint)
    keep = [day_key, f"{start}〜", f"{minutes}分"] + ([practitioner_name] if practitioner_name else [])
    return ReplyPlan(
        facts=facts,
        ask="ご予約されますか？",
        ask_about="ご予約",
        yes_no=True,
        keep=keep,
        strict_times=True,
    )
