"""LINE AI秘書の対話状態管理（DB永続化）。"""
from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.line_user_state import LineUserState
from app.services.replaced_reservation import living_replacements
from app.utils.datetime_jst import now_jst


def _normalize_context(context_data: dict | None) -> dict:
    """会話状態を書き換え用に取り出す。**必ず深いコピーにすること。**

    context_data は素の JSONB 列で、SQLAlchemy は「代入された値が前の値と == で
    等しいか」で変更を判定する。浅いコピー（dict(...)）だと、中のリストや dict は
    読み込んだ値と共有されたままになり、履歴の append や依頼の update が
    読み込んだ値そのものを書き換える。代入しても新旧が等しくなり、UPDATE が出ない。

    2026-09-16 に本物の PostgreSQL（asyncpg・JSONB）で確認した実害:
      - 会話履歴に assistant の返信が1件も残らなかった（最初のひと言だけ）
      - update_request の status・alternatives の更新が残らなかった
    2026-08-15 に会話履歴が入って以来、ずっとこの状態だった。
    モックの DB を使うテストでは変更検出を通らないので、緑のまま気づけなかった。
    """
    if isinstance(context_data, dict):
        return copy.deepcopy(context_data)
    return {}


async def _get_or_create_state(db: AsyncSession, line_user_id: str) -> LineUserState:
    result = await db.execute(
        select(LineUserState).where(LineUserState.line_user_id == line_user_id)
    )
    state = result.scalar_one_or_none()
    if state:
        return state

    state = LineUserState(
        line_user_id=line_user_id,
        current_step="idle",
        context_data={},
    )
    db.add(state)
    await db.flush()
    return state


async def create_pending_request(db: AsyncSession, payload: dict) -> str:
    line_user_id = payload.get("user_id")
    if not line_user_id:
        raise ValueError("user_id is required in payload")

    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    requests = context.get("requests") if isinstance(context.get("requests"), dict) else {}

    rid = uuid.uuid4().hex[:12]
    now_iso = now_jst().isoformat()
    req_data = {
        "request_id": rid,
        "status": "pending_admin",
        "created_at": now_iso,
        "updated_at": now_iso,
        **payload,
    }
    requests[rid] = req_data

    context["requests"] = requests
    context["request_id"] = rid
    state.current_step = "adjusting"
    state.context_data = context
    await db.flush()
    return rid


async def _find_request_holder(
    db: AsyncSession,
    request_id: str,
    line_user_id: str | None = None,
) -> tuple[LineUserState, dict, dict, dict] | None:
    if line_user_id:
        result = await db.execute(
            select(LineUserState).where(LineUserState.line_user_id == line_user_id)
        )
        candidates = [result.scalar_one_or_none()]
    else:
        rows = await db.execute(select(LineUserState))
        candidates = list(rows.scalars().all())

    for state in candidates:
        if not state:
            continue
        context = _normalize_context(state.context_data)
        requests = context.get("requests") if isinstance(context.get("requests"), dict) else {}
        req = requests.get(request_id)
        if req:
            return state, context, requests, req
    return None


async def get_request(
    db: AsyncSession,
    request_id: str,
    line_user_id: str | None = None,
) -> dict | None:
    found = await _find_request_holder(db, request_id, line_user_id=line_user_id)
    if not found:
        return None
    return dict(found[3])


async def update_request(
    db: AsyncSession,
    request_id: str,
    line_user_id: str | None = None,
    **updates,
) -> dict | None:
    found = await _find_request_holder(db, request_id, line_user_id=line_user_id)
    if not found:
        return None

    state, context, requests, req = found
    req.update(updates)
    req["updated_at"] = now_jst().isoformat()
    requests[request_id] = req
    context["requests"] = requests
    state.context_data = context
    await db.flush()
    return dict(req)


async def get_user_mode(db: AsyncSession, line_user_id: str) -> str | None:
    result = await db.execute(
        select(LineUserState.current_step).where(LineUserState.line_user_id == line_user_id)
    )
    return result.scalar_one_or_none()


# 途中の手続きが、どの予約の話かを覚えている箱（下書きの中）。1件のものと、一覧のもの
RESERVATION_NUMBER_KEYS = ("autopilot_cancel_reservation_id", "autopilot_change_reservation_id")
RESERVATION_NUMBER_LIST_KEYS = (
    "autopilot_cancel_candidate_ids",
    "autopilot_change_candidate_ids",
)
# 取消の確認で見せた予約：1件目は autopilot_cancel_reservation_id、2件目から（番号と見せた日時）と案内しただけの予約はこの中
CANCEL_ASKED_KEY = "autopilot_cancel_asked"


async def _follow_replaced_reservations(db: AsyncSession, draft: dict) -> None:
    """途中の手続きの予約が、担当の振替・変更の承認で別の予約に置き換わっていたら、下書きの番号を生きている予約に付け替える。

    患者さんから見れば同じ予約が動いただけなので、予約表でドラッグして動かしたときと同じに続ける：日時などが変わって
    いれば、今の予約を伝えて確認し直し、そのあとの「はい」で取り消す・動かす（正解 H1）。スタッフの操作の側では
    付け替えない：その間に処理している1通が会話の行を押さえているので、画面を待たせるか、付け替えが漏れる
    （どちらも Claude Code が決めたこと）。
    """
    singles = {key: int(draft[key]) for key in RESERVATION_NUMBER_KEYS if draft.get(key)}
    lists = {key: [int(raw) for raw in draft[key]] for key in RESERVATION_NUMBER_LIST_KEYS if draft.get(key)}
    asked = draft.get(CANCEL_ASKED_KEY) or {}
    others = [(int(raw), shown) for raw, shown in asked.get("others") or []]
    guided = [int(raw) for raw in asked.get("guided") or []]
    replaced = await living_replacements(
        db, {*singles.values(), *(one for ids in lists.values() for one in ids), *(one for one, _shown in others), *guided}
    )
    if replaced:
        draft.update({key: replaced.get(one, one) for key, one in singles.items()})
        draft.update({key: [replaced.get(one, one) for one in ids] for key, ids in lists.items()})
        if others or guided:
            draft[CANCEL_ASKED_KEY] = {
                **asked,
                "others": [[replaced.get(one, one), shown] for one, shown in others],
                "guided": [replaced.get(one, one) for one in guided],
            }


async def get_user_state(db: AsyncSession, line_user_id: str) -> dict:
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    if isinstance(context.get("draft"), dict):
        await _follow_replaced_reservations(db, context["draft"])
    previous_activity = context.get("last_activity_at") or (state.updated_at.isoformat() if state.updated_at else None)
    result = {
        "line_user_id": line_user_id,
        "mode": state.current_step,
        "request_id": context.get("request_id"),
        "draft": context.get("draft") if isinstance(context.get("draft"), dict) else {},
        "context_data": context,
        "last_activity_at": previous_activity,
    }
    context["last_activity_at"] = now_jst().isoformat()
    state.context_data = context
    await db.flush()
    return result


async def peek_user_state(db: AsyncSession, line_user_id: str, *, wait_for_turn: bool = False) -> dict:
    """会話の状態を読むだけ。無ければ作らず、最後に話した時刻も動かさない（get_user_state は両方する）。

    wait_for_turn：同じ患者の前の受信をまだ処理しているなら、終わるのを待ってから、終わったあとの状態を読む。"""
    query = select(LineUserState).where(LineUserState.line_user_id == line_user_id)
    if wait_for_turn:
        query = query.with_for_update().execution_options(populate_existing=True)
    state = (await db.execute(query)).scalar_one_or_none()
    if state is None:
        return {"mode": None, "context_data": {}, "last_activity_at": None}
    context = _normalize_context(state.context_data)
    return {
        "mode": state.current_step,
        "context_data": context,
        "last_activity_at": context.get("last_activity_at")
        or (state.updated_at.isoformat() if state.updated_at else None),
    }


async def reset_user_conversation(
    db: AsyncSession,
    line_user_id: str,
    *,
    mode: str = "idle",
    reason: str = "user_reset",
) -> None:
    """未確定の会話だけを破棄し、患者紐づけや確定予約は変更しない。"""
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    request_id = context.get("request_id")
    requests = context.get("requests") if isinstance(context.get("requests"), dict) else {}
    request = requests.get(request_id) if request_id else None
    if isinstance(request, dict) and request.get("status") not in {"confirmed", "confirmed_alt"}:
        request["status"] = "abandoned"
        request["abandoned_reason"] = reason
        request["updated_at"] = now_jst().isoformat()
        requests[request_id] = request

    context["requests"] = requests
    context["draft"] = {}
    context["conversation_history"] = []
    context["last_activity_at"] = now_jst().isoformat()
    context.pop("request_id", None)
    # 聞き返しの待ちと、出し直し用の最後の質問も、未確定の会話といっしょに捨てる
    context.pop("last_prompt", None)
    context.pop("last_prompt_reshown", None)
    context.pop("i6_pending", None)
    context.pop(STAFF_NOTICE_KEY, None)
    state.current_step = mode
    state.context_data = context
    await db.flush()


async def append_conversation_history(
    db: AsyncSession,
    line_user_id: str,
    role: str,
    content: str,
) -> list[dict]:
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    history = context.get("conversation_history") if isinstance(context.get("conversation_history"), list) else []
    entry = {"role": role, "content": content[:1000]}
    if not history or history[-1] != entry:
        history.append(entry)
    history = history[-6:]
    context["conversation_history"] = history
    state.context_data = context
    await db.flush()
    return list(history)


async def remember_completed_booking(
    db: AsyncSession,
    line_user_id: str,
    booking: dict,
) -> None:
    """直近に確定した予約の事実を、次の自然な会話理解のためだけに残す。

    手続きが済んだので、うまくいかなかった回数も数え直す（I1・I2）。
    """
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    context["recent_completed_booking"] = dict(booking)
    context.pop(FAILURE_KEY, None)
    state.context_data = context
    await db.flush()


async def clear_recent_completed_booking(db: AsyncSession, line_user_id: str) -> None:
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    context.pop("recent_completed_booking", None)
    state.context_data = context
    await db.flush()


# 関係性の挨拶（「いつも当院をご利用いただき…」）をした日。
# 会話履歴や draft とは別に持つ。予約確定・キャンセル確定で履歴を消しても、
# その日のうちに二度目の挨拶をしないため（2026-09-15 オーナー決定）。
GREETED_ON_KEY = "last_greeted_on"


# 自動予約がうまくいかなかった回数（正解 I1・I2・オーナー 2026-10-07）。
# 1回目は「最初からやり直してください」、2回目は「医院に直接お電話ください」と案内する。
# 会話を最初からにしても数えた回数は残す必要があるので、draft とは別に持つ。
# 手続きが済んだら・電話を案内したら・しばらくたったら数え直す。
FAILURE_KEY = "autopilot_failures"


def _failures_within(context: dict, *, now: datetime, window: timedelta) -> int:
    record = context.get(FAILURE_KEY) if isinstance(context.get(FAILURE_KEY), dict) else {}
    try:
        last = datetime.fromisoformat(str(record.get("at")))
    except (TypeError, ValueError):
        return 0
    return int(record.get("count") or 0) if now - last <= window else 0


async def autopilot_failures_within(db: AsyncSession, line_user_id: str, *, window: timedelta) -> int:
    """いま数えている失敗の回数（数えない）。"""
    state = await _get_or_create_state(db, line_user_id)
    return _failures_within(_normalize_context(state.context_data), now=now_jst(), window=window)


async def bump_autopilot_failures(db: AsyncSession, line_user_id: str, *, window: timedelta) -> int:
    """失敗を1回数えて、今回が何回目かを返す。前の失敗から window より空いていれば1回目に戻す。"""
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    now = now_jst()
    count = _failures_within(context, now=now, window=window)
    count += 1
    context[FAILURE_KEY] = {"count": count, "at": now.isoformat()}
    state.context_data = context
    await db.flush()
    return count


async def reset_autopilot_failures(db: AsyncSession, line_user_id: str) -> None:
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    if FAILURE_KEY not in context:
        return
    context.pop(FAILURE_KEY, None)
    state.context_data = context
    await db.flush()


async def mark_greeted_on(db: AsyncSession, line_user_id: str, day_iso: str) -> None:
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    context[GREETED_ON_KEY] = day_iso
    state.context_data = context
    await db.flush()


async def merge_user_draft(
    db: AsyncSession,
    line_user_id: str,
    draft: dict,
    request_id: str | None = None,
    *,
    drop: tuple[str, ...] = (),
) -> dict:
    """draft に値を足す。空の値では上書きしない。drop の箱は先に空にする（埋め直さない限り空のまま）。"""
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    current_draft = context.get("draft") if isinstance(context.get("draft"), dict) else {}
    current_draft = {k: v for k, v in current_draft.items() if k not in drop}
    merged = {**current_draft, **{k: v for k, v in draft.items() if v not in (None, "")}}

    context["draft"] = merged
    if request_id is not None:
        context["request_id"] = request_id
    state.context_data = context

    if not state.current_step:
        state.current_step = "interviewing"
    await db.flush()
    return merged


# スタッフの知らせ（「LINEで知らせる」）を送ったあと、まだ会話の側で新しい質問をしていない印
STAFF_NOTICE_KEY = "staff_notice_sent"


async def mark_staff_notice(db: AsyncSession, line_user_id: str) -> None:
    """会話の途中に、スタッフの知らせが届いた。次の「はい」は知らせへの返事かもしれない。会話が無ければ何もしない。"""
    if (await peek_user_state(db, line_user_id))["mode"] is not None:
        await set_context_value(db, line_user_id, STAFF_NOTICE_KEY, True)


async def clear_user_draft(db: AsyncSession, line_user_id: str) -> None:
    result = await db.execute(
        select(LineUserState).where(LineUserState.line_user_id == line_user_id)
    )
    state = result.scalar_one_or_none()
    if not state:
        return

    context = _normalize_context(state.context_data)
    context["draft"] = {}
    # 会話履歴も一緒に捨てる。draftだけ消して履歴を残すと、
    # 前の相談で出た日付（例:「月曜日ですと8/24…」）が次の会話の解析へ持ち込まれ、
    # 患者が一言も言っていない日付で検索してしまう。
    context["conversation_history"] = []
    state.context_data = context
    await db.flush()


async def set_user_mode(
    db: AsyncSession,
    line_user_id: str,
    mode: str,
    request_id: str | None = None,
) -> None:
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    if request_id is not None:
        context["request_id"] = request_id
    else:
        context.pop("request_id", None)

    state.current_step = mode
    state.context_data = context
    await db.flush()


async def set_context_value(db: AsyncSession, line_user_id: str, key: str, value) -> None:
    """会話の箱（draft）の外に置く覚え書き。value が None なら消す。draft を作らない・変えない。"""
    state = await _get_or_create_state(db, line_user_id)
    context = _normalize_context(state.context_data)
    if value is None:
        if key not in context:
            return
        context.pop(key, None)
    else:
        context[key] = value
    state.context_data = context
    await db.flush()
