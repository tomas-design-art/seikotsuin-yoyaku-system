"""スマート予約候補スコアリングエンジン v2

設計思想:
- 候補は「時間帯 × 施術者」の組み合わせ
- 同一施術者からは最良1枠のみ採用 → 候補が自動分散
- ゴールデン枠: 前後の予約と連続ブロックになる枠を高評価
- 空白ペナルティ: 15〜30分の半端ギャップは強く減点
- スタッフバランス: 当日予約が少ないスタッフを優遇
"""
import logging
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import date, time, datetime, timedelta

from sqlalchemy import select, and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.practitioner import Practitioner
from app.models.practitioner_unavailable_time import PractitionerUnavailableTime
from app.models.reservation import Reservation
from app.services.booking_horizon import is_beyond_horizon
from app.services.business_hours import get_business_hours_for_date
from app.services.clinic_context import format_date_jp
from app.services.same_day_rule import (
    LINE_MINUTE_STEP,
    earliest_same_day_start_min,
    is_blocked_for_change,
    is_too_soon,
)
from app.utils.datetime_jst import now_jst
from app.services.conflict_detector import ACTIVE_STATUSES, check_conflict, find_own_bookings_in_the_way
from app.services.schedule_service import is_practitioner_working, get_practitioner_working_hours
from app.utils.datetime_jst import JST

logger = logging.getLogger(__name__)


def _to_jst_minutes(dt: datetime) -> int:
    """datetime を JST に変換してから分数(0時起点)を返す"""
    jst_dt = dt.astimezone(JST) if dt.tzinfo is not None else dt
    return jst_dt.hour * 60 + jst_dt.minute


# ── スコアリングウェイト ──
W_PROXIMITY = 8.0            # 希望時刻との近さ（1分あたり）
W_DAY_OFFSET = 800.0         # 日ズレペナルティ（1日あたり）

# 空白ペナルティ（強め）
PENALTY_GAP_15_30 = 80.0     # 15〜30分の半端ギャップ
PENALTY_GAP_30_PLUS = 120.0  # 30分超のガラ空き

# ゴールデン枠ボーナス
BONUS_ADJACENT_BEFORE = 100.0   # 前の予約にぴったりくっつく
BONUS_ADJACENT_AFTER = 80.0     # 後の予約にぴったりくっつく
BONUS_BOTH_ADJACENT = 200.0     # 前後両方にくっつく（連続ブロック完成）

# スタッフバランス
BONUS_LESS_LOADED = 40.0     # 当日予約が少ないスタッフへのボーナス（1件差あたり）

SLOT_INTERVAL = 5    # 5分刻みスキャン
MIN_CANDIDATE_SPREAD = 20  # 同一施術者の候補間は最低20分離す


@dataclass
class ScoredSlot:
    """スコア付き候補スロット"""
    date: date
    start_time: time
    end_time: time
    practitioner_id: int
    practitioner_name: str
    score: float
    label: str = field(init=False)

    def __post_init__(self) -> None:
        """患者に見せる1行。**組み立てはここ1箇所だけ。**

        以前は生成箇所が2つあり、日付が ISO（2026-09-09）で、担当者の書き方も
        「（時田）」と「（担当:時田）」で揃っていなかった。LINE は ISO 日付を
        自動でリンク化するので、候補一覧が青い文字だらけで読みにくかった
        （2026-09-08 実機で確認）。

        完了の文（確定・変更・取消）は、この行ではなく確認の文と同じ並びの1行で書く（line.py の _done_context）。
        """
        # 終了時刻は言わない（正解 D3・オーナー 2026-08-27「13:30〜、16:15〜…などが空いております」）
        self.label = (
            f"{format_date_jp(self.date)} "
            f"{self.start_time.strftime('%H:%M')}〜"
            f"（担当: {self.practitioner_name}）"
        )

    def to_dict(self) -> dict:
        return {
            "date": self.date.isoformat(),
            "start": self.start_time.strftime("%H:%M"),
            "end": self.end_time.strftime("%H:%M"),
            "start_time": self.start_time.strftime("%H:%M"),
            "end_time": self.end_time.strftime("%H:%M"),
            "practitioner_id": self.practitioner_id,
            "practitioner_name": self.practitioner_name,
            "label": self.label,
        }


@dataclass
class _DayInfo:
    """施術者の1日分キャッシュ"""
    practitioner: Practitioner
    is_working: bool
    reservations: list[tuple[int, int]] = field(default_factory=list)
    unavailable: list[tuple[int, int]] = field(default_factory=list)
    work_start: int | None = None   # 勤務開始（分）
    work_end: int | None = None     # 勤務終了（分）

    @property
    def load(self) -> int:
        """当日の予約件数"""
        return len(self.reservations)


# ─── 内部ヘルパー ───


async def _load_day_infos(
    db: AsyncSession,
    target_date: date,
    practitioners: list[Practitioner],
    exclude_reservation_id: int | None = None,
) -> list[_DayInfo]:
    """1日分の全施術者情報を一括ロード

    exclude_reservation_id: 予約の変更で、動かそうとしている予約そのもの。
    これを数えると「13:00〜14:00 を 13:30 へずらす」が自分とぶつかって
    埋まっている扱いになる（2026-09-28 実機）。
    """
    start_of_day = datetime.combine(target_date, time(0, 0), tzinfo=JST)
    end_of_day = datetime.combine(target_date, time(23, 59, 59), tzinfo=JST)
    infos: list[_DayInfo] = []

    for p in practitioners:
        working, _, _ = await is_practitioner_working(db, p.id, target_date)
        if not working:
            infos.append(_DayInfo(p, False))
            continue

        # 施術者個別の勤務時間を取得
        wh_start, wh_end = await get_practitioner_working_hours(db, p.id, target_date)
        work_start_min = None
        work_end_min = None
        if wh_start and wh_end:
            wsh, wsm = map(int, wh_start.split(":"))
            weh, wem = map(int, wh_end.split(":"))
            work_start_min = wsh * 60 + wsm
            work_end_min = weh * 60 + wem

        conditions = [
            Reservation.practitioner_id == p.id,
            Reservation.status.in_(ACTIVE_STATUSES),
            Reservation.start_time >= start_of_day,
            Reservation.start_time <= end_of_day,
        ]
        if exclude_reservation_id is not None:
            conditions.append(Reservation.id != exclude_reservation_id)
        res = await db.execute(
            select(Reservation).where(and_(*conditions)).order_by(Reservation.start_time)
        )
        reservations = []
        for r in res.scalars().all():
            s = _to_jst_minutes(r.start_time)
            e = _to_jst_minutes(r.end_time)
            reservations.append((s, e))

        ut_res = await db.execute(
            select(PractitionerUnavailableTime).where(
                and_(
                    PractitionerUnavailableTime.practitioner_id == p.id,
                    PractitionerUnavailableTime.date == target_date,
                )
            )
        )
        unavailable = []
        for ut in ut_res.scalars().all():
            sh, sm = map(int, ut.start_time.split(":"))
            eh, em = map(int, ut.end_time.split(":"))
            unavailable.append((sh * 60 + sm, eh * 60 + em))

        infos.append(_DayInfo(p, True, reservations, unavailable, work_start_min, work_end_min))

    return infos


async def _load_day_infos_beside_own(
    db: AsyncSession,
    target_date: date,
    practitioners: list[Practitioner],
    *,
    exclude_reservation_id: int | None,
    avoid_patient_id: int | None,
) -> list[_DayInfo]:
    """_load_day_infos に、患者さん自身の別の予約の時間を「どの施術者でも取れない時間」として足す。

    以前は施術者の空きだけを見ていたので、別の先生にご自身の予約がある時間を候補に出し、「はい」のあとで断っていた
    （変更では断らず、同じ時間の予約が2つできた）。二重の予約になる枠は、はじめから候補にしない。
    予約の変更（exclude_reservation_id あり）では、その予約の患者さんの別の予約を避ける。
    当日の件数（load）を変えないよう、予約ではなく取れない時間に足す。
    """
    infos = await _load_day_infos(db, target_date, practitioners, exclude_reservation_id=exclude_reservation_id)
    if avoid_patient_id is None and exclude_reservation_id is None:
        return infos
    day_start = datetime.combine(target_date, time(0, 0), tzinfo=JST)
    day_end = day_start + timedelta(days=1)
    own = [
        (
            _to_jst_minutes(r.start_time) if r.start_time > day_start else 0,
            _to_jst_minutes(r.end_time) if r.end_time < day_end else 24 * 60,
        )
        for r in await find_own_bookings_in_the_way(
            db, day_start, day_end, patient_id=avoid_patient_id, moving_reservation_id=exclude_reservation_id
        )
    ]
    for info in infos:
        info.unavailable.extend(own)
    return infos


def _is_slot_available(info: _DayInfo, s: int, e: int) -> bool:
    if not info.is_working:
        return False
    # 施術者個別の勤務時間外はブロック
    if info.work_start is not None and s < info.work_start:
        return False
    if info.work_end is not None and e > info.work_end:
        return False
    for us, ue in info.unavailable:
        if s < ue and e > us:
            return False
    for rs, re_ in info.reservations:
        if s < re_ and e > rs:
            return False
    return True


def _calc_gaps(
    info: _DayInfo, s: int, e: int, bh_start: int, bh_end: int,
) -> tuple[int, int]:
    """前後ギャップ（分）"""
    before_end = bh_start
    for rs, re_ in info.reservations:
        if re_ <= s:
            before_end = max(before_end, re_)
    gap_before = s - before_end

    after_start = bh_end
    for rs, re_ in info.reservations:
        if rs >= e:
            after_start = min(after_start, rs)
            break
    gap_after = after_start - e

    return max(gap_before, 0), max(gap_after, 0)


def _score(
    slot_start: int,
    desired_min: int,
    day_offset: int,
    gap_before: int,
    gap_after: int,
    load: int,
    max_load: int,
) -> float:
    """スロットスコア（高い = 良い）"""
    score = 0.0

    # ── 希望時刻との近さ ──
    score -= W_PROXIMITY * abs(slot_start - desired_min)
    score -= W_DAY_OFFSET * abs(day_offset)

    # ── ゴールデン枠: 前後にぴったりくっつく ──
    adj_before = (gap_before == 0)
    adj_after = (gap_after == 0)
    if adj_before and adj_after:
        score += BONUS_BOTH_ADJACENT
    elif adj_before:
        score += BONUS_ADJACENT_BEFORE
    elif adj_after:
        score += BONUS_ADJACENT_AFTER

    # ── 空白ペナルティ（強め）──
    for gap in (gap_before, gap_after):
        if 1 <= gap < 15:
            score -= PENALTY_GAP_15_30 * 0.5   # 短すぎるスキマ
        elif 15 <= gap <= 30:
            score -= PENALTY_GAP_15_30          # 使えない半端ギャップ
        elif gap > 30:
            score -= PENALTY_GAP_30_PLUS        # ガラ空き

    # ── スタッフバランス: 予約が少ない人を優遇 ──
    if max_load > 0:
        score += BONUS_LESS_LOADED * (max_load - load)

    return score


def _diversify(
    candidates: list[ScoredSlot],
    max_results: int,
) -> list[ScoredSlot]:
    """
    候補を多様化:
    - 同一施術者からは最良1枠のみ（同日内）
    - 十分候補が集まらなければ同一施術者2枠目も許容（ただし20分以上離れること）
    """
    result: list[ScoredSlot] = []
    # Pass 1: 施術者ごとに最良1枠
    seen_prac: set[tuple[str, int]] = set()  # (date_iso, prac_id)
    for c in candidates:
        key = (c.date.isoformat(), c.practitioner_id)
        if key not in seen_prac:
            seen_prac.add(key)
            result.append(c)
        if len(result) >= max_results:
            return result

    # Pass 2: まだ足りなければ2枠目を許容（20分以上離れていること）
    for c in candidates:
        if c in result:
            continue
        too_close = False
        for r in result:
            if (r.date == c.date and r.practitioner_id == c.practitioner_id):
                diff = abs(
                    (c.start_time.hour * 60 + c.start_time.minute)
                    - (r.start_time.hour * 60 + r.start_time.minute)
                )
                if diff < MIN_CANDIDATE_SPREAD:
                    too_close = True
                    break
        if not too_close:
            result.append(c)
        if len(result) >= max_results:
            return result

    return result


# ─── パブリック API ───


async def score_candidates(
    db: AsyncSession,
    target_date: date,
    desired_time: time,
    duration_minutes: int,
    practitioner_id: int | None = None,
    max_results: int = 3,
    search_days: int = 3,
) -> list[ScoredSlot]:
    """
    スマート候補スコアリング v2。

    - 5分刻みで全施術者を横断スキャン
    - ゴールデン枠 + 空白ペナルティ + スタッフバランス
    - 同一施術者は最良1枠のみ → 候補が自動分散
    """
    if practitioner_id:
        prac_q = await db.execute(
            select(Practitioner).where(
                Practitioner.id == practitioner_id,
                Practitioner.bookable(),
            )
        )
    else:
        prac_q = await db.execute(
            select(Practitioner)
            .where(Practitioner.bookable())
            .order_by(Practitioner.display_order)
        )
    practitioners = list(prac_q.scalars().all())
    if not practitioners:
        return []

    desired_min = desired_time.hour * 60 + desired_time.minute
    today = datetime.now(JST).date()
    all_candidates: list[ScoredSlot] = []

    for idx in range(search_days * 2 + 1):
        if idx == 0:
            check_date = target_date
            day_offset = 0
        elif idx % 2 == 1:
            day_offset = (idx + 1) // 2
            check_date = target_date + timedelta(days=day_offset)
        else:
            day_offset = -(idx // 2)
            check_date = target_date + timedelta(days=day_offset)

        if check_date < today:
            continue

        bh = await get_business_hours_for_date(db, check_date)
        if not bh.is_open:
            continue
        bh_start, bh_end = bh.to_minutes()

        day_infos = await _load_day_infos(db, check_date, practitioners)
        max_load = max((di.load for di in day_infos if di.is_working), default=0)

        slot = bh_start
        while slot + duration_minutes <= bh_end:
            slot_end = slot + duration_minutes

            for info in day_infos:
                if not _is_slot_available(info, slot, slot_end):
                    continue

                gb, ga = _calc_gaps(info, slot, slot_end, bh_start, bh_end)
                sc = _score(
                    slot, desired_min, day_offset,
                    gb, ga, info.load, max_load,
                )

                st = time(slot // 60, slot % 60)
                et = time(slot_end // 60, slot_end % 60)
                all_candidates.append(ScoredSlot(
                    check_date, st, et,
                    info.practitioner.id, info.practitioner.name,
                    sc,
                ))

            slot += SLOT_INTERVAL

    all_candidates.sort(key=lambda c: c.score, reverse=True)
    return _diversify(all_candidates, max_results)


async def find_best_practitioner(
    db: AsyncSession,
    target_date: date,
    start_time: time,
    duration_minutes: int,
    prefer_director: bool = False,
    practitioner_id: int | None = None,
    exclude_reservation_id: int | None = None,
    avoid_patient_id: int | None = None,
) -> tuple[Practitioner | None, datetime, datetime, int, int]:
    """
    指定スロットで最適な施術者を選択。
    ギャップ最小化 + スタッフバランス考慮。
    DB直接問合せによる最終安全チェック付き。
    avoid_patient_id を渡すと、その患者さん自身の予約と重なる時間は誰の枠も選ばない（LINE の自動予約）。
    Returns: (practitioner, start_dt, end_dt, gap_before_minutes, gap_after_minutes)
    """
    start_dt = datetime.combine(target_date, start_time, tzinfo=JST)
    end_dt = start_dt + timedelta(minutes=duration_minutes)

    practitioner_query = select(Practitioner).where(Practitioner.bookable())
    if practitioner_id is not None:
        practitioner_query = practitioner_query.where(Practitioner.id == practitioner_id)
    prac_q = await db.execute(practitioner_query.order_by(Practitioner.display_order))
    practitioners = list(prac_q.scalars().all())
    if not practitioners:
        return None, start_dt, end_dt, 0, 0

    bh = await get_business_hours_for_date(db, target_date)
    if not bh.is_open:
        return None, start_dt, end_dt, 0, 0
    bh_start, bh_end = bh.to_minutes()

    slot_start = start_time.hour * 60 + start_time.minute
    slot_end = slot_start + duration_minutes

    if slot_start < bh_start or slot_end > bh_end:
        return None, start_dt, end_dt, 0, 0

    day_infos = await _load_day_infos_beside_own(
        db,
        target_date,
        practitioners,
        exclude_reservation_id=exclude_reservation_id,
        avoid_patient_id=avoid_patient_id,
    )
    max_load = max((di.load for di in day_infos if di.is_working), default=0)

    ranked_candidates: list[tuple[float, Practitioner, int, int]] = []

    for info in day_infos:
        if not _is_slot_available(info, slot_start, slot_end):
            continue
        gb, ga = _calc_gaps(info, slot_start, slot_end, bh_start, bh_end)
        sc = _score(slot_start, slot_start, 0, gb, ga, info.load, max_load)
        ranked_candidates.append((sc, info.practitioner, gb, ga))

    if prefer_director:
        # 院長 (role == "院長") を最優先、その中でスコア順。それ以外はスコア順
        ranked_candidates.sort(key=lambda item: (item[1].role == "院長", item[0]), reverse=True)
    else:
        ranked_candidates.sort(key=lambda item: item[0], reverse=True)

    # ── DB直接問合せによる最終安全チェック ──
    for _, candidate_prac, gap_before, gap_after in ranked_candidates:
        conflicts = await check_conflict(
            db, candidate_prac.id, start_dt, end_dt, exclude_reservation_id=exclude_reservation_id
        )
        if conflicts:
            logger.warning(
                "slot_scorer safety net caught conflict! prac=%s slot=%s-%s conflicts=%d",
                candidate_prac.id, start_dt, end_dt, len(conflicts),
            )
            continue
        return candidate_prac, start_dt, end_dt, gap_before, gap_after

    return None, start_dt, end_dt, 0, 0


async def find_best_practitioner_for_line(
    db: AsyncSession,
    target_date: date,
    start_time: time,
    duration_minutes: int,
    prefer_director: bool = False,
    practitioner_id: int | None = None,
    exclude_reservation_id: int | None = None,
    current_start: datetime | None = None,
    announced_at: datetime | None = None,
    avoid_patient_id: int | None = None,
) -> tuple[Practitioner | None, datetime, datetime, int, int]:
    """LINE の自動予約が「言われた時刻ちょうど」を確かめる入り口（正解 A11）。

    announced_at は、その開始をすでに案内していた時刻。案内した開始のまま施術時間だけ言い直されたとき（正解 D16・
    CD18）は、案内した時刻から15分あれば受ける（言い直しの返事の時刻では数え直さない・CD29）。

    今日の、受け取った時刻の15分後より前に始まる時刻（すでに過ぎた時刻を含む）は、空いていても
    担当なし（None）を返す。呼び出し側は、これまでの「取れない」と同じ流れで候補を出す。
    LINE 以外（HP予約・Web チャット）は find_best_practitioner をそのまま使い、変えない。

    current_start は、いま動かそうとしている予約の開始（変更のとき）。同じ時刻・後ろへ遅らせる
    時刻には15分の決まりを当てない（メニューや担当だけの変更を止めないため）。
    """
    start_dt = datetime.combine(target_date, start_time, tzinfo=JST)
    now = now_jst()
    blocked = (
        is_blocked_for_change(start_dt, current_start, now)
        if current_start is not None
        else is_too_soon(start_dt, announced_at or now)
    )
    if announced_at is not None and start_dt <= now:
        blocked = True
    if blocked:
        return None, start_dt, start_dt + timedelta(minutes=duration_minutes), 0, 0
    return await find_best_practitioner(
        db,
        target_date,
        start_time,
        duration_minutes,
        prefer_director=prefer_director,
        practitioner_id=practitioner_id,
        exclude_reservation_id=exclude_reservation_id,
        avoid_patient_id=avoid_patient_id,
    )


def _free_blocks(
    info: _DayInfo, window_start: int, window_end: int,
) -> list[tuple[int, int]]:
    """指定ウィンドウ内での施術者の連続空きブロック（分）を返す。"""
    lo, hi = window_start, window_end
    if info.work_start is not None:
        lo = max(lo, info.work_start)
    if info.work_end is not None:
        hi = min(hi, info.work_end)
    if lo >= hi:
        return []
    busy = sorted(info.reservations + info.unavailable)
    blocks: list[tuple[int, int]] = []
    cur = lo
    for bs, be in busy:
        if be <= cur or bs >= hi:
            continue
        bs_c = max(bs, lo)
        if bs_c > cur:
            blocks.append((cur, bs_c))
        cur = max(cur, min(be, hi))
    if cur < hi:
        blocks.append((cur, hi))
    return blocks


async def build_same_day_candidates(
    db: AsyncSession,
    target_date: date,
    desired_time: time,
    duration_minutes: int,
    preferred_practitioner_id: int | None = None,
    window_start_min: int | None = None,
    window_end_min: int | None = None,
    max_results: int = 3,
    preferred_first: bool = False,
    exclude_reservation_id: int | None = None,
    only_preferred: bool = False,
    avoid_patient_id: int | None = None,
    avoid_starts_min: Collection[int] = (),
    avoid_starts_gap: int = 0,
) -> list[ScoredSlot]:
    """その日の空きを、時間帯を散らして提示順に返す。

    avoid_patient_id を渡すと、その患者さん自身の予約と重なる枠を出さない。

    avoid_starts_min を渡すと、その開始（すでに見せた候補）から avoid_starts_gap 分より近い開始を出さない（正解 Q39）。

    only_preferred=True なら希望担当の枠だけ（指名・正解 D8・CD48）。足りなくても他の担当で補わない。

    preferred_first=True なら希望担当の枠を先頭に並べる（新規予約の候補・空きの質問）。
    既定は時刻順（予約変更の交渉など、早い順に意味がある経路）。

    担当指定は「探索の入口」ではなく候補集合の絞り込みとして扱う。
    希望担当がいればその人の枠で先に埋め、足りない分だけ他の担当で補う。

    以前は「希望担当あり＝その担当の枠を時間帯で散らす」「希望担当なし＝各担当の
    最速枠を1つずつ」という別々のアルゴリズムに分かれていた。そのため担当を
    指定しない患者には候補が出勤人数ぶんしか出ず、その日の実際の空きと
    合わない案内になっていた（2026-08-26 に実機で確認）。
    """
    prac_q = await db.execute(
        select(Practitioner)
        .where(Practitioner.bookable())
        .order_by(Practitioner.display_order)
    )
    practitioners = list(prac_q.scalars().all())
    if not practitioners:
        return []

    bh = await get_business_hours_for_date(db, target_date)
    if not bh.is_open:
        return []
    bh_start, bh_end = bh.to_minutes()

    ws = bh_start if window_start_min is None else max(window_start_min, bh_start)
    we = bh_end if window_end_min is None else min(window_end_min, bh_end)
    if ws >= we:
        ws, we = bh_start, bh_end

    # 今日の分は、すでに過ぎた時刻も、受け取った時刻の15分後より前の時刻も案内しない。
    # 23時台に「本日13:30ならご案内できます」と、10時間前の枠を出した（2026-09-04 実機）。
    # 今日の予約は15分後から（正解 A11・オーナー 2026-12-19）。下限は same_day_rule の1か所だけで決める。
    now = now_jst()
    if target_date == now.date():
        ws = max(ws, earliest_same_day_start_min(now))
        if ws + duration_minutes > we:
            return []
    # 開始は候補の刻みにそろえる。今の予約が 10:01 開始のときの「もっと遅い時間に」で、11:01 のような枠を出さない
    ws = _ceil_step(ws)

    desired_min = min(max(desired_time.hour * 60 + desired_time.minute, ws), we)

    day_infos = await _load_day_infos_beside_own(
        db,
        target_date,
        practitioners,
        exclude_reservation_id=exclude_reservation_id,
        avoid_patient_id=avoid_patient_id,
    )
    working = [info for info in day_infos if info.is_working]
    if not working:
        return []

    # 開始時刻ごとに「その時刻に空いている施術者」を集める。
    free_at: dict[int, list[_DayInfo]] = {}
    slot = ws
    while slot + duration_minutes <= we:
        available = [info for info in working if _is_slot_available(info, slot, slot + duration_minutes)]
        if available and not any(abs(slot - shown) < avoid_starts_gap for shown in avoid_starts_min):
            free_at[slot] = available
        slot += SLOT_INTERVAL
    if not free_at:
        return []

    def _pick_practitioner(candidates: list[_DayInfo]) -> _DayInfo:
        """同じ時刻に複数人空いていたら、当日の予約が少ない人を優先する。"""
        if preferred_practitioner_id:
            for info in candidates:
                if info.practitioner.id == preferred_practitioner_id:
                    return info
        return sorted(
            candidates,
            key=lambda info: (info.load, getattr(info.practitioner, "display_order", 0) or 0),
        )[0]

    starts = sorted(free_at)
    # 希望時刻以降を優先し、足りなければ希望時刻より近い順に前へ広げる。
    ordered_starts = [s for s in starts if s >= desired_min] + [
        s for s in starts if s < desired_min
    ][::-1]

    chosen: list[int] = []
    results: list[ScoredSlot] = []

    def _collect(only_preferred: bool) -> None:
        for start in ordered_starts:
            if len(results) >= max_results:
                return
            # 提示が固まらないよう、施術時間ぶんは間隔をあける。
            if any(abs(start - taken) < duration_minutes for taken in chosen):
                continue
            available = free_at[start]
            if only_preferred:
                available = [
                    info for info in available if info.practitioner.id == preferred_practitioner_id
                ]
                if not available:
                    continue
            info = _pick_practitioner(available)
            end = start + duration_minutes
            st = time(start // 60, start % 60)
            et = time(end // 60, end % 60)
            results.append(ScoredSlot(
                target_date, st, et,
                info.practitioner.id, info.practitioner.name, 0.0,
            ))
            chosen.append(start)

    # 希望担当の枠で先に埋め、埋まりきらなければ他の担当でも探す。
    if preferred_practitioner_id:
        _collect(only_preferred=True)
    if not (only_preferred and preferred_practitioner_id):
        _collect(only_preferred=False)

    if preferred_first and preferred_practitioner_id:
        # 希望担当（いつもの担当・名指しの担当）の枠を先頭に、その中は時刻順。
        # 全体を時刻順に並べ直すと、先に集めた希望担当の枠が他の担当の朝の枠より
        # 後ろに回る（2026-09-16 実機: いつもの時田が3番目だった）。
        results.sort(
            key=lambda candidate: (
                candidate.practitioner_id != preferred_practitioner_id,
                candidate.start_time.hour,
                candidate.start_time.minute,
            )
        )
    else:
        # 既定は時刻順。予約変更の「もっと早く／遅く」は早い順の先頭1件を使うので、
        # ここを変えると提示する枠そのものが変わる。
        results.sort(key=lambda candidate: (candidate.start_time.hour, candidate.start_time.minute))
    return results[:max_results]


@dataclass
class FitOption:
    """言われた施術時間が収まらないときに、収まる施術時間で案内できる1枠（正解 D16・D17）。

    開始時刻・施術時間（分）はプログラムが空きから決める。AI は決めない。
    """

    date: date
    practitioner_id: int
    practitioner_name: str
    start_min: int
    run_minutes: int  # 開始から次のふさがり（予約・止めている時間・勤務終了・閉院）までの空き
    minutes: int  # 案内する施術時間（5分刻みに切り捨て・言われた分数まで）
    shortened: bool  # 言われた分数より短い
    kind: str = ""  # 今日のうちの案内の種類（正解 D18）：a=同じ担当の短縮 b=別の担当の同じ分数 c=同じ担当の後ろの枠

    def to_candidate(self) -> dict:
        """候補ボタン・確認に使う形。ScoredSlot.to_dict と同じ項目に、施術時間を足す。"""
        end_min = self.start_min + self.minutes
        slot = ScoredSlot(
            self.date,
            time(self.start_min // 60, self.start_min % 60),
            time(end_min // 60, end_min % 60),
            self.practitioner_id,
            self.practitioner_name,
            0.0,
        )
        candidate = {**slot.to_dict(), "duration_minutes": self.minutes, "shortened": self.shortened}
        if self.kind:
            candidate["kind"] = self.kind
        return candidate


def _ceil_step(value: int, step: int = LINE_MINUTE_STEP) -> int:
    return -(-value // step) * step


def _floor_step(value: int, step: int = LINE_MINUTE_STEP) -> int:
    return value // step * step


async def build_fit_options(
    db: AsyncSession,
    target_date: date,
    origin_min: int,
    *,
    base_minutes: int,
    min_minutes: int,
    preferred_practitioner_id: int | None = None,
    only_preferred: bool = False,
    exact_start: bool = False,
    max_results: int = 3,
    exclude_reservation_id: int | None = None,
    avoid_patient_id: int | None = None,
) -> list[FitOption]:
    """起点以降で、施術者ごとに「最初に収まる開始」と、そこに収まる施術時間を返す（正解 D16・D17・CD34・CD36）。

    - 施術者ごとに、起点（今日は受け取りの15分後の最早の開始より前にしない・A11）から数えて、空きが
      min_minutes 以上ある最初の開始を探す。次の予約・止めている時間（D15・枠オサエ/時間休/休暇）・
      勤務終了・閉院のどれか早いものまでを空きとして数える（予約と同じ扱い）。
    - 空きが base_minutes 以上なら言われた施術時間のまま（短縮なし）。足りなければ、5分刻みに切り捨てた
      収まる最長（min_minutes 以上）。
    - exact_start=True なら起点ちょうどだけを見る（D16：最早の開始に収まるか）。
    - only_preferred=True なら希望の担当だけ（指名・A4・D8）。そうでなければ希望の担当を先頭に、ほかの
      担当も並べる（D2・CD32）。並びは 希望の担当 → 開始時刻。
    """
    query = select(Practitioner).where(Practitioner.bookable())
    if only_preferred and preferred_practitioner_id:
        query = query.where(Practitioner.id == preferred_practitioner_id)
    practitioners = list((await db.execute(query.order_by(Practitioner.display_order))).scalars().all())
    if not practitioners or base_minutes <= 0 or min_minutes <= 0:
        return []
    bh = await get_business_hours_for_date(db, target_date)
    if not bh.is_open:
        return []
    bh_start, bh_end = bh.to_minutes()

    lower = max(origin_min, bh_start)
    now = now_jst()
    if target_date == now.date():
        lower = max(lower, earliest_same_day_start_min(now))
    lower = _ceil_step(lower)

    options: list[FitOption] = []
    for info in await _load_day_infos_beside_own(
        db,
        target_date,
        practitioners,
        exclude_reservation_id=exclude_reservation_id,
        avoid_patient_id=avoid_patient_id,
    ):
        if not info.is_working:
            continue
        for block_start, block_end in _free_blocks(info, bh_start, bh_end):
            if exact_start:
                if not (block_start <= lower < block_end):
                    continue
                start = lower
            else:
                start = _ceil_step(max(block_start, lower))
            run = block_end - start
            if start >= block_end or run < min_minutes:
                continue
            if run >= base_minutes:
                minutes, shortened = base_minutes, False
            else:
                minutes, shortened = max(_floor_step(run), min_minutes), True
            options.append(
                FitOption(
                    target_date, info.practitioner.id, info.practitioner.name, start, run, minutes, shortened
                )
            )
            break

    options.sort(key=lambda o: (o.practitioner_id != preferred_practitioner_id, o.start_min, o.practitioner_id))
    return options[:max_results]


async def build_longest_openings(
    db: AsyncSession,
    target_date: date,
    practitioner_id: int | None,
    *,
    max_minutes: int,
    min_minutes: int,
    window_start_min: int | None = None,
    window_end_min: int | None = None,
    max_results: int = 3,
    exclude_reservation_id: int | None = None,
    avoid_patient_id: int | None = None,
) -> list[FitOption]:
    """その日・その担当（None ならどの担当でも）の空き枠を、長く取れる順（同じ長さなら早い順）に返す（正解 D21・D22）。

    空きの数え方は build_fit_options と同じ（次の予約・止めている時間・勤務終了・閉院まで。今日は最早の開始より前にしない）。
    施術時間は5分刻みに切り捨てた空きで、max_minutes まで。min_minutes に足りない空きは出さない。
    window は言われた時間帯（始まりと終わり）。その中に収まる分だけを数える（ほかの候補の探し方と同じ）。
    """
    query = select(Practitioner).where(Practitioner.bookable())
    if practitioner_id is not None:
        query = query.where(Practitioner.id == practitioner_id)
    practitioners = list((await db.execute(query)).scalars().all())
    if not practitioners or max_minutes < min_minutes or min_minutes <= 0:
        return []
    bh = await get_business_hours_for_date(db, target_date)
    if not bh.is_open:
        return []
    bh_start, bh_end = bh.to_minutes()
    lower = max(bh_start, window_start_min or 0)
    now = now_jst()
    if target_date == now.date():
        lower = max(lower, earliest_same_day_start_min(now))

    options: list[FitOption] = []
    for info in await _load_day_infos_beside_own(
        db,
        target_date,
        practitioners,
        exclude_reservation_id=exclude_reservation_id,
        avoid_patient_id=avoid_patient_id,
    ):
        if not info.is_working:
            continue
        for block_start, block_end in _free_blocks(info, bh_start, bh_end):
            start = _ceil_step(max(block_start, lower))
            run = (block_end if window_end_min is None else min(block_end, window_end_min)) - start
            minutes = min(max_minutes, _floor_step(run))
            if minutes < min_minutes:
                continue
            options.append(
                FitOption(
                    target_date,
                    info.practitioner.id,
                    info.practitioner.name,
                    start,
                    run,
                    minutes,
                    minutes < max_minutes,
                )
            )
    options.sort(key=lambda o: (-o.minutes, o.start_min))
    return options[:max_results]


async def build_today_options(
    db: AsyncSession,
    target_date: date,
    origin_min: int,
    *,
    duration: int,
    min_minutes: int,
    preferred_practitioner_id: int | None = None,
    named: bool = False,
    allow_shorten: bool = True,
    max_results: int = 3,
    exclude_reservation_id: int | None = None,
    avoid_patient_id: int | None = None,
) -> list[FitOption]:
    """今日の予約で、言われた時刻・施術時間が取れないとき、今日のうちに取れる形を集める（正解 D18・CD47・CD48）。

    - a 同じ担当：起点以降で最初に収まる空きの短縮（言われた分数より短い・5分刻みに切り捨て・下限以上）
    - c 同じ担当：起点以降で、言われた施術時間がそのまま収まる最初の枠（今日の後ろの枠）。a と同じ開始になる
      ときは、言われた施術時間のままの c だけ（短縮は要らない）
    - b 別の担当：言われた施術時間がそのまま収まる、いちばん早い枠。担当を指名しているとき（named）は出さない（A4・D8）
    起点は、今日の最早の開始（受け取りの15分後・A11）より前にしない。短縮を出さないとき（allow_shorten=False：
    初回・保険診療・時間が決まっているメニュー・収まる分数が下限未満。CD39・CD45）は a を作らない。
    並びは D2：同じ担当の枠（時刻順）→ 別の担当。担当の希望が無いときは、全員を同じ扱いで時刻順。
    どれも今日の1日だけ。明日以降は探さない（D18）。
    exclude_reservation_id は予約の変更（F13）で、動かそうとしている予約そのもの。自分の枠を空きとして数える。
    """
    practitioners = list(
        (
            await db.execute(
                select(Practitioner).where(Practitioner.bookable()).order_by(Practitioner.display_order)
            )
        ).scalars().all()
    )
    if not practitioners or duration <= 0 or min_minutes <= 0:
        return []
    bh = await get_business_hours_for_date(db, target_date)
    if not bh.is_open:
        return []
    bh_start, bh_end = bh.to_minutes()
    floor = bh_start
    now = now_jst()
    if target_date == now.date():
        floor = max(floor, earliest_same_day_start_min(now))

    infos = [
        info
        for info in await _load_day_infos_beside_own(
            db,
            target_date,
            practitioners,
            exclude_reservation_id=exclude_reservation_id,
            avoid_patient_id=avoid_patient_id,
        )
        if info.is_working
    ]

    def _first_fits(info: _DayInfo, lower: int) -> tuple[FitOption | None, FitOption | None]:
        """起点以降で最初に収まる空き（短縮のことも）と、言われた施術時間がそのまま収まる最初の枠。"""
        first_fit: FitOption | None = None
        first_full: FitOption | None = None
        for block_start, block_end in _free_blocks(info, bh_start, bh_end):
            start = _ceil_step(max(block_start, lower))
            run = block_end - start
            if start >= block_end or run < min_minutes:
                continue
            if run >= duration:
                option = FitOption(
                    target_date, info.practitioner.id, info.practitioner.name, start, run, duration, False
                )
                first_fit = first_fit or option
                first_full = option
                break
            if first_fit is None:
                minutes = max(_floor_step(run), min_minutes)
                first_fit = FitOption(
                    target_date, info.practitioner.id, info.practitioner.name, start, run, minutes, True
                )
        return first_fit, first_full

    def _collect(lower: int) -> list[FitOption]:
        same: list[FitOption] = []
        others: list[FitOption] = []
        for info in infos:
            is_same = preferred_practitioner_id is None or info.practitioner.id == preferred_practitioner_id
            first_fit, first_full = _first_fits(info, lower)
            if is_same:
                if first_fit is not None and first_fit.shortened and allow_shorten:
                    same.append(replace(first_fit, kind="a"))
                if first_full is not None:
                    same.append(replace(first_full, kind="c"))
            elif not named and first_full is not None:
                others.append(replace(first_full, kind="b"))
        same.sort(key=lambda o: (o.start_min, o.practitioner_id))
        others.sort(key=lambda o: (o.start_min, o.practitioner_id))
        return same + others[:1]

    lower = _ceil_step(max(origin_min, floor))
    options = _collect(lower)
    if not options and lower > _ceil_step(floor):
        # 言われた時刻より後ろに何も無い（閉院間際・営業が終わったあとの時刻）。今日のうちの空きを、最早から探す
        options = _collect(_ceil_step(floor))
    return options[:max_results]


async def build_candidates_over_days(
    db: AsyncSession,
    start_date: date,
    desired_time: time,
    duration_minutes: int,
    *,
    preferred_practitioner_id: int | None = None,
    window_start_min: int | None = None,
    window_end_min: int | None = None,
    exclude_dates: set[str] | None = None,
    exclude_weekdays: set[int] | None = None,
    max_results: int = 3,
    search_days: int = 1,
    preferred_first: bool = False,
    exclude_reservation_id: int | None = None,
    only_preferred: bool = False,
    avoid_patient_id: int | None = None,
    avoid_starts_min: Collection[int] = (),
    avoid_starts_gap: int = 0,
) -> list[ScoredSlot]:
    """希望条件（時間帯・除外日）を守ったまま、当日から順に候補を集める。

    先の日へ広げるのは、LINE で受ける最後の日まで（正解 D20・CD64）。start_date そのものは止めない
    （もう先の日に入っている予約の、同じ日の中の変更の候補に使う）。
    """
    exclude_dates = exclude_dates or set()
    exclude_weekdays = exclude_weekdays or set()
    results: list[ScoredSlot] = []

    for offset in range(max(search_days, 1)):
        target_date = start_date + timedelta(days=offset)
        if offset and is_beyond_horizon(target_date):
            break
        if target_date.isoformat() in exclude_dates or target_date.weekday() in exclude_weekdays:
            continue
        day_results = await build_same_day_candidates(
            db,
            target_date,
            desired_time,
            duration_minutes,
            preferred_practitioner_id=preferred_practitioner_id,
            window_start_min=window_start_min,
            window_end_min=window_end_min,
            max_results=max_results - len(results),
            preferred_first=preferred_first,
            exclude_reservation_id=exclude_reservation_id,
            only_preferred=only_preferred,
            avoid_patient_id=avoid_patient_id,
            avoid_starts_min=avoid_starts_min,
            avoid_starts_gap=avoid_starts_gap,
        )
        results.extend(day_results)
        if len(results) >= max_results:
            break

    return results[:max_results]


def _format_minutes(value: int) -> str:
    return f"{value // 60:02d}:{value % 60:02d}"


async def build_day_availability_summary(
    db: AsyncSession,
    target_date: date,
    duration_minutes: int,
    *,
    window_start_min: int | None = None,
    window_end_min: int | None = None,
    min_short_gap_minutes: int = 20,
    avoid_patient_id: int | None = None,
) -> dict:
    """その日の空き全体像を返す。avoid_patient_id は、その患者さん自身の予約の時間を空きに数えない（CD58）。

    候補を数件渡すだけだと、LLMは「他にどこが空いているか」を知らないため
    列挙する以外の応対ができない（「夕方も広く空いております」も
    「ご希望の時間帯はありますか」も、言うための材料が無い）。
    提示するか尋ねるかをLLMが選べるよう、その日の空きを確定事実として渡す。
    """
    prac_q = await db.execute(
        select(Practitioner)
        .where(Practitioner.bookable())
        .order_by(Practitioner.display_order)
    )
    practitioners = list(prac_q.scalars().all())
    if not practitioners:
        return {"date": target_date.isoformat(), "practitioners": []}

    bh = await get_business_hours_for_date(db, target_date)
    if not bh.is_open:
        return {"date": target_date.isoformat(), "closed": True, "practitioners": []}
    bh_start, bh_end = bh.to_minutes()

    ws = bh_start if window_start_min is None else max(window_start_min, bh_start)
    we = bh_end if window_end_min is None else min(window_end_min, bh_end)
    if ws >= we:
        ws, we = bh_start, bh_end

    # 今日は、案内してよい最早の開始（受け取った時刻の15分後）から先だけを渡す。
    # 渡さないと「10時から空いています」と、過ぎた・近すぎる時刻をAIが言う余地が残る（正解 A11）。
    now = now_jst()
    if target_date == now.date():
        ws = max(ws, earliest_same_day_start_min(now))

    day_infos = await _load_day_infos_beside_own(
        db, target_date, practitioners, exclude_reservation_id=None, avoid_patient_id=avoid_patient_id
    )
    summary: list[dict] = []
    for info in day_infos:
        if not info.is_working:
            # 出勤していない事実も渡す。「満席」と「不在」を取り違えさせないため。
            summary.append({"practitioner": info.practitioner.name, "working": False})
            continue
        open_blocks: list[str] = []
        short_blocks: list[str] = []
        for start, end in _free_blocks(info, ws, we):
            length = end - start
            label = f"{_format_minutes(start)}〜{_format_minutes(end)}"
            if length >= duration_minutes:
                open_blocks.append(label)
            elif length >= min_short_gap_minutes:
                short_blocks.append(f"{label}({length}分)")
        summary.append(
            {
                "practitioner": info.practitioner.name,
                "working": True,
                "working_hours": (
                    f"{_format_minutes(info.work_start)}〜{_format_minutes(info.work_end)}"
                    if info.work_start is not None and info.work_end is not None
                    else f"{_format_minutes(bh_start)}〜{_format_minutes(bh_end)}"
                ),
                "open_blocks": open_blocks,
                "shorter_than_requested": short_blocks,
            }
        )

    return {
        "date": target_date.isoformat(),
        "business_hours": f"{_format_minutes(bh_start)}〜{_format_minutes(bh_end)}",
        "requested_duration_minutes": duration_minutes,
        "practitioners": summary,
    }
