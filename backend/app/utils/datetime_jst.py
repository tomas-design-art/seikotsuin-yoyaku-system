"""JST (Asia/Tokyo) タイムゾーンユーティリティ"""
import zoneinfo
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

JST = zoneinfo.ZoneInfo("Asia/Tokyo")

_RECEIVED_NOW: ContextVar[datetime | None] = ContextVar("received_now", default=None)
# これより遅れて処理するときは、受信の時刻を「今」にしない（過ぎた枠を案内しないため）
_RECEIVED_NOW_MAX_DELAY = timedelta(minutes=5)


def now_jst() -> datetime:
    """Asia/Tokyo の現在時刻を返す (+09:00 オフセット付き)。received_now の中では、受信の時刻を返す"""
    return _RECEIVED_NOW.get() or datetime.now(JST)


@contextmanager
def received_now(moment: datetime | None):
    """LINE の1通を処理する間だけ、「今」を受信の時刻にする（正解 A11・E1：受け取った時刻が起点）。

    処理が日付の変わり目をまたいだり、やり直しで少し遅れたりしても、「今日」「15分後から」が変わらない。
    受信の時刻が無い・先の時刻・5分を超えて遅れているときは、時計どおり（5分は Claude Code が決めたこと）。
    """
    delay = datetime.now(JST) - moment if moment else None
    usable = delay is not None and timedelta(0) <= delay <= _RECEIVED_NOW_MAX_DELAY
    token = _RECEIVED_NOW.set(moment if usable else None)
    try:
        yield
    finally:
        _RECEIVED_NOW.reset(token)
