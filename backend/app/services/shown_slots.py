"""「もっと早い／遅い時間」を続けて言われたとき、見せた候補をくり返さずに先へ進む（正解 F12・Q20・Q39）。

新しい予約と変更で同じものを使う。どの開始を次に出すかは、ここ（プログラム）が空きから決める。
AI は言い回しだけ。空きの探し方（担当・勤務・患者さん自身の予約・今日の15分後から）は、呼ぶ側が渡す `find` に任せる。
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date

from app.services.same_day_rule import LINE_MINUTE_STEP

# 下書きの置き場。見せた開始時刻の覚え書きで、**ここから予約を作らない**（候補の本体は offered_slots.DRAFT_KEY）
DRAFT_KEY = "autopilot_shown_starts"

_DAY_END = 24 * 60
# 見せた枠から施術時間ぶん離れた枠がもう無いときに、間隔を詰めて探す順（分）
_CLOSER_GAPS = (30, 15, LINE_MINUTE_STEP)

# (開始の下限・終わりの上限・並べ始める時刻・避ける開始・避ける間隔) → 候補（date/start/… の辞書）
Find = Callable[[int, int, int, list[int], int], Awaitable[list[dict]]]


@dataclass(frozen=True)
class ShownSlots:
    """1つの日・施術時間・担当について、これまでに見せた開始時刻（0時からの分）。"""

    talk: str  # 何の話か（新しい予約／変更する予約の番号と今の開始）
    day: date
    minutes: int
    practitioner_id: int | None
    starts: list[int]
    last: list[int]  # 最後に見せたもの。「もっと」はここから先
    origin: int | None = None  # 「今より早い」の今。変更する予約の開始・確認していた開始。無ければ None
    offer_id: str | None = None
    window: tuple[int | None, int | None] = (None, None)  # 本人が言った時間帯（狭める前）
    narrowed: tuple[int | None, int | None] = (None, None)  # 書いたときに条件の置き場へ残した、狭めた時間帯
    named: bool = False  # その担当だけを探しているか（変更で、本人が今と違う担当を言った）

    def to_draft(self) -> dict:
        return {
            DRAFT_KEY: {
                "talk": self.talk,
                "date": self.day.isoformat(),
                "minutes": self.minutes,
                "practitioner_id": self.practitioner_id,
                "starts": sorted(self.starts),
                "last": sorted(self.last),
                "origin": self.origin,
                "offer_id": self.offer_id,
                "window": list(self.window),
                "narrowed": list(self.narrowed),
                "named": self.named,
            }
        }

    def with_shown(self, candidates: list[dict], offer_id: str | None) -> "ShownSlots":
        """この候補を見せたあとの覚え書き。"""
        last = [start for c in candidates if (start := start_minutes(c)) is not None]
        return replace(self, starts=sorted({*self.starts, *last}), last=last, offer_id=offer_id)


@dataclass
class NextSlots:
    """次に出す候補。無ければ空で、edge より先に空きが無いことだけを伝える。"""

    candidates: list[dict] = field(default_factory=list)
    edge: int = 0
    # その向きの端まで見せ終わり、今の時刻との間にまだ見せていない枠へ戻った
    turned_back: bool = False


def start_minutes(candidate: dict | None) -> int | None:
    try:
        hour, minute = str((candidate or {}).get("start")).split(":")[:2]
        return int(hour) * 60 + int(minute)
    except ValueError:
        return None


def shown_so_far(
    draft: dict | None,
    *,
    talk: str,
    day: date,
    minutes: int,
    practitioner_id: int | None,
    offered: Iterable[dict],
    offer_id: str | None,
    origin: int | None = None,
    confirming: int | None = None,
) -> ShownSlots | None:
    """いままでに見せた開始をまとめる。まだ何も見せていなければ None（はじめの探し方に任せる）。

    confirming：確認（はい／いいえ）の途中なら、その開始。確認している時刻より早い（遅い）空きを探す（正解 F12・Q20）。
    """
    base = ShownSlots(talk, day, minutes, practitioner_id, starts=[], last=[], origin=origin, offer_id=offer_id)
    if confirming is not None:
        return replace(base, starts=[confirming], last=[confirming], origin=confirming)
    on_screen = [
        start for c in offered if c.get("date") == day.isoformat() and (start := start_minutes(c)) is not None
    ]
    saved = (draft or {}).get(DRAFT_KEY)
    if isinstance(saved, dict) and (
        saved.get("talk"),
        saved.get("date"),
        saved.get("minutes"),
        saved.get("practitioner_id"),
    ) == (talk, day.isoformat(), minutes, practitioner_id):
        # 覚え書きのあとで別の候補を出していれば、いちばん新しいのは画面の候補
        last = list(saved.get("last") or []) if saved.get("offer_id") == offer_id else on_screen
        if last:
            return replace(
                base,
                starts=sorted({*(saved.get("starts") or []), *last}),
                last=last,
                origin=saved.get("origin"),
                window=tuple(saved.get("window") or (None, None)),
                narrowed=tuple(saved.get("narrowed") or (None, None)),
            )
    return replace(base, starts=sorted(set(on_screen)), last=on_screen) if on_screen else None


async def next_slots(
    find: Find,
    shown: ShownSlots,
    direction: str,
    *,
    also_taken: Iterable[int] = (),
) -> NextSlots:
    """最後に見せた候補より早い（earlier）／遅い（later）枠を、見せたことのないものから選ぶ。

    1. 向きを変えて言われた（遅い側へ進んだあとの「もう少し早い」）：前に見せた枠との間を先に
    2. その先の枠。見せた枠から施術時間ぶん離し、無ければ間隔を詰める
    3. 端まで見せ終わったが、今の時刻との間にまだ見せていない枠がある：そこへ戻る（turned_back）
    4. どれも無ければ空

    1 と 3 の順は Claude Code が決めたこと。決めにあるのは「今より早い（遅い）空き」（F12）と
    「断られた候補は繰り返さない」（Q39）で、断られた枠の間に空きがあるのに「無い」とは言えないため。
    also_taken：見せていないが、近くを避ける開始（変更する予約の今の開始）。
    """
    later = direction == "later"
    furthest = max if later else min

    def beyond(a: int, b: int) -> bool:
        return a > b if later else a < b

    taken = sorted({*shown.starts, *shown.last, *also_taken, *([] if shown.origin is None else [shown.origin])})
    window_start = shown.window[0] or 0
    window_end = _DAY_END if shown.window[1] is None else shown.window[1]
    gaps = [shown.minutes, *(gap for gap in _CLOSER_GAPS if gap < shown.minutes)]

    async def between(near: int, far: int | None, gap: int, *, from_far: bool = False) -> list[dict]:
        """near（含まない）から向きの先へ、far（含まない）まで。from_far は、いちばん先の枠から並べる。"""
        low, high = (near, far) if later else (far, near)
        first = max(window_start, 0 if low is None else -(-(low + 1) // LINE_MINUTE_STEP) * LINE_MINUTE_STEP)
        end = min(window_end, _DAY_END if high is None else high - 1 + shown.minutes)
        if first + shown.minutes > end:
            return []
        if from_far:
            begin = _DAY_END - 1 if later else 0
        else:
            begin = near + gap if later else near - gap
        found = await find(first, end, min(max(begin, 0), _DAY_END - 1), taken, gap)
        # 営業時間の外の範囲を渡すと、探す側は1日全部を見る。範囲の外の枠はここで落とす
        return [
            c
            for c in found
            if (start := start_minutes(c)) is not None and first <= start and start + shown.minutes <= end
        ]

    edge = furthest(shown.last)
    end_shown = furthest([*shown.starts, *shown.last])
    origin = shown.origin
    if origin is not None and beyond(edge, origin):
        if not await between(end_shown, None, LINE_MINUTE_STEP):
            rest = await between(origin, end_shown, shown.minutes, from_far=True)
            return NextSlots(rest, end_shown, turned_back=bool(rest))
    else:
        ahead = [start for start in shown.starts if beyond(start, edge)]
        next_shown = (min if later else max)(ahead) if ahead else None
        if next_shown is not None and not (origin is not None and beyond(next_shown, origin) and beyond(origin, edge)):
            for gap in gaps[:2]:
                if found := await between(edge, next_shown, gap):
                    return NextSlots(found, edge)
        if origin is not None:
            edge = furthest(edge, origin)
    nothing_ahead = not any(beyond(start, edge) for start in shown.starts)
    for gap in gaps:
        # その先を1度も見せていなければ、残りが少ないときは、いちばん早い（遅い）枠を出す
        if found := await between(edge, None, gap, from_far=nothing_ahead and gap < shown.minutes):
            return NextSlots(found, edge)
    return NextSlots([], furthest(end_shown, edge))
