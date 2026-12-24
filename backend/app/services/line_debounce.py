"""LINE テキストの短時間マージと重複 webhook 検知。"""
from __future__ import annotations

import re
import time

_DEBOUNCE_BUFFER: dict[str, dict] = {}
_DEBOUNCE_SECONDS = 10
_RECENT_MESSAGES: dict[tuple[str, str, str], float] = {}
_DEDUP_SECONDS = 8
# LINE は再送でも webhookEventId を変えない。公式の資料も、重複は webhookEventId で見分けるよう書いている
# （Messaging API「Redelivered webhooks」2026-12-14 確認）。再送は少し間をおいて来るので、1時間ぶん覚える。
_RECENT_EVENT_IDS: dict[str, float] = {}
_EVENT_ID_SECONDS = 60 * 60


def _intent_hint(text: str) -> str | None:
    if re.search(r"キャンセル|取消|取り消|やめたい", text or ""):
        return "cancel"
    if re.search(r"変更|変え|ずら|リスケ|別の日", text or ""):
        return "change"
    if re.search(r"予約|空き|今日|明日|明後日|曜日|午前|午後|夕方|夜|\d{1,2}\s*(?:時|[:：])", text or ""):
        return "booking"
    return None


# 「はい」「いいえ」だけの返事は確認への答え。前のメッセージと繋げない。
# 繋げると本文が「やっぱりキャンセルしたい\nはい」になり、
# 確認の答え（本文がちょうど「はい」）として読めなくなる。
# 2026-09-16 実機: キャンセルの「はい」が3回効かず、10秒の合成が切れた4回目で実行された。
_BARE_YES_NO = re.compile(
    r"^[\s　。、!！?？]*(?:はい|いいえ|うん|ええ|yes|no)[\s　。、!！?？]*$", re.IGNORECASE
)


def _should_merge(previous: str, current: str) -> bool:
    if _BARE_YES_NO.match(current or ""):
        return False
    if re.fullmatch(r"[\s。、!！?？]*(?:ありがとう(?:ございます)?|了解です?|わかりました|助かります)[\s。、!！?？]*", current or ""):
        return False
    previous_intent = _intent_hint(previous)
    current_intent = _intent_hint(current)
    if previous_intent and current_intent and previous_intent != current_intent:
        return False
    return bool(previous_intent or current_intent)


def _merge_allowed(entry: dict, previous_text: str, text: str, received_at: float) -> bool:
    """前の文と、いまの文を1つにまとめてよいか。

    - 受け取った時刻の差で数える（読み取りの待ち時間で印が遅れても、間は変わらない）。
    - 前の文への返事がすでに送られていたなら、その後に届いた文とはまとめない。
      返事が済んだ文は履歴であって「今の文」ではない（B5：AIに会話の履歴を渡さない）。
      返事の前に届いていた文なら、処理の順が後になっても（受け箱は1通ずつ順に処理する）まとめる。
    """
    if (received_at - entry["ts"]) >= _DEBOUNCE_SECONDS:
        return False
    replied_at = entry.get("replied_at")
    if replied_at is not None and received_at >= replied_at:
        return False
    return _should_merge(previous_text, text)


def debounce_message(user_id: str, text: str, received_at: float | None = None) -> str | None:
    """同一ユーザーの連続メッセージを統合し、古いドラフトだけを返す。

    received_at は、その文を受け取った時刻（エポック秒）。分からなければ今。
    """
    now = time.time()
    received = min(received_at, now) if received_at is not None else now
    entry = _DEBOUNCE_BUFFER.get(user_id)

    if entry and _merge_allowed(entry, entry["text"], text, received):
        entry["text"] = entry["text"] + "\n" + text
        entry["ts"] = received
        entry["replied_at"] = None  # 足した分への返事はまだ
        return None

    flushed = entry["text"] if entry else None
    _DEBOUNCE_BUFFER[user_id] = {"text": text, "ts": received, "replied_at": None}
    return flushed


def mark_replied(user_id: str, at: float | None = None) -> None:
    """そのユーザーの、いま溜まっている文への返事を送ったことを覚える。以後に届く文とはまとめない。"""
    entry = _DEBOUNCE_BUFFER.get(user_id)
    if entry is not None and entry.get("replied_at") is None:
        entry["replied_at"] = at if at is not None else time.time()


def flush_debounce(user_id: str) -> str | None:
    """バッファに残っているメッセージを強制確定して返す。"""
    entry = _DEBOUNCE_BUFFER.pop(user_id, None)
    return entry["text"] if entry else None


def clear_debounce(user_id: str) -> None:
    """会話を再開する際に、そのユーザーの未完了本文を破棄する。"""
    _DEBOUNCE_BUFFER.pop(user_id, None)


def merge_debounced_message(user_id: str, text: str, received_at: float | None = None) -> str:
    """直近の分割送信を積み上げ、現在の解析対象本文を返す。"""
    debounce_message(user_id, text, received_at)
    entry = _DEBOUNCE_BUFFER.get(user_id)
    return str(entry["text"]) if entry else text


def is_duplicate_message(user_id: str, text: str, *, event_id: str | None = None, scope: str | None = None) -> bool:
    """同じ受信の再送、または短時間に同じユーザー・同じ本文が届いた場合は True を返す。

    - event_id（webhookEventId）が前に来たものと同じなら、LINE の再送として捨てる。
    - 本文で見分けるのは、同じ文やボタンの押し直しを1回にまとめるため。scope にボタンの種類
      （どの確認への答えか）を入れると、別の確認への同じ「はい」を重複と見ない。
      2026-12-14 本番の複製のテスト：いつもの の確認の［はい］から5秒後に押した、予約の確認の［はい］が
      重複として捨てられ、返事も予約も出なかった（正解 H1）。
    """
    now = time.time()
    if event_id:
        for seen_id, timestamp in list(_RECENT_EVENT_IDS.items()):
            if now - timestamp > _EVENT_ID_SECONDS:
                _RECENT_EVENT_IDS.pop(seen_id, None)
        if event_id in _RECENT_EVENT_IDS:
            return True
        _RECENT_EVENT_IDS[event_id] = now

    normalized = re.sub(r"\s+", "", text or "")
    if not normalized:
        return False

    expired = [key for key, timestamp in _RECENT_MESSAGES.items() if now - timestamp > _DEDUP_SECONDS]
    for key in expired:
        _RECENT_MESSAGES.pop(key, None)

    key = (user_id, normalized, scope or "")
    last_seen = _RECENT_MESSAGES.get(key)
    _RECENT_MESSAGES[key] = now
    return last_seen is not None and now - last_seen <= _DEDUP_SECONDS


def forget_messages(user_id: str) -> None:
    """そのユーザーの「同じ本文」の印を消す。返事の前に止まった1通のやり直しを、1回目の自分と同じ文として捨てないため。"""
    for key in [key for key in _RECENT_MESSAGES if key[0] == user_id]:
        _RECENT_MESSAGES.pop(key, None)
