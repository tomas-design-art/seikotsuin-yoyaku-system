"""患者さんが文字で言った長さ（「3時間」「1時間半」「180分」）を、分に直す。AI には任せない。

以前は「○○分」の2〜3桁だけを読んでいて、「3時間」は AI の読み取り頼み、「1時間30分」は 30分、「300分」は無かったことに
なっていた（ERRORS.md 2026-09-08）。上限を超える施術時間を黙って落とさず、上限を伝えて言い直してもらうため（正解 Q11・A16）、
長さの読み取りをここ1か所にまとめる。
"""
from __future__ import annotations

import re
import unicodedata

_KANJI = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
# 半日以上は施術の長さではない（「24時間受付」）
_LONGEST_SPOKEN = 12 * 60

# 時刻の一部（「15時30分」「15:30」）は長さではない。「3時間後」「3時間前」「3時間ごと」「3時間遅らせたい」も長さの希望ではない
_LENGTH = re.compile(
    r"(?<![\d.:一二三四五六七八九十])(?P<hours>\d{1,2}(?:\.\d)?|[一二三四五六七八九十])\s*時間"
    r"(?:\s*(?P<half>半)|\s*(?:と\s*)?(?P<rest>\d{1,2})\s*分)?"
    r"(?!\s*(?:ほど|くらい|ぐらい|程度)?\s*(?:前|後|ごと|毎|おき|早|遅|ずら|ずれ))"
    r"|(?<![\d.:時])(?<!時 )(?P<minutes>\d{1,4})\s*分(?!前|後)"
)

# 長さのすぐあとに続く、頼む言い方。「3時間しか寝てなくて」「3時間かかる」「3時間で終わる」は施術時間の希望ではない
_ASKED_AFTER = re.compile(
    r"\s*(?:以上|以内)?(?:ほど|くらい|ぐらい|程度|だけ)?\s*(?:"
    # 読点で切れて別の話に続く「3時間、立ち仕事で」は、同じ文の続きに頼む言葉があるときだけ
    r"$|[。!！?？…\n]|[、,](?=[^。!！?？\n]*(?:お願|おねが|希望|予約|したい|でき|いけ|可能|取れ|とれ|大丈夫|で(?:す(?:か|が)?)?\s*(?:[。!！?？\n]|$)))"
    # 「2時間で仕事が終わる」「1時間で家を出ます」は、それまでにかかる時間
    r"|で(?!着|行|来|き(?:ます|る)|[^。、\n]{0,10}?(?:終わ|到着|着き|着く|戻|帰|治|出(?:ます|る|られ|発)))"
    r"|に(?:し|変|延|伸|増|でき|なり|お願|$)"
    r"|が(?:いい|良|よ|希望|可能|でき|あ)"
    r"|は(?:可能|でき|いけ|大丈夫|受け|取れ|お願|あ|(?:無理|だめ|ダメ)(?:です|でしょう)?(?:か|[?？]))"
    r"|の(?:コース|施術|予約|枠|メニュー|お願)"
    r"|か(?:、|だめ|ダメ|無理)"
    r"|を?(?:お願|おねが|希望|コース|施術|予約|可能|でき|取|受け|やって|やり|して|欲し|ほし|大丈夫|OK|ok)"
    r")"
)
# 長さのすぐ前にあれば、施術の長さではないもの：ふだんしている時間（「毎日8時間」「1日8時間」）・過ぎた話・置いておく時間
_NOT_TREATMENT_BEFORE = re.compile(
    r"(?:(?:毎日|毎朝|毎晩|(?<![\d月/])1日|一日|日に|昨日|きのう|昨夜|昨晩)(?:に|は|で|も|、)?\s*(?:約|だいたい|大体)?"
    r"|(?:駐車|駐輪|パーキング)[^。、!！?？\n]*)\s*$"
)
# 長さのすぐあとで、それを取り下げる言い方（「30分じゃなくて60分」「60分はやめて30分」「30分だと短いので60分」「30分より60分」）
_TAKEN_BACK_AFTER = re.compile(
    r"\s*(?:コース)?\s*(?:(?:で|じゃ|では)なく|(?:を|は)やめ|(?:だと|では|じゃ|は)\s*(?:ちょっと|少し|すこし)?\s*(?:短|長|足り)"
    r"|より(?!も?\s*(?:短|長)))"
)
# 案内された枠の長さを指しているだけで、希望ではない言い方（正解 D24）。「20分枠以外空いてないってこと？」「20分しか空いてないの？」
# 「20分だけですか？」「20分だと短いです」「20分より長くできますか」。
# 「30分しか取れないんですけど」「30分しか時間がなくて」「20分だけでもお願いします」は希望なので、聞き返す形のときだけ
ASKED_BACK = r"(?:の(?!で|に|は|が|を)|ん(?:です)?(?:か(?!も)|ね)|です(?:か|ね)|か(?!も)|ね|って|[?!])"
_POINTS_AT = re.compile(
    r"\s*(?:の)?(?:コース|枠|お?時間|施術)?\s*(?:"
    r"以外"
    r"|しか\s*(?:空い|あい|空き|あき|取れ|とれ|でき|出来|入れ|無|な)[^、。!?\n]{0,6}?(?:ない|無い|ません)" + ASKED_BACK +
    r"|しか\s*(?:ない|無い|ありません)" + ASKED_BACK +
    r"|(?:だけ|のみ)(?:なの|なん(?:です)?か|です(?:か|ね|よね)|って|\s*[?])"
    # 「60分じゃなくて大丈夫です」は、その長さでなくてもかまわないという話（言い直しでも、案内した枠への不満でもない）
    r"|(?:で|じゃ|では)なく(?!ても?\s*(?:大丈夫|だいじょうぶ|いい|良い|よい|平気|構|かま))|(?:を|は)やめ"
    r"|(?:だと|では|じゃ|は)\s*(?:ちょっと|少し|すこし)?\s*(?:短|長|足り(?:な|ま))"
    r"|より(?:も)?\s*(?:もっと|もう少し|少し)?\s*長"
    r")"
)
# 「60分から30分に」：から の前が今の長さ、に・へ の付いた後ろが希望。「30分から60分くらいで」は幅なので、今までどおり先のほう
_CHANGED_FROM = re.compile(r"\s*(?:コース)?から\s*")
_CHANGED_TO = re.compile(r"\s*(?:コース)?(?:に|へ)")
# 分数だけを取り除くとき、一緒に落とす言葉（「3時間くらいで」）
_TAIL = re.compile(r"(?:以上|以内)?(?:ほど|くらい|ぐらい|程度|だけ)?(?:で|に|を|の)?")


def _to_minutes(match: re.Match) -> int:
    if match.group("minutes"):
        return int(match.group("minutes"))
    raw = match.group("hours")
    hours = float(_KANJI[raw]) if raw in _KANJI else float(raw)
    return int(hours * 60) + (30 if match.group("half") else int(match.group("rest") or 0))


def _lengths(text: str) -> list[tuple[int, re.Match]]:
    found = [(_to_minutes(match), match) for match in _LENGTH.finditer(text)]
    return [(minutes, match) for minutes, match in found if 0 < minutes < _LONGEST_SPOKEN]


def _is_asked(text: str, match: re.Match) -> bool:
    """この長さが、施術の長さとして頼まれているか。表に無い言い方は False（呼ぶ側で AI の読み取りと一致するかを見る）。"""
    if _NOT_TREATMENT_BEFORE.search(text[:match.start()]):
        return False
    asked = _ASKED_AFTER.match(text, match.end())
    # 「あと2時間で…」は、それまでの時間
    return bool(asked) and not (asked.group().endswith("で") and re.search(r"(?:あと|残り)\s*$", text[:match.start()]))


def _replaced(text: str, match: re.Match, following: re.Match) -> bool:
    """この長さが、あとの長さ（following）に言い直されているか（「30分じゃなくて60分」「60分から30分に」）。"""
    if _TAKEN_BACK_AFTER.match(text, match.end()):
        return True
    return bool(
        _CHANGED_FROM.fullmatch(text, match.end(), following.start()) and _CHANGED_TO.match(text, following.end())
    )


def stated_length(text: str, *, shortest: int, longest: int) -> int | None:
    """施術時間として言われた長さ（分）の、文の最初のもの。shortest〜longest の外なら None。

    「○○分」は、これまでどおり続く言葉を見ない。「○時間」は、頼む言い方のときだけ（「1時間しか寝てなくて」を施術時間にしない）。
    言い直しているとき（「30分じゃなくて60分」）は、あとに言ったほう（正誤表 P30・P31 の A14）。
    案内された枠の長さを指しているだけのもの（「20分枠以外空いてないの？」）は希望ではないので、飛ばす（正解 D24）。
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    said = [
        (minutes, match)
        for minutes, match in _lengths(normalized)
        # 1桁の分は施術時間ではない（「5分遅れます」）
        if (minutes >= 10 if match.group("minutes") else _is_asked(normalized, match))
    ]
    for index, (minutes, match) in enumerate(said):
        if index + 1 < len(said) and _replaced(normalized, match, said[index + 1][1]):
            continue
        if _POINTS_AT.match(normalized, match.end()):
            continue
        return minutes if shortest <= minutes <= longest else None
    return None


def lengths_are_not_wished(text: str) -> bool:
    """文に長さがあり、その全部が案内された枠の長さを指しているだけか（「20分しか空いてないの？」・正解 D24）。

    このときは、AI が案内した分数を施術時間の希望として返してきても使わない。
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    matches = [match for minutes, match in _lengths(normalized) if minutes >= 10]
    return bool(matches) and all(_POINTS_AT.match(normalized, match.end()) for match in matches)


def all_lengths(text: str) -> list[int]:
    """文にある長さ（分）の全部。希望かどうかは見ない。"""
    return [minutes for minutes, _match in _lengths(unicodedata.normalize("NFKC", text or ""))]


def asked_lengths(text: str) -> list[int]:
    """頼む言い方で言われた長さ（分）。「昨日3時間しか寝てなくて」は含めない。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    return [minutes for minutes, match in _lengths(normalized) if _is_asked(normalized, match)]


def without_lengths(text: str, *, longer_than: int) -> str:
    """longer_than 分より長い長さの言葉だけを取り除いた文。ほかの希望（日時・担当）を読むために使う。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    out, position = [], 0
    for minutes, match in _lengths(normalized):
        if minutes <= longer_than:
            continue
        out.append(normalized[position:match.start()])
        position = _TAIL.match(normalized, match.end()).end()
    out.append(normalized[position:])
    return "".join(out)
