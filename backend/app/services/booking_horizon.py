"""LINE の自動予約が「何日先まで受けるか」を決める唯一の場所（正解 D20・CD64）。

オーナーの判断（D20）：LINE で受ける予約は、受け取った日から90日先（3か月先）まで。それより先の日を言われたら、
いつまで受けられるかを伝えて別の日を聞く。予約は取らない。

Claude Code が決めたこと（CD64）：
- 受け取った日（日本時間）を0日目として数え、90日目の日は受ける。日数は設定 rpa_horizon_days を使う。
- 候補も、変更の移し先も同じ。すでに90日より先に入っている予約の、日付を変えない変更（時刻・分数・担当）と
  取消は受ける。

この規則を使うのは LINE の自動予約の道だけ（スタッフの予約表・ホームページの予約は変えない）。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from app.config import settings
from app.services.clinic_context import format_date_jp
from app.services.reply_plan import ReplyPlan
from app.utils.datetime_jst import JST, now_jst


def last_bookable_day(today: date | None = None) -> date:
    """LINE で受ける最後の日（この日は受ける）。受信箱の処理の間の「今日」は、その LINE を受け取った日。"""
    return (today or now_jst().date()) + timedelta(days=settings.rpa_horizon_days)


def is_beyond_horizon(day: date, today: date | None = None) -> bool:
    return day > last_bookable_day(today)


class BookingHorizonError(ValueError):
    """書く直前に、受ける期間より先の日だと分かった。予約は取らず、いつまで受けられるかを伝えて別の日を聞く。"""


def assert_within_horizon(start: datetime, *, unchanged_from: datetime | None = None) -> None:
    """「はい」で書く直前の検算。unchanged_from は変更のときの元の開始（同じ日の中の変更は、先の日でも受ける）。"""
    day = start.astimezone(JST).date()
    if unchanged_from is not None and unchanged_from.astimezone(JST).date() == day:
        return
    if is_beyond_horizon(day):
        raise BookingHorizonError("受ける期間より先の日")


def beyond_horizon_plan(today: date | None = None) -> ReplyPlan:
    """受ける期間より先の日・時期を言われたときの返事の骨格。言われた日のことは書かず、いつまでかだけを伝える。"""
    months = max(1, round(settings.rpa_horizon_days / 30))
    until = f"{months}か月先の{format_date_jp(last_bookable_day(today))}まで"
    return ReplyPlan(
        facts=[f"LINEでのご予約は、{until}承っております。"],
        ask="別の日のご希望をお知らせいただけますか？",
        ask_about="日",
        keep=[until],
    )
