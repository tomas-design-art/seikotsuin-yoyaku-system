"""取れなかったあとの短縮（正解 D17）と、このあとすぐの短い施術（正解 D16）の、文の骨格とことばの決めごと。

オーナーの判断（2026-12-19）：
- D16：今日このあとすぐの予約で、言われた施術時間が最早の開始から次の予約までに収まらないときは、その開始
  時刻を伝えて、収まる施術時間を案内して聞く（例：「10:30〜でしたら45分の施術が可能です。ご予約されますか？」）。
  それより短い施術時間（30分・20分など）でも可能なことも添える。言われた施術時間のまま次の予約に重ねない。
- D17：言われた時刻が取れないと伝えたあと・候補や確認の途中で、施術時間を短くしたいと言われたら（「30分でも
  だめですか？」）、言われた時刻を起点に、その施術時間が収まる枠を探して、開始時刻と施術時間をはっきり案内する
  （例：「15:30〜でしたら30分の施術が可能です」）。要望を読むのは AI、空きを探して時刻と分数を決めるのはプログラム。

オーナーの判断（2026-12-25）：
- D23：希望の施術時間が取れない日は、「もう15:40から20分しか空いておりません。申し訳ございません。」のように、空きの
  事情を先に伝える。短い施術時間を押しつけているように聞こえる言い方にしない。
- D24：その案内への聞き返し（「20分枠以外は空いてないの？」「15:40以外は？」）を、20分の希望と読まない。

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
from app.services.spoken_minutes import ASKED_BACK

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

# 案内した短い枠のほかに空きが無いかを聞いている言い方（正解 D24）。空白を除いた文で見る。
# 「ほかの日」「時田先生以外」「ほかに持ち物は」は別の用件なので拾わない
_THE_OFFERED = r"(?:枠|それ|これ|そこ|ここ|分|コース|時間|時刻|番|くらい|ぐらい|\d時|\d:\d\d)"
_ANYTHING_ELSE = re.compile(
    rf"{_THE_OFFERED}以外(?!の(?:先生|担当|人|日|曜))"
    r"|(?<!そ)(?:ほか|他|別)(?:に(?:は|も)?(?:空|あ[いりる]|な[いか]|無い|時間|枠|候補|取れ|とれ|$|[?!。])"
    r"|は(?:$|[?!。]|空|あ[いりる]|な[いか]|無い|時間|枠|どう)"
    r"|の(?:お?時間|枠|空き|候補|ところ|時刻))"
    # 「もっと長い時間は」「もう少し長くできませんか」「20分だと短いです」
    r"|(?:分|時間|それ|これ)(?:だと|では|じゃ|は)(?:ちょっと|少し|すこし|さすがに)?(?:短(?!く)|足りな)|短すぎ"
    r"|(?:もう少し|もうちょっと|もっと|より(?:も)?)長"
)
# 「それしか空いてないの？」「20分だけですか？」。空きが短い枠しか無ければ、答えは「はい」になる
_NOTHING_ELSE = re.compile(
    r"(?<!先生)(?<!院長)(?<!さん)(?<![曜日週月朝夜])(?<!午前)(?<!午前中)(?<!午後)(?<!夕方)"
    rf"しか(?:空い|あい|空き|あき)(?:て)?(?:い)?(?:ない|無い|ません){ASKED_BACK}"
    r"|(?:枠|それ|これ|そこ|ここ|分)しか(?:空い|あい|空き|あき)(?:て)?(?:い)?(?:ない|無い|ません)(?!んですけ)"
    rf"|{_THE_OFFERED}しか(?:(?:取れ|とれ|でき|出来|入れ)(?:ない|ません)|ない|無い|ありません){ASKED_BACK}"
    rf"|{_THE_OFFERED}(?:だけ|のみ)(?:なの|なんですか|なんか|です(?:か|ね|よね)|か|って|[?]|$)"
)
_NOTHING_ELSE_ASKED = re.compile(
    rf"(?:以外|ほか|他|別)[^。?!]{{0,12}}?(?:空いてない|空いていない|あいてない|空いてません|空いていません|ない|無い|ありません)"
    r"(?:の(?!で|に|は|が|を)|んです(?:か|ね)|んだ|って)"
)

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


def _squeezed(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def asks_what_else(text: str) -> bool:
    """案内した短い枠のほかに空きが無いかを聞いているか（正解 D24）。「それ以外は？」「20分しか空いてないの？」。"""
    squeezed = _squeezed(text)
    if is_price_topic(squeezed):
        return False
    return bool(_ANYTHING_ELSE.search(squeezed) or _NOTHING_ELSE.search(squeezed))


def answered_by_yes(text: str) -> bool:
    """ほかに空きが無いことを確かめる聞き方か（「それしか空いてないの？」）。空きが無ければ「はい、」と答える。"""
    squeezed = _squeezed(text)
    return asks_what_else(text) and bool(_NOTHING_ELSE.search(squeezed) or _NOTHING_ELSE_ASKED.search(squeezed))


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


# 短い枠しか空いていないことを伝える一文に、AI が言い回しを整えても残す言葉（正解 D23）
ONLY_SHORT_KEEP = ("しか空いて", "申し訳")


def only_short_keep(note: str) -> list[str]:
    """note に入っている言葉だけを残させる（おわびは、同じ返事でもう伝えていれば note に入れない）。"""
    return [term for term in ONLY_SHORT_KEEP if term in note]


def only_short_note(
    openings: list[tuple[str, int]], *, day: str, teacher: str = "", scope: str = "", more: bool = False
) -> str:
    """「12/26(土)の時田先生は、もう15:40から20分しか空いておりません。」（正解 D23）。

    openings は案内する短い枠の（開始, 分）。ほかにも短い枠が空いているとき（2つ以上・more）は、時刻を1つに決めて
    「15:40から」と言うと事実と違うので、いちばん長い分数だけを言う。scope は探した時間帯（「午後」「13:00以降」）。
    """
    lengths = [minutes for _start, minutes in openings]
    if len(openings) == 1 and not more:
        left = f"{openings[0][0]}から{lengths[0]}分"
    elif len(set(lengths)) == 1 and not more:
        left = f"{lengths[0]}分のお時間"
    else:
        left = f"長くても{max(lengths)}分のお時間"
    if scope:
        joint = "で" if scope.startswith("今の") else "の"  # 「12/26(土)で今のご予約より遅いお時間ですと」
        head = f"{day}{joint}{scope}ですと、{f'{teacher}は' if teacher else ''}"
    else:
        head = f"{day}の{teacher}は、" if teacher else f"{day}は、"
    return f"{head}もう{left}しか空いておりません。"


OTHER_DAY_SENTENCE = "ほかの日をご希望でしたら、日にちをお知らせください。"


def if_short_sentence(day: str, start: str, minutes: int, practitioner_name: str | None) -> str:
    """「短いお時間でもよろしければ、12/26(土) 15:40〜の20分を、時田先生でお取りできます。」（正解 D23）。"""
    who = f"、{practitioner_name}先生で" if practitioner_name else ""
    return f"短いお時間でもよろしければ、{day} {start}〜の{minutes}分を{who}お取りできます。"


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
    if_short: bool = False,
    other_day: bool = False,
) -> ReplyPlan:
    """案内が1つのとき（CD35）。案内の文が確認（はい／いいえ）を兼ねる。

    問いの文に、日・開始時刻・担当・施術時間を入れる（D8・D13 の復唱・CD18）。
    if_short は、希望の施術時間より短い枠しか無いことを unavailable_note で伝えたとき（正解 D23）。短い施術時間を
    決めつけず、それでもよければ取れるという言い方にする。other_day は、ほかの日も選べることを添えるとき。
    """
    facts = [note for note in (lead_note, unavailable_note) if note]
    keep = [day_key, f"{start}〜", f"{minutes}分"] + ([practitioner_name] if practitioner_name else [])
    if if_short:
        facts.append(if_short_sentence(day, start, minutes, practitioner_name))
    else:
        facts.append(fit_sentence(day, start, minutes, practitioner_name))
    keep.extend(only_short_keep(unavailable_note or ""))
    hint = shorter_sentence(minutes, min_minutes)
    if hint:
        facts.append(hint)
    if other_day:
        facts.append(OTHER_DAY_SENTENCE)
        keep.append("ほかの日")
    return ReplyPlan(
        facts=facts,
        ask="ご予約されますか？",
        ask_about="ご予約",
        yes_no=True,
        keep=keep,
        strict_times=True,
    )
