"""LINE の自動予約で「今日の予約は受け取った時刻の15分後から」を決める唯一の場所（正解 A11）。

オーナーの判断（2026-12-19）：今日の予約は、その LINE を受け取った時刻の15分後から始まる枠だけを
案内し、取る（例：10:15 に受け取ったら 10:30〜）。15分後より前に始まる枠は、空いていても案内しない・
取らない。理由は、いきなりの予約だとスタッフが気づかずに驚くことがあるため。

この規則を使うのは **LINE の自動予約の道だけ**。スタッフの予約表（電話・来院）・ホットペッパーの
取り込み・ホームページの予約・Web の予約チャットは変えない（Claude Code が決めたこと CD28）。
そのため、下の関数は services 層の予約作成（create_reservation）には入れず、LINE の候補づくり・
言われた時刻の受け口・確定の直前だけから呼ぶ。

Claude Code が決めたこと（CD19・CD31・CD33）：
- 15分を数える基準は、その LINE を受け取った時刻（now_jst() が受信箱の処理の間は受信の時刻を返す。
  遅れすぎた1通と、受信箱を通らない経路は、返事を作る時刻）。秒は見ない（分に切り捨てる）。
- 候補づくりの最早の開始は「分＋15」を5分刻みに切り上げる（10:07 → 10:25、10:15 → 10:30）。
- 患者が言った時刻をそのまま受けるかは、5分刻みにせず「分＋15 以上なら可」（10:15 受信で 10:32 は可）。
- 確定（「はい」）の時点では、案内した開始がまだ過ぎていないことと、案内を出した時刻から数えて
  15分以上あったことを確かめる。「はい」の時刻では数え直さない。
- 今日の予約を前倒しする変更にも当てる。開始を動かさない変更・後ろへ遅らせる変更・取消には当てない。
"""
from __future__ import annotations

from datetime import datetime

from app.utils.datetime_jst import JST, now_jst

# 今日の予約を受け取った時刻から何分後より前の開始を取らないか。ここ1か所だけで持つ。
SAME_DAY_LEAD_MINUTES = 15

# LINE の自動予約が候補を出す・施術時間を受ける分の刻み（Claude Code が決めたこと CD43）。
LINE_MINUTE_STEP = 5


def _floor_minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _in_jst(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=JST)
    return moment.astimezone(JST)


def earliest_same_day_start_min(now: datetime | None = None) -> int:
    """今日の候補の最早の開始（0時からの分）。受け取った時刻の15分後を5分刻みに切り上げる。"""
    moment = _in_jst(now or now_jst())
    minutes = moment.hour * 60 + moment.minute + SAME_DAY_LEAD_MINUTES
    return -(-minutes // LINE_MINUTE_STEP) * LINE_MINUTE_STEP


def format_earliest_start(now: datetime | None = None) -> str:
    """最早の開始を「10:30」の形で。日をまたぐ（24:00 以後）ときは空文字。"""
    minutes = earliest_same_day_start_min(now)
    if minutes >= 24 * 60:
        return ""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def is_too_soon(start: datetime, now: datetime | None = None) -> bool:
    """今日の開始が、受け取った時刻の15分後より前（すでに過ぎた時刻も含む）か。

    今日以外の日は False（明日以降は従来どおり）。5分刻みにはしない（10:32 は 10:15 受信で可）。
    """
    moment = _floor_minute(_in_jst(now or now_jst()))
    begin = _in_jst(start)
    if begin.date() != moment.date():
        return False
    return (begin - moment).total_seconds() < SAME_DAY_LEAD_MINUTES * 60


def is_already_started(start: datetime, now: datetime | None = None) -> bool:
    """今日の開始が、いま（分まで）を過ぎている・いまちょうどか。今日以外は False。"""
    moment = _floor_minute(_in_jst(now or now_jst()))
    begin = _in_jst(start)
    if begin.date() != moment.date():
        return False
    return begin <= moment


def is_blocked_for_change(new_start: datetime, old_start: datetime, now: datetime | None = None) -> bool:
    """今日の予約を動かす変更を止めるか（CD33）。

    前倒し（いまの開始より早く）なら15分のルールを当てる。開始が同じ（メニュー・担当・施術時間だけの
    変更）なら当てない。後ろへ遅らせる変更は、すでに過ぎた時刻へ動かすときだけ止める（A7）。
    """
    if new_start == old_start:
        return False
    if new_start < old_start:
        return is_too_soon(new_start, now)
    return is_already_started(new_start, now)


class SameDayLeadError(ValueError):
    """確定の直前に、今日の開始が近すぎる（過ぎた）と分かった。確定せず、案内し直す（CD29）。"""


def assert_start_allowed_at_confirm(
    start: datetime,
    now: datetime | None = None,
    announced_at: datetime | None = None,
) -> None:
    """「はい」で確定する直前の検算（CD31）。services 層ではなく LINE の確定の直前だけで呼ぶ。

    - 開始がすでに過ぎている（案内したあと、返事が遅れた）なら確定しない（A7）。
    - 案内を出した時刻から数えて、開始まで15分なかったなら確定しない（A11）。
      「はい」が届いた時刻では数え直さない（案内した最早の枠が、毎回使えなくなるため）。
      案内の時刻が分からないとき（古い会話の状態）は、この2つ目は見ない。1つ目の「過ぎていない」だけ。
    """
    if is_already_started(start, now):
        raise SameDayLeadError("開始がすでに過ぎている")
    if announced_at is not None and is_too_soon(start, announced_at):
        raise SameDayLeadError("案内した時刻から15分以上あいていない")


def assert_change_allowed_at_confirm(
    new_start: datetime,
    old_start: datetime,
    now: datetime | None = None,
    announced_at: datetime | None = None,
) -> None:
    """変更の「はい」で動かす直前の検算（CD31・CD33）。

    開始が同じ（メニュー・担当・施術時間だけの変更）なら当てない。動かし先がすでに過ぎているなら動かさない。
    前倒しなら、案内を出した時刻から数えて15分以上あったかも見る。
    """
    if new_start == old_start:
        return
    if is_already_started(new_start, now):
        raise SameDayLeadError("動かし先の開始がすでに過ぎている")
    if new_start < old_start and announced_at is not None and is_too_soon(new_start, announced_at):
        raise SameDayLeadError("案内した時刻から15分以上あいていない")


def parse_announced_at(value: object) -> datetime | None:
    """保存してある案内の時刻（ISO文字列）を日時に。読めなければ None。"""
    if not value:
        return None
    try:
        return _in_jst(datetime.fromisoformat(str(value)))
    except ValueError:
        return None
