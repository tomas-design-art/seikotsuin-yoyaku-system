"""取消の話で、患者さんが「どの予約までを」指しているかを、文の言葉から読む（正解 Q04・Q35・X1・CD62）。

「はい、12/29だけで」「両方じゃなくて1件だけ」「1/8は行きます」を、見せた予約の全部への はい と読むと、残したい予約まで
取り消してしまい、元に戻せない。どこまで指しているかの判定は、この1か所にまとめる。AI には決めさせない。

- 予約の日付・時刻を文の中から探し、そのうしろの言葉で「取り消す側」か「残す側」かを分ける
- 日時を言わずに一部・別の1件を指す言い方（「1件だけ」「早い方」「もう1件」）は、どれかを推測しない（一覧で選んでもらう）
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from app.services.clock_reading import hour_pattern

_ALL = r"(?:両方|双方|どちらも|全部|ぜんぶ|全て|すべて|まとめて|(?:\d|[二三四五])(?:件|つ)とも)"
# 「全部じゃなくて」「どちらもキャンセルではなく」（まとめて指すことの打ち消し）・「全部で何件」（数・合計の質問）
_NOT_ALL = re.compile(
    rf"{_ALL}(?:の?(?:ご?予約|キャンセル|取り?消し?))?(?:では|じゃ|で)?(?:な[いくし]|ありません)"
    r"|(?:全部|ぜんぶ|全て|すべて)で(?:は|も)?(?:何|なん|いくつ|いくら|どの)"
)
_SAYS_ALL = re.compile(_ALL)
_EXCEPT = r"(?:以外|(?:を|は)?(?:除|のぞ)(?:いて|き|く))"

# 日時を言わずに、一部だけ・別の1件を指す言い方
_ONE = r"(?:1|一|ひと)(?:件|つ|個)"
_ONLY_SOME = re.compile(r"(?:だけ|のみ)(?!ど|れど)|片(?:方|一方|っぽ)|どちらか|どっちか|いずれか")
_ONLY_THESE = re.compile(r"(?:この|その|こちらの|上記の|以上の)(?:ご?予約|分)(?:だけ|のみ)")
_ANOTHER_ONE = re.compile(
    rf"[1-9]番目?(?![0-9])|[1-9](?:件|つ)目|[一二三](?:件|つ|番)目|もう{_ONE}|(?:別|他|ほか)の(?:方|ほう|ご?予約)"
    r"|(?:最初|最後|先|前|次|あと|後|後ろ|うしろ|(?<!以)上|下)の(?:方|ほう|ご?予約|分)|(?:早い|遅い|近い|遠い)(?:方|ほう|ご?予約|日)(?!が(?:いい|良|よ|助|あり))"
)
# 今ある予約ではない話：これからの予約（「次の予約はまた連絡します」）・手続きの名前（「キャンセルの方だけお願いします」）
_NOT_A_CHOICE = re.compile(
    r"[^、。,.]*の(?:ご?予約|方|ほう|日)(?:は|を|について)?[^。.]*(?:取り(?!消|や)|取[らるっ]|連絡|電話|また|改めて|あらためて|予約し)[^。.]*"
    r"|(?:キャンセル|取り?消し?)(?:の(?:方|ほう)(?:だけ|のみ)?|(?:だけ|のみ))|(?:今回|それ|これ|一度|少し|ちょっと|ご?迷惑)(?:だけ|のみ)"
    # 予約が重なったという理由（「他の予約と被ったので」）
    r"|の(?:ご?予約|方|ほう)(?:と|に)[^。.]*(?:被|かぶ|重な|かさな|ぶつか|バッティング)[^。.]*"
)
# 2件以上を見せているときの「整体の方をキャンセルで」「60分の予約をキャンセルで」。何かの名前で1件を選んでいる。
# 「この予約」「キャンセルの方で」「両方の予約」は、選んでいない
_PICKS_BY_NAME = re.compile(
    r"(?<!今)(?<!こ)(?<!そ)(?<!件)(?<!つ)(?<!自分)(?<!両方)(?<!全部)(?<!て)(?<!私)(?<!僕)(?<!俺)(?<!こちら)(?<!そちら)"
    r"(?<!上記)(?<!下記)(?<!以上)(?<!とも)"
    r"の(?:ご?予約|(?:方|ほう)(?=(?:を|は|で|も)?(?:キャンセル|取り?消|お願い|おねがい|です|[、。,.]|$)))"
)
# 「来週はキャンセルで」「金曜のをキャンセルで」
_PICKS_BY_DAY = re.compile(
    r"(?:週|曜日?|今月|来月|年内|年明け|年末|年始|午前中?|午後|朝|昼|夕方|夜|先生|さん)(?:の)?(?:は|を|も)?(?=キャンセル|取り?消)"
)

# 日時のうしろの言葉。来る時刻・期限（「15時までに連絡します」「1/8に変更」）は、予約を指していない
_NOT_NAMING = re.compile(r"(?:まで|に(?!行|伺|来)|へ|頃|ごろ|くらい|ぐらい|以降|過ぎ|すぎ|前に)")
# 日時が続くときのつなぎ（「12/29(火)の10時」「12/29と1/8」）。判定は、うしろの日時と同じにする
_JOINS = re.compile(r"(?:\([^)]*\)|(?:月|火|水|木|金|土|日)曜日?|の(?:方|ほう|ご?予約|分)?|から|と|や|・|、|,|及び|および)*")
_SAME_BOOKING = re.compile(r"(?:\([^)]*\)|(?:月|火|水|木|金|土|日)曜日?|の|、|,)*")
_ONLY_THIS = re.compile(r"(?:\([^)]*\)|から|の(?:方|ほう|ご?予約|分)?)*(?:だけ|のみ)")
# 時刻だけのときは、予約を指す言い方だけを読む（「15時から仕事です」は予約のことではない）
_NAMES_BY_TIME = re.compile(r"(?:から|開始)?(?:の|を|も|だけ|のみ|で(?=お願い|おねがい|す|[、。,.]|$)|と|や|[、。,.]|$|キャンセル|取り?消|(?:は|に)[^、。]*(?:キャンセル|取り?消|行|来|やめ|伺))")
# 予約の日時ではない日付のうしろの時刻（「1/10の15時」）は、同じ時刻の予約を指していない
_ANY_DATE = re.compile(
    r"(?:\d{1,2}[/月]\d{1,2}日?|\d{1,2}日|今日|本日|明日|あした|明後日|あさって|[月火水木金土日]曜日?)(?:\([^)]*\)|の|、|,)*$"
)
# そのうち曜日だけのもの。曜日が同じ予約なら、その予約のこと（「土曜の3時」と 12/26(土) 15:00）かもしれない
_ANY_WEEKDAY = re.compile(r"(?:(今週|来週|翌週|再来週)の?)?(?<!\d)(?<!\d日)(?<!\))([月火水木金土日])曜日?(?:\([^)]*\)|の|、|,)*$")
_WEEKS_AHEAD = {"今週": 0, "来週": 1, "翌週": 1, "再来週": 2}
# 「1/8じゃなくて12/29です」。打ち消された日時は、取り消さない側
_NOT_THIS = re.compile(r"(?:\([^)]*\)|から|の(?:方|ほう|ご?予約|分)?)*(?:では|じゃ|で)(?:な[いく]|ありません)")
# 「10時の予約、3時以降にできますか」。うしろの日時が予約のことでなくても、この日時は予約を指している
_NAMES_ITSELF = re.compile(r"(?:\([^)]*\)|から)*の(?:方|ほう|ご?予約|分)")
_THIS_TOO = re.compile(r"(?:\([^)]*\)|から|の(?:方|ほう|ご?予約|分)?)*も")
_KEEPS_THIS = re.compile(
    r"(?:は|も|なら)(?:(?:大丈夫|だいじょうぶ)(?!じゃ|では)|問題な)|行く(?!の[をは]?(?:やめ|止め)|こと|つもり|予定)"
    r"|行ける(?!か|こと|と思って(?:い|た|ま))|伺う(?!の|こと|つもり|予定)"
)
# 「1/8はそのままで、残りをキャンセルで」。残す話のうしろの取消の言葉は、ほかの予約のこと
_THE_REST = re.compile(r"残り|(?:他|ほか|別|もう|あと|それ以外|片方)")
# 「残すのは1/8です」「行けるのは1/8」（「行けないのは1/8」は取り消す側）
_KEEPS_WHAT_FOLLOWS = re.compile(
    r"(?:残(?:す|して)[^、。,.]*|行(?:ける|けそうな|く)|来(?:れる|られる|れそうな|られそうな|る)|伺(?:う|える|えそうな))のは$"
)
# 「1/8は保留で」「1/8はまた連絡します」。取り消すとも残すとも言っていないとき、どちらかは決まらない
_ONLY_TOPIC = re.compile(r"(?:\([^)]*\)|から|の(?:方|ほう|ご?予約|分)?)*は(?!い)")


@dataclass(frozen=True)
class SaidScope:
    """文の中で日時を言われた予約（id）。cancel＝取り消す側、keep＝残す側、too＝「〜も」と足された分。"""

    cancel: frozenset[int] = field(default_factory=frozenset)
    keep: frozenset[int] = field(default_factory=frozenset)
    too: frozenset[int] = field(default_factory=frozenset)
    # 「12/29だけ」と言いながら別の日時も言っている・日付と時刻が別々の予約を指している（言葉からは決まらない）
    unsettled: bool = False
    # 「12/29だけ」のように、それだけだと言い切っているか
    only: bool = False
    # 取り消す側の言葉が2件以上に当たる（同じ日・同じ時刻の予約がある）。どれのことかは言葉からは決まらない
    several: bool = False
    # 取り消す側のうち、「1/8は保留で」のように、取り消すとまでは言っていない分
    unclear: frozenset[int] = field(default_factory=frozenset)
    # 日時は当たるが、予約を指していない分（動かす先「3時に変更」・期限「3時までに電話」・「3時から仕事」）
    aside: frozenset[int] = field(default_factory=frozenset)
    # 時刻だけが当たり、日は別の日を言われた分（「1/7の3時」と 12/26 15:00 の予約）。その時刻は、その予約のことではない。
    # 「12/25のを1/7の10時に」の 12/25 10:00 のように、日付で名指しされた予約（cancel）も入る
    another_day: frozenset[int] = field(default_factory=frozenset)
    # 予約の日時に当たる言葉があったか（あれば、AI の読み取った日時は手がかりにしない）
    mentioned: bool = False


def _joined(text: str | None) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).replace("：", ":")


def says_all(text: str | None) -> bool:
    """「両方」「全部」「2件とも」のように、予約をまとめて指しているか。打ち消し・数の質問は含めない。"""
    body = re.sub(r"[,!?。､、…]+", "", _joined(text))
    return bool(_SAYS_ALL.search(_NOT_ALL.sub("", body)))


def is_the_one_to_keep(rest: str) -> bool:
    """予約を指した言葉のうしろが「ではなく」「以外」と続いているか（一覧の番号「1番ではなく2番」にも使う）。"""
    return bool(_NOT_THIS.match(_joined(rest)) or re.match(_EXCEPT, _joined(rest)))


def without_the_shown_ones(text: str | None, starts: Mapping[int, datetime], *, today: date) -> str:
    """見せた予約の日時と「両方」「2件とも」を除いた文（「はい、12/29と1/8どちらもお願いします」→「はい、お願いします」）。"""
    body = _joined(text)
    for start in starts.values():
        day, time = _patterns(start, today)
        named = rf"(?:{day})(?:\([^)]*\))?(?:の?(?:{time}))?|{time}"
        body = re.sub(rf"(?:{named})(?:から)?(?:の(?:ご?予約|方|ほう|分))?(?:と|も|や|、|,)?", "", body)
    return re.sub(rf"{_ALL}(?:の(?:ご?予約|分))?(?:を|とも|で(?!す))?", "", body)


def says_except(text: str | None) -> bool:
    """「〜以外」「〜を除いて」か。"""
    return bool(re.search(_EXCEPT, _joined(text)))


def names_only_some(text: str | None, shown: int) -> bool:
    """日時を言わずに、見せた shown 件の一部だけを指しているか（「1件だけ」「片方」「早い方」）。"""
    if says_all(text):
        return False
    these = rf"(?:この|その|こちらの)?{shown}(?:件|つ)(?:の(?:ご?予約|分))?(?:だけ|のみ)"
    body = _ONLY_THESE.sub("", re.sub(these, "", _joined(text)))
    rest = _NOT_A_CHOICE.sub("", body)
    return bool(_ONLY_SOME.search(rest) or _ANOTHER_ONE.search(rest)) or picks_by_name(body)


def names_another(text: str | None) -> bool:
    """1件を見せているときに、順番や「もう1件」で、別の1件を指しうる言い方か。"""
    return not says_all(text) and bool(_ANOTHER_ONE.search(_NOT_A_CHOICE.sub("", _joined(text))))


def picks_by_name(text: str | None) -> bool:
    """「上田先生の予約を」「整体の方を」のように、何かの名前で1件を選んでいるか。"""
    body = _joined(text)
    return bool(_PICKS_BY_DAY.search(body) or _PICKS_BY_NAME.search(_NOT_A_CHOICE.sub("", body)))


def _patterns(start: datetime, today: date) -> tuple[str, str]:
    """予約の（日付, 時刻）の書き方。相対日（今日・明日・あさって）は、当たる日だけ。"""
    relative = {
        today: "今日|本日|きょう",
        today + timedelta(days=1): "明日|あした|あす",
        today + timedelta(days=2): "明後日|あさって",
    }.get(start.date())
    dates = [rf"(?<!\d)0?{start.month}[/月]0?{start.day}(?!\d)日?", rf"(?<![\d/月])0?{start.day}日(?!間|後|前|中|目)"]
    minute = {0: r"(?!半|\d|間)", 30: "(?:半|30分)"}.get(start.minute, f"{start.minute}分")
    time = rf"(?<![\d:]){hour_pattern(start.hour)}(?::0?{start.minute}(?!\d)|時{minute})"
    return "|".join(dates + ([relative] if relative else [])), time


def _may_be_that_weekday(start: datetime, weekday: re.Match[str], today: date) -> bool:
    """「土曜の」「来週の土曜の」が、その予約の日でありうるか。週は月曜から数える。"""
    monday = start.date() - timedelta(days=start.weekday())
    weeks_ahead = (monday - (today - timedelta(days=today.weekday()))).days // 7
    return "月火水木金土日"[start.weekday()] == weekday[2] and _WEEKS_AHEAD.get(weekday[1], weeks_ahead) == weeks_ahead


def read_scope(
    text: str | None,
    starts: Mapping[int, datetime],
    *,
    today: date,
    keeps: Callable[[str], bool],
    cancels: Callable[[str], bool],
) -> SaidScope:
    """日時を言われた予約を、取り消す側と残す側に分ける。starts は予約の id → 開始（日本時間）。

    keeps・cancels は、文の一部が「残してほしい」「取り消してほしい」と言っているかの判定（呼ぶ側の、取消の確認と同じ読み方）。
    日付と時刻が続いていれば1つの予約として読む。
    """
    body = _joined(text)
    spots: dict[tuple[int, int, str], set[int]] = {}
    for reservation_id, start in starts.items():
        for kind, pattern in zip(("date", "time"), _patterns(start, today), strict=True):
            for match in re.finditer(pattern, body):
                spots.setdefault((*match.span(), kind), set()).add(reservation_id)
    mentions: list[tuple[int, int, str, set[int]]] = []  # 始まり・終わり・日付か時刻か・当たる予約
    conflicting = False
    on_another_day: set[int] = set()
    for (begin, end, kind), ids in sorted(spots.items(), key=lambda spot: (spot[0][0], -spot[0][1])):
        if mentions and begin < mentions[-1][1]:
            continue  # 「12/29」の中の「29」
        if mentions and kind == "time" and mentions[-1][2] == "date" and _SAME_BOOKING.fullmatch(body[mentions[-1][1] : begin]):
            first_begin, _end, _kind, same_day = mentions.pop()
            if not same_day & ids:  # 「12/25の3時」に当たる予約が無い
                conflicting = True
                on_another_day |= same_day | ids
            mentions.append((first_begin, end, "date", same_day & ids))
            continue
        if kind == "time" and _ANY_DATE.search(body[:begin]):
            weekday = _ANY_WEEKDAY.search(body[:begin])
            on_another_day |= {i for i in ids if not weekday or not _may_be_that_weekday(starts[i], weekday, today)}
            continue
        mentions.append((begin, end, kind, ids))

    cancel: set[int] = set()
    keep: set[int] = set()
    too: set[int] = set()
    only: set[int] = set()
    unclear: set[int] = set()
    aside: set[int] = set(on_another_day)
    several = False
    only_topic = False
    side: str | None = None
    only_run = False  # 「12/29と1/8だけ」の「だけ」は、つながった日時の全部にかかる
    for index in range(len(mentions) - 1, -1, -1):
        begin, end, kind, ids = mentions[index]
        is_last = index == len(mentions) - 1
        part = body[end:] if is_last else body[end : mentions[index + 1][0]]
        if is_last or not _JOINS.fullmatch(part):
            only_run = bool(_ONLY_THIS.match(part))
            only_topic = bool(_ONLY_TOPIC.match(part)) and not cancels(part)
            if _NOT_NAMING.match(part) or (kind == "time" and not _NAMES_BY_TIME.match(part)):
                side = None
            elif re.match(rf"(?:\([^)]*\)|の(?:方|ほう|ご?予約|分)?)*{_EXCEPT}", part) or _NOT_THIS.match(part):
                side = "keep"
            elif (
                _KEEPS_THIS.search(part)
                or keeps(part)
                or (index == 0 and _KEEPS_WHAT_FOLLOWS.search(body[:begin]))
            ):
                side = "keep"
                # 残す言葉と取り消す言葉が同じ予約にかかっている（「行けると言いましたがキャンセルで」）。言葉からは決まらない
                conflicting = conflicting or (cancels(part) and not _THE_REST.search(part))
            else:
                side = "cancel"
                too |= ids if _THIS_TOO.match(part) else set()
        elif side is None and _NAMES_ITSELF.match(part):
            side = "cancel"
        if side is None:
            aside |= ids
        elif side == "keep":
            keep |= ids
        elif side == "cancel":
            cancel |= ids
            only |= ids if only_run else set()
            unclear |= ids if only_topic else set()
            several = several or len(ids) > 1
    cancel -= keep
    return SaidScope(
        cancel=frozenset(cancel),
        keep=frozenset(keep),
        too=frozenset(too - keep),
        unsettled=conflicting or (bool(only & cancel) and bool(cancel - only)),
        only=bool(only & cancel),
        several=several,
        unclear=frozenset(unclear - keep),
        aside=frozenset(aside - cancel - keep),
        another_day=frozenset(on_another_day - keep),
        mentioned=bool(mentions),
    )
