"""LINE Webhook & API（AI秘書: 第1段階）"""
import asyncio
import base64
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, datetime, time, timedelta
import hashlib
import hmac
import inspect
import json
import logging
import re
import time as _time_module
import traceback
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import replace as _replace_plan
from enum import Enum
from typing import Any, Iterable, NamedTuple, Optional
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.line_parser import (
    _extract_date_time,
    classify_conversation_control,
    extract_full_name,
    parse_line_message,
    read_button_answer,
)
from app.config import settings
from app.database import async_session, get_db
from app.models.menu import CHANNEL_MENU_NAMES, HOMEPAGE_MENU_NAME, HOTPEPPER_MENU_NAME, Menu, is_channel_menu_name
from app.models.notification_log import NotificationLog
from app.models.patient import Patient
from app.models.practitioner import Practitioner
from app.models.reservation import Reservation
from app.models.reservation_color import CONSULT_COLOR_CODE, ReservationColor
from app.models.setting import Setting
from app.schemas.reservation import ReservationCreate
from app.services.booking_form import Form as BookingForm
from app.services.line_composer import (
    compose_from_plan,
    compose_reply,
    has_greeting,
    strip_greetings,
)
from app.services import (
    autopilot_log, cancel_scope_words, change_draft, clinic_faq, confirmation, entry_choice, line_entry, offered_slots, open_price,
    party_request,
    setup_wish, shorten_offer, shown_slots,
)
from app.services.confirm_words import (
    STATES_CANCEL as _STATES_CANCEL,
    answer_words as _answer_words,
    asks_or_supposes as _asks_or_supposes,
    CANCEL_WORDS as _CANCEL_WORDS,
    CANNOT_COME_ANY_MORE as _CANNOT_COME_ANY_MORE,
    DECLINED_CANCEL as _DECLINED_CANCEL,
    DECLINED_CHANGE as _DECLINED_CHANGE,
    SAYS_CANNOT_COME as _SAYS_CANNOT_COME,
    joined_text as _joined_text,
    keeps_reservation as _keeps_reservation,
    only_acknowledges as _only_acknowledges,
    rest_after_giving_up_the_visit as _rest_after_giving_up_the_visit,
    turned_down as _turned_down,
)
from app.services.booking_horizon import (
    BookingHorizonError,
    assert_within_horizon,
    beyond_horizon_plan,
    is_beyond_horizon,
    last_bookable_day,
)
from app.services.said_next_day import day_next_to, says_next_day
from app.services.said_period import settle_added_period, settle_said_period, undecided_away_from
from app.services.reply_plan import ReplyPlan, plan_for
from app.services.spoken_minutes import (
    all_lengths,
    asked_lengths,
    lengths_are_not_wished,
    stated_length,
    without_lengths,
)
from app.services.line_debounce import (
    clear_debounce,
    forget_messages,
    is_duplicate_message,
    mark_replied,
    merge_debounced_message,
)
from app.services.line_alerts import push_developer_sos_alert
from app.services.line_inbox import (
    MAX_ATTEMPTS,
    claim_pending_events,
    enqueue_events as enqueue_line_events,
    give_up_exhausted_events,
    mark_done as mark_event_done,
    mark_failed as mark_event_failed,
)
from app.services.business_hours import get_business_hours_for_date
from app.services.clock_reading import (
    asks_for_clock,
    hour_pattern,
    needs_opening_hours,
    said_clocks,
    said_end,
    settle_said_times,
    starts_shown,
)
from app.services.clinic_context import (
    build_clinic_context,
    build_price_guidance_message,
    effective_menu_min_duration,
    get_autopilot_min_duration,
)
from app.services.line_facts import (
    ASKS_FOR_DAYS_OFF,
    ASKS_THE_PRICE,
    PRICE_CATEGORY,
    RESERVATION_STATUS_CATEGORY,
    classify_question,
    collect_question_facts,
    next_open_dates,
)
from app.services.line_negotiation import SlotFilters, build_slot_filters
from app.services.slot_scorer import (
    FitOption,
    ScoredSlot,
    build_candidates_over_days,
    build_fit_options,
    build_longest_openings,
    build_same_day_candidates,
    build_today_options,
    build_day_availability_summary,
    find_best_practitioner_for_line,
)
from app.services.same_day_rule import (
    LINE_MINUTE_STEP,
    SameDayLeadError,
    assert_start_allowed_at_confirm,
    format_earliest_start,
    assert_change_allowed_at_confirm,
    earliest_same_day_start_min,
    is_blocked_for_change,
    is_too_soon,
    parse_announced_at,
)
from app.services.line_reminder import reminded_day
from app.services.line_reply import (
    capture_sent as _capture_sent_reply,
    end_capture as _end_reply_capture,
    push_flex_message,
    push_message,
    push_messages,
    push_text_with_quick_reply,
    reply_flex_message as _reply_flex_message_api,
    reply_messages as _reply_messages_api,
    reply_text_with_quick_reply as _reply_text_with_quick_reply_api,
    reply_to_line as _reply_to_line_api,
    start_capture as _start_reply_capture,
)
from app.services.line_state import (
    GREETED_ON_KEY,
    STAFF_NOTICE_KEY,
    autopilot_failures_within,
    bump_autopilot_failures,
    clear_user_draft,
    clear_recent_completed_booking,
    create_pending_request,
    get_request,
    get_user_mode,
    get_user_state,
    mark_greeted_on,
    merge_user_draft,
    peek_user_state,
    remember_completed_booking,
    reset_autopilot_failures,
    reset_user_conversation,
    set_context_value,
    set_user_mode,
    update_request,
)
from app.services.conflict_detector import find_own_bookings_in_the_way
from app.services.hotpepper_booking_guard import (
    HotpepperBookingError,
    ensure_not_hotpepper,
    hotpepper_booking_guidance,
    hotpepper_guidance_plan,
    is_hotpepper_booking,
)
from app.services.hotpepper_slot_notice import held_slot, notify_slot_to_free
from app.services.line_autopilot_stop import StoppedWhileAnswering, ensure_not_stopped, is_stopped_line, stopped_line_ids
from app.services.notification_service import create_notification
from app.services.opening_notice_request import OPENING_NOTICE_NOT_ACCEPTED, read_opening_notice_request
from app.services.line_identity_match import NameMatch, compare_name, written_name
from app.services.patient_match import (
    create_new_patient,
    find_patients_by_phone,
    find_patients_by_reading_and_birth_date,
    find_unique_patient_by_phone,
    find_unique_patient_by_reading_and_birth_date,
    lock_patients_by_phone,
    normalize_phone,
)
from app.services.reminder_reply import (
    only_acknowledges,
    only_chimes_in,
    only_leads_to_a_question,
    only_says_will_come,
    speaks_of_coming,
    read_opt_out,
)
from app.services.replaced_reservation import living_replacements
from app.services.reservation_service import (
    ReservationHandedOverError,
    change_reservation_menu,
    create_reservation,
    ensure_still_own,
    reschedule_reservation,
    transition_status,
)
from app.utils.datetime_jst import JST, now_jst, received_now
from app.utils.normalize import normalize_input_text

logger = logging.getLogger(__name__)

_AUTOPILOT_DB_CONTEXT: ContextVar[AsyncSession | None] = ContextVar("autopilot_db", default=None)
_AUTOPILOT_USER_CONTEXT: ContextVar[str | None] = ContextVar("autopilot_user", default=None)
# 院の確定情報（休診日・施術者の休み・メニューの施術時間）。
# 解析と文面生成の両方が同じ事実を見るための共有点。
_AUTOPILOT_CLINIC_CONTEXT: ContextVar[dict] = ContextVar("autopilot_clinic", default={})
# Webhook を即 200 で返した後も、1分以内なら無料の reply API を優先する。
_DEFERRED_REPLY_USER: ContextVar[str | None] = ContextVar("deferred_reply_user", default=None)
_DEFERRED_REPLY_TOKEN: ContextVar[str | None] = ContextVar("deferred_reply_token", default=None)
_DEFERRED_REPLY_RECEIVED_AT: ContextVar[datetime | None] = ContextVar("deferred_reply_received_at", default=None)
_DEFERRED_REPLY_TOKEN_USED: ContextVar[bool] = ContextVar("deferred_reply_token_used", default=False)
_LINE_WEBHOOK_EVENT_ID: ContextVar[str | None] = ContextVar("line_webhook_event_id", default=None)
# ボタンで受けた答え（はい／いいえ・メニュー）。文を読まずにそのまま使い、AIの「会話をやめるか」の判定に
# 回さない（正解 H3：10/7 に変更の確認の「いいえ」がAIに「やめる」と読まれ、手続きごと終わった）。
# 押した1通の処理の間だけ入れて、終わったら戻す。
_BUTTON_ANSWER: ContextVar[dict | None] = ContextVar("line_button_answer", default=None)
# ［新しく予約する］［予約を変更する］に答えたあと、覚えていた文をもう一度流すときの読み取り（正解 Q19・Q21）。
# どちらの予約の話かは答えが決めているので、AI に読み直させない。流し直す間だけ入れて、終わったら戻す。
_ENTRY_ANSWER: ContextVar[dict | None] = ContextVar("line_entry_answer", default=None)
# この1通が「意味でしか分からない連絡」への聞き返し（正解 I6）だったか。そうなら、いま聞いている質問として
# 覚えている最後の返信（last_prompt）を、この聞き返しで上書きしない。1通ごとに入れ直す。
_I6_THIS_TURN: ContextVar[bool] = ContextVar("line_i6_this_turn", default=False)
# この1通で最後に送ろうとした返信。患者へ届かなかったときも、いま聞いている質問（last_prompt）を下書きに合わせるために使う。
# 1通ごとに空に戻す。
_LAST_ATTEMPTED_REPLY: ContextVar[list[dict] | None] = ContextVar("line_last_attempted_reply", default=None)
# 次に送る返信の頭に付ける一言。20分より短く言われたときの「かしこまりました」（正解 X6'）。1通ごとに空に戻す。
_REPLY_ACK: ContextVar[str | None] = ContextVar("line_reply_ack", default=None)
# この1通に、ほかの用件（日時の希望など）と一緒に料金の質問が入っていたときの、料金の決まった文（正解 B6・A63）。次に送る返信の頭に、
# 上の一言より先に置く。{"text": 決まった文, "sent": 付けて送ったか}。1通ごとに空に戻す。
_PRICE_BESIDE_WISH: ContextVar[dict | None] = ContextVar("line_price_beside_wish", default=None)
# この1通が、返事をする相手（自動予約の人・本人確認の途中の人）のものか。処理が例外で止まったときの謝罪を
# その相手にだけ送るために使う（正解 A8：それ以外の人には何も送らない）。受け口の側で1通ごとに入れて戻す。
_ANSWERING_THIS_EVENT: ContextVar[bool] = ContextVar("line_answering_this_event", default=False)
# この1通で、入口の日時の質問（初回の人・ボタンなし。正解 C7）をした
_ASKED_DATE_AT_ENTRY: ContextVar[bool] = ContextVar("line_asked_date_at_entry", default=False)
# この会話で人数・同伴（「2人で」）を言われているか（正解 Q10・A50）。"said"＝この1通で言われ、1名分だとまだ伝えていない。
# "kept"＝伝え済み。確認と確定の文には、どちらのときも1名分だと入れる。1通ごとに空にして、下書きの印から入れ直す。
_ONE_PERSON_NOTICE: ContextVar[str | None] = ContextVar("line_one_person_notice", default=None)
_REPLY_TOKEN_MAX_AGE_SECONDS = 60
_LINE_EVENT_WORKER_LOCK = asyncio.Lock()


def _line_reservation_source_ref() -> str | None:
    event_id = _LINE_WEBHOOK_EVENT_ID.get()
    return f"line:{str(event_id)[:64]}" if event_id else None


def _deferred_reply_fallback_reason() -> str | None:
    if _DEFERRED_REPLY_TOKEN_USED.get():
        return "token_already_used"
    if not _DEFERRED_REPLY_TOKEN.get():
        return "missing_reply_token"

    received_at = _DEFERRED_REPLY_RECEIVED_AT.get()
    if received_at is None:
        return "missing_received_at"
    # 返信トークンの期限は実際の経過で見る（now_jst() は、受信箱の処理の間は受信の時刻を返す）
    age_seconds = _time_module.time() - received_at.timestamp()
    if age_seconds >= _REPLY_TOKEN_MAX_AGE_SECONDS:
        return "reply_token_expired"
    return None


async def _dispatch_line_response(
    reply_token: str | None,
    reply_sender: Callable[[str], Awaitable[bool]],
    push_sender: Callable[[str], Awaitable[bool]],
    messages: list[dict],
) -> bool:
    _LAST_ATTEMPTED_REPLY.set(messages)
    deferred_user = _DEFERRED_REPLY_USER.get()
    if not deferred_user:
        return await reply_sender(reply_token) if reply_token else False

    fallback_reason = _deferred_reply_fallback_reason()
    if fallback_reason is None:
        deferred_reply_token = _DEFERRED_REPLY_TOKEN.get()
        if deferred_reply_token:
            _DEFERRED_REPLY_TOKEN_USED.set(True)
            if await reply_sender(deferred_reply_token):
                logger.info("LINE deferred response sent via reply API")
                return True
            fallback_reason = "reply_api_failed"

    push_sent = await push_sender(deferred_user)
    if push_sent:
        _capture_sent_reply(messages)  # push で送った返信も、いま聞いている質問（last_prompt）になる
        logger.warning("LINE push fallback sent (reason=%s)", fallback_reason)
    else:
        logger.error("LINE push fallback failed (reason=%s)", fallback_reason)
        await _report_undelivered_reply(deferred_user)
    return push_sent


async def _report_undelivered_reply(user_id: str) -> None:
    """返事が返信でも push でも届かなかった。予約の処理は済んでいるのでやり直さず、画面の通知に残し、管理者へも知らせる
    （Claude Code が決めたこと）。名前・LINE の ID・本文は入れない。知らせに失敗しても処理は止めない。"""
    db = _AUTOPILOT_DB_CONTEXT.get()
    if db is None:
        # やり直しても返せなかったときのおわび。1通の処理は終わっているので、記録だけのセッションを開く
        try:
            async with async_session() as own_db:
                await _record_undelivered_reply(own_db, user_id)
                await own_db.commit()
        except Exception:
            logger.exception("failed to report an undelivered LINE reply")
        return
    await _record_undelivered_reply(db, user_id)


async def _record_undelivered_reply(db: AsyncSession, user_id: str) -> None:
    try:
        patient = await _find_line_patient(db, user_id)
        if patient is None:
            return
        await create_notification(
            db,
            "line_manual_mode",
            f"LINEの返事が患者さんに届いていません（送信に失敗）。予約表を確かめて、お電話などでご連絡ください: {patient.name}様",
        )
        await push_developer_sos_alert(
            "LINEの返事が患者さんに届いていません",
            f"患者番号 {patient.id}。画面の通知にも残しています。",
            source="line_reply",
            error_type="LineSendFailed",
            dedupe_key="line_reply:undelivered",
        )
    except Exception:
        logger.exception("failed to report an undelivered LINE reply")


async def _report_given_up_event(user_id: str) -> None:
    """やり直しの上限まで処理の途中で止まり、失敗の記録も残らなかった1通。返事が届いたかは分からないので、
    患者さんへは送らず、画面の通知に残して管理者へ知らせる（Claude Code が決めたこと）。自動予約の人の分だけ（正解 A8）。"""
    try:
        async with async_session() as db:
            patient = await _find_line_patient(db, user_id)
            if patient is None or not patient.line_autopilot_enabled or await is_stopped_line(db, user_id):
                return
            await create_notification(
                db,
                "line_manual_mode",
                "LINEの1通を最後まで処理できませんでした。LINEの画面と予約表を確かめて、"
                f"返事が無ければお電話などでご連絡ください: {patient.name}様",
            )
            await db.commit()
            await push_developer_sos_alert(
                "LINEの1通を最後まで処理できませんでした",
                f"患者番号 {patient.id}。画面の通知にも残しています。",
                source="line_reply",
                error_type="LineEventGivenUp",
                dedupe_key="line_reply:given_up",
            )
    except Exception:
        logger.exception("failed to report a LINE event that was given up")


def _with_reply_ack(message: str) -> str:
    """この1通で最初に送る返信に、決まった一言（「かしこまりました。」）を付ける。付けたら空に戻す。"""
    ack = _REPLY_ACK.get()
    if ack:
        _REPLY_ACK.set(None)
        message = message if message.startswith(ack) else f"{ack}\n{message}"
    price = _PRICE_BESIDE_WISH.get()
    if price and not price["sent"]:
        price["sent"] = True
        if price["text"] not in message:
            message = f"{price['text']}\n\n{message}"
    return message


def _without_price_guidance(message: dict) -> dict:
    """出し直しのために覚える質問から、一緒に送った料金の決まった文を外す（出し直すのは質問だけ）。"""
    price = _PRICE_BESIDE_WISH.get()
    if not price or not isinstance(message.get("text"), str):
        return message
    return {**message, "text": message["text"].removeprefix(f"{price['text']}\n\n")}


def _place_answer_first(answer: str, *, price: bool = True, waits: bool = False) -> None:
    """質問への決まった答えを、次の返信の頭に置く（もう置いてある答えがあれば、その下に続ける）。waits は、伝えるまで「はい」を待つ料金の話。"""
    placed = _PRICE_BESIDE_WISH.get() or {}
    _PRICE_BESIDE_WISH.set({
        "text": "\n\n".join(part for part in (placed.get("text"), answer) if part),
        "sent": False,
        "price": price or bool(placed.get("price")),
        "open": waits or bool(placed.get("open")),
    })


def _say_before_reply(note: str) -> None:
    """次の返事の前に置く一言を足す（もう置いてある一言があれば、その下に続ける。同じ一言は重ねない）。AI には整えさせない。"""
    placed = _REPLY_ACK.get() or ""
    if note and note not in placed.split("\n"):
        _REPLY_ACK.set("\n".join(part for part in (placed, note) if part))


def _states_one_person(message: str) -> bool:
    return "1名分" in message


def _with_one_person_note(message: str, *, always: bool = False, at_end: bool = False) -> str:
    """人数・同伴を言われた会話の返信に、この予約は1名分だと入れる（正解 Q10・A50）。もう書いてあれば足さない。

    ふつうの返信に付けるのは、言われた1通への最初の返信だけ。always は、伝え済みでも必ず入れる文（確認・確定・変更の完了）。
    """
    notice = _ONE_PERSON_NOTICE.get()
    if not notice or (notice != "said" and not always):
        return message
    _ONE_PERSON_NOTICE.set("kept")
    if _states_one_person(message):
        return message
    note = party_request.ONE_PERSON_NOTE
    return f"{message}\n{note}" if at_end else f"{note}\n{message}"


async def reply_to_line(reply_token: str | None, message: str) -> bool:
    message = _with_reply_ack(_with_one_person_note(message))
    return await _dispatch_line_response(
        reply_token,
        lambda token: _reply_to_line_api(token, message),
        lambda user_id: push_message(user_id, message),
        [{"type": "text", "text": message}],
    )


async def reply_text_with_quick_reply(
    reply_token: str | None,
    message: str,
    items: list[dict],
) -> bool:
    message = _with_reply_ack(_with_one_person_note(message))
    return await _dispatch_line_response(
        reply_token,
        lambda token: _reply_text_with_quick_reply_api(token, message, items),
        lambda user_id: push_text_with_quick_reply(user_id, message, items),
        [{"type": "text", "text": message, **({"quickReply": {"items": items}} if items else {})}],
    )


async def reply_flex_message(reply_token: str | None, alt_text: str, contents: dict) -> bool:
    return await _dispatch_line_response(
        reply_token,
        lambda token: _reply_flex_message_api(token, alt_text, contents),
        lambda user_id: push_flex_message(user_id, alt_text, contents),
        [{"type": "flex", "altText": alt_text, "contents": contents}],
    )


async def _reply_messages(reply_token: str | None, messages: list[dict]) -> bool:
    """作ってあるメッセージ（文・ボタン）を1回の返信でまとめて送る（LINE は1回5通まで）。"""
    if _ONE_PERSON_NOTICE.get() == "said":
        if any(_states_one_person(str(message.get("text") or "")) for message in messages):
            _ONE_PERSON_NOTICE.set("kept")
        else:
            first = next((i for i, message in enumerate(messages) if message.get("type") == "text"), None)
            if first is not None:
                told = {**messages[first], "text": _with_one_person_note(str(messages[first].get("text") or ""))}
                messages = [*messages[:first], told, *messages[first + 1:]]
    messages = messages[:5]
    return await _dispatch_line_response(
        reply_token,
        lambda token: _reply_messages_api(token, messages),
        lambda user_id: push_messages(user_id, messages),
        messages,
    )


router = APIRouter(prefix="/api/line", tags=["line"])

AUTOPILOT_SETUP_KEYWORD = "#autopilot-setup"
# 初回来院はカウンセリングを含めて60分。HP経由の新規獲得と同じ扱いに揃える。
FIRST_VISIT_DURATION_MINUTES = 60

# 登録情報から補った条件(assumed_*)を事実として渡してよい場面。
# 予約条件を組み立てている場面に限る（取消・質問の返信に混ぜると話が飛ぶ）。
# 「いま話している予約はどれか」が問われる場面。直前に確定した予約を事実として渡す。
_RECENT_BOOKING_SITUATIONS = {
    "reservation_status",
    "ask_datetime",
    "answer_question",
    "change_target_missing",
}

_ASSUMED_DEFAULT_SITUATIONS = {
    "ask_datetime",
    "ask_time_for_date",
    "ask_date_for_time",
    "ask_missing",
    "offer_alternatives",
    "confirm_slot",
    "no_candidates",
    "usual_confirm",
    "usual_accepted",
}
_AUTOPILOT_SETUP_MODES = {
    "autopilot_setup_name_phone",
    "autopilot_setup_reading_birth",
    "autopilot_setup_confirm_new",
}
_AUTOPILOT_BOOKING_MODES = {
    "waiting_menu",
    "waiting_datetime",
    "waiting_time_duration",
    "autopilot_confirm_usual",
    "autopilot_booking_confirm",
    "autopilot_slot_confirm",
    "adjusting",
    "autopilot_cancel_select",
    "autopilot_cancel_confirm",
    "autopilot_change_select",
    "autopilot_change_datetime",
    "autopilot_change_confirm",
    "autopilot_date_confirm",
    "autopilot_confirm_previous",
    "autopilot_entry_choice",  # ［新しく予約する］［予約を変更する］の答え待ち（_ENTRY_CHOICE_MODE）
}
# 変更の途中の場面。ここでキャンセルと言われたら、動かそうとしている予約のキャンセルとして受ける。
_CHANGE_MODES = {"autopilot_change_select", "autopilot_change_datetime", "autopilot_change_confirm"}
# 新しい予約の手続きの途中の場面。
_NEW_BOOKING_MODES = {
    "waiting_menu",
    "waiting_datetime",
    "waiting_time_duration",
    "autopilot_confirm_usual",
    "autopilot_booking_confirm",
    "autopilot_slot_confirm",
    "adjusting",
    "autopilot_date_confirm",
    "autopilot_confirm_previous",
}
_CANCEL_MODES = {"autopilot_cancel_select", "autopilot_cancel_confirm"}
# 「30分遅らせたい」「半分に」を新しい予約の言い直しにする場面（P11・P13〜P20。前回と同じ施術時間の確認・日付の聞き返しは含めない）
_RELATIVE_RESTATEMENT_MODES = {
    "waiting_time_duration",
    "waiting_datetime",
    "adjusting",
    "autopilot_slot_confirm",
    "autopilot_booking_confirm",
    "autopilot_confirm_usual",
}
# 新しい予約の枠を見せて、はい か いいえ を待っている場面
_SHOWN_SLOT_MODES = {"autopilot_slot_confirm", "autopilot_booking_confirm"}
# 押して選ぶボタンは3つまで（正解 D11・オーナー 2026-10-07）。
_MAX_CHOICE_BUTTONS = 3
# 今の予約を並べて見せるのは近い順に5件まで。超えるときは、ほかにもあることと電話の案内を一言添える（Claude Code が決めたこと）。
_MAX_LISTED_RESERVATIONS = 5
# うまくいかなかった回数（I1・I2）を数え直すまでの間と、遅刻の案内の「すぐあと」とみる間。
# 会話の下書き・確認待ちを残す長さ（その日のうち・Q43）とは別の役目なので、いっしょに変えない
_FAILURE_COUNT_WINDOW = timedelta(hours=1)
_LATE_NOTICE_FOLLOWUP_WINDOW = timedelta(hours=1)
# 「はい/いいえ」の意味をコードが解釈する場面。ここでは質問文をLLMに決めさせない。
_CODE_OWNED_QUESTION_SITUATIONS = {
    "confirm_slot",
    "usual_confirm",
    "cancel_confirm",
    "reconfirm_yes_no",
}


def _verify_signature(body: bytes, signature: Optional[str]):
    # 署名の鍵が無いときは、確かめようがないので受け付けない（素通しにしない）
    if not settings.line_channel_secret or settings.line_channel_secret == "xxx":
        raise HTTPException(status_code=403, detail="署名を確かめられません")
    if not signature:
        raise HTTPException(status_code=400, detail="署名がありません")
    hash_val = hmac.new(settings.line_channel_secret.encode(), body, hashlib.sha256).digest()
    expected = base64.b64encode(hash_val).decode()
    if not hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8")):
        raise HTTPException(status_code=403, detail="署名が不正です")


async def _get_setting(db: AsyncSession, key: str, default: str = "") -> str:
    row = (await db.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
    return row.value if row else default


async def _get_line_display_name(user_id: str) -> str | None:
    if not settings.line_channel_access_token or settings.line_channel_access_token == "xxx":
        return None
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"https://api.line.me/v2/bot/profile/{user_id}",
                headers={"Authorization": f"Bearer {settings.line_channel_access_token}"},
                timeout=8,
            )
            if resp.status_code == 200:
                return resp.json().get("displayName")
    except Exception as e:
        logger.warning("LINE profile fetch failed: %s", e)
    return None


def _format_usual_shortcut_text(
    menu_name: str | None, duration_minutes: int, practitioner_name: str | None = None
) -> str:
    content = f"{menu_name} {duration_minutes}分" if menu_name else f"{duration_minutes}分"
    if practitioner_name:
        return f"⭐️いつもの（{content}・担当: {practitioner_name}）"
    return f"⭐️いつもの（{content}）"


def _build_setup_retry_quick_reply_items(include_confirm: bool = False) -> list[dict]:
    items: list[dict] = []
    if include_confirm:
        items.append({"type": "action", "action": {"type": "message", "label": "はい", "text": "はい"}})
    items.append(
        {
            "type": "action",
            "action": {
                "type": "message",
                "label": "入力をやり直す",
                "text": "本人確認をやり直す",
            },
        }
    )
    return items


def _conversation_is_expired(state: dict, now: datetime | None = None) -> bool:
    """途中の会話（下書き・確認待ち・本人確認の入力）を捨てるか。残すのはその日のうちだけ（Q43・オーナー 2026-12-19）。

    同じ日なら何時間あいても残す。時間がたってからの「はい」は、確定の直前に取れるかを見直す（CD31・D8）。
    """
    if state.get("mode") not in _AUTOPILOT_SETUP_MODES | _AUTOPILOT_BOOKING_MODES:
        return False
    raw_last_activity = state.get("last_activity_at")
    if not raw_last_activity:
        return False
    try:
        last_activity = datetime.fromisoformat(str(raw_last_activity))
        current = now or now_jst()
        if last_activity.tzinfo is None:
            last_activity = last_activity.replace(tzinfo=JST)
        return current > last_activity and last_activity.astimezone(JST).date() != current.astimezone(JST).date()
    except (TypeError, ValueError):
        return False


# 施術時間として受け取ってよい範囲。これを外れる数字は時間ではない。
_MIN_STATED_DURATION = 10
_MAX_STATED_DURATION = 240


# 施術時間を言っている言葉（「1時間」「一時間半」）。長さそのものは services/spoken_minutes.py が読む
_DURATION_WORDS = re.compile(r"[0-9０-９一二三四五六七八九十半]\s*時間")
# 変更の文で施術時間の長さを言った形。「四十分」「一時間」「半分」
_LENGTH_IN_WORDS = re.compile(r"[0-9一二三四五六七八九十半]\s*(?:時間|分)")


async def _conditions_stated_in(db: AsyncSession, text: str, parsed: dict | None) -> set[str]:
    """この1通で本人が言った予約の条件（日付・時刻・施術時間・メニュー）。"""
    stated: set[str] = set()
    body = unicodedata.normalize("NFKC", text or "")
    if _stated_duration(text, parsed):
        stated.add("duration_minutes")
    if (parsed or {}).get("date") and _day_said_in(text, parsed):
        stated.add("date")
    # 「1時間で」は長さ。「2時間後で」「30分前に」は、いま見せている時刻からの言い直し
    if (parsed or {}).get("time") and (
        _mentions_clock_time(text) or re.search(r"\d\s*(?:時間(?:\s*半)?|分)\s*[後前]", body)
    ):
        stated.add("time")
    if await _menu_named_in_text(db, text) is not None:
        stated.add("menu_id")
    # 担当の言い直し（「院長先生がいいです」「時田先生で」）。確認中の予約の担当と比べるのは _booking_conditions_changed
    if _may_name_practitioner(text, parsed) and await _extract_requested_practitioner(db, text, parsed) is not None:
        stated.add("practitioner_id")
    return stated


def _booking_conditions_changed(request_data: dict | None, draft: dict | None, *, stated: set[str]) -> bool:
    """確認中の予約と、いまの箱で、本人が言い直した条件（日付・時刻・施術時間・メニュー）が変わったか。"""
    if not stated or not request_data or not draft or not request_data.get("start_time_iso"):
        return False
    try:
        start = datetime.fromisoformat(request_data["start_time_iso"])
    except (TypeError, ValueError):
        return False
    asked = {
        "date": start.date().isoformat(),
        "time": start.strftime("%H:%M"),
        "duration_minutes": request_data.get("duration_minutes"),
        "menu_id": request_data.get("menu_id"),
        "practitioner_id": request_data.get("practitioner_id"),
    }
    return any(
        draft.get(key) not in (None, "") and str(draft.get(key)) != str(asked[key])
        for key in stated
    )


def _shown_slot(
    start_dt: datetime | None, end_dt: datetime | None, *, practitioner_id: Any, menu_id: Any
) -> dict | None:
    """いま確認している内容（日付・開始・終わり・分数・担当・メニュー）。同じ値の言い直しかを比べるために使う。"""
    if start_dt is None or end_dt is None:
        return None
    begin = start_dt.astimezone(JST) if start_dt.tzinfo else start_dt
    finish = end_dt.astimezone(JST) if end_dt.tzinfo else end_dt
    return {
        "date": begin.date().isoformat(),
        "start": begin.strftime("%H:%M"),
        "end": finish.strftime("%H:%M"),
        "duration_minutes": int((finish - begin).total_seconds() // 60),
        "practitioner_id": practitioner_id,
        "menu_id": menu_id,
    }


def _shown_reservation(reservation: Reservation | None) -> dict | None:
    if reservation is None:
        return None
    return _shown_slot(
        reservation.start_time,
        reservation.end_time,
        practitioner_id=reservation.practitioner_id,
        menu_id=reservation.menu_id,
    )


async def _menu_said_in(db: AsyncSession, text: str, parsed: dict, minutes: int | None) -> Menu | None:
    """この1通の言葉で言われたメニュー。保険診療で固定の分数より長い分数なら、保険延長（正解 C17・C10）。"""
    menu = await _menu_named_in_text(db, text)
    if menu is None:
        hint = str(parsed.get("menu_name") or parsed.get("menu_hint") or "")
        menu = await _resolve_menu(db, hint) if hint and _menu_hint_said(hint, text) else None
    if (
        menu is not None
        and minutes
        and not menu.is_duration_variable
        and minutes > int(menu.duration_minutes or 0)
        and await _menu_side(db, menu) == "insurance"
    ):
        return await _menu_for_kind_and_minutes(db, "insurance", minutes) or menu
    return menu


async def _only_repeats_shown(db: AsyncSession, text: str, parsed: dict | None, shown: dict | None) -> bool:
    """確認への返事が、確認に出ている内容をそのまま言い直しただけか（旅 J28）。

    日付・時刻・施術時間・メニュー・担当のうち、この1通の言葉で言ったものを1つずつ、いま確認している値と比べる。
    1つ以上あって、全部同じなら True。文に無い値を AI が入れてきても比べない（正解 B2・E4）。
    分からない返事として数えるかどうかだけに使い、「はい」「いいえ」の判定（confirmation.read_answer）は変えない。
    断る理由（「12時は予定があるので」）・離れたい言い方（「12時以外で」「12時からずらしたい」）・ずらす話・指名の取り下げ・
    施術者の表に無い名前は、同じ内容の言い直しではない。
    """
    if not shown:
        return False
    parsed = parsed or {}
    body = unicodedata.normalize("NFKC", text or "")
    if (
        offered_slots.gives_a_reason(text)
        or confirmation.leaves_what_it_names(text)
        or _names_shift_amount(text)
        or _slides_without_direction(text)
        or _shift_word_without_amount(text)
        or _relative_words_direction(text)
        or _LATE_NOTICE.search(body)
        or confirmation.releases_nomination(text, await _names_if_hinted(db, text))
    ):
        return False

    same: list[bool] = []
    clock = confirmation.said_clock_matches(text, shown.get("start"), shown.get("end"))
    if clock is not None:
        same.append(clock)
    elif _has_vague_time_period(text):
        return False
    if _mentions_explicit_date(text):
        same.append(bool(shown.get("date")) and str(parsed.get("date") or "")[:10] == str(shown["date"]))
    minutes = _stated_duration(text, parsed)
    if minutes:
        same.append(str(minutes) == str(shown.get("duration_minutes")))
    menu = await _menu_said_in(db, text, parsed, minutes)
    if menu is not None:
        same.append(str(menu.id) == str(shown.get("menu_id")))
    elif "自費" in body or "保険" in body:
        shown_menu = await db.get(Menu, int(shown["menu_id"])) if shown.get("menu_id") else None
        side = await _menu_side(db, shown_menu)
        if ("自費" in body and side != "self") or ("保険" in body and side != "insurance"):
            return False
    name_said = bool(parsed.get("practitioner")) and str(parsed["practitioner"]) in body
    if name_said or _NAMES_PRACTITIONER_HINT.search(text or ""):
        named = await _extract_requested_practitioner(db, text, parsed)
        if named is not None:
            same.append(str(named.id) == str(shown.get("practitioner_id")))
        elif name_said:
            return False
    return bool(same) and all(same)


# 確認への返事のうち、予約の希望ではない部分（電話・到着・終わりの時刻・考えている・料金でない雑談）。中の日時は頼んだ日時ではない
_NOT_ABOUT_THE_SLOT = re.compile(r"電話|連絡|返事|返信|検討|考え(?!て)|到着|着[くきい]|終わ|帰|迎え|駐車|払")
# 理由で終わる部分（「明日から旅行なので」「朝早いので」）。「15時がいいので」は希望のまま
_ENDS_AS_REASON = re.compile(r"(?<!いい)(?<!良い)(?<!よい)(?:ので|ため|だから|ですから|ますから)$")
# 時間帯の言葉の入ったあいさつ（「夜分にすみません」「朝からすみません」）
_TIME_OF_DAY_GREETING = re.compile(r"夜分|[朝昼夜晩]\S{0,5}(?:すみません|すいません|失礼|恐れ入|ごめん|申し訳|ありがと)")
# 前に言ったことを取り下げて言い直す言い方。あとに言ったほうが希望（「14時じゃなくて15時で」）
_TAKES_BACK = re.compile(r"(?:で|じゃ|では)なく(?:て)?|(?:を|は)やめて")
# 質問の形でも、枠を頼んでいる・空きを聞いている言い方（正解 A35）
_ASKS_FOR_A_SLOT = re.compile(
    r"空[いき]|あいて|(?:いい|良い|よい|よろしい|大丈夫)(?:です|でしょう)?か|取れ|とれ|でき|出来|可能|変え|替え|変更|行け|お願い|入れ|どう"
)
# 「18時は？」「1/11だと？」：日時だけを挙げてたずねる形
_ENDS_AS_A_TOPIC = re.compile(r"(?:は|なら|だと|だったら)\s*[?？]*\s*$")
_ASKS_ABOUT_OPENINGS = re.compile(r"空[いき]|あいて|埋ま")
_AS_MUCH_AS_POSSIBLE = re.compile(r"(?:でき|出来)るだけ(?!早|はや)|なるべく(?!早|はや)")
_AGREES_ALONGSIDE = re.compile(r"はい|うん|ええ(?!と)|それで|大丈夫|了解|オッケー|ok", re.IGNORECASE)
# 「自費で」「保険診療に」：側（自費／保険）を頼んでいる。「保険は使えますか」「保険証」は頼んでいない
_MENU_KIND_ASKED = re.compile(
    r"(自費|保険)(?:診療|治療|施術)?(?:で(?!でき|出来|き)|に|が(?:いい|良い|よい)|を(?:お願い|希望|受け)|希望|お願い)"
)
_MENU_AS_A_TOPIC = r"(?:診療|治療|施術|延長)?(?:も|は|って|とは|について|証|料|金|が(?:き|効|使|利))"


async def _menu_wish_in(
    db: AsyncSession, rest: str, parsed: dict, minutes: int | None, shown_menu_id: Any
) -> dict[str, Any]:
    """確認中のメニューと違うメニュー（menu）・側（menu_kind）を頼んでいれば返す。無ければ空。"""
    named = await _menu_named_in_text(db, rest)
    words = "|".join(["保険", "自費", *([re.escape(named.name)] if named is not None else [])])
    if re.search(rf"(?:{words}){_MENU_AS_A_TOPIC}", rest):
        return {}
    kind = _MENU_KIND_ASKED.search(rest)
    if named is None and kind:
        wanted = "self" if kind.group(1) == "自費" else "insurance"
        current = await db.get(Menu, int(shown_menu_id)) if shown_menu_id else None
        side = await _menu_side(db, current)
        # 側の分からないメニュー（色の無いもの）の予約を、別のメニューに変えない
        return {} if side == wanted or (current is not None and side is None) else {"menu_kind": wanted}
    menu = await _menu_said_in(db, rest, parsed, minutes)
    if menu is None or is_channel_menu_name(menu.name) or str(menu.id) == str(shown_menu_id):
        return {}
    return {"menu": menu}


def _asks_for_a_slot(text: str) -> bool:
    """質問の形でも、枠を頼んでいる・空きを聞いている文か（正解 A35）。「18時は？」のように日時だけを挙げる形も同じ。"""
    return bool(_ASKS_FOR_A_SLOT.search(text)) or (
        bool(_ENDS_AS_A_TOPIC.search(text))
        and (_mentions_clock_time(text) or _mentions_explicit_date(text) or _has_vague_time_period(text))
    )


async def _wishes_unlike_shown(db: AsyncSession, text: str, parsed: dict | None, shown: dict | None) -> dict[str, Any]:
    """確認（はい／いいえ）への返事の中の、確認中の内容と違う希望だけを返す。空なら言い直しではない。

    正誤表 P19・P20・P34：確認の途中で違う日付・時刻・時間帯・担当・メニュー・分数を言われたら、同じ確認を出し直さず、
    そこだけ差し替えて確認し直す（A06・A07・A11・A20・A22・A25・A35・A47・A59）。日時・担当・分数は、
    この1通の言葉にあるものだけを比べる（AI が文脈から入れた値は使わない・正解 B2・E4）。
    断る理由・ついでの連絡・取り下げた値（「14時じゃなくて15時で」の14時）は希望に数えない。
    鍵：date・date_undecided（日の決まらない時期）・time・period（時間帯の範囲）・practitioner・duration_minutes・menu・menu_kind
    """
    parsed = parsed or {}
    body = unicodedata.normalize("NFKC", text or "")
    if (
        not shown
        or parsed.get("needs_human")
        or _asks_to_cancel(text, parsed)
        or _LATE_NOTICE.search(body)
        or shorten_offer.is_price_topic(text)
        or _names_shift_amount(text)
        or _slides_without_direction(text)
        or _shift_word_without_amount(text)
        or _relative_words_direction(text)
    ):
        return {}
    said = "、".join(
        part
        for part in _CLAUSE_BREAK.split(body)
        if part
        and not offered_slots.gives_a_reason(part)
        and not _NOT_ABOUT_THE_SLOT.search(part)
        and not _ENDS_AS_REASON.search(part.strip())
    )
    rest = _TAKES_BACK.split(said)[-1]
    if not rest.strip() or (parsed.get("intent") == "question" and not _asks_for_a_slot(rest)):
        return {}

    wishes: dict[str, Any] = {}
    minutes = _stated_duration(rest, parsed)
    if minutes and str(minutes) != str(shown.get("duration_minutes")):
        wishes["duration_minutes"] = minutes
    if confirmation.asks_for_time(rest, parsed.get("time")) and not confirmation.asks_for_time(rest, shown.get("start")):
        wishes["time"] = str(parsed["time"])[:5]
    window = _vague_time_window(rest)
    if (
        window
        and _has_vague_time_period(rest)
        and not _mentions_clock_time(rest)
        and not _TIME_OF_DAY_GREETING.search(rest)
    ):
        start = _parse_hhmm(shown.get("start"))
        inside = start is not None and window[0] <= start.hour * 60 + start.minute < window[1]
        if not (inside and _AGREES_ALONGSIDE.search(body)):
            wishes["period"] = window
    if confirmation.leaves_what_it_names(rest):
        # 「12/29以外で」「上田先生ではなく」：離れたいだけで、何がよいかは言っていない
        return wishes
    if _day_said_in(rest, parsed) and parsed.get("date") and str(parsed["date"])[:10] != str(shown.get("date")):
        wishes["date"] = str(parsed["date"])[:10]
    if undecided_away_from(parsed, shown.get("date")):
        # 「やっぱり来月で」：確認中の日はやめる。日は決まっていないので、何日かを聞く（D20）
        wishes["date_undecided"] = True
    if _may_name_practitioner(rest, parsed) and not confirmation.releases_nomination(rest, await _names_if_hinted(db, rest)):
        named = await _extract_requested_practitioner(db, rest, parsed)
        if named is not None and str(named.id) != str(shown.get("practitioner_id")):
            wishes["practitioner"] = named
    wishes.update(await _menu_wish_in(db, rest, parsed, minutes, shown.get("menu_id")))
    return wishes


def _shown_picked_slot(draft: dict) -> dict | None:
    """選んだ枠の確認（autopilot_slot_confirm）に出している内容。形は _shown_slot と同じ。"""
    picked = draft.get("autopilot_picked_slot")
    if not isinstance(picked, dict) or not picked.get("start"):
        return None
    return {
        "date": picked.get("date"),
        "start": picked.get("start"),
        "end": picked.get("end"),
        "duration_minutes": _shown_minutes(draft, "autopilot_slot_confirm"),
        "practitioner_id": picked.get("practitioner_id"),
        "menu_id": draft.get("menu_id"),
    }


async def _drop_end_already_met(
    db: AsyncSession, user_id: str, text: str, parsed: dict, *, mode: str | None, draft: dict, request_id: str | None
) -> dict:
    """確認中の枠がもう満たしている「4時までに終わりたい」を、条件の言い直しとして残さない（正解 D8・D13）。

    残すと、15:00〜15:40 の確認を取り下げて、ほかの枠を並べ直す。ほかの希望（「早い時間に」「60分で」）も言われていれば、そのまま残す。
    """
    limit = said_end(text, parsed.get("constraints"))
    if (
        limit is None
        or mode not in {"autopilot_slot_confirm", "autopilot_booking_confirm", "autopilot_change_confirm"}
        or _relative_words_direction(text)
        or _slides_without_direction(text)
        or _shift_word_without_amount(text)
    ):
        return parsed
    if mode == "autopilot_slot_confirm":
        shown = _shown_picked_slot(draft)
    elif mode == "autopilot_change_confirm":
        shown = _shown_slot(
            _parse_iso_datetime(draft.get("autopilot_change_start_time_iso")),
            _parse_iso_datetime(draft.get("autopilot_change_end_time_iso")),
            practitioner_id=draft.get("autopilot_change_practitioner_id"),
            menu_id=None,
        )
    else:
        asked = (await get_request(db, request_id, line_user_id=user_id) if request_id else None) or {}
        shown = _shown_slot(
            _parse_request_start(asked),
            _parse_iso_datetime(asked.get("end_time_iso")),
            practitioner_id=asked.get("practitioner_id"),
            menu_id=asked.get("menu_id"),
        )
    end = _parse_hhmm((shown or {}).get("end"))
    # 「4時までに終わるよう30分早めてください」は、ずらした枠の終わりで見る（正解 F9・A19）
    shift = _shift_request_minutes(text)
    if end is None or end.hour * 60 + end.minute + (shift or 0) > limit:
        return parsed
    if shift:
        return {**parsed, "constraints": []}
    # 「60分で4時までに終わりますか？」：質問の形でも、確認中と違う分数を言われていれば探し直す（正解 D17・CD42）
    minutes = _stated_duration(text, parsed)
    settled = {**parsed, "constraints": []}
    if (minutes and minutes != shown["duration_minutes"]) or await _wishes_unlike_shown(db, text, settled, shown):
        return parsed
    return settled


def _shown_minutes(draft: dict, mode: str | None) -> int | None:
    """いま患者さんに見せている施術時間（確認中の選んだ枠の長さ・出してある候補の長さ）。"""
    if mode == "autopilot_slot_confirm":
        picked = draft.get("autopilot_picked_slot") or {}
        try:
            start = datetime.strptime(str(picked["start"]), "%H:%M")
            end = datetime.strptime(str(picked["end"]), "%H:%M")
        except (KeyError, ValueError):
            return None
        return int((end - start).total_seconds() // 60)
    offer = draft.get("autopilot_offer") or {}
    minutes = offer.get("duration_minutes") or draft.get("autopilot_offer_duration")
    return int(minutes) if minutes else None


def _shown_original(draft: dict, fallback: int) -> int:
    """案内していた施術時間（出してある候補の長さ）。無ければ fallback。最初に言われた分数の控えに使う。"""
    return int(_shown_minutes(draft, None) or fallback)


def _stated_duration(text: str, parsed: dict | None) -> int | None:
    """本人がこの1通で言った施術時間。

    AIの読み取りの分数は、文に施術時間の言葉（「40分」「1時間」）があるときだけ使う。AIは前回・いつもの
    分数を文脈から入れてくることがあり、10/20 の実機では「来週の月曜日午前中」で入った60分が、
    先に言った40分を上書きした（正解 C8①・B2）。
    """
    text = _without_refused_shift(text)
    said = _extract_duration_minutes(text)
    if said:
        return said
    if shorten_offer.asks_longest(text):
        # 「最大何分だったら空いてますか」「できるだけ長く」は、分数を言ったのではない（正解 D22）。AI はメニューの上限を入れてくる
        return None
    if lengths_are_not_wished(text):
        # 「もう20分枠以外空いてないってこと？」の20分は、案内した枠を指しているだけで希望ではない（正解 D24）。AI は20分を入れてくる
        return None
    ai_minutes = (parsed or {}).get("duration_minutes")
    if ai_minutes and _DURATION_WORDS.search(unicodedata.normalize("NFKC", text or "")):
        return int(ai_minutes)
    return None


def _menu_hint_said(hint: str, text: str) -> bool:
    """AIが院のメニューに当てはめた名前が、この1通の言葉から来ているか（正解 C13・B2）。

    言い方が違ってもよい（「産後のケア」→産ケア、「パーソナル」→パーソナライズ）ので、名前と本文が
    2文字以上つながって重なるか、「自費」「保険」の言葉がそのメニューの側と合うかで見る。
    AIは前回・いつもの メニューを文脈から入れてくることがある（10/20 の実機：「40分でお願いしたい」で
    マッスルセラピーが入った）。言葉の無いメニューは、本人が言ったことにしない。
    「延長」は施術時間を延ばす言葉でもあるので、それだけでは「保険延長」を選んだことにしない（「予約を延長できますか」）。
    """
    name = unicodedata.normalize("NFKC", hint or "").replace("延長", "")
    body = unicodedata.normalize("NFKC", text or "")
    return any(name[i:i + 2] in body for i in range(len(name) - 1))


def _extract_duration_minutes(text: str) -> int | None:
    """患者が述べた施術時間を取り出す。

    以前は本文が数字だけなら何でも施術時間として採っていたため、
    候補への返答「2」で duration_minutes=2 が箱に入っていた。
    「10時30分」の「30分」も施術時間として拾っていた（2026-09-07 実機）。
    「1時間30分で」は90分、「1時間で」は60分（ERRORS.md 2026-09-08）。
    """
    minutes = stated_length(text, shortest=_MIN_STATED_DURATION, longest=_MAX_STATED_DURATION)
    if minutes:
        return minutes
    bare = (text or "").strip()
    if bare.isdigit():
        minutes = int(bare)
        return minutes if _MIN_STATED_DURATION <= minutes <= _MAX_STATED_DURATION else None
    return None


async def _get_latest_reservation_for_line_user(db: AsyncSession, line_user_id: str) -> dict | None:
    # 変更の申請で押さえただけの枠（HOLD）と、期限切れ・却下は、取った予約ではないので「前回」に数えない（正解 C6・C8。
    # Claude Code が決めたこと）
    result = await db.execute(
        select(Reservation, Menu)
        .join(Patient, Reservation.patient_id == Patient.id)
        .outerjoin(Menu, Reservation.menu_id == Menu.id)
        .where(
            Patient.line_id == line_user_id,
            Reservation.status.not_in(("CANCELLED", "HOLD", "EXPIRED", "REJECTED")),
        )
        .order_by(Reservation.created_at.desc())
        .limit(1)
    )
    row = result.first() if hasattr(result, "first") else None
    if inspect.isawaitable(row):
        row = await row
    if not row:
        return None

    try:
        reservation, menu = row
    except Exception:
        return None

    if not getattr(reservation, "start_time", None) or not getattr(reservation, "end_time", None):
        return None
    duration = int((reservation.end_time - reservation.start_time).total_seconds() // 60)
    return {
        "menu_id": reservation.menu_id,
        # メニューの無い予約（初回の60分など）は空のまま。仮の名前を入れると、患者さんへの案内に出る
        "menu_name": menu.name if menu else None,
        "duration_minutes": duration,
    }


# 前回がホットペッパーからの予約で、施術時間をまだ本人に確かめていない（値はその分数・正解 C15）
_PREVIOUS_MINUTES_KEY = "previous_minutes_unconfirmed"


async def _previous_visit_for_booking(db: AsyncSession, latest: dict | None) -> dict | None:
    """前回の予約を、新しい予約の補いに使う形にする。

    - 予約の入り口のメニュー（ホットペッパー・ホームページ）は引き継がない（正解 C14）
    - 前回がホットペッパーからの予約なら自費診療（マッスルセラピー）で受け、施術時間は決めつけずに
      確かめる印を付ける（正解 C15・オーナー 2026-10-07：院が いつもの を決めるまでは）
    - 前回が「ホームページ」（ホームページ予約の新規）なら、その60分も使わない。初回の60分は
      カウンセリングを含む枠で、施術時間ではない。メニューも施術時間も空にして、何分かを聞く（正解 C16）
    """
    if not latest or not is_channel_menu_name(latest.get("menu_name")):
        return latest
    if latest.get("menu_name") == HOTPEPPER_MENU_NAME:
        self_pay = await _configured_menu(db, "self")
        menu = {"menu_id": self_pay.id, "menu_name": self_pay.name} if self_pay else {"menu_id": None, "menu_name": None}
        return {**latest, **menu, "minutes_unconfirmed": True}
    return {**latest, "menu_id": None, "menu_name": None, "duration_minutes": None}


async def _get_patient_default_preset(db: AsyncSession, patient: Patient | None) -> dict | None:
    """患者のデフォルト設定からいつものプリセットを返す。
    default_menu_id が設定されていれば返す。preferred_practitioner_id は任意。
    """
    default_menu_id = getattr(patient, "default_menu_id", None) if patient else None
    if not patient or not default_menu_id:
        return None
    menu = (
        await db.execute(select(Menu).where(Menu.id == default_menu_id, Menu.is_active == True))
    ).scalar_one_or_none()
    if not menu:
        return None
    if getattr(patient, "line_autopilot_enabled", False) and is_channel_menu_name(menu.name):
        # 予約の入り口のメニュー（ホットペッパー・ホームページ）は LINE の自動予約とは関係がないので、
        # いつもの にしない（正解 C14・オーナー 2026-10-07）
        return None
    duration = getattr(patient, "default_duration", None) or menu.duration_minutes
    practitioner_id = None
    practitioner_name = None
    preferred_practitioner_id = getattr(patient, "preferred_practitioner_id", None)
    if preferred_practitioner_id:
        practitioner = (
            await db.execute(select(Practitioner).where(Practitioner.id == preferred_practitioner_id))
        ).scalar_one_or_none()
        if practitioner:
            practitioner_id = practitioner.id
            practitioner_name = practitioner.name
    return {
        "menu_id": menu.id,
        "menu_name": menu.name,
        "duration_minutes": duration,
        "practitioner_id": practitioner_id,
        "practitioner_name": practitioner_name,
    }


async def _resolve_booking_defaults(
    db: AsyncSession,
    *,
    user_id: str,
    patient: Patient | None,
) -> dict:
    """患者が指定しなかった条件を、当院の登録情報から補う。

    受付が台帳を見て「いつもの時田先生・60分でお探ししますね」と言えるのと同じ。
    「いつもの」ボタンを押さない患者にも同じ前提で探せるようにする。
    ここで入る値は患者が今回述べたものではないため assumed_* を立て、
    返信では断言させず必ず確認させる（プロンプト側で扱う）。

    優先順位は「スタッフ設定 → 前回の内容 → 初回扱い」。
    初回扱い（60分・院長）は**来院実績がまったく無い人だけ**に適用する。
    メニューが決まらなかったことを初回の根拠にしてはいけない。
    """
    # ① スタッフが個人管理に設定した「いつもの」が最優先。
    preset = await _get_patient_default_preset(db, patient)
    if preset:
        defaults = {
            "menu_id": preset["menu_id"],
            "menu_name": preset["menu_name"],
            "duration_minutes": preset["duration_minutes"],
            "assumed_menu": preset["menu_name"],
        }
        if preset.get("practitioner_id"):
            defaults.update(
                {
                    "practitioner_id": preset["practitioner_id"],
                    "practitioner_name": preset["practitioner_name"],
                    "assumed_practitioner": preset["practitioner_name"],
                }
            )
        return defaults

    # ② 来院実績があれば前回の内容を引き継ぐ。担当は勝手に決めない。
    latest = await _previous_visit_for_booking(db, await _get_latest_reservation_for_line_user(db, user_id))
    if latest:
        defaults = {
            "menu_id": latest.get("menu_id"),
            "menu_name": latest["menu_name"],
            "duration_minutes": latest["duration_minutes"],
            "assumed_menu": latest["menu_name"],
        }
        if latest.get("minutes_unconfirmed"):
            defaults[_PREVIOUS_MINUTES_KEY] = latest["duration_minutes"]
        return defaults

    # ③ 来院実績が無い＝LINE連携時に予約システムで照合できなかった新規の人。
    #    HP経由の新規獲得と同じ扱い（60分・院長優先）はこの人だけに適用する。
    defaults = {
        "duration_minutes": FIRST_VISIT_DURATION_MINUTES,
        "assumed_duration": FIRST_VISIT_DURATION_MINUTES,
        "first_visit": True,
    }
    director = (
        await db.execute(
            select(Practitioner)
            .where(Practitioner.bookable(), Practitioner.role == "院長")
            .order_by(Practitioner.display_order)
        )
    ).scalars().first()
    if director:
        defaults.update(
            {
                "practitioner_id": director.id,
                "practitioner_name": director.name,
                "assumed_practitioner": director.name,
            }
        )
    return defaults


async def _build_menu_quick_reply_items(
    db: AsyncSession,
    line_user_id: str | None = None,
    patient: Patient | None = None,
    include_usual: bool = True,
) -> list[dict]:
    """メニューを聞くときのボタン。

    自動予約の人（正解 C9・オーナー 2026-10-07）：いつもの がある人は［⭐️いつもの］［保険診療］［自費診療］［相談したい］、
    いつもの が無いリピーターは後ろの3つ。初回の人にはメニューを聞かない（ボタン無し）。
    院のメニューを全部は並べない（ホットペッパーのような患者さんに見せないものまで出る・数が多いと横に送る）。
    患者さんはメニューの中身までは覚えていないので、保険か自費か・相談かの大きな分け方で受ける
    （院長には実物を見せてから相談＝変わる可能性あり）。
    自動予約でない人は、これまでどおり いつもの（登録か前回）だけ。
    """
    preset = await _get_patient_default_preset(db, patient)
    if patient is not None and getattr(patient, "line_autopilot_enabled", False):
        items: list[dict] = []
        if preset and include_usual:
            usual_text = _format_usual_shortcut_text(
                preset["menu_name"], preset["duration_minutes"], preset["practitioner_name"]
            )
            items.append({"type": "action", "action": {"type": "message", "label": "⭐️いつもの", "text": usual_text}})
        if not preset and not (await _get_latest_reservation_for_line_user(db, line_user_id) if line_user_id else None):
            return []
        return items + _menu_kind_quick_reply_items("menu_kind")
    if preset:
        quick_text = _format_usual_shortcut_text(
            preset["menu_name"], preset["duration_minutes"], preset["practitioner_name"]
        )
    else:
        latest = await _get_latest_reservation_for_line_user(db, line_user_id) if line_user_id else None
        if not latest:
            return []
        quick_text = _format_usual_shortcut_text(latest["menu_name"], latest["duration_minutes"])
    return [
        {
            "type": "action",
            "action": {"type": "message", "label": "⭐️いつもの", "text": quick_text},
        }
    ]


async def _resolve_menu(db: AsyncSession, menu_name: str | None) -> Menu | None:
    if not menu_name:
        return None
    exact = (
        await db.execute(select(Menu).where(Menu.is_active == True, Menu.name == menu_name).limit(1))
    ).scalar_one_or_none()
    if exact:
        return exact
    menus = (await db.execute(select(Menu).where(Menu.is_active == True))).scalars().all()
    for m in menus:
        if m.name in menu_name or menu_name in m.name:
            return m
    return None


def _menu_duration_bounds(menu: Menu) -> tuple[int, int]:
    min_minutes = int(menu.duration_minutes)
    max_minutes = int(menu.max_duration_minutes or menu.duration_minutes)
    if max_minutes < min_minutes:
        max_minutes = min_minutes
    return min_minutes, max_minutes


def _is_valid_duration_for_menu(menu: Menu, duration: int) -> bool:
    """メニューの登録の刻みで見た、受けてよい施術時間か。ホームページの予約（web_reserve）も使うので、
    LINE のための変更はここに入れない（LINE は _is_valid_duration_for_line_menu）。"""
    min_minutes, max_minutes = _menu_duration_bounds(menu)
    return min_minutes <= duration <= max_minutes and (duration - min_minutes) % 10 == 0


def _is_valid_duration_for_line_menu(menu: Menu, duration: int) -> bool:
    """LINE の自動予約で受けてよい施術時間か。

    LINE の自動予約では、施術時間を5分刻みで受ける（Claude Code が決めたこと CD43。正解 D16 の例が45分のため）。
    メニューの登録の刻み（マッスルセラピーは10分）で45分を弾いていた。下限20分（X6）とメニューの上限は
    ここでは変えない（下限は _assert_bookable_duration と、施術時間を20分に引き上げる処理が守る）。
    時間が決まっているメニュー（上限と下限が同じ）は、その分数だけ。
    ホームページの予約には当てない（CD28）。
    """
    min_minutes, max_minutes = _menu_duration_bounds(menu)
    step = LINE_MINUTE_STEP if max_minutes > min_minutes else 10
    return min_minutes <= duration <= max_minutes and (duration - min_minutes) % step == 0


async def _find_line_patient(db: AsyncSession, user_id: str) -> Patient | None:
    """LINE の人に紐づく患者。同じIDが複数の患者に付いていたら、自動予約を有効にした方を返す
    （受信キューの振り分けと同じ判定。順番を決めずに1件取ると、有効な人が無言になることがあった）。"""
    return (
        await db.execute(
            select(Patient)
            .where(Patient.line_id == user_id)
            .order_by(Patient.line_autopilot_enabled.desc(), Patient.id)
            .limit(1)
        )
    ).scalar_one_or_none()


def _button_answer_meaning(button_answer: dict) -> dict:
    """押されたボタンの意味（正解 H3）。はい／いいえは確認への答え、メニューの種類は新しい予約のメニューへの答え。"""
    if button_answer.get("menu_kind"):
        return {"intent": "new", "polarity": "none", "has_reservation_intent": True}
    polarity = "affirmative" if button_answer.get("answer") == "yes" else "negative"
    return {"intent": "other", "polarity": polarity, "has_reservation_intent": False}


class _SetupEntry(Enum):
    """まだ自動予約とつながっていない人の1通を、本人確認でどう受けるか。"""

    GOING = "going"  # 合言葉、または本人確認の途中
    START = "start"  # 予約の話。ここから本人確認を始める（正解 A14）
    HELLO = "hello"  # 予約の話でない1通（お知らせへの返事など）。ここからも本人確認を始める（正解 A15）
    AGAIN = "again"  # 日付が変わった途中の人の、入力の続き。はじめから聞き直す


# はじめて受ける1通への最初の一言。日付が変わった人には、なぜもう一度聞くかを言う（Claude Code が決めたこと）
_SETUP_OPENINGS = {
    _SetupEntry.START: "ご連絡ありがとうございます。COCO整骨院の自動受付です。\n",
    _SetupEntry.HELLO: (
        "ご連絡ありがとうございます。COCO整骨院の自動受付です。\n"
        "LINEでご予約・変更・キャンセルがいつでもできるようになりました。先にお名前と電話番号を登録していただくと、次のご予約がすぐに取れます。\n"
    ),
    _SetupEntry.AGAIN: "日付が変わったため、ご本人の確認をはじめからお願いします。\n",
}
# お名前と電話番号を最後に聞いた日と、その始まり方。予約の話でない文に、続けて聞かないために残す（正解 A15）
_SETUP_ASKED_KEY = "setup_asked"
_SETUP_ASK_AGAIN_AFTER = timedelta(days=30)


async def _setup_entry(db: AsyncSession, user_id: str, text: str | None, *, sticker: bool = False) -> _SetupEntry | None:
    """自動予約とつながっていない人の1通を受けるか。受けないとき（None）は、返信も記録もしない。会話の状態は読むだけで作らない。

    text は文字の1通。文字でないものは None（本人確認の途中なら受ける。始まりにするのはスタンプだけ・正解 A15）。
    """
    if (text or "").strip() == AUTOPILOT_SETUP_KEYWORD:
        return _SetupEntry.GOING
    state = await peek_user_state(db, user_id, wait_for_turn=True)
    in_setup = state["mode"] in _AUTOPILOT_SETUP_MODES
    if settings.line_autopilot_open_to_all is not True:
        return _SetupEntry.GOING if in_setup else None
    if in_setup and not _conversation_is_expired(state):
        chats = (
            text and _only_answered_hello(state) and not _split_setup_phone(text)[0]
            and (line_entry.needs_no_answer(text) or _only_tells_arrival(text))
        )
        return None if chats and not _says_only_stop_procedure(text) else _SetupEntry.GOING
    if not text:
        return _SetupEntry.HELLO if sticker and not _asked_identity_recently(state) else None
    people, menus = await _practitioner_names(db), await _setup_menu_names(db)
    if _talks_about_booking(text, practitioners=people, menus=menus):
        return _SetupEntry.START
    if in_setup and _continues_identity_input(text, state["mode"]):
        return _SetupEntry.AGAIN
    if _split_setup_phone(text)[0] and _name_in_first_message(text, practitioners=people, menus=menus):
        return _SetupEntry.HELLO  # お名前と電話番号がそろった文は、いつ届いても受ける
    if line_entry.asks_to_register(text, just_asked=in_setup):
        return _SetupEntry.HELLO
    if _asked_identity_recently(state) or _only_tells_arrival(text) or line_entry.declines(text):
        return None
    return _SetupEntry.HELLO


def _asked_identity_recently(state: dict) -> bool:
    asked = (state.get("context_data") or {}).get(_SETUP_ASKED_KEY) or {}
    try:
        return now_jst().date() - date.fromisoformat(str(asked.get("on"))) < _SETUP_ASK_AGAIN_AFTER
    except ValueError:
        return False


def _only_answered_hello(state: dict) -> bool:
    """予約の話でない1通から始まり、まだお名前も電話番号も希望も受け取っていないか。"""
    context, draft = state.get("context_data") or {}, state.get("draft") or {}
    return (
        state["mode"] == "autopilot_setup_name_phone"
        and (context.get(_SETUP_ASKED_KEY) or {}).get("entry") == _SetupEntry.HELLO.value
        and not (draft.get("setup_name") or draft.get("setup_phone") or context.get(_SETUP_WISH_KEY))
    )


async def _start_identity_check(db: AsyncSession, user_id: str, opening: _SetupEntry) -> None:
    """合言葉なしの本人確認を始める。前の会話の下書き・前の日の希望は持ち込まない。"""
    asked = (await peek_user_state(db, user_id))["context_data"].get(_SETUP_ASKED_KEY) or {}
    entry = asked.get("entry") if opening is _SetupEntry.AGAIN and asked.get("entry") else opening.value
    await reset_user_conversation(db, user_id, mode="autopilot_setup_name_phone", reason=f"setup_{opening.value}")
    await _forget_identity_progress(db, user_id)
    await _remember_identity_was_asked(db, user_id, entry)
    clear_debounce(user_id)


async def _remember_identity_was_asked(db: AsyncSession, user_id: str, entry: str) -> None:
    await set_context_value(db, user_id, _SETUP_ASKED_KEY, {"on": now_jst().date().isoformat(), "entry": entry})


def _continues_identity_input(text: str, mode: str | None) -> bool:
    """日付が変わったあとに届いた、本人確認の入力の続きか（氏名・電話番号・生年月日・出していたボタンの答え）。"""
    phone, body = _split_setup_phone(text)
    if phone or _split_reading_and_birth_date(body)[1] or _ASKS_TO_RETYPE.search(text):
        return True
    if mode == "autopilot_setup_confirm_new" and confirmation.agrees_only(text, confirmation.REGISTER):
        return True
    rest = re.sub(r"\s+", "", line_entry.without_courtesies(text))
    name = (written_name(text, with_phone=False) or "").replace(" ", "")
    says_name = rf"(?:(?:お?名前|氏名|名字|私|わたし)(?:は|:)?)?{re.escape(name)}(?:です|と(?:申|もう)します|と(?:言|い)います)?"
    return bool(name) and re.fullmatch(says_name, rest) is not None


def _autopilot_is_globally_enabled() -> bool:
    return getattr(settings, "line_autopilot_enabled", False) is True


# 電話番号の形をしたもの。「090-1234-5678 10時に」の「10」を、電話番号の続きと読まない
_SETUP_PHONE = re.compile(
    r"(?<!\d)(?:\+?81[-ー‐−–— ]?|0)\d{1,4}[-ー‐−–— ]?\d{1,4}[-ー‐−–— ]?\d{3,4}(?!\d)"
)
_SETUP_PHONE_LOOSE = re.compile(r"(?:\+81|81|0)[0-9－ー -]{8,16}")


def _split_setup_phone(text: str | None) -> tuple[str | None, str]:
    """電話番号と、それを除いた残り（NFKC）。"""
    body = unicodedata.normalize("NFKC", text or "")
    shaped = (m for m in _SETUP_PHONE.finditer(body) if len(re.sub(r"\D", "", m.group(0))) >= 10)
    match = next(shaped, None) or _SETUP_PHONE_LOOSE.search(body)
    if match is None:
        return None, body
    return normalize_phone(match.group(0)), body[:match.start()] + "\n" + body[match.end():]


def _extract_phone_from_setup_message(text: str) -> str | None:
    return _split_setup_phone(text)[0]


def _extract_setup_name_and_phone(text: str, profile_name: str | None) -> tuple[str | None, str | None]:
    phone = _extract_phone_from_setup_message(text)
    name_source = re.sub(r"(?:\+81|81|0)[0-9０-９－ー -]{8,16}", "", text or "").strip()
    name = extract_full_name(name_source, profile_name=profile_name)
    return name, phone


# 元号の基準年。R7 → 2018+7 = 2025。単独英字（R/H/S/T/M）表記も受ける。
_ERA_BASE_YEARS = {
    "令和": 2018, "R": 2018,
    "平成": 1988, "H": 1988,
    "昭和": 1925, "S": 1925,
    "大正": 1911, "T": 1911,
    "明治": 1867, "M": 1867,
}
_SEP = r"[-/.年]"
_WESTERN_BIRTH_DATE = re.compile(
    r"(?<!\d)(19\d{2}|20\d{2})\s*" + _SEP + r"\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?"
)
_ERA_BIRTH_DATE = re.compile(
    r"(令和|平成|昭和|大正|明治|[RHSTMrhstm])\s*(\d{1,2}|元)\s*" + _SEP
    + r"\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?"
)


def _find_birth_date(normalized: str) -> tuple[date | None, int, int]:
    """西暦・和暦のどちらでも生年月日を1つ読む。読めた位置も返す。

    受付が台帳に書く形をそのまま受ける（1990-04-01 / 1990年4月1日 / S60.3.15 / 昭和60年3月15日）。
    表記を推測で補わず、読めた形だけ採用する。読めなければ聞き直す。
    """
    match = _WESTERN_BIRTH_DATE.search(normalized)
    if match:
        parts = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    else:
        match = _ERA_BIRTH_DATE.search(normalized)
        if not match:
            return None, 0, 0
        base = _ERA_BASE_YEARS.get(match.group(1)) or _ERA_BASE_YEARS.get(match.group(1).upper())
        if base is None:
            return None, 0, 0
        era_year = 1 if match.group(2) == "元" else int(match.group(2))
        parts = (base + era_year, int(match.group(3)), int(match.group(4)))
    try:
        parsed = date(*parts)
    except ValueError:
        return None, 0, 0
    # 生年月日としてありえない値は採らずに聞き直す（誤った値で他人を照合しないため）。
    if not (date(1900, 1, 1) <= parsed <= now_jst().date()):
        return None, 0, 0
    return parsed, match.start(), match.end()


def _extract_reading_and_birth_date(text: str) -> tuple[str | None, date | None]:
    # NFKC で全角数字・半角カナを揃えてから読む（受付台帳と同じ正規化）。
    normalized = unicodedata.normalize("NFKC", text or "")
    birth_date, start, end = _find_birth_date(normalized)
    if not birth_date:
        return None, None
    reading = (normalized[:start] + normalized[end:]).strip(" \u3000、,，")
    reading = re.sub(r"(?:生まれ|生年月日|うまれ)", "", reading).strip(" \u3000、,，")
    return reading or None, birth_date


# 「みほん じろう 1980…」のほか、「みほんじろう、1980…」「みほんじろうです。生年月日は1980…」。「はい、」「えっと、」は短いので読み仮名にしない
_READING_BEFORE_BIRTH = re.compile(
    r"(?:^|(?<=[\s、。,]))(?:([ぁ-んァ-ヶー]+(?:[ \t]+[ぁ-んァ-ヶー]+)?)"
    r"|(?:(?:ふりがな|フリガナ|よみがな|読み仮名|読みがな|名前|なまえ)は\s*)?"
    r"([ぁ-んァ-ヶー]{4,}?|[ぁ-んァ-ヶー]{2,}?[ \t]+[ぁ-んァ-ヶー]{2,}?)(?:(?:です|と申します|といいます)[、。,]?|[、,])\s*(?:生年月日は\s*)?)\s*$"
)


def _split_reading_and_birth_date(body: str) -> tuple[str | None, date | None, str]:
    """希望と一緒に送られた文の、読み仮名・生年月日と、それを除いた残り。

    1年より近い日付は、予約の希望の日付とみなして生年月日にしない（Claude Code が決めたこと）。
    """
    birth_date, start, end = _find_birth_date(body)
    if not birth_date or birth_date > now_jst().date() - timedelta(days=365):
        return None, None, body
    before, reading = body[:start], None
    match = _READING_BEFORE_BIRTH.search(before)
    if match:
        reading, before = match.group(1) or match.group(2), before[:match.start()]
    return reading, birth_date, before + "\n" + re.sub(r"^\s*(?:生まれ|うまれ)?(?:です)?[、。,]?", "", body[end:])


def _redact_identity_control_text(text: str) -> str:
    redacted = re.sub(r"(?<!\d)(?:19\d{2}|20\d{2})[/-]\d{1,2}[/-]\d{1,2}(?!\d)", "[生年月日]", text or "")
    redacted = re.sub(r"(?:\+81|81|0)[0-9０-９－ー -]{8,16}", "[電話番号]", redacted)
    return redacted


def _has_explicit_new_registration_intent(text: str) -> bool:
    normalized = (text or "").replace(" ", "").replace("\u3000", "")
    return any(phrase in normalized for phrase in ("新規登録", "新規利用", "初めての利用", "初めて利用", "初診です"))


async def _activate_autopilot_patient(db: AsyncSession, patient: Patient, user_id: str) -> bool:
    """LINE ID を他患者へ上書きせず、setup済み患者だけを有効化する。患者に別の LINE が結び付いているときも上書きしない。"""
    linked_patient = await _find_line_patient(db, user_id)
    if linked_patient and linked_patient.id != patient.id:
        return False
    if patient.line_id and patient.line_id != user_id:
        return False
    # スタッフが自動の返事を止めた患者さんは、どの LINE からもつながない（止めは患者さんに付く・正解 CD65・CD67）
    if patient.line_autopilot_stopped:
        return False
    patient.line_id = user_id
    patient.line_autopilot_enabled = True
    await db.flush()
    return True


async def _claim_patient_for_line(db: AsyncSession, patient: Patient, user_id: str) -> bool:
    """患者の行を押さえ、今の値を読み直してからつなぐ。2つの LINE が同時に来ても、つながるのは1つだけ（A13）。"""
    await db.refresh(patient, with_for_update=True)
    return bool(patient.is_active) and await _activate_autopilot_patient(db, patient, user_id)


async def _complete_autopilot_setup(
    db: AsyncSession,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    *,
    replay_wish: bool = False,
    newcomer: bool = False,
) -> None:
    """本人確認が済んだ。replay_wish は途中で言われた希望を受けるか、newcomer はいま新しく登録した人か。"""
    if not await _claim_patient_for_line(db, patient, user_id):
        # 結び付けられないときは、医院への電話を案内して終える（本人確認で見つからなかったときと同じ終わり方・Q42）
        await _end_identity_with_phone(db, user_id=user_id, reply_token=reply_token)
        return
    context = (await get_user_state(db, user_id)).get("context_data") or {}
    wish = _remembered_setup_wish(context) if replay_wish else None
    await clear_user_draft(db, user_id)
    await set_user_mode(db, user_id, "idle")
    await _forget_identity_progress(db, user_id)
    done = "LINE連携が完了しました。"
    if newcomer and (wish or (context.get(_SETUP_ASKED_KEY) or {}).get("entry") != _SetupEntry.HELLO.value):
        # 初回の人（正解 Q33・P38 A01）。「いつもの」は内容が無いことを伝える。日時などの希望が無ければ、日時を聞く。
        # 予約の話をしていない人（お知らせへの返事から始めた人）には聞かず、完了の返信で終える（正解 A15）
        if wish and setup_wish.ASKS_PREVIOUS_VISIT.search(wish):
            done += "\n初めてのご利用のため、「いつもの」の内容の登録はございません。"
            wish = setup_wish.without_previous_visit(wish)
        said = await _setup_wish_kinds(db, wish)
        if not (said - {setup_wish.BOOKING, setup_wish.ANYONE, setup_wish.PARTY} or _is_about_reservation(wish)):
            if setup_wish.PARTY in said:
                _ONE_PERSON_NOTICE.set("said")
            _REPLY_ACK.set(done)
            await _ask_new_booking_menu(db, user_id=user_id, reply_token=reply_token, patient=patient, text=wish or "")
            return
    if wish and reply_token:
        # 入力の途中で言われた希望を、本人確認が済んだ今、改めて受ける（連携の完了の一言を頭に付けて1通で返す）
        _REPLY_ACK.set(done)
        await _handle_text_message(
            {
                "type": "message",
                "replyToken": reply_token,
                "source": {"userId": user_id},
                "message": {"type": "text", "text": wish},
            },
            db,
        )
        if _REPLY_ACK.get() is None:
            return
        # 改めて受けた文に返信が無かったとき（完了の一言が送られていない）は、ふつうの完了の返信を送る
        _REPLY_ACK.set(None)
    if reply_token:
        await reply_to_line(
            reply_token,
            "LINE連携が完了しました。以後は予約・変更・キャンセルをLINEで承ります。",
        )


async def _find_upcoming_reservations(db: AsyncSession, patient_id: int) -> list[Reservation]:
    return list(
        (
            await db.execute(
                select(Reservation)
                .where(
                    Reservation.patient_id == patient_id,
                    Reservation.status == "CONFIRMED",
                    Reservation.start_time >= now_jst(),
                )
                .order_by(Reservation.start_time)
                .limit(30)
            )
        ).scalars().all()
    )


def _listed_stamps(reservations: list[Reservation]) -> str:
    """今の予約の日時を近い順に並べる。多いときは5件までにして、ほかにもあることを添える。"""
    listed = "、".join(_reservation_stamp(r) for r in reservations[:_MAX_LISTED_RESERVATIONS])
    return f"{listed} ほか" if len(reservations) > _MAX_LISTED_RESERVATIONS else listed


async def _find_change_target_reservation(
    db: AsyncSession,
    patient_id: int,
    recent_booking: dict | None,
) -> Reservation | None:
    """変更・取消の対象予約を決める。

    予約が2件以上あると「どれのことか」が決まらないが、直前にこの会話で
    確定した予約があるなら、患者が言っているのはまずそれ。
    それを使わずに手動退避すると、取ったばかりの予約を直せない。
    """
    reservations = await _find_upcoming_reservations(db, patient_id)
    if len(reservations) == 1:
        return reservations[0]
    if not reservations or not recent_booking:
        return None
    target_date = str(recent_booking.get("date") or "").replace("/", "-")
    target_start = str(recent_booking.get("start") or "")
    for reservation in reservations:
        start = reservation.start_time.astimezone(JST)
        if start.strftime("%Y-%m-%d") == target_date and start.strftime("%H:%M") == target_start:
            return reservation
    return None


# 確認ボタンが、どの場面の「はい/いいえ」なのか。
# ボタンを押した時点で会話が別の場面へ進んでいたら、その答えは適用しない。
_CONFIRM_FORM_MODES = {
    "slot": "autopilot_slot_confirm",
    "booking": "autopilot_booking_confirm",
    "usual": "autopilot_confirm_usual",
    "cancel": "autopilot_cancel_confirm",
    "change": "autopilot_change_confirm",
    "date": "autopilot_date_confirm",
    "previous": "autopilot_confirm_previous",
}


def _build_confirmation_quick_reply_items(form: str, reservation_id: int | str | None = None) -> list[dict]:
    """はい/いいえをボタンで受け取る。

    自由入力の「はい/いいえ」は、返信の質問文が書き換わると意味が反転する。
    2026-09-04 実機: キャンセル確認に「改めて別の日程でご予約をお取りしましょうか？」が
    足され、「いいえ。改めて連絡します」が取消の中止として処理された。
    ボタンなら「何を聞いたか」と「何に答えたか」が構造で一致する。
    reservation_id は取消の確認のとき、どの予約への答えかを見分けるために入れる（正解 Q35。2件以上なら _cancel_question_id）。
    """
    target = f"&rid={reservation_id}" if reservation_id is not None else ""
    return [
        {
            "type": "action",
            "action": {
                "type": "postback",
                "label": label,
                "data": f"action=confirm&form={form}&answer={answer}{target}",
                "displayText": label,
            },
        }
        for label, answer in (("はい", "yes"), ("いいえ", "no"))
    ]


def _slot_confirmation_plan(
    *,
    start_dt: datetime,
    end_dt: datetime,
    practitioner_name: str | None,
    menu_name: str | None = None,
    note: str | None = None,
    purpose: str = "ご予約",
) -> ReplyPlan:
    """枠の確認の骨格。日時・担当・メニューはここで決まり、LLMは言い回しだけ整える。"""
    detail, keep = _slot_detail(start_dt, end_dt, practitioner_name, menu_name)
    return ReplyPlan(
        facts=[detail],
        note=note,
        ask=f"こちらで{purpose}をお取りしてよろしいですか？",
        ask_about="よろしい",
        yes_no=True,
        keep=keep,
    )


def _slot_detail(
    start_dt: datetime,
    end_dt: datetime,
    practitioner_name: str | None,
    menu_name: str | None = None,
) -> tuple[str, list[str]]:
    """「10/9(金) 16:30〜17:30（担当: 時田・メニュー: マッスルセラピー）」と、整えた文に必ず残す語。"""
    # 予約ボードの時刻は UTC で持っているので、表示は日本時間に直す（時刻を持たない値はそのまま）
    start_dt = start_dt.astimezone(JST) if start_dt.tzinfo else start_dt
    end_dt = end_dt.astimezone(JST) if end_dt.tzinfo else end_dt
    day = _format_date_with_weekday_jp(start_dt.date())
    begin = start_dt.strftime("%H:%M")
    finish = end_dt.strftime("%H:%M")
    detail = f"{day} {begin}〜{finish}"
    parts = []
    if practitioner_name:
        parts.append(f"担当: {practitioner_name}")
    if menu_name:
        parts.append(f"メニュー: {menu_name}")
    if parts:
        detail += "（" + "・".join(parts) + "）"

    keep = [day, begin, finish]
    if practitioner_name:
        keep.append(practitioner_name)
    if menu_name:
        keep.append(menu_name)
    return detail, keep


def _done_context(
    start_dt: datetime,
    end_dt: datetime,
    practitioner_name: str | None,
    menu_name: str | None = None,
) -> dict:
    """完了の文（確定・変更・取消）に入れる事実の1行と、消えてはいけない語（reply_plan.done_plan が使う）。

    確認の文と同じ並び（_slot_detail）に、分数を足す：「12/23(水) 15:00〜16:00（60分・担当: 見本 時田）」。
    会話の読み取り（date など）とは別の名前で渡すので、「はい」の1通の読み取り次第で日付が消えることが無い。
    """
    line, keep = _slot_detail(start_dt, end_dt, practitioner_name, menu_name)
    minutes = f"{int((end_dt - start_dt).total_seconds() // 60)}分"
    if minutes not in line:
        line = line.replace("（", f"（{minutes}・", 1) if "（" in line else f"{line}（{minutes}）"
        keep = [*keep, minutes]
    return {"done_line": line, "done_keep": keep}


async def _name_of_practitioner(db: AsyncSession, practitioner_id: int | None) -> str | None:
    practitioner = await db.get(Practitioner, int(practitioner_id)) if practitioner_id else None
    return practitioner.name if practitioner else None


def _parse_iso_datetime(raw: Any) -> datetime | None:
    """保存済みのISO日時。読めなければ None（例外にしない）。"""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None


def _parse_request_start(request_data: dict | None) -> datetime | None:
    """提示済み request の開始日時。読めなければ None。"""
    return _parse_iso_datetime((request_data or {}).get("start_time_iso"))


async def _practitioner_name_of(db: AsyncSession, practitioner_id: Any, stored: str | None = None) -> str | None:
    """確認・確定の文に出す担当の名前。予約に使う施術者の番号から、施術者の表で引く（正解 D13・X3・D8）。

    予約の控え（request）には番号だけが入っていて、名前の無いことがある（旅 J28：出し直した確認から担当が消えた）。
    名前と番号を別々に持つと食い違うので、出どころは番号の1つにする。表から引けないときだけ、控えの名前を使う。
    """
    practitioner = await db.get(Practitioner, int(practitioner_id)) if practitioner_id else None
    name = getattr(practitioner, "name", None)
    return name if isinstance(name, str) and name else stored


def _request_confirmation_plan(request_data: dict | None, practitioner_name: str | None) -> ReplyPlan | None:
    """提示済み request から予約確認の骨格を組み直す。読めなければ None。担当は _practitioner_name_of で引いて渡す。"""
    start_dt = _parse_request_start(request_data)
    end_dt = _parse_iso_datetime((request_data or {}).get("end_time_iso"))
    if not start_dt or not end_dt:
        return None
    return _slot_confirmation_plan(
        start_dt=start_dt,
        end_dt=end_dt,
        practitioner_name=practitioner_name,
        menu_name=(request_data or {}).get("menu_name"),
    )


def _cancel_confirmation_plan(reservations: list[Reservation], guided: list[Reservation] | None = None) -> ReplyPlan:
    """キャンセル確認の骨格。文面はここで決まり、LLMは言い回しだけ整える。

    2件以上は、1回の確認にまとめる（正解 Q04・A75・CD62）。guided は、同じ返事で案内するホットペッパーの予約。
    """
    stamps = [_reservation_stamp(reservation) for reservation in reservations]
    guide, guide_keep = hotpepper_booking_guidance(guided) if guided else (None, [])
    return ReplyPlan(
        facts=[f"{stamp}からのご予約" for stamp in stamps],
        note=guide,
        ask=(
            "こちらのご予約をキャンセルしてよろしいですか？"
            if len(stamps) == 1
            else f"こちらの{len(stamps)}件のご予約をまとめてキャンセルしてよろしいですか？"
        ),
        ask_about="キャンセル",
        yes_no=True,
        keep=[*stamps, *guide_keep],
    )


def _cancel_asked(
    reservations: list[Reservation], *, guided_ids: Iterable[int] = (), changed: bool = False
) -> dict:
    """取消の確認を出すときに下書きへ置くもの：どの予約を、いつの日時で見せたか（正解 Q35・B1）。

    others は、1回の確認にまとめた2件目から（id と日時）。guided は、同じ返事で案内したホットペッパーの予約の id。
    changed は、前に見せた確認と中身が違うとき（動いた・ホットペッパーの予約と分かった・「両方」に広げた）。前の確認への
    ［はい］を、見せていない中身への答えにしないために使う。at_ms は確認を出した時刻（受信の timestamp と比べる）。
    """
    first, rest = reservations[0], reservations[1:]
    return {
        "autopilot_cancel_reservation_id": first.id,
        "autopilot_cancel_asked": {
            "start": _reservation_stamp(first),
            "others": [[reservation.id, _reservation_stamp(reservation)] for reservation in rest],
            "guided": list(guided_ids),
            "changed": changed,
            "at_ms": int(_time_module.time() * 1000),
        },
    }


def _cancel_question_shown(draft: dict) -> dict[int, str | None]:
    """いま出している取消の確認で見せた予約（id → 見せた日時）。"""
    first_id = draft.get("autopilot_cancel_reservation_id")
    if not first_id:
        return {}
    asked = draft.get("autopilot_cancel_asked") or {}
    return {int(first_id): asked.get("start"), **{int(raw): start for raw, start in asked.get("others") or []}}


def _cancel_question_id(reservation_ids: Iterable[int]) -> str:
    """取消の確認のボタンに入れる、どの予約への答えかの印（正解 Q35）。"""
    return "-".join(str(reservation_id) for reservation_id in reservation_ids)


def _sent_before_cancel_question(event: dict, asked: dict) -> bool:
    """いま出している取消の確認より前に送られていた1通か。時刻が分からなければ、確認を見てからの返事とする。"""
    try:
        return int(event["timestamp"]) < int(asked["at_ms"])
    except (KeyError, TypeError, ValueError):
        return False


def _answers_an_earlier_cancel(event: dict, asked: dict, question_id: str) -> bool:
    """この「はい」「いいえ」は、いま出している取消の確認ではなく、前に見せた確認への答えか（正解 Q35・B1）。

    ボタンは、どの予約への答えかで見る。中身の違う確認を出し直したあとは、出し直すより前に送られていたかも見る。
    """
    target = (_BUTTON_ANSWER.get() or {}).get("reservation_id")
    if target and target != question_id:
        return True
    return bool(asked.get("changed")) and _sent_before_cancel_question(event, asked)


async def _guide_hotpepper_booking(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservations: list[Reservation],
    lead: tuple[str, ...] = (),
    about: str = "change",
) -> None:
    """ホットペッパーで取った予約は、LINE からは動かさず・消さず、案内だけをする（正解 F14・G6・CD61・CD62）。

    途中の手続き（下書き・確認）は残さない。残すと、次の「はい」や日時がその予約への答えになる。
    案内したこと（about＝変更か取消か）だけを覚えておき、次の1通の「わかりました」「15時にして」を読み違えない。
    """
    clear_debounce(user_id)
    await reset_user_conversation(db, user_id, reason="hotpepper_booking")
    await set_context_value(
        db,
        user_id,
        _HOTPEPPER_GUIDED_KEY,
        {"at": now_jst().isoformat(), "about": about, "ids": [reservation.id for reservation in reservations]},
    )
    plan = hotpepper_guidance_plan(reservations, lead=lead)
    autopilot_log.note("plan", form="hotpepper_booking", plan=plan)
    if reply_token or _DEFERRED_REPLY_USER.get():
        await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _ask_to_cancel(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservations: list[Reservation],
    changed: bool = False,
) -> None:
    """取消の確認を1回で出す。ホットペッパーの予約は確認に入れず、同じ返事の中で案内する（正解 CD62）。"""
    guided = [reservation for reservation in reservations if is_hotpepper_booking(reservation)]
    targets = [reservation for reservation in reservations if not is_hotpepper_booking(reservation)]
    if not targets:
        await _guide_hotpepper_booking(
            db, user_id=user_id, reply_token=reply_token, reservations=guided, about="cancel"
        )
        return
    await merge_user_draft(db, user_id, _cancel_asked(targets, guided_ids=[r.id for r in guided], changed=changed))
    await set_user_mode(db, user_id, "autopilot_cancel_confirm")
    await _reply_plan(
        reply_token,
        "cancel",
        _cancel_confirmation_plan(targets, guided),
        _cancel_question_id(reservation.id for reservation in targets),
    )


async def _stop_if_handed_over(
    db: AsyncSession, *, user_id: str, reply_token: str | None, patient_id: int, mode: str | None, draft: dict
) -> bool:
    """取消・変更の途中の予約を、院の側が別の患者さんに付け替えていたら、その予約の手続きを終える。終えたら True。

    その予約はもう、この LINE の人のものではない。取り消さない・動かさない・今の日時も伝えない。
    「両方」の取消の途中なら、残りのご自身の予約だけで確認し直す。
    Claude Code が決めたこと：予約ボードの今の事実に合わせる（正解 B1）。理由は書かず、LINE では進められないことと電話を伝える。
    """
    if mode == "autopilot_cancel_confirm":
        shown = _cancel_question_shown(draft)
    elif mode in {"autopilot_change_datetime", "autopilot_change_confirm"} and draft.get("autopilot_change_reservation_id"):
        start = _parse_iso_datetime(draft.get("autopilot_change_original_start_iso"))
        shown = {
            int(draft["autopilot_change_reservation_id"]): start.astimezone(JST).strftime("%Y/%m/%d %H:%M") if start else None
        }
    else:
        return False
    # 読み込み済みの予約は古いことがあるので、今の値を読む
    rows = await db.execute(
        select(Reservation.id).where(Reservation.id.in_(list(shown)), Reservation.patient_id.is_distinct_from(patient_id))
    )
    left = set(rows.scalars().all())
    if not left:
        return False
    logger.warning("LINE autopilot: reservation now belongs to another patient: reservation_ids=%s", sorted(left))
    stamps = "、".join(str(shown[raw_id]) for raw_id in shown if raw_id in left and shown[raw_id])
    note = f"恐れ入ります、{stamps or '先ほど'}のご予約は、LINEではお手続きができなくなっております。{_PHONE_GUIDANCE}"
    remaining = []
    for raw_id in shown:
        if raw_id not in left:
            await db.get(Reservation, raw_id, populate_existing=True)
            if found := await _find_owned_cancellable_reservation(db, patient_id, raw_id):
                remaining.append(found)
    if remaining:
        _say_before_reply(note)
        await _ask_to_cancel(db, user_id=user_id, reply_token=reply_token, reservations=remaining, changed=True)
        return True
    await clear_user_draft(db, user_id)
    await set_user_mode(db, user_id, "idle")
    if reply_token:
        await reply_to_line(reply_token, note)
    return True


async def _has_no_visit_record(db: AsyncSession, user_id: str) -> bool:
    """LINE の本人に来院の記録（取り消されていない過去の予約）が無いか。

    新規登録した直後の人など。調べられないとき・患者が見つからないときは False（今までどおり）。
    自動チェックの不調で返信を止めない（失敗しても挨拶の扱いが今までどおりになるだけ）。
    """
    try:
        async with db.begin_nested():
            patient_id = (
                await db.execute(select(Patient.id).where(Patient.line_id == user_id).limit(1))
            ).scalar_one_or_none()
            if patient_id is None:
                return False
            visit = (
                await db.execute(
                    select(Reservation.id)
                    .where(
                        Reservation.patient_id == patient_id,
                        Reservation.status != "CANCELLED",
                        Reservation.start_time < now_jst(),
                    )
                    .limit(1)
                )
            ).first()
            return visit is None
    except Exception:  # noqa: BLE001 - 挨拶の判定のために返信を止めない
        logger.warning("LINE greeting: visit record lookup failed", exc_info=True)
        return False


async def _apply_daily_greeting(reply: str) -> str:
    """関係性の挨拶（「いつも当院をご利用いただき…」）は、その日のうち最初の1通だけ。

    普通、人は「いつもありがとうございます」を1日に何度も言わない（2026-09-15 オーナー）。
    挨拶した日は会話履歴とは別に持つので、予約確定・キャンセル確定で履歴を消しても
    その日のうちに二度目は出ない。

    削るのは足された挨拶の1文だけで、残りは LLM の文をそのまま生かす。
    「承知いたしました」「かしこまりました」は何度言っても自然なので対象外。

    2026-09-08 版は「この会話で既に返信したか」を会話履歴で判定していたが、
    履歴に返信が保存されていなかったので本番では一度も効かなかった。
    """
    db = _AUTOPILOT_DB_CONTEXT.get()
    user_id = _AUTOPILOT_USER_CONTEXT.get()
    if db is None or not user_id:
        return reply

    # 来院の記録が無い人（新規登録した直後など）に「いつも当院をご利用いただき…」は事実と違う。
    # 関係性の挨拶は付けない（Claude Code が決めたこと：挨拶の中身の決めが無いので、事実と違う言葉を出さない最小の直し）
    if await _has_no_visit_record(db, user_id):
        return strip_greetings(reply)

    today = now_jst().date().isoformat()
    state = await get_user_state(db, user_id)
    if (state.get("context_data") or {}).get(GREETED_ON_KEY) == today:
        return strip_greetings(reply)

    if has_greeting(reply):
        # 今日はまだ挨拶していない。この1通の挨拶は残し、今日の分として記録する。
        await mark_greeted_on(db, user_id, today)
    return reply


async def _polished_from_plan(plan: ReplyPlan) -> str:
    """骨格を整えた文面。挨拶は1日1回に絞る。

    `_compose_autopilot_reply` を通らない経路（確認の骨格）でも同じ扱いにする。
    骨格の検査（rejects）は整えた直後に済んでいるので、挨拶を削った後の文にも
    もう一度かける。削ったせいで日時・担当などの確定事実が欠けたら、削らずに送る。
    """
    polished = await compose_from_plan(plan)
    reply = await _apply_daily_greeting(polished)
    if reply != polished and plan.rejects(reply):
        logger.warning("LINE greeting strip reverted: plan rejected the stripped reply")
        return polished
    return reply


async def _reply_plan(
    reply_token: str | None, form: str, plan: ReplyPlan, reservation_id: int | str | None = None
) -> None:
    """骨格から文面を作って送る。整え方が骨格を壊していれば骨格をそのまま送る。"""
    if _ONE_PERSON_NOTICE.get() and form != "cancel":
        # 人数・同伴を言われた予約の確認には、毎回1名分だと入れる（正解 Q10・A50）。取り消しの確認には要らない
        plan = _replace_plan(
            plan, facts=[*plan.facts, party_request.ONE_PERSON_NOTE], keep=[*plan.keep, "1名分", "お電話"]
        )
    autopilot_log.note("plan", form=form, plan=plan)
    if not reply_token:
        return
    await reply_text_with_quick_reply(
        reply_token,
        await _polished_from_plan(plan),
        _build_confirmation_quick_reply_items(form, reservation_id),
    )


async def _offer_candidates(
    db: AsyncSession,
    user_id: str,
    candidates: list[dict],
    duration_minutes: int | None = None,
    request_id: str | None = None,
) -> offered_slots.Offer:
    """提示する候補を1箇所へ保存し、選択待ちにする。

    番号と枠の対応を文章から切り離すため、保存はここだけで行う。
    以前は request と draft の2箇所に別々に書いており、
    画面に出ていない枠が番号で確定した（2026-09-07 実機・本番DB #2572）。
    """
    offer = offered_slots.new_offer(candidates, duration_minutes)
    await merge_user_draft(db, user_id, offer.to_draft(), request_id)
    await set_user_mode(db, user_id, "adjusting", request_id)
    return offer


async def _reply_offer(reply_token: str | None, offer: offered_slots.Offer, message: str) -> None:
    """候補の文面に、その候補を指すボタンを添えて送る。"""
    if not reply_token:
        return
    await reply_text_with_quick_reply(reply_token, message, offered_slots.quick_reply_items(offer))


def _picked_slot_plan(candidate: dict, menu_name: str | None = None) -> ReplyPlan:
    """選ばれた枠の確認。日時・担当はここで決まり、LLMは言い回しだけ整える。"""
    day = candidate.get("date") or ""
    start = str(candidate.get("start") or "")
    end = str(candidate.get("end") or "")
    practitioner = str(candidate.get("practitioner_name") or "")
    try:
        day_label = _format_date_with_weekday_jp(date.fromisoformat(str(day)))
    except (TypeError, ValueError):
        day_label = str(day)
    detail = f"{day_label} {start}〜{end}"
    parts = [f"担当: {practitioner}"] if practitioner else []
    if menu_name:
        parts.append(f"メニュー: {menu_name}")
    if parts:
        detail += "（" + "・".join(parts) + "）"
    keep = [day_label, start, end, practitioner, menu_name]
    return ReplyPlan(
        facts=[detail],
        ask="こちらでご予約をお取りしてよろしいですか？",
        ask_about="よろしい",
        yes_no=True,
        keep=[term for term in keep if term],
    )


async def _picked_slot_plan_from(db: AsyncSession, candidate: dict, menu_name: str | None = None) -> ReplyPlan:
    """選ばれた枠の確認の骨格。担当は、予約に使う施術者の番号から引く（正解 X3・D8）。"""
    name = await _practitioner_name_of(db, candidate.get("practitioner_id"), candidate.get("practitioner_name"))
    return _picked_slot_plan({**candidate, "practitioner_name": name}, menu_name)


def _said_besides_day(
    *,
    wished_time: Any = None,
    practitioner_id: int | None = None,
    minutes: int | None = None,
    menu_change: dict | None = None,
    window: tuple[int | None, int | None] | None = None,
) -> dict:
    """変更で、日付のほかに言われていたこと。日付だけを聞き直すときに、_hold_change_without_day が残す（正解 D20：別の日を聞く）。"""
    said = {
        "time": str(wished_time)[:5] if wished_time else None,
        "practitioner_id": practitioner_id,
        "minutes": minutes,
        "window": window if window and any(edge is not None for edge in window) else None,
        "menu_change": menu_change,
    }
    return {key: value for key, value in said.items() if value}


async def _hold_change_without_day(
    db: AsyncSession, *, user_id: str, reservation: Reservation, said: dict | None
) -> None:
    """変更の話のまま、日付だけを聞き直す状態にする。言われたほかのこと（_said_besides_day）は、日を言われたあとに使う。"""
    await _keep_change_going(db, user_id=user_id, reservation=reservation)
    said = said or {}
    await _remember_change_contents(
        db,
        user_id=user_id,
        reservation=reservation,
        practitioner_id=said.get("practitioner_id"),
        minutes=said.get("minutes"),
        menu_change=said.get("menu_change"),
    )
    kept = (await _change_said(db, user_id, reservation)).for_another_day()
    await _save_change_said(db, user_id, replace(kept, time=said.get("time")).with_window(said.get("window")))


async def _refuse_beyond_horizon(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    day: date | None,
    reservation: Reservation | None = None,
    said: dict | None = None,
    request_id: str | None = None,
    in_booking: bool = True,
) -> bool:
    """受ける期間（90日先）より先の日なら、いつまで受けられるかを伝えて別の日を聞き、True を返す（正解 D20・CD64）。

    LINE の予約・候補・変更の移し先は、どの道でも、日付が決まった所でこれを通す（境目の判定は booking_horizon の1つだけ）。
    新しい予約は下書きの日付だけを捨てる（担当・時刻・施術時間・メニューは残る。下書きにまだ無い値は said で足す）。
    変更（reservation あり）は、今の予約と同じ日なら止めない。言われたほかのことは said（_said_besides_day）で残す。
    in_booking=False は、予約の話の外で空きを聞かれたとき（会話の状態を変えない）。
    """
    if day is None or not is_beyond_horizon(day):
        return False
    if reservation is not None:
        if reservation.start_time.astimezone(JST).date() == day:
            return False
        await _hold_change_without_day(db, user_id=user_id, reservation=reservation, said=said)
    elif in_booking:
        await merge_user_draft(db, user_id, said or {}, request_id, drop=("date",))
        await set_user_mode(db, user_id, "waiting_datetime", request_id)
    plan = beyond_horizon_plan()
    autopilot_log.note("plan", form="beyond_horizon", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))
    return True


async def _ask_which_day_in_period(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation | None = None,
    said: dict | None = None,
    request_id: str | None = None,
    in_booking: bool = True,
) -> None:
    """日の決まらない時期（「来月で」「1月ごろ」）を言われた。日を決めつけず、何日かを聞く（正解 D20）。残し方は _refuse_beyond_horizon と同じ。"""
    if reservation is not None:
        await _hold_change_without_day(db, user_id=user_id, reservation=reservation, said=said)
    elif in_booking:
        await merge_user_draft(db, user_id, said or {}, request_id, drop=("date",))
        await set_user_mode(db, user_id, "waiting_datetime", request_id)
    plan = ReplyPlan(
        facts=["承知いたしました。"],
        ask="何日に変更なさいますか？" if reservation is not None else "ご希望の日は何日でしょうか？",
        ask_about="何日",
    )
    autopilot_log.note("plan", form="which_day_in_period", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _confirm_picked_slot(
    db: AsyncSession,
    user_id: str,
    reply_token: str | None,
    *,
    offer: offered_slots.Offer,
    index: int,
    menu_name: str | None = None,
    request_id: str | None = None,
) -> None:
    """選ばれた枠を確認へ回す。ここでは予約を作らない。

    枠だけでなく「どの提示の何番目か」も保存する。予約を作る直前に、
    提示そのものを引き直して突き合わせるため。枠を引数で受け取る形にすると
    提示と食い違ったものを渡せてしまうので、offer と番号だけを受ける。
    """
    candidate = offered_slots.picked_record(offer, index)
    if candidate is None:
        return
    if await _refuse_beyond_horizon(
        db,
        user_id=user_id,
        reply_token=reply_token,
        day=_parse_iso_date(candidate.get("date")),
        said={"time": candidate.get("start")},
        request_id=request_id,
    ):
        return
    # 枠を選んだ＝時刻が決まった。前に言われた「午後」などで候補を出し直さない
    await merge_user_draft(
        db, user_id, {"autopilot_picked_slot": candidate}, request_id, drop=(_VAGUE_TIME_KEY,)
    )
    await set_user_mode(db, user_id, "autopilot_slot_confirm", request_id)
    await _reply_plan(reply_token, "slot", await _picked_slot_plan_from(db, candidate, menu_name))


async def _reply_confirmation(reply_token: str | None, form: str, message: str) -> None:
    """はい/いいえを待つ返信は、必ずボタンを添えて送る。"""
    if not reply_token:
        return
    if form != "cancel":
        message = _with_one_person_note(message, always=True)
    await reply_text_with_quick_reply(
        reply_token, message, _build_confirmation_quick_reply_items(form)
    )


# 確認の返事が読めなかった回数。閾値は既存の autopilot_cancel_select_failures に合わせる。
_CONFIRM_UNCLEAR_KEY = "autopilot_confirm_unclear"
# 確認への分からない返事は、1回目は聞き直し、続いたら（2回目）失敗として扱う（正解 X4・2026-10-07）
_CONFIRM_UNCLEAR_LIMIT = 2


async def _reply_if_closed_day(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    target_date: date,
    text: str,
    parsed_intent: dict | None,
    request_id: str | None = None,
) -> bool:
    """休診日・受ける期間より先の日（D20）ならその旨を答えて True を返す。予約できない日の話を進めないため。

    これが無いと、休診日でも「空き0件」として扱われ「予約がいっぱい」と誤案内する。

    **日付が確定した時点で呼ぶこと。時刻が揃うのを待たない。**
    2026-09-08 実機: 「今日このあとお願いします」で日付だけ確定したとき、
    時刻が無いと「ご希望のお時間を教えていただけますか」で返してしまい、
    ここへ到達しなかった。休診日なのに時刻を聞き返していた。
    同じ「今日」でも、時刻まで言われたときだけ休診日と答える状態になっていた。
    """
    if await _refuse_beyond_horizon(
        db, user_id=user_id, reply_token=reply_token, day=target_date, request_id=request_id
    ):
        return True
    try:
        business_hours = await get_business_hours_for_date(db, target_date)
    except Exception as error:
        # 判定できないときは会話を止めない。確定時の validate_business_hours が最終防波堤。
        logger.warning("business hours lookup failed for %s: %s", target_date, error)
        return False
    if business_hours is None or business_hours.is_open:
        return False

    # 話している日は、いま休診日と伝えた日。次に時刻だけを言われたら、日にちを聞く（CD82・_names_only_a_time_after_closed）
    told = target_date.isoformat()
    await merge_user_draft(db, user_id, {"date": told, _CLOSED_DAY_TOLD_KEY: told}, request_id)
    await set_user_mode(db, user_id, "waiting_datetime", request_id)
    if reply_token:
        await reply_to_line(
            reply_token,
            await _closed_day_reply(db, target_date, business_hours.label, text, parsed_intent),
        )
    return True


# 新しい予約の下書きの印：休診日と伝えた日（ISO）。下書きの日付が別の日に変われば効かなくなる
_CLOSED_DAY_TOLD_KEY = "autopilot_closed_day_told"


def _names_only_a_time_after_closed(text: str, parsed: dict | None, draft: dict, mode: str | None) -> bool:
    """新しい予約で休診日と伝えたあとに、日にちを言わず時刻だけを言われたか（「17時は？」・正解 CD82）。"""
    parsed = parsed or {}
    told = draft.get(_CLOSED_DAY_TOLD_KEY)
    return bool(
        mode == "waiting_datetime"
        and told
        and str(draft.get("date") or "")[:10] == told
        and not _BUTTON_ANSWER.get()
        and _parse_hhmm(parsed.get("time"))
        and not parsed.get("date")
        and not _mentions_explicit_date(text)
        and _mentions_clock_time(text)
        and parsed.get("intent") not in {"cancel", "change"}
        and (parsed.get("intent") != "question" or _asks_for_a_slot(text))
        and not _asks_to_cancel(text, parsed)
        and not _has_change_intent(text)
    )


def _day_question_plan(said_time: str | None) -> ReplyPlan:
    """日にちがまだ決まらない間に、時刻や担当だけを言われた。覚えたと伝えて日にちを聞く（正解 CD82・E4）。変更でも同じ文。"""
    return ReplyPlan(
        facts=[f"{said_time}からですね。承知いたしました。" if said_time else "承知いたしました。"],
        ask="何日になさいますか？",
        ask_about="何日",
        keep=[*([said_time] if said_time else []), "何日"],
    )


async def _closed_day_reply(
    db: AsyncSession, target_date: date, label: str | None, text: str, parsed_intent: dict | None = None
) -> str:
    """休診日の返事（正解 X7）。「満席」ではなく休診日と伝え、直近の診療日を添える。"""
    return await _compose_autopilot_reply(
        "closed_day",
        {
            "date": _format_date_with_weekday_jp(target_date),
            "reason": label or "休診日",
            "next_open_dates": [
                _format_date_with_weekday_jp(date.fromisoformat(iso))
                for iso in await next_open_dates(db, target_date)
            ],
            "patient_message": text,
        },
        parsed_intent,
    )


async def _reask_confirmation(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient | None,
    text: str,
    parsed_intent: dict | None,
    request_id: str | None = None,
    form: str,
    plan: ReplyPlan | None = None,
    message: str | None = None,
    compose_message: Callable[[], Awaitable[str]] | None = None,
    shown: dict | None = None,
    reservation_id: int | str | None = None,
    understood: bool = False,
) -> None:
    """確認の返事が読めなかった。実行せず、事実を出し直して尋ね直す。

    「はい か いいえ でお答えください」だけを返さない。分からなかった患者に
    同じ質問だけ返すのは、実機で起きたループそのもの（2026-09-07）。
    骨格（何を確認しているか）を毎回出し直す。

    繰り返すなら人へ渡す。ここに打ち切りが無かったため、肯定でも否定でもない
    返事に対して同じ枠確認を無限に返していた。

    LLM に文面を作らせる場合は `compose_message` で渡し、**送ると決まってから作る**。
    先に作ると、人へ渡すことになったときに送らない文が会話履歴に残り、
    その日の挨拶もその捨てた文で使い切ってしまう（2026-09-16 レビュー指摘）。

    `shown` は、いま確認している内容（_shown_slot）。返事がそれと同じ値の言い直しだけなら、意味の分かる返事なので
    回数を0に戻し、同じ確認を出し直す（Claude Code が決めたこと。根拠は正解 Q30・IN22）。
    旅 J28：12:00・保険延長40分の確認に「保険診療で40分に」「やっぱり12時から」と返した患者さんに、
    「最初からやり直してください」と返していた。
    """
    failures = int(((await get_user_state(db, user_id)).get("draft") or {}).get(_CONFIRM_UNCLEAR_KEY) or 0) + 1
    if understood or _ONE_PERSON_NOTICE.get() == "said":
        failures = 0  # 「はい、2人で」「どなたでも」は意味の分かる返事。一言そえて同じ確認を出す（正解 Q30・A50・A71）
    elif _price_is_open():
        failures = 0  # 「はい。いくらですか？」も同じ。料金の文と一緒に同じ確認を出す（正解 CD106・CD107）
    elif await _only_repeats_shown(db, text, parsed_intent, shown):
        autopilot_log.note("confirm_repeated", form=form)
        failures = 0

    if failures >= _CONFIRM_UNCLEAR_LIMIT:
        # 退避する前に0へ戻す。manual にしても draft は消えないので、
        # 院長が自動応答へ戻した直後に1回で再退避してしまう。
        await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: 0}, request_id)
        await _handoff_autopilot_to_human(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            text=text,
            parsed_intent=parsed_intent,
            notification=f"LINE確認の返答が読み取れず: {_called(patient)}",
        )
        return

    await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: failures}, request_id)
    if plan is not None:
        await _reply_plan(reply_token, form, plan, reservation_id)
        return
    if message is None and compose_message is not None:
        message = await compose_message()
    if message is not None:
        await _reply_confirmation(reply_token, form, message)


def _build_cancel_selection_items(reservations: list[Reservation]) -> list[dict]:
    items = []
    for reservation in reservations[:_MAX_CHOICE_BUTTONS]:
        start = reservation.start_time.astimezone(JST)
        label = start.strftime("%m/%d %H:%M")
        items.append(
            {
                "type": "action",
                "action": {
                    "type": "postback",
                    "label": label[:20],
                    "data": f"action=cancel_select&reservation_id={reservation.id}",
                    "displayText": f"{label}のご予約をキャンセル",
                },
            }
        )
    return items


def _build_change_selection_items(reservations: list[Reservation]) -> list[dict]:
    items = []
    for reservation in reservations[:_MAX_CHOICE_BUTTONS]:
        start = reservation.start_time.astimezone(JST)
        label = start.strftime("%m/%d %H:%M")
        items.append(
            {
                "type": "action",
                "action": {
                    "type": "postback",
                    "label": label[:20],
                    "data": f"action=change_select&reservation_id={reservation.id}",
                    "displayText": f"{label}のご予約を変更",
                },
            }
        )
    return items


def _compose_change_selection_text(reservations: list[Reservation]) -> str:
    return _compose_cancel_selection_text(reservations).replace("キャンセルするご予約", "変更するご予約", 1)


def _compose_cancel_selection_text(reservations: list[Reservation]) -> str:
    lines = ["キャンセルするご予約を選んでください。"]
    for index, reservation in enumerate(reservations[:_MAX_LISTED_RESERVATIONS], 1):
        start = reservation.start_time.astimezone(JST)
        lines.append(
            f"{index}. {_format_date_with_weekday_jp(start.date())} {start.strftime('%H:%M')}"
        )
    lines.append("番号・日時のご返信でも、下のボタンでもお選びいただけます。")
    if len(reservations) > _MAX_LISTED_RESERVATIONS:
        lines.append(
            f"近い順に{_MAX_LISTED_RESERVATIONS}件をお出ししています。ほかにもご予約がございます。"
            f"そちらをご希望のときは、日時をお知らせいただくか、医院に直接お電話ください（{clinic_faq.CLINIC_PHONE}）。"
        )
    return "\n".join(lines)


def _names_all_reservations(text: str) -> bool:
    """「両方」「全部」「2件とも」のように、予約をまとめて指しているか（正解 Q04・A75・CD62）。"""
    return cancel_scope_words.says_all(text)


def _keeps_this_part(part: str) -> bool:
    """予約の日時のうしろの言葉が、その予約は残してほしいと言っているか（「1/8は行きます」「1/8は変えないで」）。

    「12/29は間違えて取ったので」は、取り消す理由。残す話ではない。
    """
    joined = _joined_text(part)
    return _keeps_reservation(re.sub(r"間違[えっ]|まちが[えっ]", "", part)) or bool(
        _DECLINED_CHANGE.search(joined) and not _CANCEL_WORDS.search(joined)
    )


def _cancels_this_part(part: str) -> bool:
    """取り消してほしいと言い切っている言葉があるか。打ち消した分（「キャンセルはしません」）は数えない。"""
    return bool(_STATES_CANCEL.search(_DECLINED_CANCEL.sub("", _joined_text(part))))


def _said_cancel_scope(text: str, reservations: list[Reservation]) -> cancel_scope_words.SaidScope:
    """文の中で日時を言われた予約を、取り消す側と残す側に分ける。"""
    return cancel_scope_words.read_scope(
        text,
        {reservation.id: reservation.start_time.astimezone(JST) for reservation in reservations},
        today=now_jst().date(),
        keeps=_keeps_this_part,
        cancels=_cancels_this_part,
    )


def _two_or_more_said(text: str, said: cancel_scope_words.SaidScope) -> bool:
    """「12/29と1/8をキャンセルで」のように、2件以上の予約をそれぞれの日時で言っているか。"""
    return (
        len(said.cancel) >= 2
        and not said.unsettled
        and not said.several
        and (said.only or not cancel_scope_words.names_only_some(text, len(said.cancel)))
    )


def _answers_for_all_shown(text: str, shown: list[Reservation]) -> bool:
    """「はい、両方お願いします」「はい、12/29と1/8どちらもお願いします」のように、見せた予約の全部についての「はい」か。"""
    if not confirmation.says_hai(text) or cancel_scope_words.says_except(text):
        return False
    said = _said_cancel_scope(text, shown)
    if said.keep or said.unsettled or said.several or said.unclear or said.aside or said.another_day:
        return False
    everyone = {reservation.id for reservation in shown}
    return said.cancel == everyone or (not said.mentioned and _names_all_reservations(text))


def _named_all_targets(
    text: str, parsed: dict | None, reservations: list[Reservation]
) -> list[Reservation]:
    """「両方」「全部」で指している予約。「17日と18日、両方」のように日時も言っていれば、それに当たる分だけ。

    日時に当たるのが1件だけなら決めない（空を返す）。全部に広げると、言われていない予約まで確認に入る
    （Claude Code が決めたこと。根拠 X1：決まらないときは本人に選ばせる）。
    「12/29以外は全部」「12/29は行くので、ほかは全部」のように残す予約を言っていれば、それを除いた分。
    """
    said = _said_cancel_scope(text, reservations)
    if said.keep or cancel_scope_words.says_except(text):
        kept = said.keep or {
            r.id for r in reservations if is_hotpepper_booking(r) and _HOTPEPPER_WORDS.search(_joined_text(text))
        }
        chosen = said.cancel or {r.id for r in reservations}
        return [r for r in reservations if r.id in chosen and r.id not in kept] if kept else []
    pointed_ids = {r.id for r in _reservations_pointed_at(text, parsed, reservations)}
    pointed = [
        r
        for r in reservations
        # 「両方キャンセルで。3時までに電話ください」の3時は、予約のことではない
        if r.id not in said.aside and (r.id in pointed_ids or _matches_reservation_datetime(text, r))
    ]
    return pointed if len(pointed) >= 2 else [] if pointed else list(reservations)


def _matches_reservation_datetime(text: str, reservation: Reservation) -> bool:
    """本文がその予約の日付か時刻を指しているか。"""
    start = reservation.start_time.astimezone(JST)
    normalized = unicodedata.normalize("NFKC", text or "").replace("：", ":")
    has_date = bool(
        re.search(rf"(?<!\d)0?{start.month}\s*[/月]\s*0?{start.day}(?!\d)", normalized)
    )
    # 分まで言っていれば、分も合うときだけ（「3時半」は 15:00 の予約ではない）
    minute = rf"0?{start.minute}\s*分{'|半' if start.minute == 30 else ''}|(?!\s*(?:\d|半|間))"
    has_time = bool(
        re.search(rf"(?<!\d){hour_pattern(start.hour)}\s*(?::\s*0?{start.minute}(?!\d)|時\s*(?:{minute}))", normalized)
    )
    return has_date or has_time


# 番号を読む前に外す、日付・時刻・分数（「1/2の予約」「3日の」「1時の」の数字は、一覧の番号ではない）
_DATETIME_NUMBERS = re.compile(
    r"\d{1,2}\s*[/月]\s*\d{1,2}\s*日?|\d{1,2}\s*[月日]|\d{1,2}\s*(?::\s*\d{1,2}|時\s*(?:\d{1,2}\s*分?|半)?)|\d{1,3}\s*分"
)
# 一覧の番号だとはっきり分かる言い方（「1番を3時に」「2番目です」）。「1番早いほう」は番号ではない
_SAYS_LIST_NUMBER = re.compile(r"(?<!\d)([1-9])番目?(?=$|[をはがのでに、。,.!\s])")
_EVERY_LIST_NUMBER = re.compile(r"(?<!\d)([1-9])番目?(?![早遅近良い])")


def _targets_by_number(text: str, reservations: list[Reservation]) -> list[Reservation] | None:
    """一覧の番号で言われた予約。番号をはっきり言っていなければ None、どれかが決まらなければ空。

    「1番ではなく2番」「1番は残して2番を」の、残すほうは外す。残す番号だけを言われ、ほかが1件ならその1件
    （日時で言われたときと同じ・_select_cancel_targets）。「1番と2番」は両方、「1番か2番」は決めない。
    """
    if not _SAYS_LIST_NUMBER.search(text):
        return None
    said = [match for match in _EVERY_LIST_NUMBER.finditer(text) if int(match[1]) <= len(reservations)]
    if not said:
        return None
    wanted, kept, joined = set(), set(), True
    for match, following in zip(said, [*said[1:], None], strict=True):
        rest = text[match.end() : following.start() if following else None]
        keeps = cancel_scope_words.is_the_one_to_keep(rest) or _keeps_this_part(rest)
        (kept if keeps else wanted).add(int(match[1]))
        joined = joined and (keeps or following is None or re.fullmatch(r"\s*[と、,・も]*\s*", rest) is not None)
    if not wanted:
        wanted = set(range(1, len(reservations) + 1)) - kept
        joined = len(wanted) == 1
    return [reservations[number - 1] for number in sorted(wanted - kept)] if joined or len(wanted) == 1 else []


def _select_cancel_targets(
    text: str, reservations: list[Reservation], parsed: dict | None = None
) -> list[Reservation]:
    """提示した一覧から、患者が指したキャンセル対象を返す。決まらなければ空。

    決まらないものを推測で1件に決めない。取り違えたキャンセルは元に戻せない。
    parsed は、読み取った日時も手がかりにするとき（「28日の予約」「来週の月曜のほう」・正解 Q01・Q02）。
    """
    if not reservations:
        return []
    if _names_all_reservations(text) and (named := _named_all_targets(text, parsed, reservations)):
        return named
    said = _said_cancel_scope(text, reservations)
    if said.keep or cancel_scope_words.says_except(text):
        # 「12/29は行きます」「12/29以外で」。残す予約を、選んだ予約と読まない
        rest = _named_all_targets(text, parsed, reservations)
        return rest if len(rest) == 1 or said.cancel or cancel_scope_words.says_except(text) else []
    # 「12/28は空いてますか」は空きの質問で、予約の選びではない（正解 Q01）。「12/28のほうはキャンセルできますか」は選び
    joined = _joined_text(text)
    only_asks = (parsed or {}).get("intent") == "question" and not (
        _CANCEL_WORDS.search(joined) or _has_change_intent(joined) or _NAMES_BY_DATETIME.search(joined)
    )
    if not only_asks and _two_or_more_said(text, said):
        return [reservation for reservation in reservations if reservation.id in said.cancel]
    without_datetime = _DATETIME_NUMBERS.sub("", unicodedata.normalize("NFKC", text or "").replace("：", ":"))
    # 番号は、番号を付けて出した分にだけ効く
    listed = min(len(reservations), _MAX_LISTED_RESERVATIONS)
    numbered = _targets_by_number(without_datetime, reservations[:listed])
    if numbered is not None:
        # 「1番を3時に」。時刻は動かす先で、たまたま15時にあるほかの予約を指していない
        return numbered
    # 番号をはっきり言っていなければ、日時の指定を先に見る。「9/5の15時」の数字を番号と読み違えないため。
    # 「10時の予約を3時に」「3時に変更したい」の3時は動かす先。たまたま15時にあるほかの予約を指していない
    elsewhere = said.aside if said.cancel or _NAMES_DESTINATION.search(joined) else said.another_day
    matched = [
        reservation
        for reservation in reservations
        if not only_asks and reservation.id not in elsewhere and _matches_reservation_datetime(text, reservation)
    ]
    if not matched and not only_asks and not said.unsettled:
        matched = [reservation for reservation in reservations if reservation.id in said.cancel]  # 「明日の予約を3時に」
    if len(matched) == 1:
        return matched
    choice = _extract_alternative_choice(without_datetime, listed)
    if choice is not None:
        return [reservations[choice - 1]]
    pointed = [] if only_asks else _reservations_pointed_at(text, parsed, reservations)
    return pointed if len(pointed) == 1 else []


async def _find_owned_cancellable_reservation(
    db: AsyncSession,
    patient_id: int,
    reservation_id: int,
) -> Reservation | None:
    """postback の予約IDは他人のものを送られうるので、必ず持ち主を照合する。"""
    reservation = await db.get(Reservation, reservation_id)
    if not reservation:
        return None
    if reservation.patient_id != patient_id:
        return None
    if reservation.status != "CONFIRMED":
        return None
    if reservation.start_time.astimezone(JST) < now_jst():
        return None
    return reservation


async def _start_cancel_flow(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    reservations: list[Reservation] | None = None,
) -> None:
    """キャンセルの手続きを始める。対象が1件なら確認、2件以上なら本人に選ばせる。

    どの予約かはLLMに推測させず、患者本人に選択で確定させる。
    選択待ちであることを状態として持つ。持たないと、ボタンではなく文字で
    答えられたとき（実機では「両方」）新規メッセージとして処理され、
    予約の候補提示に化ける（2026-09-04）。
    「両方キャンセル」は一覧を出さず、1回の確認にまとめる（正解 Q04・CD62）。日時で言い当てたのがホットペッパーの予約・
    残りが全部ホットペッパーの予約なら、案内だけ（正解 F14・CD62）。
    """
    upcoming = reservations if reservations is not None else await _find_upcoming_reservations(db, patient.id)
    if not upcoming:
        await _reply_no_reservation_found(
            db, user_id=user_id, reply_token=reply_token, notification=f"LINEキャンセル要確認: {patient.name}様"
        )
        return
    said = _said_cancel_scope(text, upcoming)
    whole = _names_all_reservations(text) or cancel_scope_words.says_except(text)
    if whole:
        targets = _named_all_targets(text, parsed_intent, upcoming)
    else:
        targets = [r for r in upcoming if r.id in said.cancel] if _two_or_more_said(text, said) else []
    pointed = [r for r in _reservations_pointed_at(text, parsed_intent, upcoming) if r.id not in said.keep]
    if len(upcoming) == 1 or all(is_hotpepper_booking(r) for r in upcoming):
        targets = pointed or upcoming
    elif not targets and not whole and len(pointed) == 1 and (_says_a_date(text) or _says_a_time(text)):
        targets = pointed  # 「明日の予約をキャンセルしたいです」。言った日時の予約が1件なら、一覧を出さずにその予約の確認へ（G1・G3）
    elif not targets and not whole and pointed and all(is_hotpepper_booking(r) for r in pointed):
        targets = pointed
    if not targets:
        await merge_user_draft(
            db,
            user_id,
            {"autopilot_cancel_candidate_ids": [reservation.id for reservation in upcoming]},
        )
        await set_user_mode(db, user_id, "autopilot_cancel_select")
        if reply_token or _DEFERRED_REPLY_USER.get():
            await reply_text_with_quick_reply(
                reply_token,
                _compose_cancel_selection_text(upcoming),
                _build_cancel_selection_items(upcoming),
            )
        return
    await _ask_to_cancel(db, user_id=user_id, reply_token=reply_token, reservations=targets)


async def _other_reservations_fact(db: AsyncSession, patient_id: int, reservation_id: int) -> list[str]:
    others = [r for r in await _find_upcoming_reservations(db, patient_id) if r.id != reservation_id]
    return [f"ほかに {_listed_stamps(others)} のご予約を承っております。"] if others else []


# ── 手続きをやめたときの一言（正解 CD15・Q05・Q06・Q08）──
_CANCEL_NOT_DONE = "承知いたしました。キャンセルはいたしません。"
# 「やっぱりやめます」「また連絡します」だけの文。ほかの用件が混ざる文は拾わず、今までどおり読み取りに任せる
_ONLY_STOPS = re.compile(
    r"(?:すみません|すいません|ごめんなさい|申し訳(?:ありません|ございません)|それでは|それなら|では|じゃあ|いいえ|いえ|いや"
    r"|やっぱり|やっぱ|やはり|今回は|今日は|本日は|一旦|いったん|とりあえず"
    r"|(?:また)?(?:明日|あした|明後日|来週|今夜|今晩|夜)(?:に(?:でも)?)?(?=(?:また|改めて|あらためて)?ご?連絡))*"
    r"(?:(?:取り|と)?(?:やめ|止め)(?:ます|ました|る|た|ておきます|ておく|ときます|とく|(?:ておこう|とこう)(?:かな|と思います)?|にします|にする)"
    r"|(?:また|改めて|あらためて)(?:後で|あとで|後日|今度|こちらから|改めて|あらためて)?ご?連絡(?:します|いたします|致します|する|させてください|させていただきます)"
    r"|(?:後で|あとで|後日|こちらから)(?:また|改めて|あらためて)?ご?連絡(?:します|いたします|致します|する|させてください|させていただきます)"
    r"|(?<=[日週夜晩にも])ご?連絡(?:します|いたします|致します|する|させてください|させていただきます))"
    r"(?:ね|よ|わ|すみません|すいません|ごめんなさい|申し訳(?:ありません|ございません)|ありがとうございます|ありがとうございました)*"
)
# 予約を選ぶ一覧への断り（Q06・IN31）。「いいえ、2番です」は断りではない
_DECLINES_LIST = re.compile(r"(?:いいえ|いえ|いや|違います|ちがいます)(?:です|違います|ちがいます)?")
_NONE_OF_THEM = re.compile(r"(?:どれ|どちら|どっち)(?:でもな[いくか]|も(?:違|ちが))")


def _says_only_stop_procedure(text: str) -> bool:
    """手続きをやめる・また連絡する、とだけ言っている文か（正解 Q06・Q08）。プログラムで決める（AI には任せない）。"""
    return bool(_ONLY_STOPS.fullmatch(_normalize_confirmation_text(unicodedata.normalize("NFKC", text or ""))))


def _declines_reservation_list(text: str) -> bool:
    """予約を選ぶ一覧に、どれも選ばないと答えた文か（正解 Q06・IN31）。"""
    body = _normalize_confirmation_text(unicodedata.normalize("NFKC", text or ""))
    return bool(_DECLINES_LIST.fullmatch(body) or _NONE_OF_THEM.search(body)) or _says_only_stop_procedure(text)


def _procedure_stopped_plan(
    upcoming: list[Reservation], *, lead: str = "承知いたしました。", tell_how_to_cancel: bool = False
) -> ReplyPlan:
    """手続きをやめたときの返事。同じ役目の文はここだけで作る（正解 CD15・Q05・Q06・Q08）。

    予約がある人には、その日時のまま残っていること（新しい予約をやめただけのときは、取り消し方も）。
    予約が無い人には、またご連絡いただく旨。どちらも、言い回しで落ちたら骨格に戻る（keep）。
    """
    if not upcoming:
        return ReplyPlan(facts=[lead, "ご都合が決まりましたら、またご連絡ください。"], keep=["またご連絡ください"])
    facts = [lead, f"{_listed_stamps(upcoming)}のご予約は、そのまま残っております。"]
    keep = [*(_reservation_stamp(r) for r in upcoming[:_MAX_LISTED_RESERVATIONS]), "残って"]
    if tell_how_to_cancel and not _only_hotpepper_bookings(upcoming):  # ホットペッパーの予約は、ここでは取り消せない（F14）
        facts.append("お取り消しをご希望でしたら、「キャンセル」とお知らせください。")
        keep.append("「キャンセル」とお知らせください")
    return ReplyPlan(facts=facts, keep=keep)


async def _stop_procedure(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient | None,
    mode: str | None,
    reason: str,
    lead: str = "承知いたしました。",
) -> None:
    """手続きをやめる。下書きを捨てて、今ある予約がどうなっているかを必ず伝える。予約には触らない。"""
    clear_debounce(user_id)
    await reset_user_conversation(db, user_id, reason=reason)
    plan = _procedure_stopped_plan(
        await _find_upcoming_reservations(db, patient.id) if patient else [],
        lead=lead,
        # 取消・変更の手続きをやめた人に、取り消し方は案内しない（Q06）。新しい予約をやめた人だけ（Q05・Q08）
        tell_how_to_cancel=mode not in _CANCEL_MODES and mode not in _CHANGE_MODES,
    )
    autopilot_log.note("plan", form="procedure_stopped", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


# ── 予約が1件も無い人の、取消・変更の依頼（正解 Q09）──
def _no_reservation_found_plan() -> ReplyPlan:
    return ReplyPlan(
        facts=["恐れ入ります、ご予約が見つかりませんでした。", _PHONE_GUIDANCE],
        keep=["見つかりませんでした", *clinic_faq.CALL_THE_CLINIC_KEEP],
    )


def _called(patient: Patient | None) -> str:
    """スタッフへの通知に書く呼び方。内部の番号では、画面を見ても誰のことか分からないので、お名前で書く。"""
    return f"{patient.name}様" if patient else "まだつながっていない方"


async def _reply_no_reservation_found(
    db: AsyncSession, *, user_id: str, reply_token: str | None, notification: str
) -> None:
    """予約が見つからないことと、医院への電話を伝えて終える（正解 Q09）。分からない返事の回数には数えない。"""
    await create_notification(db, "line_manual_mode", f"{notification}（患者へ電話をお願いする案内を送信）")
    clear_debounce(user_id)
    await reset_user_conversation(db, user_id, reason="no_reservation_found")
    plan = _no_reservation_found_plan()
    _ONE_PERSON_NOTICE.set(None)  # 予約の話はここで終わる。医院への電話は、この案内に入っている
    autopilot_log.note("plan", form="no_reservation_found", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


# 今ある予約の開始をずらす言い方（量が無いもの）。「早めでお願いします」は新しい予約の希望なので含まない
_MOVES_START = re.compile(r"遅らせ|遅くし|繰り下げ|早め[たてるら]|早くした|前倒し|繰り上げ")
# 新しく予約したい、という言い方（正解 Q01・IN45）
_WANTS_NEW_BOOKING = re.compile(r"予約(?:を|も)?(?:したい|し直したい|取りたい|とりたい|入れたい|お願いしたい)|新しく|新規|別の予約|もう(?:1|一)件")
# 日時で、今ある予約を名指しする言い方（「12/17の予約を」「12/17の予約です」「15時のほう」）。「12/17の予約に変更して」は動かす先。
# 「15時のほうがいいです」「15時の方が都合がいい」も、移りたい先の好み
_NAMES_BY_DATETIME = re.compile(
    r"(?:日|曜|時|分|半|\d|今日|明日|あした|明後日|あさって)(?:\([^)]*\))?(?:から)?の"
    r"(?:ご?予約(?!に|へ)|(?:ほう|方)(?!に|へ|が(?:いい|良い|よい|都合|助か|ありがた))|やつ|(?:です)?[。]?$)"
)
# 日時のあとに続く、動かす先の言い方（「12/20に変更」「15時にしたい」）
_NAMES_DESTINATION = re.compile(r"(?:日|曜|時|分|半|\d|今日|明日|あした|明後日|あさって)(?:から)?(?:に|へ|で)(?:変|ずら|移|して|した|し直|お願い)")


def _asks_to_change_reservation(text: str, parsed: dict | None) -> bool:
    """今ある予約を変えたい、という文か。予約が無い人が新しい予約の話をしているのは含めない（正解 Q09）。"""
    intent = (parsed or {}).get("intent")
    if intent == "question":
        return False
    if intent == "change":
        return True
    if _WANTS_NEW_BOOKING.search(text or ""):
        return False
    normalized = unicodedata.normalize("NFKC", text or "")
    return bool(
        _has_change_intent(normalized)
        or _shift_request_minutes(normalized)
        or _ratio_request(normalized)
        or _MOVES_START.search(normalized)
    )


def _names_reservation_outside_draft(text: str, parsed: dict | None, draft: dict) -> bool:
    """新しい予約の途中の文が、今作っている予約ではない、すでにある予約を名指ししているか（正解 Q09・Q41）。

    名指しした日時が下書きと同じなら、今作っている予約のこと（Claude Code が決めたこと：本人に見えているのは
    その下書きの日時なので、電話へ回さない）。日時を読み取れなかったときも、電話へは回さない。
    """
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))
    # 予約が1件も無い人が途中で言う「今の予約」は、今作っている予約のこと（Claude Code が決めたこと。「前に取っている予約」は外の予約）
    if _POINTS_AT_EXISTING_RESERVATION.search(re.sub(r"(?:今|いま)の予約", "", normalized)):
        return True
    if not _NAMES_BY_DATETIME.search(normalized) or "予約で" in normalized:
        return False  # 「12/20の予約で変更お願いします」は、今作っている予約の日の言い直し
    parsed = parsed or {}
    named_date = parsed.get("current_date") or parsed.get("date")
    named_time = str(parsed.get("current_time") or parsed.get("time") or "")[:5]
    if named_date:
        return _parse_iso_date(named_date) != _parse_iso_date(draft.get("date"))
    return bool(named_time and draft.get("time") and named_time != str(draft["time"])[:5])


# ── 取消の途中から、変更・新しい予約への乗り換え（正解 Q01・Q04・X1・F3）──
_CHANGE_WISH_KEY = "autopilot_change_wish"


def _change_wish(text: str, parsed: dict | None, upcoming: list[Reservation]) -> dict | None:
    """どの予約かを聞いているあいだ覚えておく、動かす先（正解 Q02・Q31）。元の予約の日時を言っただけなら None。"""
    parsed = parsed or {}
    shift = _shift_request_minutes(text)
    if shift:
        return {"shift": shift}
    if not parsed.get("date") and not parsed.get("time"):
        return None
    says_current = bool(parsed.get("current_date") or parsed.get("current_time"))
    names_by_datetime = _NAMES_BY_DATETIME.search(re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")))
    said = _said_cancel_scope(text, upcoming)
    if said.cancel and (says_current or said.aside or (names_by_datetime and not said.several)):
        # 「10時の予約を3時に」。元の予約の日時を除いた残りが、動かす先
        starts = [r.start_time.astimezone(JST) for r in upcoming if r.id in said.cancel and not says_current]
        # 「12/25のを1/7の10時に」の10時は、12/25 10:00 の予約の時刻と同じでも、動かす先
        hours = [
            r.start_time.astimezone(JST).strftime("%H:%M")
            for r in upcoming
            if r.id in said.cancel - said.another_day and not says_current
        ]
        moves_to = {
            "date": None if str(parsed.get("date"))[:10] in {start.date().isoformat() for start in starts} else parsed.get("date"),
            "time": None if str(parsed.get("time"))[:5] in hours else parsed.get("time"),
        }
        return moves_to if any(moves_to.values()) else None
    if not says_current and names_by_datetime:
        return None  # 予約の日を言い間違えた名指し（「12/19の予約です」）。動かす先として覚えない
    # 「2番を10時に」は、予約を番号で言っている。10時は、たまたま10時の別の予約ではなく動かす先
    if not _targets_by_number(text, upcoming) and _reservations_pointed_at(
        text, {**parsed, "current_date": None, "current_time": None}, upcoming
    ):
        return None
    return {"date": parsed.get("date"), "time": parsed.get("time")}


# 担当・分数で、元の予約を指す言い方（「上田先生の予約」「60分のほう」）。変えたい中身ではない
_NAMES_BY_PRACTITIONER = re.compile(r"(?:先生|院長|さん|様|担当)の(?:ご?予約|ほう(?!が)|方(?!が)|日|時|やつ)")
_NAMES_BY_MINUTES = re.compile(r"(?:分|時間)の(?:ご?予約|ほう(?!が)|方(?!が)|やつ)")


async def _change_wish_with_conditions(
    db: AsyncSession, text: str, parsed: dict | None, upcoming: list[Reservation], kept: dict | None = None
) -> dict | None:
    """_change_wish に、同じ文で言われた担当・施術時間を足したもの（正解 Q14：1通で言われた内容は全部反映する）。

    kept は、もう覚えている希望。言い直した中身だけを入れ替える。
    """
    wish = _change_wish(text, parsed, upcoming) or {}
    joined = _joined_text(text)
    if _may_name_practitioner(text, parsed) and not _NAMES_BY_PRACTITIONER.search(joined):
        requested = await _extract_requested_practitioner(db, text, parsed)
        if requested is not None:
            wish["practitioner_id"] = requested.id
    if not wish.get("shift") and not _NAMES_BY_MINUTES.search(joined):
        if "半分" in joined:
            wish["half"] = True  # 選んだ予約の施術時間の半分（正解 F10）
        elif _ratio_request(text) == "double":
            wish["double"] = True  # 選んだ予約の施術時間の倍（正解 A17）
        elif _stated_change_minutes(text, parsed):
            wish["minutes"] = _stated_change_minutes(text, parsed)
    menu_wish = await _menu_wish_in(db, unicodedata.normalize("NFKC", text or ""), parsed or {}, wish.get("minutes"), None)
    menu = menu_wish.get("menu")
    side = menu_wish.get("menu_kind") or (await _menu_side(db, menu) if menu is not None else None)
    booked = [await db.get(Menu, item.menu_id) for item in upcoming if item.menu_id] if menu_wish else []
    booked_sides = {await _menu_side(db, shown) for shown in booked if shown is not None}
    if menu_wish and side not in booked_sides and getattr(menu, "id", None) not in {item.menu_id for item in upcoming}:
        # 今ある予約のメニューの名前は、どの予約かを言っているのかもしれないので、希望に数えない（Claude Code が決めたこと）
        wish.update({"menu_id": menu.id} if menu is not None else {"menu_kind": side})
    wish = {key: value for key, value in wish.items() if value}
    if not wish or not kept:
        return wish or None
    replaced = {"shift", "date", "time"} if wish.get("shift") else {"shift"} if wish.get("date") or wish.get("time") else set()
    lengths = {"half", "double", "minutes"}
    replaced |= lengths if lengths & set(wish) else set()
    return {**{key: value for key, value in kept.items() if key not in replaced}, **wish}


def _reservations_pointed_at(text: str, parsed: dict | None, reservations: list[Reservation]) -> list[Reservation]:
    """文が、元の日時で指している予約。動かす先として言った日時（「12/20に変更」）は、元の日時と読まない。"""
    parsed = parsed or {}
    current = {"date": parsed.get("current_date"), "time": parsed.get("current_time")}
    if current["date"] or current["time"]:
        return _reservations_named(text, current, reservations)
    if not parsed.get("date") and not parsed.get("time"):
        return []
    said = _said_cancel_scope(text, reservations)
    if said.cancel and said.aside:  # 「10時の予約を3時に」。AI の読んだ15時は動かす先で、15時の予約のことではない
        return [reservation for reservation in reservations if reservation.id in said.cancel]
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))
    if _NAMES_DESTINATION.search(normalized) and not _NAMES_BY_DATETIME.search(normalized):
        return []
    return _reservations_named(text, parsed, reservations)


# 日・時間帯を指す言葉。これが無い文では、AI の読み取った日時だけで取り消す範囲を変えない
_SPEAKS_OF_DAY_OR_TIME = re.compile(r"[曜週日時月朝昼夕夜]|午前|午後|あした|あさって|きょう")


async def _cancel_scope_restated(
    db: AsyncSession,
    text: str,
    parsed: dict,
    *,
    shown: list[Reservation],
    upcoming: list[Reservation],
    guided_ids: Iterable[int],
) -> list[Reservation] | None:
    """取消の確認への返事が、見せた予約とは違う範囲を指しているか（正解 Q04・Q35・X1）。

    None＝違う範囲の話ではない（確認への答えとして読む）。空＝違う範囲だが、どれかは決まらない（一覧で選んでもらう）。
    予約があれば、その分だけで確認し直す。「はい、12/29だけで」を はい と読むと、残したい予約まで消えて元に戻せない。
    """
    joined = _joined_text(text)
    mentions_cancel = _CANCEL_WORDS.search(joined) is not None
    asks = parsed.get("intent") == "question" or _asks_or_supposes(text)
    # 「もう1件はそのままで」「次の予約は行きます」。新しい予約の話（「もう1件取りたい」）ではない
    keeps_another = not mentions_cancel and cancel_scope_words.names_another(text) and _keeps_this_part(text)
    if (
        len(upcoming) < 2
        or _wants_change_in_words(text)
        or _declines_reservation_list(text)
        or (not mentions_cancel and (asks or (_WANTS_NEW_BOOKING.search(joined) and not keeps_another)))
    ):
        return None
    everything, shown_ids = {r.id for r in upcoming}, {r.id for r in shown}
    told = shown_ids | set(guided_ids)

    def ask_only(wanted: Iterable[int]) -> list[Reservation] | None:
        wanted = set(wanted)
        # 案内を済ませたホットペッパーの予約は、確認の中身の違いに数えない
        same = wanted <= told and wanted & shown_ids == shown_ids
        return None if same else [r for r in upcoming if r.id in wanted]

    said = _said_cancel_scope(text, upcoming)
    says_all = _names_all_reservations(text)
    says_except = cancel_scope_words.says_except(text)
    if said.unsettled:
        return []
    if said.keep and not said.cancel and not said.keep & told and not mentions_cancel:
        return shown  # 「はい、1/8は行きます」。残すのは見せていない予約。見せた分の確認をもう一度出す
    if said.keep or says_except:
        if not said.keep:
            return _named_all_targets(text, parsed, upcoming)
        several_shown = len(shown_ids) > 1 and said.keep <= shown_ids
        base = said.cancel or (everything if says_all or (says_except and not several_shown) else shown_ids)
        if wanted := base - said.keep:
            return ask_only(wanted)
        rest = everything - said.keep
        # 「12/29は行けるので、もう1件をキャンセルで」（12/29 の確認の途中）。言い切っていなければ、残してほしいだけ
        return None if not _cancels_this_part(text) else ask_only(rest) if len(rest) == 1 else []
    if says_all and not said.only:
        if said.cancel <= told:
            return None  # まとめての「はい」・「両方」に広げる話は、確認の読み取りに任せる（CD62・CD73）
        return ask_only(said.cancel) if len(said.cancel) >= 2 else []
    if said.cancel:
        if said.several and shown_ids <= said.cancel:
            return None
        if said.unclear and ask_only(said.cancel) is not None:
            return []  # 「1/8は保留で」。取り消すとも残すとも決まらない
        return ask_only(said.cancel | shown_ids if said.too == said.cancel else said.cancel)
    if not said.mentioned and _SPEAKS_OF_DAY_OR_TIME.search(joined):
        # 「来週の月曜のほうで」。文に日時の数字が無いので、AI の読み取った日時を手がかりにする
        pointed = {r.id for r in _reservations_pointed_at(text, parsed, upcoming)}
        if pointed and _keeps_this_part(text):
            return ask_only(shown_ids - pointed) if shown_ids - pointed else None
        if pointed:
            return None if len(pointed) > 1 and shown_ids <= pointed else ask_only(pointed)
    if len(shown_ids) > 1:
        return [] if cancel_scope_words.names_only_some(text, len(shown_ids)) else None
    if cancel_scope_words.names_another(text):
        return shown if keeps_another else []
    if cancel_scope_words.picks_by_name(text) and _may_name_practitioner(text, parsed):
        # 1件の確認の途中の「上田先生の予約をキャンセルで」。見せた予約の担当ではなく、ほかの予約の担当
        requested = await _extract_requested_practitioner(db, text, parsed)
        if requested and all(r.practitioner_id != requested.id for r in shown):
            return [] if any(r.practitioner_id == requested.id for r in upcoming) else None
    return None


async def _turn_from_cancel(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    mode: str | None,
    draft: dict,
    note: str | None = None,
) -> str | None:
    """取消する予約を選ぶ一覧・取消の確認の最中に、別の話が来たか（正解 Q01・Q04）。予約には触らない。
    note は、取消をやめたことに続けて伝える一言（上限より長い施術時間など）。

    - "replied"：乗り換えて返事まで済ませた
    - "moved"：場面を変えた（変更の聞き取り・新しい予約）。呼び出した側が場面を読み直して、続きの処理に任せる
    - None：取消の続き（手がかり・はい／いいえ・読めない返事）
    """
    if mode not in _CANCEL_MODES or _BUTTON_ANSWER.get():
        return None
    parsed = parsed_intent or {}
    if mode == "autopilot_cancel_confirm":
        upcoming = await _find_upcoming_reservations(db, patient.id)
        shown = [r for r in upcoming if r.id in _cancel_question_shown(draft)]
        guided_ids = (draft.get("autopilot_cancel_asked") or {}).get("guided") or []
        restated = (
            await _cancel_scope_restated(db, text, parsed, shown=shown, upcoming=upcoming, guided_ids=guided_ids)
            if shown
            else None
        )
        if restated:
            await _ask_to_cancel(
                db, user_id=user_id, reply_token=reply_token, reservations=restated,
                changed={r.id for r in restated} != {r.id for r in shown},
            )
            return "replied"
        if restated is not None:
            await clear_user_draft(db, user_id)
            await _start_cancel_flow(
                db, user_id=user_id, reply_token=reply_token, patient=patient, text="",
                parsed_intent=None, reservations=upcoming,
            )
            return "replied"
    intent = parsed.get("intent")
    normalized = unicodedata.normalize("NFKC", text or "")
    # 「キャンセルじゃなくて変更したい」は、AI が cancel と読んでも変更の話。「変更はしません」は変更の話ではない
    refuses_cancel = _refuses_cancel(text)
    change_words = _wants_change_in_words(text) and (intent != "cancel" or refuses_cancel)
    wants_new = bool(_WANTS_NEW_BOOKING.search(normalized))
    said_datetime = bool(parsed.get("date") or parsed.get("time"))
    said_current = bool(parsed.get("current_date") or parsed.get("current_time"))
    if _declines_reservation_list(text) or not (
        change_words or intent == "change" or wants_new or said_datetime or said_current
    ):
        return None
    answer = (
        _read_cancel_confirmation_answer(text, parsed_intent)
        if mode == "autopilot_cancel_confirm"
        else confirmation.read_answer(text, parsed_intent)
    )
    if mode == "autopilot_cancel_confirm" and answer == confirmation.YES:
        return None  # 「はい。また改めて予約したいです」は、取り消したうえでのこれからの話（正解 Q07）

    upcoming = await _find_upcoming_reservations(db, patient.id)
    if mode == "autopilot_cancel_confirm":
        target_ids = set(_cancel_question_shown(draft))
    else:
        target_ids = set(draft.get("autopilot_cancel_candidate_ids") or [])
    targets = [r for r in upcoming if r.id in target_ids]
    if not targets:
        return None
    pointed = _reservations_pointed_at(text, parsed, upcoming)
    others = [r for r in pointed if r.id not in target_ids]

    if _asks_to_cancel(text, parsed_intent) and not (change_words and (intent == "change" or refuses_cancel)):
        if mode == "autopilot_cancel_confirm" and len(others) == 1 and len(pointed) == 1:
            # 確認している予約とは別の予約の日時を言って、取り消したい（Q04）
            await clear_user_draft(db, user_id)
            await _start_cancel_flow(
                db, user_id=user_id, reply_token=reply_token, patient=patient, text=text,
                parsed_intent=parsed_intent, reservations=others,
            )
            return "replied"
        return None
    if intent == "question" and not change_words:
        return None

    if not change_words and intent != "change" and wants_new:
        # 新しい予約の言い方（Q01）。取消をやめて、始まりの場面の新しい予約として受ける
        await reset_user_conversation(db, user_id, reason="cancel_turned_to_new_booking")
        _REPLY_ACK.set("\n".join(filter(None, [_CANCEL_NOT_DONE, note])))
        return "moved"

    if not change_words:
        if said_datetime:
            if any(r.id in target_ids for r in pointed) or _NAMES_BY_DATETIME.search(re.sub(r"\s+", "", normalized)):
                if mode == "autopilot_cancel_confirm" and len(others) == 1 and len(pointed) == 1:
                    # 確認の最中に、ほかの予約の日時だけを言った。その予約の取消の確認を出す
                    # （Claude Code が決めたこと：取り消すのは確認の はい のあとなので、選び直しと読んでも予約は消えない）
                    await clear_user_draft(db, user_id)
                    await _start_cancel_flow(
                        db, user_id=user_id, reply_token=reply_token, patient=patient, text=text,
                        parsed_intent=parsed_intent, reservations=others,
                    )
                    return "replied"
                return None  # 予約を選ぶ手がかり（Q01・Q02）
        elif intent != "change" or await _repeats_what_is_booked(db, text, parsed, targets):
            return None
        elif mode == "autopilot_cancel_select" and _select_cancel_targets(text, targets):
            return None
        elif answer != confirmation.UNCLEAR or _only_acknowledges(text) or _keeps_reservation(text):
            return None

    # 変更の言葉がある・対象と合わない日時。取消をやめて、予約は消さずに変更として受ける
    if len(pointed) == 1:
        reservation = pointed[0]
        # 「12/17の予約を18日に」は動かす先まで言っている。「12/17の予約を変更したい」の日付は、元の予約のこと
        says_destination = said_datetime and said_current
    else:
        # 「両方」の確認の途中なら、どちらの変更かは本人に選んでもらう（正解 X1）
        reservation = targets[0] if mode == "autopilot_cancel_confirm" and len(targets) == 1 else None
        if len(upcoming) == 1:
            reservation = upcoming[0]
        says_destination = said_datetime
    await clear_user_draft(db, user_id)
    _REPLY_ACK.set("\n".join(filter(None, [_CANCEL_NOT_DONE, note])))
    if is_hotpepper_booking(reservation) or (pointed and all(is_hotpepper_booking(r) for r in pointed)):
        await _guide_hotpepper_booking(
            db, user_id=user_id, reply_token=reply_token, reservations=pointed or [reservation]
        )
        return "replied"
    if reservation is None:
        await _start_change_selection(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservations=upcoming,
            wish=await _change_wish_with_conditions(db, text, parsed, upcoming),
        )
        return "replied"
    if (
        says_destination
        or _shift_request_minutes(normalized)
        or _MOVES_START.search(normalized)
        or parsed.get("constraints")
        or parsed.get("practitioner")
        or parsed.get("duration_minutes")
    ):
        # 中身まで言っている。変更の聞き取りの場面にして、いつもの読み取りに任せる
        await merge_user_draft(
            db, user_id, {"autopilot_change_reservation_id": reservation.id, _CHANGE_ASKED_KEY: "what"}
        )
        await set_user_mode(db, user_id, "autopilot_change_datetime")
        return "moved"
    await _ask_change_item(db, user_id=user_id, reply_token=reply_token, reservation=reservation)
    return "replied"


async def _repeats_what_is_booked(
    db: AsyncSession, text: str, parsed: dict, targets: list[Reservation]
) -> bool:
    """日時のほかの手がかり（担当）が、取り消そうとしている予約と同じか（正解 Q01）。"""
    requested = await _extract_requested_practitioner(db, text, parsed) if _may_name_practitioner(text, parsed) else None
    return requested is not None and any(r.practitioner_id == requested.id for r in targets)


# ─── 確認（はい／いいえ）への返事のうち、予約をやめる・案内した日時を断る・新しい希望を添える文（正解 Q05・Q38・Q40） ───


def _awaits_booking_answer(mode: str | None) -> bool:
    """新しい予約・変更の確認（取消の確認のほか）に、文字で返事が来た場面か。"""
    return mode in _CONFIRM_FORM_MODES.values() and mode != "autopilot_cancel_confirm" and not _BUTTON_ANSWER.get()


def _names_when(text: str) -> bool:
    """日付・時刻・時間帯のどれかを言っているか。"""
    return _mentions_explicit_date(text) or _mentions_clock_time(text) or _has_vague_time_period(text)


def _gives_up_the_visit(text: str) -> bool:
    """取消の言葉を使わずに「行けなくなりました」と言い、別の日時も変更も望んでいない文か（正誤表 A38）。"""
    rest = _rest_after_giving_up_the_visit(text)
    return rest is not None and not _names_when(rest) and not _wants_change_in_words(text)


def _moves_instead_of_cancelling(text: str, parsed: dict | None, mode: str | None) -> bool:
    """AI は取消と読んだが、確認している日時を断って別の日時の話をしている文か（正誤表 A31・A53・A54）。

    「行けなくなったので別の日にしたいです」「29日は行けなくなったので30日に」。取消の言葉があれば取消の話のまま。
    """
    if not _awaits_booking_answer(mode) or (parsed or {}).get("intent") != "cancel" or _CANCEL_WORDS.search(text or ""):
        return False
    if _turned_down(text):
        return True
    joined = _joined_text(text)
    return bool(
        (_CANNOT_COME_ANY_MORE.search(joined) or _SAYS_CANNOT_COME.search(joined))
        and not _gives_up_the_visit(text)
        and (_names_when(text) or _wants_change_in_words(text))
    )


def _with_the_spoken_period(text: str, parsed: dict) -> dict:
    """「土曜の午後で」の時間帯を、AI が条件として返さなくても、探す範囲に入れる（正解 D3）。AI の範囲があればそのまま。"""
    window = None if _mentions_clock_time(text) else _vague_time_window(text)
    filters = build_slot_filters(parsed.get("constraints"))
    if window is None or filters.window_start_min is not None or filters.window_end_min is not None:
        return parsed
    spoken = f"window:{window[0] // 60:02d}:00-{window[1] // 60:02d}:00"
    return {**parsed, "constraints": [*(parsed.get("constraints") or []), spoken]}


async def _slot_being_confirmed(
    db: AsyncSession, *, user_id: str, mode: str | None, draft: dict, request_id: str | None
) -> dict | None:
    """新しい予約の確認に、いま出している内容。形は _shown_slot と同じ（決まっていない項目は None）。"""
    if mode == "autopilot_slot_confirm":
        return _shown_picked_slot(draft)
    if mode == "autopilot_booking_confirm":
        asked = (await get_request(db, request_id, line_user_id=user_id) if request_id else None) or {}
        return _shown_slot(
            _parse_request_start(asked),
            _parse_iso_datetime(asked.get("end_time_iso")),
            practitioner_id=asked.get("practitioner_id"),
            menu_id=asked.get("menu_id"),
        )
    return {
        "date": draft.get("autopilot_pending_date") if mode == "autopilot_date_confirm" else draft.get("date"),
        "start": draft.get("time"),
        "duration_minutes": draft.get("duration_minutes"),
        "practitioner_id": draft.get("practitioner_id"),
        "menu_id": draft.get("menu_id"),
    }


async def _change_being_confirmed(db: AsyncSession, draft: dict, target: Reservation | None) -> dict | None:
    """変更の確認に、いま出している内容。形は _shown_slot と同じ。「今と同じ内容」の確認なら、今の予約。"""
    if draft.get("autopilot_change_same"):
        return _shown_reservation(target)
    menu_change = await _pending_menu_change(db, draft)
    return _shown_slot(
        _parse_iso_datetime(draft.get("autopilot_change_start_time_iso")),
        _parse_iso_datetime(draft.get("autopilot_change_end_time_iso")),
        practitioner_id=draft.get("autopilot_change_practitioner_id"),
        menu_id=getattr(menu_change.get("menu"), "id", None) if menu_change else getattr(target, "menu_id", None),
    )


async def _accept_usual(db: AsyncSession, *, user_id: str, draft: dict, preset: dict) -> dict:
    """いつものメニュー・施術時間・担当を、本人が承知した値として下書きに入れる（正解 C2）。"""
    usual = await _usual_with_stated(db, draft, preset)
    accepted = {
        _CONFIRM_UNCLEAR_KEY: 0,
        "menu_id": usual["menu_id"],
        "menu_name": usual["menu_name"],
        "duration_minutes": usual["duration_minutes"],
        # 本人が「いつもの」でよいと答えた。登録情報からの推定ではなくなった（正解 C2）
        "usual_confirmed": True,
        "assumed_menu": False,
        "assumed_practitioner": False,
        "assumed_duration": False,
    }
    if usual.get("practitioner_id"):
        accepted["practitioner_id"] = usual["practitioner_id"]
        accepted["practitioner_name"] = usual["practitioner_name"]
    return await merge_user_draft(db, user_id, accepted)


async def _ask_for_another_slot(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    mode: str | None,
    draft: dict,
    text: str,
) -> None:
    """新しい予約の確認に「いいえ」「その時間は難しいです」（正解 Q38・P19・P20・P21 の A04・A31・A53）。予約は作らない。

    確認していた日付・時刻・選んだ枠・前に出した候補を外して、日時をもう一度聞く。メニュー・施術時間・担当は残す。
    指名していない担当は、確認の枠に割り当てただけなので下書きに足さない（Claude Code が決めたこと）。
    """
    if mode == "autopilot_booking_confirm":
        asked = (await get_request(db, request_id, line_user_id=user_id) if request_id else None) or {}
        missing = {
            key: asked.get(key) for key in ("menu_id", "menu_name", "duration_minutes") if asked.get(key) and not draft.get(key)
        }
        await merge_user_draft(db, user_id, missing, request_id)
    await _reset_today_conditions(db, user_id, request_id, new_date=None)
    await merge_user_draft(
        db, user_id, {_CONFIRM_UNCLEAR_KEY: 0}, request_id, drop=("autopilot_pending_date", "constraints")
    )
    await set_user_mode(db, user_id, "waiting_datetime", request_id)
    facts = ["承知いたしました。"]
    if _turned_down(text) == "time":
        facts.append("ほかのお時間もご案内できます。")
    plan = replace(_change_datetime_question_plan(), facts=facts)
    autopilot_log.note("plan", form="confirm_declined", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _ask_day_to_move_to(
    db: AsyncSession, *, user_id: str, reply_token: str | None, reservation: Reservation, shown: dict
) -> None:
    """変更の確認に「いいえ、別の日で」（P34・P35 の A47・A53）。日付だけ外して、何日に変えるかを聞く。

    確認に出していた時刻と、頼まれていた担当・施術時間・メニューは覚えておき（change_draft.Said）、日を答えたらその内容で
    確認する。候補から選んだだけの担当は、指名として残さない（F2・CD48）。予約はそのまま。
    """
    said = replace((await _change_said(db, user_id, reservation)).for_another_day(), closed_day=None).with_window(None)
    await _save_change_said(db, user_id, replace(said, time=shown["start"]))
    await merge_user_draft(
        db,
        user_id,
        {"autopilot_change_reservation_id": reservation.id, _CHANGE_ASKS_DAY_KEY: True, _CONFIRM_UNCLEAR_KEY: 0},
        drop=tuple(key for key in _CHANGE_PENDING_KEYS if key != _CHANGE_ASKS_DAY_KEY) + (offered_slots.DRAFT_KEY,),
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")
    plan = ReplyPlan(facts=["承知いたしました。"], ask="何日に変更なさいますか？", ask_about="何日", keep=["何日"])
    autopilot_log.note("plan", form="change_day_declined", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _receive_turned_down_slot(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    mode: str | None,
    draft: dict,
    request_id: str | None,
) -> bool:
    """確認の途中で、案内した日・時刻だけを断る文（「その時間は難しいです」「別の日でお願いします」）。受けたら True。

    断られたところだけを外して聞き直す（正解 Q38・Q40、P11・P12・P19・P20・P21・P34・P35 の A31・A47・A53）。メニューの
    ボタンも施術時間の質問も出さない。代わりの日時・担当などを言っていれば、ここでは受けない（言い直し・交渉が受ける）。
    """
    refused = _turned_down(text) if _awaits_booking_answer(mode) else None
    parsed = {**(parsed_intent or {}), "intent": "new"}
    if (
        refused is None
        or parsed.get("needs_human")
        or _asks_to_cancel(text, parsed_intent)
        or build_slot_filters(parsed.get("constraints")).has_condition
    ):
        return False

    if mode in _CHANGE_MODES:
        reservation_id = draft.get("autopilot_change_reservation_id")
        target = await db.get(Reservation, int(reservation_id)) if reservation_id else None
        if refused != "date" or target is None or target.status in _GONE_STATUSES:
            return False  # 時刻だけの断りは「いいえ」と同じ（どこを変えるかを聞く・P34 の A31）
        shown = await _change_being_confirmed(db, draft, target)
        if shown is None or await _wishes_unlike_shown(db, text, parsed, shown):
            return False
        await _ask_day_to_move_to(
            db, user_id=user_id, reply_token=reply_token, reservation=target, shown=shown
        )
        return True

    shown = await _slot_being_confirmed(db, user_id=user_id, mode=mode, draft=draft, request_id=request_id)
    if await _wishes_unlike_shown(db, text, parsed, shown):
        return False
    if mode in {"autopilot_slot_confirm", "autopilot_booking_confirm"} or (
        mode == "autopilot_date_confirm" and refused == "time"
    ):
        await _ask_for_another_slot(
            db, user_id=user_id, reply_token=reply_token, request_id=request_id, mode=mode, draft=draft, text=text
        )
        return True

    if mode == "autopilot_confirm_usual":
        preset = await _get_patient_default_preset(db, patient)
        if not preset:
            return False
        # 断られたのは日時で、メニューではない。いつものメニュー・施術時間・担当は残す（P11 の A31・A53）
        await _accept_usual(db, user_id=user_id, draft=draft, preset=preset)
    dropped = ("time", _VAGUE_TIME_KEY, "constraints") if refused == "time" else ("date", "autopilot_pending_date")
    kept = await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: 0}, request_id, drop=dropped)
    await set_user_mode(db, user_id, "waiting_datetime", request_id)
    day = _parse_iso_date(kept.get("date"))
    if refused == "date":
        plan = ReplyPlan(ask="何日になさいますか？", ask_about="何日", keep=["何日"])
    elif day is not None:
        plan = ReplyPlan(ask=f"{_day_word(day)}は何時からにいたしますか？", ask_about="何時", keep=[_day_word(day), "何時"])
    else:
        plan = _change_datetime_question_plan()
    plan = replace(plan, facts=["承知いたしました。"])
    autopilot_log.note("plan", form="confirm_declined", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))
    return True


async def _take_new_wish(
    db: AsyncSession,
    *,
    user_id: str,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    mode: str | None,
    draft: dict,
) -> tuple[dict, dict] | None:
    """確認の途中で言われた新しい希望（「いいえ、土曜の午後で」）を下書きに入れる（正解 Q40・CD07・Q12・A47）。無ければ None。

    言われた項目だけを差し替える。日・時間帯だけを言われたときは、断られた時刻を外す。返すのは（下書き, 新しい希望）。
    """
    if _BUTTON_ANSWER.get():
        return None
    parsed = _with_the_spoken_period(text, {**(parsed_intent or {}), "intent": "new", "polarity": None})
    shown = await _slot_being_confirmed(db, user_id=user_id, mode=mode, draft=draft, request_id=None)
    wishes = await _wishes_unlike_shown(db, text, parsed, shown)
    if not wishes:
        return None
    if not _mentions_explicit_date(text):
        parsed["date"] = None
    if "time" not in wishes:
        parsed["time"] = None
        if wishes.keys() & {"date", "period"}:
            draft = await merge_user_draft(db, user_id, {}, drop=("time",))
    merged = await _merge_autopilot_slots(
        db,
        user_id=user_id,
        text=text,
        patient=patient,
        previous=draft,
        parsed=parsed,
        menu_kind=wishes.get("menu_kind"),
    )
    return merged, wishes


async def _route_cancel_request(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    mode: str | None,
    draft: dict,
) -> bool:
    """キャンセルの依頼を、いまの場面の処理より先に受ける（正解 G1・G2）。

    以前のキャンセルの受け口は「どの場面の処理にも当たらなかったとき」だけ通っていた。
    変更の日時待ち・確認待ち・候補の提示中は、その場面の処理が先に受けてしまい、
    2026-09-28 実機で「キャンセルだけよろしく」に予約の聞き直しを返し、
    「13時からの予約キャンセル」で予約を別の担当へ動かした。

    - 変更の途中 → 動かそうとしていた予約のキャンセル確認へ。別の予約の日時を言っていれば、その予約（正解 Q04）
    - 新しい予約の途中 → 既存の予約を指していればそのキャンセル確認へ。指していなければ、
      いまの予約の手続きをやめる（既存の予約には触らない）。予約が無い人が、下書きと違う日時の予約を
      名指ししたときは、見つからないことと電話（正解 Q09）
    - 変更の途中の「変更はやめます」「変更をキャンセルしたい」→ 変更の手続きをやめるだけ。予約はそのまま（正解 Q06）
    - 変更の途中の「キャンセルじゃなくてそのままで」→ 同じく、やめるだけ。「キャンセルじゃなくて12/28に変更」→ 変更の続き
    - 新しい予約・変更の確認への「行けなくなりました」→ 取消の言葉が無くても、上の「途中」と同じ（正解 Q05・P34 の A38）
    - 確認への「キャンセルしないでください」→ 手続きはやめず、同じ確認の出し直し（P34 の A57。False を返す）
    - それ以外の場面 → 従来の受け口（False を返す）
    """
    confirming = _awaits_booking_answer(mode)
    if confirming and _refuses_cancel(text) and not (mode in _CHANGE_MODES and "そのまま" in text):
        return False
    withdraws = confirming and _gives_up_the_visit(text)
    if mode in _CHANGE_MODES and not _BUTTON_ANSWER.get():
        continues = _wants_change_in_words(text) or any(
            (parsed_intent or {}).get(key) for key in ("date", "time", "practitioner", "duration_minutes")
        )
        if _refuses_cancel(text) and continues:
            return False
        if _gives_up_change(text, parsed_intent) or _refuses_cancel(text):
            await _stop_procedure(
                db, user_id=user_id, reply_token=reply_token, patient=patient, mode=mode, reason="change_given_up"
            )
            return True
    if mode in _CANCEL_MODES or not (withdraws or _asks_to_cancel(text, parsed_intent)):
        return False
    parsed_intent = _without_unsaid_reservation(text, parsed_intent)

    if mode in _CHANGE_MODES:
        target_id = draft.get("autopilot_change_reservation_id")
        target = (
            await _find_owned_cancellable_reservation(db, patient.id, int(target_id)) if target_id else None
        )
        upcoming = await _find_upcoming_reservations(db, patient.id)
        pointed = _reservations_pointed_at(text, parsed_intent, upcoming)
        if _names_all_reservations(text) and len(upcoming) > 1:
            chosen: list[Reservation] | None = upcoming  # 変更の途中の「やっぱり両方キャンセルで」（正解 Q04・CD62）
        elif pointed and (target is None or all(r.id != target.id for r in pointed)):
            chosen = pointed
        else:
            chosen = [target] if target else None
        await clear_user_draft(db, user_id)
        await _start_cancel_flow(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            text=text,
            parsed_intent=parsed_intent,
            reservations=chosen,
        )
        return True

    if mode in _NEW_BOOKING_MODES:
        upcoming = await _find_upcoming_reservations(db, patient.id)
        named = _reservations_named(text, parsed_intent, upcoming) or _reservations_at_original_time(
            parsed_intent, upcoming, draft, mode
        )
        kept = _said_cancel_scope(text, upcoming).keep  # 「12/26は行きます。こっちはキャンセルで」の 12/26（G5）
        named = [reservation for reservation in named if reservation.id not in kept]
        if not named and _CANCELS_EXISTING_RESERVATION.search(unicodedata.normalize("NFKC", text or "")):
            named = upcoming  # 「今の予約をキャンセル」。2件以上なら一覧から選んでもらう（X1）
        if not upcoming and _names_reservation_outside_draft(text, parsed_intent, draft):
            await _reply_no_reservation_found(
                db, user_id=user_id, reply_token=reply_token, notification=f"LINEキャンセル要確認: {patient.name}様"
            )
            return True
        if named:
            await reset_user_conversation(db, user_id, reason="booking_cancelled_by_patient")
            await _start_cancel_flow(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=patient,
                text=text,
                parsed_intent=parsed_intent,
                reservations=named,
            )
            return True
        await _stop_procedure(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            mode=mode,
            reason="booking_cancelled_by_patient",
            lead="ご予約のお手続きを取りやめました。",
        )
        return True

    return False


def _requires_human_priority(parsed: dict, text: str) -> bool:
    """事実照会より人の対応を優先すべき緊急・苦情を判定する。"""
    constraints = parsed.get("constraints") or []
    if any(str(item).strip().lower() == "urgency:high" for item in constraints):
        return True
    return any(word in (text or "") for word in ("クレーム", "苦情", "ひどい", "最悪", "怒って"))


def _is_booking_or_change_menu_trigger(text: str) -> bool:
    return (text or "").strip().replace("／", "/") in {"予約/変更", "予約", "変更"}


def _looks_like_autopilot_booking_message(text: str) -> bool:
    normalized = (text or "").strip()
    return any(
        token in normalized
        for token in (
            "予約", "よやく", "空き", "あき", "取りたい", "お願い", "いつもの",
            "今日", "明日", "明後日", "午前", "午後", "夕方", "夜", "朝", "曜日",
            "キャンセル", "取消", "変更", "変え", "ずら", "リスケ",
            "cancel", "reschedule", "change", "appointment",
        )
    )


def _normalize_confirmation_text(text: str) -> str:
    return re.sub(r"[\s\u3000,，!！?？。､、…]+", "", (text or "").lower())


# 語の並びは app/services/confirmation.py に置いてある。
# 確認（はい/いいえ）の読み取りには、この2つを **直接使わない** こと。
# 部分一致の bool なので「わからない」を表現できず、"お願い" だけで肯定になる。
# 確認は confirmation.read_answer（三値）を通す。
_NEGATIVE_MARKERS = confirmation.NEGATIVE_MARKERS
_AFFIRMATIVE_MARKERS = confirmation.AFFIRMATIVE_MARKERS

# 確認ではない用途（候補時刻の明示選択・単一候補への肯定）だけがここを使う。
_is_negative = confirmation.looks_negative
_is_affirmative = confirmation.looks_affirmative


def _extract_alternative_choice(text: str, count: int) -> int | None:
    # 文の中の1桁を何でも番号と読むと、「2人で来ます」が取消の一覧の2番になる。読み方は候補の番号と同じ1か所（正解 A28）
    return offered_slots.listed_index(text, count)


def _extract_alternative_time_choice(text: str, alternatives: list[dict]) -> int | None:
    """提示済み候補の開始時刻を自然文で指定した明示選択を返す。"""
    # 全角コロンだけを直すのでは足りない。「１４：００」のように数字も全角で来る。
    message = normalize_input_text(text)
    if not _is_affirmative(message) and not re.search(r"(?:にして|にします|取(?:り|れ))", message):
        return None

    matches: list[int] = []
    for index, alternative in enumerate(alternatives, 1):
        start = str(alternative.get("start") or "")
        hour, separator, minute = start.partition(":")
        if not separator or not hour.isdigit() or not minute.isdigit():
            continue
        time_pattern = rf"(?<!\d){hour_pattern(int(hour))}(?:[:：]{minute}|時(?!間){int(minute)}?分?)(?!\d)"
        if re.search(time_pattern, message):
            matches.append(index)
    return matches[0] if len(matches) == 1 else None


def _select_offered_alternative(text: str, alternatives: list[dict]) -> int | None:
    """番号・候補時刻・単一候補への肯定を、提示済み候補の明示選択に正規化する。"""
    choice = _extract_alternative_choice(text, len(alternatives))
    if choice is not None:
        return choice
    choice = _extract_alternative_time_choice(text, alternatives)
    if choice is not None:
        return choice
    return 1 if len(alternatives) == 1 and _is_affirmative(text) else None


# 「施術時間を30分にしてほしい」「30分にしてほしい」「施術時間を半分に」（正解 F6・F10）。「1時間半にしてほしい」「倍に」も同じ
_LENGTH_WORDS = r"(?:\d+(?:\.\d)?|[一二三四五六七八九十])\s*時間(?:半|\s*\d+\s*分)?|\d+\s*分|半分|倍"
_DURATION_CHANGE_REQUEST = re.compile(
    rf"(?:施術時間|(?<![\d一二三四五六七八九十 ])時間)を?.{{0,10}}?(?:{_LENGTH_WORDS}|短く|長く|延ば|伸ば)"
    rf"|(?:{_LENGTH_WORDS})に(?:して|したい|変え|でき|お願い|なり)"
)


def _asks_duration_change(text: str) -> bool:
    """施術時間だけを変えたい、という文か。日付・時刻が入っていれば新しい予約・日時の変更として扱う。"""
    if _mentions_explicit_date(text) or _mentions_clock_time(text):
        return False
    return bool(_DURATION_CHANGE_REQUEST.search(text or ""))


def _restates_booking_conditions(text: str, parsed: dict | None, practitioner_names: Iterable[str] = ()) -> bool:
    """確認の途中の文が、日時・施術時間・担当を言い直しているか（言葉が文に入っているときだけ）。"""
    parsed = parsed or {}
    if (_day_said_in(text, parsed) or _mentions_clock_time(text)) and (parsed.get("date") or parsed.get("time")):
        return True
    if _extract_duration_minutes(text):
        return True
    if confirmation.names_director(text) or confirmation.names_practitioner(text, practitioner_names):
        return True
    return bool(_NAMES_PRACTITIONER_HINT.search(text or "") and parsed.get("practitioner"))


async def _usual_with_stated(db: AsyncSession, draft: dict, preset: dict) -> dict:
    """いつもの に、本人がこの会話で言った施術時間・担当を重ねる（正解 C4・C8 ①・X6'）。

    2026-12-14 本番の複製のテスト：「12/17の11時から10分だけ」が、いつもの の確認で60分と出て、
    ［はい］で60分の予約になった（20分で取る決まり＝X6'）。分数を選べないメニュー（保険診療）は登録のまま。
    """
    out = {
        "menu_id": preset.get("menu_id"),
        "menu_name": preset.get("menu_name"),
        "duration_minutes": preset.get("duration_minutes"),
        "practitioner_id": preset.get("practitioner_id"),
        "practitioner_name": preset.get("practitioner_name"),
    }
    if draft.get("stated_duration_minutes") and draft.get("duration_minutes"):
        menu = await db.get(Menu, int(preset["menu_id"])) if preset.get("menu_id") else None
        if menu is None or menu.is_duration_variable:
            out["duration_minutes"] = int(draft["duration_minutes"])
    if draft.get("practitioner_id") and draft.get("assumed_practitioner") is False:
        out["practitioner_id"] = draft["practitioner_id"]
        out["practitioner_name"] = draft.get("practitioner_name")
    return out


def _button_answer_scope() -> str | None:
    """いま処理しているボタンの答えの種類（重複の見分けに使う）。文字で届いた受信は None。"""
    answer = _BUTTON_ANSWER.get()
    if not answer:
        return None
    return "button:" + "&".join(f"{key}={value}" for key, value in sorted(answer.items()))


def _has_cancellation_intent(text: str) -> bool:
    return bool(re.search(r"キャンセル|取り消|取消|やめたい|cancel|annul|cancelar|취소", text or "", re.IGNORECASE))


# 「17時に動かして」「予約を動かしたい」。行き先（日時）か予約に続くものだけ（「首を動かすと痛い」は予約の話ではない）
_MOVES_BOOKING = (
    r"(?:[日曜時分半週月]|\d|午前|午後|あした|あさって)\s*(?:に|へ|まで)\s*動か(?:し(?!やす|にく|づら)|[すせ])|(?:予約|日時|日程|日にち|時間)\s*[をはも]?\s*動か(?:し(?!やす|にく|づら)|[すせ])"
)


def _has_change_intent(text: str) -> bool:
    return bool(
        re.search(
            r"変更|変え|ずら|リスケ|reschedule|change|move|改期|更改|변경|" + _MOVES_BOOKING, text or "", re.IGNORECASE
        )
    )


def _has_change_word_other_than_shift(text: str) -> bool:
    """「変更」の語があるか。ただし「ずらす」は開始をずらす（A19）自体の動詞なので数えない。"""
    return bool(re.search(r"変更|変え|リスケ|reschedule|change|move|改期|更改|변경", text or "", re.IGNORECASE))


# すでにある予約を指す言葉。院の返信は「今のご予約」と書くので、同じ言い方で返されても読めるようにする（Q20・Q41）
_EXISTING_RESERVATION_WORDS = r"(?:(?:今|いま|もと|元)の(?:ご)?予約|(?:今|すでに|既に)ある(?:(?:ご)?予約)?|(?:取って|入れて)いる(?:ご)?予約)"
# 新しい予約の途中で、取り消すのが「すでにある予約」だとはっきり言っている文（「今の予約をキャンセル」）。指す言葉と取消の語が
# 離れている文（「今の予約もあるので、これはキャンセルで」）は当てない。当たらなければ手続きをやめるだけで、予約は消えない（G5）
_CANCELS_EXISTING_RESERVATION = re.compile(
    _EXISTING_RESERVATION_WORDS + r"(?:の方|のほう)?(?:は|を|の|も)?(?:" + _CANCEL_WORDS.pattern + ")", re.IGNORECASE
)

# 日時を言わずに、すでにある予約を指す言い方（「前の予約」「さっき取った予約」「もう1件のほう」）。「この予約」「その予約」、
# 動かす先の「16時の予約に」「早い方に」、残すと言っている「前の予約は残して」は含めない
_POINTS_AT_A_RESERVATION = re.compile(
    r"(?:(?:(?<![こそ])の|た|る)(?:(?:ご)?予約|ほう|方|やつ|分)|もう(?:1|一|ひと)(?:件|つ)"
    r"|(?:前|先|最初|元|もと)の(?=[はをも])|(?:入って|取って|取れて|入れて)[いあ]?るの(?=[はをも]))"
    r"(?!に|へ|が(?:いい|良い|よい|都合|助か)|とは別|(?:の方|のほう)?(?:は|を|も)?(?:そのまま|残|動かさ|行き|伺))"
)
# いま頼んでいる方を指す言い方（「こっちの予約」「今お願いしている方」「2件目の予約」）。すでにある予約を指す言葉としては読まない
_THE_ONE_BEING_MADE = re.compile(
    r"(?:こっち|こちら|今回|新しい(?:方|ほう)|あと|(?<![午前])後|(?:2|二|ふた)(?:件目|つ目|つめ))の(?:(?:ご)?予約|ほう|方|やつ|分)"
    r"|(?:今|いま|さっき|先ほど)(?:お願い|おねがい|頼|たの|言|作|取ろう)[^、。,.\s]{0,6}?(?:(?:ご)?予約|ほう|方|やつ|分|の)"
)


def _points_at_a_reservation(body: str) -> bool:
    """日時を言わずに、すでにある予約を指しているか。"""
    return bool(
        _POINTS_AT_EXISTING_RESERVATION.search(body)
        or _POINTS_AT_A_RESERVATION.search(_THE_ONE_BEING_MADE.sub("", body))
    )


def _without_unsaid_reservation(text: str, parsed: dict | None) -> dict | None:
    """取消の頼みから、本人が言っていない予約の日時を外す（正解 G5・G1）。

    2件目を頼んでいる途中の「やっぱりキャンセルで」に、AI が1件目の日時を補って返す（2026-12-25 本物の Gemini）。
    そのまま読むと1件目を指したことになり、「はい」で残したい予約が消える。日時・担当・「前の予約」のどれも
    言っていない文では、どの予約かは言っていない。日本語の文字が無い文は、言葉の手がかりを読めないので外さない。
    """
    body = unicodedata.normalize("NFKC", text or "")
    if not parsed or not _JAPANESE_CHAR.search(body):
        return parsed
    if (
        _mentions_explicit_date(body)
        or _mentions_clock_time(body)
        or _has_vague_time_period(body)
        or _NAMES_PRACTITIONER_HINT.search(body)
        or _points_at_a_reservation(body)
    ):
        return parsed
    if not re.search(r"[ぁ-ヿ]", body) and (_says_a_date(body) or _says_a_time(body)):
        return parsed  # 「取消明天的预约」のような、かなの無い文の日時
    return {**parsed, "date": None, "time": None, "current_date": None, "current_time": None}


def _asks_to_cancel(text: str, parsed: dict | None) -> bool:
    """キャンセルの依頼か（正解 G1・G2）。

    日時が入っていても、AIが change と読んでも、「キャンセル」の語があれば依頼として受ける。
    2026-09-28 実機: 変更の途中の「10月3日13時からの予約キャンセルしといて」が
    変更先の日時として読まれ、予約が時田から上田へ動いた。
    受けた後は必ず「キャンセルしてよろしいですか」を挟むので、取り違えても予約は消えない。
    """
    if (parsed or {}).get("intent") == "cancel":
        return True
    return bool(_CANCEL_WORDS.search(text or ""))


def _refuses_cancel(text: str) -> bool:
    """取消の語を打ち消していて、ほかに取り消したいと言っていない文か（「キャンセルじゃなくて変更したい」）。"""
    rest, declined = _DECLINED_CANCEL.subn("", _joined_text(text))
    return bool(declined) and not _CANCEL_WORDS.search(rest)


def _wants_change_in_words(text: str) -> bool:
    """変えたいという言葉があるか。「変更じゃなくて」「変更はしません」のように打ち消した分は数えない。"""
    rest = _DECLINED_CHANGE.sub("", _joined_text(text))
    return bool(_has_change_intent(rest) or _shift_request_minutes(rest) or _MOVES_START.search(rest))


def _gives_up_change(text: str, parsed: dict | None) -> bool:
    """変更をやめる、とだけ言っている文か（「変更はやめます」「変更をキャンセルしたい」・正解 Q06）。

    「変更はやめてキャンセルで」（取消の依頼）・「日時の変更はなしで、担当を変えたい」（変更の続き）・質問は含めない。
    """
    joined = _joined_text(text)
    rest, declined = _DECLINED_CHANGE.subn("", joined)
    rest = _DECLINED_CANCEL.sub("", re.sub(r"今日は|本日は", "", rest))
    parsed = parsed or {}
    return (
        bool(declined)
        and parsed.get("intent") != "question"
        and not any(parsed.get(key) for key in ("date", "time", "practitioner", "duration_minutes", "constraints"))
        and not _has_change_intent(rest)
        and not _CANCEL_WORDS.search(rest)
        and not re.search(r"担当|先生|日|時|分|曜|メニュー|早|遅|[?]|ですか|ますか", rest)
    )


def _read_cancel_confirmation_answer(
    text: str, parsed: dict | None, *, sent_before_question: bool = False
) -> str:
    """取消の確認への答えを YES / NO / UNCLEAR で読む（正解 Q07・CD16・CD72）。読むのは `confirmation.read_answer`。

    ここが足すのは、変更したい・新しく予約したいと言っているかだけ。
    sent_before_question は、確認を見る前に送られた2通目の「キャンセルしたいです」。確認への答えとは読まない。
    """
    return confirmation.read_answer(
        text,
        _without_unsaid_wishes(text, parsed),
        kind=confirmation.CANCEL,
        wants_other=_wants_change_in_words(text),
        wants_new_booking=_WANTS_NEW_BOOKING.search(_joined_text(text)) is not None,
        sent_before_question=sent_before_question,
    )


def _reservations_named(text: str, parsed: dict | None, reservations: list) -> list:
    """本文（と読み取った日時）が指している予約。指していなければ空。"""
    parsed_date = _parse_iso_date((parsed or {}).get("date"))
    parsed_time = str((parsed or {}).get("time") or "")[:5]
    named = []
    for reservation in reservations:
        start = reservation.start_time.astimezone(JST)
        if parsed_date or parsed_time:
            if parsed_date and start.date() != parsed_date:
                continue
            if parsed_time and start.strftime("%H:%M") != parsed_time:
                continue
            named.append(reservation)
        elif _matches_reservation_datetime(text, reservation):
            named.append(reservation)
    return named


async def _booked_by_this_event(db: AsyncSession) -> bool:
    """この1通で、もう予約を作ってあるか（返事の前に落ちて処理し直しているとき）。そのときは同じ予約で返事だけをする。"""
    source_ref = _line_reservation_source_ref()
    if not source_ref:
        return False
    return await db.scalar(select(Reservation.id).where(Reservation.source_ref == source_ref)) is not None


async def _assert_bookable_duration(
    db: AsyncSession,
    menu_id: int | None,
    start_dt: datetime,
    end_dt: datetime,
    announced_at: datetime | None = None,
) -> None:
    """autopilot が確定してよい施術時間か最後に検算する。

    可変メニューでは menus.duration_minutes が刻み幅として登録されているため、
    経路によっては 10 分の施術が組まれてしまう。確定直前でここを必ず通す。

    あわせて、今日の予約の開始が過ぎていないこと、案内した時刻から15分以上あったことも見る
    （正解 A11・CD31）。services 層の create_reservation には入れない（スタッフの予約表を止めないため）。
    """
    assert_start_allowed_at_confirm(start_dt, now_jst(), announced_at)
    minutes = int((end_dt - start_dt).total_seconds() // 60)
    floor = await get_autopilot_min_duration(db)
    menu = await db.get(Menu, menu_id) if menu_id else None
    minimum = effective_menu_min_duration(menu, floor)
    if minutes < minimum:
        raise ValueError(
            f"autopilot booking duration too short: {minutes}min < {minimum}min "
            f"(menu_id={menu_id})"
        )


async def _compose_autopilot_reply(
    situation: str,
    context: dict,
    parsed: dict | None = None,
) -> str:
    # どの場面として返信を作り、AIに何を事実として渡したか（LINE自動予約の記録）
    autopilot_log.note("situation", name=situation, facts=context)
    db = _AUTOPILOT_DB_CONTEXT.get()
    user_id = _AUTOPILOT_USER_CONTEXT.get()
    enriched_context = dict(context)
    # ★会話の履歴は、返信を作るAIにも解析するAIにも渡さない（2026-09-16 決定）。
    #
    # 事実はコードが調べて渡し、AIは言い回しだけを整える。会話の進行を決めるのは箱。
    # 8/15 から 9/16 まで会話の記録は壊れていて空のまま届いており、8/18 以降の
    # 「AIに履歴を渡す」「AIの返信目的を優先する」仕組みは、その状態で調整されていた。
    # 9/16 に記録を直した途端、AIが自分の過去の返事（「時田はいっぱい」）を読んで
    # 返信の目的を決め、実際に空いていた時田の午後を断り続けた（実機 9:35〜9:37）。
    #
    # 挨拶を1日1回にするのは _apply_daily_greeting がコードで判定するので、
    # AIに履歴を読ませる必要は無い。
    #
    # 以下は 8/24 からの仕組み。AIが決めた返信の目的を状況より優先する。
    #
    # ただし「はい/いいえ」を待つ場面は例外で、何を聞くかはコードが決める。
    # ここで conversation_goal を渡すと、Geminiが別の質問（例:「改めて別の日程で
    # ご予約をお取りしましょうか？」）に差し替えてしまい、返ってきた はい/いいえ を
    # コードは自分が聞いたつもりの質問への答えとして読む＝意味が反転する。
    # 2026-09-04 本番: キャンセル確認で「いいえ。改めて連絡します」が
    # 「キャンセルしない」と解釈され、取消が無効になった。
    if (
        parsed
        and parsed.get("conversation_goal")
        and situation not in _CODE_OWNED_QUESTION_SITUATIONS
    ):
        enriched_context["conversation_goal"] = parsed["conversation_goal"]
    # 休診日を「満席」と言い換えたり施術時間を作り話しないよう、院の事実を毎回同梱する
    enriched_context["clinic"] = _AUTOPILOT_CLINIC_CONTEXT.get()
    # 前の会話から引き継いだ日時は患者が今回述べたものではない。
    # 断言すると「月曜日のご予約ですね」と決めつける事故になるので、確認扱いに落とす。
    if parsed and parsed.get("date_inherited") and enriched_context.get("date"):
        enriched_context["assumed_date"] = enriched_context.pop("date")
        enriched_context["assumed_note"] = "この日付は患者が今回述べたものではない。断言せず確認すること。"
    if parsed and parsed.get("time_inherited") and enriched_context.get("time"):
        enriched_context["assumed_time"] = enriched_context.pop("time")
    if db is not None and user_id:
        state = await get_user_state(db, user_id)
        # 登録情報から補った条件は患者が述べたことではない。
        # 予約条件を扱う場面にだけ事実として渡し、断言させず確認させる。
        # 直前にこの会話で確定した予約は「いま話している予約」。これを渡さないと、
        # 未来の予約が複数あるとき、関係のない別の予約を指して答えてしまう。
        if situation in _RECENT_BOOKING_SITUATIONS:
            recent = (state.get("context_data") or {}).get("recent_completed_booking")
            if recent and not enriched_context.get("recent_completed_booking"):
                enriched_context["recent_completed_booking"] = recent
        # いま何が埋まっていて何が空いているかを、毎回そのまま渡す。
        # これが無いと「時田先生指名で承知しました。ご希望の日時を教えてください」と、
        # すでに聞いた日時をもう一度尋ねるループになる（2026-09-04 実機）。
        booking_form = BookingForm.booking(state.get("draft") or {})
        enriched_context["booking_form"] = {
            "filled": {
                slot.key: booking_form.value(slot.key)
                for slot in booking_form.slots
                if booking_form.is_filled(slot.key)
            },
            "missing": [slot.key for slot in booking_form.missing()],
            "next_question": booking_form.next_question_labels(),
        }
        if situation in _ASSUMED_DEFAULT_SITUATIONS:
            draft = state.get("draft") or {}
            for key in ("assumed_menu", "assumed_practitioner", "assumed_duration", "first_visit"):
                if draft.get(key) and enriched_context.get(key) in (None, ""):
                    enriched_context[key] = draft[key]

    # 骨格を組み立てられる場面は、コードが決めた骨格をLLMに整えさせる。
    # 組み立てられない場面だけ、従来どおりLLMが全文を書く。
    plan = plan_for(situation, enriched_context)
    if plan is not None:
        reply = await compose_from_plan(plan)
    else:
        reply = await compose_reply(situation, enriched_context)

    # 関係性の挨拶は1日1回。プロンプトに「毎回の挨拶は不要」と書いてあっても
    # 毎回付いていた（2026-09-08 実機）ので、足された1文だけを決定的に削る。
    reply = await _apply_daily_greeting(reply)

    parser_summary = {
        key: parsed.get(key)
        for key in ("intent", "date", "time", "polarity", "confidence", "needs_human", "constraints")
        if parsed and key in parsed
    }
    logger.info(
        "LINE autopilot conversation: %s",
        json.dumps(
            {
                "patient_message": context.get("patient_message"),
                "parser": parser_summary,
                "situation": situation,
                "reply": reply,
            },
            ensure_ascii=False,
            default=str,
        ),
    )
    return reply


async def _reply_with_loop_guard(
    db: AsyncSession,
    user_id: str,
    reply_token: str | None,
    situation: str,
    context: dict,
    parsed: dict | None = None,
    quick_items: list[dict] | None = None,
) -> bool:
    """同じ場面が続いた回数を記録して返信する。

    注意: `autopilot_situation_streak` は記録しているだけで、**誰も読んでいない**。
    打ち切りの仕組みは無い。確認（はい/いいえ）の打ち切りは
    `_reask_confirmation` の `autopilot_confirm_unclear` が受け持つ。
    ここに2つ目のカウンタを足す前に、まずどちらかへ寄せること。
    """
    state = await get_user_state(db, user_id)
    draft = state.get("draft") or {}
    previous_situation = draft.get("autopilot_last_situation")
    streak = int(draft.get("autopilot_situation_streak") or 0) + 1 if previous_situation == situation else 1
    await merge_user_draft(
        db,
        user_id,
        {"autopilot_last_situation": situation, "autopilot_situation_streak": streak},
        state.get("request_id"),
    )
    if reply_token:
        message = await _compose_autopilot_reply(situation, context, parsed)
        if quick_items:
            await reply_text_with_quick_reply(reply_token, message, quick_items)
        else:
            await reply_to_line(reply_token, message)
    return False


# 変更で「どこを変えるか」のボタン（正解 F7・オーナー 2026-10-07）
_CHANGE_ITEMS = (
    ("datetime", "日時を変更したい"),
    ("duration", "施術時間を変更したい"),
    ("menu", "メニューの内容を変更したい"),
    ("practitioner", "施術者を変更したい"),
)
# メニューのボタン。保険診療／自費診療／相談したい（正解 C9〜C11・F7）
_MENU_KINDS = (("insurance", "保険診療"), ("self", "自費診療"), ("consult", "相談したい"))
_MENU_KIND_LABELS = dict(_MENU_KINDS)
# 「相談したい」で入った予約（メニューは当日スタッフと決める）の確認での書き方
_CONSULT_MENU_LABEL = "当日ご相談"
# 変更で、いま何を聞いているか（文字の返事をどう読むかに使う）
_CHANGE_ASKED_KEY = "autopilot_change_asked"
# 確認待ちの変更の中身。聞き直すとき・別の変更を始めるときは捨てる
_CHANGE_PENDING_KEYS = (
    "autopilot_change_start_time_iso",
    "autopilot_change_end_time_iso",
    "autopilot_change_practitioner_id",
    "autopilot_change_practitioner_name",
    "autopilot_change_picked",
    "autopilot_change_menu_id",
    "autopilot_change_menu_name",
    "autopilot_change_menu_kind",
    "autopilot_change_same",
    # 短縮の案内を兼ねた確認か（F13・CD35）。出し直すときに同じ形で出すために残す
    "autopilot_change_fit",
    "autopilot_change_announced_at",
    # 確認を出したときの、今の予約の開始・終了・担当（「はい」で動かす前に、まだそのままかを見る）
    "autopilot_change_original_start_iso",
    "autopilot_change_original_end_iso",
    "autopilot_change_original_practitioner_id",
    # 取れなかった変更先（F13・CD54）と、おわびのあとに聞いた日（CD53）。別の変更を始めたら捨てる
    "autopilot_change_wanted",
    "autopilot_change_asked_day",
    # 何分ずらすかを聞いている間の向き（F9）
    "autopilot_change_shift_asked",
    # 今日の変更先が取れなかったあとの短縮の確認中か（A98・A99 の P31）と、何日に変更するかを聞いた直後か（A99）
    "autopilot_change_today_refused",
    "autopilot_change_asks_day",
    # 何分ずらすかを聞く前に言われていた担当・施術時間と、ずらす起点（Q14）
    "autopilot_change_beside_shift",
)
_CHANGE_WANTED_KEY = "autopilot_change_wanted"
_CHANGE_ASKED_DAY_KEY = "autopilot_change_asked_day"
_CHANGE_TODAY_REFUSED_KEY = "autopilot_change_today_refused"
_CHANGE_ASKS_DAY_KEY = "autopilot_change_asks_day"
# 保険診療／自費診療で入れるメニュー。名前は設定で変えられる（決め打ちにしない）。既定は 2026-10-07 の本番の名前
_MENU_ROLE_SETTINGS = {
    "self": ("autopilot_menu_self_pay", "マッスルセラピー"),
    "insurance_short": ("autopilot_menu_insurance", "保険診療"),
    "insurance_long": ("autopilot_menu_insurance_long", "保険延長"),
}


def _postback_items(pairs: Iterable[tuple[str, str]]) -> list[dict]:
    """ボタン（押すと文ではなく決まった答えが届く）。押した文字は displayText で会話に残る。"""
    return [
        {
            "type": "action",
            "action": {"type": "postback", "label": label, "data": data, "displayText": label},
        }
        for data, label in pairs
    ]


def _change_item_quick_reply_items() -> list[dict]:
    return _postback_items((f"action=change_item&item={item}", label) for item, label in _CHANGE_ITEMS)


def _menu_kind_quick_reply_items(action: str) -> list[dict]:
    return _postback_items((f"action={action}&kind={kind}", label) for kind, label in _MENU_KINDS)


async def _configured_menu(db: AsyncSession, role: str) -> Menu | None:
    key, default = _MENU_ROLE_SETTINGS[role]
    name = (await _get_setting(db, key, default)).strip() or default
    return (
        await db.execute(select(Menu).where(Menu.is_active == True, Menu.name == name).limit(1))  # noqa: E712
    ).scalar_one_or_none()


async def _menu_side(db: AsyncSession, menu: Menu | None) -> str | None:
    """メニューが保険の側か自費の側か。保険診療・自費診療で入れるメニューと同じ色かで見る。"""
    if menu is None or menu.color_id is None:
        return None
    insurance = await _configured_menu(db, "insurance_short")
    if insurance is not None and insurance.color_id == menu.color_id:
        return "insurance"
    self_pay = await _configured_menu(db, "self")
    if self_pay is not None and self_pay.color_id == menu.color_id:
        return "self"
    return None


async def _menu_kind_word_matches(db: AsyncSession, hint: str, text: str) -> bool:
    """「自費で」「保険で」と言われ、AIが当てはめたメニューがその側（自費／保険）なら、言葉から来たとみなす。"""
    body = unicodedata.normalize("NFKC", text or "")
    words = [("自費", "self"), ("保険", "insurance")]
    sides = {side for word, side in words if word in body}
    if not sides:
        return False
    menu = (
        await db.execute(select(Menu).where(Menu.is_active == True, Menu.name == hint).limit(1))  # noqa: E712
    ).scalar_one_or_none()
    return menu is not None and await _menu_side(db, menu) in sides


async def _menu_for_kind_and_minutes(db: AsyncSession, kind: str, minutes: int) -> Menu | None:
    """自費診療＝マッスルセラピー。保険診療＝15分なら保険診療、それより長ければ保険延長（正解 C10）。"""
    if kind == "self":
        return await _configured_menu(db, "self")
    short = await _configured_menu(db, "insurance_short")
    if short is not None and minutes <= int(short.duration_minutes or 0):
        return short
    return await _configured_menu(db, "insurance_long") or short


async def _consult_color_id(db: AsyncSession) -> int | None:
    rows = (await db.execute(select(ReservationColor))).scalars().all()
    for color in rows:
        if (color.color_code or "").strip().lower() == CONSULT_COLOR_CODE:
            return color.id
    return None


async def _new_patient_color_id(db: AsyncSession) -> int | None:
    """初回の人の色。ホームページの新規予約と同じ「ホームページ」メニューの色（正解 C12）。"""
    menu = (
        await db.execute(
            select(Menu).where(Menu.name == HOMEPAGE_MENU_NAME, Menu.is_active == True).limit(1)  # noqa: E712
        )
    ).scalar_one_or_none()
    return menu.color_id if menu else None


async def _autopilot_color_id(db: AsyncSession, user_id: str, draft: dict, menu_id: int | None) -> int | None:
    """メニューが無い自動予約の色。メニューがあればメニューの色（create_reservation が決める）。

    初回の人＝「ホームページ予約／新規」の色（正解 C12）、相談したい＝相談の水色（正解 C11）。
    以前はメニュー無しの予約に色が付かず、予約ボードで見分けられなかった。
    """
    if menu_id:
        return None
    if draft.get("first_visit") or await _get_latest_reservation_for_line_user(db, user_id) is None:
        return await _new_patient_color_id(db)
    if draft.get("menu_kind") == "consult":
        return await _consult_color_id(db)
    return None


async def _resolve_change_minutes(
    db: AsyncSession,
    reservation: Reservation,
    minutes: int,
    menu: Menu | None = None,
) -> tuple[int, dict | None]:
    """変更で言われた施術時間を、予約に入れてよい分数にする。メニューを切り替えるならその中身も返す。

    - 保険診療（15分固定）で施術時間が変わったら保険延長に切り替える（オーナー 2026-10-07）
    - 固定のメニューより短くはしない（保険診療は15分のまま）
    - 時間を選べるメニュー・メニュー無しは、20分より短く言われたら「かしこまりました」とだけ返して20分（正解 X6'）

    menu は、この変更で頼まれているメニュー。無ければ、今の予約のメニューで決める。
    """
    if menu is None and reservation.menu_id:
        menu = await db.get(Menu, reservation.menu_id)
    menu_change: dict | None = None
    if menu is not None and not menu.is_duration_variable:
        fixed = int(menu.duration_minutes or 0)
        short = await _configured_menu(db, "insurance_short")
        if minutes > fixed and short is not None and short.id == menu.id:
            extension = await _configured_menu(db, "insurance_long")
            if extension is not None:
                menu_change = {"kind": "insurance", "menu": extension}
                menu = extension
        elif minutes < fixed:
            minutes = fixed
    if menu is None or menu.is_duration_variable:
        floor = await get_autopilot_min_duration(db)
        if minutes < floor:
            minutes = floor
            _say_before_reply("かしこまりました。")
    return minutes, menu_change


async def _pending_menu_change(db: AsyncSession, draft: dict) -> dict | None:
    """確認待ちの変更に入っているメニューの切り替え。"""
    kind = draft.get("autopilot_change_menu_kind")
    if not kind:
        return None
    menu_id = draft.get("autopilot_change_menu_id")
    return {"kind": kind, "menu": await db.get(Menu, int(menu_id)) if menu_id else None}


def _menu_change_draft(menu_change: dict | None) -> dict:
    if not menu_change:
        return {}
    menu = menu_change.get("menu")
    values = {"autopilot_change_menu_kind": menu_change["kind"]}
    if menu is not None:
        values.update({"autopilot_change_menu_id": menu.id, "autopilot_change_menu_name": menu.name})
    return values


async def _minutes_and_menu_for_change(
    db: AsyncSession, reservation: Reservation, said: change_draft.Said, minutes: int
) -> tuple[int, dict | None]:
    """変更で言われた施術時間を、頼まれているメニューに合わせて決める。保険の側は分数で保険診療か保険延長かが決まる（C10）。"""
    if said.menu_kind == "consult":
        minutes, _switched = await _resolve_change_minutes(db, reservation, minutes)
        return minutes, {"kind": "consult", "menu": None}
    menu = None
    if said.menu_kind == "insurance":
        menu = await _menu_for_kind_and_minutes(db, "insurance", minutes)
    elif said.menu_id:
        menu = await db.get(Menu, said.menu_id)
    minutes, switched = await _resolve_change_minutes(db, reservation, minutes, menu)
    if switched is None and menu is not None and menu.id != reservation.menu_id:
        switched = {"kind": said.menu_kind or "self", "menu": menu}
    return minutes, switched


def _said_with_menu(said: change_draft.Said, menu_change: dict | None) -> change_draft.Said:
    menu = (menu_change or {}).get("menu")
    return replace(
        said, menu_kind=(menu_change or {}).get("kind"), menu_id=menu.id if menu is not None else None
    )


async def _said_with_menu_wish(
    db: AsyncSession,
    reservation: Reservation,
    said: change_draft.Said,
    *,
    menu: Menu | None,
    kind: str | None,
    minutes: int,
) -> change_draft.Said | None:
    """言われたメニュー（menu）か側（kind＝保険・自費）を、頼まれた内容に足す。保険の側は minutes で決まる（C10）。

    施術時間の決まっているメニューが minutes と合わないときは None（勝手に施術時間を変えない・正誤表 P34 の A22）。
    """
    side = kind or await _menu_side(db, menu) or "self"
    if kind or side == "insurance":
        menu = await _menu_for_kind_and_minutes(db, side, minutes)
    if menu is None or not (menu.is_duration_variable or int(menu.duration_minutes or 0) == minutes):
        return None
    return _said_with_menu(said, None if menu.id == reservation.menu_id else {"kind": side, "menu": menu})


async def _change_said(db: AsyncSession, user_id: str, reservation: Reservation) -> change_draft.Said:
    """この予約の変更で、ここまでに頼まれている内容（services/change_draft.py）。"""
    return change_draft.from_draft((await get_user_state(db, user_id)).get("draft"), reservation.id)


async def _save_change_said(db: AsyncSession, user_id: str, said: change_draft.Said) -> None:
    await merge_user_draft(db, user_id, said.to_draft())


async def _change_contents(db: AsyncSession, said: change_draft.Said) -> dict[str, Any]:
    """頼まれている内容を、空きを探す関数（_complete_autopilot_reschedule・_offer_change_day）へ渡す形にする。"""
    menu_change = None
    if said.menu_kind:
        menu_change = {"kind": said.menu_kind, "menu": await db.get(Menu, said.menu_id) if said.menu_id else None}
    return {
        "preferred_practitioner_id": said.practitioner_id,
        "duration_minutes": said.effective_minutes,
        "menu_change": menu_change,
    }


async def _remember_change_contents(
    db: AsyncSession,
    *,
    user_id: str,
    reservation: Reservation,
    practitioner_id: int | None = None,
    minutes: int | None = None,
    menu_change: dict | None = None,
    fitted: bool = False,
) -> None:
    """この変更で頼まれた担当・施術時間・メニューを、下書きの1か所に残す（正解 原則1・D8・P34）。渡されなかったところは触らない。

    空きを探す・候補を出す・確認を出す入口で呼ぶ。入口ごとに書くと、どこかで書き忘れて元の予約の内容に戻る。
    fitted は、取れなかった日に収めるために短くした施術時間（F13）。別の日の話になったら使わない（CD49）。
    探し始めたので、日にちを聞いている間に覚えていた時刻（CD82）はここで使い終わる。
    """
    before = await _change_said(db, user_id, reservation)
    said = replace(before, time=None, closed_day=None)
    if practitioner_id:
        said = replace(said, practitioner_id=practitioner_id)
    if minutes and minutes != (said.effective_minutes or _reservation_minutes(reservation)):
        said = replace(said, fitted_minutes=minutes) if fitted else replace(said, minutes=minutes, fitted_minutes=None)
    if menu_change:
        said = _said_with_menu(said, menu_change)
    if said != before:
        await _save_change_said(db, user_id, said)


async def _take_in_change_wishes(
    db: AsyncSession,
    *,
    user_id: str,
    reservation: Reservation,
    draft: dict,
    text: str,
    parsed: dict | None,
    named: Practitioner | None,
    stated_minutes: int | None,
) -> tuple[change_draft.Said, set[str]]:
    """日時待ち・候補を出したあとの1通で言われた担当・メニュー・施術時間・時間帯を、ここまでに頼まれた内容へ足す（正解 原則1）。

    言い直されたところだけ差し替え、言われなかったところは残す。戻り値は、足したあとの内容と、この1通で言われた項目
    （practitioner・released＝指名の取り下げ〈CD57・Q18〉・minutes・menu）。
    """
    before = change_draft.from_draft(draft, reservation.id)
    said, told = await _with_change_wishes(
        db, before, reservation=reservation, draft=draft, text=text, parsed=parsed, named=named, stated_minutes=stated_minutes
    )
    if said != before:
        await _save_change_said(db, user_id, said)
    return said, told


async def _with_change_wishes(
    db: AsyncSession,
    said: change_draft.Said,
    *,
    reservation: Reservation,
    draft: dict,
    text: str,
    parsed: dict | None,
    named: Practitioner | None,
    stated_minutes: int | None,
) -> tuple[change_draft.Said, set[str]]:
    """said に、この1通で言われたところだけを足した内容と、言われた項目。下書きには書かない（書くのは _take_in_change_wishes）。"""
    told: set[str] = set()
    wanted = _wanted_from(draft)
    talked_day = (wanted or {}).get("date") or _offered_day(draft)
    new_day = str((parsed or {}).get("date") or "")[:10] if _mentions_explicit_date(text) else ""
    gives_when = bool(new_day) or bool((parsed or {}).get("time") and _mentions_clock_time(text))
    if new_day and new_day != talked_day:
        said = said.for_another_day()

    if named is not None:
        said, told = replace(said, practitioner_id=named.id), told | {"practitioner"}
    elif change_draft.asks_for_the_current_practitioner(text):
        # 今の担当を名指ししたのと同じ（F2・CD48）。ほかの担当の枠は並べない
        said, told = replace(said, practitioner_id=reservation.practitioner_id), told | {"released"}
    elif said.practitioner_id and await _anyone_will_do(db, text, parsed, reservation, said):
        said, told = replace(said, practitioner_id=None), told | {"released"}

    current_menu_id = said.menu_id or (None if said.menu_kind == "consult" else reservation.menu_id)
    wish = await _wishes_unlike_shown(
        db,
        text,
        parsed,
        {
            "duration_minutes": said.effective_minutes or _reservation_minutes(reservation),
            "practitioner_id": said.practitioner_id or reservation.practitioner_id,
            "menu_id": current_menu_id,
        },
    )
    if wish.get("menu") is not None or wish.get("menu_kind"):
        minutes = stated_minutes or said.effective_minutes or _reservation_minutes(reservation)
        with_menu = await _said_with_menu_wish(
            db, reservation, said, menu=wish.get("menu"), kind=wish.get("menu_kind"), minutes=minutes
        )
        if with_menu is not None:
            said, told = with_menu, told | {"menu"}

    if stated_minutes:
        minutes, menu_change = await _minutes_and_menu_for_change(db, reservation, said, stated_minutes)
        told |= {"minutes"}
        if wanted and not gives_when and minutes < int(wanted.get("minutes") or 0):
            said = replace(said, fitted_minutes=minutes)  # 取れなかった日に収めるための短縮（F13）
        else:
            said = _said_with_menu(replace(said, minutes=minutes, fitted_minutes=None), menu_change)
    if _mentions_clock_time(text) and (parsed or {}).get("time"):
        said = said.with_window(None)
    return said, told


async def _anyone_will_do(
    db: AsyncSession, text: str, parsed: dict | None, reservation: Reservation, said: change_draft.Said
) -> bool:
    """「どなたでも」「時田先生でなくても大丈夫です」か（正解 Q18・CD57・A71）。今の担当でない人を望む文は含まない。"""
    if said.practitioner_id in (None, reservation.practitioner_id) and change_draft.wants_someone_else(text):
        return False
    return await _nomination_released(db, text, parsed)


async def _say_practitioner_kept(db: AsyncSession, reservation: Reservation, text: str) -> str:
    """担当は今の予約のままであることの文（正解 Q18・CD57・A71）。

    「どなたでも」のあとは、ほかの担当の枠も並べることがある（CD57）ので、「今の担当で承る」とは言い切らない（D9）。
    """
    current = await db.get(Practitioner, reservation.practitioner_id) if reservation.practitioner_id else None
    if current is None:
        return "承知いたしました。担当は今のままで承ります。"
    if change_draft.asks_for_the_current_practitioner(text):
        return f"承知いたしました。担当は今のまま、{current.name}で承ります。"
    return f"承知いたしました。担当は今のまま、{current.name}を優先してご案内いたします。"


async def _reshow_change_question(
    db: AsyncSession, *, user_id: str, reply_token: str | None, reservation: Reservation, text: str
) -> bool:
    """担当を頼んでいない人の「どなたでも」：担当は今のままと伝え、今の質問・候補をボタンごと出し直す（正誤表 P25〜P31 の A71）。

    出し直す質問が残っていなければ、送らずに False（呼んだ側の聞き直しの前に、担当の一言だけが付く）。
    """
    lead = await _say_practitioner_kept(db, reservation, text)
    if not _question_being_asked(await get_user_state(db, user_id)):
        _say_before_reply(lead)
        return False
    await _tell_and_reshow_question(db, user_id=user_id, reply_token=reply_token, lead=lead)
    return True


async def _index_picked_by_time(
    db: AsyncSession,
    text: str,
    parsed: dict | None,
    offer: offered_slots.Offer,
    *,
    menu_id: int | None,
    current_practitioner_id: int | None = None,
) -> int | None:
    """「17時で」：出してある候補のうち、言われた時刻のものの番号。

    同じ文で、その候補と違う日付・担当・施術時間・メニューを言われていれば選ばない（None。その条件を足して探し直す・
    正誤表 P30 の A06・A14・A20、正解 D8）。以前は時刻だけで選び、「1/12の15時で」に 1/5 15:00 の確認を出していた。
    current_practitioner_id は変更のときの今の担当（「今の先生で17時に」で、別の担当の候補を選ばない）。
    """
    index = offered_slots.selected_index_by_time(text, offer)
    candidate = offer.at(index) if index is not None else None
    if candidate is None:
        return index
    if (
        current_practitioner_id is not None
        and candidate.get("practitioner_id") != current_practitioner_id
        and change_draft.asks_for_the_current_practitioner(text)
    ):
        return None
    wishes = await _wishes_unlike_shown(
        db,
        text,
        parsed,
        {
            "date": candidate.get("date"),
            "start": candidate.get("start"),
            "duration_minutes": _candidate_minutes(candidate) or offer.duration_minutes,
            "practitioner_id": candidate.get("practitioner_id"),
            "menu_id": menu_id,
        },
    )
    return None if wishes.keys() - {"time", "period"} else index


def _asked_window(reservation: Reservation, said: change_draft.Said) -> dict[str, int | None]:
    """頼まれている時間帯を、空きを探す関数（_offer_change_day）へ渡す形にする。「もっと遅く」は並べ始めも同じにそろえる（X9）。"""
    start, end = said.window or (None, None)
    current = reservation.start_time.astimezone(JST)
    current_min = current.hour * 60 + current.minute
    later = start == current_min + LINE_MINUTE_STEP and end is None
    minutes = said.effective_minutes or _reservation_minutes(reservation)
    return {
        "window_start_min": start,
        "window_end_min": end,
        "desired_min": current_min + minutes if later else None,
    }


def _offered_day(draft: dict | None) -> str | None:
    """いま出している候補の日（"2026-12-28"）。候補が無ければ None。"""
    offer = offered_slots.from_draft(draft)
    return str(offer.candidates[0]["date"])[:10] if offer else None


def _change_original_draft(reservation: Reservation) -> dict:
    return {
        "autopilot_change_original_start_iso": reservation.start_time.isoformat(),
        "autopilot_change_original_end_iso": reservation.end_time.isoformat(),
        "autopilot_change_original_practitioner_id": reservation.practitioner_id,
    }


async def _propose_change(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    start_dt: datetime,
    end_dt: datetime,
    practitioner: Practitioner,
    menu_change: dict | None = None,
    picked: dict | bool = False,
    announced_at: str | None = None,
    fit: bool = False,
    if_short: bool = False,
) -> None:
    """変更後の予約を確認する（はい／いいえ）。今の予約とまったく同じなら、同じだと伝える（正解 F8）。

    確認の文には、新しい日時に加えて、元の日時（今の予約）も書く（Claude Code が決めたこと CD55）。
    fit=True は、変更先が取れなかったあとの短縮の案内（正解 F13・D17）：開始時刻と施術時間（分）をはっきり案内し、
    日時と施術時間をまとめて変える確認にする（案内が1つのとき、案内の文が確認を兼ねる・CD35）。
    if_short=True は、短い枠しか空いていない日だと伝えて、おわびしたすぐあと（正解 D23）。

    announced_at は、その変更先を患者へ案内した時刻（候補から選んだときは候補を出した時刻）。
    「はい」で動かす直前に、今日の前倒しの変更が案内から15分以上あったかを数えるために残す（CD31・CD33）。
    """
    if await _refuse_beyond_horizon(
        db,
        user_id=user_id,
        reply_token=reply_token,
        day=start_dt.astimezone(JST).date(),
        reservation=reservation,
        said=_said_besides_day(
            wished_time=start_dt.astimezone(JST).strftime("%H:%M"),
            minutes=int((end_dt - start_dt).total_seconds() // 60),
            menu_change=menu_change,
        ),
    ):
        return
    same_time = (
        start_dt == reservation.start_time
        and end_dt == reservation.end_time
        and practitioner.id == reservation.practitioner_id
    )
    if menu_change is None:
        same_menu = True
    elif menu_change["kind"] == "consult":
        same_menu = reservation.menu_id is None and reservation.color_id == await _consult_color_id(db)
    else:
        new_menu = menu_change.get("menu")
        same_menu = new_menu is not None and new_menu.id == reservation.menu_id
    await set_user_mode(db, user_id, "autopilot_change_confirm")
    if same_time and same_menu:
        await merge_user_draft(
            db,
            user_id,
            {
                "autopilot_change_reservation_id": reservation.id,
                "autopilot_change_same": True,
                **_change_original_draft(reservation),
            },
            drop=_CHANGE_PENDING_KEYS,
        )
        await _reply_plan(reply_token, "change", await _same_change_plan(db, reservation))
        return

    # 今日が取れなかったあとの短縮の案内なら、そのこと（と、おわび済みか）を残す。続けて「今日は無理です」「やっぱり明日」と
    # 言われたときに、おわびを1回だけ言うため（正解 A98・A99・CD50・CD53）
    refused_today = None
    if fit and start_dt.astimezone(JST).date() == now_jst().date():
        before = _wanted_from((await get_user_state(db, user_id)).get("draft"))
        refused_today = "apologized" if if_short or (before or {}).get("apologized") else "refused"
    await _remember_change_contents(
        db,
        user_id=user_id,
        reservation=reservation,
        # 候補から選んだだけの担当は、名指しではない（続けての「どなたでも」で、選んだ枠を捨てない・P34 の A71）
        practitioner_id=practitioner.id if practitioner.id != reservation.practitioner_id and not picked else None,
        minutes=int((end_dt - start_dt).total_seconds() // 60),
        menu_change=menu_change,
        fitted=fit or bool(picked),
    )
    await merge_user_draft(
        db,
        user_id,
        {
            "autopilot_change_reservation_id": reservation.id,
            **({_CHANGE_TODAY_REFUSED_KEY: refused_today} if refused_today else {}),
            "autopilot_change_start_time_iso": start_dt.isoformat(),
            "autopilot_change_end_time_iso": end_dt.isoformat(),
            "autopilot_change_practitioner_id": practitioner.id,
            "autopilot_change_practitioner_name": practitioner.name,
            # 候補から選んだときだけ、どの提示の何番目かを残す（動かす直前に突き合わせる）。
            # 前に選んだ候補の記録が残っていると食い違い扱いになるので、選んでいなければ False
            "autopilot_change_picked": picked or False,
            "autopilot_change_announced_at": announced_at or now_jst().isoformat(),
            **({"autopilot_change_fit": True} if fit else {}),
            **_change_original_draft(reservation),
            **_menu_change_draft(menu_change),
        },
        drop=_CHANGE_PENDING_KEYS,
    )
    plan = await _change_confirmation_plan(
        db,
        reservation=reservation,
        start_dt=start_dt,
        end_dt=end_dt,
        practitioner_name=practitioner.name,
        menu_change=menu_change,
        fit=fit,
        if_short=if_short,
    )
    await _reply_plan(reply_token, "change", plan)


async def _reservation_menu_label(db: AsyncSession, reservation: Reservation | None) -> str | None:
    """今の予約のメニューの名前。予約の入り口（ホームページ・ホットペッパー）は、患者さんに見せるメニューではない（正解 C14）。"""
    menu = await db.get(Menu, reservation.menu_id) if reservation is not None and reservation.menu_id else None
    return None if menu is None or is_channel_menu_name(menu.name) else menu.name


async def _same_change_plan(db: AsyncSession, reservation: Reservation) -> ReplyPlan:
    """「今のご予約と同じ内容です。このままでよろしいですか？」の骨格（正解 F8）。最初の確認と出し直しで同じものを使う。"""
    detail, keep = _slot_detail(
        reservation.start_time,
        reservation.end_time,
        await _practitioner_name_of(db, reservation.practitioner_id),
        await _reservation_menu_label(db, reservation),
    )
    return ReplyPlan(
        facts=["今のご予約と同じ内容です。", detail],
        ask="このままでよろしいですか？",
        ask_about="このまま",
        yes_no=True,
        keep=["今のご予約と同じ内容です", *keep],
    )


async def _change_confirmation_plan(
    db: AsyncSession,
    *,
    reservation: Reservation | None,
    start_dt: datetime,
    end_dt: datetime,
    practitioner_name: str | None,
    menu_change: dict | None = None,
    fit: bool = False,
    if_short: bool = False,
) -> ReplyPlan:
    """変更の確認の骨格。最初の確認と出し直しで同じものを使う（出し直しで元の日時・担当・メニューが消えないように・D13・CD55）。

    メニューを変えないときも、今の予約のメニューを書く（Claude Code が決めたこと：新しい予約の確認と同じ形にそろえる）。
    短縮の案内（fit）は、案内の文の形が決まっている（F13・CD35）ので、メニューが変わるときだけ書く。
    if_short は、短い枠しか空いていない日だと伝えたすぐあと（正解 D23）。
    """
    menu_label = None
    if menu_change:
        menu_label = menu_change["menu"].name if menu_change.get("menu") else _CONSULT_MENU_LABEL
    original = await _original_slot_label(db, reservation) if reservation is not None else None
    if fit and original:
        return _change_fit_plan(
            original=original,
            start_dt=start_dt,
            end_dt=end_dt,
            practitioner_name=practitioner_name,
            menu_name=menu_label,
            if_short=if_short,
        )
    plan = _slot_confirmation_plan(
        start_dt=start_dt,
        end_dt=end_dt,
        practitioner_name=practitioner_name,
        menu_name=menu_label or await _reservation_menu_label(db, reservation),
        purpose="変更後のご予約",
    )
    # 元の日時を先に置く。整えた文から消えても止めない（要確認＝CD55）ので、keep には入れない
    if original and not (start_dt == reservation.start_time and end_dt == reservation.end_time):
        plan.facts.insert(0, f"現在のご予約は{original}です。")
    return plan


async def _original_slot_label(db: AsyncSession, reservation: Reservation) -> str:
    """「12/22(火) 14:00〜15:00」。変更の確認に書く、今の予約の日時（CD55）。"""
    detail, _keep = _slot_detail(reservation.start_time, reservation.end_time, None)
    return detail


def _change_fit_plan(
    *,
    original: str,
    start_dt: datetime,
    end_dt: datetime,
    practitioner_name: str | None,
    menu_name: str | None,
    if_short: bool = False,
) -> ReplyPlan:
    """変更先が取れなかったあとの短縮の案内が1つのときの確認（正解 F13・CD35・CD55）。

    「本日 12/17(木) 15:30〜でしたら時田先生で30分の施術が可能です。」＋「12/22(火) 14:00〜15:00 のご予約を、12/17(木)
    15:30〜16:00（30分）に変更してよろしいですか？」。日・開始・分数・担当はコードが決めた値で、AI は言い回しだけ。
    if_short は「短いお時間でもよろしければ、…」と聞き、ほかの日も選べると添える（正解 D23。今日の話では添えない・D18）。
    """
    start_jst = start_dt.astimezone(JST) if start_dt.tzinfo else start_dt
    end_jst = end_dt.astimezone(JST) if end_dt.tzinfo else end_dt
    minutes = int((end_jst - start_jst).total_seconds() // 60)
    label = _format_date_with_weekday_jp(start_jst.date())
    day = shorten_offer.day_phrase(start_jst.date(), now_jst().date(), label)
    begin = start_jst.strftime("%H:%M")
    finish = end_jst.strftime("%H:%M")
    new_detail = f"{label} {begin}〜{finish}（{minutes}分）"
    if menu_name:
        new_detail += f"・メニュー: {menu_name}"
    keep = [label, f"{begin}〜", f"{minutes}分"] + ([practitioner_name] if practitioner_name else [])
    sentence = shorten_offer.if_short_sentence if if_short else shorten_offer.fit_sentence
    facts = [sentence(day, begin, minutes, practitioner_name)]
    if if_short and start_jst.date() != now_jst().date():
        facts.append(shorten_offer.OTHER_DAY_SENTENCE)
        keep.append("ほかの日")
    return ReplyPlan(
        facts=facts,
        ask=f"{original}のご予約を、{new_detail}に変更してよろしいですか？",
        ask_about="変更",
        yes_no=True,
        keep=keep,
        strict_times=True,
    )


async def _complete_autopilot_reschedule(
    db: AsyncSession,
    *,
    reservation: Reservation,
    desired_date: str,
    desired_time: str,
    user_id: str,
    reply_token: str | None,
    patient_message: str = "",
    selected_candidate: dict | None = None,
    preferred_practitioner_id: int | None = None,
    duration_minutes: int | None = None,
    menu_change: dict | None = None,
) -> bool:
    """DBで確認した変更候補を提示し、患者の明示確認を待つ。

    言われた日時が今の担当（名指しがあればその人）で空いていれば、その枠で確認へ進む。
    空いていなければ、黙って別の担当にせず、近い枠を候補として選んでもらう（正解 F2）。
    空きは、動かそうとしている予約そのものを除いて調べる（正解 F1）。
    施術時間は、本人が言っていればその分数、言っていなければ今の予約の長さ（正解 F6）。
    以前はいつも今の予約の長さで計算し、「30分にしてほしい」が捨てられていた（2026-10-07 実機）。

    preferred_practitioner_id は、頼まれた担当だけを渡す（名指しが無ければ None）。渡されたら、今の担当の名指しでも、
    候補はその担当の枠だけにする（正解 D14・CD48：名指しした人がいるときは、別の担当の枠を黙って混ぜない）。
    """
    await _remember_change_contents(
        db,
        user_id=user_id,
        reservation=reservation,
        practitioner_id=preferred_practitioner_id,
        minutes=duration_minutes,
        menu_change=menu_change,
    )
    if await _refuse_beyond_horizon(
        db,
        user_id=user_id,
        reply_token=reply_token,
        day=_parse_iso_date((selected_candidate or {}).get("date") or desired_date),
        reservation=reservation,
        said=_said_besides_day(
            wished_time=desired_time,
            practitioner_id=preferred_practitioner_id,
            minutes=duration_minutes,
            menu_change=menu_change,
        ),
    ):
        return False
    try:
        if selected_candidate:
            target_date = date.fromisoformat(str(selected_candidate["date"]))
            start_time = time.fromisoformat(str(selected_candidate["start"]))
            end_time = time.fromisoformat(str(selected_candidate["end"]))
            practitioner = await db.get(Practitioner, int(selected_candidate["practitioner_id"]))
            start_dt = datetime.combine(target_date, start_time, tzinfo=JST)
            end_dt = datetime.combine(target_date, end_time, tzinfo=JST)
        else:
            target_date = date.fromisoformat(desired_date)
            target_time = time.fromisoformat(str(desired_time)[:5])
            duration = int(duration_minutes or _reservation_minutes(reservation))
            keep_practitioner_id = preferred_practitioner_id or reservation.practitioner_id
            practitioner, start_dt, end_dt, _, _ = await find_best_practitioner_for_line(
                db,
                target_date,
                target_time,
                duration,
                practitioner_id=keep_practitioner_id,
                exclude_reservation_id=reservation.id,
                # 今日の予約を15分以内へ前倒しする変更は動かさない。開始が同じ・後ろへ遅らせる変更には当てない（CD33）
                current_start=reservation.start_time.astimezone(JST),
            )
            if not practitioner:
                too_soon = _lead_note(target_date, target_time, current_start=reservation.start_time.astimezone(JST))
                own_booking = (
                    None
                    if too_soon
                    else await _own_booking_notice(
                        db, reservation.patient_id, start_dt, end_dt, moving_reservation_id=reservation.id
                    )
                )
                if own_booking:
                    return await _offer_change_beside_own_booking(
                        db,
                        user_id=user_id,
                        reply_token=reply_token,
                        reservation=reservation,
                        own_booking=own_booking,
                        target_date=target_date,
                        desired_time=target_time,
                        practitioner_id=keep_practitioner_id,
                        only_preferred=preferred_practitioner_id is not None,
                        duration_minutes=duration,
                        menu_change=menu_change,
                        patient_message=patient_message,
                    )
                return await _offer_change_alternatives(
                    db,
                    reservation=reservation,
                    target_date=target_date,
                    desired_time=target_time,
                    user_id=user_id,
                    reply_token=reply_token,
                    patient_message=patient_message,
                    preferred_practitioner_id=keep_practitioner_id,
                    duration_minutes=duration,
                    menu_change=menu_change,
                    # 担当を名指しされたときは、その担当の枠だけを候補にする（CD48）
                    only_preferred=preferred_practitioner_id is not None,
                )
        if not practitioner:
            raise HTTPException(status_code=409, detail="変更先に空き枠がありません")
    except (HTTPException, ValueError):
        await set_user_mode(db, user_id, "autopilot_change_datetime")
        if reply_token:
            await reply_to_line(
                reply_token,
                await _compose_autopilot_reply(
                    "slot_taken",
                    {"patient_message": patient_message},
                ),
            )
        return False

    await _propose_change(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        start_dt=start_dt,
        end_dt=end_dt,
        practitioner=practitioner,
        menu_change=menu_change,
    )
    return True


async def _offer_menu_change(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    kind: str,
) -> None:
    """メニューの変更（正解 F7・C10・C11）。予約の時間は変えず、色はメニューに合わせる。

    今のメニューが選んだ側（保険／自費）と同じなら、そのまま（今と同じ内容になる＝F8）。
    """
    if kind == "consult":
        menu_change = {"kind": "consult", "menu": None}
    else:
        current = await db.get(Menu, reservation.menu_id) if reservation.menu_id else None
        if current is not None and await _menu_side(db, current) == kind:
            menu_change = {"kind": kind, "menu": current}
        else:
            menu = await _menu_for_kind_and_minutes(db, kind, _reservation_minutes(reservation))
            if menu is None:
                # 設定のメニュー名が院のメニューに無い（名前が変わった等）。勝手に別のメニューにしない
                logger.warning("LINE autopilot: menu for kind=%s is not configured", kind)
                await _ask_change_item(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    reservation=reservation,
                    lead="恐れ入ります、メニューの変更はご来院時にスタッフが承ります。",
                )
                return
            menu_change = {"kind": kind, "menu": menu}
    practitioner = await db.get(Practitioner, reservation.practitioner_id)
    await _propose_change(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        start_dt=reservation.start_time.astimezone(JST),
        end_dt=reservation.end_time.astimezone(JST),
        practitioner=practitioner,
        menu_change=menu_change,
    )


async def _reconfirm_change_if_staff_edited(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    draft: dict,
    text: str,
) -> bool:
    """「はい」が届いたとき、確認を出したあとに院の側がその予約の日時・施術時間・担当を変えていたら、
    今の予約を伝えて確認し直す（正解 B1）。変わっていなければ False（そのまま動かす）。

    変えるのは患者さんに頼まれた所だけ。頼まれていない所は、院の側が変えたあとのままにする（F2・F6。
    Claude Code が決めたこと）。もう頼まれたとおりの中身になっている予約（途中で止まったやり直し）には聞き直さない。
    """
    shown_start = _parse_iso_datetime(draft.get("autopilot_change_original_start_iso"))
    if shown_start is None:
        return False
    # 終了・担当は、この作りにする前の下書きには無い。無ければ、開始だけで見る
    shown_end = _parse_iso_datetime(draft.get("autopilot_change_original_end_iso"))
    shown_practitioner = int(draft.get("autopilot_change_original_practitioner_id") or reservation.practitioner_id)
    current = (reservation.start_time, reservation.end_time, reservation.practitioner_id)
    start_dt = _parse_iso_datetime(draft.get("autopilot_change_start_time_iso"))
    end_dt = _parse_iso_datetime(draft.get("autopilot_change_end_time_iso"))
    practitioner_id = int(draft.get("autopilot_change_practitioner_id") or shown_practitioner)
    if current in (
        (shown_start, shown_end or reservation.end_time, shown_practitioner),
        (start_dt, end_dt, practitioner_id),
    ):
        return False

    detail = _reservation_stamp(reservation)
    if reservation.start_time == shown_start:
        now_with = await db.get(Practitioner, reservation.practitioner_id)
        detail, _keep = _slot_detail(reservation.start_time, reservation.end_time, now_with.name if now_with else None)
    _REPLY_ACK.set(f"{shown_start.astimezone(JST).strftime('%Y/%m/%d %H:%M')}のご予約は、{detail}に変わっております。")

    menu_change = await _pending_menu_change(db, draft)
    picked = draft.get("autopilot_change_picked") or False
    wanted = (start_dt or reservation.start_time, end_dt or reservation.end_time, practitioner_id)
    if start_dt is None or end_dt is None:
        wanted = current
    elif not isinstance(picked, dict):
        minutes = end_dt - start_dt
        if shown_end is not None and minutes == shown_end - shown_start:
            minutes = reservation.end_time - reservation.start_time
        start = start_dt if start_dt != shown_start else reservation.start_time
        wanted = (
            start,
            start + minutes,
            practitioner_id if practitioner_id != shown_practitioner else reservation.practitioner_id,
        )
    if wanted == current and menu_change:
        await _offer_menu_change(
            db, user_id=user_id, reply_token=reply_token, reservation=reservation, kind=menu_change["kind"]
        )
        return True
    if wanted not in (current, (start_dt, end_dt, practitioner_id)):
        # 確認で見せた枠と組み合わせが変わるので、空きから調べ直す（空いていなければ近い枠を選んでもらう・D15・F2）
        start = wanted[0].astimezone(JST)
        await _complete_autopilot_reschedule(
            db,
            reservation=reservation,
            desired_date=start.date().isoformat(),
            desired_time=start.strftime("%H:%M"),
            user_id=user_id,
            reply_token=reply_token,
            patient_message=text,
            preferred_practitioner_id=(
                wanted[2]
                if wanted[2] != reservation.practitioner_id
                else change_draft.from_draft(draft, reservation.id).practitioner_id
            ),
            duration_minutes=int((wanted[1] - wanted[0]).total_seconds() // 60),
            menu_change=menu_change,
        )
        return True
    await _propose_change(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        start_dt=wanted[0],
        end_dt=wanted[1],
        practitioner=await db.get(Practitioner, wanted[2]),
        menu_change=menu_change,
        picked=picked,
        announced_at=draft.get("autopilot_change_announced_at"),
    )
    return True


async def _ask_change_item(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    lead: str | None = None,
    lead_keep: tuple[str, ...] = (),
    wanted: dict | None = None,
) -> None:
    """どこを変えるかをボタンで聞く（正解 F7）。予約はそのまま。確認待ちの中身は捨てる。

    ホットペッパーで取った予約は、聞かずに案内する（正解 F14・CD61）。
    lead_keep は、lead のうち言い回しを整えても消してはいけない事実（何時が・誰が空いていないか・D14）。
    wanted は、取れなかった変更先。続けて「30分でもだめですか？」と言われたときの起点なので残す（正解 F13・CD54）。
    その話が終わったので、前に出した候補も捨てる。ボタンを押したら別の変更の話になり、起点も捨てる（F6・F7）。
    """
    if is_hotpepper_booking(reservation):
        await _guide_hotpepper_booking(db, user_id=user_id, reply_token=reply_token, reservations=[reservation])
        return
    await merge_user_draft(
        db,
        user_id,
        {
            "autopilot_change_reservation_id": reservation.id,
            _CHANGE_ASKED_KEY: "what",
            **({_CHANGE_WANTED_KEY: wanted} if wanted else {}),
        },
        drop=_CHANGE_PENDING_KEYS + ((offered_slots.DRAFT_KEY,) if wanted else ()),
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")
    practitioner = await db.get(Practitioner, reservation.practitioner_id) if reservation.practitioner_id else None
    menu = await db.get(Menu, reservation.menu_id) if reservation.menu_id else None
    detail, _keep = _slot_detail(
        reservation.start_time,
        reservation.end_time,
        practitioner.name if practitioner else None,
        menu.name if menu else None,
    )
    plan = ReplyPlan(
        facts=[*([lead] if lead else []), f"{detail}のご予約ですね。"],
        ask="どのようにご変更されますか？",
        ask_about="ご変更",
        keep=["どのようにご変更", *lead_keep],
    )
    autopilot_log.note("plan", form="change_item", plan=plan)
    if reply_token:
        await reply_text_with_quick_reply(reply_token, await _polished_from_plan(plan), _change_item_quick_reply_items())


def _previous_minutes_plan(minutes: int) -> ReplyPlan:
    return ReplyPlan(
        ask=f"前回と同じ施術時間（{minutes}分）でよろしいでしょうか？",
        ask_about="施術時間",
        yes_no=True,
        keep=["前回と同じ施術時間", f"{minutes}分"],
    )


def _change_duration_question_plan() -> ReplyPlan:
    return ReplyPlan(ask="施術時間は何分をご希望ですか？", ask_about="施術時間", keep=["何分"])


def _change_datetime_question_plan() -> ReplyPlan:
    return ReplyPlan(ask="ご希望の日時を教えてください。", ask_about="日時", keep=["日時"])


async def _offer_practitioner_choice(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
) -> None:
    """担当の変更。今の担当を除いた施術者をボタンで出す（オーナー 2026-10-07）。"""
    others = (
        await db.execute(
            select(Practitioner)
            .where(Practitioner.bookable(), Practitioner.id != reservation.practitioner_id)
            .order_by(Practitioner.display_order, Practitioner.id)
        )
    ).scalars().all()[:_MAX_CHOICE_BUTTONS]
    if not others:
        await _ask_change_item(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            lead="恐れ入ります、ほかにご案内できる担当者がおりません。",
        )
        return
    await merge_user_draft(db, user_id, {_CHANGE_ASKED_KEY: "practitioner"}, drop=_CHANGE_PENDING_KEYS)
    plan = ReplyPlan(ask="ご希望の担当者をお選びください。", ask_about="担当者", keep=["担当者"])
    autopilot_log.note("plan", form="change_practitioner", plan=plan)
    if reply_token:
        await reply_text_with_quick_reply(
            reply_token,
            await _polished_from_plan(plan),
            _postback_items((f"action=change_practitioner&id={other.id}", other.name) for other in others),
        )


# 「30分遅らせたい」「1時間早めたい」：施術時間ではなく、開始をずらす量（正解 F9・I4）。
# 量は「1時間30分」「1時間半」も1つの量として読む
_SHIFT_AMOUNT = r"(?:(\d{1,3})\s*時間\s*(?:(半)|(\d{1,2})\s*分)?|(\d{1,3})\s*分)"
_ABOUT = r"\s*(?:ほど|くらい|ぐらい|程度)?\s*(?:だけ)?\s*"
_SHIFT_REQUEST = re.compile(
    r"(?<!\d)" + _SHIFT_AMOUNT + _ABOUT
    + r"(遅らせ|遅らし|遅く(?!な|着)|後ろ|繰り下げ|早め(?!に(?:到着|着))|早く(?!到着|着)|前倒し|繰り上げ)"
)
_SHIFT_EARLIER = ("早め", "早く", "前倒し", "繰り上げ")
# ずらす動詞だけ（Claude Code が決めたこと）。「遅れます」（I4 の遅刻）、「夜遅くしか」、「早めで」「早めがいい」（F12）は含まない
_SHIFT_WORD = re.compile(
    r"遅らせ|遅らし|遅くし(?=[たてま])|繰り下げ|早め(?=[たてらるれ]|よう|ま[すしせ]|ちゃ)|早くした|前倒し|繰り上げ"
)
_REFUSED_AFTER_TOPIC = (
    r"(?:やめ|なし|結構|けっこう|いや|嫌|困|不要|苦手"
    r"|(?:無理|むり|難し|むずかし|厳し|だめ|ダメ|駄目)(?![^。！!\n]{0,4}(?:(?:です|でしょう)か|かな|かね|[?？])))"
)
# ずらす語の直後が否定（「遅らせなくて大丈夫」）・おわび（「遅らせてしまいすみません」）なら、ずらす希望ではない
# （Claude Code が決めたこと。「遅らせないと間に合わない」「遅らせてもらえないですか」は希望のまま）
_SHIFT_NOT_WISHED = re.compile(
    r"(?:に)?(?:し|ずらさ|ずらし|ずら)?(?:"
    r"たくな|たいわけ(?:で|じゃ)|ず(?!ら)"
    r"|な(?:く(?!ちゃ|ては|ても?(?:いけ|なら))|い(?!と|か|(?:です|でしょう)か))"
    r"|ません(?!か|でしょうか)"
    r"|[るす](?:必要|つもり)[^。！!？?\n]{0,4}(?:な[いく]|ありません)"
    r"|て(?:しま(?:い(?!た)|って(?!も|大丈夫|いい|よろしい))|すみません|ごめん|申し訳|(?:もらわ|いただか)な)"
    r"|ちゃ(?:い(?!た)|って(?!も|大丈夫|いい|よろしい))"
    r"|[るす](?:の|こと)?は[^。！!？?\n]{0,4}?" + _REFUSED_AFTER_TOPIC + r")"
)
# 「後ろに30分ずらして」「30分後にずらしたい」：向きの言葉が離れていても、開始をずらす量（正解 F9）。
# 向きの無い「30分ずらしたい」は、前か後ろかを決めつけず、施術時間にも読まない（Claude Code が決めたこと）
_SLIDE_SIDE = r"(?:(後ろ|うしろ|後|前)(?:に|へ)\s*)?"
_SLIDE_REQUEST = re.compile(
    _SLIDE_SIDE + r"(?<!\d)" + _SHIFT_AMOUNT + _ABOUT + r"(?:(?:時間|時刻|予約|開始|枠)を\s*)?" + _SLIDE_SIDE + r"(?=ずら)"
)
# 「14時の30分前にずらして」（言った時刻が起点）は、今の予約からのずらす量ではない。「前に30分ずらしてもらった」は済んだ話
_SLIDE_FROM_CLOCK = re.compile(r"(?:時|時半|[時:]\s*\d{1,2}\s*分?)\s*の\s*$")
_SLID_ALREADY = re.compile(r"ずらし(?:た(?![いく])|て(?:もらった|いただいた|頂いた|くださった)(?!ら|り|方|ほう))")
# 量が動詞のあとに来る言い方「遅らせたいんですけど…30分」。同じ意味の語順の違いなので F9 として同じ計算に流す
# （Claude Code が決めたこと）。動詞のあとの最初の数字が量のときだけ
# （「遅らせたいです。11時30分に」の 11時30分 は量ではない）。施術時間・到着までの分数は量ではない
_LEADING_AMOUNT = re.compile(_SHIFT_AMOUNT)
_NOT_SHIFT_BEFORE_AMOUNT = re.compile(r"施術|コース|メニュー|時間は|あと|着")
_NOT_SHIFT_AFTER_AMOUNT = re.compile(
    _ABOUT + r"(?:で|の)?\s*(?:コース|施術|メニュー|着|到着|向か|行き|伺|後|以内|前(?!倒)|遅れ)"
)
# 文をまたぐとき（「遅らせたいです。30分くらい」）は、残りが量だけの文に限る
_SENTENCE_END = re.compile(r"[。！!？?\n]")
_ONLY_AMOUNT_TAIL = re.compile(
    _ABOUT + r"(?:で|です|ですが|ですけど|に|お願い(?:いた)?し(?:ます|たい(?:です)?)|お願い|でき(?:ます|る)か|可能(?:です)?か?"
    r"|大丈夫(?:です|でしょう)か|いい(?:です|でしょう)か|よろしい(?:です|でしょう)か|[、。！!？?\s])*$"
)


def _minutes_of(hours: str | None, half: str | None, extra: str | None, minutes: str | None) -> int:
    if hours:
        return int(hours) * 60 + (30 if half else int(extra or 0))
    return int(minutes or 0)


def _shift_mentions(normalized: str) -> list[tuple[int, bool]]:
    """文の中の「ずらす量」（後ろへは正、前へは負）と、ずらす希望かどうか（否定・おわびなら False）。"""
    mentions: list[tuple[int, bool]] = []
    for match in _SHIFT_REQUEST.finditer(normalized):
        *amount, direction = match.groups()
        total = _minutes_of(*amount)
        wished = not _SHIFT_NOT_WISHED.match(normalized[match.end():])
        if total > 0:
            mentions.append((-total if direction.startswith(_SHIFT_EARLIER) else total, wished))
    for match in _SLIDE_REQUEST.finditer(normalized):
        side_before, *amount, side_after = match.groups()
        side = side_after or side_before
        total = _minutes_of(*amount)
        if side and total > 0 and not _SLIDE_FROM_CLOCK.search(normalized[: match.start()]):
            tail = normalized[match.end():]
            wished = not (_SHIFT_NOT_WISHED.match(tail) or _SLID_ALREADY.match(tail))
            mentions.append((-total if side == "前" else total, wished))
    if mentions:
        return mentions
    for match in _SHIFT_WORD.finditer(normalized):
        tail = normalized[match.end():]
        number = re.search(r"\d", tail)
        amount = _LEADING_AMOUNT.match(tail, number.start()) if number else None
        if amount is None or _SHIFT_NOT_WISHED.match(tail):
            continue
        between, rest = tail[: amount.start()], tail[amount.end():]
        if len(between) > 20 or _NOT_SHIFT_BEFORE_AMOUNT.search(between) or _NOT_SHIFT_AFTER_AMOUNT.match(rest):
            continue
        if _SENTENCE_END.search(between) and not _ONLY_AMOUNT_TAIL.match(rest):
            continue
        total = _minutes_of(*amount.groups())
        if total > 0:
            mentions.append((-total if match.group(0).startswith(_SHIFT_EARLIER) else total, True))
    return mentions


def _shift_request_minutes(text: str) -> int | None:
    """開始をずらす量（分）。後ろへは正、前へは負。ずらす話でなければ None。AIには任せない（正解 F9）。"""
    mentions = _shift_mentions(unicodedata.normalize("NFKC", text or ""))
    return next((total for total, wished in mentions if wished), None)


# 量と向きだけの文「1時間後で」「30分後に」「やっぱり30分前にしてください」。文の全体がこの形のときだけ
# （「1時間後に着きます」「30分後に電話します」は当たらない）。頭の「はい、」「いいえ、」「すみません、」は付いていてよい
_ONLY_LATER_OR_EARLIER = re.compile(
    r"^(?:(?:じゃあ|では|それなら|やっぱり|やはり|それの?|その|はい|うん|ええ|いいえ|いえ|いや|違います|ちがいます|(?i:ok)|了解|大丈夫"
    r"|承知|わかり|分かり|すみません|すいません|ごめんなさい|ありがとうございます)(?:しました|ました|です)?\s*[、,。.！!]*\s*)*" + _SHIFT_AMOUNT
    + r"\s*(?:ほど|くらい|ぐらい|程度)?\s*(後|あと|前)"
    r"\s*(?:で|に|が(?:いい|良い|よい)|へ)?\s*"
    r"(?:お願い(?:いた)?し(?:ます|たい(?:です)?)|お願い|して(?:ください|下さい|ほしい(?:です)?|欲しい(?:です)?)?|します"
    r"|変更(?:して(?:ください|下さい)?|したい(?:です)?|お願いします)?|(?:いい|良い|よい)(?:です)?|です|でき(?:ます|る)か)?"
    r"\s*[。.！!？?]*\s*$"
)


def _shift_from_shown(text: str) -> int | None:
    """確認に出している枠からずらす量（分）。確認の途中の「30分遅らせたい」と「1時間後で」を同じに読む（原則1・P34×A19）。

    「1時間後で」の起点は、見せている枠の開始（Claude Code が決めたこと）。同じ確認を出し直すだけだと、変わらないことも
    伝わらない。見せている枠が無い場面では使わない（「今から1時間後」のことがある）。
    """
    shift = _shift_request_minutes(text)
    if shift:
        return shift
    only = _ONLY_LATER_OR_EARLIER.match(unicodedata.normalize("NFKC", (text or "").strip()))
    if only is None:
        return None
    *amount, side = only.groups()
    return (-1 if side == "前" else 1) * _minutes_of(*amount) or None


def _names_shift_amount(text: str) -> bool:
    """文の中に「ずらす量」があるか（「30分遅らせなくて大丈夫」の否定も含む）。"""
    return bool(_shift_mentions(unicodedata.normalize("NFKC", text or "")))


def _slides_without_direction(text: str) -> bool:
    """「30分ずらしたい」：ずらす量はあるが、前か後ろかを言っていない文か。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    return not _shift_mentions(normalized) and any(
        not (m.group(1) or m.group(6))
        and not _SHIFT_NOT_WISHED.match(normalized[m.end():])
        and not _SLID_ALREADY.match(normalized[m.end():])
        for m in _SLIDE_REQUEST.finditer(normalized)
    )


def _without_refused_shift(text: str) -> str:
    """「30分遅らせなくて大丈夫です」「30分ずらしたいです」の 30分 を除いた文。

    ずらす話の量を、施術時間に読まないため（正解 F9「施術時間を30分にする、と読まない」）。
    """
    body = unicodedata.normalize("NFKC", text or "")
    spans = [
        (m.start(), m.start(5)) for m in _SHIFT_REQUEST.finditer(body) if _SHIFT_NOT_WISHED.match(body[m.end():])
    ]
    for start, end in sorted(spans, reverse=True):
        body = body[:start] + body[end:]
    without = _SLIDE_REQUEST.sub("", body)
    return without if spans or without != body else text or ""


def _shift_not_wished(normalized: str) -> bool:
    """ずらす語はあるが、否定・おわびだけの文か（「遅らせなくて大丈夫です」「遅らせてしまいすみません」）。"""
    found = [_SHIFT_NOT_WISHED.match(normalized[m.end():]) is not None for m in _SHIFT_WORD.finditer(normalized)]
    return bool(found) and all(found)


def _shift_word_without_amount(text: str) -> str | None:
    """ずらす動詞はあるが量が無い文（「遅らせたいです」）。向き（"later"／"earlier"）を返す。無ければ None。

    「もう少し早めたい」「もっと遅くしたい」は量を言う話ではなく、今の予約の日の今より早い（遅い）枠を探す話
    （正解 F12・A27）なので、ここでは返さない（Claude Code が決めたこと）。
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    if _shift_request_minutes(normalized) is not None or _relative_words_direction(normalized):
        return None
    for match in _SHIFT_WORD.finditer(normalized):
        if not _SHIFT_NOT_WISHED.match(normalized[match.end():]):
            return "earlier" if match.group(0).startswith(_SHIFT_EARLIER) else "later"
    return None


# 何分ずらすかを聞いたあとの、量だけの返事（「30分です」「1時間半でお願いいたします」）。
# 施術時間（F6）・到着までの分数（I4）・断り（「30分でもだめですか」F13）は、ずらす量ではない
_SHIFT_ASKED_KEY = "autopilot_change_shift_asked"
_TREATMENT_OR_ARRIVAL = re.compile(
    r"施術|コース|メニュー|時間は|半分|でも(?:だめ|ダメ|駄目|無理)|短|着|行き|行け|行く|伺|向か|遅れ|以内|[分間半]\s*後|あと"
)
_NOT_ONE_AMOUNT = re.compile(r"\d|無理|むり|難し|だめ|ダメ|駄目|いらな|なくて|じゃな|ではな|わから|分から")


def _bare_shift_amount(text: str) -> int | None:
    normalized = unicodedata.normalize("NFKC", (text or "").strip())
    amount = _LEADING_AMOUNT.search(normalized)
    if amount is None or _TREATMENT_OR_ARRIVAL.search(normalized):
        return None
    if _NOT_ONE_AMOUNT.search(normalized[: amount.start()] + " " + normalized[amount.end():]):
        return None
    total = _minutes_of(*amount.groups())
    return total if total > 0 else None


def _shift_amount_unclear(text: str) -> bool:
    """何分ずらすかを聞いた直後の返事に分数はあるが、1つに決まらない文（「15分か20分」「30分は無理です」）。

    施術時間に読み替えず、もう一度聞く（Claude Code が決めたこと）。日時を言った文・施術や到着の文は、ここでは受けない。
    """
    normalized = unicodedata.normalize("NFKC", (text or "").strip())
    return bool(
        _LEADING_AMOUNT.search(normalized)
        and _bare_shift_amount(normalized) is None
        and not _TREATMENT_OR_ARRIVAL.search(normalized)
        and not _mentions_clock_time(normalized)
        and not _mentions_explicit_date(normalized)
    )


# ── ずらす文に一緒に書かれた担当・施術時間（1通に内容が2つ以上なら、両方を入れた確認を1回だけ・正解 Q14）──
_SHIFT_BESIDE_KEY = "autopilot_change_beside_shift"
# 文の中の量（「1時間」「1時間半」「1時間30分」「40分」）。「13時30分」の30分は時刻の一部なので数えない
_AMOUNT_SAID = re.compile(r"(?<![\d:時])(?:(\d{1,2})時間(?:(半)|(\d{1,2})分)?|(\d{1,3})分)間?(?:ほど|くらい|ぐらい|程度)?")
# すぐ後ろにずらす動詞がある量は、ずらす量（動詞は _SHIFT_REQUEST と同じ）
_SHIFTED_BY_IT = re.compile(r"(?:だけ)?(?:遅らせ|遅く|後ろ|繰り下げ|早め(?!に(?:到着|着))|早く(?!到着|着)|前倒し|繰り上げ)")
# 施術時間として頼んでいる形（「施術は40分」「40分で」「40分コース」「40分にして」）。
# 「20分長引く」「20分前に着く」「30分で着きます」のような理由・到着の分数は、施術時間の希望ではない（F9）
_SAID_AS_TREATMENT_BEFORE = re.compile(r"施術(?:の?時間)?(?:は|を|も|だけ)?$")
_SAID_AS_TREATMENT_AFTER = re.compile(
    r"(?:コース|の?施術|の?メニュー|で(?!す|も|着|行|到|向|伺|来|き|い[きけ]|つ[きく])|に(?:し|でき|変|短|延)|お願い|希望)"
)


# 「上田先生で40分」のように、担当のすぐあとに分数だけで言い切る形も、施術時間の希望（「渋滞で20分」は遅れの理由なので含めない）
_AFTER_THE_PRACTITIONER = re.compile(r"(?:先生|さん)(?:で|に|、|,)?$")
_ENDS_THERE = re.compile(r"$|[。．、,！!？?]")


def _treatment_minutes_beside_shift(text: str, shift: int | None, current_minutes: int) -> int | None:
    """ずらす文に、ずらす量とは別に書かれた施術時間（分）。無ければ None（施術時間は変えない・正解 F9）。

    「30分遅らせて、施術は40分で」の 40。AI の読み取りは、ずらす量の30分を施術時間に入れてくることがあるので使わない。
    文の中の量を並べ、ずらす量に当たる1つを除いた残りのうち、施術時間として頼んでいる形のものだけを採る。
    """
    body = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))
    amounts = []
    for match in _AMOUNT_SAID.finditer(body):
        hours, half, rest, minutes = match.groups()
        total = int(hours) * 60 + (30 if half else int(rest or 0)) if hours else int(minutes)
        amounts.append((total, match))
    if shift:
        of_shift = [item for item in amounts if item[0] == abs(shift)]
        used = next((item for item in of_shift if _SHIFTED_BY_IT.match(body, item[1].end())), None)
        used = used or next(iter(of_shift), None)
        if used is None:
            return None  # どれがずらす量か分けられない（「1時間30分遅らせて」を30分と読んだとき など）。施術時間は動かさない
        amounts.remove(used)
    if "半分" in body and re.search(r"施術|時間", body):
        return max(current_minutes // 2, 1)
    said = [
        minutes
        for minutes, match in amounts
        if _MIN_STATED_DURATION <= minutes <= _MAX_STATED_DURATION
        and (
            _SAID_AS_TREATMENT_BEFORE.search(body[: match.start()])
            or _SAID_AS_TREATMENT_AFTER.match(body, match.end())
            or (_AFTER_THE_PRACTITIONER.search(body[: match.start()]) and _ENDS_THERE.match(body, match.end()))
        )
    ]
    return said[-1] if said else None


# ずらす文の中で、日付のすぐあとに続く「その日へ動かす」形（「1/8に変更して」「1/8で、」「1/8の同じ時間で」）。
# 「12/29の予約を」「12/29に予約している」「今日は残業なので」の日付は、動かす先ではない
_MOVED_TO_THAT_DAY = re.compile(
    r"(?:\([月火水木金土日]\)|日|曜日?)?(?:"
    r"(?:に|へ|で)(?:変更|変え|移|ずら|動か|振り替え|延期|(?:し|お願いし)(?:て(?!い|る|ま)|た)|[、。,！!]|\d|$)"
    r"|の同じ)"
)


def _day_moved_beside_shift(text: str, parsed: dict | None) -> date | None:
    """ずらす文に、動かす先として一緒に書かれた日（1通に内容が2つ以上・正解 Q14）。無ければ None（日はそのまま・E4）。

    日付が何日かは AI の読み取り、それが動かす先かどうかは、日付のすぐあとの言葉でプログラムが決める。
    """
    day = _parse_iso_date((parsed or {}).get("date"))
    if day is None:
        return None
    body = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))
    return day if any(_MOVED_TO_THAT_DAY.match(body, said.end()) for said in _EXPLICIT_DATE_PATTERN.finditer(body)) else None


async def _said_beside_shift(
    db: AsyncSession, *, text: str, parsed: dict | None, shift: int | None, current_minutes: int
) -> dict:
    """ずらす文に一緒に書かれた担当・施術時間。{"practitioner_id": …, "minutes": …}（言われたものだけ）。"""
    said: dict = {}
    if _may_name_practitioner(text, parsed):
        named = await _extract_requested_practitioner(db, text, parsed)
        if named is not None:
            said["practitioner_id"] = named.id
    minutes = _treatment_minutes_beside_shift(text, shift, current_minutes)
    if minutes:
        said["minutes"] = minutes
    return said


async def _propose_shifted_change(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    shift: int,
    text: str,
    parsed: dict | None,
    kept: dict | None = None,
) -> None:
    """開始を shift 分ずらした変更の確認を出す（正解 F9）。一緒に言われた日・担当・施術時間も入れる（Q14）。

    kept は、この1通より前に決まっている中身（"start"＝ずらす起点・"practitioner_id"・"minutes"・"menu"＝確認に
    出しているメニューの切り替え）。この1通で言われたものが先。どちらにも無ければ今の予約のまま。
    """
    kept = kept or {}
    origin = _parse_iso_datetime(kept.get("start")) or reservation.start_time
    now_minutes = _reservation_minutes(reservation)
    said = await _said_beside_shift(
        db, text=text, parsed=parsed, shift=shift, current_minutes=int(kept.get("minutes") or now_minutes)
    )
    minutes = int(said.get("minutes") or kept.get("minutes") or now_minutes)
    menu_change = await _pending_menu_change(db, kept.get("menu") or {})
    if menu_change and (menu_change["menu"] is None or menu_change["menu"].is_duration_variable):
        if said.get("minutes"):
            minutes = max(minutes, await get_autopilot_min_duration(db))
    elif minutes != now_minutes:
        minutes, by_minutes = await _resolve_change_minutes(db, reservation, minutes)
        menu_change = by_minutes or menu_change
    origin = origin.astimezone(JST)
    if other_day := _day_moved_beside_shift(text, parsed):
        origin = datetime.combine(other_day, origin.time(), tzinfo=JST)
    shifted = origin + timedelta(minutes=shift)
    await _complete_autopilot_reschedule(
        db,
        reservation=reservation,
        desired_date=shifted.date().isoformat(),
        desired_time=shifted.strftime("%H:%M"),
        user_id=user_id,
        reply_token=reply_token,
        patient_message=text,
        preferred_practitioner_id=said.get("practitioner_id") or kept.get("practitioner_id"),
        duration_minutes=minutes,
        menu_change=menu_change,
    )


async def _shift_change_being_confirmed(
    db: AsyncSession, *, user_id: str, reply_token: str | None, text: str, parsed: dict | None, draft: dict
) -> bool:
    """変更の確認を出している途中の「30分遅らせたい」（P34×A19）。扱ったら True。

    起点は、確認に出している変更先の開始（Claude Code が決めたこと。確認の途中の言い直しは、言われた項目だけを
    差し替えて確認を出し直す＝Q12・Q23 と、下書きに開始があればそれをずらす＝Q20・Q41 にそろえる）。施術時間・担当・
    メニューも、言われなければ確認に出している値のまま。「今の予約を30分遅らせて」と今の予約を指したときは、今の予約が起点。
    量が無ければ、何分かを聞く。
    """
    shift = _shift_from_shown(text)
    direction = None
    if not shift and not (parsed or {}).get("date") and not (parsed or {}).get("time"):
        direction = _shift_word_without_amount(text)
    reservation_id = draft.get("autopilot_change_reservation_id")
    if not (shift or direction) or not reservation_id:
        return False
    reservation = await db.get(Reservation, int(reservation_id))
    if reservation is None or reservation.status in _GONE_STATUSES:
        return False  # 予約が無くなっていることは、確認の処理が伝える
    start = _parse_iso_datetime(draft.get("autopilot_change_start_time_iso"))
    end = _parse_iso_datetime(draft.get("autopilot_change_end_time_iso"))
    kept: dict = {}
    if start and end and not _POINTS_AT_EXISTING_RESERVATION.search(unicodedata.normalize("NFKC", text or "")):
        shown_id = draft.get("autopilot_change_practitioner_id")
        named = change_draft.from_draft(draft, reservation.id).practitioner_id == shown_id
        kept = {
            "start": start.isoformat(),
            # 名指しされていない今の担当は渡さない（渡すと、その担当の枠だけを探すことになる）
            "practitioner_id": shown_id if named or shown_id != reservation.practitioner_id else None,
            "minutes": int((end - start).total_seconds() // 60),
            "menu": {key: draft.get(key) for key in ("autopilot_change_menu_kind", "autopilot_change_menu_id")},
        }
    if not shift:
        said = await _said_beside_shift(
            db, text=text, parsed=parsed, shift=None,
            current_minutes=kept.get("minutes") or _reservation_minutes(reservation),
        )
        await _ask_shift_minutes(
            db, user_id=user_id, reply_token=reply_token, direction=direction, kept={**kept, **said}
        )
        return True
    await _propose_shifted_change(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        shift=shift,
        text=text,
        parsed=parsed,
        kept=kept,
    )
    return True


def _shift_minutes_question_plan() -> ReplyPlan:
    """ずらす語はあるが量が無いとき、何分ずらすかを聞く。骨格はコードで作る（Claude Code が決めたこと）。"""
    return ReplyPlan(ask="何分ほどずらしますか？", ask_about="ずらす分数", keep=["何分"])


async def _ask_shift_minutes(
    db: AsyncSession, *, user_id: str, reply_token: str | None, direction: str, kept: dict | None = None
) -> None:
    """何分ずらすかを聞く。kept は、もう言われている担当・施術時間と起点（次の「30分です」で一緒に使う・Q14）。"""
    await merge_user_draft(
        db, user_id, {_SHIFT_ASKED_KEY: direction, _SHIFT_BESIDE_KEY: kept or {}}, drop=_CHANGE_PENDING_KEYS
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")
    plan = _shift_minutes_question_plan()
    autopilot_log.note("plan", form="shift_minutes", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


# 新しい予約の途中の「半分に」「倍に」（正解 A17・Q41）。ほかの分数や日時・時刻を言っていない文だけ
_RATIO_HALF = re.compile(r"半分")
_RATIO_DOUBLE = re.compile(r"倍")
# すでにある予約を指す言葉があれば、新しい予約の言い直しとは読まない（Q41）。「今の予約はそのままで」「今の予約とは別に」は
# それを動かす話ではないので、指しているとは読まない
_POINTS_AT_EXISTING_RESERVATION = re.compile(
    _EXISTING_RESERVATION_WORDS + r"(?!(?:(?:ご)?予約)?(?:とは別|(?:の方|のほう)?(?:は|を|も)?(?:そのまま|残|動かさ)))"
)


def _ratio_request(text: str) -> str | None:
    """「半分に」→ "half"、「倍に」→ "double"。それ以外は None。AIには任せない（正解 A17）。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    if _extract_duration_minutes(normalized) or _mentions_clock_time(normalized) or _mentions_explicit_date(normalized):
        return None
    if _RATIO_HALF.search(normalized):
        return "half"
    if _RATIO_DOUBLE.search(normalized):
        return "double"
    return None


def new_booking_relative_restatement(
    text: str, draft: dict, *, fixed_minutes: int | None = None
) -> tuple[str, dict] | None:
    """新しい予約の下書きに元の時刻・分数があるときの「30分遅らせたい」「半分に」（正解 A17・A19・オーナー 2026-12-19 Q41）。

    ずらした時刻・半分（倍）にした分数はここでコードが計算し、新しい予約の言い直し（「15:30で」「30分で」）として返す。
    返すのは（言い直しの文, 読み取りに足す値）。下書きに元が無ければ None（すでにある予約の話のまま・今までどおり）。
    施術時間が決まっているメニュー（保険診療15分）は、分数を変えない。
    """
    shift = _shift_from_shown(text)
    if shift:
        origin = _parse_hhmm(draft.get("time"))
        if origin is None:
            return None
        moved = origin.hour * 60 + origin.minute + shift
        if not 0 <= moved < 24 * 60:
            return None
        stamp = f"{moved // 60:02d}:{moved % 60:02d}"
        return f"{stamp}で", {"time": stamp, "date": draft.get("date")}
    ratio = _ratio_request(text)
    if ratio:
        try:
            current = int(draft.get("duration_minutes") or 0)
        except (TypeError, ValueError):
            return None
        if current <= 0:
            return None
        if fixed_minutes:
            minutes = fixed_minutes
        elif ratio == "half":
            minutes = max(current // 2, _MIN_STATED_DURATION)
        else:
            minutes = current * 2
        return f"{minutes}分で", {"duration_minutes": minutes}
    return None


async def _practitioner_label(db: AsyncSession, practitioner_id: int | None) -> str:
    """「上田の」のように、空いていない担当を名指しする（正解 F12）。分からなければ空。"""
    practitioner = await db.get(Practitioner, practitioner_id) if practitioner_id else None
    return f"{practitioner.name}の" if practitioner else ""


def _lead_note(target_date: date, target_time: time, *, current_start: datetime | None = None) -> str | None:
    """言われた時刻が、今日の受け取った時刻の15分後より前（過ぎた時刻を含む）のときの断りの一言（正解 A11・CD23）。

    空いていないのではなく、受けられない時刻なので、「空きがございません」とは書かない（D9・CD25）。
    近すぎなければ None。current_start は変更で動かそうとしている予約の開始（同じ時刻・遅らせる時刻には当てない）。
    最早の時刻はコードが決める事実で、AI は言い回しだけを整える。
    """
    now = now_jst()
    start = datetime.combine(target_date, target_time, tzinfo=JST)
    blocked = (
        is_blocked_for_change(start, current_start, now)
        if current_start is not None
        else is_too_soon(start, now)
    )
    if not blocked:
        return None
    stamp = f"{_format_date_with_weekday_jp(target_date)} {target_time.strftime('%H:%M')}"
    head = (
        f"{stamp}〜はすでに過ぎているお時間のため承れません。"
        if start <= now
        else f"{stamp}〜は直前のため承れません。"
    )
    earliest = format_earliest_start(now)
    tail = f"本日は{earliest}以降のお時間でご案内しております。" if earliest else ""
    return head + tail


# 新しい予約の途中で、今のご予約を動かす道の案内。「変更」という言葉があれば今のご予約の変更に進む（Q20・Q41）
_OWN_BOOKING_CHANGE_GUIDE = "今のご予約の変更をご希望でしたら、「予約を変更したい」とお送りください。"


async def _own_booking_notice(
    db: AsyncSession,
    patient_id: int | None,
    start_dt: datetime,
    end_dt: datetime,
    *,
    moving_reservation_id: int | None = None,
) -> dict | None:
    """start〜end が患者さん自身の別のご予約と重なるときの一文と、消えてはいけない語。重ならなければ None。

    Claude Code が決めたこと（CD58・2026-12-23。根拠は D9・D14・CD25・CD29・Q14・Q20）：自分の予約が塞いでいる時間を
    「空きがございません」「埋まりました」と言わない。そのご予約の日時・担当を伝え、重ならない近い候補か、別の時間か、
    ご予約の変更かを選べるようにする。変更の途中（moving_reservation_id）は、もう変更の話なので変更の道は添えない。
    ホットペッパーで取った予約は、このチャットでは変更できないので、やはり添えない（正解 F14・CD61）。
    返す辞書は、候補を出す骨格（reply_plan._offer_plan）の context にそのまま足せる。
    """
    own = await find_own_bookings_in_the_way(
        db, start_dt, end_dt, patient_id=patient_id, moving_reservation_id=moving_reservation_id
    )
    if not own:
        return None
    name = await _name_of_practitioner(db, own[0].practitioner_id)
    detail, (day, begin, *_rest) = _slot_detail(own[0].start_time, own[0].end_time, name)
    note = f"{detail}にご自身のご予約がございますので、お時間が重なります。"
    keep = [day, begin, "ご自身のご予約", *([name] if name else [])]
    if moving_reservation_id is None and not is_hotpepper_booking(own[0]):
        note += _OWN_BOOKING_CHANGE_GUIDE
        keep.append("予約を変更したい")
    return {"own_booking_note": note, "own_booking_keep": keep}


# 「はい」のとき、案内した開始が過ぎていた・近すぎた（正解 A11・Claude Code が決めたこと CD29）。
# 「埋まりました」とは言わない（事実と違う）。
_LEAD_PASSED_NOTE = "お時間が近くなりましたので、改めてご案内します。"


# 今日のやり取りの下書きの印（正解 D18・D19・CD49・CD50）
# autopilot_today_declined：今日の「取れない形」を案内した（言われた時刻・施術時間は取れなかった）。日が変わったら外す。
#   値は True か "apologized"（その案内でもうおわびした・D23）。続く「やっぱり明日」で、おわびを重ねない（CD50）
# autopilot_original_duration：最初に言われた（いつもの）施術時間。短縮を案内したあとで別の日になったら、ここへ戻す
_TODAY_DECLINED_KEY = "autopilot_today_declined"
_ORIGINAL_MINUTES_KEY = "autopilot_original_duration"
# 案内した短い空き枠の控え（日・担当・そのとき言われていた施術時間）。断られて元の施術時間を言い直されたとき、
# 同じ枠をもう一度すすめないため（正解 CD24・CD46）
_SHORT_OPENINGS_KEY = "autopilot_short_openings_shown"
# いちばん長い空き枠を選ぶときに見比べる枠の数（1日の1人の空きの数より十分多い）
_MAX_OPENINGS_TO_COMPARE = 50
# 今日このあとすぐ（D16）の案内を出している印。あとから担当を名指しされたとき、D16 の案内だったときだけ D16 の形で取り直す
_SHORTER_FIT_KEY = "autopilot_shorter_fit_today"
# 「今日このあと」と言われて、プログラムが入れた最早の開始（本人の言った時刻ではない）。別の日になったら時刻ごと捨てる（D19）
_EARLIEST_TIME_KEY = "autopilot_earliest_time_today"
# 今日の条件として持ち、日が変わったら捨てるもの（CD49）。担当・メニュー・最初の施術時間は残す
_TODAY_CONDITION_KEYS = (
    "time",
    "autopilot_offer",
    "autopilot_offered_slots",
    "autopilot_offer_duration",
    "autopilot_filters",
    "autopilot_picked_slot",
    "autopilot_negotiation_failures",
    "autopilot_right_away",
    _EARLIEST_TIME_KEY,
    _TODAY_DECLINED_KEY,
    _SHORTER_FIT_KEY,
    _ORIGINAL_MINUTES_KEY,
    "vague_time_period",
)


def _today_declined_mark(draft: dict, *, apologized: bool = False) -> bool | str:
    """今日の「取れない形」を案内した印。もうおわびしていれば、そのことを残す（CD50）。"""
    return "apologized" if apologized or draft.get(_TODAY_DECLINED_KEY) == "apologized" else True


async def _reset_today_conditions(
    db: AsyncSession, user_id: str, request_id: str | None, *, new_date: date | None
) -> dict:
    """今日の条件（時刻・候補・短縮・旗）を捨て、施術時間は最初に言われた分数へ戻す（正解 D19・CD49）。

    担当・メニューは残す。new_date があればその日に、無ければ日も空にする。
    """
    state = await get_user_state(db, user_id)
    draft = state.get("draft") or {}
    original = draft.get(_ORIGINAL_MINUTES_KEY) or draft.get("duration_minutes")
    update: dict = {"duration_minutes": int(original)} if original else {}
    drop = _TODAY_CONDITION_KEYS + (() if new_date else ("date",))
    if new_date:
        update["date"] = new_date.isoformat()
    return await merge_user_draft(db, user_id, update, request_id, drop=drop)


async def _in_a_hurry_today(db: AsyncSession) -> tuple[list[str], list[str]]:
    """今日の枠が1つも無いときに添える「お急ぎなら電話か窓口へ」の一文と、言い換えても残す言葉（正解 B11）。

    医院が開いている時間だけ。閉まったあとは電話がつながらないので言わない。
    """
    now = now_jst()
    opens, closes = (await get_business_hours_for_date(db, now.date())).to_minutes()
    if not opens <= now.hour * 60 + now.minute < closes:
        return [], []
    note = f"お急ぎのときは、お電話（{clinic_faq.CLINIC_PHONE}）か窓口で、お気軽にご相談ください。"
    return [note], [clinic_faq.CLINIC_PHONE, "窓口"]


async def _reply_no_slot_today(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    lead_passed: bool = False,
    apology_note: str | None = None,
) -> None:
    """今日のうちに案内できる枠が1つも無い（閉院が近い・今日はずっと埋まっている）。

    「満席」「いっぱい」「埋まっている」とは言わず、日付つきの候補も出さない。患者さんが日を言うまで
    明日以降は案内しない（Claude Code が決めたこと CD25・CD46）。聞くのは「何日になさいますか？」だけ。
    おわびはこの返事で1回（CD46）。施術時間は最初に言われた分数へ戻す（短縮の分数を持ち越さない・CD49）。
    """
    minutes = await _minutes_without_opening(db, user_id, target_date=now_jst().date())
    await _reset_today_conditions(db, user_id, request_id, new_date=None)
    await set_user_mode(db, user_id, "waiting_datetime", request_id)
    length = f"{minutes}分で" if minutes else ""
    facts = [f"本日は{length}ご案内できる枠がございません。申し訳ございません。"]
    if lead_passed:
        facts.insert(0, _LEAD_PASSED_NOTE)
    if apology_note:
        facts.insert(0, apology_note)
    hurry, hurry_keep = await _in_a_hurry_today(db)
    keep = ["本日", *([length] if length else []), *hurry_keep]
    plan = ReplyPlan(facts=[*facts, *hurry], ask="何日になさいますか？", ask_about="何日", keep=keep)
    autopilot_log.note("plan", form="no_slot_today", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


def _right_away_fit_note(options, min_duration: int) -> str | None:
    """このあとすぐ（D16）の案内で、収まる最長の施術時間と、より短い施術時間でも可能なことを言う一文。

    短縮の案内（言われた施術時間より短い）が無ければ None。開始・分数・担当は、案内の中身（空きから決めた値）。
    options は slot_scorer の TodayOption か FitOption（to_candidate を持つもの）。
    """
    shortened = [option for option in options if option.shortened]
    if not shortened:
        return None
    top = shortened[0].to_candidate()
    day = date.fromisoformat(str(top["date"]))
    label = _format_date_with_weekday_jp(day)
    sentence = shorten_offer.fit_sentence(
        shorten_offer.day_phrase(day, now_jst().date(), label),
        str(top["start"]),
        int(top["duration_minutes"]),
        top.get("practitioner_name"),
    )
    hint = shorten_offer.shorter_sentence(int(top["duration_minutes"]), min_duration)
    return sentence + (hint or "")


def _practitioner_is_named(draft: dict | None) -> bool:
    """本人が担当を言った（指名）か。「いつもの」の確認で確かめただけの担当は、指名ではない（CD48・A4・D8）。"""
    draft = draft or {}
    if draft.get("practitioner_named"):
        return True
    return (
        bool(draft.get("practitioner_id"))
        and draft.get("assumed_practitioner") is False
        and not draft.get("usual_confirmed")
    )


def _named_today(draft: dict | None, target_date: date) -> bool:
    """今日の話で、本人が担当を指名している（言われた）か。そのとき候補は指名の担当だけ（別の担当で埋めない・正解 D8・A4・CD48）。
    今日以外・指名なし（いつもの・初回）は、今までどおり別の担当も並べる（CD32）。"""
    return (
        bool((draft or {}).get("practitioner_id"))
        and _practitioner_is_named(draft)
        and target_date == now_jst().date()
    )


def _named_practitioner(draft: dict | None) -> bool:
    """本人が担当を指名している（言われた）か。日は問わない。そのとき候補は指名の担当だけ（別の担当で埋めない・正解 A4・D8・CD48）。

    Claude Code が決めたこと（fix_r4）：今日の話（_named_today）だけでなく、今日以外の日にも当てはめる。
    指名なし・いつもの担当・初回は、今までどおり別の担当も並べる（CD32）。"""
    return bool((draft or {}).get("practitioner_id")) and _practitioner_is_named(draft)


async def _nomination_released(db: AsyncSession, text: str, parsed: dict | None) -> bool:
    """この1通が、指名を取り下げる言い方か（「誰でもいいので17時5分で」「時田先生でなくても大丈夫です」・正解 CD32・CD48）。"""
    if not (_NAMES_PRACTITIONER_HINT.search(text or "") or confirmation.releases_nomination(text, [])):
        return False
    return confirmation.releases_nomination(text, await _practitioner_names(db))


async def _release_nomination(db: AsyncSession, user_id: str, patient: Patient | None) -> dict:
    """指名を外して「指名なし」に戻す。担当は、指名する前と同じ（いつもの担当・初回の院長・無ければ空）に戻す。

    「いつもの」の確認済み・メニュー・施術時間・日時には触れない。"""
    defaults = await _resolve_booking_defaults(db, user_id=user_id, patient=patient)
    update = {
        key: defaults[key]
        for key in ("practitioner_id", "practitioner_name", "assumed_practitioner")
        if defaults.get(key)
    }
    return await merge_user_draft(
        db,
        user_id,
        update,
        drop=("practitioner_id", "practitioner_name", "practitioner_named", "assumed_practitioner"),
    )


async def _reply_named_has_no_slot(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    draft: dict,
    target_date: date,
    conditioned: bool = False,
) -> None:
    """指名の担当に、その日（今日以外）の枠が無い。別の担当の枠は並べず、その事実を伝えて、ほかの日時か担当の変更を聞く。

    Claude Code が決めたこと（fix_r4）：A4・D8（指名したらそちら）を今日以外にも当てはめる。担当を変えるかは本人が決める（F2 の逆）。
    事実（日付・担当の名前）はコードが決め、AI は言い回しだけ。"""
    await merge_user_draft(db, user_id, {"date": target_date.isoformat()}, request_id)
    await set_user_mode(db, user_id, "waiting_datetime", request_id)
    label = _format_date_with_weekday_jp(target_date)
    name = str(draft.get("practitioner_name") or "ご希望の担当")
    minutes = await _minutes_without_opening(
        db, user_id, target_date=target_date, practitioner_id=draft.get("practitioner_id")
    )
    opening = f"{minutes}分の空き" if minutes else "空き"
    plan = ReplyPlan(
        # 時間帯などの条件を言われたときは、その日の空きが全く無いとは言わない（事実と違うため）
        facts=[
            f"{label}は、ご希望の条件では{name}の{opening}がございません。申し訳ございません。"
            if conditioned
            else f"{label}は{name}の{opening}がございません。申し訳ございません。"
        ],
        ask="ほかの日時、または担当の変更をご希望でしたら、お知らせください。",
        ask_about="ほかの日時",
        keep=[label, name, *([opening] if minutes else [])],
    )
    autopilot_log.note("plan", form="named_no_slot", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _offer_today_options(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    draft: dict,
    menu: Menu | None,
    duration: int,
    preferred_practitioner_id: int | None,
    named: bool,
    first_visit: bool,
    target_date: date,
    target_time: time,
    text: str,
    parsed_intent: dict | None,
    request_id: str | None,
    first_visit_note: str | None = None,
    apology_note: str | None = None,
    lead_passed: bool = False,
    right_away: bool = False,
) -> None:
    """今日の、言われた時刻・施術時間が取れないとき、今日のうちに取れる形を聞き返す（正解 D18・CD47）。

    right_away：「このあとすぐ」と言われた（D16）。短縮の案内には、収まる最長の施術時間と、それより短い施術時間
    （30分・20分）でも可能なことを骨格の文に入れる。言われた時刻は患者さんが言ったものではないので、
    「◯◯〜は空きがございません」とは書かない。

    同じ担当の短縮・別の担当の同じ分数・同じ担当の今日の後ろの枠を、プログラムが空きから集める。どれも打ち消さず
    （「上田は取れません」とは書かない）、患者さんが別の日を言うまで明日以降は案内しない。1つしか無くてもボタンにし、
    選んだあとに確認（D13）を別に出す。1つも無ければ、おわびして何日かを聞く（CD46）。
    開始時刻・分数・担当はコードが骨格に入れ、AI は言い回しだけを整える。
    """
    floor = await get_autopilot_min_duration(db)
    min_duration = duration if first_visit else (effective_menu_min_duration(menu, floor) if menu else floor)
    allow_shorten = (menu is None or menu.is_duration_variable) and not first_visit and min_duration < duration
    options = await build_today_options(
        db,
        target_date,
        target_time.hour * 60 + target_time.minute,
        duration=duration,
        min_minutes=min_duration,
        preferred_practitioner_id=preferred_practitioner_id,
        named=named,
        allow_shorten=allow_shorten,
        avoid_patient_id=patient.id,
    )
    start_dt = datetime.combine(target_date, target_time, tzinfo=JST)
    # 言われた時刻を塞いでいるのが、患者さん自身の別のご予約か（案内した開始が近くなっただけのときは見ない）
    own_booking = (
        None
        if lead_passed
        else await _own_booking_notice(db, patient.id, start_dt, start_dt + timedelta(minutes=duration))
    )
    if not options:
        if own_booking:
            _say_before_reply(own_booking["own_booking_note"])
        await _reply_no_slot_today(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=request_id,
            lead_passed=lead_passed,
            apology_note=apology_note,
        )
        return
    candidates = [option.to_candidate() for option in options]
    await _remember_short_openings(
        db, user_id, candidates, practitioner_id=preferred_practitioner_id, wanted_minutes=duration
    )
    request_id = await create_pending_request(
        db,
        {
            "user_id": user_id,
            "customer_name": patient.name,
            "date": target_date.isoformat(),
            "time": target_time.strftime("%H:%M"),
            "menu_name": draft.get("menu_name") or (menu.name if menu else None),
            "menu_id": draft.get("menu_id") or (menu.id if menu else None),
            "duration_minutes": duration,
            "available": False,
            "practitioner_id": None,
            "alternatives": candidates,
            "start_time_iso": datetime.combine(target_date, target_time, tzinfo=JST).isoformat(),
            "end_time_iso": (
                datetime.combine(target_date, target_time, tzinfo=JST) + timedelta(minutes=duration)
            ).isoformat(),
            "availability_text": "今日のうちに取れる形の案内",
        },
    )
    await update_request(db, request_id, line_user_id=user_id, status="alternatives_sent")
    offer = offered_slots.new_offer(candidates, duration)
    await merge_user_draft(
        db,
        user_id,
        {
            **offer.to_draft(),
            "date": target_date.isoformat(),
            "time": target_time.strftime("%H:%M"),
            "autopilot_offered_slots": _to_offered_slots(candidates),
            "autopilot_offer_duration": duration,
            "autopilot_negotiation_failures": 0,
            _TODAY_DECLINED_KEY: _today_declined_mark(draft),
            _ORIGINAL_MINUTES_KEY: int(
                (draft.get(_ORIGINAL_MINUTES_KEY) if draft.get(_TODAY_DECLINED_KEY) else None) or duration
            ),
        },
        request_id,
        drop=("autopilot_picked_slot", "autopilot_right_away"),
    )
    await set_user_mode(db, user_id, "adjusting", request_id)
    stamp = f"{_format_date_with_weekday_jp(target_date)} {target_time.strftime('%H:%M')}"
    who = await _practitioner_label(db, preferred_practitioner_id) if preferred_practitioner_id else ""
    context: dict = {
        "alternatives": candidates,
        "vague": True,
        "show_minutes": True,
        "menu": draft.get("menu_name") or (menu.name if menu else None),
        "duration_minutes": duration,
        "patient_message": text,
    }
    if right_away:
        fit_note = _right_away_fit_note(options, min_duration)
        if fit_note:
            context["fit_note"] = fit_note
    if lead_passed:
        # 案内した開始が近くなっただけで、空いていないのではない。「埋まりました」とは言わない（CD29）
        context["lead_note"] = _LEAD_PASSED_NOTE
    elif own_booking:
        context.update(own_booking)
    elif right_away:
        pass
    elif not any(
        preferred_practitioner_id
        and c.get("practitioner_id") == preferred_practitioner_id
        and c.get("start") == target_time.strftime("%H:%M")
        and c.get("duration_minutes") == duration
        for c in candidates
    ):
        # 言われた時刻・施術時間が、その担当で空いているとき（あとから名指しされた担当など）は、空いていないとは書かない
        context["unavailable_note"] = f"{stamp}〜{duration}分は{who}空きがございません。"
    if first_visit_note:
        context["first_visit_note"] = first_visit_note
    if apology_note:
        context["apology_note"] = apology_note
    await _reply_offer(
        reply_token, offer, await _compose_autopilot_reply("offer_alternatives", context, parsed_intent)
    )


_TODAY_APOLOGY = "本日はご予約をお取りできず申し訳ございません。"
# 変更の話のまま、今日の変更先が取れなかったあとで別の日を言われたとき（CD53）
_CHANGE_TODAY_APOLOGY = "本日はご変更をお取りできず申し訳ございません。"

# 「今日は無理です」「今日はやめておきます」（正解 A99・CD51）。日は言わない
_DECLINES_TODAY = re.compile(
    r"(?:今日|本日)(?:は|も|って)?(?:もう|やっぱり|ちょっと|ごめんなさい|すみません)*"
    r"(?:無理|むり|難し|むずかし|やめ|行けな|いけな|行けそうにな|厳しい|だめ|ダメ|駄目|都合が悪|都合がつかな)"
)
_RELATIVE_DAYS = (("明後日", 2), ("あさって", 2), ("明日", 1), ("あした", 1), ("あす", 1))


# 「今日は難しいですか？」「今日はだめですか」のように、できるかを尋ねている文は、断っているのではない
_ASKING = re.compile(r"[?？]|(?:です|でしょう|ます|ません)か|でしょうか|ですかね")
# 「明日は朝が早いので今日の18時で」のように、明日を理由として挙げただけの文は、日を変えたいのではない
_TOMORROW_AS_REASON = re.compile(
    r"(?:明日|あした|あす|明後日|あさって)(?:は|も)?[^。！!]{0,12}?(?:早い|早く|仕事|予定|あるので|ありまして|入って|忙し)"
)


# 「また明日連絡します」「明日電話します」「明日考えます」の明日は、連絡・検討をする日で、予約の希望日ではない（正解 A42）。
# 「明日は無理です」の明日も希望日ではない（Claude Code が決めたこと）。読む前に、その部分だけを文から除く
_DAY_WORDS = (
    r"(?:(?<!明)明後日|あさって|明日|あした|あす|来週|再来週|後日|週明け|週末|今週中"
    r"|\d{1,2}\s*[月/]\s*\d{1,2}\s*日?|\d{1,2}\s*日|(?:今週|来週|再来週)?の?[月火水木金土日]曜日?)"
)
_DAY_FOR_CONTACT = re.compile(
    _DAY_WORDS + r"(?:(?!空|枠|予約|お願|にし|にでき|でき|取れ|取り|変更|ずら)[^。！!？?、\n]){0,12}?"
    r"(?:連絡|電話|お?返事|考え|検討|相談|確認|ライン|LINE|メール)"
)
_DAY_REFUSED = re.compile(_DAY_WORDS + r"(?:は|も|だと|では|じゃ)[^。！!？?、\n]{0,4}?(?:都合が|" + _REFUSED_AFTER_TOPIC + r"|行けな)")


def _without_days_not_wished(normalized: str) -> str:
    """連絡・検討をする日と、断った日を除いた文。"""
    return _DAY_REFUSED.sub("", _DAY_FOR_CONTACT.sub("", normalized))


def _declines_today(text: str) -> bool:
    body = unicodedata.normalize("NFKC", text or "")
    return bool(_DECLINES_TODAY.search(body)) and not _ASKING.search(body)


def _other_day_named(text: str, parsed: dict | None, today: date) -> date | None:
    """今の1通で、今日ではない別の日を言ったか。「明日」などの言い方はコードの決めごとで読み、AI の読みは補う（CD62）。"""
    body = unicodedata.normalize("NFKC", text or "")
    if _TOMORROW_AS_REASON.search(body) and re.search(r"今日|本日", body) and not _declines_today(body):
        return None
    body = _without_days_not_wished(body)
    for word, offset in _RELATIVE_DAYS:
        if word in body:
            return today + timedelta(days=offset)
    if _mentions_explicit_date(body):
        said = _parse_iso_date((parsed or {}).get("date"))
        if said and said != today:
            return said
    return None


_CLAUSE_BREAK = re.compile(r"[、。,，!！?？\n]|(?<=ので)|(?<=ため)|(?<=だから)|(?<=(?:です|ます)から)")


def _time_said_for_another_day(text: str, parsed: dict | None) -> time | None:
    """別の日を言った文の中で、その日に頼んだ時刻（正解 CD50）。無ければ None（何時からかを聞く）。

    「18時から予定があるので、やっぱり明日」の18時は、断った今日の時刻で、明日に頼んだ時刻ではない（CD63）。
    「今日は無理なので、明日の14時で」の14時は頼んだ時刻。理由の区切りと時刻の区切りを分けて見る。
    """
    body = unicodedata.normalize("NFKC", text or "")
    wished = [part for part in _CLAUSE_BREAK.split(body) if part and not offered_slots.gives_a_reason(part)]
    if not any(_mentions_clock_time(part) for part in wished):
        return None
    return _parse_hhmm((parsed or {}).get("time"))


def _today_conversation(draft: dict) -> bool:
    """いま話している日が今日か（下書きの日、無ければ出した候補の日）。"""
    today = now_jst().date()
    day = _parse_iso_date(draft.get("date"))
    if day is None:
        offered = (draft.get("autopilot_offer") or {}).get("candidates") or []
        day = _parse_iso_date(offered[0].get("date")) if offered and isinstance(offered[0], dict) else None
    return day == today


def _day_word(day: date) -> str:
    today = now_jst().date()
    if day == today + timedelta(days=1):
        return "明日"
    if day == today + timedelta(days=2):
        return "明後日"
    return _format_date_with_weekday_jp(day)


async def _turn_to_another_day(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    new_day: date,
    new_time: time | None,
    text: str,
    parsed_intent: dict | None,
    request_id: str | None,
    apologize: bool = True,
) -> None:
    """今日が取れなかったあとで、別の日を言われた（正解 D19・CD49・CD50）。

    今日取れなかったことをおわびして、その日の何時からかを聞く。そこからはその日のふだんの予約として進める。
    直前の案内でもうおわびしていれば（D23）、重ねない（apologize=False）。
    持ち越すのは、日付・担当・メニュー・最初に言われた施術時間だけ。今日の時刻・候補・短縮の分数・旗は捨てる。
    日と時刻を一緒に言われたら、おわび一言＋その時刻のふだんの確認。おわびは1回。
    """
    draft = await _reset_today_conditions(db, user_id, request_id, new_date=new_day)
    if await _reply_if_closed_day(
        db,
        user_id=user_id,
        reply_token=reply_token,
        target_date=new_day,
        text=text,
        parsed_intent=parsed_intent,
        request_id=request_id,
    ):
        return
    if new_time is None:
        word = _day_word(new_day)
        await set_user_mode(db, user_id, "waiting_datetime", request_id)
        plan = ReplyPlan(
            facts=[_TODAY_APOLOGY if apologize else "承知いたしました。"],
            ask=f"{word}は何時からにいたしますか？",
            ask_about="何時",
            keep=[word],
        )
        autopilot_log.note("plan", form="other_day_after_today", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return
    draft = await merge_user_draft(db, user_id, {"time": new_time.strftime("%H:%M")}, request_id)
    duration = int(draft.get("duration_minutes") or 60)
    practitioner_id = draft.get("practitioner_id")
    practitioner, start_dt, end_dt, _gap_before, _gap_after = await find_best_practitioner_for_line(
        db, new_day, new_time, duration, practitioner_id=practitioner_id, avoid_patient_id=patient.id
    )
    if practitioner is None:
        await _offer_booking_near_time(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=request_id,
            patient=patient,
            draft=draft,
            target_date=new_day,
            desired_time=new_time,
            text=text,
            parsed_intent=parsed_intent,
            apology_note=_TODAY_APOLOGY if apologize else None,
        )
        return
    request_id = await create_pending_request(
        db,
        {
            "user_id": user_id,
            "customer_name": patient.name,
            "date": new_day.isoformat(),
            "time": new_time.strftime("%H:%M"),
            "menu_name": draft.get("menu_name"),
            "menu_id": draft.get("menu_id"),
            "duration_minutes": duration,
            "available": True,
            "practitioner_id": practitioner.id,
            "alternatives": [],
            "start_time_iso": start_dt.isoformat(),
            "end_time_iso": end_dt.isoformat(),
            "availability_text": f"空きあり: {start_dt.strftime('%Y-%m-%d %H:%M')}〜{end_dt.strftime('%H:%M')}（{practitioner.name}）",
        },
    )
    await update_request(db, request_id, line_user_id=user_id, status="awaiting_patient_confirmation")
    await set_user_mode(db, user_id, "autopilot_booking_confirm", request_id)
    await _reply_plan(
        reply_token,
        "booking",
        _slot_confirmation_plan(
            start_dt=start_dt,
            end_dt=end_dt,
            practitioner_name=practitioner.name,
            menu_name=draft.get("menu_name"),
            note=_TODAY_APOLOGY if apologize else None,
        ),
    )


async def _ask_which_day_after_today(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    apologize: bool,
) -> None:
    """「今日は無理です」（正解 A99・CD51）：今日をやめる人として何日かを聞く。今日の別の枠も明日以降の枠も出さない。

    今日が取れなかったあと（旗あり）はおわびする。今日が取れていた候補・確認のあとは、おわびなし。取消とは読まない。
    """
    await _reset_today_conditions(db, user_id, request_id, new_date=None)
    await set_user_mode(db, user_id, "waiting_datetime", request_id)
    plan = ReplyPlan(
        facts=[_TODAY_APOLOGY if apologize else "承知いたしました。"],
        ask="何日になさいますか？",
        ask_about="何日",
    )
    autopilot_log.note("plan", form="today_declined", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


_TODAY_TURNED_DOWN_MODES = {"adjusting", "autopilot_slot_confirm", "autopilot_booking_confirm"}


def _today_turned_down_applies(text: str, draft: dict, mode: str | None, parsed_intent: dict | None = None) -> bool:
    """今日のやり取りの途中で、「今日は無理です」「やっぱり明日」と言われたか（入口の判定。正解 D19・A99・CD51）。

    会話をやめる読み取り（Gemini）より先に受けるための関所と、受け口（_handle_today_turned_down）の両方が使う
    （条件を2か所に書かない＝Claude Code が決めたこと）。旗（今日が取れなかった）の有無では分けない。
    旗でおわびの有無と、別の日を受けるかを分けるのは受け口の側。関所では、この判定が当てはまれば Gemini に聞かない。
    関所の時点では AI の読み取りが無いので、別の日は「明日」などの言い方（と、あれば読み取りの日付）で見分ける。
    """
    if mode not in _TODAY_TURNED_DOWN_MODES:
        return False
    if _BUTTON_ANSWER.get() or _has_cancellation_intent(text) or _CANCEL_WORDS.search(text or ""):
        return False
    if not _today_conversation(draft):
        return False
    return _declines_today(text) or _other_day_named(text, parsed_intent, now_jst().date()) is not None


# 会話をやめる・最初からやり直す言い方（正解 A42）。「今日は無理です、また今度にします」のように今日の断りと一緒でも、
# コードで先に決めず、会話をやめる読み取りに聞く（Claude Code が決めたこと）。受け口の側では見ない
# （読み取りが「続ける」なら、今日の断りとして受ける。取消の確認には落とさない）
_LEAVES_OR_RESTARTS = re.compile(
    r"また(?:の機会|今度|次回|次の機会)"
    r"|(?:また|改めて|あらためて|後日|あとで|後で)[^。！!？?\n]{0,10}?(?:連絡|電話|予約(?:します|させて))"
    r"|今回は[^。！!？?\n]{0,6}(?:やめ|いいです|結構|見送|なし)|見送"
    r"|予約(?:を|は|も|自体)?(?:取り)?(?:やめ|なしで|結構|けっこう|いらな|いいです)"
    r"|(?<!今日は)(?<!本日は)もう(?:やめ|いいです|結構|けっこう)"
    r"|(?:最初|初め|はじめ|一)から(?:やり|お願い|始め|はじめ)|(?:最初|初め|はじめ)から|やり直|リセット"
)
_GIVES_UP = re.compile(r"やめ|無理|むり|難し|むずかし|厳し|だめ|ダメ|駄目|諦め|あきらめ|結構です|けっこうです")


def _says_another_day(text: str) -> bool:
    """今日ではない日（日付・曜日・来週）を望んでいるか。AI の読み取りが無い関所で使う（どの日かは、あとで読む）。"""
    body = _without_days_not_wished(unicodedata.normalize("NFKC", text or ""))
    return _mentions_explicit_date(re.sub(r"今日|本日", "", body)) and not _GIVES_UP.search(body)


# 確認への返事に、手続きをやめる・断る語があるか。あれば「いいえ」と決めず、会話をやめる読み取りに聞く
_MAY_STOP_PROCEDURE = re.compile(r"やめ|止め|遠慮|結構|けっこう|不要|いりません|要りません|いらない|必要な[いく]|必要ありません")


def _settled_confirmation_answer(text: str, draft: dict, mode: str | None) -> bool:
    """確認（はい／いいえ）への返事のうち、オーナーの決めで受け方が決まっている文か（関所の判定）。

    AI が「やめる」「最初から」と読むと、「大丈夫です」や「いいえ、土曜の午後で」で話していた中身が消える（Q34・Q36・Q40）。
    「やっぱりやめます」「また今度で」は、ここで決めない（Q06・A42）。
    """
    body = unicodedata.normalize("NFKC", text or "")
    if (
        _BUTTON_ANSWER.get()
        or mode not in _CONFIRM_FORM_MODES.values()
        or _says_only_stop_procedure(text)
        or _LEAVES_OR_RESTARTS.search(body)
    ):
        return False
    if _refuses_cancel(text) or _only_acknowledges(text):
        return True
    kind = _confirmation_kind(mode, draft)
    cancelling = kind == confirmation.CANCEL
    if confirmation.leaves_it_undecided(text, kind) and not _MAY_STOP_PROCEDURE.search(body):
        return True  # 「はい？」「うーん」や質問だけの文は、同じ確認の出し直しか、質問への答え
    if not cancelling and (
        _rest_after_giving_up_the_visit(text) is not None or _turned_down(text) or _relative_words_direction(body)
    ):
        return True
    return confirmation.read_answer(text, kind=kind) != confirmation.UNCLEAR and (
        cancelling or not _MAY_STOP_PROCEDURE.search(body)
    )


def _settled_by_code_before_control(text: str, draft: dict, mode: str | None) -> bool:
    """会話をやめる読み取り（Gemini）に聞かず、コードの決めで先に受ける文か（関所。Claude Code が決めたこと）。

    オーナーの決めで受け方が決まっている文だけを、ここで通す。Gemini が「やめる」「最初から」と読むと、話していた
    中身が消えて決めどおりに受けられないため。

    - 今日のやり取りの「今日は無理です」「やっぱり明日」「やっぱり12/24で」（D19・A98・A99・CD51）
    - 変更先が今日のときの同じ文（CD53・A99）
    - 新しい予約・変更の途中の「30分遅らせたい」と、何分かを聞いた直後の「30分です」（F9・Q41）
    - 変更の途中の「遅らせたいです」「もっと早い時間に」（F9・F12・A27）
    - 確認への「はい」「いいえ、土曜の午後で」「その時間は難しいです」「行けなくなりました」「大丈夫です」（Q05・Q34・Q36・Q38・Q40）
    - 「医院に電話したいから、電話番号教えて」（B10）
    """
    body = unicodedata.normalize("NFKC", text or "")
    if clinic_faq.asks_the_phone_number(text):
        return True
    if _settled_confirmation_answer(text, draft, mode):
        return True
    if _has_cancellation_intent(body) or _LEAVES_OR_RESTARTS.search(body):
        return False
    if mode == _ENTRY_CHOICE_MODE:
        # 2択の答え待ち。受け方は _handle_entry_choice_reply が決める（「もういいです」だけの文はやめる）
        return not _says_only_stop_procedure(text)
    if _today_turned_down_applies(text, draft, mode) or _turns_down_changed_today(text, draft, mode):
        return True
    if _says_another_day(body) and (
        (mode in _TODAY_TURNED_DOWN_MODES and _today_conversation(draft))
        or _change_today_refusal(draft, mode) in {"refused", "apologized"}
    ):
        return True
    if _GIVES_UP.search(body):
        return False
    if mode in _RELATIVE_RESTATEMENT_MODES | _CHANGE_MODES and _shift_request_minutes(body):
        return True
    if mode in _SHOWN_SLOT_MODES | {"autopilot_change_confirm"} and _shift_from_shown(body):
        return True
    if mode in _CHANGE_MODES and (
        _shift_word_without_amount(body) or _slides_without_direction(body) or _relative_words_direction(body)
    ):
        return True
    return bool(draft.get(_SHIFT_ASKED_KEY) and _bare_shift_amount(body))


async def _handle_today_turned_down(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    draft: dict,
    mode: str | None,
    request_id: str | None,
) -> bool:
    """今日のやり取りの途中で、別の日を言われた・今日は無理と言われた。受けたら True（正解 D19・A99・CD50・CD51）。

    AI が「予約の変更」「質問」「取消」と読んでも、コードの決めごとで先に受ける（CD62）。今日が取れなかったと伝えて
    いた（旗あり）ときだけ、おわびして何時からかを聞く。今日が取れていた候補・確認のあとの「やっぱり明日」は、
    おわびなしのふだんの言い直し（A12）なので、ここでは受けない。
    """
    if not _today_turned_down_applies(text, draft, mode, parsed_intent):
        return False
    declined = bool(draft.get(_TODAY_DECLINED_KEY))
    apologize = declined and draft.get(_TODAY_DECLINED_KEY) != "apologized"
    today = now_jst().date()
    new_day = _other_day_named(text, parsed_intent, today)
    if new_day is not None:
        if not declined:
            return False
        new_time = _time_said_for_another_day(text, parsed_intent)
        await _turn_to_another_day(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            new_day=new_day,
            new_time=new_time,
            text=text,
            parsed_intent=parsed_intent,
            request_id=request_id,
            apologize=apologize,
        )
        return True
    if _declines_today(text):
        await _ask_which_day_after_today(
            db, user_id=user_id, reply_token=reply_token, request_id=request_id, apologize=apologize
        )
        return True
    return False


async def _reoffer_after_lead_passed(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    start_dt: datetime,
    end_dt: datetime,
    practitioner_id: int | None,
    practitioner_name: str | None,
    menu_name: str | None,
    text: str,
    parsed_intent: dict | None,
) -> None:
    """「はい」が届いたとき、案内した今日の開始がもう過ぎていた・近すぎた。予約は作らず、新しい最早から案内し直す（CD29）。

    案内し直すのは、今日のうちに取れる形（D18：同じ担当の後ろの枠・別の担当の同じ分数。短縮は、言われた施術時間が
    収まらないときだけ）。今日のうちに無ければ、おわびして何日かを聞く（CD46）。明日以降は患者さんが言うまで案内しない。
    """
    duration = int((end_dt - start_dt).total_seconds() // 60)
    if request_id:
        await update_request(db, request_id, line_user_id=user_id, status="alternatives_sent")
    state = await get_user_state(db, user_id)
    draft = state.get("draft") or {}
    patient = await _find_line_patient(db, user_id)
    menu = await _resolve_menu(db, menu_name or draft.get("menu_name"))
    day = start_dt.astimezone(JST).date()
    await _offer_today_options(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=patient,
        draft=draft,
        menu=menu,
        duration=duration,
        preferred_practitioner_id=practitioner_id,
        named=_practitioner_is_named(draft),
        first_visit=bool(draft.get("first_visit")),
        target_date=day,
        target_time=start_dt.astimezone(JST).time().replace(second=0, microsecond=0),
        text=text,
        parsed_intent=parsed_intent,
        request_id=request_id,
        lead_passed=True,
    )


# 「もっと早い時間に」「もう少し早めで」「遅めの時間」（正解 F12・A27）。来る・着く・連絡する早さ（「早めに行きます」
# 「もう少し遅れます」「早めに連絡します」）と、日の話（「もっと早い日」）は含まない（Claude Code が決めたこと）
_MORE = r"(?:もっと|もう少し|もうすこし|もうちょっと)[^。！!？?、\n]{0,8}?"
_NOT_SLOT_TIME = (
    r"(?:行(?!きた|け(?:ま(?:す|せん)|ない(?:です|でしょう)|る)か)|来(?!た|られ)|伺(?!いた|え(?:ま(?:す|せん)|ない(?:です|でしょう)|る)か)"
    r"|着|到|向か|終|帰|治|言|伝|お伝え|気付|気づ|知|お知らせ|教|返|お返|決|考"
    r"|(?:ご|お)?(?:連絡|電話|返事|相談|返信))"
)
_EARLIER_WORDS = re.compile(
    _MORE + r"早(?!い(?:日|週|曜)|く" + _NOT_SLOT_TIME + r"|めに" + _NOT_SLOT_TIME + r"|めな[くい])"
    r"|早い(?:お?時間|枠|方|ほう)|早く(?:できま|できない(?:です|でしょう)か|なりませんか|変え)"
    r"|早め(?:で(?!す)|が(?:いい|良|よ|助|あ|ご?希望)|の(?:お?時間|枠|方|ほう)|に(?!" + _NOT_SLOT_TIME + r"))"
)
_LATER_WORDS = re.compile(
    _MORE + r"遅(?!れ|刻|い(?:日|週|曜)|く(?:" + _NOT_SLOT_TIME + r"|な(?!りませんか|らない(?:です|でしょう)か))"
    r"|めに(?:な|" + _NOT_SLOT_TIME + r"))"
    r"|遅い(?:お?時間|枠|方|ほう)(?!に(?:なり|なっ|すみません|失礼|申し訳|ごめん|恐れ入)|[にの](?:ご|お)?(?:連絡|電話|返信))"
    r"|遅く(?:できま|できない(?:です|でしょう)か|なりませんか|変え)"
    r"|遅め(?:で(?!す)|が(?:いい|良|よ|助|あ|ご?希望)|の(?:お?時間|枠|方|ほう)|に(?!な|" + _NOT_SLOT_TIME + r"))"
)
# 「早い時間は無理です、遅い時間で」の、断っている側
_REFUSED_SIDE = re.compile(r"[^。！!？?、\n]{0,6}?(?:は|が|だと|では|じゃ)[^。！!？?、\n]{0,4}?" + _REFUSED_AFTER_TOPIC)


def _mentions_clock_time(text: str) -> bool:
    """「14時」「14:00」のように時刻をはっきり言っているか（言っていれば、その時刻で探す）。「2時間」は長さなので違う。"""
    return bool(said_clocks(text))


def _relative_words_direction(text: str) -> str | None:
    """「もっと早く」「もう少し遅い時間」の向きを、文の言葉だけで読む（正解 F12・A27）。AI の読みは使わない。

    ずらす語が否定・おわびだけの文（「遅らせなくて大丈夫です」）は None。
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    if _shift_not_wished(normalized):
        return None
    for direction, words in (("earlier", _EARLIER_WORDS), ("later", _LATER_WORDS)):
        if any(not _REFUSED_SIDE.match(normalized[m.end():]) for m in words.finditer(normalized)):
            return direction
    return None


def _relative_change_direction(text: str, parsed: dict | None) -> str | None:
    """日時を言わない「もっと早い時間に／遅い時間に」（正解 F12）。ずらす量を言われたら F9 の側で扱う。"""
    if _names_shift_amount(text) or _mentions_clock_time(text):
        return None
    normalized = unicodedata.normalize("NFKC", text or "")
    if _shift_not_wished(normalized):
        return None
    said = _relative_words_direction(normalized)
    if said:
        return said
    filters = build_slot_filters((parsed or {}).get("constraints"))
    if filters.earlier:
        return "earlier"
    if filters.later:
        return "later"
    return None


def _stated_time_range(parsed: dict | None) -> tuple[int | None, int | None] | None:
    """時刻を1つに決めていない範囲（「18時以降で」「10時から12時の間で」）の、始まりと終わりの分。無ければ None。"""
    if (parsed or {}).get("time"):
        return None
    filters = build_slot_filters((parsed or {}).get("constraints"))
    if filters.window_start_min is None and filters.window_end_min is None:
        return None
    return filters.window_start_min, filters.window_end_min


# 言われた時刻から後ろ（前）を頼む形（「18時より遅い」「18時以降」「12時より早い」「12時台より早い」「12時前」）
_FROM_THAT_TIME = {
    "later": re.compile(r"台?(?:よりも?|以降|以後|過ぎ|すぎ)"),
    "earlier": re.compile(r"台?(?:よりも?|以前|まで|前(?!後))"),
}
# 時刻を頼んだのではなく、「もっと遅い（早い）」の理由として挙げた形（「11時だと早いので」「17時は早いです」・D19・CD63）
_TIME_AS_A_GROUND = re.compile(
    r"(?:ので|んで|だから|ですから|けれど|けど)[、。\s]*$|(?:だと|では|じゃ|は)[^。、]{0,6}?(?:早|遅)"
)


def _with_the_time_named_beside_a_direction(text: str, parsed: dict, mode: str) -> dict:
    """「もっと早い／遅い」と一緒に時刻を言われたら、その時刻で探す読み取りに直す（正解 A13・F12・Q14）。

    AI は「18時より遅い時間」「もっと早い11時で」を、時刻＋「もっと遅い（早い）」と読むことがある。向きだけを使うと、見せた候補の
    すぐ次を出し、言われた時刻が落ちる。時刻から後ろ（前）を頼む形なら時間帯に、時刻そのものを頼む形なら向きを外す
    （以降は「11時で」と言われたのと同じ）。理由として挙げた時刻（D19・CD63）と、時間帯が別に読めている文は、そのまま。
    変更の確認の途中の「もっと早い11時」は、確認の言い直しではなく探し直しとして受けるので、言われた時刻からの候補を出す。
    """
    constraints = list(parsed.get("constraints") or [])
    filters = build_slot_filters(constraints)
    if filters.earlier == filters.later or filters.window_start_min is not None or filters.window_end_min is not None:
        return parsed
    direction = "earlier" if filters.earlier else "later"
    wanted = _parse_hhmm(parsed.get("time"))
    if wanted is None:
        return parsed
    rest = [item for item in constraints if item != direction]
    for part in reversed(open_price.comma_parts(text)):
        for said in reversed(list(re.finditer(r"(\d{1,2})(?:時(?:(半)|(\d{1,2})分)?|:(\d{2}))", part))):
            hour, half, minute, colon = said.groups()
            if (int(hour) % 12, 30 if half else int(minute or colon or 0)) != (wanted.hour % 12, wanted.minute):
                continue
            if from_there := _FROM_THAT_TIME[direction].match(part, said.end()):
                bound = "after" if direction == "later" else "before"
                hour = wanted.hour
                if direction == "later" and from_there.group(0).startswith("台より"):
                    hour = min(hour + 1, 23)  # 「17時台より遅い」は18時から
                return {**parsed, "constraints": [*rest, f"{bound}:{hour:02d}:{wanted.minute:02d}"]}
            if _TIME_AS_A_GROUND.search(part, said.end()) or offered_slots.gives_a_reason(part):
                return parsed
            if mode == "autopilot_change_confirm":
                rest = [*rest, f"after:{wanted.strftime('%H:%M')}"]
            return {**parsed, "constraints": rest}
    return parsed


def _said_time_window(text: str) -> tuple[int | None, int | None] | None:
    """時刻を言わずに時間帯だけを言ったとき（「午後に」「夕方で」）の範囲。言っていなければ None。"""
    return _vague_time_window(text) if _has_vague_time_period(text) and not _mentions_clock_time(text) else None


async def _offer_relative_or_period_change(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    text: str,
    parsed: dict | None,
    said: change_draft.Said,
) -> bool:
    """変更の「もっと早い時間に」「午後に」を、その日の時間帯の候補にする（正解 F12）。扱ったら True。

    said は、ここまでに頼まれた担当・施術時間・メニュー。言われた時間帯も一緒に残し、次に日だけ言われたら
    その時間帯で探す（正誤表 P30 の A06：元の希望も残したまま探し直す）。

    - 「もっと早い／遅い時間に」：今の予約の日の、今より早い（遅い）枠。施術時間・担当はそのまま先頭
    - 「午後」「夕方」など時刻を言わない時間帯：言われた日（言わなければ今の予約の日）のその時間帯の枠
    - 「18時以降で」など範囲だけ：同じく、その日のその範囲の枠（正解 Q10）
    以前は「もっと早い時間に」に日時と施術時間を聞き直し、「金曜日午後」をAIが読んだ14:00ちょうどで
    探していた（10/8 8:54 の実機）。
    """
    current_start = reservation.start_time.astimezone(JST)
    current_min = current_start.hour * 60 + current_start.minute
    duration = said.effective_minutes or _reservation_minutes(reservation)
    direction = _relative_change_direction(text, parsed)
    said_day = _parse_iso_date((parsed or {}).get("date")) if _day_said_in(text, parsed) else None
    if said_day is not None and said_day != current_start.date():
        # 「予約を明日に早めたい」。早いのは日のほうなので、今の予約の日の早い時間ではなく、言われた日の空きを出す
        direction = None
    desired_min = None
    if direction:
        target_date = current_start.date()
        if direction == "earlier":
            window = (None, current_min + duration - 1)
            lead = "恐れ入ります、今のご予約より早いお時間は空きがございません。"
        else:
            # 「今より遅い」は5分刻みの次から。1分後からだと 11:01 のような枠を案内する。並べるのは、今の開始から
            # 施術時間ぶんあけた時刻から（11:00・60分なら 12:00・13:00・14:00。X9 の並べ方＝Claude Code が決めたこと）
            window = (current_min + LINE_MINUTE_STEP, None)
            desired_min = current_min + duration
            lead = "恐れ入ります、今のご予約より遅いお時間は空きがございません。"
    elif (parsed or {}).get("date_undecided"):
        return False  # 「来月の午後に」。今の予約の日の午後ではない。何日かを聞く（呼び出し元）
    elif _has_vague_time_period(text) and not _mentions_clock_time(text):
        target_date = _parse_iso_date((parsed or {}).get("date")) or current_start.date()
        window = _vague_time_window(text)
        if window is None:
            return False
        lead = f"恐れ入ります、{_format_date_with_weekday_jp(target_date)}のそのお時間帯は空きがございません。"
    elif said_range := _stated_time_range(parsed):
        target_date = _parse_iso_date((parsed or {}).get("date")) or current_start.date()
        window = said_range
        lead = f"恐れ入ります、{_format_date_with_weekday_jp(target_date)}のそのお時間帯は空きがございません。"
    else:
        return False
    await _save_change_said(db, user_id, said.with_window(window))
    if await _offer_change_day(
        db,
        reservation=reservation,
        target_date=target_date,
        user_id=user_id,
        reply_token=reply_token,
        patient_message=text,
        **await _change_contents(db, said),
        window_start_min=window[0],
        window_end_min=window[1],
        desired_min=desired_min,
        outside_current=direction is not None,
    ):
        return True
    await _ask_change_item(db, user_id=user_id, reply_token=reply_token, reservation=reservation, lead=lead)
    return True


def _finder_of_unshown_slots(
    db: AsyncSession,
    *,
    day: date,
    minutes: int,
    practitioner_id: int | None,
    only_preferred: bool,
    preferred_first: bool = False,
    exclude_reservation_id: int | None = None,
    avoid_patient_id: int | None = None,
) -> shown_slots.Find:
    """見せた候補の先を探すときの、その日の空きの調べ方（新しい予約と変更で同じ探し方・shown_slots.next_slots へ渡す）。"""

    async def find(first: int, end: int, begin: int, shown: list[int], gap: int) -> list[dict]:
        scored = await build_candidates_over_days(
            db,
            day,
            time(begin // 60, begin % 60),
            minutes,
            preferred_practitioner_id=practitioner_id,
            window_start_min=first,
            window_end_min=end,
            max_results=_MAX_CHOICE_BUTTONS,
            preferred_first=preferred_first,
            exclude_reservation_id=exclude_reservation_id,
            only_preferred=only_preferred,
            avoid_patient_id=avoid_patient_id,
            avoid_starts_min=shown,
            avoid_starts_gap=gap,
        )
        return [slot.to_dict() for slot in scored]

    return find


def _no_slot_beyond_fact(
    direction: str, edge: int, *, day: date | None = None, practitioner_name: str | None = None, conditioned: bool = False
) -> str:
    """「10/22(木)は、20:00より遅いお時間は空きがございません。」。何時より先が無いのか・指名なら誰の空きが無いのかを書く（F12・D9）。"""
    label = ""
    if day is not None:
        label = "本日は、" if day == now_jst().date() else f"{_format_date_with_weekday_jp(day)}は、"
    return (
        f"{'ご希望の条件では、' if conditioned else ''}{label}{edge // 60:02d}:{edge % 60:02d}より"
        f"{'早い' if direction == 'earlier' else '遅い'}お時間は"
        f"{f'{practitioner_name}の' if practitioner_name else ''}空きがございません。"
    )


def _no_slot_beyond_plan(
    shown: shown_slots.ShownSlots,
    direction: str,
    edge: int,
    *,
    practitioner_name: str | None = None,
    conditioned: bool = False,
    changing: bool = False,
) -> ReplyPlan:
    """「もっと早い／遅い時間」の先に枠が無い。無いことと今ある枠を伝え、別の日・別の時間を聞く（Q20・Q39・F12）。

    今日の話のあいだは「ほかの日」と書かない（D18・CD46）。
    """
    times = [f"{start // 60:02d}:{start % 60:02d}" for start in sorted(shown.last)]
    others = "ほかのお時間" if shown.day == now_jst().date() else "ほかの日やお時間"
    fact = _no_slot_beyond_fact(
        direction, edge, day=shown.day, practitioner_name=practitioner_name, conditioned=conditioned
    )
    return ReplyPlan(
        facts=[
            fact,
            *(["今のご予約はそのままです。"] if changing else []),
            f"先ほどのお時間（{'・'.join(times)}）でよろしければ、そのお時間をお知らせください。",
        ],
        ask=f"{others}をご希望でしたら、お知らせください。",
        ask_about=others,
        keep=[fact, *times, *(["今のご予約はそのまま"] if changing else [])],
    )


async def _offer_change_beyond_shown(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    draft: dict,
    direction: str | None,
    text: str,
    parsed: dict | None,
    preferred_practitioner_id: int | None = None,
    confirming: bool = False,
) -> bool:
    """変更先の候補（confirming なら確認）を見せたあとの「もっと早い／遅い時間」。見せた候補をくり返さず、その先を出す。

    正解 F12・Q39（断られた候補は繰り返さない）。扱ったら True。まだ何も見せていなければ False（はじめの1回は
    _offer_relative_or_period_change）。施術時間・担当・メニューの切り替えは、見せている内容のまま（Q23）。
    この1通で言い直されたところは、下書き（change_draft）にもう入っている。

    - 探す日は、いま話している日（E4）。今の予約と別の日の候補を見せていれば、その日の中（Claude Code が決めたこと）
    - 確認の途中なら、確認に出している開始より早い（遅い）空き。確認は取り下げる
    """
    if direction is None:
        return False
    current = reservation.start_time.astimezone(JST)
    talk = f"{reservation.id}@{current.isoformat()}"
    offer = offered_slots.from_draft(draft)
    offered = offer.candidates if offer else []
    offer_id = offer.offer_id if offer else None
    saved = draft.get(shown_slots.DRAFT_KEY) or {}
    if saved.get("talk") != talk:
        saved = {}
    # 覚え書きのあとで別の候補を出していれば、いま話しているのはその候補の日・施術時間
    from_saved = bool(saved) and saved.get("offer_id") == offer_id
    wanted = _wanted_from(draft) or {}
    proposed = _parse_iso_datetime(draft.get("autopilot_change_start_time_iso")) if confirming else None
    proposed_end = _parse_iso_datetime(draft.get("autopilot_change_end_time_iso")) if confirming else None
    said_practitioner = True
    if confirming:
        if draft.get("autopilot_change_same"):
            # 「今のご予約と同じ内容です。このままでよろしいですか」の途中。確認に出しているのは今の予約（P35 の A27）
            proposed, proposed_end = reservation.start_time, reservation.end_time
        if proposed is None or proposed_end is None:
            return False
        proposed = proposed.astimezone(JST)
        day = proposed.date()
        minutes = int((proposed_end - proposed).total_seconds() // 60)
        seen_practitioner_id = draft.get("autopilot_change_practitioner_id")
    elif offer is None and not from_saved:
        return False
    else:
        day = _parse_iso_date(saved.get("date") if from_saved else offered[0].get("date"))
        minutes = int((saved.get("minutes") if from_saved else offer.duration_minutes) or _reservation_minutes(reservation))
        seen_practitioner_id = saved.get("practitioner_id") if from_saved else wanted.get("practitioner_id")
        if from_saved:
            said_practitioner = bool(saved.get("named"))
        elif seen_practitioner_id is None and len({c.get("practitioner_id") for c in offered}) == 1:
            # 見せているのが1人の枠だけなら、その担当を先頭にして続ける（「上田先生で金曜に」の続き）。本人が名指ししたのか、
            # 今の担当に空きが無かったのかは候補からは分からないので、ほかの担当も探す（Claude Code が決めたこと）
            seen_practitioner_id = offered[0].get("practitioner_id")
            said_practitioner = False
    said_day = _parse_iso_date((parsed or {}).get("date")) if _mentions_explicit_date(text) else None
    if day is None or (said_day is not None and said_day != day):
        return False
    contents = await _change_contents(db, change_draft.from_draft(draft, reservation.id))
    if change_draft.KEY not in draft:
        contents["menu_change"] = await _pending_menu_change(db, draft)
    minutes = contents["duration_minutes"] or minutes
    preferred_practitioner_id = preferred_practitioner_id or contents["preferred_practitioner_id"]
    practitioner_id = int(preferred_practitioner_id or seen_practitioner_id or reservation.practitioner_id)
    current_min = current.hour * 60 + current.minute if current.date() == day else None
    shown = shown_slots.shown_so_far(
        draft,
        talk=talk,
        day=day,
        minutes=minutes,
        practitioner_id=practitioner_id,
        offered=offered,
        offer_id=offer_id,
        origin=current_min,
        confirming=proposed.hour * 60 + proposed.minute if proposed else None,
    )
    if shown is None:
        return False
    # 本人が名指しした担当なら、その担当だけを探す（D8・F2・CD48）
    named = bool(preferred_practitioner_id) or (practitioner_id != reservation.practitioner_id and said_practitioner)
    shown = replace(shown, named=named)
    step = await shown_slots.next_slots(
        _finder_of_unshown_slots(
            db,
            day=day,
            minutes=minutes,
            practitioner_id=practitioner_id,
            only_preferred=named,
            preferred_first=True,
            exclude_reservation_id=reservation.id,
        ),
        shown,
        direction,
        # 今の予約そのものと同じ開始を、変更先として案内しない
        also_taken=[] if current_min is None else [current_min],
    )
    practitioner = await db.get(Practitioner, practitioner_id) if named else None
    if step.candidates:
        new_offer = await _offer_change_candidates(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            candidates=step.candidates,
            patient_message=text,
            lead_note=(
                _no_slot_beyond_fact(
                    direction, step.edge, practitioner_name=practitioner.name if practitioner else None
                )
                if step.turned_back
                else None
            ),
            duration_minutes=minutes,
            menu_change=contents["menu_change"],
            searched_practitioner_id=practitioner_id,
        )
        await merge_user_draft(
            db, user_id, shown.with_shown(step.candidates, new_offer.offer_id).to_draft()
        )
        return True
    # この先に枠が無い。見せた候補は残す（時刻で選べるように）。確認の途中だったときは、確認を取り下げる（P34）
    pending = _menu_change_draft(contents["menu_change"])
    await merge_user_draft(
        db,
        user_id,
        {
            "autopilot_change_reservation_id": reservation.id,
            **shown.to_draft(),
            **pending,
            **({_CHANGE_WANTED_KEY: wanted} if wanted and not confirming else {}),
        },
        drop=_CHANGE_PENDING_KEYS,
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")
    plan = _no_slot_beyond_plan(
        shown, direction, step.edge, practitioner_name=practitioner.name if practitioner else None, changing=True
    )
    autopilot_log.note("plan", form="change_no_slot_beyond_shown", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))
    return True


def _requested_change_minutes(
    text: str,
    parsed: dict | None,
    reservation: Reservation,
    *,
    asked: str | None = None,
) -> int | None:
    """変更で本人が望んだ施術時間。

    - 「30分遅らせたい」の30分は、ずらす量であって施術時間ではない（正解 F9）
    - 「施術時間を半分に」は今の施術時間の半分（正解 F10・10/7 23:21 の実機の言い方）。「倍に」は倍（正解 A17）
    """
    if _shift_request_minutes(text):
        return None
    if _ratio_request(text) == "double":
        return _reservation_minutes(reservation) * 2
    if "半分" in (text or "") and (re.search(r"施術|時間", text or "") or asked == "duration"):
        return max(_reservation_minutes(reservation) // 2, 1)
    return _stated_change_minutes(text, parsed)


# 遅刻の案内のあとの「40分コースで」「40分でお願いします」「半分で」（正解 A14・A17・A59）。「10分で着きます」「あと30分です」の
# ような到着までの分数、「30分でも大丈夫です」のような短くなることへの了解は、施術時間の希望ではない（Claude Code が決めたこと）
_TREATMENT_MINUTES_WISH = re.compile(
    r"(?<!\d)(?:[2-9]\d|1\d{2})\s*分(?:間)?\s*(?:コース|の?施術|の?メニュー|で(?!す|も|大丈夫|平気|構|かま|着|行|到|向|伺|来|いき|つき|き)"
    r"|に(?:し|でき|変|短)|お願い|希望)"
    r"|(?<!\d)[12]\s*時間(?:半)?\s*(?:コース|の?施術|で(?!す|も|大丈夫|平気|構|かま|着|行|到|向|伺|来|いき|つき|き)|に(?:し|でき|変|短)|希望)"
    r"|半分(?:で(?!す|も)|に|だけ|の時間|お願い)"
)
_ABOUT_ARRIVAL = re.compile(r"着|到着|あと|後に|遅れ|待")
# 遅刻の案内のあとの「30分早く着きそうです」「30分早めに行きます」：着く時刻の知らせで、開始をずらす頼み（F9）ではない。
# 頼み・質問の形（「30分早く行ってもいいですか」）は、今までどおり開始をずらす話（Claude Code が決めたこと）
_ARRIVES_EARLIER = re.compile(r"早(?:く|めに?)\s*(?:着[きくい]|到着|行[きく]|いき|伺[いう]|向か)")
_ASKS_OR_WISHES = re.compile(r"[?？]|(?:ます|です|でしょう)か|たい|たく|ても|でも|られ|可能|お願い|ください")


def _reports_earlier_arrival(text: str) -> bool:
    body = unicodedata.normalize("NFKC", text or "")
    return bool(_ARRIVES_EARLIER.search(body)) and not _ASKS_OR_WISHES.search(body)


# 「上田先生にもよろしくお伝えください」：伝言で、担当を替えたい話（A20）ではない
_PASS_ON_WORDS = re.compile(r"(?:先生|院長|さん)に(?:は|も)?[^。！!？?\n]{0,12}伝え")
# 「ずらさなくて大丈夫です」「変更しなくていいです」「変更は不要です」：変えないという返事（I4 の了解）
_DECLINES_CHANGE = re.compile(
    r"(?:ずらさ|変更し|変え)な(?:く(?!ちゃ|ては)|い(?!と|か|(?:です|でしょう)か))|変更は?(?:なし|不要|結構|いりません|しません)"
)


def _wishes_treatment_minutes(text: str) -> bool:
    body = _without_refused_shift(unicodedata.normalize("NFKC", text or ""))
    return bool(_TREATMENT_MINUTES_WISH.search(body)) and not _ABOUT_ARRIVAL.search(body)


def _stated_change_minutes(text: str, parsed: dict | None) -> int | None:
    """変更の文で本人が言った施術時間。

    AIの読み取りは、文に「一時間」「半分」のような長さの言葉があるときだけ使う（会話の流れから補った分数を本人の
    希望にしない）。「施術時間を変えたい」「空いてる時間あるか」の「時間」は、長さを言ったのではない。
    """
    text = _without_refused_shift(text)
    minutes = _extract_duration_minutes(text)
    if minutes:
        return minutes
    raw = None if lengths_are_not_wished(text) else (parsed or {}).get("duration_minutes")
    if raw and _LENGTH_IN_WORDS.search(unicodedata.normalize("NFKC", text or "")):
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    return None


async def _propose_restated_change(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    draft: dict,
    text: str,
    shown: dict,
    wishes: dict[str, Any],
    released: bool = False,
) -> bool:
    """変更の確認の途中で言い直された希望を、今の変更に足して1つの変更にまとめ、確認し直す（正誤表 P34）。扱ったら True。

    released は、頼んでいた担当を取り下げた・今の担当でと言われた（CD57・Q18）。言われなかったところは、確認に出していた値のまま。メニューの変更では予約の時間を変えない（P34 の A22）。
    空いていなければ、_complete_autopilot_reschedule が誰が空いていないかを伝えて近い枠を候補にする（正解 F2・D14）。
    予約は「はい」まで動かさない。
    """
    minutes = int(shown["duration_minutes"])
    menu_change = await _pending_menu_change(db, draft)
    said = change_draft.from_draft(draft, reservation.id)
    if wishes.get("duration_minutes"):
        minutes, menu_change = await _minutes_and_menu_for_change(
            db, reservation, _said_with_menu(said, menu_change), int(wishes["duration_minutes"])
        )
        if said.fitted_minutes and not wishes.get("date") and minutes < (said.minutes or _reservation_minutes(reservation)):
            # その日に収めるための短縮の続き（「20分でもだめですか？」）。別の日の話になったら、もとの施術時間に戻す（CD49）
            said = replace(said, fitted_minutes=minutes)
            await _save_change_said(db, user_id, said)
    elif said.fitted_minutes and (wishes.get("date") or wishes.get("date_undecided")):
        # 別の日の話になった。前の日に収めるために短くした施術時間は持ち越さない（CD49・CD53）
        minutes = said.minutes or _reservation_minutes(reservation)
    menu = wishes.get("menu")
    kind = wishes.get("menu_kind") or await _menu_side(db, menu)
    if wishes.get("menu_kind") or (menu is not None and kind == "insurance"):
        # 保険の側は、予約の時間で保険診療か保険延長かが決まる（正解 C10）
        menu = await _menu_for_kind_and_minutes(db, kind, minutes)
        if menu is None:
            return False
    if menu is not None:
        if not menu.is_duration_variable and int(menu.duration_minutes or 0) != minutes:
            return False
        menu_change = {"kind": kind or "self", "menu": menu}
    if wishes.get("practitioner"):
        practitioner_id = wishes["practitioner"].id
    elif released:
        # 「担当は今のままで」は今の担当の枠だけ（CD48）、「どなたでも」はほかの担当の枠も（CD57）
        only_current = change_draft.asks_for_the_current_practitioner(text)
        practitioner_id = reservation.practitioner_id if only_current else None
        said = replace(said, practitioner_id=practitioner_id)
        await _save_change_said(db, user_id, said)
        _say_before_reply(await _say_practitioner_kept(db, reservation, text))
    elif shown.get("practitioner_id") not in (None, reservation.practitioner_id):
        practitioner_id = shown["practitioner_id"]
    else:
        practitioner_id = said.practitioner_id  # 今の担当を名指ししていれば、その担当の枠だけ（CD48）。していなければ None
    window = wishes.get("period")
    if wishes.get("date_undecided"):
        await _ask_which_day_in_period(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            said=_said_besides_day(
                wished_time=wishes.get("time") or (None if window else shown["start"]),
                practitioner_id=practitioner_id,
                minutes=minutes,
                menu_change=menu_change,
                window=window,
            ),
        )
        return True
    target_date = _parse_iso_date(wishes.get("date") or shown["date"])
    if target_date is None:
        return False

    if window or (wishes.keys() == {"date"} and _ASKS_ABOUT_OPENINGS.search(text or "")):
        # 時間帯だけ（P34 の A11）・日の空きの質問（A35）は、その日の空きから候補
        if not await _offer_change_day(
            db,
            reservation=reservation,
            target_date=target_date,
            user_id=user_id,
            reply_token=reply_token,
            patient_message=text,
            preferred_practitioner_id=practitioner_id,
            duration_minutes=minutes,
            menu_change=menu_change,
            window_start_min=window[0] if window else None,
            window_end_min=window[1] if window else None,
        ):
            about = "のそのお時間帯" if window else ""
            await _ask_change_item(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                lead=f"恐れ入ります、{_format_date_with_weekday_jp(target_date)}{about}は空きがございません。",
            )
        return True
    named = wishes.get("practitioner")
    if named is not None and target_date == now_jst().date():
        found = await build_same_day_candidates(
            db,
            target_date,
            time(9, 0),
            minutes,
            preferred_practitioner_id=named.id,
            max_results=_MAX_CHOICE_BUTTONS * 4,
            preferred_first=True,
            exclude_reservation_id=reservation.id,
        )
        if not any(candidate.to_dict().get("practitioner_id") == named.id for candidate in found):
            # 今日のうちに、言われた担当の枠が無い。だれの枠が無いかを伝え、明日以降は案内しない（正解 D14・CD53）。
            # 取れなかった変更先は残す（続けて「30分でも」と言われたときの起点・正解 F13・CD54）
            asked_time = time.fromisoformat(str(wishes.get("time") or shown["start"])[:5])
            await _keep_change_going(
                db,
                user_id=user_id,
                reservation=reservation,
                wanted=await _change_wanted(db, target_date, asked_time, named.id, minutes),
            )
            plan = ReplyPlan(
                facts=[f"本日は{named.name}のご案内できる枠がございません。"],
                ask="ほかのお時間をご希望でしたら、お知らせください。",
                ask_about="ほかのお時間",
                keep=["本日", named.name],
            )
            autopilot_log.note("plan", form="change_no_slot_today_named", plan=plan)
            if reply_token:
                await reply_to_line(reply_token, await _polished_from_plan(plan))
            return True
    await _complete_autopilot_reschedule(
        db,
        reservation=reservation,
        desired_date=target_date.isoformat(),
        desired_time=wishes.get("time") or shown["start"],
        user_id=user_id,
        reply_token=reply_token,
        patient_message=text,
        preferred_practitioner_id=practitioner_id,
        duration_minutes=minutes,
        menu_change=menu_change,
    )
    return True


async def _menu_change_applied(db: AsyncSession, reservation: Reservation | None, menu_change: dict) -> bool:
    """もうそのメニューになっているか（返事の前に落ちて、同じ「はい」を処理し直すとき、備考と通知を重ねない）。"""
    if reservation is None:
        return False
    if menu_change["kind"] == "consult":
        return reservation.menu_id is None and reservation.color_id == await _consult_color_id(db)
    menu = menu_change.get("menu")
    return menu is not None and (reservation.menu_id, reservation.color_id) == (menu.id, menu.color_id)


async def _apply_confirmed_menu_change(
    db: AsyncSession, reservation_id: int, menu_change: dict, *, patient_id: int
) -> None:
    """確認できたメニューの変更を予約へ入れる。色はメニューの色、「相談したい」は相談の色（正解 C10・C11）。"""
    menu = menu_change.get("menu")
    if menu_change["kind"] == "consult":
        await change_reservation_menu(
            db, reservation_id, None, await _consult_color_id(db), label=_CONSULT_MENU_LABEL, patient_id=patient_id
        )
    elif menu is not None:
        await change_reservation_menu(
            db, reservation_id, menu.id, menu.color_id, label=menu.name, patient_id=patient_id
        )


def _reservation_minutes(reservation: Reservation) -> int:
    return int((reservation.end_time - reservation.start_time).total_seconds() // 60)


async def _offer_change_candidates(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    candidates: list[dict],
    patient_message: str,
    unavailable_note: str | None = None,
    lead_note: str | None = None,
    requested_date: date | None = None,
    duration_minutes: int | None = None,
    menu_change: dict | None = None,
    wanted: dict | None = None,
    show_minutes: bool = False,
    own_booking: dict | None = None,
    searched_practitioner_id: int | None = None,
    fit_note: str | None = None,
    fit_scope: str = "",
    other_day: bool = False,
) -> offered_slots.Offer:
    """変更先の候補を、新しい予約と同じ置き場とボタンで出す（案内した枠と予約が食い違わないように＝正解 D8）。

    候補は表示順のまま1か所（autopilot_offer）へ保存し、ボタン（押した番号）で選ばせる。
    以前は変更用の別の置き場（autopilot_change_offered_slots）に入れ、番号は本文中の
    1桁を拾っていたため、提示と選択が食い違いうる作りのままだった（9/8 に「次に直す筆頭」）。
    施術時間を変える変更なら、候補はその長さ。メニューの切り替え（保険診療→保険延長）も一緒に覚えておく。

    wanted は、取れなかった変更先（日・時刻・担当・分数）。「30分でもだめですか？」と言われたときの起点になる
    （正解 F13・CD54）。「もっと早く」「午後に」から出した候補には付けない（今の予約の施術時間の話のまま）。
    show_minutes は、候補ごとに施術時間（分）をはっきり案内する（分数が候補ごとに違うとき・正解 F13・D17）。
    own_booking は、動かし先が別のご自身の予約と重なるときの一文（_own_booking_notice）。
    searched_practitioner_id は、この候補を探した担当（言わなければ wanted の担当、無ければ今の予約の担当）。
    「空きがございませんでした」と言うのはこの担当のことだけ。探していない担当まで空きが無いと言うと、事実と違う（正解 D9・D14）。
    """
    offer = offered_slots.new_offer(candidates, duration_minutes or _reservation_minutes(reservation))
    await merge_user_draft(
        db,
        user_id,
        {
            **offer.to_draft(),
            "autopilot_change_reservation_id": reservation.id,
            "autopilot_change_picked": False,
            **({_CHANGE_WANTED_KEY: wanted} if wanted else {}),
            **_menu_change_draft(menu_change),
        },
        drop=_CHANGE_PENDING_KEYS,
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")
    searched_id = searched_practitioner_id or (wanted or {}).get("practitioner_id") or reservation.practitioner_id
    searched = await db.get(Practitioner, searched_id) if searched_id else None
    context: dict = {
        "alternatives": offer.candidates,
        "purpose": "予約変更",
        "patient_message": patient_message,
    }
    if show_minutes:
        context["show_minutes"] = True
    if own_booking:
        context.update(own_booking)
    if unavailable_note:
        context["unavailable_note"] = unavailable_note
    if lead_note:
        context["lead_note"] = lead_note
    if fit_note:
        context["fit_note"] = fit_note
        context["fit_scope"] = fit_scope
        context["fit_keep"] = shorten_offer.only_short_keep(fit_note)
        context["other_day"] = other_day
    if requested_date:
        context["requested_date"] = _format_date_with_weekday_jp(requested_date)
    if searched and searched.name:
        context.update(
            _preferred_practitioner_context(
                {"practitioner_id": searched.id, "practitioner_name": searched.name},
                offer.candidates,
            )
        )
    await _reply_offer(reply_token, offer, await _compose_autopilot_reply("offer_alternatives", context))
    return offer


async def _reoffer_change_after_lead_passed(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation_id: int,
    patient_id: int,
    wanted_start: datetime,
    duration_minutes: int,
    practitioner_id: int,
    menu_change: dict | None,
    text: str,
) -> None:
    """変更の「はい」が届いたとき、動かし先の今日の開始がもう過ぎていた・近すぎた。予約は今のまま、新しい最早から案内し直す。

    案内し直すのは、確認に出していた変更そのもの（担当・施術時間・メニュー。正解 原則1：言われた希望を捨てない）。
    今の予約の中身で探し直すと、頼まれた担当・分数・メニューが消える。別の担当への変更なら、その担当の枠だけ（正解 F2）。
    """
    reservation = await _find_owned_cancellable_reservation(db, patient_id, reservation_id)
    if reservation is None:
        await clear_user_draft(db, user_id)
        await set_user_mode(db, user_id, "idle")
        if reply_token:
            await reply_to_line(reply_token, "対象のご予約が見つかりませんでした。お手数ですがもう一度お知らせください。")
        return
    target_date = wanted_start.date()
    asked_id = (await _change_said(db, user_id, reservation)).practitioner_id
    only_preferred = practitioner_id == asked_id or practitioner_id != reservation.practitioner_id
    await _remember_change_contents(
        db,
        user_id=user_id,
        reservation=reservation,
        practitioner_id=practitioner_id if only_preferred else None,
        minutes=duration_minutes,
        menu_change=menu_change,
    )
    scored = await build_same_day_candidates(
        db,
        target_date,
        time(9, 0),
        duration_minutes,
        preferred_practitioner_id=practitioner_id,
        max_results=_MAX_CHOICE_BUTTONS,
        preferred_first=True,
        only_preferred=only_preferred,
        exclude_reservation_id=reservation.id,
    )
    # 取れなかった変更先。続けて「30分でもだめですか？」と言われたときの起点（正解 F13・CD54）
    wanted = await _change_wanted(db, target_date, wanted_start.time(), practitioner_id, duration_minutes)
    if not scored and only_preferred:
        who = wanted.get("practitioner_name") or "ご希望の担当"
        await _ask_change_item(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            lead=f"{_LEAD_PASSED_NOTE}本日は{who}が{duration_minutes}分でご案内できる枠がございません。申し訳ございません。",
            lead_keep=("本日", who, f"{duration_minutes}分"),
            # この返事でおわびする。続く「やっぱり明日」で、おわびを重ねない（CD50）
            wanted={**wanted, "apologized": True},
        )
        return
    if not scored:
        # 今日のうちに無ければ、おわびして何日かを聞く（CD29・CD46）
        await _reply_no_change_slot_today(
            db, user_id=user_id, reply_token=reply_token, reservation=reservation, wanted=wanted, lead=_LEAD_PASSED_NOTE
        )
        return
    await _offer_change_candidates(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        # shortened=False：短くした候補ではない（short_label は、この値があるときだけボタンに分数を出す）
        candidates=[
            {**candidate.to_dict(), "duration_minutes": duration_minutes, "shortened": False} for candidate in scored
        ],
        patient_message=text,
        lead_note=_LEAD_PASSED_NOTE,
        duration_minutes=duration_minutes,
        menu_change=menu_change,
        wanted=wanted,
        show_minutes=True,
        searched_practitioner_id=practitioner_id,
    )


async def _answer_change_not_done(
    db: AsyncSession,
    *,
    error: Exception,
    step: str,
    moved: bool,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    reservation_id: int,
    practitioner_id: int,
    start_dt: datetime | None,
    end_dt: datetime | None,
    menu_change: dict | None,
    text: str,
    parsed_intent: dict | None,
) -> None:
    """変更の「はい」に対して、予約を動かせなかった・最後まで変えられなかった（正解 原則1・D14・D15・F2）。

    以前はどの失敗にも「先ほどご希望の枠が埋まってしまいました」とだけ返し、何が空いていないかも近い空きも
    伝えていなかった（2026-12-20 の通しのテスト J40。同じ場面の新しい予約＝J39 は候補を出していた）。

    枠の話の前に、その予約の今の姿を読み直す。「はい」と同時にスタッフが取り消した・動かしたのなら、枠が取れても
    取れなくても、まずそのことを伝える（正解 B1・Q35・CD88）。

    Claude Code が決めたこと（根拠 D9：事実でない理由を書かない／I1・I3：進められないときはやり直しの案内）。失敗の中身で分ける：
      - 枠が取れない（step="move" の 4xx。別の予約・スタッフの止め・休み・営業時間の外）→ 近い候補を出す
      - 動かす予約がもう無い（スタッフの側で取り消した・消した・もう始まった）→ 予約が見つからないと伝える
      - 日時は動いたあとで、メニューの切り替えだけ失敗した → 日時が変わったことと、メニューは医院で確認することを伝える（D9）
      - それ以外（プログラムの誤り・控えの日時が読めない・メニューの切り替え）→ 枠の話はせず、やり直しの案内と通知
    例外の文（detail）には別の患者さんの名前や止めの理由が入るので、返事にも通知にも写さない（CD22）。
    """
    if step == "move" and isinstance(error, HTTPException) and error.status_code < 500:
        current = await db.get(Reservation, reservation_id, populate_existing=True)
        if current is not None and current.status in _GONE_STATUSES:
            await _reply_reservation_gone(db, user_id=user_id, reply_token=reply_token, reservation=current)
            return
        reservation = await _find_owned_cancellable_reservation(db, patient.id, reservation_id)
        if reservation is not None and await _reconfirm_change_if_staff_edited(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            draft=(await get_user_state(db, user_id)).get("draft") or {},
            text=text,
        ):
            return
        if reservation is None:
            await clear_user_draft(db, user_id)
            await set_user_mode(db, user_id, "idle")
            if reply_token:
                await reply_to_line(reply_token, "対象のご予約が見つかりませんでした。お手数ですがもう一度お知らせください。")
            return
        wanted_start = start_dt.astimezone(JST)
        asked_id = (await _change_said(db, user_id, reservation)).practitioner_id
        await _offer_change_alternatives(
            db,
            reservation=reservation,
            target_date=wanted_start.date(),
            desired_time=wanted_start.time().replace(second=0, microsecond=0),
            user_id=user_id,
            reply_token=reply_token,
            patient_message=text,
            preferred_practitioner_id=practitioner_id,
            duration_minutes=int((end_dt - start_dt).total_seconds() // 60),
            menu_change=menu_change,
            # 本人が担当を名指ししていたなら、その担当の枠だけ（ほかの担当の枠を黙って混ぜない・F2・CD48）
            only_preferred=practitioner_id == asked_id or practitioner_id != reservation.practitioner_id,
            at_confirm=True,
        )
        return

    reason = f"{error.status_code}" if isinstance(error, HTTPException) else type(error).__name__
    what = {
        "read": "確認中の日時を読めない・予約は変更前のまま",
        "move": "予約を動かす処理の誤り・予約は変更前のまま",
        "menu": f"メニューの切り替えの誤り・日時は{'変更済み' if moved else '変更なし'}",
    }[step]
    logger.error("LINE autopilot change failed at %s (%s): reservation=%s", step, reason, reservation_id)
    if step == "menu" and moved:
        await _reply_moved_without_menu(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation_id=reservation_id,
            practitioner_id=practitioner_id,
            start_dt=start_dt,
            end_dt=end_dt,
            notification=f"LINE予約変更を完了できず（{what}・{reason}）: 予約#{reservation_id} {patient.name}様",
        )
        return
    await _handoff_autopilot_to_human(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=patient,
        text=text,
        parsed_intent=parsed_intent,
        notification=f"LINE予約変更を完了できず（{what}・{reason}）: 予約#{reservation_id} {patient.name}様",
    )


async def _reply_moved_without_menu(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation_id: int,
    practitioner_id: int,
    start_dt: datetime,
    end_dt: datetime,
    notification: str,
) -> None:
    """日時は変わったが、メニューの切り替えだけできなかった。変わったことと、まだのことを、そのまま伝える（正解 D9）。

    「最初からやり直してください」と返すと、もう動いた日時を、患者さんは変わっていないと受け取る。スタッフへの知らせは残す。
    """
    name = await _name_of_practitioner(db, practitioner_id)
    detail, keep = _slot_detail(start_dt, end_dt, name)
    await create_notification(db, "line_manual_mode", f"{notification}（患者へ日時の変更と、メニューは医院で確認することを送信）")
    await clear_user_draft(db, user_id)
    await remember_completed_booking(
        db,
        user_id,
        {
            "date": start_dt.strftime("%Y/%m/%d"),
            "start": start_dt.strftime("%H:%M"),
            "end": end_dt.strftime("%H:%M"),
            "practitioner": name or "担当者",
        },
    )
    await set_user_mode(db, user_id, "idle")
    await _remember_last_done(db, user_id, "changed", reservation_id)
    plan = ReplyPlan(
        facts=[
            f"ご予約の日時を、{detail}に変更いたしました。",
            "恐れ入ります、メニューのご変更はまだできておりません。医院で確認いたします。",
        ],
        keep=[*keep, "変更いたしました", "メニュー", "医院で確認"],
    )
    autopilot_log.note("plan", form="change_moved_without_menu", plan=plan)
    if reply_token:
        await reply_to_line(
            reply_token, _with_one_person_note(await _polished_from_plan(plan), always=True, at_end=True)
        )


async def _reply_change_day_closed(
    db: AsyncSession,
    *,
    reservation: Reservation,
    target_date: date,
    user_id: str,
    reply_token: str | None,
    text: str,
    desired_time: time | None = None,
) -> bool:
    """変更先の日が休診日なら、休診日と伝えて日時待ちに戻し、True を返す（正解 X7・B1・Q27）。

    担当が空いていないのでも、枠が埋まったのでもない（D9）。最初に頼まれた所でも、確認のあとに休診になった所でも同じ。
    休診日と伝えたことと、一緒に言われた時刻（desired_time）を覚えておく。次に日にちだけ言われたら、その時刻で探す（CD82。
    一緒に言われた時刻も残すのは Claude Code が決めたこと。新しい予約の途中では、前から残している）。
    """
    try:
        hours = await get_business_hours_for_date(db, target_date)
    except Exception as error:  # noqa: BLE001 - 調べられないときは会話を止めない（_reply_if_closed_day と同じ）
        logger.warning("business hours lookup failed for %s: %s", target_date, error)
        return False
    if hours.is_open:
        return False
    await _keep_change_going(db, user_id=user_id, reservation=reservation)
    said = await _change_said(db, user_id, reservation)
    asked = desired_time.strftime("%H:%M") if desired_time else None
    await _save_change_said(db, user_id, replace(said, closed_day=target_date.isoformat(), time=asked))
    if reply_token:
        await reply_to_line(reply_token, await _closed_day_reply(db, target_date, hours.label, text))
    return True


_GONE_STATUSES = frozenset({"CANCELLED", "REJECTED", "EXPIRED"})


def _no_longer_available(start: datetime, what: str) -> str:
    """確認を出してから「はい」が届くまでの間に、その枠を取れなくなっていたときの一言。what は「ご予約」「ご変更」。

    取れなかった理由は、ほかの予約とも、スタッフが止めた時間とも限らない。どちらでも事実のとおりになる
    「承れなくなりました」と伝え、「空きがなくなりました」「埋まりました」とは言わない（D9・CD25・CD29・CD88）。
    """
    return (
        f"申し訳ございません、ご確認の間に、{_format_date_with_weekday_jp(start.date())} {start:%H:%M}〜の"
        f"{what}を承れなくなりました。"
    )


async def _reoffer_near_taken_slot(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    start_dt: datetime,
    end_dt: datetime,
    practitioner_id: int,
    practitioner_name: str | None,
    menu_name: str | None,
    text: str,
    parsed_intent: dict | None,
) -> None:
    """新しい予約の「はい」が届いたとき、その枠が取れなかった。予約は作らず、近い空きをボタンで出す（原則1・D15）。

    取れなかった理由は言い切らない（_no_longer_available）。
    本人のご予約がその時間に入っていたとき（電話で承ったなど）：
    - いま答えたのと同じ枠（日時・担当）なら、もう取れているので、別の枠を勧めず承っていることを伝える（Q35）
    - 違う枠なら、新しいご予約は取っていないことと、そのご予約を伝えて、重ならない候補を出す（_own_booking_notice）
    """
    patient = await _find_line_patient(db, user_id)
    if request_id:
        await update_request(db, request_id, line_user_id=user_id, status="alternatives_sent")
    own = await find_own_bookings_in_the_way(db, start_dt, end_dt, patient_id=patient.id if patient else None)
    if any(
        r.status == "CONFIRMED" and (r.start_time, r.end_time, r.practitioner_id) == (start_dt, end_dt, practitioner_id)
        for r in own
    ):
        name = practitioner_name or await _name_of_practitioner(db, practitioner_id)
        await clear_user_draft(db, user_id)
        await set_user_mode(db, user_id, "idle")
        if reply_token:
            await reply_to_line(
                reply_token,
                f"{_slot_detail(start_dt, end_dt, name)[0]}のご予約をすでに承っております。"
                "お時間が重なるため、新しいご予約はお取りしておりません。",
            )
        return
    state = await get_user_state(db, user_id)
    start = start_dt.astimezone(JST)
    _say_before_reply(
        "恐れ入ります、新しいご予約はお取りしておりません。"
        if own
        else _no_longer_available(start, "ご予約")
    )
    await _offer_booking_near_time(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        patient=patient,
        draft={
            **(state.get("draft") or {}),
            "practitioner_id": practitioner_id,
            "practitioner_name": practitioner_name,
            "menu_name": menu_name,
            "duration_minutes": int((end_dt - start_dt).total_seconds() // 60),
        },
        target_date=start.date(),
        desired_time=start.time().replace(second=0, microsecond=0),
        text=text,
        parsed_intent=parsed_intent,
    )


async def _reply_reservation_gone(
    db: AsyncSession, *, user_id: str, reply_token: str | None, reservation: Reservation
) -> None:
    """変更の途中で、その予約が院の側で取り消されていた。動かさず、そのことと今のご予約を伝えて終える（B1・Q35）。"""
    facts = [
        f"恐れ入ります、{_reservation_stamp(reservation)}のご予約はすでにキャンセルされております。",
        *await _other_reservations_fact(db, reservation.patient_id, reservation.id),
        "改めてご用件をお知らせください。",
    ]
    await clear_user_draft(db, user_id)
    await set_user_mode(db, user_id, "idle")
    if reply_token:
        await reply_to_line(reply_token, "\n".join(facts))


async def _offer_change_alternatives(
    db: AsyncSession,
    *,
    reservation: Reservation,
    target_date: date,
    desired_time: time,
    user_id: str,
    reply_token: str | None,
    patient_message: str,
    preferred_practitioner_id: int | None,
    duration_minutes: int | None = None,
    menu_change: dict | None = None,
    only_preferred: bool = False,
    at_confirm: bool = False,
) -> bool:
    """言われた時刻がその担当で空いていないとき、前後1時間くらいの空きを候補にする（正解 D10・F2）。

    近くに無ければ、その日の空きを出す。それも無ければ空いていないことを伝える。
    担当を名指しされたとき（only_preferred）は、その担当の枠だけ。ほかの担当の枠は混ぜない（CD48）。

    at_confirm は、変更の確認に「はい」と答えた時点で動かし先が取れなかったとき（正解 原則1・D14・D15）。
    Claude Code が決めたこと：確認まで進んだ施術時間のまま探し直したと分かるように、文とボタンに分数を出す
    （根拠 CD47：ボタンに開始・担当・分数が見える）。取れなかった枠そのものは、候補に出さない。
    """
    await _remember_change_contents(
        db,
        user_id=user_id,
        reservation=reservation,
        practitioner_id=preferred_practitioner_id if only_preferred else None,
        minutes=duration_minutes,
        menu_change=menu_change,
    )
    duration = int(duration_minutes or _reservation_minutes(reservation))
    desired = desired_time.hour * 60 + desired_time.minute
    if await _reply_change_day_closed(
        db,
        reservation=reservation,
        target_date=target_date,
        user_id=user_id,
        reply_token=reply_token,
        text=patient_message,
        desired_time=desired_time,
    ):
        return False
    if at_confirm:
        _REPLY_ACK.set(_no_longer_available(datetime.combine(target_date, desired_time), "ご変更"))

    def _keep(found: list) -> list[dict]:
        rows = [candidate.to_dict() for candidate in found]
        if at_confirm:
            refused = (desired_time.strftime("%H:%M"), preferred_practitioner_id)
            rows = [
                # shortened=False：短くした候補ではない（short_label は、この値があるときだけボタンに分数を出す）
                {**row, "duration_minutes": duration, "shortened": False}
                for row in rows
                if (row.get("start"), row.get("practitioner_id")) != refused
            ]
        return rows[:_MAX_CHOICE_BUTTONS]

    # 探す側が、言われた時刻に近い順に選ぶ（D10）。多めに探して先頭の3つを取ると、朝の枠から並んでしまう
    search_size = _MAX_CHOICE_BUTTONS + (1 if at_confirm else 0)  # 取れなかった枠を除いても3つ残るように
    only_preferred = bool(only_preferred and preferred_practitioner_id)
    candidates = _keep(
        await build_same_day_candidates(
            db,
            target_date,
            desired_time,
            duration,
            preferred_practitioner_id=preferred_practitioner_id,
            window_start_min=max(desired - 60, 0),
            window_end_min=desired + 60 + duration,
            max_results=search_size,
            preferred_first=True,
            only_preferred=only_preferred,
            exclude_reservation_id=reservation.id,
        )
    )
    if not candidates:
        candidates = _keep(
            await build_same_day_candidates(
                db,
                target_date,
                desired_time,
                duration,
                preferred_practitioner_id=preferred_practitioner_id,
                max_results=search_size,
                preferred_first=True,
                only_preferred=only_preferred,
                exclude_reservation_id=reservation.id,
            )
        )
    wanted = await _change_wanted(
        db, target_date, desired_time, preferred_practitioner_id or reservation.practitioner_id, duration
    )
    # 言われた時刻が今日の15分後より前なら、空いていないのではなく受けられない時刻（正解 A11・CD25）。
    # 「はい」の時点では、近すぎるかどうかは先に確かめてある（SameDayLeadError）。ここへ来るのは空いていないとき
    lead_note = (
        None if at_confirm
        else _lead_note(target_date, desired_time, current_start=reservation.start_time.astimezone(JST))
    )
    stamp = f"{_format_date_with_weekday_jp(target_date)} {desired_time.strftime('%H:%M')}"
    if not at_confirm and await _offer_change_short_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        target_date=target_date,
        practitioner_id=preferred_practitioner_id,
        named=only_preferred,
        duration=duration,
        # 言われた時刻に入れる別の担当を先に残す
        others=sorted(
            _unlike_current(reservation, target_date, duration, candidates),
            key=lambda row: row["start"] != desired_time.strftime("%H:%M"),
        ),
        text=patient_message,
        menu_change=menu_change,
        lead_note=lead_note,
        wanted=wanted,
    ):
        return False
    gone_minutes = await _minutes_without_opening(
        db, user_id, target_date=target_date, practitioner_id=preferred_practitioner_id or reservation.practitioner_id
    )
    if gone_minutes and not candidates and target_date != now_jst().date():
        # 短い枠を案内したあとで、元の施術時間を言い直された。短い枠は空いているので「空きがございません」と
        # 言い切らず、何分の空きが無いかを伝えて、日時を聞き直す（CD24・CD46）
        label = _format_date_with_weekday_jp(target_date)
        who = wanted.get("practitioner_name") or "ご希望の担当"
        await _ask_change_item(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            lead=f"恐れ入ります、{label}は{who}の{gone_minutes}分の空きがございません。",
            lead_keep=(label, who, f"{gone_minutes}分"),
            wanted=wanted,
        )
        return False
    if not candidates and only_preferred:
        # 頼まれた担当の枠がその日に無い。何時が・誰が・何分では空いていないかを伝える（D14）。もっと短ければ入ることが
        # あるので、分数を書かずに「空きがございません」と言い切らない（D9・CD39）。元の担当の枠は出さない（F2・CD53）
        who = wanted.get("practitioner_name") or "ご希望の担当"
        gone = f"{who}が{duration}分でご案内できる枠"
        await _ask_change_item(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            lead=(
                f"{lead_note}恐れ入ります、同じ日に{gone}がございません。"
                if lead_note
                else f"恐れ入ります、{stamp}〜は{who}の空きがございません。同じ日に{gone}もございません。"
            ),
            lead_keep=(stamp, who, f"{duration}分"),
            wanted=wanted,
        )
        return False
    if not candidates and target_date == now_jst().date():
        # 今日はもう案内できる枠が無い。「直前に埋まりました」ではなく事実のとおり伝え、明日以降は案内しない（CD53・D18）
        await _reply_no_change_slot_today(db, user_id=user_id, reply_token=reply_token, reservation=reservation, wanted=wanted)
        return False
    if not candidates:
        # 取れなかった変更先は残す（続けて「30分でも」と言われたときの起点・正解 F13）
        await _keep_change_going(db, user_id=user_id, reservation=reservation, wanted=wanted)
        # その日に出せる枠が1つも無い。何時が・誰が空いていないかを伝えて、日時を聞き直す（D14・F12）。
        # 「埋まった」とは言わない（スタッフの止めのこともある・D9）
        plan = ReplyPlan(
            facts=[
                f"{stamp}〜は{await _practitioner_label(db, preferred_practitioner_id)}空きがございません。",
                f"同じ日に{duration}分でご案内できる枠もございません。申し訳ございません。",
            ],
            ask="ほかのご希望の日時を教えていただけますか？",
            ask_about="日時",
            keep=[term for term in (stamp, wanted.get("practitioner_name"), "空きがございません", "日時") if term],
        )
        autopilot_log.note("plan", form="change_no_slot_that_day", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return False
    await _offer_change_candidates(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        candidates=candidates,
        patient_message=patient_message,
        unavailable_note=(
            None
            if lead_note
            else f"{stamp}〜は{await _practitioner_label(db, preferred_practitioner_id)}空きがございません。"
        ),
        lead_note=lead_note,
        duration_minutes=duration,
        menu_change=menu_change,
        wanted=wanted,
        show_minutes=at_confirm,
        searched_practitioner_id=preferred_practitioner_id,
    )
    return True


async def _keep_change_going(
    db: AsyncSession, *, user_id: str, reservation: Reservation, wanted: dict | None = None
) -> None:
    """変更の話のまま、日時待ちに戻す（今の予約はそのまま）。取れなかった確認・古い候補は捨てる。"""
    await merge_user_draft(
        db,
        user_id,
        {
            "autopilot_change_reservation_id": reservation.id,
            **({_CHANGE_WANTED_KEY: wanted} if wanted else {}),
        },
        drop=_CHANGE_PENDING_KEYS + (offered_slots.DRAFT_KEY,),
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")


async def _offer_change_beside_own_booking(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    own_booking: dict,
    target_date: date,
    desired_time: time,
    practitioner_id: int | None,
    only_preferred: bool,
    duration_minutes: int,
    menu_change: dict | None,
    patient_message: str,
) -> bool:
    """変更の動かし先が、患者さんの別のご予約と重なる。動かさず、そのご予約を伝えて、重ならない近い候補をボタンで出す。

    前後1時間くらい→その日全体の順に探すのは、空いていない時刻を言われたときと同じ（正解 D10・F2）。
    その日にほかの枠が無ければ、今日なら何日かを、ほかの日なら変えたい所を聞く。候補を出したら True。
    """
    desired = desired_time.hour * 60 + desired_time.minute
    scored: list = []
    for window in (
        {"window_start_min": max(desired - 60, 0), "window_end_min": desired + 60 + duration_minutes},
        {},
    ):
        scored = await build_same_day_candidates(
            db,
            target_date,
            desired_time,
            duration_minutes,
            preferred_practitioner_id=practitioner_id,
            max_results=_MAX_CHOICE_BUTTONS,
            preferred_first=True,
            # 担当を名指しされたときは、その担当の枠だけ（CD48）
            only_preferred=only_preferred,
            exclude_reservation_id=reservation.id,
            **window,
        )
        if scored:
            break
    wanted = await _change_wanted(db, target_date, desired_time, practitioner_id, duration_minutes)
    if scored:
        await _offer_change_candidates(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            candidates=[candidate.to_dict() for candidate in scored],
            patient_message=patient_message,
            own_booking=own_booking,
            duration_minutes=duration_minutes,
            menu_change=menu_change,
            wanted=wanted,
        )
        return True
    _say_before_reply(own_booking["own_booking_note"])
    if target_date == now_jst().date():
        await _reply_no_change_slot_today(db, user_id=user_id, reply_token=reply_token, reservation=reservation, wanted=wanted)
        return False
    await _ask_change_item(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        lead=f"恐れ入ります、{_format_date_with_weekday_jp(target_date)}はほかにご案内できる枠がございません。",
    )
    return False


async def _change_wanted(
    db: AsyncSession, target_date: date, desired_time: time, practitioner_id: int | None, minutes: int
) -> dict:
    """取れなかった変更先。「30分でもだめですか？」の起点（正解 F13・CD54）。下書きに残す。"""
    practitioner = await db.get(Practitioner, practitioner_id) if practitioner_id else None
    return {
        "date": target_date.isoformat(),
        "time": desired_time.strftime("%H:%M"),
        "practitioner_id": practitioner_id,
        "practitioner_name": practitioner.name if practitioner else None,
        "minutes": int(minutes),
    }


def _wanted_from(draft: dict | None) -> dict | None:
    """下書きに残した、取れなかった変更先。読めなければ None。"""
    wanted = (draft or {}).get(_CHANGE_WANTED_KEY)
    if not isinstance(wanted, dict):
        return None
    day = _parse_iso_date(wanted.get("date"))
    if day is None or _parse_hhmm(wanted.get("time")) is None:
        return None
    if day < now_jst().date():
        # 前の日から残った古い話。過去の日へ案内しない（Claude Code が決めたこと）
        return None
    return wanted


async def _reply_no_change_slot_today(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    wanted: dict | None,
    lead: str = "",
) -> None:
    """変更先の今日に、案内できる枠が1つも無い（正解 D18・F13・CD46・CD53）。lead は、その前に付ける一言（CD29）。

    「直前に埋まりました」とは言わず（事実と違う）、おわびして何日かを聞く。明日以降の枠・日付は出さない。
    変更の話のまま（今の予約はそのまま）。取れなかった変更先は残す（続けて「30分でも」「やっぱり明日」と言われたとき用）。
    """
    await merge_user_draft(
        db,
        user_id,
        {
            "autopilot_change_reservation_id": reservation.id,
            # この返事でおわびする。続く「今日は無理です」「やっぱり明日」で、おわびを重ねない（CD50）
            **({_CHANGE_WANTED_KEY: {**wanted, "apologized": True}} if wanted else {}),
        },
        drop=_CHANGE_PENDING_KEYS + (offered_slots.DRAFT_KEY,),
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")
    hurry, hurry_keep = await _in_a_hurry_today(db)
    plan = ReplyPlan(
        facts=[f"{lead}本日はご案内できる枠がございません。申し訳ございません。", *hurry],
        ask="何日になさいますか？",
        ask_about="何日",
        keep=["本日", *hurry_keep],
    )
    autopilot_log.note("plan", form="change_no_slot_today", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _reply_no_change_slot_that_day(
    db: AsyncSession, *, user_id: str, reply_token: str | None, reservation: Reservation, target_date: date
) -> None:
    """日だけで言われた変更先に、出せる枠が1つも無い。空きが無いことを伝えてから日時を聞く（正解 D14・F12・D9）。

    担当を頼まれていれば、だれの・何分の枠が無いのかまで書く（CD39・CD48）。止めのこともあるので「埋まった」とは言わない。
    その日の話は続いているので日を覚えておき、次に時刻だけ言われたら同じ日で調べる（E4）。今日なら D18・CD53・CD89 のとおり。
    """
    said = await _change_said(db, user_id, reservation)
    named = await db.get(Practitioner, said.practitioner_id) if said.practitioner_id else None
    minutes = said.effective_minutes or _reservation_minutes(reservation)
    today = target_date == now_jst().date()
    if today and named is None:
        await _reply_no_change_slot_today(db, user_id=user_id, reply_token=reply_token, reservation=reservation, wanted=None)
        return
    if today:
        await _ask_change_item(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            lead=f"恐れ入ります、本日は{named.name}が{minutes}分でご案内できる枠がございません。",
            lead_keep=("本日", named.name, f"{minutes}分"),
        )
        return
    await _keep_change_going(db, user_id=user_id, reservation=reservation)
    await merge_user_draft(db, user_id, {_CHANGE_ASKED_DAY_KEY: target_date.isoformat()})
    day = _format_date_with_weekday_jp(target_date)
    fact = f"{day}は、{named.name if named else ''}{'の' if named else ''}{minutes}分でご案内できる空きがございません。"
    plan = ReplyPlan(
        facts=[fact],
        ask="ほかのご希望の日時を教えていただけますか？",
        ask_about="日時",
        keep=[day, *([named.name] if named else []), f"{minutes}分", "空きがございません", "日時"],
    )
    autopilot_log.note("plan", form="change_no_slot_that_day", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _continue_change_with_wishes(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    draft: dict,
    said: change_draft.Said,
    told: set[str],
    text: str,
    parsed: dict | None,
    named: Practitioner | None,
    stated_minutes: int | None,
) -> bool:
    """日時を言わずに、担当・施術時間・メニューを言い足された・指名を取り下げられた。話していた日時で続ける。受けたら True。

    said は言い足しを入れたあとの内容。どの日時の話かは、今の場面で決まる（正誤表 P30・P31、CD54・F6・F7）：
    - 候補を出しているとき：取れなかった変更先の日時。無ければ候補の日で出し直す（A20・A22・A71）
    - 断ったあとで候補が無いとき：担当・メニューは、今の予約のそこだけを変える（A20・A22）。取れなかった変更先のために
      頼まれた分数・担当は混ぜない。今の担当を名指ししたときは、その担当の話として取れなかった日時を調べる
      （Claude Code が決めたこと。今の予約の日時では何も変わらない＝F8）
    - 施術時間だけは、取れなかった話が無ければ今の予約の日時（CD54）。取れなかった話の短縮は F13 が先に受けている
    - 何時からかを聞いているとき：覚えて、その日の時刻を聞き直す
    """
    released = "released" in told
    if released:
        _say_before_reply(await _say_practitioner_kept(db, reservation, text))
    wanted = _wanted_from(draft)
    offered = _offered_day(draft)
    asked_day = _parse_iso_date(draft.get(_CHANGE_ASKED_DAY_KEY))
    current = reservation.start_time.astimezone(JST)
    when = (current.date().isoformat(), current.strftime("%H:%M"))
    if asked_day is not None and asked_day >= now_jst().date() and not offered:
        day = _day_word(asked_day)
        plan = ReplyPlan(ask=f"{day}は何時からにいたしますか？", ask_about="何時", keep=[day])
        autopilot_log.note("plan", form="change_asks_time_again", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return True
    if offered and not (wanted is None and told == {"minutes"}):
        if wanted is None:
            day = date.fromisoformat(offered)
            if not await _offer_change_day(
                db,
                reservation=reservation,
                target_date=day,
                user_id=user_id,
                reply_token=reply_token,
                patient_message=text,
                **await _change_contents(db, said),
                **_asked_window(reservation, said),
            ):
                await _reply_no_change_slot_that_day(
                    db, user_id=user_id, reply_token=reply_token, reservation=reservation, target_date=day
                )
            return True
        when = (str(wanted["date"])[:10], str(wanted["time"])[:5])
    elif wanted is not None and "practitioner" in told and said.practitioner_id == reservation.practitioner_id:
        when = (str(wanted["date"])[:10], str(wanted["time"])[:5])
    elif released:
        # 候補も出していない。取れなかった日時の話は、今の担当の話として残す（次の「17時は？」はその日・E4）
        if wanted is not None:
            wanted = {
                **wanted,
                **await _change_wanted(
                    db,
                    date.fromisoformat(str(wanted["date"])[:10]),
                    time.fromisoformat(str(wanted["time"])[:5]),
                    reservation.practitioner_id,
                    said.effective_minutes or _reservation_minutes(reservation),
                ),
            }
            await merge_user_draft(db, user_id, {_CHANGE_WANTED_KEY: wanted})
        plan = ReplyPlan(ask="ご希望の日時を教えていただけますか？", ask_about="日時", keep=["日時"])
        autopilot_log.note("plan", form="change_practitioner_kept", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return True
    else:
        # 今の予約の日時の話に戻る。この1通で言われたところだけを、今の予約に足す（正誤表 P26・P31 の A20・A22）
        said, told = await _with_change_wishes(
            db,
            change_draft.Said(reservation_id=reservation.id),
            reservation=reservation,
            draft={},
            text=text,
            parsed=parsed,
            named=named,
            stated_minutes=stated_minutes,
        )
        if not told or (told == {"practitioner"} and said.practitioner_id == reservation.practitioner_id):
            return False  # 今の予約と変わるところが無い
        await _save_change_said(db, user_id, said)
    if when[0] != str((wanted or {}).get("date") or when[0])[:10]:
        said = said.for_another_day()
    await _complete_autopilot_reschedule(
        db,
        reservation=reservation,
        desired_date=when[0],
        desired_time=when[1],
        user_id=user_id,
        reply_token=reply_token,
        patient_message=text,
        **await _change_contents(db, said),
    )
    return True


async def _ask_change_day_again(
    db: AsyncSession, *, user_id: str, reply_token: str | None, said: change_draft.Said
) -> None:
    """日にちを聞いている間に、時刻や担当だけを言われた。覚えて、日にちを聞く（CD82）。今の予約の日へ黙って移さない（E4）。"""
    await _save_change_said(db, user_id, said)
    plan = _day_question_plan(said.time)
    autopilot_log.note("plan", form="change_asks_day_again", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


def _unlike_current(reservation: Reservation, target_date: date, duration: int, candidates: list[dict]) -> list[dict]:
    """今の予約とまったく同じ中身（日・開始・担当・施術時間）を、変更先の候補から除く。選んでも何も変わらない（正解 F8）。"""
    current = reservation.start_time.astimezone(JST)
    same = (current.strftime("%H:%M"), reservation.practitioner_id, _reservation_minutes(reservation))
    if current.date() != target_date:
        return candidates
    return [
        row
        for row in candidates
        if (row.get("start"), row.get("practitioner_id"), int(row.get("duration_minutes") or duration)) != same
    ]


async def _send_change_openings(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    candidates: list[dict],
    duration: int,
    text: str,
    menu_change: dict | None,
    note: str,
    only_short: bool,
    practitioner_id: int,
    scope: str = "",
    lead_note: str | None = None,
    wanted: dict | None = None,
    wanted_minutes: int | None = None,
) -> None:
    """施術時間つきの空き枠を、変更先として案内する。1つだけなら、案内の文が確認を兼ねる（正解 CD35）。

    only_short は、希望の施術時間より短い枠しか無いとき（正解 D23）。その枠を選ぶしかないように読ませない。
    """
    await _remember_short_openings(
        db, user_id, candidates, practitioner_id=practitioner_id, wanted_minutes=wanted_minutes or duration
    )
    if wanted and only_short:
        # この返事でおわびする（D23）。続く「今日は無理です」「やっぱり明日」で、おわびを重ねない（CD50）
        wanted = {**wanted, "apologized": True}
    if len(candidates) > 1:
        await _offer_change_candidates(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            candidates=candidates,
            patient_message=text,
            lead_note=lead_note,
            duration_minutes=duration,
            menu_change=menu_change,
            wanted=wanted,
            show_minutes=True,
            searched_practitioner_id=practitioner_id,
            fit_note=note,
            fit_scope=scope,
            other_day=only_short and str(candidates[0]["date"]) != now_jst().date().isoformat(),
        )
        return
    only = candidates[0]
    day = date.fromisoformat(str(only["date"]))
    await _remember_change_contents(
        db,
        user_id=user_id,
        reservation=reservation,
        minutes=int(only["duration_minutes"]),
        menu_change=menu_change,
        fitted=True,
    )
    _say_before_reply(f"{lead_note or ''}{note}")
    await _propose_change(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        start_dt=datetime.combine(day, _parse_hhmm(only["start"]), tzinfo=JST),
        end_dt=datetime.combine(day, _parse_hhmm(only["end"]), tzinfo=JST),
        practitioner=await db.get(Practitioner, int(only["practitioner_id"])),
        menu_change=menu_change,
        fit=True,
        if_short=only_short,
    )


async def _menu_after_change(db: AsyncSession, reservation: Reservation, menu_change: dict | None) -> Menu | None:
    """変更後のメニュー（切り替えを頼まれていれば、そのメニュー。無ければ今の予約のメニュー）。"""
    asked = (menu_change or {}).get("menu")
    if asked is not None:
        return asked
    return await db.get(Menu, reservation.menu_id) if reservation.menu_id else None


async def _offer_change_short_openings(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    target_date: date,
    practitioner_id: int | None,
    named: bool,
    duration: int,
    others: list[dict],
    text: str,
    menu_change: dict | None,
    window: tuple[int | None, int | None] = (None, None),
    lead_note: str | None = None,
    wanted: dict | None = None,
    outside_current: bool = False,
    agree: bool = False,
) -> bool:
    """変更先の日に、希望の担当の、言われた施術時間の枠が無いとき、いちばん長く取れる空き枠を先頭に案内する（正解 D21）。

    others は、同じ日の別の担当の枠（言われた施術時間のまま）。担当を名指しされていれば混ぜない（CD48）。
    今の予約と同じ日・同じ担当で長くしたいときは、今より長く取れる枠だけを案内する。
    outside_current は「もっと早く／遅く」のとき。今の予約の時間の中に収まる枠（10:00〜11:00 の予約に 10:00〜10:55）は、
    短くなるだけで早くも遅くもならないので外す（正解 F12）。
    agree は、「それしか空いてないの？」と聞かれて出し直すとき（正解 D24）。
    """
    preferred_id = practitioner_id or reservation.practitioner_id
    if any(row.get("practitioner_id") == preferred_id for row in others):
        return False
    if preferred_id and await _refuses_short_openings(
        db, user_id, target_date=target_date, practitioner_id=preferred_id, text=text
    ):
        return False
    now_minutes = _reservation_minutes(reservation)
    same_place = (
        reservation.start_time.astimezone(JST).date() == target_date and preferred_id == reservation.practitioner_id
    )
    found = await _short_openings_of_preferred(
        db,
        target_date=target_date,
        practitioner_id=preferred_id,
        duration=duration,
        menu=await _menu_after_change(db, reservation, menu_change),
        max_results=_MAX_OPENINGS_TO_COMPARE,
        window=window,
        exclude_reservation_id=reservation.id,
        avoid_patient_id=reservation.patient_id,
    )
    openings = _unlike_current(reservation, target_date, duration, found)
    if same_place and duration > now_minutes:
        openings = [row for row in openings if int(row["duration_minutes"]) > now_minutes]
    if same_place and outside_current:
        begins = reservation.start_time.astimezone(JST).strftime("%H:%M")
        ends = reservation.end_time.astimezone(JST).strftime("%H:%M")
        openings = [row for row in openings if row["start"] < begins or row["end"] > ends]
    if not openings:
        return False
    shown = openings[: _MAX_CHOICE_BUTTONS if named or not others else _MAX_CHOICE_BUTTONS - 1]
    rest = [] if named else [{**row, "duration_minutes": duration, "shortened": False} for row in others]
    candidates = [*shown, *rest][:_MAX_CHOICE_BUTTONS]
    scope = _searched_hours(window, outside_current=outside_current)
    await _send_change_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        candidates=candidates,
        duration=duration,
        text=text,
        menu_change=menu_change,
        note=_only_short_openings_note(
            openings,
            day_label=_format_date_with_weekday_jp(target_date),
            practitioner_name=openings[0].get("practitioner_name"),
            scope=scope,
            # 今の予約の時間にも空きがある（動かしても変わらないので出していない）。「15:40から」だけとは言わない
            more=len(openings) < len(found),
            others=candidates[len(shown) :],
            said_before=lead_note or "",
            agree=agree,
        ),
        only_short=True,
        scope=scope,
        practitioner_id=preferred_id,
        lead_note=lead_note,
        wanted=wanted,
    )
    return True


# 「延長できる？」「施術時間って延ばせる？」：開始は今のまま、施術時間だけを長くしたい
_WANTS_TO_EXTEND = re.compile(r"延長|(?:時間|施術)(?:を|も|は|って|の方を)?(?:もう少し|もうちょっと|少し|ちょっと)?(?:延ば|伸ば|のば)")
# 今ある予約の長さの話ではない「延長」：メニューの名前・院の診療時間・料金・延長しない
_EXTENDS_SOMETHING_ELSE = re.compile(
    r"保険延長|(?:診療|営業|受付|受け付け)時間[^。、？?]{0,3}?(?:延長|延ば|伸ば|のば)"
    r"|延長(?:の?(?:料|代|費用)|(?:は|を)?(?:し?ない|しなく|しません|せず|なし|不要))|(?:延ば|伸ば|のば)さ(?:な|ず)"
)


def _extends_own_booking(text: str) -> bool:
    """予約の施術時間を長くしたい言い方か（「明日の予約、延長できますか」「施術時間って延ばせる？」）。"""
    body = _joined_text(text)
    return bool(_WANTS_TO_EXTEND.search(_EXTENDS_SOMETHING_ELSE.sub("", body)))


# 「予約の施術時間を変更したい」：何分にするかは言っていないが、変えたいのは施術時間だけ
_CHANGES_LENGTH = re.compile(r"施術の?時間(?:だけ)?(?:を|の|も|は)?(?:だけ)?(?:変更|変え|かえ)")
_KEEPS_LENGTH = re.compile(r"施術の?時間(?:を|は|も)?(?:そのまま|(?:変更し|変え|かえ)(?:ず|ない|なく))")
_CHANGES_MORE_THAN_LENGTH = re.compile(r"日時|日にち|日程|日付|時刻|担当|先生|施術者|メニュー|\d\s*(?:分|時)")


def _wants_another_length(text: str) -> bool:
    """施術時間だけを変えたいと言っていて、何分かをまだ言っていないか。"""
    body = _joined_text(text)
    return bool(
        _CHANGES_LENGTH.search(body) and not _KEEPS_LENGTH.search(body) and not _CHANGES_MORE_THAN_LENGTH.search(body)
    )


async def _ask_change_minutes(
    db: AsyncSession, *, user_id: str, reply_token: str | None, reservation: Reservation, contents: dict
) -> bool:
    """「施術時間を変更したい」に、何分にするかを聞く（正解 F7 の［施術時間を変更したい］を押したときと同じ）。聞いたら True。

    施術時間が決まっているメニューは False（どこを変えるかを聞く、今までの流れに任せる）。
    """
    menu = await _menu_after_change(db, reservation, contents["menu_change"])
    if menu is not None and not menu.is_duration_variable:
        return False
    await merge_user_draft(
        db,
        user_id,
        {"autopilot_change_reservation_id": reservation.id, _CHANGE_ASKED_KEY: "duration"},
        drop=_CHANGE_PENDING_KEYS,
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(_change_duration_question_plan()))
    return True


async def _answer_longest_for_change(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    draft: dict,
    contents: dict,
    wanted: dict | None,
    text: str,
    parsed: dict | None,
) -> bool:
    """変更の途中の「何分ならいけますか」「できるだけ長く」「延長できますか」に、空きから答える（正解 D22）。答えたら True。

    施術時間は何分かを聞き返し続けない。今の予約の枠も空きに数え、メニューの上限までで、いちばん長く取れる枠を出す。
    延長の話なら、開始は今のままで何分まで取れるかを先に見る。今の予約より長く取れなければ、そのことを伝える。
    施術時間が決まっているメニューは False（今までの流れに任せる）。
    """
    menu = await _menu_after_change(db, reservation, contents["menu_change"])
    limit = await _longest_minutes_for_menu(db, menu)
    if menu is None or not menu.is_duration_variable or limit is None:
        return False
    current = reservation.start_time.astimezone(JST)
    now_minutes = _reservation_minutes(reservation)
    extends = _extends_own_booking(text)
    offered = _offered_day(draft)
    said_day = _parse_iso_date((parsed or {}).get("date")) if _day_said_in(text, parsed) else None
    talked = [draft.get(_CHANGE_ASKED_DAY_KEY), offered, (wanted or {}).get("date")]
    target_date = said_day or next((day for day in map(_parse_iso_date, talked) if day), None) or current.date()
    if extends and said_day is None:
        target_date = current.date()
    if await _reply_change_day_closed(
        db, reservation=reservation, target_date=target_date, user_id=user_id, reply_token=reply_token, text=text
    ):
        return True
    practitioner_id = contents["preferred_practitioner_id"] or reservation.practitioner_id
    if not practitioner_id:
        return False
    label = _format_date_with_weekday_jp(target_date)
    same_place = target_date == current.date() and practitioner_id == reservation.practitioner_id
    search = {
        "max_minutes": limit.minutes,
        "min_minutes": await _shortest_minutes(db, menu),
        "max_results": _MAX_OPENINGS_TO_COMPARE,
        "exclude_reservation_id": reservation.id,
        "avoid_patient_id": reservation.patient_id,
    }
    if extends and target_date == current.date():
        start_min = current.hour * 60 + current.minute
        from_now = await build_longest_openings(db, target_date, int(practitioner_id), window_start_min=start_min, **search)
        here = next((opening for opening in from_now if opening.start_min == start_min), None)
        stamp = f"{current.strftime('%H:%M')}〜"
        if here is not None and here.minutes > now_minutes:
            await _keep_change_going(db, user_id=user_id, reservation=reservation)
            await merge_user_draft(db, user_id, {_CHANGE_ASKED_KEY: "duration"}, drop=(_CHANGE_ASKED_DAY_KEY,))
            question = _change_duration_question_plan()
            plan = replace(
                question,
                facts=[f"{label}{stamp}でしたら、{here.minutes}分までお取りできます。"],
                keep=[*question.keep, stamp, f"{here.minutes}分まで"],
            )
            autopilot_log.note("plan", form="change_extends_up_to", plan=plan)
            if reply_token:
                await reply_to_line(reply_token, await _polished_from_plan(plan))
            return True
    found = await build_longest_openings(db, target_date, int(practitioner_id), **search)
    open_count = len(found)
    if same_place:
        found = [opening for opening in found if opening.minutes > now_minutes]
    if not found:
        practitioner = await db.get(Practitioner, int(practitioner_id))
        who = _teacher(getattr(practitioner, "name", None))
        if not same_place:
            fact = f"{label}の{who}は、ご案内できる空きがございません。"
        else:
            fact = f"{label}の{who}は、今のご予約の{now_minutes}分より長くお取りできる空きがございません。"
        await _keep_change_going(db, user_id=user_id, reservation=reservation)
        await merge_user_draft(db, user_id, {}, drop=(_CHANGE_ASKED_KEY, _CHANGE_ASKED_DAY_KEY))
        plan = ReplyPlan(
            facts=[fact],
            ask="ほかの日、または担当の変更をご希望でしたら、お知らせください。",
            ask_about="ほかの日や担当の変更",
            keep=[term for term in (label, who, "ほかの日", "担当") if term],
        )
        autopilot_log.note("plan", form="change_nothing_longer", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return True
    openings = [opening.to_candidate() for opening in found if opening.minutes == found[0].minutes][:_MAX_CHOICE_BUTTONS]
    if extends and target_date == current.date():
        _say_before_reply(f"{current.strftime('%H:%M')}〜のままでは、{now_minutes}分より長くお取りできません。")
    wanted_minutes = int(contents["duration_minutes"] or now_minutes)
    note = f"{label}の{_teacher(openings[0].get('practitioner_name'))}は、最大{found[0].minutes}分までお取りできます。"
    only_short = found[0].minutes < wanted_minutes
    if only_short:
        # 今の予約（頼まれた施術時間）に足りない日は、短い枠の案内と同じ言い方で事情を伝える（正解 D23）
        note = _only_short_openings_note(
            [opening.to_candidate() for opening in found],
            day_label=label,
            practitioner_name=openings[0].get("practitioner_name"),
            more=len(found) < open_count,
        )
    await _send_change_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        candidates=openings,
        duration=found[0].minutes,
        text=text,
        menu_change=contents["menu_change"],
        note=note,
        only_short=only_short,
        practitioner_id=int(practitioner_id),
        wanted=wanted,
        wanted_minutes=wanted_minutes,
    )
    return True


async def _offer_change_day(
    db: AsyncSession,
    *,
    reservation: Reservation,
    target_date: date,
    user_id: str,
    reply_token: str | None,
    patient_message: str,
    preferred_practitioner_id: int | None = None,
    duration_minutes: int | None = None,
    menu_change: dict | None = None,
    window_start_min: int | None = None,
    window_end_min: int | None = None,
    desired_min: int | None = None,
    outside_current: bool = False,
    agree: bool = False,
) -> bool:
    """日だけ言われた変更。その日の空きを、今の担当の枠を先頭にして候補にする（正解 D2・F2）。

    時間帯（「午後」・今より早い／遅い）を言われたら、その中の枠だけ（正解 F12）。outside_current は「もっと早く／遅く」のとき
    （_offer_change_short_openings へ渡す）。desired_min は候補を並べ始める時刻（言わなければ時間帯の初め）。preferred_practitioner_id は頼まれた担当だけを渡す。渡されたら、その担当の枠だけ（CD48）。
    agree は「それしか空いてないの？」と聞かれて出し直すとき（_offer_change_short_openings へ渡す）。
    """
    await _remember_change_contents(
        db,
        user_id=user_id,
        reservation=reservation,
        practitioner_id=preferred_practitioner_id,
        minutes=duration_minutes,
        menu_change=menu_change,
    )
    if await _refuse_beyond_horizon(
        db,
        user_id=user_id,
        reply_token=reply_token,
        day=target_date,
        reservation=reservation,
        said=_said_besides_day(
            practitioner_id=preferred_practitioner_id,
            minutes=duration_minutes,
            menu_change=menu_change,
            window=(window_start_min, window_end_min),
        ),
    ):
        return True
    if await _reply_change_day_closed(
        db, reservation=reservation, target_date=target_date, user_id=user_id, reply_token=reply_token, text=patient_message
    ):
        return True
    duration = int(duration_minutes or _reservation_minutes(reservation))
    start_min = desired_min if desired_min is not None else window_start_min if window_start_min is not None else 9 * 60
    scored = await build_same_day_candidates(
        db,
        target_date,
        time(min(start_min // 60, 23), start_min % 60),
        duration,
        preferred_practitioner_id=preferred_practitioner_id or reservation.practitioner_id,
        window_start_min=window_start_min,
        window_end_min=window_end_min,
        max_results=_MAX_CHOICE_BUTTONS,
        preferred_first=True,
        only_preferred=preferred_practitioner_id is not None,
        exclude_reservation_id=reservation.id,
    )
    candidates = _unlike_current(reservation, target_date, duration, [candidate.to_dict() for candidate in scored])
    if await _offer_change_short_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        target_date=target_date,
        practitioner_id=preferred_practitioner_id,
        named=preferred_practitioner_id is not None,
        duration=duration,
        others=candidates,
        text=patient_message,
        menu_change=menu_change,
        window=(window_start_min, window_end_min),
        outside_current=outside_current,
        agree=agree,
    ):
        return True
    if not candidates:
        return False
    await _offer_change_candidates(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        candidates=candidates,
        patient_message=patient_message,
        requested_date=target_date,
        duration_minutes=duration,
        menu_change=menu_change,
        searched_practitioner_id=preferred_practitioner_id,
    )
    return True


async def _offer_change_shorter(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    wanted: dict,
    text: str,
    stated_minutes: int | None,
    menu_change: dict | None,
) -> bool:
    """変更先が取れなかったあとの「30分でもだめですか？」（正解 F13・D17・CD53・CD54）。扱ったら True。

    取れなかった変更先の時刻を起点に、その施術時間が収まる枠を探し、日時と施術時間をまとめて変える確認を出す。
    変更先が今日なら D18 と同じく今日のうちだけで探し、明日以降を勝手に案内しない。担当は今の予約のまま
    （別の担当への変更は、患者さんが施術者の変更を言うまで出さない・CD53）。予約は「はい」まで動かさない。
    分数を言われたらその分数、言われない「短くてもよい」は起点から収まる最長（CD36）。
    開始時刻・分数・担当はコードが空きから決める。AI は言い回しだけ。
    """
    target_date = _parse_iso_date(wanted.get("date"))
    wanted_time = _parse_hhmm(wanted.get("time"))
    if target_date is None or wanted_time is None:
        return False
    origin = wanted_time.hour * 60 + wanted_time.minute
    practitioner_id = wanted.get("practitioner_id") or reservation.practitioner_id
    if stated_minutes:
        duration = min_duration = int(stated_minutes)
        allow_shorten = False
    else:
        menu = await db.get(Menu, reservation.menu_id) if reservation.menu_id else None
        if menu is not None and not menu.is_duration_variable:
            return False  # 時間が決まっているメニューは短くできない（今までの動きのまま）
        floor = await get_autopilot_min_duration(db)
        min_duration = effective_menu_min_duration(menu, floor)
        duration = int(wanted.get("minutes") or _reservation_minutes(reservation))
        if min_duration >= duration:
            return False
        allow_shorten = True

    today = now_jst().date()
    if target_date == today:
        options = await build_today_options(
            db,
            target_date,
            origin,
            duration=duration,
            min_minutes=min_duration,
            preferred_practitioner_id=practitioner_id,
            named=True,
            allow_shorten=allow_shorten,
            exclude_reservation_id=reservation.id,
        )
    else:
        options = await build_fit_options(
            db,
            target_date,
            origin,
            base_minutes=duration,
            min_minutes=min_duration,
            preferred_practitioner_id=practitioner_id,
            only_preferred=True,
            exclude_reservation_id=reservation.id,
        )
    if not options:
        if target_date == today:
            await _reply_no_change_slot_today(
                db, user_id=user_id, reply_token=reply_token, reservation=reservation, wanted=wanted
            )
            return True
        await merge_user_draft(
            db,
            user_id,
            {"autopilot_change_reservation_id": reservation.id, _CHANGE_WANTED_KEY: wanted},
            drop=_CHANGE_PENDING_KEYS + (offered_slots.DRAFT_KEY,),
        )
        await set_user_mode(db, user_id, "autopilot_change_datetime")
        label = _format_date_with_weekday_jp(target_date)
        plan = ReplyPlan(
            facts=[f"{label}は{duration}分でお取りできる枠がございません。"],
            ask="ほかの日やお時間をご希望でしたら、お知らせください。",
            ask_about="ほかの",
            keep=[label],
        )
        autopilot_log.note("plan", form="change_no_fit", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return True

    candidates = [option.to_candidate() for option in options]
    await _remember_change_contents(
        db,
        user_id=user_id,
        reservation=reservation,
        minutes=int(candidates[0]["duration_minutes"]),
        menu_change=menu_change,
        fitted=True,
    )
    if len(candidates) == 1:
        # 案内が1つなら、案内の文が確認を兼ねる（CD35）
        only = candidates[0]
        day = date.fromisoformat(str(only["date"]))
        practitioner = await db.get(Practitioner, int(only["practitioner_id"]))
        if practitioner is not None:
            await _propose_change(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                start_dt=datetime.combine(day, _parse_hhmm(only["start"]), tzinfo=JST),
                end_dt=datetime.combine(day, _parse_hhmm(only["end"]), tzinfo=JST),
                practitioner=practitioner,
                menu_change=menu_change,
                fit=True,
            )
            return True
    await _offer_change_candidates(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        candidates=candidates,
        patient_message=text,
        duration_minutes=int(candidates[0]["duration_minutes"]),
        menu_change=menu_change,
        show_minutes=True,
        searched_practitioner_id=practitioner_id,
    )
    return True


async def _turn_change_to_another_day(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    text: str,
    new_day: date,
    new_time: time | None,
    preferred_practitioner_id: int | None,
    apologize: bool = True,
) -> None:
    """今日の変更先が取れなかったあとで、別の日を言われた（正解 D19・CD53・CD49）。変更の話のまま進める。

    今日取れなかったことをおわびして、その日の何時からかを聞く。候補は勝手に出さない。取れなかった今日の時刻・
    出ていた候補・短縮の分数は捨てる。本人が頼んだ担当・施術時間・メニューは残す（CD49・原則1）。日と時刻を一緒に
    言われたら、おわび一言＋その時刻のふだんの確認。おわびは1回。今の予約は「はい」まで動かさない。
    """
    said = replace((await _change_said(db, user_id, reservation)).for_another_day(), time=None, closed_day=None)
    if preferred_practitioner_id:
        said = replace(said, practitioner_id=preferred_practitioner_id)
    await _save_change_said(db, user_id, said)
    if is_beyond_horizon(new_day):
        if apologize:
            _say_before_reply(_CHANGE_TODAY_APOLOGY)
        await _refuse_beyond_horizon(
            db,
            user_id=user_id,
            reply_token=reply_token,
            day=new_day,
            reservation=reservation,
            said=_said_besides_day(wished_time=new_time, practitioner_id=said.practitioner_id),
        )
        return
    await merge_user_draft(
        db,
        user_id,
        {"autopilot_change_reservation_id": reservation.id, _CHANGE_ASKED_DAY_KEY: new_day.isoformat()},
        drop=_CHANGE_PENDING_KEYS + (offered_slots.DRAFT_KEY,),
    )
    await set_user_mode(db, user_id, "autopilot_change_datetime")
    if new_time is None:
        word = _day_word(new_day)
        plan = ReplyPlan(
            facts=[_CHANGE_TODAY_APOLOGY if apologize else "承知いたしました。"],
            ask=f"{word}は何時からにいたしますか？",
            ask_about="何時",
            keep=[word],
        )
        autopilot_log.note("plan", form="change_other_day_after_today", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return
    if apologize:
        _REPLY_ACK.set(_CHANGE_TODAY_APOLOGY)
    await _complete_autopilot_reschedule(
        db,
        reservation=reservation,
        desired_date=new_day.isoformat(),
        desired_time=new_time.strftime("%H:%M"),
        user_id=user_id,
        reply_token=reply_token,
        patient_message=text,
        **await _change_contents(db, said),
    )


def _change_today_refusal(draft: dict, mode: str | None) -> str | None:
    """変更の途中で、変更先が今日の話か（正解 A98・A99 の P30・P31）。今日の話でなければ None。

    "refused"＝今日が取れなかった（おわびはまだ）、"apologized"＝取れなかったとおわびした、"offered"＝今日の枠を案内中。
    """
    today = now_jst().date()
    if mode == "autopilot_change_datetime":
        wanted = _wanted_from(draft)
        if wanted is not None and _parse_iso_date(wanted.get("date")) == today:
            return "apologized" if wanted.get("apologized") else "refused"
        offered = (draft.get(offered_slots.DRAFT_KEY) or {}).get("candidates") or []
        first = offered[0] if offered and isinstance(offered[0], dict) else {}
        return "offered" if wanted is None and _parse_iso_date(first.get("date")) == today else None
    if mode == "autopilot_change_confirm" and not draft.get("autopilot_change_same"):
        start = _parse_iso_datetime(draft.get("autopilot_change_start_time_iso"))
        if start is not None and start.astimezone(JST).date() == today:
            return draft.get(_CHANGE_TODAY_REFUSED_KEY) or "offered"
    return None


def _turns_down_changed_today(text: str, draft: dict, mode: str | None, parsed: dict | None = None) -> bool:
    """変更先が今日のときに、「今日は無理です」「やっぱり明日」と言われたか（関所と受け口の両方が使う。CD53・A99）。"""
    if _BUTTON_ANSWER.get() or _has_cancellation_intent(text) or _CANCEL_WORDS.search(text or ""):
        return False
    refusal = _change_today_refusal(draft, mode)
    if refusal is None:
        return False
    if _declines_today(text):
        return True
    return refusal != "offered" and _other_day_named(text, parsed, now_jst().date()) is not None


async def _handle_changed_today_refusal(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    text: str,
    parsed_intent: dict | None,
    draft: dict,
    mode: str | None,
) -> bool:
    """変更先が今日のときに、別の日を言われた・今日は無理と言われた。受けたら True（正解 D19・A98・A99・CD50・CD51・CD53）。

    変更の話のまま進める。今の予約は「はい」まで動かさない。「今日は無理です」を取消と読まない（AI が取消と読んでも、
    取消の確認より先にここで受ける）。おわびは、今日が取れなかったときに1回だけ（直前におわびしていれば重ねない）。
    """
    if not _turns_down_changed_today(text, draft, mode, parsed_intent):
        return False
    reservation_id = draft.get("autopilot_change_reservation_id")
    reservation = await db.get(Reservation, int(reservation_id)) if reservation_id else None
    if reservation is None:
        return False
    apologize = _change_today_refusal(draft, mode) == "refused"
    new_day = _other_day_named(text, parsed_intent, now_jst().date())
    if new_day is None:
        # 今日をやめる人として、何日かを聞く。今日の別の枠も明日以降の枠も出さない（A99・D18）
        await merge_user_draft(
            db,
            user_id,
            {"autopilot_change_reservation_id": reservation.id, _CHANGE_ASKS_DAY_KEY: True},
            drop=tuple(k for k in _CHANGE_PENDING_KEYS if k != _CHANGE_ASKS_DAY_KEY) + (offered_slots.DRAFT_KEY,),
        )
        await set_user_mode(db, user_id, "autopilot_change_datetime")
        plan = ReplyPlan(
            facts=[_CHANGE_TODAY_APOLOGY if apologize else "承知いたしました。"],
            ask="何日に変更なさいますか？",
            ask_about="何日",
        )
        autopilot_log.note("plan", form="change_today_declined", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return True
    practitioner = None
    if _may_name_practitioner(text, parsed_intent):
        practitioner = await _extract_requested_practitioner(db, text, parsed_intent)
    # 一緒に言われた施術時間・メニュー・指名の取り下げも、ここまでに頼まれた内容に足す（原則1）
    await _take_in_change_wishes(
        db,
        user_id=user_id,
        reservation=reservation,
        draft=draft,
        text=text,
        parsed=parsed_intent,
        named=practitioner,
        stated_minutes=_requested_change_minutes(text, parsed_intent, reservation),
    )
    new_time = _time_said_for_another_day(text, parsed_intent)
    await _turn_change_to_another_day(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        text=text,
        new_day=new_day,
        new_time=new_time,
        preferred_practitioner_id=practitioner.id if practitioner else None,
        apologize=apologize,
    )
    return True


async def _confirm_change_pick(
    db: AsyncSession,
    user_id: str,
    reply_token: str | None,
    *,
    reservation: Reservation,
    offer: offered_slots.Offer,
    index: int,
) -> bool:
    """選ばれた変更先を確認へ回す。どの提示の何番目かも残し、動かす直前に突き合わせる。"""
    picked = offered_slots.picked_record(offer, index)
    if picked is None:
        return False
    start_dt = datetime.combine(date.fromisoformat(str(picked["date"])), time.fromisoformat(str(picked["start"])), tzinfo=JST)
    end_dt = datetime.combine(date.fromisoformat(str(picked["date"])), time.fromisoformat(str(picked["end"])), tzinfo=JST)
    practitioner = await db.get(Practitioner, int(picked["practitioner_id"]))
    if practitioner is None:
        return False
    state = await get_user_state(db, user_id)
    await _propose_change(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        start_dt=start_dt,
        end_dt=end_dt,
        practitioner=practitioner,
        menu_change=await _pending_menu_change(db, state.get("draft") or {}),
        picked=picked,
        announced_at=offer.offered_at,
    )
    return True


def _candidate_minutes(candidate: dict) -> int | None:
    try:
        start, end = (datetime.strptime(str(candidate[key]), "%H:%M") for key in ("start", "end"))
    except (KeyError, ValueError):
        return None
    return int((end - start).total_seconds() // 60)


async def _confirm_repicked(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    mode: str | None,
    draft: dict,
    index: int | None,
    request_id: str | None,
    pressed: bool = False,
) -> bool:
    """確認の途中で、前に出した候補を番号・ボタンで選び直された。その枠で確認をやり直す（正誤表 A28 の P19・P20・P34・P35）。

    予約には触らない。確認している施術時間と違う長さの候補は、選び直しに使わない（確認と違う長さで入れないため・正解 D8・D13。
    Claude Code が決めたこと）。使えないとき・確認中の枠と同じ番号の文のときは False（呼び出した側が、確認への答えとして読む）。
    pressed はボタン。確認中の枠と同じボタンの押し直しでは、同じ確認を出し直す。
    """
    offer = offered_slots.from_draft(draft)
    candidate = offer.at(index) if offer and index else None
    if candidate is None or mode not in {"autopilot_change_confirm", "autopilot_slot_confirm", "autopilot_booking_confirm"}:
        return False
    reservation = None
    if mode == "autopilot_change_confirm":
        picked = draft.get("autopilot_change_picked")
        reservation = await _find_owned_cancellable_reservation(
            db, patient.id, int(draft.get("autopilot_change_reservation_id") or 0)
        )
        if reservation is None:
            return False
        shown = _shown_slot(
            _parse_iso_datetime(draft.get("autopilot_change_start_time_iso")),
            _parse_iso_datetime(draft.get("autopilot_change_end_time_iso")),
            practitioner_id=None,
            menu_id=None,
        ) or _shown_reservation(reservation)
        minutes = shown["duration_minutes"]
    elif mode == "autopilot_slot_confirm":
        picked = draft.get("autopilot_picked_slot")
        minutes = _shown_minutes(draft, mode)
    else:
        picked = None
        asked = await get_request(db, request_id, line_user_id=user_id) if request_id else None
        minutes = (asked or {}).get("duration_minutes")
    from_this_offer = isinstance(picked, dict) and picked.get("offer_id") == offer.offer_id
    if from_this_offer and picked.get("index") == index and not pressed:
        return False
    if not from_this_offer and _candidate_minutes(candidate) != minutes:
        return False
    await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: 0}, request_id)
    if reservation is not None:
        return await _confirm_change_pick(
            db, user_id, reply_token, reservation=reservation, offer=offer, index=index
        )
    await _confirm_picked_slot(
        db, user_id, reply_token, offer=offer, index=index, menu_name=draft.get("menu_name"), request_id=request_id
    )
    return True


async def _begin_change_for(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    reservation: Reservation,
    text: str,
) -> None:
    """変更する予約が決まった。どこを変えるかをボタンで聞く（正解 F7）。

    一覧を出す前に動かす先まで言われていれば、聞き直さずにその変更の確認・候補へ進む（正解 Q02・Q31・X1）。
    選ばれたのがホットペッパーの予約なら、案内だけ（正解 F14・CD62）。
    """
    if is_hotpepper_booking(reservation):
        await _guide_hotpepper_booking(db, user_id=user_id, reply_token=reply_token, reservations=[reservation])
        return
    wish = ((await get_user_state(db, user_id)).get("draft") or {}).get(_CHANGE_WISH_KEY)
    await clear_user_draft(db, user_id)
    if isinstance(wish, dict):
        start = reservation.start_time.astimezone(JST)
        # 一緒に言われた担当・施術時間も反映する（正解 Q14・F6・F10）
        practitioner_id = wish.get("practitioner_id")
        minutes = max(_reservation_minutes(reservation) // 2, 1) if wish.get("half") else wish.get("minutes")
        if wish.get("double"):
            minutes = _reservation_minutes(reservation) * 2
        longest = await _longest_minutes_for_reservation(db, reservation) if minutes else None
        if longest is not None and int(minutes) > longest.minutes:
            # 選んだ予約のメニューの上限より長い。上限を伝えて、ほかに言われた中身だけを進める（正解 Q11・A16）
            if not any(wish.get(key) for key in ("shift", "date", "time", "practitioner_id")):
                await _ask_change_minutes_again(
                    db, user_id=user_id, reply_token=reply_token, reservation=reservation, longest=longest
                )
                return
            _REPLY_ACK.set(longest.note())
            minutes = None
        said = change_draft.Said(reservation_id=reservation.id)
        if wish.get("menu_id") or wish.get("menu_kind"):
            said = await _said_with_menu_wish(
                db,
                reservation,
                said,
                menu=await db.get(Menu, int(wish["menu_id"])) if wish.get("menu_id") else None,
                kind=wish.get("menu_kind"),
                minutes=int(minutes or _reservation_minutes(reservation)),
            ) or said
        conditions = await _change_contents(db, replace(said, practitioner_id=practitioner_id))
        if minutes:
            minutes, menu_change = await _minutes_and_menu_for_change(db, reservation, said, int(minutes))
            conditions |= {"duration_minutes": minutes, "menu_change": menu_change}
        window = tuple(wish.get("window") or (None, None))
        if wish.get("shift"):
            start += timedelta(minutes=int(wish["shift"]))
            wish = {"date": start.date().isoformat(), "time": start.strftime("%H:%M")}
        elif not wish.get("date") and not wish.get("time") and window == (None, None):
            if (
                minutes in (None, _reservation_minutes(reservation))
                and practitioner_id in (None, reservation.practitioner_id)
                and not conditions["menu_change"]
            ):
                # 言われた担当・施術時間が、選んだ予約の今のまま。どこを変えるかを聞く
                await _ask_change_item(db, user_id=user_id, reply_token=reply_token, reservation=reservation)
                return
            wish = {"time": start.strftime("%H:%M")}  # 担当・施術時間だけの変更。開始はそのまま（正解 F6・F7）
        # 日を言っていなければ、その予約の日のまま（正解 E4）
        target_date = _parse_iso_date(wish.get("date")) or start.date()
        await merge_user_draft(
            db, user_id, {"autopilot_change_reservation_id": reservation.id, _CHANGE_ASKED_KEY: "what"}
        )
        await set_user_mode(db, user_id, "autopilot_change_datetime")
        if wish.get("time"):
            await _complete_autopilot_reschedule(
                db,
                reservation=reservation,
                desired_date=target_date.isoformat(),
                desired_time=str(wish["time"])[:5],
                user_id=user_id,
                reply_token=reply_token,
                patient_message=text,
                **conditions,
            )
            return
        if await _offer_change_day(
            db,
            reservation=reservation,
            target_date=target_date,
            user_id=user_id,
            reply_token=reply_token,
            patient_message=text,
            window_start_min=window[0],
            window_end_min=window[1],
            **conditions,
        ):
            return
        await _reply_no_change_slot_that_day(
            db, user_id=user_id, reply_token=reply_token, reservation=reservation, target_date=target_date
        )
        return
    await _ask_change_item(db, user_id=user_id, reply_token=reply_token, reservation=reservation)


async def _start_change_selection(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservations: list[Reservation],
    wish: dict | None = None,
) -> None:
    """どの予約の変更か決まらないとき、本人の予約一覧を出して選ばせる（正解 X1）。ボタンは3つまで。

    wish は、もう言われている動かす先・担当・分数（_change_wish_with_conditions）。選んだあとに聞き直さないよう覚えておく。
    一覧にはホットペッパーの予約も出す（正解 CD62）。全部がホットペッパーの予約なら、選んでもらわずに案内する。
    """
    if all(is_hotpepper_booking(reservation) for reservation in reservations):
        await _guide_hotpepper_booking(db, user_id=user_id, reply_token=reply_token, reservations=reservations)
        return
    await merge_user_draft(
        db,
        user_id,
        {
            "autopilot_change_candidate_ids": [reservation.id for reservation in reservations],
            **({_CHANGE_WISH_KEY: wish} if wish else {}),
        },
    )
    await set_user_mode(db, user_id, "autopilot_change_select")
    if reply_token or _DEFERRED_REPLY_USER.get():
        await reply_text_with_quick_reply(
            reply_token,
            _compose_change_selection_text(reservations),
            _build_change_selection_items(reservations),
        )


async def _booking_draft_with_defaults(
    db: AsyncSession,
    *,
    user_id: str,
    patient: Patient,
    draft: dict,
    request_id: str | None,
) -> dict:
    """メニュー・施術時間・担当の箱が空いていれば、登録情報（いつもの・前回）で埋める（正解 C1）。"""
    if draft.get("menu_name") and draft.get("duration_minutes") and draft.get("practitioner_id"):
        return draft
    defaults = await _resolve_booking_defaults(db, user_id=user_id, patient=patient)
    missing = {key: value for key, value in defaults.items() if draft.get(key) in (None, "") and value not in (None, "")}
    if not missing:
        return draft
    return await merge_user_draft(db, user_id, missing, request_id)


async def _booking_duration(db: AsyncSession, draft: dict) -> int:
    menu = await _resolve_menu(db, draft.get("menu_name"))
    return int(draft.get("duration_minutes") or (menu.duration_minutes if menu else 60))


async def _send_booking_offer(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    draft: dict,
    target_date: date,
    duration: int,
    candidates: list[dict],
    text: str,
    parsed_intent: dict | None,
    extra: dict | None = None,
) -> None:
    """新しい予約の候補を保存してボタンつきで出す（候補の置き場は autopilot_offer だけ）。"""
    await merge_user_draft(
        db,
        user_id,
        {
            "date": target_date.isoformat(),
            "autopilot_offered_slots": _to_offered_slots(candidates),
            "autopilot_offer_duration": duration,
        },
        request_id,
    )
    offer = await _offer_candidates(db, user_id, candidates, duration, request_id)
    await _reply_offer(
        reply_token,
        offer,
        await _compose_autopilot_reply(
            "offer_alternatives",
            {
                "alternatives": offer.candidates,
                "vague": True,
                "menu": draft.get("menu_name"),
                "duration_minutes": duration,
                "patient_message": text,
                **_preferred_practitioner_context(draft, offer.candidates),
                **(extra or {}),
            },
            parsed_intent,
        ),
    )


async def _shortest_minutes(db: AsyncSession, menu: Menu | None) -> int:
    """短くするときの下限（20分・X6'）。時間が決まっているメニューは、その時間。"""
    floor = await get_autopilot_min_duration(db)
    return effective_menu_min_duration(menu, floor) if menu else floor


async def _short_openings_of_preferred(
    db: AsyncSession,
    *,
    target_date: date,
    practitioner_id: int | None,
    duration: int,
    menu: Menu | None,
    max_results: int = 3,
    window: tuple[int | None, int | None] = (None, None),
    exclude_reservation_id: int | None = None,
    avoid_patient_id: int | None = None,
) -> list[dict]:
    """希望の担当に、言われた施術時間の枠がその日に1つも無いとき、いちばん長く取れる空き枠を長い順に返す（正解 D21）。

    担当が決まっていなければ、どの担当の空きも見る。言われた施術時間のまま取れる・時間が決まっているメニュー・
    下限（20分）に足りる空きが無いときは空。
    """
    if menu is not None and not menu.is_duration_variable:
        return []
    minimum = await _shortest_minutes(db, menu)
    if minimum >= duration:
        return []
    openings = await build_longest_openings(
        db,
        target_date,
        practitioner_id,
        max_minutes=duration,
        min_minutes=minimum,
        window_start_min=window[0],
        window_end_min=window[1],
        max_results=max_results,
        exclude_reservation_id=exclude_reservation_id,
        avoid_patient_id=avoid_patient_id,
    )
    if not openings or not openings[0].shortened:
        return []
    return [opening.to_candidate() for opening in openings]


async def _remember_short_openings(
    db: AsyncSession, user_id: str, candidates: list[dict], *, practitioner_id: int | None, wanted_minutes: int
) -> None:
    """希望の施術時間（wanted_minutes）に足りない空き枠を案内したことを控える。足りているときは控えない。

    practitioner_id が None なら担当の希望が無い（どの担当にも、その施術時間の枠が無かった）。
    """
    own = [row for row in candidates if practitioner_id in (None, row.get("practitioner_id"))]
    if not own or max(int(row["duration_minutes"]) for row in own) >= wanted_minutes:
        return
    shown = {"date": str(own[0]["date"]), "practitioner_id": practitioner_id, "duration_minutes": wanted_minutes}
    await merge_user_draft(db, user_id, {_SHORT_OPENINGS_KEY: shown})


def _for_the_same_practitioner(shown: dict, practitioner_id: int | None) -> bool:
    """控えた担当と同じか。どちらかに担当の希望が無ければ、だれの枠の話でも同じとみなす。"""
    return None in (practitioner_id, shown.get("practitioner_id")) or shown["practitioner_id"] == practitioner_id


async def _minutes_without_opening(
    db: AsyncSession, user_id: str, *, target_date: date, practitioner_id: int | None = None
) -> int | None:
    """短い空き枠をもう案内してある日なら、取れなかった施術時間（分）。案内していなければ None。

    短い枠は空いているので、その日に「空きがございません」と言い切らず、何分の空きが無いかを言う（事実と違う案内をしない）。
    """
    draft = (await get_user_state(db, user_id)).get("draft") or {}
    shown = draft.get(_SHORT_OPENINGS_KEY) or {}
    if shown.get("date") != target_date.isoformat():
        return None
    if not _for_the_same_practitioner(shown, practitioner_id):
        return None
    return int(shown["duration_minutes"])


async def _refuses_short_openings(
    db: AsyncSession, user_id: str, *, target_date: date, practitioner_id: int | None, text: str
) -> bool:
    """短い空き枠を案内したあとで、元の施術時間（かそれより長く）を言い直されたか（「やっぱり60分で」）。

    同じ日・同じ担当の短い枠を、もう一度すすめない。取れないと伝えて、ほかの日をうかがう流れに任せる（CD24・CD46）。
    前より短い分数を言われた（「40分なら？」）ときは断りではないので、また案内する。
    """
    shown = ((await get_user_state(db, user_id)).get("draft") or {}).get(_SHORT_OPENINGS_KEY)
    stated = _stated_duration(text, None)
    return bool(
        shown
        and stated
        and shown.get("date") == target_date.isoformat()
        and _for_the_same_practitioner(shown, practitioner_id)
        and int(stated) >= int(shown.get("duration_minutes") or 0)
    )


def _teacher(name: object) -> str:
    """文に入れる担当の呼び方（「時田先生」）。"""
    said = str(name or "").strip()
    return said if not said or said.endswith(("先生", "院長")) else f"{said}先生"


def _searched_hours(window: tuple[int | None, int | None], *, outside_current: bool = False) -> str:
    """探した時間帯の言い方（「午後」「13:00以降」「13:00〜17:00」）。1日じゅう探したときは空。

    時間帯の中だけを探したのに「その日は60分の空きがございません」と言うと、ほかの時間に空きがある日には事実と違う。
    outside_current は「もっと早く／遅く」のとき。範囲は今の予約から数えたもので、患者さんは時刻を言っていない。
    """
    start, end = window[0] or None, window[1] if window[1] != 24 * 60 else None
    if start is None and end is None:
        return ""
    if outside_current:
        return "今のご予約より早いお時間" if start is None else "今のご予約より遅いお時間"
    if any(minute is not None and minute % LINE_MINUTE_STEP for minute in (start, end)):
        return "ご希望のお時間帯"
    if (start, end) == (None, 12 * 60):
        return "午前中"
    if (start, end) == (12 * 60, None):
        return "午後"

    def clock(minute: int) -> str:
        return f"{minute // 60:02d}:{minute % 60:02d}"

    if end is None:
        return f"{clock(start)}以降"
    return f"{clock(end)}まで" if start is None else f"{clock(start)}〜{clock(end)}"


def _only_short_openings_note(
    openings: list[dict],
    *,
    day_label: str,
    practitioner_name: object,
    scope: str = "",
    more: bool = False,
    others: list[dict] | None = None,
    said_before: str = "",
    agree: bool = False,
) -> str:
    """希望の施術時間が取れず、短い枠しか空いていないことを伝える文（正解 D23）。分数・担当・日・時間帯はコードが決める。

    「12/26(土)の時田先生は、もう15:40から20分しか空いておりません。申し訳ございません。上田先生でしたら、60分のお時間も
    ご案内できます。」

    openings はその日の短い枠の全部（画面に出しきれない分も）。more は、ほかにも出していない短い枠があるとき。
    practitioner_name は、担当が決まっていなければ None（だれのとは書かない）。others は一緒に並べる別の担当の枠。
    said_before は同じ返事の前のほうの文。おわびは1つの返事で1回だけ（CD46）。
    agree は「それしか空いてないの？」への答えのとき（正解 D24）。
    """
    note = shorten_offer.only_short_note(
        [(str(opening["start"]), int(opening["duration_minutes"])) for opening in openings],
        day=day_label,
        teacher=_teacher(practitioner_name),
        scope=scope,
        more=more,
    )
    if "申し訳" not in f"{said_before}{_REPLY_ACK.get() or ''}":
        note += "申し訳ございません。"
    longer = [row for row in others or [] if int(row["duration_minutes"]) > int(openings[0]["duration_minutes"])]
    if longer:
        names = "・".join(dict.fromkeys(_teacher(row.get("practitioner_name")) for row in longer))
        note += f"{names}でしたら、{max(int(row['duration_minutes']) for row in longer)}分のお時間もご案内できます。"
    return f"はい、{note}" if agree else note


async def _offer_short_openings(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    patient: Patient,
    draft: dict,
    target_date: date,
    duration: int,
    others: list[dict],
    text: str,
    parsed_intent: dict | None,
    window: tuple[int | None, int | None] = (None, None),
    extra: dict | None = None,
    agree: bool = False,
) -> bool:
    """希望の担当が言われた施術時間では1枠も空いていない日に、いちばん長く取れる空き枠を先頭にして案内する（正解 D21）。

    「60分の空きがございません」だけで終わると、患者さんには、短ければ取れるのか、その日が全部埋まっているのかが分からない。
    2026-12-25 の実機：院長の20分の空きが2つある日に、それを言わずに断り続けた。

    担当が決まっていなければ、だれの枠も空いていない日に、どの担当の空きでも案内する。指名のときはその担当の空きだけ（A4・D8）。
    いつもの担当のときは、別の担当の言われた施術時間の枠（others）も添える（CD32）。
    短くするのは、患者さんが選んで「はい」と言ったときだけ（D13）。出せる空きが無ければ False を返し、今までの流れに任せる。
    初回（60分のまま・CD45）・時間が決まっているメニュー（CD39）では出さない。
    agree は、「それしか空いてないの？」と聞かれて出し直すとき（正解 D24）。
    """
    practitioner_id = draft.get("practitioner_id")
    if any(practitioner_id in (None, other.get("practitioner_id")) for other in others):
        return False
    if await _is_first_visit(db, user_id, draft):
        return False
    if await _refuses_short_openings(
        db, user_id, target_date=target_date, practitioner_id=practitioner_id, text=text
    ):
        return False
    menu = await _resolve_menu(db, draft.get("menu_name"))
    named = _named_practitioner(draft)
    openings = await _short_openings_of_preferred(
        db,
        target_date=target_date,
        practitioner_id=practitioner_id,
        duration=duration,
        menu=menu,
        max_results=_MAX_OPENINGS_TO_COMPARE,
        window=window,
        avoid_patient_id=patient.id,
    )
    if not openings:
        return False
    shown = openings[: _MAX_CHOICE_BUTTONS if named or not others else _MAX_CHOICE_BUTTONS - 1]
    rest = [] if named else [{**other, "duration_minutes": other.get("duration_minutes") or duration} for other in others]
    candidates = [*shown, *rest][:_MAX_CHOICE_BUTTONS]
    scope = _searched_hours(window)
    await _send_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        patient=patient,
        draft=draft,
        menu=menu,
        target_date=target_date,
        duration=duration,
        candidates=candidates,
        min_duration=await _shortest_minutes(db, menu),
        note=_only_short_openings_note(
            openings,
            day_label=_format_date_with_weekday_jp(target_date),
            practitioner_name=openings[0].get("practitioner_name") if practitioner_id else None,
            scope=scope,
            others=candidates[len(shown) :],
            said_before=str((extra or {}).get("apology_note") or ""),
            agree=agree,
        ),
        only_short=True,
        scope=scope,
        text=text,
        parsed_intent=parsed_intent,
        extra=extra,
    )
    return True


async def _send_openings(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    patient: Patient,
    draft: dict,
    menu: Menu | None,
    target_date: date,
    duration: int,
    candidates: list[dict],
    min_duration: int,
    note: str,
    text: str,
    parsed_intent: dict | None,
    scope: str = "",
    extra: dict | None = None,
    only_short: bool = False,
    short_is_fine: bool = False,
) -> None:
    """施術時間つきの空き枠を案内する。1つなら案内の文が確認（はい／いいえ）を兼ね（CD35）、複数なら選んでもらう。

    患者さんが言った施術時間（duration）は箱に残す。案内した分数を本人の希望にしない（R11・別の日になったら戻す・D19）。
    scope は note の中の、探した時間帯の言葉。AI が言い回しを整えても残させる。
    only_short は、希望の施術時間より短い枠しか無いとき（正解 D23）。その枠を選ぶしかないように読ませず、ほかの日も選べると
    添える（今日の話では添えない・D18）。short_is_fine は「短くてもいい」と本人が言っているとき。
    """
    other_day = only_short and target_date != now_jst().date()
    if len(candidates) == 1:
        plan = _fit_confirm_plan_for(
            candidates[0],
            min_duration,
            unavailable_note=note,
            if_short=only_short and not short_is_fine,
            other_day=other_day,
        )
        before = [str((extra or {})[key]) for key in ("apology_note", "own_booking_note") if (extra or {}).get(key)]
        plan.facts[:0] = before
        if scope:
            plan.keep.append(scope)
        autopilot_log.note("plan", form="opening_confirm", plan=plan)
        await _confirm_single_slot(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            draft=draft,
            candidate=candidates[0],
            plan=plan,
            menu=menu,
            original_minutes=duration,
            apologized=only_short,
        )
        return
    await _remember_short_openings(
        db, user_id, candidates, practitioner_id=draft.get("practitioner_id"), wanted_minutes=duration
    )
    await merge_user_draft(
        db,
        user_id,
        {
            "duration_minutes": duration,
            _ORIGINAL_MINUTES_KEY: duration,
            "autopilot_negotiation_failures": 0,
            **(
                {_TODAY_DECLINED_KEY: _today_declined_mark(draft, apologized=only_short)}
                if target_date == now_jst().date()
                else {}
            ),
        },
        request_id,
        drop=("autopilot_picked_slot", "autopilot_right_away"),
    )
    await _send_booking_offer(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        draft=draft,
        target_date=target_date,
        duration=duration,
        candidates=candidates,
        text=text,
        parsed_intent=parsed_intent,
        extra={
            **(extra or {}),
            "show_minutes": True,
            "fit_note": note,
            "fit_scope": scope,
            "fit_keep": shorten_offer.only_short_keep(note),
            "other_day": other_day,
        },
    )


async def _offer_longest_openings(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    patient: Patient,
    draft: dict,
    target_date: date,
    duration: int,
    text: str,
    parsed_intent: dict | None,
    asked_start: int | None = None,
) -> None:
    """「何分なら空いていますか」「最大で」「短くてもいいので」に、その日の希望の担当のいちばん長い空き枠で答える（正解 D22）。

    何分かを聞き返さない。開始時刻と施術時間は、空きからコードが決める。「いちばん長く」ならメニューの上限まで、
    「短くてもいい」なら言われた施術時間（duration）まで。同じ長さの枠が2つ以上あれば並べる。
    担当がまだ決まっていなければ、どの担当の空きも見て、いちばん長い枠を答える。
    """
    practitioner_id = draft.get("practitioner_id")
    if await _reply_if_closed_day(
        db,
        user_id=user_id,
        reply_token=reply_token,
        target_date=target_date,
        text=text,
        parsed_intent=parsed_intent,
        request_id=request_id,
    ):
        return
    menu = await _resolve_menu(db, draft.get("menu_name"))
    longest_asked = shorten_offer.asks_longest(text)
    scope = ""  # 時刻を言われたとき（「11時からだと最大何分」）の、答える範囲
    found: list[FitOption] = []
    openings: list[dict] = []
    if await _is_first_visit(db, user_id, draft):
        _say_before_reply(_FIRST_VISIT_NOTE)
    elif menu is not None and not menu.is_duration_variable:
        _say_before_reply(f"このメニューは{int(menu.duration_minutes or duration)}分でのご案内です。")
    else:
        limit = await _longest_minutes_for_menu(db, menu) if longest_asked else None
        found = await build_longest_openings(
            db,
            target_date,
            practitioner_id,
            max_minutes=limit.minutes if limit else duration,
            min_minutes=await _shortest_minutes(db, menu),
            window_start_min=asked_start,
            max_results=_MAX_OPENINGS_TO_COMPARE,
            avoid_patient_id=patient.id,
        )
        at_asked = [opening for opening in found if opening.start_min == asked_start]
        if asked_start is not None:
            scope = _searched_hours((asked_start, None))
            if at_asked:
                scope = f"{asked_start // 60:02d}:{asked_start % 60:02d}〜"
        openings = [
            opening.to_candidate()
            for opening in (at_asked or [o for o in found if o.minutes == found[0].minutes])[:_MAX_CHOICE_BUTTONS]
        ]
    if not openings:
        # 希望の担当に20分以上の空きが無い（または短くできない）。その日の別の担当の枠・ほかの日を案内する今までの流れ
        await _offer_booking_day(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=request_id,
            patient=patient,
            draft=draft,
            target_date=target_date,
            text=text,
            parsed_intent=parsed_intent,
        )
        return
    minutes = int(openings[0]["duration_minutes"])
    label = _format_date_with_weekday_jp(target_date)
    whose = f"の{_teacher(openings[0].get('practitioner_name'))}" if practitioner_id else ""
    # 「短くてもいい」で探すのは言われた施術時間まで。それが取れるなら、もっと長くも空いているかもしれず「最大」ではない
    length = f"最大{minutes}分まで" if longest_asked or minutes < duration else f"{minutes}分で"
    note = f"{label}{whose}は、{f'{scope}でしたら、' if scope else ''}{length}お取りできます。"
    # 希望の施術時間に足りない日は、短い枠の案内（D21）と同じ言い方で事情を伝える（正解 D23）。時刻を言われたときは、
    # その時刻からの答えなので、その日に空いている分数の話にしない
    only_short = minutes < duration and asked_start is None
    if only_short:
        note = _only_short_openings_note(
            [opening.to_candidate() for opening in found],
            day_label=label,
            practitioner_name=openings[0].get("practitioner_name") if practitioner_id else None,
        )
    await _send_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        patient=patient,
        draft=draft,
        menu=menu,
        target_date=target_date,
        duration=duration,
        candidates=openings,
        # いちばん長い枠を聞かれているので、「30分・20分でもお取りできます」は添えない
        min_duration=minutes,
        note=note,
        only_short=only_short,
        short_is_fine=not longest_asked,
        scope=scope,
        text=text,
        parsed_intent=parsed_intent,
    )


async def _offer_booking_day(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    patient: Patient,
    draft: dict,
    target_date: date,
    text: str,
    parsed_intent: dict | None,
    own_booking: dict | None = None,
    agree: bool = False,
) -> None:
    """その日の空きを、いつもの担当の枠を先頭にして候補で出す（正解 D2・D9）。

    「やっぱり木曜日は空いてる？」に、AIの自由な文で答えさせない。コードが調べた候補を
    出す。以前は他の担当の朝の枠で候補が埋まり、AIが空いていた院長を「埋まっている」と
    書いた（2026-09-28 実機）。
    own_booking は、直前に言われた時刻がご自身の別の予約と重なるときの一文（_own_booking_notice）。候補が無くても伝える。
    agree は「それしか空いてないの？」と聞かれて出し直すとき（_offer_short_openings へ渡す）。
    """
    if await _reply_if_closed_day(
        db,
        user_id=user_id,
        reply_token=reply_token,
        target_date=target_date,
        text=text,
        parsed_intent=parsed_intent,
        request_id=request_id,
    ):
        return
    draft = await _booking_draft_with_defaults(
        db, user_id=user_id, patient=patient, draft=draft, request_id=request_id
    )
    duration = await _booking_duration(db, draft)
    scored = await build_same_day_candidates(
        db,
        target_date,
        time(9, 0),
        duration,
        preferred_practitioner_id=draft.get("practitioner_id"),
        max_results=_MAX_CHOICE_BUTTONS,
        preferred_first=True,
        # 担当を指名しているときは、その担当だけ（正解 D8・A4・CD48）。今日以外の日も同じ
        only_preferred=_named_practitioner(draft),
        avoid_patient_id=patient.id,
    )
    candidates = [candidate.to_dict() for candidate in scored]
    if await _offer_short_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        patient=patient,
        draft=draft,
        target_date=target_date,
        duration=duration,
        others=candidates,
        text=text,
        parsed_intent=parsed_intent,
        extra={"date_only": True, **(own_booking or {})},
        agree=agree,
    ):
        return
    if own_booking and not candidates:
        _say_before_reply(own_booking["own_booking_note"])
    if not candidates and target_date == now_jst().date():
        # 今日のうちに取れる形が1つも無い。明日以降の日付を勝手に並べず、何日かを聞く（正解 X8・D18・CD46）
        await _reply_no_slot_today(db, user_id=user_id, reply_token=reply_token, request_id=request_id)
        return
    if not candidates and _named_practitioner(draft):
        # 指名の担当にその日の枠が無い。別の担当を並べず、ほかの日時か担当の変更を聞く（A4・D8）
        await _reply_named_has_no_slot(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=request_id,
            draft=draft,
            target_date=target_date,
            # ご自身の予約の時間は空いているので、その日の空きが全く無いとは言わない（D9）
            conditioned=bool(own_booking),
        )
        return
    if not candidates:
        await merge_user_draft(db, user_id, {"date": target_date.isoformat()}, request_id)
        await set_user_mode(db, user_id, "waiting_datetime", request_id)
        if reply_token:
            await reply_to_line(
                reply_token,
                await _compose_autopilot_reply(
                    "no_candidates",
                    {
                        "date": _format_date_with_weekday_jp(target_date),
                        "next_open_dates": await next_open_dates(db, target_date),
                        "patient_message": text,
                    },
                    parsed_intent,
                ),
            )
        return
    await _send_booking_offer(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        draft=draft,
        target_date=target_date,
        duration=duration,
        candidates=candidates,
        text=text,
        parsed_intent=parsed_intent,
        extra={"date_only": True, **(own_booking or {})},
    )


async def _answer_longest_for_new_booking(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    patient: Patient,
    draft: dict,
    previous: dict,
    text: str,
    parsed_intent: dict | None,
) -> bool:
    """新しい予約の途中の「最大何分だったら空いてますか」に答える（正解 D22）。日がまだ決まっていなければ False。

    その日は、言われた日 → 見せている候補の日 → 箱の日。時刻を言われていれば（「11時からだと最大何分」）、その時刻から。
    """
    offered = (previous.get("autopilot_offered_slots") or [{}])[0]
    target_date = (
        (_parse_iso_date((parsed_intent or {}).get("date")) if _day_said_in(text, parsed_intent) else None)
        or _parse_iso_date(offered.get("date"))
        or _parse_iso_date(draft.get("date"))
    )
    if target_date is None or await _refuse_beyond_horizon(
        db, user_id=user_id, reply_token=reply_token, day=target_date, request_id=request_id
    ):
        return target_date is not None
    draft = await _booking_draft_with_defaults(db, user_id=user_id, patient=patient, draft=draft, request_id=request_id)
    said = _parse_hhmm((parsed_intent or {}).get("time")) if _mentions_clock_time(text) else None
    await _offer_longest_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        patient=patient,
        draft=draft,
        target_date=target_date,
        # 短い枠を案内したあとでも、本人が最初に言った施術時間を残す（R11・D19）
        duration=int(previous.get(_ORIGINAL_MINUTES_KEY) or await _booking_duration(db, draft)),
        text=text,
        parsed_intent=parsed_intent,
        asked_start=said.hour * 60 + said.minute if said else None,
    )
    return True


def _only_asks_what_else(
    text: str, parsed: dict | None, filters: SlotFilters, *, shown: dict, day: str, starts: set[str]
) -> bool:
    """案内した短い枠のほかに空きが無いかを聞いているだけか（正解 D24）。「それしか空いてないの？」「15:40以外は？」。

    shown は短い枠を案内したときの控え、day はいま話している日、starts は案内した開始時刻。
    別の日・別の時刻・時間帯・分数をいっしょに言っていれば False（言われた希望で探す、今までの流れに任せる）。
    """
    parsed = parsed or {}
    if not shown or shown.get("date") != day or _BUTTON_ANSWER.get() or not shorten_offer.asks_what_else(text):
        return False
    if parsed.get("intent") == "cancel" or _has_cancellation_intent(text):
        return False
    if _day_said_in(text, parsed) and parsed.get("date") not in (None, "", day):
        return False
    if _mentions_clock_time(text) and parsed.get("time") and str(parsed["time"])[:5] not in starts:
        return False
    return not (
        filters.earlier
        or filters.later
        or filters.asap
        or filters.exclude_dates
        or filters.exclude_weekdays
        or filters.window_start_min is not None
        or filters.window_end_min is not None
    )


async def _answer_what_else_for_new_booking(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    patient: Patient,
    draft: dict,
    previous: dict,
    text: str,
    parsed_intent: dict | None,
    filters: SlotFilters,
) -> bool:
    """新しい予約で短い枠を案内したあとの「それしか空いてないの？」「15:40以外の時田先生は？」に答える（正解 D24）。

    元の希望の施術時間に戻して、その日の空きを見直す（聞かれている間に空いた枠があれば、それを案内する）。
    案内した枠の分数・開始時刻を、本人の希望として残さない。
    """
    shown = previous.get(_SHORT_OPENINGS_KEY) or {}
    offered = previous.get("autopilot_offered_slots") or []
    day = str(previous.get("date") or (offered[0].get("date") if offered else ""))[:10]
    starts = {str(slot.get("start"))[:5] for slot in offered} | {str(previous.get("time") or "")[:5]}
    if not _only_asks_what_else(text, parsed_intent, filters, shown=shown, day=day, starts=starts):
        return False
    if _stated_duration(text, parsed_intent) is not None:
        return False
    if not _for_the_same_practitioner(shown, draft.get("practitioner_id")):
        return False
    # 担当の希望が無かったなら、案内した枠の担当も希望として残さない
    drop = ("time", "autopilot_picked_slot") + (
        ("practitioner_id", "practitioner_name") if shown.get("practitioner_id") is None else ()
    )
    draft = await merge_user_draft(
        db, user_id, {"duration_minutes": int(shown["duration_minutes"])}, request_id, drop=drop
    )
    await _offer_booking_day(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        patient=patient,
        draft=draft,
        target_date=date.fromisoformat(day),
        text=text,
        parsed_intent=parsed_intent,
        agree=shorten_offer.answered_by_yes(text),
    )
    return True


async def _answer_what_else_for_change(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    draft: dict,
    text: str,
    parsed: dict | None,
    filters: SlotFilters,
) -> bool:
    """予約の変更で短い枠を案内したあとの「それしか空いてないの？」に答える（正解 D24）。元の施術時間で、その日を見直す。"""
    shown = draft.get(_SHORT_OPENINGS_KEY) or {}
    reservation_id = draft.get("autopilot_change_reservation_id")
    if not shown or not reservation_id:
        return False
    confirming = _parse_iso_datetime(draft.get("autopilot_change_start_time_iso"))
    offer = offered_slots.from_draft(draft)
    starts = {str(slot.get("start"))[:5] for slot in (offer.candidates if offer else [])}
    if confirming:
        starts.add(confirming.astimezone(JST).strftime("%H:%M"))
    day = _offered_day(draft) or (confirming.astimezone(JST).date().isoformat() if confirming else "")
    if not _only_asks_what_else(text, parsed, filters, shown=shown, day=day, starts=starts):
        return False
    if _stated_change_minutes(text, parsed) is not None:
        return False
    reservation = await _find_owned_cancellable_reservation(db, patient.id, int(reservation_id))
    if reservation is None or is_hotpepper_booking(reservation):
        return False
    requested = await _extract_requested_practitioner(db, text, parsed)
    if requested and not _for_the_same_practitioner(shown, requested.id):
        return False
    # 案内した枠に収めるための分数を、本人の希望として残さない
    said = change_draft.from_draft(draft, reservation.id).for_another_day()
    if requested:
        said = replace(said, practitioner_id=requested.id)
    await _save_change_said(db, user_id, said)
    contents = await _change_contents(db, said)
    return await _offer_change_day(
        db,
        reservation=reservation,
        target_date=date.fromisoformat(day),
        user_id=user_id,
        reply_token=reply_token,
        patient_message=text,
        agree=shorten_offer.answered_by_yes(text),
        **contents,
    )


async def _offer_booking_near_time(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    request_id: str | None,
    patient: Patient,
    draft: dict,
    target_date: date,
    desired_time: time,
    text: str,
    parsed_intent: dict | None,
    apology_note: str | None = None,
) -> None:
    """言われた時刻ちょうどを確かめる（正解 D4・D10）。

    空いていれば、その時刻を先頭に、前後1時間くらいの空きを添えて候補で出す（ボタン3つまで）。
    いつもの担当が空いていなければ、その事実を伝え、近い枠と、その時刻に空いている別の担当を出す。
    以前は保存した候補に無い時刻だと、条件の変更として扱わず同じ候補を出し直した（2026-09-28 実機）。
    """
    if await _reply_if_closed_day(
        db,
        user_id=user_id,
        reply_token=reply_token,
        target_date=target_date,
        text=text,
        parsed_intent=parsed_intent,
        request_id=request_id,
    ):
        return
    draft = await _booking_draft_with_defaults(
        db, user_id=user_id, patient=patient, draft=draft, request_id=request_id
    )
    duration = await _booking_duration(db, draft)
    preferred_id = draft.get("practitioner_id")
    desired = desired_time.hour * 60 + desired_time.minute
    stamp = desired_time.strftime("%H:%M")

    def _slot(practitioner: Practitioner) -> dict:
        end = datetime.combine(target_date, desired_time) + timedelta(minutes=duration)
        return ScoredSlot(target_date, desired_time, end.time(), practitioner.id, practitioner.name, 0.0).to_dict()

    exact_practitioner, *_ = await find_best_practitioner_for_line(
        db, target_date, desired_time, duration, practitioner_id=preferred_id, avoid_patient_id=patient.id
    )
    # 担当を指名しているときは、前後の空きも、その時刻に空いている別の担当も並べない（正解 D8・A4・CD48）。今日以外の日も同じ
    named_today = _named_practitioner(draft)
    if (
        not exact_practitioner
        and target_date == now_jst().date()
        and _lead_note(target_date, desired_time) is None
    ):
        # 今日の、言われた時刻が取れない。今日のうちに取れる形を聞き返す（正解 D18）。明日以降は案内しない
        await _offer_today_options(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            draft=draft,
            menu=await _resolve_menu(db, draft.get("menu_name")),
            duration=duration,
            preferred_practitioner_id=preferred_id,
            named=_practitioner_is_named(draft),
            first_visit=await _is_first_visit(db, user_id, draft),
            target_date=target_date,
            target_time=desired_time,
            text=text,
            parsed_intent=parsed_intent,
            request_id=request_id,
            apology_note=apology_note,
        )
        return
    if (
        not exact_practitioner
        and target_date == now_jst().date()
        and _lead_note(target_date, desired_time) is not None
    ):
        # 15分より前の時刻（A96）。言われた施術時間が最早の開始に収まらなければ D16、収まれば最早の開始を1つ案内して確認（CD23）
        near_menu = await _resolve_menu(db, draft.get("menu_name"))
        near_first_visit = await _is_first_visit(db, user_id, draft)
        if await _offer_shorter_fit_today(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            draft=draft,
            menu=near_menu,
            duration=duration,
            preferred_practitioner_id=preferred_id,
            named=_practitioner_is_named(draft),
            first_visit=near_first_visit,
            target_date=target_date,
            target_time=desired_time,
            text=text,
            parsed_intent=parsed_intent,
            request_id=request_id,
        ) or await _confirm_earliest_for_lead(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            draft=draft,
            menu=near_menu,
            duration=duration,
            preferred_practitioner_id=preferred_id,
            target_date=target_date,
            target_time=desired_time,
        ):
            return
    own_booking: dict | None = None
    if not exact_practitioner and _lead_note(target_date, desired_time) is None:
        # 言われた時刻を塞いでいるのが、患者さん自身の別のご予約か
        desired_dt = datetime.combine(target_date, desired_time, tzinfo=JST)
        own_booking = await _own_booking_notice(
            db, patient.id, desired_dt, desired_dt + timedelta(minutes=duration)
        )
    candidates: list[dict] = [_slot(exact_practitioner)] if exact_practitioner else []
    nearby = await build_same_day_candidates(
        db,
        target_date,
        desired_time,
        duration,
        preferred_practitioner_id=preferred_id,
        window_start_min=max(desired - 60, 0),
        window_end_min=desired + 60 + duration,
        max_results=_MAX_CHOICE_BUTTONS,
        preferred_first=True,
        only_preferred=named_today,
        avoid_patient_id=patient.id,
    )
    for candidate in (scored.to_dict() for scored in nearby):
        if any(
            candidate["start"] == taken["start"] and candidate["practitioner_id"] == taken["practitioner_id"]
            for taken in candidates
        ):
            continue
        candidates.append(candidate)
    if not exact_practitioner and preferred_id and not named_today:
        # いつもの担当は空いていない。その時刻に空いている別の担当がいれば、名前つきで候補に入れる（指名のときは入れない）
        other, *_ = await find_best_practitioner_for_line(
            db, target_date, desired_time, duration, avoid_patient_id=patient.id
        )
        if other and not any(c["start"] == stamp and c["practitioner_id"] == other.id for c in candidates):
            candidates.append(_slot(other))
    candidates = candidates[:_MAX_CHOICE_BUTTONS]
    if candidates and not exact_practitioner and await _offer_short_openings(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        patient=patient,
        draft=draft,
        target_date=target_date,
        duration=duration,
        # 言われた時刻に入れる別の担当を先に残す（ボタンは3つまで）
        others=sorted(candidates, key=lambda candidate: candidate["start"] != stamp),
        text=text,
        parsed_intent=parsed_intent,
        extra={**(own_booking or {}), **({"apology_note": apology_note} if apology_note else {})},
    ):
        return
    if not candidates:
        await _offer_booking_day(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=request_id,
            patient=patient,
            draft=draft,
            target_date=target_date,
            text=text,
            parsed_intent=parsed_intent,
            own_booking=own_booking,
        )
        return
    if exact_practitioner:
        extra = {"requested_note": f"{stamp}〜は空いております。"}
    elif own_booking:
        extra = dict(own_booking)
    else:
        name = str(draft.get("practitioner_name") or "").split()[0] if draft.get("practitioner_name") else ""
        lead_note = _lead_note(target_date, desired_time)
        if lead_note:
            # 今日の15分後より前の時刻。空いていないのではなく受けられない時刻（正解 A11・CD23）
            extra = {"lead_note": lead_note}
        else:
            extra = {"unavailable_note": f"{stamp}〜は{name + 'の' if name else ''}空きがございません。"}
    if apology_note:
        extra = {**extra, "apology_note": apology_note}
    await _send_booking_offer(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=request_id,
        draft=draft,
        target_date=target_date,
        duration=duration,
        candidates=candidates,
        text=text,
        parsed_intent=parsed_intent,
        extra=extra,
    )


# 「1日空いてない？」の「1日」。ついたち（日付）か、いちにち（終日）か、言葉だけでは決まらない（正解 E2）。
# 「10月1日」「1日中」「1日おき」などは除く。
_BARE_FIRST_DAY = re.compile(r"(?<![0-9/月])1日(?!中|間|おき|以上|分|後|前|目|ずつ|ごと)")


def _mentions_bare_first_day(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text or "").replace("一日", "1日")
    return bool(_BARE_FIRST_DAY.search(normalized))


def _next_first_day(today: date) -> date:
    if today.day == 1:
        return today
    return date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, 1)


def _date_confirmation_plan(day: date) -> ReplyPlan:
    label = _format_date_with_weekday_jp(day)
    return ReplyPlan(ask=f"{label}のことでしょうか？", ask_about="こと", yes_no=True, keep=[label])


def _parse_hhmm(value: object) -> time | None:
    try:
        return time.fromisoformat(str(value)[:5])
    except (TypeError, ValueError):
        return None


_EXPLICIT_DATE_PATTERN = re.compile(
    r"\d{4}-\d{1,2}-\d{1,2}"
    r"|\d{1,2}\s*[月/]\s*\d{1,2}"
    r"|\d{1,2}\s*日(?!間)"
    r"|[月火水木金土日]\s*曜"
    r"|今日|本日|明日|あした|あす|明後日|あさって|しあさって"
    r"|今週|来週|再来週|週明け|週末"
    r"|今月|来月|再来月|月末|月初"
    r"|\d{1,2}\s*日後|翌々?日|(?:次|つぎ|前)の日(?!程|時|取|にち)|あくる日|明くる日"
)


def _mentions_explicit_date(text: str) -> bool:
    """本文に日付・曜日の表現があるか。

    「14:00でお願いします」のような時刻だけの返事に対し、解析側が日付を
    今日で補うことがある。それをそのまま採用すると、話していた日
    （例: 8/31）から今日へ勝手に飛び、別の日の予約を確定してしまう。
    患者が日付を口にしていないうちは、提示済みの日を動かさない。
    """
    return bool(_EXPLICIT_DATE_PATTERN.search(text or ""))


def _day_said_in(text: str, parsed: dict | None) -> bool:
    """この1通で本人が日付を言ったか。日付の言葉のほか、時期からコードが決めた日（「半年後」「来年の4月」）も数える。"""
    return bool((parsed or {}).get("date_from_period")) or _mentions_explicit_date(text)


# ─── 日付・時刻を言っていない文で、AI が返した日付・時刻を採らない（正解 E4・CD56） ───
# 「明日」「来週」「12/17」「17日」「木曜」のほか、年つき（2026年・令和8年）、漢数字（十七日）、翌日・今夜・これから なども、
# 日を言った手がかりとして受ける。広めに受けるのは、手がかりを見落として本人の言った日を捨てないため（見落とすほうが事故が重い）。
_DATE_CUE_MORE = re.compile(
    r"\d{4}\s*年|(?:令和|平成|昭和|[RHSrhs])\s*\d{1,2}\s*年|\d{1,2}\s*月"
    r"|[〇一二三四五六七八九十]{1,3}\s*(?:日(?!間)|月)"
    r"|明々後日|明明後日|昨日|きのう|一昨日|おととい|きょう|今度|さ来週|週|連休|土日|平日|祝日|年末|年始|お盆|GW|ゴールデンウィーク"
    r"|クリスマス|(?<!ラ)イブ|大晦日|大みそか|元日|元旦|正月|三が日"
    r"|今夜|今晩|今朝|今から|いまから|今すぐ|いますぐ|これから|このあと|このまま|直近|最短|なるべく早|できるだけ早"
    # 今の予約の日から数えた言い方。「前と同じ」「別の日時」は日のことではないので、「日」で終わるものだけ
    r"|(?:あと|後|別|違う|ちがう|他|ほか|早い|遅い|近い)\s*の?\s*日(?!間|時|程|付|にち)|前日|数日|同日|初日"
    r"|翌[朝晩週月年]|来年|年内|年明け|新年|休み明け|[春夏秋冬盆]休み|上旬|中旬|下旬"
    r"|(?:成人|こども|子ども|子供|海|山|敬老|春分|秋分|文化|スポーツ|みどり|昭和)の日|記念日|誕生日|勤労感謝"
    r"|明天|今天|后天|後天|大后天|昨天|今晚|明早|明晚|星期|礼拜|禮拜|周[一二三四五六日末]|下周|下個|下个|[0-9]{1,2}\s*[号號]|当日|その日|同じ日|別の日|他の日"
    r"|\b(?:today|tomorrow|tonight|next|this|week|weekend|month|day|mon|tue|wed|thu|fri|sat|sun|monday|tuesday|wednesday|thursday|friday|saturday|sunday"
    r"|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b",
    re.IGNORECASE,
)
_TIME_CUE_MORE = re.compile(
    r"[0-9〇一二三四五六七八九十]{1,3}\s*(?:時|じ)|半|正午|お昼|昼|早|遅|最後|最初|最終|一番|開院|閉院|開始|終わり"
    r"|頃|ごろ|以降|以前|過ぎ|すぎ|くらい|あたり|すぐ|今から|いまから|これから|このあと|直後|いつでも|何時|分\s*[後前]|ずら|ずれ|前倒し|繰り上|繰り下|後ろ|もう少し|もうちょっと|少し|ちょっと"
    r"|[0-9]{1,2}\s*[点點]|上午|下午|中午|晚上|早上|\b(?:am|pm|noon|early|late|earlier|later|o'clock)\b|[0-9]\s*(?:am|pm)",
    re.IGNORECASE,
)
_JAPANESE_CHAR = re.compile(r"[぀-ヿ一-鿿]")


def _says_a_date(text: str) -> bool:
    """文に、日を言った手がかりがあるか（正解 E4）。"""
    body = unicodedata.normalize("NFKC", text or "")
    return bool(_mentions_explicit_date(body) or _DATE_CUE_MORE.search(body))


def _says_a_time(text: str) -> bool:
    """文に、時刻・時間帯を言った手がかりがあるか（正解 E4）。"""
    body = unicodedata.normalize("NFKC", text or "")
    return bool(
        _mentions_clock_time(body) or _has_vague_time_period(body) or _shift_request_minutes(body) or _TIME_CUE_MORE.search(body)
    )


def _day_being_discussed(draft: dict | None) -> date | None:
    """いま話している日（下書きの日、無ければ案内した候補の日）。"""
    draft = draft or {}
    day = _parse_iso_date(draft.get("date"))
    if day is not None:
        return day
    offer = (draft.get("autopilot_offer") or {}).get("candidates") or draft.get("autopilot_offered_slots") or []
    if offer and isinstance(offer[0], dict):
        return _parse_iso_date(offer[0].get("date"))
    return None


def keep_unsaid_values(text: str, parsed: dict | None, previous: dict | None) -> dict | None:
    """この1通に日付・時刻の手がかりが無いのに、AI が話していた値と違う日付・時刻を返したら、返した値を捨てる（正解 E4・CD56）。

    AI は読み取りのたびに揺れ、「午後でお願いします」に今日の日付を返すことがある（旅 J12：明日の話の途中で今日の枠へ飛び、
    今日で確定した）。日付・時刻の事実はプログラムが決める。AI が null を返したときと同じ形（引き継ぎ扱い）にする。
    予約の変更では、話している日がまだ無くても捨てる。日付を言っていない「15時でお願いします」は今の予約の日のことで（正解 E4）、
    AI が今日を補った回だけ、今日への変更の確認が出ていた（旅 J131）。
    施術時間・メニュー・担当は、_stated_duration・_menu_hint_said・_extract_requested_practitioner が本文の言葉を見て同じ守りをしている。
    日本語の文字が無い文（英語・韓国語など）は、手がかりの言葉を読めないので、AI の読みを採る。
    """
    if not parsed or not _JAPANESE_CHAR.search(text or ""):
        return parsed
    previous = previous or {}
    discussed = _day_being_discussed(previous)
    said = _parse_iso_date(parsed.get("date"))
    changing = bool(previous.get("autopilot_change_reservation_id")) or parsed.get("intent") == "change" or _has_change_intent(text)
    if said is not None and said != discussed and (discussed is not None or changing) and not _says_a_date(text):
        parsed["date"] = None
        parsed["date_inherited"] = True
    previous_time = _parse_hhmm(previous.get("time"))
    said_time = _parse_hhmm(parsed.get("time"))
    if said_time is not None and previous_time is not None and said_time != previous_time and not _says_a_time(text):
        parsed["time"] = None
        parsed["time_inherited"] = True
    return parsed


async def _settle_next_day(db: AsyncSession, text: str, parsed: dict, previous: dict | None, patient: Patient | None) -> dict:
    """「翌日で」「次の日に」の日付を、話している日（変更のはじめは、今の予約の日）から数えて決める（正解 D8・D13）。"""
    if parsed.get("intent") == "cancel" or not says_next_day(text):
        return parsed
    # 確認の途中なら、確認に出している日（変更後の日時・選んだ枠）。その前に見せた候補や下書きの日が残っていても、こちらが先
    draft = previous or {}
    confirming = str(draft.get("autopilot_change_start_time_iso") or (draft.get("autopilot_picked_slot") or {}).get("date") or "")[:10]
    discussed = _parse_iso_date(confirming) or _day_being_discussed(draft)
    changing = bool(draft.get("autopilot_change_reservation_id")) or parsed.get("intent") == "change" or _has_change_intent(text)
    if discussed is None and changing and patient is not None:
        upcoming = await _find_upcoming_reservations(db, patient.id)
        chosen = draft.get("autopilot_change_reservation_id")
        target = next((r for r in upcoming if r.id == chosen), upcoming[0] if len(upcoming) == 1 else None)
        discussed = target.start_time.astimezone(JST).date() if target else None
    day = day_next_to(
        text, discussed=discussed, named_booking=_parse_iso_date(parsed.get("current_date")), today=now_jst().date(), says_a_date=_says_a_date
    )
    if day is not None:
        # 「前日」のように、日を言ったかの一覧に無い言い方も、日付を言った文として扱う
        parsed.update(date=day.isoformat(), date_from_period=True)
        parsed.pop("date_inherited", None)
    return parsed


async def _parse_said(
    text: str, *, db: AsyncSession, previous: dict | None, patient: Patient | None = None, **kwargs
) -> dict:
    """parse_line_message に、日付・時刻の守りを足した読み取り。日付・時刻の事実は、AI の返した値にかかわらずここで決める。

    - 言っていない日付・時刻は採らない（keep_unsaid_values）
    - 「来年の4月」「半年後」「夏ごろ」の日付は、コードが時期から決める（settle_said_period・正解 D20）
    - 「翌日で」「次の日に」の日付は、コードが話している日から数える（_settle_next_day・正解 D8）
    - 「3時」が 03:00 か 15:00 かは、コードが診療時間・見せた候補・今ある予約から決める（settle_said_times・正解 CD56）
    """
    if _ENTRY_ANSWER.get():
        return dict(_ENTRY_ANSWER.get())
    parsed = keep_unsaid_values(text, await parse_line_message(text, previous=previous, **kwargs), previous)
    if not parsed:
        return parsed
    if parsed.get("intent") != "question" or classify_question(text) in {None, "availability"}:
        # 休診日・勤務の質問の「4月」は、予約の希望の時期ではない
        parsed = settle_said_period(text, parsed, today=now_jst().date(), last_day=last_bookable_day())
        parsed = await _settle_next_day(db, text, parsed, previous, patient)
    booked: set[int] = set()
    about_a_booking = parsed.get("intent") in {"change", "cancel"} or parsed.get("current_date") or parsed.get("current_time")
    if patient is not None and about_a_booking and needs_opening_hours(text):
        starts = [r.start_time.astimezone(JST) for r in await _find_upcoming_reservations(db, patient.id)]
        booked = {start.hour * 60 + start.minute for start in starts}
    return await settle_said_times(
        db, text, parsed, discussed=_day_being_discussed(previous), shown=starts_shown(previous), booked=booked
    )


def _constraints_with_the_kept_window(text: str, parsed: dict, previous: dict) -> list | None:
    """この1通に日も時間も無ければ、前に言った時間帯（window）を残した条件（正解 D1・原則1）。

    「12/18の午後は空いてますか？」のあとの「上田先生の方がいいです」で、AI の返した条件に入れかわり、午前の枠を出していた。
    """
    constraints = parsed.get("constraints")
    if constraints is None or _says_a_time(text) or _says_a_date(text):
        return constraints
    if any(str(item).startswith(("window:", "after:", "before:", "end_by:")) for item in constraints):
        return constraints
    kept = [item for item in previous.get("constraints") or [] if str(item).startswith("window:")]
    return [*kept, *constraints]


async def _merge_autopilot_slots(
    db: AsyncSession,
    *,
    user_id: str,
    text: str,
    patient: Patient,
    previous: dict,
    parsed: dict,
    menu_kind: str | None = None,
) -> dict:
    stated_duration = _stated_duration(text, parsed)
    update = {
        "customer_name": patient.name,
        "date": parsed.get("date"),
        "time": parsed.get("time"),
        "duration_minutes": stated_duration,
        # 本人が言った分数。登録情報から補った分数と区別して残す（正解 C7・C8）
        "stated_duration_minutes": stated_duration,
        "constraints": _constraints_with_the_kept_window(text, parsed, previous),
        "parse_confidence": parsed.get("confidence"),
    }
    # 施術時間がまだ分からない（このときは何分かを聞く）
    duration_unknown = False
    # 前に入っていた値を捨てる箱
    drop: list[str] = []
    if stated_duration:
        # 本人が分数を言った。前回の分数を確かめる必要は無い（正解 C15）
        drop.append(_PREVIOUS_MINUTES_KEY)
    # 患者が日付を口にしていないなら、話していた日を動かさない。
    # 解析側が時刻だけの返事に今日の日付を補うことがあり、そのまま採ると
    # 8/31の話をしていたのに今日で確定してしまう（実機で発生）。
    if update["date"] and previous.get("date") and not _day_said_in(text, parsed):
        update["date"] = previous["date"]
    if undecided_away_from(parsed, previous.get("date")):
        # 「やっぱり来月で」：前に話していた日には戻さない。何日かを聞く（D20）
        drop.append("date")
    put_by_code = previous.get(_EARLIEST_TIME_KEY)
    if put_by_code and _mentions_clock_time(text):
        drop.append(_EARLIEST_TIME_KEY)  # ここからは、本人が言った時刻
    elif put_by_code and update["date"] and update["date"] != previous.get("date"):
        # 「今日このあと」→「やっぱり明日にして」。今日の最早の開始は本人の言った時刻ではないので、明日の希望にしない
        drop.append(_EARLIEST_TIME_KEY)
        if put_by_code == previous.get("time"):
            drop.append("time")
            update["time"] = None
    # 時間帯だけを言われたら覚えておく。時刻を言われたら忘れる（正解 D3・D10）
    period = _VAGUE_TIME_PERIOD.search(text or "")
    if _mentions_clock_time(text):
        drop.append(_VAGUE_TIME_KEY)
    elif period:
        update[_VAGUE_TIME_KEY] = period.group(0)
    menu_hint = parsed.get("menu_name") or parsed.get("menu_hint")
    if (
        menu_hint
        and menu_hint not in {"usual", previous.get("menu_name")}
        and not _menu_hint_said(str(menu_hint), text)
        and not await _menu_kind_word_matches(db, str(menu_hint), text)
    ):
        # この1通に言葉の無いメニュー（前回・いつもの の持ち込み）は使わない（正解 B2・C13）
        menu_hint = None
    named_menu = None if menu_kind else await _menu_named_in_text(db, text)
    # 保険診療を選んで、施術時間を聞いている途中（分数が分かったら保険診療か保険延長かを決める）
    pending_kind = (
        "insurance"
        if not menu_kind and not named_menu and previous.get("menu_kind") == "insurance" and not previous.get("menu_id")
        else None
    )
    wants_usual = not (menu_kind or pending_kind) and (
        menu_hint == "usual" or bool(re.search(r"いつもの|前回と同じ|この前と同じ", text)) or text.startswith("⭐️いつもの")
    )
    if menu_kind or pending_kind:
        # ボタンの保険診療／自費診療／相談したい（正解 C9〜C11）。ボタンの文字（「保険診療」）を
        # 院のメニュー名として読まない（読むと保険診療15分固定になり、施術時間で分ける決めごとに反する）
        kind_values, duration_unknown = await _booking_menu_for_kind(
            db,
            user_id=user_id,
            patient=patient,
            kind=menu_kind or pending_kind,
            stated_duration=stated_duration,
            previous=previous,
        )
        update.update(kind_values)
        if not kind_values.get("menu_id"):
            drop += ["menu_id", "menu_name"]
        if _PREVIOUS_MINUTES_KEY not in kind_values:
            drop.append(_PREVIOUS_MINUTES_KEY)
    elif wants_usual:
        # 「いつもの」は空いている箱を埋めるだけ。患者が述べた値は上書きしない。
        # 以前は preset で必ず上書きしていたため、「マッスルセラピーを60分お願いします」の
        # 60分が捨てられ、同じ質問へ戻り続けた（2026-09-07 実機）。
        def _fill_gaps(values: dict) -> None:
            for key, value in values.items():
                if value in (None, ""):
                    continue
                if update.get(key) in (None, "") and previous.get(key) in (None, ""):
                    update[key] = value

        # 本人が「いつもの」を選んだ。改めて「いつものでよろしいですか」とは聞かない（正解 C2）
        update["usual_confirmed"] = True
        drop += ["menu_kind", _PREVIOUS_MINUTES_KEY]
        preset = await _get_patient_default_preset(db, patient)
        if preset:
            _fill_gaps(
                {
                    "menu_id": preset["menu_id"],
                    "menu_name": preset["menu_name"],
                    "duration_minutes": preset["duration_minutes"],
                    "practitioner_id": preset.get("practitioner_id"),
                    "practitioner_name": preset.get("practitioner_name"),
                }
            )
        else:
            latest = await _previous_visit_for_booking(db, await _get_latest_reservation_for_line_user(db, user_id))
            if latest:
                _fill_gaps(
                    {
                        "menu_id": latest.get("menu_id"),
                        "menu_name": latest["menu_name"],
                        "duration_minutes": latest["duration_minutes"],
                    }
                )
    elif named_menu or (menu_hint and not previous.get("menu_kind")):
        # ボタンで保険診療／自費診療／相談したい を選んだあとは、本文に院のメニュー名がそのまま
        # 書かれたときだけメニューを変える。AIの読み取りだけでは変えない（AIは登録の いつもの を
        # 文脈から入れてくることがある。10/8 1:13 の実機：「今日の夕方以降で」で 相談したい が消えた）。
        # 本人がメニューを言った（ボタンの文字を含む）。院のメニュー名が本文にあればそれを使い、
        # 無ければAIの読み取り（menu_hint）を使う。いつもの（登録情報）で上書きしない（正解 C3）。
        # 以前は本文のメニュー名を見ておらず、AIが読めないとメニューが空のまま残り、
        # 登録上のいつもの（マッスルセラピー）で埋まった（2026-09-28 実機・保険延長が消えた件）。
        selected_menu = named_menu or await _resolve_menu(db, str(menu_hint))
        if selected_menu is not None and is_channel_menu_name(selected_menu.name):
            # 予約の入り口のメニュー（「ホームページを見て」など）は患者さんが選べるメニューではない（正解 C14）
            selected_menu = None
        if selected_menu:
            duration = update.get("duration_minutes")
            if not duration and selected_menu.is_duration_variable:
                # 時間を選べるメニューの登録値は刻み・最小値で、施術時間ではない（本番のマッスルセラピーは10分）。
                # 以前はそれを施術時間に入れ、10分刻みの候補を出して確定直前の検算で落ちていた（2026-10-07）。
                # 本人が前に言った分数 → 同じメニューの「いつもの」・前回の分数。無ければ聞く（正解 C8）
                duration = previous.get("stated_duration_minutes") or await _usual_minutes_for_menu(
                    db, user_id=user_id, patient=patient, menu=selected_menu
                )
                duration_unknown = not duration
            elif not duration:
                duration = selected_menu.duration_minutes
            update.update(
                {
                    "menu_id": selected_menu.id,
                    "menu_name": selected_menu.name,
                    "duration_minutes": duration,
                    "menu_explicit": True,
                    "assumed_menu": False,
                }
            )
            # 院のメニュー名を言われたら、ボタンの保険／自費／相談より本人の言葉を優先する
            drop += ["menu_kind", _PREVIOUS_MINUTES_KEY]

    # 本人が担当を明言していれば、登録上の既定より本人の希望を優先する。
    # 名前が出ていないメッセージで施術者一覧を引かない（毎回の問い合わせを避ける）。
    requested_practitioner = None
    if _may_name_practitioner(text, parsed):
        requested_practitioner = await _extract_requested_practitioner(db, text, parsed)
    if requested_practitioner:
        update.update(
            {
                "practitioner_id": requested_practitioner.id,
                "practitioner_name": requested_practitioner.name,
                "assumed_practitioner": False,
                # 本人が担当を言った（指名）。「いつもの」の確認とは別（今日の案内で別の担当を出すかを分ける・CD48）
                "practitioner_named": True,
            }
        )

    # 保険診療（15分固定）で、本人が15分より長い分数を言った → 保険延長・その分数（正解 C17・C10）。
    # 以前は「保険診療40分」が保険診療の15分で計算された（10/20 23:02〜 の実機で3回）。
    # 確認の途中で分数だけ言い直されたとき（メニューは前の箱）も同じ
    if stated_duration:
        current_menu_id = update.get("menu_id") or (None if "menu_id" in drop else previous.get("menu_id"))
        current_menu = await db.get(Menu, int(current_menu_id)) if current_menu_id else None
        if (
            current_menu is not None
            and not current_menu.is_duration_variable
            and int(stated_duration) > int(current_menu.duration_minutes or 0)
            and await _menu_side(db, current_menu) == "insurance"
        ):
            longer = await _menu_for_kind_and_minutes(db, "insurance", int(stated_duration))
            if longer is not None and longer.id != current_menu.id:
                update.update(
                    {
                        "menu_id": longer.id,
                        "menu_name": longer.name,
                        "duration_minutes": int(stated_duration),
                        "menu_explicit": True,
                        "assumed_menu": False,
                    }
                )

    # 施術時間が分からないなら、前に入っていた分数（別のメニューの分数・登録値）も捨てる
    if duration_unknown:
        drop += ["duration_minutes", "assumed_duration"]
    # 患者が指定しなかった条件は登録情報（スタッフ設定のいつもの／初回ルール）で補う。
    # 「いつもの」を押した人だけが良い候補を受け取れる状態を解消するため。
    preview = {**previous, **{key: value for key, value in update.items() if value not in (None, "")}}
    for key in drop:
        preview.pop(key, None)
    # 保険診療／自費診療／相談したい を選んだ人のメニューは、登録上の いつもの・前回 で埋めない
    kind_chosen = bool(preview.get("menu_kind"))
    if not (preview.get("menu_name") and preview.get("duration_minutes") and preview.get("practitioner_id")):
        defaults = await _resolve_booking_defaults(db, user_id=user_id, patient=patient)
        # 施術時間を登録情報（前回）から補うときだけ、前回の分数を確かめる印を付ける
        minutes_from_defaults = preview.get("duration_minutes") in (None, "") and update.get("duration_minutes") in (None, "")
        for key, value in defaults.items():
            if key == _PREVIOUS_MINUTES_KEY and not minutes_from_defaults:
                continue
            # 「いつもの」・前回の分数は、別のメニューのものなので使わない。初回の60分は使う（正解 C8）
            if duration_unknown and key in ("duration_minutes", "assumed_duration") and not defaults.get("first_visit"):
                continue
            if kind_chosen and key in ("menu_id", "menu_name", "assumed_menu"):
                continue
            if preview.get(key) in (None, "") and update.get(key) in (None, ""):
                update[key] = value

    # 20分より短い施術は予約しない（正解 X6'：20分を1枠・オーナー 2026-10-07）。
    # 本人が短く言ったときは「かしこまりました」とだけ返し、20分で探す。固定のメニュー（保険診療15分）はそのまま
    duration_now = update.get("duration_minutes") or (None if "duration_minutes" in drop else previous.get("duration_minutes"))
    if duration_now:
        menu_id = update.get("menu_id") or (None if "menu_id" in drop else previous.get("menu_id"))
        menu = await db.get(Menu, int(menu_id)) if menu_id else None
        if menu is None or menu.is_duration_variable:
            floor = await get_autopilot_min_duration(db)
            if int(duration_now) < floor:
                update["duration_minutes"] = floor
                if stated_duration and int(stated_duration) < floor:
                    _say_before_reply("かしこまりました。")

    return await merge_user_draft(db, user_id, update, drop=tuple(dict.fromkeys(drop)))


async def _booking_menu_for_kind(
    db: AsyncSession,
    *,
    user_id: str,
    patient: Patient,
    kind: str,
    stated_duration: int | None,
    previous: dict,
) -> tuple[dict, bool]:
    """新しい予約で選ばれた保険診療／自費診療／相談したい を、メニューと施術時間にする（正解 C10・C11）。

    返すのは（箱に入れる値, 施術時間がまだ分からないか）。
    - 相談したい：メニューは空のまま。施術時間は 本人が言った → いつもの → 前回（C7）。色は相談の水色
    - 保険診療・自費診療：いつもの・前回のメニューが同じ側なら、そのメニューと分数。
      違えば 自費＝マッスルセラピー（分数は本人が言ったもの・無ければ聞く＝C8）、
      保険＝15分なら保険診療・それより長ければ保険延長（分数が無ければ聞いてから決める）
    """
    said = stated_duration or previous.get("stated_duration_minutes")
    values: dict = {"menu_kind": kind, "menu_explicit": True, "assumed_menu": False}
    preset = await _get_patient_default_preset(db, patient)
    latest = await _previous_visit_for_booking(db, await _get_latest_reservation_for_line_user(db, user_id))
    if kind == "consult":
        minutes = said or (preset or {}).get("duration_minutes") or (latest or {}).get("duration_minutes")
        values["duration_minutes"] = minutes
        if not said and not preset and (latest or {}).get("minutes_unconfirmed") and minutes:
            values[_PREVIOUS_MINUTES_KEY] = minutes
        return values, not minutes and bool(preset or latest)

    if not (said and kind == "insurance"):
        # いつもの・前回のメニューが同じ側なら、それで進める（保険診療は分数で分けるので、分数を言われたらそちら）
        for source, minutes in (
            (preset, getattr(patient, "default_duration", None) if preset else None),
            (latest, (latest or {}).get("duration_minutes")),
        ):
            if not source or not source.get("menu_id"):
                continue
            menu = await db.get(Menu, int(source["menu_id"]))
            if menu is None or not menu.is_active or await _menu_side(db, menu) != kind:
                continue
            if not menu.is_duration_variable:
                minutes = menu.duration_minutes
            if not said and minutes and source is latest and latest.get("minutes_unconfirmed"):
                values[_PREVIOUS_MINUTES_KEY] = minutes
            minutes = said or minutes
            values.update({"menu_id": menu.id, "menu_name": menu.name, "duration_minutes": minutes})
            return values, not minutes

    if kind == "insurance" and not said:
        # 保険診療か保険延長かは分数で決める。まず何分かを聞く（メニューは空のまま）
        return values, True
    menu = await _menu_for_kind_and_minutes(db, kind, int(said or 0))
    if menu is None:
        return values, not said
    minutes = said if menu.is_duration_variable else menu.duration_minutes
    values.update({"menu_id": menu.id, "menu_name": menu.name, "duration_minutes": minutes})
    return values, not minutes


async def _usual_minutes_for_menu(
    db: AsyncSession,
    *,
    user_id: str,
    patient: Patient | None,
    menu: Menu,
) -> int | None:
    """「いつもの」か前回の予約が同じメニューなら、その分数（正解 C8・オーナー 2026-10-07）。

    別のメニューの分数は使わない（前回が保険診療15分の人のマッスルセラピーを15分にしない）。
    「いつもの」に分数が登録されていなければメニューの登録値になるが、時間を選べるメニューでは
    それは施術時間ではないので使わない。
    """
    if patient is not None and getattr(patient, "default_menu_id", None) == menu.id:
        if getattr(patient, "default_duration", None):
            return int(patient.default_duration)
    latest = await _get_latest_reservation_for_line_user(db, user_id)
    if latest and latest.get("menu_id") == menu.id and latest.get("duration_minutes"):
        return int(latest["duration_minutes"])
    return None


async def _menu_named_by_patient(
    db: AsyncSession,
    text: str,
    parsed: dict | None,
    *,
    current_menu_id: int | None,
) -> Menu | None:
    """本人がこの1通で言ったメニュー（正解 C13）。

    本文に院のメニュー名があればそれ。無ければ、AIが院のメニュー一覧に当てはめた名前
    （言い方が違ってもよい：「産後のケア」→産ケア、「パーソナル」→パーソナライズ）。
    言葉を読むのはAI、一覧にそのままある名前かはここで確かめる。AIの読み取りには前の会話の
    メニューが持ち越されることがある（line_parser が previous の menu_name で埋める）ので、
    いま話しているメニューと同じなら、本人が言ったことにしない。
    """
    named = await _menu_named_in_text(db, text)
    if named is not None:
        return named
    hint = str((parsed or {}).get("menu_name") or (parsed or {}).get("menu_hint") or "").strip()
    if not hint or hint == "usual":
        return None
    menu = (
        await db.execute(
            select(Menu)
            .where(Menu.is_active == True, Menu.name == hint, Menu.name.notin_(CHANNEL_MENU_NAMES))  # noqa: E712
            .limit(1)
        )
    ).scalar_one_or_none()
    if menu is None or menu.id == current_menu_id:
        return None
    return menu


async def _menu_named_in_text(db: AsyncSession, text: str) -> Menu | None:
    """本文に院のメニュー名（有効なもの）が入っていれば、そのメニュー。長い名前を優先する。

    名前の一覧は、この1通のために組み立てた院の確定情報（_AUTOPILOT_CLINIC_CONTEXT）から取る。
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    if not normalized.strip():
        return None
    names = [
        str(menu.get("name"))
        for menu in ((_AUTOPILOT_CLINIC_CONTEXT.get() or {}).get("menus") or [])
        if isinstance(menu, dict) and menu.get("name")
    ]
    named = [name for name in names if unicodedata.normalize("NFKC", name) in normalized]
    if not named:
        return None
    return await _resolve_menu(db, max(named, key=len))


async def _reply_setup_start(reply_token: str | None, prefix: str | None = None) -> None:
    if not reply_token:
        return
    message = (
        "予約システムに登録されているCOCO整骨院でのご利用履歴と照合します。\n"
        "お名前をフルネームで入力し、登録済みの電話番号を続けて入力してください。\n"
        "例: 山田 太郎 090-1234-5678"
    )
    if prefix:
        message = f"{prefix}\n{message}"
    await reply_text_with_quick_reply(
        reply_token,
        message,
        _build_setup_retry_quick_reply_items(),
    )


_IDENTITY_RETRY_KEY = "identity_retry"
_IDENTITY_UNCLEAR_KEY = "identity_unclear"
# 本人確認の途中の「行けなくなりました」（正解 CD12）。取消の言葉が無くても、今ある予約の話として覚える
_CANNOT_COME = re.compile(r"(?:行け|いけ|来れ|来られ|伺え|うかがえ)(?:な[くい]|ませ)")
# 本人確認の途中で言われた希望の文（本人確認のあとに反映する・正解 Q32・Q42・P36〜P38）。会話の箱の外に置く
_SETUP_WISH_KEY = "setup_wish_text"
_SETUP_WISH_ON_KEY = "setup_wish_on"  # 覚えた日（その日のうちだけ反映する）
# 前に来たことがある人の言い方（「いつもの」「前回と同じ先生」「前回と同じ施術時間」・Q42）
_ASKS_PREVIOUS_VISIT = setup_wish.ASKS_PREVIOUS_VISIT
# 入力のやり直しを頼む言葉。希望が読めた文は、この言葉があるときだけ、やり直しの依頼かを確かめる
_ASKS_TO_RETYPE = re.compile(r"やり直|やりなお|最初から|始めから|はじめから|入力し直|間違え|まちがえ")
# 「いいえ、明日の10時で」の「いいえ」（正解 A47）。希望の文の中の「だめ」「結構」は、確認への いいえ と読まない
_NO_AT_HEAD = re.compile(r"^\s*(?:いいえ|いえ|いや|ちがい?ます|違い?ます)")
_YES_AT_HEAD = re.compile(r"^\s*(?:はい|うん|ええ)(?=[\s、。,!]|お願い|明|今|来)")


def _remembered_setup_wish(context: dict | None) -> str | None:
    """本人確認の途中で覚えた希望。前の日のものは使わない（Q43：途中の会話はその日のうちだけ）。"""
    context = context or {}
    if context.get(_SETUP_WISH_ON_KEY) != now_jst().date().isoformat():
        return None
    return context.get(_SETUP_WISH_KEY) or None


def _is_about_reservation(text: str | None) -> bool:
    """今ある予約の取消・変更の話か（正解 CD12）。「電話番号を変更しました」は、入力している本人の情報の話。"""
    if not text or _is_booking_or_change_menu_trigger(text) and text.strip() != "変更":
        return False  # リッチメニューの『予約/変更』は、新しく予約したい希望として覚える（正解 A81）
    return bool(
        _CANCEL_WORDS.search(text)
        or _CANNOT_COME.search(text)
        or (_has_change_intent(text) and not re.search(r"電話|番号|名前|氏名|苗字|名字|住所|登録", text))
    )


def _talks_about_booking(text: str | None, *, practitioners: Iterable[str], menus: Iterable[str]) -> bool:
    """まだつながっていない人の1通が、予約の話か（正解 A14）。プログラムだけで見分け、AI には送らない。"""
    rest = line_entry.without_courtesies(text)
    _phone, body = _split_setup_phone(rest)
    _reading, _birth_date, body = _split_reading_and_birth_date(body)
    return line_entry.starts_reservation(
        text, rest,
        said=setup_wish.read_setup_message(body, practitioners=practitioners, menus=menus),
        about_reservation=_is_about_reservation(rest),
        tells_arrival=_is_late_notice(rest) or _tells_early_arrival(rest) or _tells_expected_arrival(rest),
    )


def _only_tells_arrival(text: str | None) -> bool:
    rest = line_entry.without_courtesies(text)
    return line_entry.only_tells_arrival(
        rest, tells_arrival=_is_late_notice(rest) or _tells_early_arrival(rest) or _tells_expected_arrival(rest)
    )


def _name_in_first_message(text: str, *, practitioners: Iterable[str], menus: Iterable[str]) -> str | None:
    """はじめの1通に書かれたお名前（正解 A15）。ふだんの返事の言葉（「了解です」）は、お名前と読まない。"""
    phone, body = _split_setup_phone(text)
    _reading, _birth_date, body = _split_reading_and_birth_date(body)
    said = setup_wish.read_setup_message(body, practitioners=practitioners, menus=menus)
    # 「スミス ジョン 090-…」。電話番号のほかには名前だけのとき
    return extract_full_name(said.name) if said.name else (written_name(body, with_phone=True) if phone else None)


async def _setup_menu_names(db: AsyncSession) -> list[str]:
    menus = (await db.execute(select(Menu).where(Menu.is_active == True))).scalars().all()  # noqa: E712
    return [menu.name for menu in menus if menu.name and not is_channel_menu_name(menu.name)]


async def _setup_wish_kinds(db: AsyncSession, text: str | None) -> frozenset[str]:
    if not text:
        return frozenset()
    return setup_wish.wish_kinds(text, practitioners=await _practitioner_names(db), menus=await _setup_menu_names(db))


def _identity_question(mode: str | None, draft: dict) -> tuple[str, bool]:
    """本人確認の、いまの質問（足りない項目）と、［はい］のボタンが要るか。言う場面が増えても、文はここだけに置く。"""
    if mode == "autopilot_setup_confirm_new":
        return "新規登録として進める場合は「はい」を、入力を訂正する場合は「入力をやり直す」を選んでください。", True
    if mode == "autopilot_setup_reading_birth":
        return "お名前の読み仮名と生年月日を入力してください。\n例: やまだ たろう 1990-04-01", False
    name, phone = draft.get("setup_name"), draft.get("setup_phone")
    if name and not phone:
        return f"{name}さんですね。\n続けて、登録済みのお電話番号を入力してください。\n例: 090-1234-5678", False
    if phone and not name:
        return "お電話番号を受け取りました。\nお名前をフルネームで入力してください。\n例: 山田 太郎", False
    return (
        "お名前をフルネームで入力し、登録済みの電話番号を続けて入力してください。\n例: 山田 太郎 090-1234-5678", False
    )


async def _reply_identity_question(
    reply_token: str | None, *, mode: str | None, draft: dict, lead: str = "", answer: str | None = None, first: bool = False
) -> None:
    """本人確認の質問を（出し直して）聞く。lead は受け取った一言、answer は質問への答え（別の吹き出しにする）。

    first は、合言葉なしの始まりの1通への質問。一度だけ聞くことと、はじめての方の番号の書き方を添える。
    """
    if not reply_token:
        return
    question, with_yes = _identity_question(mode, draft)
    if first:
        question = "ご本人の確認は、はじめの1回だけです。\n\n" + question
        if not draft.get("setup_phone"):
            question += "\nはじめての方は、ご連絡のつく電話番号を入力してください。"
    buttons = _build_setup_retry_quick_reply_items(include_confirm=with_yes)
    if answer is None:
        await reply_text_with_quick_reply(reply_token, lead + question, buttons)
        return
    await _reply_messages(
        reply_token,
        [
            {"type": "text", "text": answer},
            {"type": "text", "text": lead + question, "quickReply": {"items": buttons}},
        ],
    )


async def _answer_during_identity(db: AsyncSession, *, question: str, category: str | None) -> str:
    """本人確認の途中の質問への答え（正解 Q32・A32〜A35・A83・A84）。答えの事実は、いつもの質問と同じ所から取る。"""
    clinic_answer = None
    if category != RESERVATION_STATUS_CATEGORY and not (category == PRICE_CATEGORY and _PRICE_ASKED.search(question)):
        # 院の案内の質問（「保険は使えますか」「駐車場はありますか」）。氏名・電話番号は伏せて読ませる
        read = await parse_line_message(_redact_identity_control_text(question))
        clinic_answer = clinic_faq.answer_for(clinic_faq.topics_asked(question, read)) or None
    if category == PRICE_CATEGORY:
        return clinic_answer or await build_price_guidance_message(db)
    if category == RESERVATION_STATUS_CATEGORY:
        return "\n".join(_no_reservation_found_plan().facts)
    if clinic_answer:
        return clinic_answer
    asked_date, asked_time = _extract_date_time(question)
    lengths = asked_lengths(question)
    parsed = {"date": asked_date, "time": asked_time, "duration_minutes": lengths[-1] if lengths else None}
    facts = await collect_question_facts(db, question, parsed) if category else None
    if not facts:
        return _PHONE_GUIDANCE  # 予約システムの事実で答えられない用件は、答えを作らない
    return await _compose_autopilot_reply(
        "answer_question", {**facts, "patient_message": _redact_identity_control_text(question)}
    )


class _SetupTurn(NamedTuple):
    """本人確認の途中の1通に、入力のほかに入っていたもの。"""

    lead: str  # 今の質問の前に付ける一言（受け取った希望・上限）
    answer: str | None  # 質問への答え
    kinds: frozenset[str]  # 希望の種類
    name: str | None  # この文に打たれた氏名
    about_reservation: bool = False  # 今ある予約の取消・変更の依頼
    over_limit: bool = False  # 上限を超える施術時間を言われた
    aside: bool = False  # 連絡や入力をする時・すでに起きたことの話（「明日入力します」）。希望でも氏名でもない

    @property
    def found(self) -> bool:
        return bool(self.lead or self.answer)


_NO_SETUP_TURN = _SetupTurn("", None, frozenset(), None)
_ANSWERS_AFTER_IDENTITY = "ご本人の確認が済みましたら、続けてご案内します。\n"


async def _receive_hello(db: AsyncSession, *, user_id: str, text: str) -> _SetupTurn:
    """予約の話でない始まりの1通（正解 A15）。お名前・電話番号は受け取る。症状・質問・頼みごとは文ごと覚え、本人確認のあとに答える。

    それ以外は、予約の希望としては覚えない（「10時で大丈夫です」を希望として受けると、二重の予約になる）。
    """
    people, menus = await _practitioner_names(db), await _setup_menu_names(db)
    _phone, body = _split_setup_phone(text)
    _reading, _birth_date, body = _split_reading_and_birth_date(body)
    lead = ""
    if line_entry.wants_answer_later(body) and party_request.read_party_request(body) != party_request.OTHER_PERSON:
        said = setup_wish.read_setup_message(body, practitioners=people, menus=menus).said
        await set_context_value(db, user_id, _SETUP_WISH_KEY, (said or body.strip())[:200])
        await set_context_value(db, user_id, _SETUP_WISH_ON_KEY, now_jst().date().isoformat())
        lead = _ANSWERS_AFTER_IDENTITY
    return _SetupTurn(lead, None, frozenset(), _name_in_first_message(text, practitioners=people, menus=menus))


async def _receive_setup_wish(
    db: AsyncSession, *, user_id: str, text: str, mode: str, draft: dict, context: dict, opening: bool = False
) -> _SetupTurn:
    """本人確認の途中で言われた希望・取消や変更の依頼・質問を受ける（正解 Q32・IN37・CD12・Q11）。

    予約は作らない。希望は文のまま覚え、本人確認が済んだあとに改めて受ける。何も入っていなければ、入力の答えとして読ませる。
    opening は、合言葉なしの始まりの1通。まだつながっていない人の文を AI に送らず、質問も文ごと覚えて、確認のあとに答える（A14）。
    """
    _phone, body = _split_setup_phone(text)
    _reading, birth_date, body = _split_reading_and_birth_date(body)
    # ご本人以外の予約の話は、希望としても氏名としても受けない。電話を案内して質問を続ける（正解 A85 の P36〜P38）
    for_other = party_request.read_party_request(body) == party_request.OTHER_PERSON
    typed_text = party_request.without_other_person(body) if for_other else body  # 氏名の答えは、誰の用件か分からない文からも読む
    if for_other:
        body = party_request.own_request_beside_other_person(body)
    people, menus = await _practitioner_names(db), await _setup_menu_names(db)
    said = setup_wish.read_setup_message(body, practitioners=people, menus=menus)
    remembered = _remembered_setup_wish(context)
    wish, kinds = said.wish, said.kinds
    about_reservation = _is_about_reservation(said.said) and not _has_explicit_new_registration_intent(text)
    if about_reservation and kinds - {setup_wish.BOOKING} and remembered and not (
        _is_about_reservation(remembered) or _CANCEL_WORDS.search(said.said) or _CANNOT_COME.search(said.said)
    ):
        # 「明日の10時に」→「やっぱり15時に変更したいです」。まだ取っていない希望の言い直し
        about_reservation, wish = False, setup_wish.as_restatement(wish)
    if mode == "autopilot_setup_reading_birth" and kinds == {setup_wish.DATE} and setup_wish.looks_like_birth_date(wish):
        kinds = frozenset()  # 年の無い生年月日。入力の答えとして聞き直す
    asks_first = opening and not about_reservation and bool(said.said) and (bool(said.question_category or said.question) or not kinds)
    if asks_first:
        wish, kinds = said.said, kinds | {setup_wish.BOOKING}

    lead, answer, over = "", None, False
    lengths = asked_lengths(wish) if kinds else []
    if lengths and not about_reservation:
        named = [name for name in menus if unicodedata.normalize("NFKC", name) in f"{wish}\n{remembered or ''}"]
        longest = await _longest_minutes_for_menu(db, await _resolve_menu(db, max(named, key=len)) if named else None)
        over = longest is not None and max(lengths) > longest.minutes
        times = int(draft.get(_OVER_LIMIT_COUNT_KEY) or 0) + 1 if over else 0
        if over or draft.get(_OVER_LIMIT_COUNT_KEY):
            await merge_user_draft(db, user_id, {_OVER_LIMIT_COUNT_KEY: times})
        if over:
            lead = longest.note(ask=not longest.fixed, times=times) + "\n"
            wish = without_lengths(wish, longer_than=longest.minutes)
            kinds = setup_wish.wish_kinds(wish, practitioners=people, menus=menus)

    if about_reservation:
        lead = "ご予約のお取り消し・ご変更には、ご本人の確認が必要です。本人確認が済みましたら、続けてご案内します。\n"
        remember = said.said
    elif kinds:
        if remembered and _is_about_reservation(remembered):
            # 取消・変更の希望のあとの日時は、その予約の話。はっきり「予約したい」と言えば、新しい希望に替える
            remember = wish if setup_wish.BOOKING in kinds else f"{remembered}\n{wish}"
        else:
            remember = setup_wish.merge_wishes(remembered, wish, practitioners=people, menus=menus)
        if kinds == {setup_wish.ANYONE}:
            lead += "かしこまりました。\n"  # 担当を決めないので、覚えるものは無い（正解 A71）
        elif setup_wish.USUAL in kinds and kinds <= {setup_wish.USUAL, setup_wish.BOOKING}:
            lead += "「いつもの」のご希望を承りました。本人確認が済みましたら、続けてご案内します。\n"
        elif asks_first:
            lead += _ANSWERS_AFTER_IDENTITY
        elif kinds - {setup_wish.PARTY, setup_wish.BOOKING} or setup_wish.PARTY not in kinds:
            lead += "ご希望を承りました。本人確認が済みましたら、空きを確かめてお取りします。\n"
        if setup_wish.PARTY in kinds:
            lead += party_request.ONE_PERSON_NOTE + "\n"  # 人数は、本人確認のあとの確認と確定にも入れる（正解 A50）
    else:
        remember = None
    if remember is not None:
        await set_context_value(db, user_id, _SETUP_WISH_KEY, remember[:200] or None)
        await set_context_value(db, user_id, _SETUP_WISH_ON_KEY, now_jst().date().isoformat())

    typed_name = said.name
    if not typed_name and typed_text != body:
        typed_name = setup_wish.read_setup_message(typed_text, practitioners=people, menus=menus).name
    name = extract_full_name(typed_name) if typed_name else None
    typed_something = bool(_phone or birth_date or name)
    if not opening and not about_reservation and (
        said.question_category or (not kinds and not typed_something and setup_wish.asks_something(said.said))
    ):
        answer = await _answer_during_identity(db, question=said.question or said.said, category=said.question_category)
    if for_other:
        answer = party_request.OTHER_PERSON_NOTE + (f"\n{answer}" if answer else "")
    return _SetupTurn(lead, answer, kinds, name, about_reservation, over, said.aside)


def _identity_not_found_in_progress(context: dict | None) -> bool:
    """本人確認で該当する人が見つからなかった会話の途中か（入力のやり直し・分からない返事を数えている印がある）。

    Q42 は「本人確認で見つからなかった人」の決め。LINE 登録済みで来院記録が無い人
    （新規登録した直後など）の「いつもの」は、この決めの対象にしない。
    """
    context = context or {}
    return bool(context.get(_IDENTITY_RETRY_KEY) or context.get(_IDENTITY_UNCLEAR_KEY))


async def _forget_identity_progress(db: AsyncSession, user_id: str) -> None:
    """本人確認が終わったとき（済んだ・電話で終わった）に、数えている回数と、覚えた希望を捨てる（正解 Q32・Q42）。"""
    for key in (_IDENTITY_RETRY_KEY, _IDENTITY_UNCLEAR_KEY, _SETUP_WISH_KEY, _SETUP_WISH_ON_KEY):
        await set_context_value(db, user_id, key, None)


async def _end_identity_with_phone(db: AsyncSession, *, user_id: str, reply_token: str | None) -> None:
    """本人確認が見つからないまま続くとき。丁寧にお詫びして医院への電話を案内し、会話を終える。"""
    await _forget_identity_progress(db, user_id)
    await reset_user_conversation(db, user_id, reason="identity_not_found")
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(_phone_guidance_plan()))


async def _registered_before_creating(
    db: AsyncSession, user_id: str, *, name: str, phone: str, reading: str | None, birth_date: date | None
) -> tuple[Patient | None, bool]:
    """新しい患者の行を作る直前の確かめ（正解 A9・A12・A13・CD66）。返すのは（もう登録済みの本人, 作ってよいか）。

    「新規登録」と言って進んだ人も、ここで今ある患者さんと照らす。止めた・別の LINE とつながっている人が、別の行で動き出さない。
    同じ番号の登録を同時に進めない鍵を先に取るので、2つの LINE から同時に来ても行は1つ。
    """
    await lock_patients_by_phone(db, phone)
    if linked := await _find_line_patient(db, user_id):
        # ［はい］の二度押しなら、いま作った本人。別の患者さんの LINE なら作らない
        mine = compare_name(linked, name, reading=reading, birth_date=birth_date) is NameMatch.SAME
        return (linked if mine and normalize_phone(linked.phone) == phone else None), False
    same, unsure = [], False
    for patient in await find_patients_by_phone(db, phone):
        match = compare_name(patient, name, reading=reading, birth_date=birth_date)
        same += [patient] if match is NameMatch.SAME else []
        unsure = unsure or match is NameMatch.UNSURE
    if len(same) == 1:
        return same[0], False
    if same or unsure:
        return None, False
    if reading and birth_date:
        by_reading = await find_patients_by_reading_and_birth_date(db, reading, birth_date)
        if by_reading:
            return (by_reading[0], False) if len(by_reading) == 1 else (None, False)
    return None, True


async def _identity_not_found_again(
    db: AsyncSession, *, user_id: str, reply_token: str | None, context: dict, lead: str = ""
) -> bool:
    """見つからなかった人が新規登録を断った・「いつもの」と言った（Q42）。1回目は入力のやり直し、続けば電話。"""
    retry = int(context.get(_IDENTITY_RETRY_KEY) or 0) + 1
    if retry >= 2:
        await _end_identity_with_phone(db, user_id=user_id, reply_token=reply_token)
        return True
    await set_context_value(db, user_id, _IDENTITY_RETRY_KEY, retry)
    await reset_user_conversation(db, user_id, mode="autopilot_setup_name_phone", reason="identity_retry")
    await _reply_setup_start(
        reply_token,
        lead + "新規登録には進まず、入力をやり直します。以前に別のお名前・電話番号でご登録されていた場合は、そちらでお試しください。",
    )
    return True


async def _handle_autopilot_setup_message(
    db: AsyncSession,
    *,
    user_id: str,
    text: str,
    reply_token: str | None,
    display_name: str | None,
    state: dict,
    opening: _SetupEntry | None = None,
) -> bool:
    """氏名単独照合を行わないLINE連携セットアップ。合言葉か、合言葉なしの始まりの1通（opening・正解 A14・A15）で始まる。"""
    mode = state.get("mode")
    draft = state.get("draft") or {}

    if text.strip() == AUTOPILOT_SETUP_KEYWORD:
        await reset_user_conversation(db, user_id, mode="autopilot_setup_name_phone", reason="setup_started")
        await set_context_value(db, user_id, _SETUP_WISH_KEY, None)
        await set_context_value(db, user_id, _SETUP_WISH_ON_KEY, None)
        await _remember_identity_was_asked(db, user_id, _SetupEntry.GOING.value)
        clear_debounce(user_id)
        await _reply_setup_start(reply_token, "ご利用ありがとうございます。")
        return True

    if mode not in _AUTOPILOT_SETUP_MODES:
        return False

    if not opening and _says_only_stop_procedure(text):
        # 本人確認の最中の「やっぱりやめます」「また連絡します」（正解 Q08）。入力した内容を捨てて終える
        await set_context_value(db, user_id, _SETUP_WISH_KEY, None)
        await set_context_value(db, user_id, _SETUP_WISH_ON_KEY, None)
        await _stop_procedure(
            db, user_id=user_id, reply_token=reply_token, patient=None, mode=mode, reason="identity_setup_stopped"
        )
        return True

    context = state.get("context_data") or {}
    # 新しい登録の確認への同意だけの文は、希望や質問として読まない（「予約します」「お願いします」・正解 P38 A03・CD71）
    agrees = mode == "autopilot_setup_confirm_new" and confirmation.agrees_only(text, confirmation.REGISTER)
    # 希望や質問が読めた文は、AI の「入力のやり直し」の判定に回さない（「やっぱり15時で」で、入力した氏名を捨てない）。
    # 「やり直したい」「間違えました」があるときだけ、先にやり直しかを確かめる
    asks_to_retype = not opening and bool(_ASKS_TO_RETYPE.search(text or ""))
    turn = _NO_SETUP_TURN
    if opening is _SetupEntry.HELLO:
        turn = await _receive_hello(db, user_id=user_id, text=text)
    elif not agrees and not asks_to_retype:
        turn = await _receive_setup_wish(
            db, user_id=user_id, text=text, mode=mode, draft=draft, context=context, opening=bool(opening)
        )
    if opening:
        if opening is _SetupEntry.START and turn.answer and not turn.lead:
            # ご本人以外の予約の話だけ。電話を案内し、ご本人の確認は始めない（正解 A85）
            await reset_user_conversation(db, user_id, reason="other_person_only")
            await reply_to_line(reply_token, turn.answer)
            return True
        turn = turn._replace(lead=_SETUP_OPENINGS[opening] + turn.lead)
    control = {}
    if not turn.found:
        control = await classify_conversation_control(_redact_identity_control_text(text), "identity_setup")
    if control.get("action") == "restart_identity" and control.get("confidence") != "low":
        await reset_user_conversation(db, user_id, mode="autopilot_setup_name_phone", reason="identity_restart")
        clear_debounce(user_id)
        await _reply_setup_start(reply_token, "承知しました。本人確認の入力を最初からやり直します。")
        return True

    if asks_to_retype and not agrees:
        turn = await _receive_setup_wish(db, user_id=user_id, text=text, mode=mode, draft=draft, context=context)
    if turn.answer is not None:
        logger.info("Autopilot: question during identity setup (mode=%s)", mode)

    if mode == "autopilot_setup_name_phone":
        phone = _extract_phone_from_setup_message(text)
        beside_wish = bool(turn.found or turn.aside)
        written = turn.name if beside_wish else written_name(_split_setup_phone(text)[1], with_phone=bool(phone))
        if written:
            name = written.replace(" ", "")
        else:
            # 書かれていなければ、先に書いた名前を残す。それも無ければ LINE の表示名。
            # 希望や質問が混ざった文では、表示名で補わない（別の人の名前で進む）
            name = draft.get("setup_name") or (
                None if beside_wish else extract_full_name("", profile_name=display_name)
            )
        # 片方だけ入力されたとき取れた分を捨てると、患者は毎回ゼロからやり直しになる。
        # 予約のスロットと同じで、埋まった箱は残し、足りない箱だけを聞く。
        if name or phone:
            await merge_user_draft(
                db, user_id, {"setup_name": name, "setup_typed_name": written, "setup_phone": phone}
            )
        written = written or draft.get("setup_typed_name")
        phone = phone or draft.get("setup_phone")
        entered = {"setup_name": name, "setup_phone": phone}
        if _has_explicit_new_registration_intent(text) and name and phone:
            await merge_user_draft(db, user_id, entered)
            await set_user_mode(db, user_id, "autopilot_setup_confirm_new")
            if reply_token:
                await reply_text_with_quick_reply(
                    reply_token,
                    turn.lead
                    + "新規登録として進めます。入力内容が正しければ「はい」を、訂正する場合は「入力をやり直す」を選んでください。",
                    _build_setup_retry_quick_reply_items(include_confirm=True),
                )
            return True
        if not name or not phone:
            await _reply_identity_question(
                reply_token, mode=mode, draft=entered, lead=turn.lead, answer=turn.answer, first=bool(opening)
            )
            return True

        await merge_user_draft(db, user_id, entered)
        patient = await find_unique_patient_by_phone(db, phone)
        # 電話番号が合っても、名前が違う・言い切れないとき（家族の番号など）はつながず、2段目へ（正解 A9・CD66）
        if patient and compare_name(patient, written or name) is NameMatch.SAME:
            await _complete_autopilot_setup(db, user_id, reply_token, patient, replay_wish=True)
            return True

        next_mode = "autopilot_setup_reading_birth"
        await set_user_mode(db, user_id, next_mode)
        await _reply_identity_question(
            reply_token, mode=next_mode, draft=entered,
            lead=turn.lead + "電話番号では照合できませんでした。\n", answer=turn.answer,
        )
        return True

    if mode == "autopilot_setup_reading_birth":
        if turn.found:
            reading, birth_date, _rest = _split_reading_and_birth_date(_split_setup_phone(text)[1])
        else:
            reading, birth_date = _extract_reading_and_birth_date(text)
        if not reading or not birth_date:
            await _reply_identity_question(reply_token, mode=mode, draft=draft, lead=turn.lead, answer=turn.answer)
            return True
        await merge_user_draft(db, user_id, {"setup_reading": reading, "setup_birth_date": birth_date.isoformat()})
        patient = await find_unique_patient_by_reading_and_birth_date(db, reading, birth_date)
        if patient:
            await _complete_autopilot_setup(db, user_id, reply_token, patient, replay_wish=True)
            return True

        next_mode = "autopilot_setup_confirm_new"
        await set_user_mode(db, user_id, next_mode)
        await _reply_identity_question(
            reply_token, mode=next_mode, draft=draft, answer=turn.answer,
            lead=turn.lead + "ご利用履歴を確認できませんでした。入力内容が正しいかご確認ください。",
        )
        return True

    if mode == "autopilot_setup_confirm_new":
        if turn.about_reservation:
            # 照合で見つからなかった人の、取消・変更の依頼（正解 P38 A17・A48）。新しい登録には進めず、電話を案内して終える
            await _forget_identity_progress(db, user_id)
            await _reply_no_reservation_found(
                db, user_id=user_id, reply_token=reply_token,
                notification="LINE取消・変更要確認: 本人確認で見つからなかった方",
            )
            return True
        wants_usual = setup_wish.USUAL in turn.kinds
        # 「はい、明日の10時でお願いします」は、同意と希望の両方（Claude Code が決めたこと。上限を超える分数があれば先に伝える）
        agrees = agrees or bool(
            turn.kinds and not wants_usual and not turn.over_limit and turn.answer is None and _YES_AT_HEAD.search(text)
        )
        if not agrees:
            if wants_usual or (turn.found and _NO_AT_HEAD.search(text)):
                # 新規登録には進めない（Q42・A47）。一緒に言われた希望は覚えたまま、入力のやり直しを案内する
                return await _identity_not_found_again(
                    db, user_id=user_id, reply_token=reply_token, context=context, lead=turn.lead
                )
            if turn.found:
                # 希望・質問・上限を超える分数。意味は分かっているので、分からない返事に数えない（正解 Q30）
                await _reply_identity_question(reply_token, mode=mode, draft=draft, lead=turn.lead, answer=turn.answer)
                return True
            if confirmation.read_answer(text, kind=confirmation.REGISTER) == confirmation.NO:
                # 新規登録には進めない（Q42）。氏名・電話番号の入力のやり直しを案内し、それでも見つからなければ電話
                return await _identity_not_found_again(db, user_id=user_id, reply_token=reply_token, context=context)
            # 意味の分からない返事。1回目は同じ確認を出し直す・2回目は最初からやり直し・3回目は電話（I1〜I2 と同じ数え方・Q42）
            unclear = int(context.get(_IDENTITY_UNCLEAR_KEY) or 0) + 1
            if unclear == 1:
                await set_context_value(db, user_id, _IDENTITY_UNCLEAR_KEY, unclear)
                await _reply_identity_question(reply_token, mode=mode, draft=draft)
                return True
            if unclear == 2:
                await set_context_value(db, user_id, _IDENTITY_UNCLEAR_KEY, unclear)
                await reset_user_conversation(db, user_id, mode="autopilot_setup_name_phone", reason="identity_unclear")
                await _reply_setup_start(reply_token, "うまく読み取れませんでした。お手数ですが、最初からやり直します。")
                return True
            await _end_identity_with_phone(db, user_id=user_id, reply_token=reply_token)
            return True
        name = draft.get("setup_name")
        phone = draft.get("setup_phone")
        if not name or not phone:  # 電話番号が無いと、今ある患者さんと照らせない（A9）
            await set_user_mode(db, user_id, "autopilot_setup_name_phone")
            if reply_token:
                await reply_to_line(reply_token, "新規登録のため、お名前をフルネームで入力し、電話番号を続けて入力してください。")
            return True
        birth_raw = draft.get("setup_birth_date")
        birth_date = date.fromisoformat(birth_raw) if birth_raw else None
        name, reading = draft.get("setup_typed_name") or name, draft.get("setup_reading")
        known, may_create = await _registered_before_creating(
            db, user_id, name=name, phone=phone, reading=reading, birth_date=birth_date
        )
        if known:
            await _complete_autopilot_setup(db, user_id, reply_token, known, replay_wish=True)
            return True
        if not may_create:
            await _end_identity_with_phone(db, user_id=user_id, reply_token=reply_token)
            return True
        # 作る行とつなぐことは1回の書き込み。途中で落ちても、つながっていない行だけが残らない
        patient = await create_new_patient(
            db, name=name, phone=phone, line_id=user_id, reading=reading, birth_date=birth_date
        )
        await _complete_autopilot_setup(db, user_id, reply_token, patient, replay_wish=True, newcomer=True)
        return True

    return False


_VAGUE_TIME_PERIOD = re.compile(r"午前(?:中)?|午後|夕方|夜|晩|朝|morning|afternoon|evening|night", re.IGNORECASE)
# 本人が「午後」のように時間帯だけを言い、時刻を言っていない（その時間帯の空きを候補で出す・正解 D3）。
# 「いつものでよろしいですか」への「はい」のように、時間帯の言葉が無い次の1通でも覚えておく。
# 以前は今の1通だけを見ていて、AIの読み取りが「午後」から補った14:00を、本人が言った時刻として
# 1つだけ確認した（2026-11-05 22:06 の実機）。
_VAGUE_TIME_KEY = "vague_time_period"


def _has_vague_time_period(text: str) -> bool:
    return bool(_VAGUE_TIME_PERIOD.search(text or ""))


def _vague_time_words(text: str, draft: dict | None) -> str:
    """時間帯の言葉。今の1通にあればそれ、時刻を言い直していなければ前に言われたもの。

    「午後3時で」「朝9時から」「午前中は仕事なので3時で」のように、時刻も言っているときは、その時刻が先（正解 D10・CD56）。
    """
    if asks_for_clock(text, (draft or {}).get("time")):
        return ""
    if _has_vague_time_period(text):
        return text
    if _mentions_clock_time(text):
        return ""
    return str((draft or {}).get(_VAGUE_TIME_KEY) or "")


def _vague_time_window(text: str) -> tuple[int, int] | None:
    """曖昧な時間帯表現から (開始分, 終了分) を返す。無ければ None。"""
    t = text or ""
    if re.search(r"午前|朝|morning", t, re.IGNORECASE):
        return (0, 12 * 60)
    if re.search(r"夕方|evening", t, re.IGNORECASE):
        return (16 * 60, 24 * 60)
    if re.search(r"夜|晩|night", t, re.IGNORECASE):
        return (18 * 60, 24 * 60)
    if re.search(r"昼", t):
        return (11 * 60, 14 * 60)
    if re.search(r"午後|afternoon", t, re.IGNORECASE):
        return (12 * 60, 24 * 60)
    return None


# 担当の名指しがありうる文の目印（施術者の一覧を引く前の絞り込み）。「院長」だけの言い方（「院長がいいです」）・
# 「上田さんで」のように「先生」の無い言い方も含める
# 指名を取り下げる言い方（「時田でなくても大丈夫です」）も、名前を表から読んで確かめる目印に含める
_NAMES_PRACTITIONER_HINT = re.compile(r"先生|担当|院長|さん|様|でなく|じゃなく|ではなく|以外")


async def _practitioner_names(db: AsyncSession) -> list[str]:
    """予約を受けられる施術者の名前（施術者の表から読む。名前を決め打ちしない）。"""
    rows = (await db.execute(select(Practitioner).where(Practitioner.bookable()))).scalars().all()
    return [p.name for p in rows if p.name]


def _may_name_practitioner(text: str, parsed: dict | None) -> bool:
    """この1通に、担当の名指しがありうるか。ありうるときだけ、施術者の一覧を引いて確かめる。

    AI が担当を返したとき・「先生」「担当」「院長」「さん」「様」があるとき。
    """
    return bool((parsed or {}).get("practitioner") or _NAMES_PRACTITIONER_HINT.search(text or ""))


async def _names_if_hinted(db: AsyncSession, text: str) -> list[str]:
    """名指しがありうる文のときだけ、施術者の名前を表から読む（毎回の問い合わせを避ける）。"""
    return await _practitioner_names(db) if _NAMES_PRACTITIONER_HINT.search(text or "") else []


def _without_unsaid_wishes(text: str, parsed: dict | None, *, shown_practitioner: str | None = None) -> dict | None:
    """確認への返事から、本人が言っていない日付・時刻・施術時間・担当を外す（正解 E4・Q36・Q27）。

    AI は「はい、大丈夫です。駐車場はありますか？」にも、いつもの分数・担当や違う日付を補って返す（2026-12-24 本物の Gemini）。
    補った値を別の希望と読むと、「はい」が何度でも聞き直しになる。担当は、見せている人と同じ名前のときだけ外す
    （「はい、うえだで」のように、名前をかなで書く人がいるため）。日本語の文字が無い文は、言葉の手がかりを読めないので外さない。

    日付・時刻・施術時間のどれかを本人が言っている文では、何も外さない。「やっぱり12時からにしたいです」から AI が足した日付だけを
    外すと、残りが確認と同じ値になり、言い直しを「はい」と読んで予約を入れてしまう（正解 E4・D13）。
    """
    if not parsed or not _JAPANESE_CHAR.search(text or ""):
        return parsed
    if _says_a_date(text) or _says_a_time(text) or _stated_duration(text, parsed) is not None:
        return parsed
    kept = dict(parsed)
    for field in ("date", "time", "duration_minutes"):
        if kept.get(field):
            kept[field] = None
    name = re.sub(r"\s", "", str(kept.get("practitioner") or ""))
    shown = re.sub(r"\s", "", shown_practitioner or "")  # 表の名前は「姓 名」、AI の答えは姓だけのことがある
    if name and shown and (name in shown or shown in name) and name not in text and not _NAMES_PRACTITIONER_HINT.search(text):
        kept["practitioner"] = None
    return kept


async def _without_the_shown_practitioner(
    db: AsyncSession, text: str, parsed: dict | None, draft: dict
) -> dict | None:
    """取消の確認への返事から、AI が補った「確認している予約の担当」を外す（正解 E4・Q07）。

    「行けなくなりました」に、AI がいつもの担当を補って返す（2026-12-24 本物の Gemini）。別の希望と読むと、いつまでも取り消せない。
    別の担当の名前は外さない（「はい、うえだで」）。
    """
    name = re.sub(r"\s", "", str((parsed or {}).get("practitioner") or ""))
    if not name or name in re.sub(r"\s", "", text or "") or _NAMES_PRACTITIONER_HINT.search(text or ""):
        return parsed
    for reservation_id in _cancel_question_shown(draft):
        reservation = await db.get(Reservation, reservation_id)
        shown = re.sub(r"\s", "", (await _name_of_practitioner(db, reservation.practitioner_id) if reservation else "") or "")
        if shown and (name in shown or shown in name):
            return {**parsed, "practitioner": None}
    return parsed


async def _read_answer(
    db: AsyncSession,
    text: str,
    parsed: dict | None = None,
    *,
    kind: str = confirmation.BOOKING,
    shown_practitioner: str | None = None,
    **kwargs,
) -> str:
    """取消のほかの確認への返事を読む（confirmation.read_answer）。kind は確認の種類。

    施術者の名指しは、AI が担当を返さなくても「はい」と読まない（旅 J21）。「早めにお願いします」は、AI が向きを返さなくても
    別の時間を探す話で、確認への「はい」ではない（正解 F12・CD93）。変更の確認のほかでの「変更でお願いします」も同じ。
    """
    asks_change = kind not in {confirmation.CHANGE, confirmation.KEEP} and _wants_change_in_words(text)
    answer = confirmation.read_answer(
        text,
        _without_unsaid_wishes(text, parsed, shown_practitioner=shown_practitioner),
        kind=kind,
        practitioner_names=await _names_if_hinted(db, text),
        wants_other=asks_change or _relative_words_direction(text) is not None,
        **kwargs,
    )
    return _answer_unless_party_untold(answer)


def _answer_unless_party_untold(answer: str) -> str:
    """1名分だとまだ伝えていない確認への「はい、2人でお願いします」では、予約を作らない（正解 A50・P19）。

    Claude Code が決めたこと：2人分取れたと思わせないよう、1名分だと入れた同じ確認を出してから、改めて「はい」を受ける。
    """
    untold = _ONE_PERSON_NOTICE.get() == "said" and answer == confirmation.YES
    return confirmation.UNCLEAR if untold else _answer_unless_price_open(answer)


async def _extract_requested_practitioner(
    db: AsyncSession,
    text: str,
    parsed: dict | None = None,
) -> Practitioner | None:
    """患者が示した担当者を返す。解析結果を先に見て、無ければ本文から拾う。

    以前は本文の正規表現だけで判定していたため、名字の後ろに「で」「にして」等の
    指名語が続く形しか通らなかった。実機で「時田先生がいつも担当なんですけど？」
    「だから時田先生の空いてる時間は？」「だから時田先生だって！」の3回とも
    取りこぼし、指名が一度も届かないまま別の施術者を出し続けた（2026-09-04）。
    人の言い方は網羅できないので、判断はLLMに任せ、正規表現は保険として残す。

    施術者の名指し（「上田先生がいいです」「上田さんで」）と院長の名指し（「院長先生がいいです」）は、AI が担当を
    返さなくても（別の人を返しても）、本文の言い方から引く（旅 J20・J21）。名前は施術者の表から読む。
    「上田先生に聞きたいことがあります」「上田先生でも構いません」は名指しではないので、AI が担当を返しても動かさない。
    """
    practitioners = [
        p
        for p in (
            await db.execute(select(Practitioner).where(Practitioner.bookable()))
        ).scalars().all()
        if p.name
    ]
    names = [p.name for p in practitioners]

    named = (parsed or {}).get("practitioner")
    body = unicodedata.normalize("NFKC", text or "")
    # ⓪ 名指しは、AIの読み取りに関係なく、本文の言い方から引く。院長は役職（role=院長）で引く
    # （AIが「時田」と読み替えるかに頼らない）。名前の名指しとあわせて、あとに言ったほうを採る
    by_name = confirmation.nomination_at(body, names)
    director_at = confirmation.director_nomination_at(body)
    if by_name is not None and (director_at is None or by_name[0] > director_at):
        return next(p for p in practitioners if p.name == by_name[1])
    if director_at is not None:
        director = next((p for p in practitioners if getattr(p, "role", None) == "院長"), None)
        if director is not None:
            return director
        if by_name is not None:
            return next(p for p in practitioners if p.name == by_name[1])

    # ① 解析結果の指名。名前（どの部分でも）の完全一致だけを採る（推測で別人に紐づけない）。
    # さらに、その名前か「院長」がこの1通にあるときだけ採る。AIは前回・いつもの 担当を文脈から
    # 入れてくることがある（10/20 の実機：「40分でお願いしたい」で時田が入り、上田の確認から担当が消えた・B2）
    if isinstance(named, str) and named.strip():
        wanted = re.sub(r"(?:先生|さん|様)$", "", named.strip())
        for p in practitioners:
            parts = {p.name, *p.name.split()}
            if not wanted or wanted not in parts:
                continue
            if confirmation.mentions_without_nominating(body, [p.name]):
                continue
            if any(part in body for part in parts) or ("院長" in body and getattr(p, "role", None) == "院長"):
                return p

    # ② AI が担当を返さなくても、その人の空きを尋ねているなら、その人の話（「時田先生、一日空いてないの？」。
    # 2026-12-25 の実機：AI が担当を返さず、前に案内した別の担当の枠を出し直した・正解 D21）
    asked = confirmation.asked_openings_of(body, names)
    if asked == "院長":
        return next((p for p in practitioners if getattr(p, "role", None) == "院長"), None)
    return next((p for p in practitioners if p.name == asked), None)


def _format_date_with_weekday_jp(d: date) -> str:
    weekday = ["月", "火", "水", "木", "金", "土", "日"][d.weekday()]
    return f"{d.month}/{d.day}({weekday})"


def _slot_start_minutes(slot: dict) -> int | None:
    try:
        hour, minute = map(int, str(slot.get("start")).split(":"))
    except (TypeError, ValueError):
        return None
    return hour * 60 + minute


def _offered_slot_bounds(offered: list[dict], target_date: date) -> tuple[int | None, int | None]:
    """提示済み候補のうち、対象日の最早・最遅の開始時刻（分）を返す。"""
    minutes = [
        value
        for slot in offered
        if slot.get("date") == target_date.isoformat()
        and (value := _slot_start_minutes(slot)) is not None
    ]
    return (min(minutes), max(minutes)) if minutes else (None, None)


def _to_offered_slots(candidates: list[dict]) -> list[dict]:
    """交渉のための覚え書きを作る。**患者に見せた候補そのものではない。**

    行き先は draft の `autopilot_offered_slots`。担当者名もラベルも落ちるので、
    ここから患者に見せた文言は復元できないし、**ここから予約を作ってもいけない。**
    使い道は3つだけ（前回提示の日付／「もっと早く・遅く」の検索窓／
    「候補提示済み」フラグ）。役割の説明は app/services/offered_slots.py の
    DRAFT_KEY の上に書いてある。

    患者に見せた候補は `offered_slots.new_offer` で `autopilot_offer` に入れる。
    """
    return [
        {
            "date": candidate.get("date"),
            "start": candidate.get("start"),
            "end": candidate.get("end"),
            "practitioner_id": candidate.get("practitioner_id"),
        }
        for candidate in candidates
    ][:5]


def _parse_iso_date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


async def _search_negotiated_candidates(
    db: AsyncSession,
    *,
    target_date: date,
    filters: SlotFilters,
    duration_minutes: int,
    preferred_practitioner_id: int | None,
    desired_time: time,
    earliest_offered: int | None,
    latest_offered: int | None,
    same_day_only: bool = False,
    exclude_reservation_id: int | None = None,
    preferred_first: bool = False,
    only_preferred: bool = False,
    avoid_patient_id: int | None = None,
) -> list[dict]:
    """条件変更を反映した候補を、同日優先・見つからなければ後続日で探す。

    only_preferred：指名の担当だけを探す（別の担当で埋めない・正解 D8・CD48）。
    avoid_patient_id：新しい予約のとき、この患者さん自身のご予約と重なる枠を候補にしない（変更は exclude_reservation_id で足りる）。"""

    def _matches_direction(candidate) -> bool:
        start_min = candidate.start_time.hour * 60 + candidate.start_time.minute
        if filters.earlier and earliest_offered is not None:
            if candidate.date == target_date and start_min >= earliest_offered:
                return False
        if filters.later and latest_offered is not None:
            if candidate.date == target_date and start_min <= latest_offered:
                return False
        return True

    for search_days in ((1,) if same_day_only else (1, 7)):
        scored = await build_candidates_over_days(
            db,
            target_date,
            desired_time,
            duration_minutes,
            preferred_practitioner_id=preferred_practitioner_id,
            window_start_min=filters.window_start_min,
            window_end_min=filters.window_end_min,
            exclude_dates=filters.exclude_dates,
            exclude_weekdays=filters.exclude_weekdays,
            max_results=3,
            search_days=search_days,
            exclude_reservation_id=exclude_reservation_id,
            preferred_first=preferred_first,
            only_preferred=only_preferred,
            avoid_patient_id=avoid_patient_id,
        )
        matched = [candidate.to_dict() for candidate in scored if _matches_direction(candidate)]
        if matched:
            return matched
    return []


def _preferred_practitioner_context(draft: dict | None, candidates: list[dict] | None) -> dict:
    """希望担当の枠を出せなかった事実を、返信の材料として必ず渡す。

    候補生成は希望担当で埋まらなければ他の担当で補う（slot_scorer の仕様）。
    黙って別の人を並べると「指名を無視された」と受け取られる。
    2026-09-04 実機: 時田を3回指名されたのに、理由を言わないまま
    別の施術者の枠だけを出し続けてループになった。
    """
    draft = draft or {}
    name = draft.get("practitioner_name")
    practitioner_id = draft.get("practitioner_id")
    if not name or not practitioner_id:
        return {}
    matched = [
        candidate
        for candidate in (candidates or [])
        if candidate.get("practitioner_id") == practitioner_id
    ]
    return {
        "preferred_practitioner": {
            "name": name,
            "has_candidate": bool(matched),
            "candidate_count": len(matched),
            "total_candidates": len(candidates or []),
        }
    }


def _date_shift_context(requested_date: date, candidates: list[dict]) -> dict:
    """提示する候補が希望日と違う日になっていれば、その事実を返信の材料に含める。

    同日で見つからないと探索を7日先まで広げる仕様のため、黙っていると
    「何も言っていないのに別の日が出てきた」という受け取られ方になる。
    """
    candidate_dates = []
    for candidate in candidates or []:
        parsed = _parse_iso_date(candidate.get("date"))
        if parsed and parsed not in candidate_dates:
            candidate_dates.append(parsed)
    if not candidate_dates or candidate_dates == [requested_date]:
        return {}
    return {
        "requested_date": _format_date_with_weekday_jp(requested_date),
        "candidates_on_other_dates": True,
        "candidate_dates": [_format_date_with_weekday_jp(d) for d in candidate_dates],
    }


_LATE_NOTICE = re.compile(r"遅刻|遅れ|遅く(?:な|着)")
# 「返信が遅くなりすみません」は、来るのが遅れる連絡ではない
_LATE_REPLY = re.compile(r"(?:連絡|返信|返事|お?返答)(?:が|も|を)?(?:大変|すっかり|少し|ちょっと)?(?:遅れ|遅く)")
# 着く見込みを言っている文（「14時半には着きます」「15時過ぎになりそう」・正解 Q31・CD11）
_EXPECTED_ARRIVAL = re.compile(
    r"(?:時|分|半|:\d{2})(?:頃|ごろ|くらい|ぐらい|過ぎ|すぎ|前)?(?:(?:まで)?に(?:は)?)?(?:着[きくけい]|到着)"
    r"|(?:時|分|半|:\d{2})(?:頃|ごろ|くらい|ぐらい|過ぎ|すぎ|前)?に(?:は)?なり(?:そう|ます)"
)
_ASKS_INSTEAD_OF_TELLING = re.compile(r"して|したい|変更|変え|ずら|お願い|空い|空き|予約|取れ|取り|ですか|ますか|[?]")
# 遅刻の案内を返した印（予約が2件以上の人）。次の1通の「15時にして」を、変更として受けるために使う
_LATE_NOTICE_ANSWERED_KEY = "late_notice_answered_at"
# ホットペッパーの予約の案内をした印。次の1通の「わかりました」「15時にして」を、新しい予約の希望と取り違えないために使う
_HOTPEPPER_GUIDED_KEY = "hotpepper_guided"
_HOTPEPPER_WORDS = re.compile(r"ホットペッパー|ホットペーパー|ホッペ|hot\s*pepper", re.IGNORECASE)

_RETRY_GUIDANCE = "理解できなかった場合、お手数ですが最初からやり直してください。"
_PHONE_GUIDANCE = clinic_faq.CALL_THE_CLINIC


def _retry_guidance_plan() -> ReplyPlan:
    return ReplyPlan(facts=[_RETRY_GUIDANCE], keep=["最初からやり直してください"])


def _chat_change_guidance_plan(reservation_count: int) -> ReplyPlan:
    """予約のある人への、遅刻・相談の案内。時間の変更はチャットでできることを先に伝える。"""
    facts = ["ご予約のお時間の変更でしたら、このチャットで承れます。"]
    if reservation_count == 1:
        facts.append("変更をご希望でしたら、ご希望の日時をお知らせください。")
    else:
        facts.append("変更をご希望でしたら、どのご予約かと、ご希望の日時をお知らせください。")
    facts.append("それ以外のご相談は、" + _PHONE_GUIDANCE)
    return ReplyPlan(facts=facts, keep=["このチャット", *clinic_faq.CALL_THE_CLINIC_KEEP])


def _duration_question_plan(menu_name: str | None = None) -> ReplyPlan:
    if menu_name:
        return ReplyPlan(ask=f"{menu_name}の施術時間は何分をご希望ですか？", ask_about="施術時間", keep=["何分"])
    return ReplyPlan(
        ask="施術時間は何分をご希望ですか？メニューがお決まりでしたら、メニュー名でも承ります。",
        ask_about="施術時間",
        keep=["何分"],
    )


def _late_notice_plan() -> ReplyPlan:
    """遅刻の連絡への返事（正解 I4・オーナー 2026-10-07）。予約が何件あっても同じ文で、どの予約かは聞かない（正解 Q31）。

    ちょっとした遅れはただの連絡（施術時間でスタッフが調整する）。後の予約が詰まっていれば
    施術時間が短くなる場合があることと、大きく遅れるならお時間の変更をこのチャットで受けられることを伝える。
    """
    facts = [
        "ご連絡ありがとうございます。",
        "後のご予約の状況によっては、施術時間が短くなる場合がございます。",
        "ご予約のお時間の変更でしたら、このチャットで承れます。",
    ]
    return ReplyPlan(facts=facts, keep=["施術時間が短くなる", "このチャット"])


def _only_hotpepper_bookings(upcoming: list[Reservation]) -> bool:
    """これからの予約が、ホットペッパーで取った予約だけか。この人には「このチャットで承れます」と言わない（正解 CD63）。"""
    return bool(upcoming) and all(is_hotpepper_booking(reservation) for reservation in upcoming)


def _hotpepper_late_notice_plan(upcoming: list[Reservation]) -> ReplyPlan:
    """ホットペッパーの予約だけの人の、遅刻の連絡への返事（正解 I4・CD63）。変更の道だけを案内に差し替える。"""
    plan = hotpepper_guidance_plan(upcoming, lead=_late_notice_plan().facts[:2])
    return replace(plan, keep=["施術時間が短くなる", *plan.keep])


def _tells_expected_arrival(text: str) -> bool:
    """着く見込みの連絡か。時刻が入っていても、その時刻への変更の依頼ではない（正解 Q31・CD11）。

    「15時にして」のような頼む言い方・今日ではない日が入っていれば、連絡とは読まない。
    「30分遅らせてください。20分前に着きます」は、開始をずらす変更の依頼（正解 F9）。
    """
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))
    if not _EXPECTED_ARRIVAL.search(normalized) or _ASKS_INSTEAD_OF_TELLING.search(normalized):
        return False
    if _shift_request_minutes(normalized) is not None or _shift_word_without_amount(normalized):
        return False
    return not _mentions_explicit_date(re.sub(r"今日|本日", "", normalized))


def _late_notice_was_just_answered(context: dict | None) -> bool:
    """直前に、遅刻の案内を返したばかりか（予約が2件以上の人。1件の人は変更を受ける場面になっている）。"""
    try:
        answered = datetime.fromisoformat(str((context or {}).get(_LATE_NOTICE_ANSWERED_KEY)))
    except ValueError:
        return False
    return timedelta(0) <= now_jst() - answered < _LATE_NOTICE_FOLLOWUP_WINDOW


def _hotpepper_just_guided(context: dict | None) -> dict:
    """直前に、ホットペッパーの予約の案内を返したばかりなら、その印（about・ids）。違えば空。"""
    guided = (context or {}).get(_HOTPEPPER_GUIDED_KEY) or {}
    try:
        answered = datetime.fromisoformat(str(guided.get("at")))
    except ValueError:
        return {}
    return guided if timedelta(0) <= now_jst() - answered < _LATE_NOTICE_FOLLOWUP_WINDOW else {}


def _accepts_guidance(text: str) -> bool:
    """案内への「わかりました」「はい、ありがとうございます」だけの文か。「お願いします」は、頼みとも読めるので含めない。"""
    words = re.sub(r"^(?:は+い|うん|ええ)", "", _answer_words(text))
    return "?" not in _joined_text(text) and (_only_acknowledges(words) if words else bool(_answer_words(text)))


def _is_late_notice(text: str) -> bool:
    """遅刻の連絡か（「10分ほど遅れそうです」「遅刻します」）。プログラムで決める（AIの読み取りに任せない）。

    日時を言っている・開始をずらしたい（「30分遅らせたい」＝正解 F9）・空きを尋ねている文は、遅刻の連絡ではない。
    「遅刻しそうなのでキャンセルしたい」「間に合わないので行けません」は、取消の話（正解 G1・Q03）。
    """
    normalized = _LATE_REPLY.sub("", unicodedata.normalize("NFKC", text or ""))
    if not _LATE_NOTICE.search(normalized):
        return False
    if _CANCEL_WORDS.search(_DECLINED_CANCEL.sub("", _joined_text(text))) or _SAYS_CANNOT_COME.search(_joined_text(text)):
        return False
    if _shift_request_minutes(normalized) or _mentions_explicit_date(normalized) or _mentions_clock_time(normalized):
        return False
    return not re.search(r"空い|空き|予約したい|取りたい|取れ|変更|変え", normalized)


# 早く着く連絡（「30分早めに行きます」「10分早く着きます」「予約の10分前に着きます」）。来ることを言い切っている文だけ。
# 「早く行きたい」「早く行けますか」「早くしてほしい」は頼む・尋ねる文で、開始をずらす変更（正解 F9）
_EARLY_ARRIVAL = re.compile(
    r"(?:早(?:く|めに?)|\d{1,3}\s*(?:分|時間)半?\s*(?:ほど|くらい|ぐらい|程度)?\s*前に(?:は)?)\s*"
    r"(?:(?:そちら|お?店|院|接骨院|整骨院|医院|現地)(?:に|へ)?(?:は)?\s*)?"
    r"(?:(?:着き|到着し|行き|伺い|向かい|参り)(?:ます(?!か(?!ら))|そう)"
    r"|(?:着く|到着する|行く|伺う|向かう)(?=と思|の(?!は|が|も)|から|よ|ね|けど|が|[。！!\s]|$)"
    r"|(?:着き|到着し)まし(?=た(?!ら))|(?:着い|到着し)(?:た(?![らい])|ちゃ|て(?:しま|ま|い(?:ま|る))))"
)
_ASKS_FOR_SOMETHING = re.compile(
    r"[?？]|(?:ます|です|ません|でしょう)か(?!ら)|ください|下さい|ほしい|欲しい|もらい|もらえ|いただけ|いただき"
    r"|たい(?:です|の|ん|と|[。！!\s]|$)"
)


def _tells_early_arrival(text: str) -> bool:
    """早く着く連絡か。プログラムで決める（本物の Gemini は「30分早めに行きます」を30分の新しい予約と読む）。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    return bool(_EARLY_ARRIVAL.search(normalized)) and not (
        _ASKS_FOR_SOMETHING.search(normalized)
        or _SHIFT_WORD.search(normalized)
        or _CANCEL_WORDS.search(normalized)
        or _has_change_intent(normalized)
    )


def _notice_given_and_nothing_asked(mode: str | None, draft: dict | None) -> bool:
    """遅れる・早く着く連絡や相談への案内を返しただけで、まだ何も聞いていないところか（P32・P33）。

    1件の予約の変更を受けられる状態にはしてあるが、出し直す質問も候補も無い。
    """
    return (
        mode == "autopilot_change_datetime"
        and bool((draft or {}).get("autopilot_change_opened_by"))
        and offered_slots.from_draft(draft) is None
        and _wanted_from(draft) is None
    )


# 新しい予約を指す言葉（正解 IN45・CD01・P32 の A26・A46・A81・A94）。「予約し直したい」は、今ある予約の話のことが多いので含めない
_NAMES_ANOTHER_BOOKING = re.compile(
    r"予約(?:を|も)?(?:したい|取りたい|とりたい|入れたい|お願いしたい)|新しく|新規|別の予約|もう(?:1|一)件|\bbook\b", re.IGNORECASE
)
# 今ある予約の変更の途中（候補や確認を見せたあと）でも、新しい予約だとはっきり分かる言い方。「予約したいです」だけなら、見せた候補を
# 選んだ言葉のことがある（CD111）ので含めない
_NAMES_A_NEW_ONE_PLAINLY = re.compile(
    r"(?:新しく|新規|別の|もう(?:1|一)件)[^。、!?]{0,12}予約|予約(?:を|も)?(?:新しく|新規|もう(?:1|一)件)"
)
# 「1/8の15時で予約お願いします」。日時も言っていないときは「今日の予約お願いします」のような締めの挨拶のことがある
_ASKS_TO_TAKE_A_BOOKING = re.compile(r"予約(?:を|も)?(?:お願い|おねがい|(?:取っ|とっ|入れ)て(?:ください|下さい|ほしい|欲しい))")
# 「いつもので明日の午後」。担当だけ・時間だけの「いつもの先生」「いつもの時間」は、今ある予約の話のまま（P32 の A26・A72・A73）
_THE_USUAL_AS_A_WHOLE = re.compile(r"(?:いつもの|(?:前回|この前|前)と同じ)(?:感じ|内容|やつ)?で")


def _asks_for_another_booking(text: str, parsed: dict | None) -> bool:
    """今ある予約とは別の、新しい予約の話か（IN45）。変更・取消・今ある予約を指す言葉があれば、今ある予約の話。

    プログラムで決める（AI は、変更を受けられる状態の「1/8の15時に予約したいです」を変更と読むことがある）。
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    if (
        _asks_to_cancel(normalized, parsed)
        or _has_change_intent(normalized)
        or _shift_request_minutes(normalized)
        or _POINTS_AT_EXISTING_RESERVATION.search(normalized)
    ):
        return False
    if _NAMES_ANOTHER_BOOKING.search(normalized):
        return True
    says_when = bool((parsed or {}).get("date") or (parsed or {}).get("time"))
    asks_to_take = _ASKS_TO_TAKE_A_BOOKING.search(normalized)
    if asks_to_take and not says_when:
        # 日も時刻も指していない「予約お願いします」（CD110・P32 の A81）。「今日の予約お願いします」は締めの挨拶のことがある
        return not (_says_a_date(normalized) or _says_a_time(normalized) or re.search(r"のご?$", normalized[: asks_to_take.start()]))
    return says_when and bool(asks_to_take or _THE_USUAL_AS_A_WHOLE.search(normalized))


def _closes_with_the_booked_day(text: str, parsed: dict | None, upcoming: list[Reservation]) -> bool:
    """「今日の予約お願いします」のように、今ある予約の日だけを言った締めの挨拶か（CD110）。時刻を言えば新しい予約の話。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    asks = _ASKS_TO_TAKE_A_BOOKING.search(normalized)
    if not asks or not re.search(r"のご?$", normalized[: asks.start()]) or _says_a_time(normalized):
        return False
    said = _parse_iso_date((parsed or {}).get("date"))
    return said is not None and any(r.start_time.astimezone(JST).date() == said for r in upcoming)


async def _handle_early_arrival(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    draft: dict,
    mode: str | None,
) -> bool:
    """早く着く連絡への返事。扱ったら True。予約は作らない・動かさない・分からない返事に数えない。

    早く着くことの決めは無い。Claude Code が決めたこと：来る時刻の連絡という役目は遅刻と同じなので、遅刻の連絡の決め
    （I4・A89・Q27・Q31）と同じ受け方にする。お礼と、時間の変更ならこのチャットで承れることを返す（施術時間が短くなる話は
    早く着く人には当たらないので書かない）。手続きの途中なら、そのあと今の質問・確認・候補をそのまま出し直す。
    予約が1件も無い人は、医院への電話の案内だけ。
    """
    if _BUTTON_ANSWER.get() or not _tells_early_arrival(text):
        return False
    upcoming = await _find_upcoming_reservations(db, patient.id)
    in_progress = mode in _AUTOPILOT_BOOKING_MODES and not _notice_given_and_nothing_asked(mode, draft)
    days = {r.start_time.astimezone(JST).date() for r in upcoming}
    if in_progress and (being_made := _parse_iso_date(draft.get("date"))):
        days.add(being_made)
    said_day = _parse_iso_date((parsed_intent or {}).get("date")) if _mentions_explicit_date(text) else None
    if (said_day and said_day not in days) or (
        not days and (_mentions_explicit_date(text) or _mentions_clock_time(text))
    ):
        # 予約の無い日・時刻を言っている（「明日の14時に早めに行きます」）。来たい日時の話として、今までの流れに任せる
        return False
    if upcoming:
        await create_notification(db, "line_manual_mode", f"LINE早い到着の連絡: {patient.name}様")
    guides_hotpepper = _only_hotpepper_bookings(upcoming)
    if not in_progress:
        await reset_user_conversation(db, user_id, reason="needs_human")
        if len(upcoming) == 1 and not guides_hotpepper:
            await merge_user_draft(
                db,
                user_id,
                {
                    "autopilot_change_reservation_id": upcoming[0].id,
                    # 遅刻の案内のあとと同じ：日時を言わない返事（「わかりました」）は、変更にせずに終える
                    "autopilot_change_opened_by": "late_notice",
                },
            )
            await set_user_mode(db, user_id, "autopilot_change_datetime")
    if not upcoming and not in_progress:
        plan = _phone_guidance_plan()
    elif guides_hotpepper:
        plan = hotpepper_guidance_plan(upcoming, lead=["ご連絡ありがとうございます。"])  # 正解 CD63
    else:
        can_change = ["ご予約のお時間の変更でしたら、このチャットで承れます。"] if upcoming else []
        plan = ReplyPlan(facts=["ご連絡ありがとうございます。", *can_change], keep=["このチャット"] if upcoming else [])
    autopilot_log.note("plan", form="early_arrival", plan=plan)
    if not reply_token:
        return True
    answer = await _polished_from_plan(plan)
    if in_progress:
        await _answer_and_reshow_question(db, user_id=user_id, reply_token=reply_token, answer=answer, mode=mode)
    else:
        await reply_to_line(reply_token, answer)
    return True


async def _answer_late_notice_or_consultation(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
) -> None:
    """遅刻の連絡・人が受けるべき相談への返事（正解 I3・I4）。

    予約がある人には、まず「お時間の変更はこのチャットで承れます」と案内し、
    予約が1件ならその変更を受けられる状態にする。それ以外の相談は電話（オーナー 2026-10-07）。
    ホットペッパーの予約だけの人には、変更の道の代わりにホットペッパーか電話の案内をする（正解 CD63）。
    """
    await reset_user_conversation(db, user_id, reason="needs_human")
    upcoming = await _find_upcoming_reservations(db, patient.id)
    guides_hotpepper = _only_hotpepper_bookings(upcoming)
    is_late_notice = bool(_LATE_NOTICE.search(_LATE_REPLY.sub("", text or ""))) or _tells_expected_arrival(text)
    if is_late_notice and (len(upcoming) > 1 or guides_hotpepper):
        await set_context_value(db, user_id, _LATE_NOTICE_ANSWERED_KEY, now_jst().isoformat())
    elif guides_hotpepper:
        await set_context_value(
            db, user_id, _HOTPEPPER_GUIDED_KEY, {"at": now_jst().isoformat(), "about": "consultation"}
        )
    if len(upcoming) == 1 and not guides_hotpepper:
        await merge_user_draft(
            db,
            user_id,
            {
                "autopilot_change_reservation_id": upcoming[0].id,
                "autopilot_change_opened_by": "late_notice" if is_late_notice else "consultation",
            },
        )
        await set_user_mode(db, user_id, "autopilot_change_datetime")
    if not upcoming:
        plan = _phone_guidance_plan()
    elif guides_hotpepper and is_late_notice:
        plan = _hotpepper_late_notice_plan(upcoming)
    elif guides_hotpepper:
        plan = hotpepper_guidance_plan(upcoming)
        plan.facts.append("それ以外のご相談は、" + _PHONE_GUIDANCE)
        plan.keep.extend(clinic_faq.CALL_THE_CLINIC_KEEP)
    elif is_late_notice:
        plan = _late_notice_plan()
    else:
        plan = _chat_change_guidance_plan(len(upcoming))
    if not is_late_notice and _TELLS_PAIN.search(text or "") and not _ASKS_IF_IT_HURTS.search(text or ""):
        facts = plan.facts if upcoming else [_PHONE_GUIDANCE]  # 「大変申し訳ございません」の代わりに、いたわりの一言
        plan = _replace_plan(plan, facts=[_KIND_WORD, *facts], keep=[*plan.keep, "お辛い"])
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


# 痛み・ケガの訴え（A45）。症状への助言や見立ては書かず、いたわりの一言だけを案内の前に付ける（Claude Code が決めたこと）
_KIND_WORD = "お辛いところ、ご連絡ありがとうございます。"
_TELLS_PAIN = re.compile(
    r"痛[いむめくみ]|激痛|つら[いくす]|辛[いくす]|しび?れ|痺れ|寝違|ぎっくり|ギックリ|捻挫|ねんざ|くじ[いき]|ひね[っり]|捻[っり]"
    r"|腫れ|ケガ|けが|怪我|骨折|ぶつけ|転ん|転倒|動けな|動かな[いく]|回らな[いく]|上がらな[いく]"
)
_ASKS_IF_IT_HURTS = re.compile(r"痛(?:い(?:です|の|ん)*(?:か|かな|[?？])|く(?:な|あり)|み(?:は|って))")


def _phone_guidance_plan() -> ReplyPlan:
    return ReplyPlan(facts=["大変申し訳ございません。", _PHONE_GUIDANCE], keep=clinic_faq.CALL_THE_CLINIC_KEEP[:])


async def _handoff_autopilot_to_human(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient | None,
    text: str,
    parsed_intent: dict | None,
    notification: str,
) -> None:
    """自動予約がうまくいかなかったとき（正解 I1〜I3・オーナー 2026-10-07）。

    - 1回目：「理解できなかった場合、お手数ですが最初からやり直してください」と案内し、会話を最初からにする
    - 2回目：丁寧に謝って「医院に直接お電話ください」と案内する（数え直す）
    - 以前のように「手動対応」に切り替えて「担当者が確認します」とは返さない。院長のLINEへの
      引き継ぎはメッセージだと気づかれないことがあり、患者さんが宙に浮くため。
      通知は記録として残すが、それに頼らない。
    名前は呼び出し側（約10か所）を変えないため残している。
    """
    count = await bump_autopilot_failures(db, user_id, window=_FAILURE_COUNT_WINDOW)
    phone = count >= 2
    # 通知にはお名前が入る。会話の記録には、何の通知かだけを残す
    autopilot_log.note("handoff", notification=notification.partition(": ")[0], failure_count=count, guidance="phone" if phone else "retry")
    await create_notification(
        db,
        "line_manual_mode",
        f"{notification}（患者へ{'電話をお願いする案内' if phone else 'やり直しの案内'}を送信）",
    )
    await reset_user_conversation(db, user_id, reason="autopilot_failure")
    if phone:
        await reset_autopilot_failures(db, user_id)
    if reply_token:
        plan = _phone_guidance_plan() if phone else _retry_guidance_plan()
        await reply_to_line(reply_token, await _polished_from_plan(plan))


_ASKS_BUSINESS = "恐れ入ります、ご予約・ご変更・キャンセルのどちらのご用件でしょうか。"
# 今の質問が無いところで、ご用件をお聞きした時刻。次も読み取れなければ、やり直しの案内へ進む（Q30）
_ASKED_BUSINESS_KEY = "autopilot_asked_business_at"


def _asked_business_recently(context: dict | None) -> bool:
    try:
        asked = datetime.fromisoformat(str((context or {}).get(_ASKED_BUSINESS_KEY)))
    except ValueError:
        return False
    return timedelta(0) <= now_jst() - asked < _FAILURE_COUNT_WINDOW


def _reads_as_nothing(text: str, parsed: dict | None) -> bool:
    """AI が用件を何も読み取れず、文にも予約の手がかりが無いか（「あああ いいい」）。

    AI の読み取りに失敗したとき（parsed が無い）は含めない。日時・担当・施術時間などを1つでも読めていれば、用件のある文。
    """
    if not parsed or parsed.get("intent") != "other" or parsed.get("confidence") != "low":
        return False
    if parsed.get("has_reservation_intent") or parsed.get("needs_human") or parsed.get("polarity") not in {None, "none"}:
        return False
    if any(
        parsed.get(key)
        for key in ("date", "time", "current_date", "current_time", "duration_minutes", "menu_hint", "menu_name",
                    "practitioner", "constraints", "attendance")
    ):
        return False
    return not (
        _names_when(text)
        or _says_new_booking(text)
        or _has_cancellation_intent(text)
        or _has_change_intent(text)
        or _is_late_notice(text)
        or _extract_duration_minutes(text)
        or re.search(r"予約|いつもの|空[いき]", text or "")
    )


async def _answer_unreadable_without_question(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient | None,
    text: str,
    parsed_intent: dict | None,
    asked: bool,
) -> None:
    """今の質問が無いところの、意味の読み取れない文（正解 Q30）。

    1回目はご用件をお聞きする一言、2回目はやり直しの案内、3回目は医院への電話の案内。質問の途中でやり直しを案内した
    あとなら、ここから電話の案内へ進む（やり直しの案内はまたいで数える）。以前は いつもの の確認を始めていたので、
    読み取れない文が続くと、確認とやり直しの案内を繰り返して電話の案内に届かなかった（2026-12-24 本物の Gemini のテスト）。
    """
    if asked or await autopilot_failures_within(db, user_id, window=_FAILURE_COUNT_WINDOW):
        await set_context_value(db, user_id, _ASKED_BUSINESS_KEY, None)
        await _handoff_autopilot_to_human(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            text=text,
            parsed_intent=parsed_intent,
            notification=f"LINEの文が読み取れず: {_called(patient)}",
        )
        return
    await set_context_value(db, user_id, _ASKED_BUSINESS_KEY, now_jst().isoformat())
    if reply_token:
        await reply_to_line(reply_token, _ASKS_BUSINESS)


# 料金をたずねる言葉。「自費で」「保険で」（メニューの言い方）は含めない
_PRICE_ASKED = re.compile(ASKS_THE_PRICE)


async def _wishes_beside_the_price(
    db: AsyncSession, text: str, parsed: dict | None, *, mode: str | None, draft: dict | None
) -> bool:
    """料金の質問と一緒に、日時・施術時間・担当などの希望や変更の希望も言っているか（正解 A63・Q14）。

    「30分の料金は？」「15日の料金は？」のように、料金をたずねる部分の中だけにある日付・分数は希望に数えない
    （AI も予約の希望があると読んでいるときは数える）。メニューの名前は料金をたずねるときにも言うので、AI が予約の希望が
    あると読んでいるときだけ数える。手続きの外では、時刻・変更の言葉・AI の読み取りのどれかがあるときだけ。
    """
    parsed = parsed or {}
    beside = open_price.beside_the_price(text)
    if _mentions_clock_time(text) or _has_change_intent(beside):
        return True
    stated = await _conditions_stated_in(db, beside, parsed) if beside else set()
    if parsed.get("has_reservation_intent"):
        return bool(stated or await _conditions_stated_in(db, text, parsed) - {"menu_id"})
    if not beside or mode not in _AUTOPILOT_BOOKING_MODES:
        return False
    filters = build_slot_filters(parsed.get("constraints"))
    picks_shown = offered_slots.from_draft(draft) is not None and offered_slots.selected_index(beside) is not None
    return bool(
        stated - {"menu_id"}
        or _mentions_explicit_date(beside)
        or _shift_request_minutes(beside)
        or filters.earlier
        or filters.later
        or picks_shown
    )


async def _asks_only_the_price(
    db: AsyncSession, text: str, parsed: dict | None, *, mode: str | None, draft: dict | None
) -> bool:
    """料金の質問だけの文か。はい／いいえ の答えや、日時・施術時間・担当の希望、取消・遅れる・早く着く連絡が一緒に入っている
    文は含めない（1通に2つの用件があれば、両方に1つの返信で答える・A63・Q14。下の _set_price_question_aside）。"""
    parsed = parsed or {}
    beside = open_price.beside_the_price(text)
    return (
        parsed.get("intent") == "question"
        and classify_question(text) == PRICE_CATEGORY
        and not _requires_human_priority(parsed, text)
        and parsed.get("polarity") not in {"affirmative", "negative"}
        and not (_is_late_notice(beside) or _tells_early_arrival(beside) or _asks_to_cancel(beside, None))
        and not await _wishes_beside_the_price(db, text, parsed, mode=mode, draft=draft)
    )


async def _asks_only_the_cancel_fee(
    db: AsyncSession, text: str, parsed: dict | None, *, mode: str | None, draft: dict | None
) -> bool:
    """キャンセル料がかかるかの質問だけの文か（正解 CD112・A84）。ほかの用件と一緒なら _set_price_question_aside で両方に答える。"""
    parsed = _without_a_misread_cancel(text, parsed)
    if not parsed or _BUTTON_ANSWER.get() or not open_price.asks_cancel_fee(text) or _requires_human_priority(parsed, text):
        return False
    beside = open_price.beside_the_cancel_fee(text)
    return not beside or (
        parsed.get("intent") == "question"
        and not open_price.asks_the_price(beside)
        and parsed.get("polarity") not in {"affirmative", "negative"}
        and not (_is_late_notice(beside) or _tells_early_arrival(beside) or _asks_to_cancel(beside, None))
        and not await _wishes_beside_the_price(db, beside, parsed, mode=mode, draft=draft)
    )


def _without_a_misread_cancel(text: str, parsed: dict | None) -> dict | None:
    """「キャンセル料はかかりますか」を AI が取消の依頼と読んでも、質問として扱う（取消の言葉がほかに無いとき）。"""
    if (parsed or {}).get("intent") != "cancel" or not open_price.asks_cancel_fee(text):
        return parsed
    beside = open_price.beside_the_cancel_fee(text)
    return parsed if _asks_to_cancel(beside, None) or _SAYS_CANNOT_COME.search(_joined_text(beside)) else {**parsed, "intent": "question"}


async def _set_clinic_question_aside(
    db: AsyncSession, text: str, parsed: dict | None, *, mode: str | None, draft: dict | None
) -> tuple[str | None, str, dict | None]:
    """院の案内の質問（駐車場・服装など）を受ける（正解 A84・Q27・A63）。返すのは、質問だけのときの答え・残りの文・読み取り。

    どの質問かは AI が一覧から選び、答えの文は一覧のものだけを使う（clinic_faq）。ほかの用件（日時の希望・「はい」・取消・
    料金や営業時間の質問など）も入っていれば、答えを次の返信の頭に置き、残りの文をいつもの処理に渡す（両方で1つの返信）。
    「はい、駐車場はありますか？」の「はい」は、これまでどおり はい として受ける（D13）。
    """
    topics = clinic_faq.topics_asked(text, parsed)
    if not topics or _BUTTON_ANSWER.get() or _requires_human_priority(parsed, text):
        return None, text, parsed
    answer = clinic_faq.answer_for(topics)
    beside = clinic_faq.beside_the_question(text, topics)
    if not beside:
        return answer, text, parsed
    wishes = await _wishes_beside_the_price(db, beside, parsed, mode=mode, draft=draft)
    other_matter = (
        wishes
        or parsed.get("intent") in {"new", "change", "cancel"}
        or (mode in _AUTOPILOT_BOOKING_MODES and parsed.get("polarity") in {"affirmative", "negative"})
        or _is_late_notice(beside)
        or _tells_early_arrival(beside)
        or _asks_to_cancel(beside, None)
        or open_price.asks_cancel_fee(beside)
        or classify_question(beside) is not None
    )
    if not other_matter:
        return answer, text, parsed
    if parsed.get("intent") == "question" and wishes:
        parsed = {**parsed, "intent": "change" if mode in _CHANGE_MODES or _has_change_intent(beside) else "new",
                  "has_reservation_intent": True}
    _place_answer_first(answer, price=False)
    return None, beside, {**parsed, "needs_human": False}


async def _set_price_question_aside(
    db: AsyncSession, text: str, parsed: dict | None, *, patient: Patient, mode: str | None, draft: dict | None
) -> tuple[str, dict | None]:
    """ほかの用件（日時の希望・「はい」・取消・遅れる連絡など）と一緒の、料金・キャンセル料の質問（正解 A63・Q14・B6・CD112）。

    料金の決まった文を次の返信の頭に置き、残りの文はいつもの処理に任せる（両方で1つの返信）。返すのは、このあとの処理に
    渡す文と読み取り。料金の部分を除いて渡すので、「30分でお願いします。料金はいくらですか」は「30分でお願いします」と
    言われたのと同じに進む。AI が文の全体を「質問」と読んでいても、希望が入っていれば希望として読み直す。
    料金だけの質問は、ここでは扱わない（_reply_price_guidance が答える）。

    はい／いいえ の確認の途中では、料金を伝える前の「はい」で予約・変更・取消をしない（正解 CD106・CD107）。料金の文と同じ確認を
    1つの返信で出し、次の「はい」で進める（`_answer_unless_price_open`）。「料金は分かっているのでお願いします」のように、
    尋ねても条件にしてもいない「はい」は、料金の文を付けずにそのまま受ける。
    """
    confirming = mode in _CONFIRM_FORM_MODES.values()
    asks_fee = open_price.asks_cancel_fee(text)
    asks_price = open_price.asks_the_price(text)
    if (
        not parsed
        or _BUTTON_ANSWER.get()
        or not (asks_fee or (confirming and asks_price) or _PRICE_ASKED.search(unicodedata.normalize("NFKC", text or "")))
        or _requires_human_priority(parsed, text)
        or (not asks_fee and await _asks_only_the_price(db, text, parsed, mode=mode, draft=draft))
    ):
        return text, parsed
    if confirming and not (asks_fee or asks_price) and _reads_yes(text, parsed, mode=mode, draft=draft):
        return text, parsed
    parsed = _without_a_misread_cancel(text, parsed)
    beside = open_price.beside_the_cancel_fee(text) if asks_fee else text
    answers = [open_price.CANCEL_FEE_GUIDANCE] if asks_fee else []
    if asks_price or not asks_fee:
        beside = open_price.beside_the_price(beside)
        answers.insert(0, await build_price_guidance_message(db))
    if parsed.get("intent") == "question" and await _wishes_beside_the_price(db, text, parsed, mode=mode, draft=draft):
        changing = mode in _CHANGE_MODES or _has_change_intent(beside or text)
        parsed = {**parsed, "intent": "change" if changing else "new", "has_reservation_intent": True, "needs_human": False}
    await create_notification(db, "line_manual_mode", f"LINE料金問い合わせ: {patient.name}様")
    _place_answer_first("\n\n".join(answers), waits=confirming)
    return beside or text, parsed


def _price_is_open() -> bool:
    """この1通の、料金・キャンセル料の質問に、まだ答えを伝えていないか（確認の途中だけ）。"""
    return bool((_PRICE_BESIDE_WISH.get() or {}).get("open"))


def _answer_unless_price_open(answer: str) -> str:
    """料金を伝える前の「はい」では、予約・変更・取消をしない（正解 CD106・CD107）。「いいえ」はいつもどおり受ける。"""
    return confirmation.UNCLEAR if answer == confirmation.YES and _price_is_open() else answer


def _confirmation_kind(mode: str | None, draft: dict | None) -> str:
    """いま待っている確認の種類（同じ言葉でも、聞いていることが違えば答えの意味が違う）。"""
    if mode == "autopilot_change_confirm":
        return confirmation.KEEP if (draft or {}).get("autopilot_change_same") else confirmation.CHANGE
    return {
        "autopilot_cancel_confirm": confirmation.CANCEL,
        "autopilot_confirm_usual": confirmation.USUAL,
    }.get(mode or "", confirmation.BOOKING)


def _reads_yes(text: str, parsed: dict | None, *, mode: str | None, draft: dict | None) -> bool:
    if mode == "autopilot_cancel_confirm":
        return _read_cancel_confirmation_answer(text, parsed) == confirmation.YES
    return confirmation.read_answer(text, parsed, kind=_confirmation_kind(mode, draft)) == confirmation.YES


async def _asks_only_the_clinic_hours(db: AsyncSession, text: str, parsed: dict | None, mode: str | None) -> bool:
    """営業時間・休診日だけの質問か（A33）。料金と同じく、答えや希望が一緒に入っている文は含めない。

    日付を指した質問は、はい／いいえ の確認を待っているときだけ受ける。候補や日時の質問の途中の「31日は開いてますか？」は、
    その日の空きを尋ねる文のことが多く、これまでどおりその日の候補を出す（Claude Code が決めたこと）。
    """
    parsed = parsed or {}
    return (
        parsed.get("intent") == "question"
        and classify_question(text) == "business_hours"
        and not _requires_human_priority(parsed, text)
        and parsed.get("polarity") not in {"affirmative", "negative"}
        and not _mentions_clock_time(text)
        and (mode in _CONFIRM_FORM_MODES.values() or not _mentions_explicit_date(text))
        and not (await _conditions_stated_in(db, text, parsed) - {"date"})
    )


async def _asks_what_is_not_decided(db: AsyncSession, text: str, parsed: dict | None) -> bool:
    """確認・変更・取消・2択の途中に来た、答えの決まっていない質問だけの1通か（「Wi-Fiはありますか？」「鍼もやってますか？」）。

    いまの確認についての問い返し（「この内容で合ってますか？」「どういう意味ですか？」）、別の日時・担当・メニューの希望、
    予約ボードの事実か院の案内の一覧に答えのある質問は含めない。
    """
    parsed = parsed or {}
    return (
        parsed.get("intent") == "question"
        and parsed.get("confidence") != "low"
        and parsed.get("polarity") not in {"affirmative", "negative"}
        and classify_question(text) is None
        and not clinic_faq.topics_asked(text, parsed)
        and clinic_faq.asks_beyond_the_booking(text)
        and not _requires_human_priority(parsed, text)
        and not _mentions_clock_time(text)
        and not _mentions_explicit_date(text)
        and not _has_vague_time_period(text)
        and not _shift_request_minutes(text)
        and not _has_change_intent(text)
        and not _asks_to_cancel(text, parsed)
        and not await _conditions_stated_in(db, text, parsed)
    )


async def _send_to_the_phone_and_reshow(
    db: AsyncSession, *, user_id: str, reply_token: str | None, patient: Patient, mode: str | None
) -> None:
    """答えの決まっていない質問への返事。答えを作らずに医院への電話を案内し、今の質問・確認を出し直す（正解 B7・Q27）。"""
    await create_notification(
        db, "line_manual_mode", f"LINE問い合わせ対応: {patient.name}様（患者へ電話をお願いする案内を送信）"
    )
    await _answer_and_reshow_question(
        db, user_id=user_id, reply_token=reply_token, answer=clinic_faq.CLINIC_ANSWERS["phone"].answer, mode=mode
    )


def _asks_a_board_fact(text: str, parsed: dict | None) -> bool:
    """予約ボードの事実で答えられる質問か（営業時間・休診日・先生の休みや出勤・自分の予約。A33・A34・A83）。

    空きの質問（A35）は候補を出すので含めない。遅刻・早い到着・相談の案内のあと（まだ何も聞いていないところ）で使う。
    """
    return (
        (parsed or {}).get("intent") == "question"
        and classify_question(text) in {"business_hours", "practitioner_schedule", RESERVATION_STATUS_CATEGORY}
        and not _requires_human_priority(parsed, text)
        and not _mentions_clock_time(text)
        and not _has_change_intent(text)
        and not _shift_request_minutes(text)
    )


async def _reply_price_guidance(
    db: AsyncSession, *, user_id: str, reply_token: str | None, patient: Patient, mode: str | None
) -> None:
    """料金の質問に答える。ホームページの料金ページを案内する決まった文だけ（院長判断・正解 B6）。料金は LLM に書かせない。

    会話は止めない（A10・I3）。手続きの途中（mode）なら下書き・待ちの種類を残し、案内のあとに今の質問・確認・候補
    （始める前なら入口のボタン）をそのまま出し直す（Q27。1つの返信にまとめるのは、I6 の聞き返しと同じ形）。
    院内の通知は記録として残すだけ。
    """
    await create_notification(db, "line_manual_mode", f"LINE料金問い合わせ: {patient.name}様")
    if not reply_token:
        return
    guidance = await build_price_guidance_message(db)
    await _answer_and_reshow_question(db, user_id=user_id, reply_token=reply_token, answer=guidance, mode=mode)


async def _answer_and_reshow_question(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    answer: str,
    mode: str | None,
) -> None:
    """別の用件に答えたあと、いま聞いている質問・確認・候補・入口のボタンを、そのまま出し直す（正解 Q27・B6）。

    次に出し直すのも、いまの質問のまま（この答えの文を「今の質問」として覚えない）。下書き・待ちの種類は動かさない。
    mode はこの1通が届いたときの待ちの種類。途中で変わっていたら、覚えている質問は1つ前のものなので出し直さない。
    """
    state = await get_user_state(db, user_id)
    if (state.get("mode") or "idle") != (mode or "idle"):
        await reply_to_line(reply_token, answer)
        return
    _I6_THIS_TURN.set(True)
    if (state.get("draft") or {}).get(_CONFIRM_UNCLEAR_KEY):
        await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: 0})  # 質問は意味の分かる返事なので、数え直す（Q30）
    if not reply_token:
        return
    asked = _question_being_asked(state)
    if not asked:
        await reply_to_line(reply_token, answer)
        return
    lead = _with_reply_ack(answer)
    already_said = any(lead in str(message.get("text") or "") for message in asked)  # 同じ一言を2回並べない
    await _reply_messages(reply_token, asked if already_said else [{"type": "text", "text": lead}, *asked])


_AFTER_STAFF_NOTICE = (
    "お知らせをご確認いただき、ありがとうございます。\n"
    "その前にお伺いしていた下記の内容は、まだ承っておりません。よろしければ、もう一度お返事をお願いいたします。"
)


async def _staff_edited_asked_reservation(db: AsyncSession, mode: str, draft: dict) -> bool:
    """取消・変更の確認で見せた予約が、そのあと院の側で動かされたか・無くなったか。"""
    if mode == "autopilot_cancel_confirm":
        shown = _cancel_question_shown(draft)
        rows = [await db.get(Reservation, reservation_id) for reservation_id in shown]
        return any(row is None or (shown[row.id] and _reservation_stamp(row) != shown[row.id]) for row in rows)
    if mode == "autopilot_change_confirm":
        row = await db.get(Reservation, int(draft.get("autopilot_change_reservation_id") or 0))
        start = _parse_iso_datetime(draft.get("autopilot_change_original_start_iso"))
        end = _parse_iso_datetime(draft.get("autopilot_change_original_end_iso"))
        practitioner_id = int(draft.get("autopilot_change_original_practitioner_id") or 0)
        return row is None or (
            (start is not None and row.start_time != start)
            or (end is not None and row.end_time != end)
            or (practitioner_id != 0 and row.practitioner_id != practitioner_id)
        )
    return False


async def _yes_may_answer_staff_notice(
    db: AsyncSession, *, user_id: str, reply_token: str | None, state: dict, text: str, parsed: dict | None
) -> bool:
    """確認を出したあとにスタッフの知らせが届き、そのあとに文字の「はい」が来た。どちらへの返事か分からないので、
    何も動かさず、同じ確認を1回だけ出し直す（Claude Code が決めたこと。根拠は正解 B1）。返事をしたら True。

    押したボタンは、どの確認への答えかがボタンで決まっている。見せた予約そのものが動いていたときは、
    今の内容で確認し直す受け方（B1）が先にあるので、そちらへ任せる。
    """
    if not (state.get("context_data") or {}).get(STAFF_NOTICE_KEY):
        return False
    await set_context_value(db, user_id, STAFF_NOTICE_KEY, None)
    mode, draft = state.get("mode"), state.get("draft") or {}
    if (
        mode not in _CONFIRM_FORM_MODES.values()
        or _BUTTON_ANSWER.get()
        or confirmation.read_answer(text, parsed, kind=_confirmation_kind(mode, draft)) != confirmation.YES
        or await _staff_edited_asked_reservation(db, mode, draft)
    ):
        return False
    await _tell_and_reshow_question(db, user_id=user_id, reply_token=reply_token, lead=_AFTER_STAFF_NOTICE)
    return True


async def _tell_and_reshow_question(
    db: AsyncSession, *, user_id: str, reply_token: str | None, lead: str
) -> None:
    """決まった事実（lead）を伝えて、いまの質問・確認・候補・一覧をボタンごとそのまま出し直す（正解 Q27）。

    場面も下書きも動かさない。意味の分かる返事なので、分からない返事の数は数え直す（正解 Q30）。
    """
    _I6_THIS_TURN.set(True)  # 今の質問（last_prompt）を、この案内で上書きしない
    state = await get_user_state(db, user_id)
    if (state.get("draft") or {}).get(_CONFIRM_UNCLEAR_KEY):
        await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: 0})
    if not reply_token:
        return
    await _reply_messages(reply_token, [{"type": "text", "text": lead}, *_question_being_asked(state)])


# ── 人数・同伴（正解 Q10・CD05・A50）と、ご本人以外の予約（正解 A85・IN43）──
# 下書きに持つ印。言われた日（ISO の日付）を入れ、その日のうちだけ使う（正解 Q43）
_ONE_PERSON_NOTE_KEY = "one_person_note"
# この会話で最後に済ませた手続き（予約の確定・変更の完了）。直後の「あと妻の分も」の受け方が違う（A50 の P02・P03）。
# 次の手続きが始まったら捨てる。その日のうちだけ使う
_LAST_DONE_KEY = "autopilot_last_done"
# 「2人なので日を変えたい」のように、人数のほかに変えたいものを言っている言葉
_NAMES_WHAT_TO_CHANGE = re.compile(r"日|時|担当|先生|メニュー|短|長|早|遅|\d\s*分")


def _load_one_person_note(draft: dict | None) -> None:
    """前に人数・同伴を言われた会話なら、この1通の確認・確定にも1名分だと入れる。"""
    if _ONE_PERSON_NOTICE.get() is None and (draft or {}).get(_ONE_PERSON_NOTE_KEY) == now_jst().date().isoformat():
        _ONE_PERSON_NOTICE.set("kept")


async def _keep_one_person_note(db: AsyncSession, user_id: str) -> None:
    """1通の終わりに、人数・同伴の印を下書きへ書き戻す。手続きの途中で下書きを入れ替えても、確認と確定まで消えない。

    手続きが済んだ・やめたあと（idle）には書かない。取り消しの手続きには持ち込まない。ここが失敗しても会話は止めない。
    """
    try:
        state = await peek_user_state(db, user_id)
        mode, context = state.get("mode"), state.get("context_data") or {}
        if mode not in _AUTOPILOT_BOOKING_MODES | _AUTOPILOT_SETUP_MODES:
            return
        if context.get(_LAST_DONE_KEY):
            await set_context_value(db, user_id, _LAST_DONE_KEY, None)
        today = now_jst().date().isoformat()
        if (
            _ONE_PERSON_NOTICE.get()
            and mode in _AUTOPILOT_BOOKING_MODES - _CANCEL_MODES
            and (context.get("draft") or {}).get(_ONE_PERSON_NOTE_KEY) != today
        ):
            await merge_user_draft(db, user_id, {_ONE_PERSON_NOTE_KEY: today})
    except Exception:  # noqa: BLE001
        logger.warning("one person note could not be remembered", exc_info=True)


async def _remember_last_done(db: AsyncSession, user_id: str, kind: str, reservation_id: int | None) -> None:
    await set_context_value(
        db,
        user_id,
        _LAST_DONE_KEY,
        {"kind": kind, "reservation_id": reservation_id, "on": now_jst().date().isoformat()},
    )


def _last_done(context: dict | None) -> dict:
    done = (context or {}).get(_LAST_DONE_KEY)
    return done if isinstance(done, dict) and done.get("on") == now_jst().date().isoformat() else {}


async def _says_only_party(db: AsyncSession, text: str) -> bool:
    """人数・同伴のほかに、受ける内容（日時・担当・メニュー・取り消し・別の質問など）が入っていない文か。"""
    body = unicodedata.normalize("NFKC", text or "")
    if _CANCEL_WORDS.search(body) or _shift_request_minutes(body) or _ratio_request(body):
        return False
    if await _setup_wish_kinds(db, body) - {setup_wish.BOOKING, setup_wish.PARTY}:
        return False
    if _has_change_intent(body) and _NAMES_WHAT_TO_CHANGE.search(body):
        return False
    if any(
        setup_wish.asks_something(part) and party_request.read_party_request(part) is None
        for part in party_request.sentences(body)
    ):
        return False
    return classify_question(body) in {None, "availability", RESERVATION_STATUS_CATEGORY}


async def _reshow_question_as_one_person(
    db: AsyncSession, *, user_id: str, reply_token: str | None, state: dict
) -> bool:
    """いまの質問・確認・候補を、1名分だと入れて出し直す（正解 A50）。出し直す文が無ければ何もしない。

    取り消しの手続きと変更の一覧では、伝えるだけで人数は覚えない（P22〜P24）。
    """
    saved = (state.get("context_data") or {}).get(_LAST_PROMPT_KEY)
    asked = [message for message in (saved if isinstance(saved, list) else []) if isinstance(message, dict)]
    if not asked:
        return False
    if (state.get("draft") or {}).get(_CONFIRM_UNCLEAR_KEY):
        await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: 0})  # 意味の分かる返事なので数え直す（Q30）
    remember = state.get("mode") not in _CANCEL_MODES | {"autopilot_change_select"}
    if not remember:
        _I6_THIS_TURN.set(True)  # 覚えている質問（last_prompt）に、1名分の一文を残さない
    if reply_token:
        if not any(message.get("type") == "text" for message in asked):
            asked = [{"type": "text", "text": party_request.ONE_PERSON_NOTE}, *asked]
        await _reply_messages(reply_token, asked)
    if not remember:
        _ONE_PERSON_NOTICE.set(None)
    return True


async def _receive_party_request(
    db: AsyncSession, *, user_id: str, reply_token: str | None, patient: Patient, text: str, state: dict
) -> bool:
    """人数・同伴だけを言われた1通を受ける（正解 A50・CD05）。返事をしたら True。

    人数は予約の枠に入れない。ほかの内容も入っている文と、日時から聞くところは、いつもの受け付けへ任せる（False）。
    どちらでも、この1通の返信と、このあとの確認・確定に1名分だと入る。
    """
    mode, draft = state.get("mode"), state.get("draft") or {}
    if mode in _AUTOPILOT_BOOKING_MODES:
        if draft.get("autopilot_change_opened_by") and mode == "autopilot_change_datetime":
            # 遅刻・相談のあと（P32・P33）。出し直す質問が無いので、変更先の日時を聞く
            return await _ask_changed_datetime(db, reply_token=reply_token, patient=patient, text=text)
        return await _reshow_question_as_one_person(db, user_id=user_id, reply_token=reply_token, state=state)

    done = _last_done(state.get("context_data"))
    if done.get("kind") == "booked":
        # 確定した直後（正解 CD05）。予約は作らず、取れたのは1名分だと伝える
        _ONE_PERSON_NOTICE.set(None)
        if reply_token:
            await reply_to_line(reply_token, party_request.ONE_PERSON_BOOKED_NOTE)
        return True
    if done.get("kind") == "changed" and not _WANTS_NEW_BOOKING.search(text or ""):
        # 変更した直後（P03）。直前の予約の変更の希望として、日時を聞く
        reservation = await _find_owned_cancellable_reservation(db, patient.id, int(done.get("reservation_id") or 0))
        if reservation is not None:
            await clear_user_draft(db, user_id)
            await merge_user_draft(db, user_id, {"autopilot_change_reservation_id": reservation.id})
            await set_user_mode(db, user_id, "autopilot_change_datetime")
            return await _ask_changed_datetime(db, reply_token=reply_token, patient=patient, text=text)
    return False


async def _ask_changed_datetime(
    db: AsyncSession, *, reply_token: str | None, patient: Patient, text: str
) -> bool:
    if reply_token:
        await reply_to_line(
            reply_token,
            await _compose_autopilot_reply(
                "ask_datetime", {"patient_name": patient.name, "patient_message": text, "purpose": "予約変更"}
            ),
        )
    return True


def _party_as_booking_request(
    parsed: dict | None, *, text: str, mode: str | None, only_party: bool, after_change: bool
) -> dict | None:
    """人数・同伴を言われた文を、本人の予約の話として進める（正解 Q10）。取り消し・変更・質問の文は、読み取りのまま。

    AI は「2人で行きます」を質問や人への引き継ぎと読むことがある。人数で手続きを止めないことは、コードで決める。
    """
    idle = mode in {None, "idle"}
    if not idle and mode not in _NEW_BOOKING_MODES:
        return parsed
    if _CANCEL_WORDS.search(text or "") or _asks_to_change_reservation(text, {}):
        return parsed
    if idle and (parsed or {}).get("intent") == "change" and not only_party and not _WANTS_NEW_BOOKING.search(text or ""):
        # 「2人で行くので16時にしてもらえますか」。動かす先を言っていれば、今ある予約の変更のまま（新しい予約を足して二重に取らない）
        destination = _NAMES_DESTINATION.search(unicodedata.normalize("NFKC", text or ""))
        if destination and not destination.group().endswith("お願い"):
            return parsed
    if not only_party and (parsed or {}).get("intent") == "question":
        return parsed
    # 変更した直後に日時も言われたら、いま変えた予約の変更の希望（A50 の P03）
    again = idle and after_change and not only_party and not _WANTS_NEW_BOOKING.search(text or "")
    return {
        **(parsed or {}),
        "intent": "change" if again else "new",
        "has_reservation_intent": True,
        "needs_human": False,
        "reply_action": None,
    }


# ── メニューの上限より長い施術時間（正解 Q11・Q30・A16・A17）──
# 上限を超える施術時間を続けて言われた回数。分からない返事の数とは別に数える（正解 Q30）
_OVER_LIMIT_COUNT_KEY = "autopilot_over_limit_count"


class _LongestMinutes(NamedTuple):
    """受けられる一番長い施術時間。menu_name は、どのメニューか決まっていなければ None。fixed は時間が決まっているメニュー。"""

    minutes: int
    menu_name: str | None
    fixed: bool

    def note(self, *, ask: bool = False, times: int = 1) -> str:
        """上限を伝える決まった文。2回続いたら、医院への電話も案内する（正解 Q30）。"""
        if self.fixed:
            note = f"{self.menu_name}は{self.minutes}分でのご案内です。"  # 正解 CD44 と同じ言い方
        else:
            head = f"{self.menu_name}の" if self.menu_name else ""
            note = f"{head}施術時間は{self.minutes}分までとなっております。"
            if ask:
                note += f"{self.minutes}分以内で、ご希望の長さをお知らせください。"
        return note + (f"\nそれより長い施術をご希望の場合は、{_PHONE_GUIDANCE}" if times >= 2 else "")


async def _longest_minutes_for_menu(db: AsyncSession, menu: Menu | None) -> _LongestMinutes | None:
    """そのメニューで受けられる一番長い施術時間（正解 A16：上限の数値はプログラムがメニューごとに決める）。

    - 保険診療（15分固定）は、長く言われたら保険延長に替わる（正解 C17）ので、保険延長の上限
    - メニューが決まっていない（初回・相談したい）ときは、院のメニューの上限のうち一番長いもの
      （Claude Code が決めたこと：どのメニューでも受けられない長さだけを、上限を超えたことにする）
    """
    if menu is not None and not is_channel_menu_name(menu.name):
        if not menu.is_duration_variable:
            short = await _configured_menu(db, "insurance_short")
            extension = await _configured_menu(db, "insurance_long") if short is not None and short.id == menu.id else None
            if extension is None:
                return _LongestMinutes(int(menu.duration_minutes or 0), menu.name, True) if menu.duration_minutes else None
            menu = extension
        return _LongestMinutes(_menu_duration_bounds(menu)[1], menu.name, not menu.is_duration_variable)
    menus = (await db.execute(select(Menu).where(Menu.is_active == True))).scalars().all()  # noqa: E712
    limits = [_menu_duration_bounds(m)[1] for m in menus if m.duration_minutes and not is_channel_menu_name(m.name)]
    return _LongestMinutes(max(limits), None, False) if limits else None


async def _longest_minutes_for_reservation(db: AsyncSession, reservation: Reservation) -> _LongestMinutes | None:
    menu = await db.get(Menu, reservation.menu_id) if reservation.menu_id else None
    return await _longest_minutes_for_menu(db, menu)


async def _menu_of_new_booking(
    db: AsyncSession, *, user_id: str, patient: Patient, text: str, parsed: dict, draft: dict
) -> Menu | None:
    """いま話している新しい予約のメニュー。この文で言われたもの → 下書き → ボタンの保険／自費 → いつもの・前回。"""
    hint = str(parsed.get("menu_name") or parsed.get("menu_hint") or "")
    named = await _menu_named_in_text(db, text)
    if named is None and hint and (_menu_hint_said(hint, text) or await _menu_kind_word_matches(db, hint, text)):
        named = await _menu_named_by_patient(db, text, parsed, current_menu_id=draft.get("menu_id"))
    if named is not None and not is_channel_menu_name(named.name):
        return named
    if draft.get("menu_id"):
        return await db.get(Menu, int(draft["menu_id"]))
    if draft.get("menu_kind"):
        role = {"self": "self", "insurance": "insurance_short"}.get(str(draft["menu_kind"]))
        return await _configured_menu(db, role) if role else None
    defaults = await _resolve_booking_defaults(db, user_id=user_id, patient=patient)
    return await db.get(Menu, int(defaults["menu_id"])) if defaults.get("menu_id") else None


async def _wishes_not_shown_yet(db: AsyncSession, text: str, parsed: dict, *, draft: dict, mode: str | None) -> set[str]:
    """この1通で言われた日時・担当・メニュー・施術時間のうち、いま見せている内容と違うもの。

    「明日の15時で3時間」のように、確認している日時をそのまま言い直しただけの文を、新しい希望と読まない。
    """
    stated = await _conditions_stated_in(db, text, parsed)
    if _has_vague_time_period(text) and not _mentions_clock_time(text):
        stated.add("period")
    shown = {key: draft.get(key) for key in ("date", "time", "menu_id", "practitioner_id")}
    picked = draft.get("autopilot_picked_slot") if mode == "autopilot_slot_confirm" else None
    if isinstance(picked, dict) and picked.get("start"):
        shown.update(
            {"date": picked.get("date"), "time": picked["start"], "practitioner_id": picked.get("practitioner_id")}
        )
    if mode == "autopilot_change_confirm" and draft.get("autopilot_change_start_time_iso"):
        start = datetime.fromisoformat(str(draft["autopilot_change_start_time_iso"])).astimezone(JST)
        shown.update(
            {
                "date": start.date().isoformat(),
                "time": start.strftime("%H:%M"),
                "practitioner_id": draft.get("autopilot_change_practitioner_id"),
            }
        )
    for key, said in (("date", parsed.get("date")), ("time", str(parsed.get("time") or "")[:5])):
        if key in stated and said and str(shown[key] or "")[:10] == str(said):
            stated.discard(key)
    if "menu_id" in stated:
        named = await _menu_named_in_text(db, text)
        if named is not None and named.id == shown["menu_id"]:
            stated.discard("menu_id")
    if "practitioner_id" in stated:
        requested = await _extract_requested_practitioner(db, text, parsed)
        if requested is not None and requested.id == shown["practitioner_id"]:
            stated.discard("practitioner_id")
    return stated


async def _ask_change_minutes_again(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservation: Reservation,
    longest: _LongestMinutes,
    lead: str | None = None,
    times: int = 1,
) -> None:
    """今ある予約の施術時間を、上限より長く言われた。上限を伝えて言い直してもらう。予約はそのまま（正解 A16 の P01・P23）。"""
    facts = [*([lead] if lead else []), longest.note(times=times)]
    if longest.fixed:
        # 施術時間が決まっているメニュー。長さは選べないので、どこを変えるかを聞く（Claude Code が決めたこと）
        await _ask_change_item(
            db, user_id=user_id, reply_token=reply_token, reservation=reservation, lead="\n".join(facts)
        )
    else:
        await merge_user_draft(
            db,
            user_id,
            {"autopilot_change_reservation_id": reservation.id, _CHANGE_ASKED_KEY: "duration"},
            drop=_CHANGE_PENDING_KEYS,
        )
        await set_user_mode(db, user_id, "autopilot_change_datetime")
        question = _change_duration_question_plan()
        plan = ReplyPlan(
            facts=facts, ask=question.ask, ask_about=question.ask_about,
            keep=[f"{longest.minutes}分まで", *question.keep, *(clinic_faq.CALL_THE_CLINIC_KEEP if times >= 2 else [])],
        )
        autopilot_log.note("plan", form="over_limit_minutes", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
    await merge_user_draft(db, user_id, {_OVER_LIMIT_COUNT_KEY: times})


class _OverLimitWish(NamedTuple):
    """上限を超えた分数だけを取り除いて、続きの処理に渡すもの。"""

    text: str
    parsed: dict
    longest: _LongestMinutes
    note: str
    asks_minutes: bool  # 新しい予約で、何分かを聞き直すか


async def _receive_over_limit_minutes(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    mode: str | None,
    draft: dict,
    recent_booking: dict | None,
    names_existing: bool,
) -> _OverLimitWish | bool:
    """メニューの上限より長い施術時間（「3時間で」「2時間半」「倍で」）を、どの場面でも先に受ける（正解 Q11・A16）。

    予約は作らない・動かさない。黙って上限に縮めない。超えた分数は覚えない。
    - True：返事まで済ませた（上限を伝えて、いまの質問・確認・候補・一覧を出し直した／何分かを聞いた）
    - _OverLimitWish：日時・担当なども一緒に言われた。分数だけを取り除いたので、続きはいつもの処理に任せる
    - False：上限を超えていない
    """
    parsed = parsed_intent or {}
    in_new_booking = mode in _NEW_BOOKING_MODES and not names_existing
    lengths = [] if _BUTTON_ANSWER.get() else asked_lengths(text)
    ai_minutes = parsed.get("duration_minutes")
    if not lengths and not _BUTTON_ANSWER.get():
        if ai_minutes and int(ai_minutes) in all_lengths(text):
            lengths = [int(ai_minutes)]  # 頼む言い方の表に無くても、AI も同じ長さを施術時間と読んだ
        elif re.fullmatch(r"\d{2,3}", unicodedata.normalize("NFKC", text or "").strip()) and (
            mode == "waiting_time_duration" or draft.get(_CHANGE_ASKED_KEY) == "duration"
        ):
            lengths = [int(unicodedata.normalize("NFKC", text).strip())]  # 何分かを聞いたあとの、数字だけの返事
    doubles = not lengths and not in_new_booking and not _BUTTON_ANSWER.get() and _ratio_request(text) == "double"

    async def _not_over() -> bool:
        if draft.get(_OVER_LIMIT_COUNT_KEY):
            await merge_user_draft(db, user_id, {_OVER_LIMIT_COUNT_KEY: 0})
        return False

    if not (lengths or doubles) or _shift_request_minutes(text) or _asks_to_cancel(text, parsed):
        return await _not_over()

    # 今ある予約の話か。その予約（どれか決まらなければ候補の全部）
    targets: list[Reservation] = []
    in_cancel, in_change = mode in _CANCEL_MODES, mode in _CHANGE_MODES
    asks_change = not in_new_booking and not in_cancel and not in_change
    if asks_change:
        asks_change = names_existing or _asks_to_change_reservation(text, parsed)
    if in_cancel or in_change or asks_change or (not in_new_booking and _asks_duration_change(text)):
        upcoming = await _find_upcoming_reservations(db, patient.id)
        if asks_change and not upcoming:
            return await _not_over()  # 予約が無い人の変更は、見つからないことと電話（正解 Q09）
        ids = {
            "autopilot_cancel_select": draft.get("autopilot_cancel_candidate_ids") or [],
            "autopilot_cancel_confirm": [draft.get("autopilot_cancel_reservation_id")],
            "autopilot_change_select": draft.get("autopilot_change_candidate_ids") or [],
            "autopilot_change_datetime": [draft.get("autopilot_change_reservation_id")],
            "autopilot_change_confirm": [draft.get("autopilot_change_reservation_id")],
        }.get(str(mode))
        targets = [r for r in upcoming if ids is None or r.id in ids]
        if (in_cancel or in_change) and not targets:
            return await _not_over()
    pointed_only = False  # 日時は、どの予約かを言っただけ（動かす先ではない）
    if targets and ids is None:
        pointed = _reservations_pointed_at(text, parsed, targets)
        if len(pointed) == 1:
            targets = pointed
            pointed_only = not (
                (parsed.get("date") or parsed.get("time")) and (parsed.get("current_date") or parsed.get("current_time"))
            )
        elif len(targets) > 1:
            recent = await _find_change_target_reservation(db, patient.id, recent_booking)
            targets = [recent] if recent is not None else targets
    elif targets and len(targets) > 1:
        chosen = _select_cancel_targets(text, targets, parsed)
        if len(chosen) == 1:
            targets, pointed_only = chosen, True

    if targets:
        found = [await _longest_minutes_for_reservation(db, r) for r in targets]
        longest = max((limit for limit in found if limit is not None), default=None, key=lambda limit: limit.minutes)
        if doubles:
            lengths = [_reservation_minutes(targets[0]) * 2] if len(targets) == 1 else []
    else:
        longest = await _longest_minutes_for_menu(
            db,
            await _menu_of_new_booking(db, user_id=user_id, patient=patient, text=text, parsed=parsed, draft=draft),
        )
    if longest is None or not any(minutes > longest.minutes for minutes in lengths):
        return await _not_over()

    times = int(draft.get(_OVER_LIMIT_COUNT_KEY) or 0) + 1
    autopilot_log.note("over_limit_minutes", minutes=lengths, limit=longest.minutes, times=times)
    rest_text = without_lengths(text, longer_than=longest.minutes)
    if doubles:
        rest_text = re.sub(r"(?:2|二)?倍(?:に|で|の)?", "", unicodedata.normalize("NFKC", text))
    rest = {
        **parsed,
        "duration_minutes": None,
        "constraints": [c for c in (parsed.get("constraints") or []) if not str(c).startswith("duration:")],
        "needs_human": False,
    }
    fits = any(minutes <= longest.minutes for minutes in asked_lengths(rest_text))
    others = await _wishes_not_shown_yet(db, rest_text, rest, draft=draft, mode=mode)
    if pointed_only:
        others -= {"date", "time"}
    if targets and others <= {"menu_id"} and len(targets) == 1:
        named = await _menu_named_in_text(db, rest_text)
        others = set() if named is None or named.id == targets[0].menu_id else others
    has_more = bool(others or fits or rest["constraints"])

    if not has_more:
        if in_cancel or asks_change or (targets and not in_change) or (mode == "autopilot_change_select" and pointed_only):
            # 取消はやめて、変更として受ける（正解 A16 の P22・P23）。予約は消さない・動かさない
            lead = _CANCEL_NOT_DONE if in_cancel else None
            if in_cancel or in_change:
                await clear_user_draft(db, user_id)
            if len(targets) == 1:
                await _ask_change_minutes_again(
                    db, user_id=user_id, reply_token=reply_token, reservation=targets[0], longest=longest,
                    lead=lead, times=times,
                )
                return True
            _REPLY_ACK.set("\n".join(filter(None, [lead, longest.note(times=times)])))
            await _start_change_selection(db, user_id=user_id, reply_token=reply_token, reservations=targets)
            await merge_user_draft(db, user_id, {_OVER_LIMIT_COUNT_KEY: times})
            return True
        if mode in _AUTOPILOT_BOOKING_MODES:
            await merge_user_draft(db, user_id, {_OVER_LIMIT_COUNT_KEY: times})
            await _tell_and_reshow_question(
                db, user_id=user_id, reply_token=reply_token, lead=longest.note(ask=True, times=times)
            )
            return True

    # 日時・担当なども一緒に言われた・始まりの場面。分数の言葉だけを取り除いて、続きはいつもの処理に任せる
    await merge_user_draft(db, user_id, {_OVER_LIMIT_COUNT_KEY: times})
    note = longest.note(times=times)
    _REPLY_ACK.set(note)
    return _OverLimitWish(
        rest_text, rest, longest, note,
        asks_minutes=(
            not longest.fixed and not fits and not targets
            and mode in {None, "idle", "waiting_menu", "waiting_datetime", "waiting_time_duration"}
        ),
    )
async def _reply_opening_notice_not_accepted(
    db: AsyncSession, *, user_id: str, reply_token: str | None, mode: str | None
) -> None:
    """空き待ちの依頼で、希望の日時が分からないとき（正解 CD59）。受けていないことを伝え、日時を聞く。

    手続きの途中なら、いまの質問・確認・候補を出し直す（正解 Q27）。取消・変更の手続きも、予約も動かさない。
    """
    if mode in _AUTOPILOT_SETUP_MODES | _AUTOPILOT_BOOKING_MODES:
        await _answer_and_reshow_question(
            db, user_id=user_id, reply_token=reply_token, answer=OPENING_NOTICE_NOT_ACCEPTED, mode=mode
        )
        return
    await clear_user_draft(db, user_id)
    await set_user_mode(db, user_id, "waiting_datetime")
    plan = ReplyPlan(
        facts=[OPENING_NOTICE_NOT_ACCEPTED],
        ask="ご希望の日時をお知らせください。",
        ask_about="ご希望の日時",
        keep=["空き待ち", "しておりません", "日時"],
    )
    autopilot_log.note("plan", form="opening_notice_not_accepted", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


def _wish_beside_opening_notice(rest: str, parsed: dict, mode: str | None, draft: dict) -> dict | None:
    """空き待ちの言い方を除いた残りの文に、受ける用件があるときの読み取り。無ければ None（日時を聞く）。

    日時・時間帯・担当・施術時間・メニューを言っていれば、その予約の希望（変更の途中・「変更」の語があれば、その変更）
    として受ける。AI が残りの文だけから取消・相談と読んでも、空き待ちの依頼であることは変わらないので従わない。
    取消の言葉・ほかの質問が残っていれば、その用件なので読み取りのまま渡す（1通に内容が2つ・正解 Q14）。
    """
    if _CANCEL_WORDS.search(rest):
        return parsed
    # メニュー名だけは、言わなくても前の下書きの値が入っている
    wishes = any(parsed.get(key) for key in ("date", "time", "constraints", "practitioner", "duration_minutes")) or (
        parsed.get("menu_name") not in {None, "", draft.get("menu_name")}
    )
    changing = mode in _CHANGE_MODES
    if wishes or (_has_change_intent(rest) and not changing):
        return {
            **parsed,
            "intent": "change" if changing or _has_change_intent(rest) else "new",
            "has_reservation_intent": True,
            "needs_human": False,
            "polarity": None,
            "attendance": None,
            "reply_action": "reply",
        }
    return parsed if parsed.get("intent") == "question" and _ENDS_AS_QUESTION.search(rest) else None


_ENDS_AS_QUESTION = re.compile(r"(?:か|\?)[\s。]*$", re.MULTILINE)


_FIRST_VISIT_NOTE = "初回はカウンセリングを含め60分ほどお時間をいただいております。"


async def _is_first_visit(db: AsyncSession, user_id: str, draft: dict) -> bool:
    """初回の人か（60分のまま・院長優先。正解 A4・C16・CD45）。新しい予約の処理と同じ見分け方。"""
    if draft.get("first_visit"):
        return True
    if draft.get("practitioner_id"):
        return False
    return await _get_latest_reservation_for_line_user(db, user_id) is None


def _requested_origin_minutes(draft: dict, target_date: date) -> int | None:
    """探し直しの起点＝言われた時刻（取れなかった時刻・確認していた時刻）。

    選んだ枠の確認の途中なら、選んだ枠の開始（CD38）。そうでなければ、下書きに残っている最初に言われた時刻
    （正解 D17・CD34）。日が違う・時刻が無いときは None（日の候補を朝から探す・CD37）。
    """
    picked = draft.get("autopilot_picked_slot")
    if isinstance(picked, dict) and picked.get("start") and picked.get("date") == target_date.isoformat():
        start = _parse_hhmm(picked.get("start"))
        if start:
            return start.hour * 60 + start.minute
    if _parse_iso_date(draft.get("date")) != target_date:
        return None
    asked = _parse_hhmm(draft.get("time"))
    return asked.hour * 60 + asked.minute if asked else None


def _order_candidates_from_origin(
    candidates: list[dict], origin_min: int | None, preferred_id: int | None
) -> list[dict]:
    """案内の並び：希望の担当（D2）→ 起点以降（CD34：起点より前の空きを先頭にしない）→ 開始時刻。"""

    def key(candidate: dict):
        start = _slot_start_minutes(candidate) or 0
        return (
            bool(preferred_id) and candidate.get("practitioner_id") != preferred_id,
            origin_min is not None and start < origin_min,
            start,
        )

    return sorted(candidates, key=key)


def _collapse_to_asked_start(
    candidates: list[dict], origin_min: int | None, preferred_id: int | None
) -> list[dict]:
    """言われた時刻ちょうどから、希望の担当が入れるなら、その1つだけを案内する（案内が確認を兼ねる・CD35）。"""
    if origin_min is None:
        return candidates
    for candidate in candidates:
        if _slot_start_minutes(candidate) == origin_min and (
            not preferred_id or candidate.get("practitioner_id") == preferred_id
        ):
            return [candidate]
    return candidates


async def _confirm_single_slot(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    draft: dict,
    candidate: dict,
    plan: ReplyPlan,
    menu: Menu | None = None,
    original_minutes: int | None = None,
    apologized: bool = False,
) -> None:
    """案内が1つのとき、案内の文が確認（はい／いいえ）を兼ねる（正解 D16・D17・CD18・CD35）。

    確認の「はい」の前に予約は作らない（D13）。確認の状態（autopilot_booking_confirm）に置くので、「30分で」
    「45分でお願いします」「やっぱり60分」は既存の言い直しの道（restated_booking）で受ける。開始・担当・分数は
    下書きに残す（短い分数を選ばれても同じ開始・担当で確認を出し直す・CD18・CD38）。
    """
    day = date.fromisoformat(str(candidate["date"]))
    begin = _parse_hhmm(candidate["start"])
    finish = _parse_hhmm(candidate["end"])
    start_dt = datetime.combine(day, begin, tzinfo=JST)
    end_dt = datetime.combine(day, finish, tzinfo=JST)
    minutes = int((end_dt - start_dt).total_seconds() // 60)
    menu_id = draft.get("menu_id") or (menu.id if menu else None)
    menu_name = draft.get("menu_name") or (menu.name if menu else None)
    # 最初に言われた施術時間（別の日になったとき戻す・D19・CD49）
    wanted_minutes = int(
        draft.get(_ORIGINAL_MINUTES_KEY)
        or original_minutes
        or _shown_original(draft, int(draft.get("duration_minutes") or minutes))
    )
    request_id = await create_pending_request(
        db,
        {
            "user_id": user_id,
            "customer_name": patient.name,
            "date": day.isoformat(),
            "time": begin.strftime("%H:%M"),
            "menu_name": menu_name,
            "menu_id": menu_id,
            "duration_minutes": minutes,
            "available": True,
            "practitioner_id": candidate.get("practitioner_id"),
            "practitioner_name": candidate.get("practitioner_name"),
            "alternatives": [],
            "start_time_iso": start_dt.isoformat(),
            "end_time_iso": end_dt.isoformat(),
            "availability_text": "短い施術時間での案内",
        },
    )
    await update_request(db, request_id, line_user_id=user_id, status="awaiting_patient_confirmation")
    await merge_user_draft(
        db,
        user_id,
        {
            "date": day.isoformat(),
            "time": begin.strftime("%H:%M"),
            "duration_minutes": minutes,
            "practitioner_id": candidate.get("practitioner_id"),
            "practitioner_name": candidate.get("practitioner_name"),
            # 最初に言われた施術時間（別の日になったとき戻す・D19・CD49）と、今日の取れない形を案内した印（CD50）
            _ORIGINAL_MINUTES_KEY: wanted_minutes,
            **(
                {_TODAY_DECLINED_KEY: _today_declined_mark(draft, apologized=apologized)}
                if day == now_jst().date()
                else {}
            ),
        },
        request_id,
        drop=("autopilot_picked_slot", "autopilot_right_away"),
    )
    if candidate.get("shortened"):
        await _remember_short_openings(
            db,
            user_id,
            [{**candidate, "duration_minutes": minutes}],
            practitioner_id=candidate.get("practitioner_id") if draft.get("practitioner_id") else None,
            wanted_minutes=wanted_minutes,
        )
    await set_user_mode(db, user_id, "autopilot_booking_confirm", request_id)
    await _reply_plan(reply_token, "booking", plan)


def _fit_confirm_plan_for(
    candidate: dict,
    min_duration: int,
    *,
    lead_note: str | None = None,
    unavailable_note: str | None = None,
    if_short: bool = False,
    other_day: bool = False,
) -> ReplyPlan:
    day = date.fromisoformat(str(candidate["date"]))
    label = _format_date_with_weekday_jp(day)
    return shorten_offer.fit_confirm_plan(
        day=shorten_offer.day_phrase(day, now_jst().date(), label),
        day_key=label,
        start=str(candidate["start"]),
        minutes=int(candidate["duration_minutes"]),
        practitioner_name=candidate.get("practitioner_name"),
        min_minutes=min_duration,
        lead_note=lead_note,
        unavailable_note=unavailable_note,
        if_short=if_short,
        other_day=other_day,
    )


def _restates_minutes_midway(text: str, parsed: dict | None, mode: str | None) -> bool:
    """候補を出した後・確認の途中に、施術時間を言い直した文か（分数を言っている。料金の質問・取消は除く）。"""
    if mode not in {"adjusting", "autopilot_booking_confirm", "autopilot_slot_confirm"}:
        return False
    if (parsed or {}).get("intent") == "cancel" or _has_cancellation_intent(text):
        return False
    if shorten_offer.is_price_topic(text) or _LATE_NOTICE.search(text or ""):
        # 料金の質問・遅れの連絡の中の「30分」は、施術時間の言い直しではない
        return False
    if _shift_request_minutes(text):
        # 「30分遅らせて変更したい」の30分は、ずらす量であって施術時間ではない（正解 A19）
        return False
    return bool(_stated_duration(text, parsed))


async def _new_booking_start_being_confirmed(
    db: AsyncSession, user_id: str, mode: str | None, draft: dict, request_id: str | None
) -> datetime | None:
    """新しい予約の確認（はい／いいえ）に、いま出している開始。確認の途中でなければ None。"""
    if mode == "autopilot_slot_confirm":
        picked = draft.get("autopilot_picked_slot") or {}
        day, start = _parse_iso_date(picked.get("date")), _parse_hhmm(picked.get("start"))
        return datetime.combine(day, start, tzinfo=JST) if day and start else None
    if mode == "autopilot_booking_confirm" and request_id:
        start = _parse_request_start(await get_request(db, request_id, line_user_id=user_id))
        return start.astimezone(JST) if start else None
    if mode in {"autopilot_confirm_usual", "autopilot_confirm_previous"}:
        # いつもの・前回の施術時間を確かめている間に、もう日時を言われている（P11・P12 の A27）
        day, start = _parse_iso_date(draft.get("date")), _parse_hhmm(draft.get("time"))
        return datetime.combine(day, start, tzinfo=JST) if day and start else None
    return None


async def _reoffer_autopilot_candidates(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    state: dict,
    filters: SlotFilters,
    nominated: bool = False,
    unnominated: bool = False,
) -> bool:
    """候補提示後の条件変更を受けて再検索し、必ず1通返す。

    unnominated：この1通で指名を取り下げられた（「どなたでも大丈夫です」）。今日の案内のあとなら、指名なしで（別の担当も）案内し直す（CD32・CD48）。
    nominated：この1通で担当を名指しされた（「時田先生で」「院長先生がいいです」）。今日の話なら、指名の担当だけにして、
    別の担当を取り下げる（正解 D8・CD48）。

    施術時間を短くしたい・変えたいと言われたとき（正解 D17）は、言われた時刻を起点に、その施術時間が収まる枠を
    探して、開始時刻と施術時間（分）をコードの骨格ではっきり案内する。言われた分数は「短くてもよい」より優先する。
    """
    draft = state.get("draft") or {}
    previous = state.get("previous") or {}
    menu = await _resolve_menu(db, draft.get("menu_name"))
    if not menu and not draft.get("duration_minutes"):
        return False
    # 言い直される前に患者さんが見ていた施術時間（別の日になったとき戻す・D19・CD49）
    original_minutes = int(
        draft.get(_ORIGINAL_MINUTES_KEY)
        or previous.get(_ORIGINAL_MINUTES_KEY)
        or _shown_minutes(previous or draft, None)
        or previous.get("duration_minutes")
        or draft.get("duration_minutes")
        or (menu.duration_minutes if menu else 60)
    )
    # 時間を選べるメニューで施術時間が分からないときは、下限の分数で探し直さずに何分かを聞く（正解 C8）
    if menu and menu.is_duration_variable and not draft.get("duration_minutes"):
        await set_user_mode(db, user_id, "waiting_time_duration", state.get("request_id"))
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(_duration_question_plan(menu.name)))
        return True

    base_duration = int(draft.get("duration_minutes") or (menu.duration_minutes if menu else 60))
    # menus.duration_minutes は可変メニューでは「10分刻みの単位」であり最低施術時間ではない。
    # そのまま下限にすると10分の施術を予約してしまうため、安全弁を必ず噛ませる。
    autopilot_floor = await get_autopilot_min_duration(db)
    min_duration = effective_menu_min_duration(menu, autopilot_floor) if menu else base_duration

    # 患者が新しい日付を明示したら、前回の条件（「短くてもいい」等）は引き継がない。
    # 引き継ぐと、以前の会話で言った条件がいつまでも生き残って別日の検索を歪める。
    previous_offer = draft.get("autopilot_offered_slots") or []
    requested_date = _parse_iso_date((parsed_intent or {}).get("date"))
    previous_date = _parse_iso_date(previous_offer[0].get("date") if previous_offer else None)
    starts_new_search = bool(requested_date and previous_date and requested_date != previous_date)
    merged_filters = (
        filters
        if starts_new_search
        else (
            SlotFilters.from_dict(draft["autopilot_filters"])
            if draft.get("autopilot_filters")
            # いつもの の確認のあとに出した最初の候補では、条件が下書きの言葉のまま残っている
            else build_slot_filters([c for c in draft.get("constraints") or [] if str(c).startswith("window:")])
        ).merge(filters)
    )

    # 施術時間を短くしたい・変えたい（正解 D17）。
    # - 分数を言った（「30分でもだめですか？」）：言われた分数で探す。「短くてもよい」より分数を優先する。
    #   前に言った「短くてもいい」が残っていても、言われた分数を下限まで縮めない（R10）
    # - 分数を言わない「短くてもいい」：起点から収まる最長を、プログラムが空きから決める（CD36）
    stated_now = _stated_duration(text, parsed_intent)
    first_visit = await _is_first_visit(db, user_id, draft)
    flex_fit = bool(
        filters.duration_flexible and not stated_now and not (filters.earlier or filters.later)
    )
    can_shorten = (menu is None or menu.is_duration_variable) and not first_visit and base_duration > min_duration
    short_request_note: str | None = None
    if stated_now:
        wanted = int(stated_now)
        if first_visit and wanted < FIRST_VISIT_DURATION_MINUTES:
            # 初回の60分は、カウンセリングを含む枠（A4・C16・CD45）
            search_duration = FIRST_VISIT_DURATION_MINUTES
            short_request_note = _FIRST_VISIT_NOTE
        elif menu is not None and not menu.is_duration_variable and wanted < min_duration:
            # 時間が決まっているメニューは、黙って元の分数に戻さず、その分数での案内だと伝える（CD44）
            search_duration = min_duration
            short_request_note = f"このメニューは{min_duration}分でのご案内です。"
        else:
            search_duration = max(wanted, min_duration)
    elif flex_fit:
        search_duration = max(base_duration, min_duration)
        if first_visit and base_duration >= FIRST_VISIT_DURATION_MINUTES:
            short_request_note = _FIRST_VISIT_NOTE
        elif menu is not None and not menu.is_duration_variable:
            short_request_note = f"このメニューは{min_duration}分でのご案内です。"
    else:
        # 短縮の下限はメニューの実質最低時間。これより短くしない。
        search_duration = max(
            min(base_duration, min_duration) if merged_filters.duration_flexible else base_duration,
            min_duration,
        )
    d17 = bool(stated_now) or flex_fit

    offered = draft.get("autopilot_offered_slots") or []
    offered_date = _parse_iso_date(offered[0].get("date") if offered else None)
    # 「もっと早く/もっと遅く」は“いま話している日”の中での要望。
    # 患者が別の日を明言していない限り、提示済み候補の日を動かさない。
    # （ここを解析結果まかせにすると、履歴に残った別の日付へ勝手に飛ぶ）
    # 確認の途中なら、確認している日の中（正解 Q20）。ほかの日を言われたら、その日の話
    confirming: datetime | None = state.get("confirming_start")
    if confirming is not None and requested_date not in {None, confirming.date()}:
        confirming = None
    if confirming is not None:
        target_date = confirming.date()
    elif (merged_filters.earlier or merged_filters.later) and offered_date:
        target_date = offered_date
    else:
        target_date = (
            _parse_iso_date((parsed_intent or {}).get("date"))
            or _parse_iso_date(draft.get("date"))
            or offered_date
            or now_jst().date()
        )
    if undecided_away_from(parsed_intent, target_date):
        await _ask_which_day_in_period(
            db, user_id=user_id, reply_token=reply_token, request_id=state.get("request_id")
        )
        return True
    if await _refuse_beyond_horizon(
        db, user_id=user_id, reply_token=reply_token, day=target_date, request_id=state.get("request_id")
    ):
        return True
    # 「もっと早い／遅い」は、見せた候補をくり返さず、その先を出す（正解 Q20・Q39）
    beyond: shown_slots.ShownSlots | None = None
    if (merged_filters.earlier or merged_filters.later) and not d17:
        window_now = (merged_filters.window_start_min, merged_filters.window_end_min)
        beyond = shown_slots.shown_so_far(
            draft,
            talk="new",
            day=target_date,
            minutes=search_duration,
            practitioner_id=draft.get("practitioner_id"),
            offered=offered,
            offer_id=(draft.get(offered_slots.DRAFT_KEY) or {}).get("offer_id"),
            confirming=confirming.hour * 60 + confirming.minute if confirming else None,
        )
        if beyond is not None:
            # 条件の置き場に残っているのは「もっと遅い」で狭めたあとの時間帯。本人が言った時間帯に戻してから探す
            said_window = window_now if beyond.narrowed != window_now else beyond.window
            merged_filters.window_start_min, merged_filters.window_end_min = said_window
            beyond = replace(beyond, window=said_window)
            offered = [
                {"date": target_date.isoformat(), "start": f"{start // 60:02d}:{start % 60:02d}"} for start in beyond.last
            ]
    earliest_offered, latest_offered = _offered_slot_bounds(offered, target_date)
    if merged_filters.earlier and earliest_offered is not None:
        merged_filters.narrow_end(earliest_offered + search_duration)
    if merged_filters.later and latest_offered is not None:
        merged_filters.narrow_start(latest_offered)

    desired_minutes = merged_filters.window_start_min
    parsed_time = (parsed_intent or {}).get("time")
    if parsed_time:
        try:
            hour, minute = map(int, str(parsed_time).split(":"))
            desired_minutes = hour * 60 + minute
        except ValueError:
            pass
    elif d17 and not starts_new_search:
        # 言われた時刻（取れなかった時刻・確認していた時刻）を起点にする（CD34・CD38）。
        # Gemini には会話の履歴を渡さないので、「30分でも」と言われた文に時刻は無い。覚えているのはコード側（下書き）
        asked_minutes = _requested_origin_minutes(draft, target_date)
        if asked_minutes is not None:
            desired_minutes = asked_minutes
    origin_min = desired_minutes if d17 else None
    desired_time = time((desired_minutes or 0) // 60 % 24, (desired_minutes or 0) % 60)
    preferred_id = draft.get("practitioner_id")
    # 今日の話をしているときは、短縮・担当の変更・分数の言い直しのどれでも、明日以降へ広げない。
    # 明日以降は、患者さんが別の日を言うまで案内しない（正解 D18・CD46・CD52）
    today_only = target_date == now_jst().date()
    # 担当を指名している（言われた・今の1通で名指しされた）ときは、今日のうちは、その担当だけ（正解 D8・CD48）
    named_today = bool(preferred_id) and _practitioner_is_named(draft) and today_only

    request_id = state.get("request_id")
    if (
        ((nominated and named_today) or (unnominated and today_only and not _practitioner_is_named(draft)))
        and (draft.get(_TODAY_DECLINED_KEY) or draft.get(_SHORTER_FIT_KEY))
        # 名指しと一緒に時刻・日を言われたとき（「上田先生で15時で」）は、言われた時刻を確かめる今までの流れに任せる
        and not (_mentions_clock_time(text) or _mentions_explicit_date(text) or (parsed_intent or {}).get("time"))
        and not stated_now
        and not flex_fit
        and not filters.has_condition
        and not starts_new_search
    ):
        # 今日の案内（D18：取れない形・D16：このあとすぐ）のあとに、担当を名指しされた（「院長先生がいいです」「時田先生で」）。
        # 指名の担当だけで、今日のうちに取れる形を探し直す（別の担当を取り下げる）。最初に言われた施術時間・言われた時刻から
        asked_minutes = _requested_origin_minutes(draft, target_date)
        origin = asked_minutes if asked_minutes is not None else earliest_same_day_start_min(now_jst())
        origin = min(origin, 24 * 60 - 1)
        asked_length = int(draft.get(_ORIGINAL_MINUTES_KEY) or draft.get("duration_minutes") or base_duration)
        if draft.get(_TODAY_DECLINED_KEY):
            await _offer_today_options(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=patient,
                draft=draft,
                menu=menu,
                duration=asked_length,
                preferred_practitioner_id=preferred_id,
                named=named_today,
                first_visit=first_visit,
                target_date=target_date,
                target_time=time(origin // 60, origin % 60),
                text=text,
                parsed_intent=parsed_intent,
                request_id=request_id,
                first_visit_note=_FIRST_VISIT_NOTE if first_visit else None,
            )
            return True
        if await _offer_shorter_fit_today(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            draft=draft,
            menu=menu,
            duration=asked_length,
            preferred_practitioner_id=preferred_id,
            named=named_today,
            first_visit=first_visit,
            target_date=target_date,
            target_time=time(origin // 60, origin % 60),
            text=text,
            parsed_intent=parsed_intent,
            request_id=request_id,
        ):
            return True
    candidates: list[dict] = []
    beyond_lead_note: str | None = None
    if beyond is not None:
        direction = "earlier" if merged_filters.earlier else "later"
        # 指名の担当だけ（別の担当で埋めない・A4・D8）
        named_only = bool(preferred_id) and _practitioner_is_named(draft)
        step = await shown_slots.next_slots(
            _finder_of_unshown_slots(
                db,
                day=target_date,
                minutes=search_duration,
                practitioner_id=preferred_id,
                only_preferred=named_only,
                avoid_patient_id=patient.id,
            ),
            beyond,
            direction,
        )
        candidates = step.candidates
        practitioner_name = draft.get("practitioner_name") if named_only else None
        if not candidates:
            # この先に枠が無い。見せた候補は残し（時刻で選べるように）、分からない返事には数えない（意味の分かる返事・Q30）
            await merge_user_draft(
                db,
                user_id,
                {**beyond.to_draft(), "date": target_date.isoformat(), "autopilot_negotiation_failures": 0},
                request_id,
                drop=("autopilot_picked_slot",) if confirming else (),
            )
            await set_user_mode(db, user_id, "adjusting", request_id)
            plan = _no_slot_beyond_plan(
                beyond,
                direction,
                step.edge,
                practitioner_name=practitioner_name,
                conditioned=beyond.window != (None, None),
            )
            autopilot_log.note("plan", form="no_slot_beyond_shown", plan=plan)
            if reply_token:
                await reply_to_line(reply_token, await _polished_from_plan(plan))
            return True
        if step.turned_back:
            beyond_lead_note = _no_slot_beyond_fact(direction, step.edge, practitioner_name=practitioner_name)
    elif flex_fit and can_shorten:
        if origin_min is None:
            # 起点の時刻が下書きに無い（日だけ）。何分かを聞き返さず、その日のいちばん長い空きを案内する（正解 D22）
            await _offer_longest_openings(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=request_id,
                patient=patient,
                draft=draft,
                target_date=target_date,
                duration=original_minutes,
                text=text,
                parsed_intent=parsed_intent,
            )
            return True
        fits = await build_fit_options(
            db,
            target_date,
            origin_min,
            base_minutes=base_duration,
            min_minutes=min_duration,
            preferred_practitioner_id=preferred_id,
            # 担当を指名しているときは、その担当だけ（A4・D8）。いつもの担当は、ほかの担当も並べる（CD32）
            only_preferred=bool(preferred_id) and _practitioner_is_named(draft),
            avoid_patient_id=patient.id,
        )
        candidates = [fit.to_candidate() for fit in fits]
        for candidate in candidates:
            # 短い枠を案内したあとの「短くてもいい」では、下書きの分数がもう短い。最初の希望より短ければ、短縮の案内
            candidate["shortened"] = bool(candidate.get("shortened")) or candidate["duration_minutes"] < original_minutes
        search_duration = candidates[0]["duration_minutes"] if candidates else search_duration
    else:
        candidates = await _search_negotiated_candidates(
            db,
            target_date=target_date,
            filters=merged_filters,
            duration_minutes=search_duration,
            preferred_practitioner_id=preferred_id,
            desired_time=desired_time,
            earliest_offered=earliest_offered,
            latest_offered=latest_offered,
            # 「もっと早い／遅い」は提示済みの日の中で探す要望。空きが無いからと
            # 別日へ移すと、患者が今日について尋ねた会話を壊してしまう。
            # 今日の話をしているときの短縮の要望も同じで、明日以降は患者さんが日を言うまで案内しない（CD46）
            same_day_only=merged_filters.earlier or merged_filters.later or today_only,
            preferred_first=d17,
            # 指名の担当だけ（別の担当で埋めない）。今日以外の日も同じ（正解 A4・D8・CD48）
            only_preferred=bool(preferred_id) and _practitioner_is_named(draft),
            avoid_patient_id=patient.id,
        )
        if d17:
            shown = _shown_minutes(draft, "autopilot_slot_confirm" if draft.get("autopilot_picked_slot") else None)
            original = int(draft.get(_ORIGINAL_MINUTES_KEY) or previous.get(_ORIGINAL_MINUTES_KEY) or shown or base_duration)
            for candidate in candidates:
                candidate["duration_minutes"] = search_duration
                candidate["shortened"] = search_duration < original

    # 分数を短くする案内のときだけ、起点からの並べ替え・案内1つの確認への切り替えをする。分数を長くする言い直し
    # （「40分にして」）は、今までどおり候補を並べる（正解 C17）
    if d17 and candidates and any(c.get("shortened") for c in candidates):
        candidates = _collapse_to_asked_start(
            _order_candidates_from_origin(candidates, origin_min, preferred_id), origin_min, preferred_id
        )
        if len(candidates) == 1:
            # 案内が1つなら、案内の文が確認を兼ねる（CD35）
            plan = _fit_confirm_plan_for(candidates[0], min_duration if (flex_fit and can_shorten) else search_duration)
            if short_request_note:
                plan.facts.insert(0, short_request_note)
            await _confirm_single_slot(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=patient,
                draft=draft,
                candidate=candidates[0],
                plan=plan,
                menu=menu,
                original_minutes=original_minutes,
            )
            return True

    same_day = [candidate for candidate in candidates if str(candidate.get("date")) == target_date.isoformat()]
    if (
        not flex_fit
        and not (merged_filters.earlier or merged_filters.later)
        # 別の日の枠しか見つからないときも、話している日の短い空きを先に案内する。その日を外してほしいと言われたときは除く
        and merged_filters.allows_date(target_date)
        and await _offer_short_openings(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=request_id,
            patient=patient,
            draft=draft,
            target_date=target_date,
            duration=search_duration,
            others=same_day,
            text=text,
            parsed_intent=parsed_intent,
            window=(merged_filters.window_start_min, merged_filters.window_end_min),
        )
    ):
        return True

    if not candidates:
        narrowed = bool(
            merged_filters.earlier
            or merged_filters.later
            or merged_filters.window_start_min is not None
            or merged_filters.window_end_min is not None
            or merged_filters.exclude_weekdays
            or merged_filters.exclude_dates
        )
        if today_only and not narrowed:
            # 今日のうちに取れる形が1つも無い。明日以降を勝手に案内せず、何日にするかだけ聞く（CD39・CD46）
            await _reply_no_slot_today(db, user_id=user_id, reply_token=reply_token, request_id=request_id)
            return True
        failures = int(draft.get("autopilot_negotiation_failures") or 0) + 1
        await merge_user_draft(
            db,
            user_id,
            {
                "autopilot_filters": merged_filters.to_dict(),
                "autopilot_negotiation_failures": failures,
            },
            request_id,
        )
        if failures >= 3:
            await _handoff_autopilot_to_human(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=patient,
                text=text,
                parsed_intent=parsed_intent,
                notification=f"LINE候補提示が続けて不成立: {patient.name}様",
            )
            return True
        if reply_token and not today_only and preferred_id and _practitioner_is_named(draft):
            # 指名の担当に、その日（今日以外）の言われた条件に合う枠が無い。別の担当を並べず、ほかの日時か担当の変更を聞く（A4・D8）
            await _reply_named_has_no_slot(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=request_id,
                draft=draft,
                target_date=target_date,
                conditioned=True,
            )
        elif reply_token and today_only:
            # 今日のうちで、言われた条件（時間帯・もっと早く／遅く）に合う枠が無い。明日以降の日付は出さない（D18）
            plan = ReplyPlan(
                facts=["ご希望の条件では、本日ご案内できる枠がございません。"],
                ask="ほかのお時間をご希望でしたら、お知らせください。",
                ask_about="ほかのお時間",
                keep=["本日"],
            )
            autopilot_log.note("plan", form="no_slot_today_narrowed", plan=plan)
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        elif reply_token:
            await reply_to_line(
                reply_token,
                await _compose_autopilot_reply(
                    "no_candidates",
                    {
                        "date": _format_date_with_weekday_jp(target_date),
                        "menu": draft.get("menu_name"),
                        "duration_minutes": search_duration,
                        # 今日の話のあいだは、明日以降の日付を渡さない（正解 D18）
                        **(
                            {"today_only": True}
                            if today_only
                            else {"next_open_dates": await next_open_dates(db, target_date)}
                        ),
                        # 条件に合う枠が無くても、その日に何が空いているかは伝えられる。
                        # 「空きがありません」だけ返すと、患者にはその日が全滅に読める。
                        "day_availability": await build_day_availability_summary(
                            db, target_date, search_duration, avoid_patient_id=patient.id
                        ),
                        "patient_message": text,
                    },
                    parsed_intent,
                ),
            )
        return True

    payload = {
        "user_id": user_id,
        "customer_name": patient.name,
        "date": target_date.isoformat(),
        "time": desired_time.strftime("%H:%M"),
        "menu_name": draft.get("menu_name"),
        "menu_id": draft.get("menu_id") or (menu.id if menu else None),
        "duration_minutes": search_duration,
        "available": False,
        "practitioner_id": None,
        "alternatives": candidates,
        "start_time_iso": datetime.combine(target_date, desired_time, tzinfo=JST).isoformat(),
        "end_time_iso": (
            datetime.combine(target_date, desired_time, tzinfo=JST) + timedelta(minutes=search_duration)
        ).isoformat(),
        "availability_text": "条件変更による再検索",
    }
    if request_id:
        await update_request(
            db,
            request_id,
            line_user_id=user_id,
            alternatives=candidates,
            duration_minutes=search_duration,
            menu_id=payload["menu_id"],
            menu_name=payload["menu_name"],
            status="alternatives_sent",
        )
    else:
        request_id = await create_pending_request(db, payload)

    offer = offered_slots.new_offer(candidates, search_duration)
    await merge_user_draft(
        db,
        user_id,
        {
            **offer.to_draft(),
            "autopilot_filters": merged_filters.to_dict(),
            "autopilot_offered_slots": _to_offered_slots(candidates),
            "autopilot_offer_duration": search_duration,
            "autopilot_negotiation_failures": 0,
            # 再検索で実際に使った条件を予約フォームの箱へ戻す。
            # ここを書かないと、返信へ渡す booking_form が古い条件のままになり、
            # 「いま何が決まっているか」を見て話せなくなる。
            # 分数を言い直された（D17）ときは、言われた分数を残す。分数を言わない「短くてもいい」のときは、
            # 患者さんの元の希望（箱の分数）のままにして、案内した分数を本人の希望にしない（R11）
            "date": target_date.isoformat(),
            "duration_minutes": search_duration if not flex_fit else base_duration,
            # 最初に言われた施術時間。別の日になったとき、短縮の分数を持ち越さずここへ戻す（D19・CD49）
            _ORIGINAL_MINUTES_KEY: original_minutes,
            # 今日の取れない形を案内した。別の日を言われたら、おわびして何時かを聞く（D19・CD50）
            **({_TODAY_DECLINED_KEY: _today_declined_mark(draft)} if (d17 and today_only) else {}),
            **(
                replace(
                    beyond.with_shown(candidates, offer.offer_id),
                    narrowed=(merged_filters.window_start_min, merged_filters.window_end_min),
                ).to_draft()
                if beyond is not None
                else {}
            ),
        },
        request_id,
        drop=("autopilot_picked_slot",) if d17 or confirming else (),
    )
    await set_user_mode(db, user_id, "adjusting", request_id)
    if reply_token:
        context = {
            "alternatives": candidates,
            "vague": True,
            "menu": draft.get("menu_name"),
            "duration_minutes": search_duration,
            "duration_shortened": search_duration < base_duration,
            "standard_duration_minutes": base_duration,
            "patient_message": text,
            # 同日で見つからず別日へ広げた場合は、それを必ず伝えさせる。
            # 黙って別日の候補を出すと「勝手に日付が変わった」と受け取られる。
            **_date_shift_context(target_date, candidates),
            # 希望担当の枠を出せていないなら、その事実も同じ重みで伝えさせる。
            **_preferred_practitioner_context(draft, candidates),
            **({"lead_note": beyond_lead_note} if beyond_lead_note else {}),
        }
        if d17:
            # 開始時刻と施術時間（分）は、コードの骨格が必ず言う（D17）。骨格に無い時刻・分数は整えた文が書けない
            context["show_minutes"] = True
            if short_request_note:
                context["short_request_note"] = short_request_note
        else:
            context["day_availability"] = await build_day_availability_summary(
                db, target_date, search_duration, avoid_patient_id=patient.id
            )
        await _reply_offer(
            reply_token,
            offer,
            await _compose_autopilot_reply("offer_alternatives", context, parsed_intent),
        )
    return True


async def _offer_shorter_fit_today(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    draft: dict,
    menu: Menu | None,
    duration: int,
    preferred_practitioner_id: int | None,
    named: bool,
    first_visit: bool,
    target_date: date,
    target_time: time,
    text: str,
    parsed_intent: dict | None,
    request_id: str | None,
) -> bool:
    """今日このあとすぐ、言われた施術時間が最早の開始から次の予約までに収まらないとき（正解 D16）。

    最早の開始（受け取りの15分後・A11）を伝え、収まる施術時間を案内して聞く
    （「10:30〜でしたら45分の施術が可能です。ご予約されますか？」）。それより短い 30分・20分でも可能と添える。
    言われた施術時間のまま次の予約に重ねない。開始時刻・分数は、空きからプログラムが決める。

    出さないとき（False を返し、今までの流れに任せる）：言われた施術時間のまま最早の開始に入る（A11：
    どんなに空いていても普通に取る）・収まる施術時間が下限（20分）に満たない・短縮できない
    （保険診療の15分・初回の60分・時間が決まっているメニュー）。
    """
    floor = await get_autopilot_min_duration(db)
    min_duration = duration if first_visit else (effective_menu_min_duration(menu, floor) if menu else floor)
    if min_duration >= duration:
        return False
    earliest = earliest_same_day_start_min(now_jst())
    if earliest >= 24 * 60:
        return False
    fits = await build_fit_options(
        db,
        target_date,
        earliest,
        base_minutes=duration,
        min_minutes=min_duration,
        preferred_practitioner_id=preferred_practitioner_id,
        only_preferred=named and bool(preferred_practitioner_id),
        exact_start=True,
        avoid_patient_id=patient.id,
    )
    if not fits:
        return False
    if preferred_practitioner_id:
        mine = next((fit for fit in fits if fit.practitioner_id == preferred_practitioner_id), None)
    else:
        # 担当の希望が無ければ、言われた施術時間のまま入れる人がいれば普通に取る
        mine = None if any(not fit.shortened for fit in fits) else fits[0]
    if mine is None or not mine.shortened:
        return False
    # いつもの担当は短縮しか入らないが、別の担当なら言われた施術時間のまま入るとき、どちらも案内する（CD32）。
    # 指名があるときは、その担当だけ（A4・D8）
    others_full = (
        []
        if named
        else [fit for fit in fits if fit.practitioner_id != mine.practitioner_id and not fit.shortened]
    )
    candidates = [mine.to_candidate()] + [fit.to_candidate() for fit in others_full]
    lead_note = _lead_note(target_date, target_time)
    if len(candidates) == 1:
        await _confirm_single_slot(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=patient,
            draft=draft,
            candidate=candidates[0],
            plan=_fit_confirm_plan_for(candidates[0], min_duration, lead_note=lead_note),
            menu=menu,
        )
        await merge_user_draft(db, user_id, {_SHORTER_FIT_KEY: True})
        return True
    await _remember_short_openings(
        db, user_id, candidates, practitioner_id=preferred_practitioner_id, wanted_minutes=duration
    )
    request_id = await create_pending_request(
        db,
        {
            "user_id": user_id,
            "customer_name": patient.name,
            "date": target_date.isoformat(),
            "time": f"{earliest // 60:02d}:{earliest % 60:02d}",
            "menu_name": draft.get("menu_name") or (menu.name if menu else None),
            "menu_id": draft.get("menu_id") or (menu.id if menu else None),
            "duration_minutes": duration,
            "available": False,
            "practitioner_id": None,
            "alternatives": candidates,
            "start_time_iso": datetime.combine(target_date, time(earliest // 60, earliest % 60), tzinfo=JST).isoformat(),
            "end_time_iso": datetime.combine(
                target_date, time(earliest // 60, earliest % 60), tzinfo=JST
            ).isoformat(),
            "availability_text": "このあとすぐ：短い施術時間と言われた施術時間の案内",
        },
    )
    await update_request(db, request_id, line_user_id=user_id, status="alternatives_sent")
    offer = offered_slots.new_offer(candidates, candidates[0]["duration_minutes"])
    await merge_user_draft(
        db,
        user_id,
        {
            **offer.to_draft(),
            "autopilot_offered_slots": _to_offered_slots(candidates),
            "autopilot_offer_duration": candidates[0]["duration_minutes"],
            "autopilot_negotiation_failures": 0,
            _SHORTER_FIT_KEY: True,
        },
        request_id,
        drop=("autopilot_right_away", "autopilot_picked_slot"),
    )
    await set_user_mode(db, user_id, "adjusting", request_id)
    context = {
        "alternatives": candidates,
        "vague": True,
        "show_minutes": True,
        "menu": draft.get("menu_name") or (menu.name if menu else None),
        "duration_minutes": duration,
        "patient_message": text,
        **_preferred_practitioner_context(draft, candidates),
    }
    if lead_note:
        context["lead_note"] = lead_note
    # 収まる最長の施術時間と、より短い施術時間でも可能なこと（D16）は、案内が2つ以上でも骨格の文に入れる
    fit_note = _right_away_fit_note([mine], min_duration)
    if fit_note:
        context["fit_note"] = fit_note
    await _reply_offer(
        reply_token, offer, await _compose_autopilot_reply("offer_alternatives", context, parsed_intent)
    )
    return True


async def _confirm_earliest_for_lead(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    draft: dict,
    menu: Menu | None,
    duration: int,
    preferred_practitioner_id: int | None,
    prefer_director: bool = False,
    target_date: date,
    target_time: time,
    note: str | None = None,
) -> bool:
    """今日の、15分より前（過ぎた時刻を含む）の時刻を言われたとき、最早の開始を1つ案内して確認する（正解 A96・CD23・CD35）。

    「◯◯〜は直前のため承れません。」と短く伝え、「本日 10:30〜でしたら時田先生で60分の施術が可能です。ご予約されますか？」と
    聞く。案内の文が確認（はい／いいえ）を兼ねる（D13）。言われた施術時間が最早の開始に収まらないときは、D16 が先に受ける
    （この関数の前に _offer_shorter_fit_today を呼ぶ）。最早の開始に希望の担当が入らない（別の担当なら入る等）ときは
    False を返し、今までの候補（ボタン）の道に任せる。
    """
    now = now_jst()
    if target_date != now.date() or _lead_note(target_date, target_time) is None:
        return False
    earliest = earliest_same_day_start_min(now)
    if earliest >= 24 * 60:
        return False
    start = time(earliest // 60, earliest % 60)
    practitioner, start_dt, end_dt, _gap_before, _gap_after = await find_best_practitioner_for_line(
        db,
        target_date,
        start,
        duration,
        prefer_director=prefer_director,
        practitioner_id=preferred_practitioner_id,
        avoid_patient_id=patient.id,
    )
    if practitioner is None:
        return False
    candidate = {
        **ScoredSlot(target_date, start, end_dt.time(), practitioner.id, practitioner.name, 0.0).to_dict(),
        "duration_minutes": duration,
    }
    plan = _fit_confirm_plan_for(candidate, duration, lead_note=_lead_note(target_date, target_time))
    if note:
        plan.note = note
    await _confirm_single_slot(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=patient,
        draft=draft,
        candidate=candidate,
        plan=plan,
        menu=menu,
    )
    return True


async def _renegotiate_autopilot_change(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    state: dict,
    filters: SlotFilters,
    nominated_practitioner_id: int | None = None,
) -> bool:
    """変更候補の確認中に条件が変わったら、変更先を再探索して出し直す。

    担当を名指しされたとき（nominated_practitioner_id）は、その担当の枠だけを探す（変更先の担当を変える・正解 D8・F2）。
    """
    draft = state.get("draft") or {}
    reservation_id = draft.get("autopilot_change_reservation_id")
    reservation = await db.get(Reservation, int(reservation_id)) if reservation_id else None
    if not reservation:
        return False
    if (
        (filters.earlier or filters.later)
        and filters.window_start_min is None
        and filters.window_end_min is None
        and await _offer_change_beyond_shown(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            draft=draft,
            direction="earlier" if filters.earlier else "later",
            text=text,
            parsed=parsed_intent,
            preferred_practitioner_id=nominated_practitioner_id,
            confirming=True,
        )
    ):
        return True

    # 施術時間・メニュー・名指しの担当は、確認に出している内容のまま探す（元の予約の内容に戻さない・原則1・P34）
    said = await _change_said(db, user_id, reservation)
    proposed = draft.get("autopilot_change_start_time_iso")
    proposed_date = datetime.fromisoformat(proposed).date() if proposed else None
    target_date = (
        _parse_iso_date((parsed_intent or {}).get("date"))
        or proposed_date
        or reservation.start_time.astimezone(JST).date()
    )
    if target_date != proposed_date:
        said = said.for_another_day()
    if nominated_practitioner_id:
        said = replace(said, practitioner_id=nominated_practitioner_id)
    await _save_change_said(db, user_id, said)
    contents = await _change_contents(db, said)
    duration = contents["duration_minutes"] or _reservation_minutes(reservation)
    beside = _said_besides_day(
        practitioner_id=nominated_practitioner_id, window=(filters.window_start_min, filters.window_end_min)
    )
    if undecided_away_from(parsed_intent, target_date):
        await _ask_which_day_in_period(
            db, user_id=user_id, reply_token=reply_token, reservation=reservation, said=beside
        )
        return True
    if await _refuse_beyond_horizon(
        db, user_id=user_id, reply_token=reply_token, day=target_date, reservation=reservation, said=beside
    ):
        return True
    offered = (
        [{"date": target_date.isoformat(), "start": datetime.fromisoformat(proposed).strftime("%H:%M")}]
        if proposed
        else []
    )
    earliest_offered, latest_offered = _offered_slot_bounds(offered, target_date)
    if filters.earlier and earliest_offered is not None:
        filters.narrow_end(earliest_offered + duration)
    if filters.later and latest_offered is not None:
        filters.narrow_start(latest_offered)

    desired_minutes = filters.window_start_min or 0
    named_id = said.practitioner_id
    candidates = await _search_negotiated_candidates(
        db,
        target_date=target_date,
        filters=filters,
        duration_minutes=duration,
        preferred_practitioner_id=named_id or reservation.practitioner_id,
        desired_time=time(desired_minutes // 60 % 24, desired_minutes % 60),
        earliest_offered=earliest_offered,
        latest_offered=latest_offered,
        # 変更先が今日のときは、今日のうちで探す。患者さんが別の日を言うまで明日以降は案内しない（正解 D18・F13・CD53）
        same_day_only=filters.earlier or filters.later or target_date == now_jst().date(),
        exclude_reservation_id=reservation.id,
        preferred_first=True,
        only_preferred=bool(named_id),
    )
    if not candidates and target_date == now_jst().date():
        # 今日のうちに案内できる枠が無い。明日以降の日付は渡さず、条件があるときは「ご希望の条件では」、無ければ何日かを聞く
        if filters.has_condition or named_id:
            await set_user_mode(db, user_id, "autopilot_change_datetime")
            plan = ReplyPlan(
                facts=["ご希望の条件では、本日ご案内できる枠がございません。"],
                ask="ほかのお時間をご希望でしたら、お知らせください。",
                ask_about="ほかのお時間",
                keep=["本日"],
            )
            autopilot_log.note("plan", form="change_no_slot_today_narrowed", plan=plan)
            if reply_token:
                await reply_to_line(reply_token, await _polished_from_plan(plan))
        else:
            await _reply_no_change_slot_today(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                wanted=draft.get(_CHANGE_WANTED_KEY),
            )
        return True
    if not candidates:
        await set_user_mode(db, user_id, "autopilot_change_datetime")
        if reply_token:
            await reply_to_line(
                reply_token,
                await _compose_autopilot_reply(
                    "no_candidates",
                    {
                        "date": _format_date_with_weekday_jp(target_date),
                        "next_open_dates": await next_open_dates(db, target_date),
                        "patient_message": text,
                    },
                    parsed_intent,
                ),
            )
        return True

    # 先頭の1件を黙って選ばず、候補として本人に選んでもらう（別の担当へ勝手に変えない＝正解 F2）。
    await _offer_change_candidates(
        db,
        user_id=user_id,
        reply_token=reply_token,
        reservation=reservation,
        candidates=candidates,
        patient_message=text,
        searched_practitioner_id=named_id,
        duration_minutes=duration,
        menu_change=contents["menu_change"],
    )
    return True


# ── 意味でしか分からない連絡（正解 I6・CD03・A91〜A93）──
_I6_EMPATHY = "ご連絡ありがとうございます。それは大変ですね。"
_I6_PENDING_KEY = "i6_pending"
_LAST_PROMPT_KEY = "last_prompt"
# いま聞いている確認（last_prompt）を、スタンプに対してもう出し直した印。新しい返信を覚えたら消す（正解 Q34：1回だけ）
_LAST_PROMPT_RESHOWN_KEY = "last_prompt_reshown"
# last_prompt が、手続きを始める前の入口の質問（［新しく予約する］［予約を変更する］・メニューのボタン・日時の質問）のとき、
# それを聞いた時刻。入口では待ちの種類が無い（idle）ので、いま聞いている質問があることをこの印で見分ける
_ENTRY_ASKED_AT_KEY = "entry_asked_at"


def _question_being_asked(state: dict) -> list[dict]:
    """いま聞いている質問・確認・候補（ボタンごと）。聞いていなければ空。別の用件に答えたあとに出し直すもの（正解 Q27・B6）。

    手続きの途中はその場面の質問、始める前は入口の質問。入口の質問の有効な間は、途中の会話を残す決め（Q43）と同じにする。
    """
    context = state.get("context_data") or {}
    if state.get("mode") in _AUTOPILOT_SETUP_MODES | _AUTOPILOT_BOOKING_MODES:
        expired = _conversation_is_expired(state)
    else:
        asked_at = context.get(_ENTRY_ASKED_AT_KEY)
        expired = not asked_at or _conversation_is_expired({"mode": "waiting_menu", "last_activity_at": asked_at})
    saved = context.get(_LAST_PROMPT_KEY)
    if expired or not isinstance(saved, list):
        return []
    # 関係性の挨拶は、その日のうち1回（正解 B4）。最初に見せたときに済んでいるので、出し直すときは付けない
    return [
        {**message, "text": strip_greetings(message["text"])} if isinstance(message.get("text"), str) else message
        for message in saved
        if isinstance(message, dict)
    ]


def _reservation_stamp(reservation: Reservation) -> str:
    return reservation.start_time.astimezone(JST).strftime("%Y/%m/%d %H:%M")


async def _send_i6(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    plan: ReplyPlan,
    pending: dict | None,
    resend_last_prompt: bool = False,
    form: str = "attendance_unsure",
) -> None:
    """I6 の返事を送る。文面は骨格をコードが決め、言い回しだけ Gemini。聞き返した印（pending）は会話の箱の外に置く。"""
    _I6_THIS_TURN.set(True)
    autopilot_log.note("plan", form=form, plan=plan)
    await set_context_value(db, user_id, _I6_PENDING_KEY, pending)
    if not reply_token:
        return
    text = await _polished_from_plan(plan)
    messages: list[dict] = [{"type": "text", "text": text}]
    if resend_last_prompt:
        # いま聞いている質問・確認・候補を、そのまま出し直す（ボタンも同じ。会話の状態は動かしていない）
        saved = ((await get_user_state(db, user_id)).get("context_data") or {}).get(_LAST_PROMPT_KEY)
        if isinstance(saved, list) and saved:
            messages.extend(message for message in saved if isinstance(message, dict))
    await _reply_messages(reply_token, messages)


def _i6_pending_is_today(pending: dict) -> bool:
    try:
        asked = datetime.fromisoformat(str(pending.get("asked_at")))
    except (TypeError, ValueError):
        return True
    if asked.tzinfo is None:
        asked = asked.replace(tzinfo=JST)
    return asked.astimezone(JST).date() >= now_jst().date() or asked > now_jst()


async def _handle_attendance_followup(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    context: dict,
    mode: str | None,
) -> bool:
    """I6 の聞き返しへの返事（A93・変更したい・取消したい）。返事を受けたら聞き返しの印は消す。"""
    pending = context.get(_I6_PENDING_KEY)
    parsed = parsed_intent or {}
    if isinstance(pending, dict) and not _i6_pending_is_today(pending):
        # 前の日の聞き返しは、もう待っていない（Q43 と同じ「その日のうちだけ」）
        await set_context_value(db, user_id, _I6_PENDING_KEY, None)
        pending = None
    if not isinstance(pending, dict):
        # 聞き返しをしていない場面の「予定どおり行ける」は、ただの相づち（A43 と同じ：返信しない・予約表は動かさない）
        return bool(
            parsed.get("attendance") == "ok"
            and mode in {None, "idle"}
            and not _has_change_intent(text)
            and not _CANCEL_WORDS.search(text or "")
            and not (_mentions_explicit_date(text) or _mentions_clock_time(text))
        )
    await set_context_value(db, user_id, _I6_PENDING_KEY, None)
    if _CANCEL_WORDS.search(text or "") or parsed.get("intent") == "cancel":
        return False  # 取消は、いつもの取消の確認へ（予約をいきなり消さない）
    if parsed.get("attendance") in {"unsure", "unsure_absent"}:
        return False  # もう一度同じ聞き返し（下の入口が受ける）
    wants_change = parsed.get("intent") == "change" or (
        parsed.get("polarity") == "affirmative" and parsed.get("attendance") != "ok"
    )
    declined = parsed.get("attendance") == "ok" or (
        parsed.get("polarity") == "negative" and parsed.get("intent") not in {"change", "new"}
    )
    upcoming = await _find_upcoming_reservations(db, patient.id)
    if declined:
        # 予定どおり行ける。承知した旨と、今あるご予約が残っていること（予約表は動かさない）
        facts = ["承知いたしました。"]
        if upcoming:
            facts.append(f"ご予約は {_listed_stamps(upcoming)} のままです。")
        in_progress = mode in _AUTOPILOT_BOOKING_MODES
        await _send_i6(
            db,
            user_id=user_id,
            reply_token=reply_token,
            plan=ReplyPlan(facts=facts, keep=[_reservation_stamp(r) for r in upcoming[:_MAX_LISTED_RESERVATIONS]]),
            pending=None,
            resend_last_prompt=in_progress,
            form="attendance_ok",
        )
        return True
    if wants_change and pending.get("kind") == "change" and upcoming:
        await clear_user_draft(db, user_id)
        await set_user_mode(db, user_id, "idle")
        if _mentions_explicit_date(text) or _mentions_clock_time(text):
            return False  # 日時まで言っている。いつもの変更の処理が受ける
        await _start_change_from_entry(db, user_id=user_id, reply_token=reply_token, reservations=upcoming)
        return True
    if wants_change and pending.get("kind") == "draft":
        if _mentions_explicit_date(text) or _mentions_clock_time(text):
            return False  # 「やっぱり明日にして」。言われた日時で、作っている予約の言い直しとして探す（Q41）
        await set_user_mode(db, user_id, "waiting_datetime", context.get("request_id"))
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(_change_datetime_question_plan()))
        return True
    return False


async def _handle_attendance_unsure(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    draft: dict,
    mode: str | None,
) -> bool:
    """遅れる・行けない・変えたい、のどれとも言い切れない連絡（正解 I6・CD03）。意味は AI が読み、返事の事実はコードが決める。

    予約表は動かさない・下書きは作らない・分からない返事の回数に数えない。
    """
    parsed = parsed_intent or {}
    attendance = parsed.get("attendance")
    if attendance not in {"unsure", "unsure_absent"} or _BUTTON_ANSWER.get():
        return False
    # 言い切っている文は、いつもの処理へ（取消・遅刻の連絡・日時を言った変更）
    if (
        _CANCEL_WORDS.search(text or "")
        or _is_late_notice(text)
        or _tells_expected_arrival(text)
        or _has_change_intent(text)
        # 「行けなくなりました」だけの文は言い切り。AI が迷いと読んでも、取消の確認へ進む（正解 Q03・Q07）
        or _gives_up_the_visit(text)
        # 「やっぱりやめます」だけの文も言い切り。確認の途中なら、その確認への返事として読む（正解 Q06・Q07）
        or _says_only_stop_procedure(text)
        # 取消の確認への「行けそうにないです」は、その確認への はい（CD72・A38）。変更の希望を聞き返さない
        or (mode == "autopilot_cancel_confirm" and _read_cancel_confirmation_answer(text, parsed) == confirmation.YES)
    ):
        return False
    absent = attendance == "unsure_absent"
    upcoming = await _find_upcoming_reservations(db, patient.id)
    if upcoming and mode in {None, "idle"} and _tells_late_with_the_day(text):
        return False

    changing = [r for r in upcoming if r.id == draft.get("autopilot_change_reservation_id")]
    if mode in _CHANGE_MODES and any(is_hotpepper_booking(r) for r in changing):
        await _guide_hotpepper_booking(
            db, user_id=user_id, reply_token=reply_token, reservations=changing, lead=(_I6_EMPATHY,)
        )
        return True
    if mode in _CHANGE_MODES:
        # (2) 変更の途中：「変更を希望するか」は聞かない。今の変更で時間をずらせることを伝え、今の質問を出し直す
        facts = [_I6_EMPATHY, "今の変更で、ご予約のお時間をずらすことができます。"]
        if absent:
            facts.append("取消をご希望でしたら、お知らせください。")
        await _send_i6(
            db, user_id=user_id, reply_token=reply_token, plan=ReplyPlan(facts=facts),
            pending=None, resend_last_prompt=True,
        )
        return True

    if upcoming:
        if _only_hotpepper_bookings(upcoming):
            # ホットペッパーの予約だけの人には、このチャットでの変更・取消を聞き返さず、道を案内する（正解 CD63・F14）
            await _send_i6(
                db,
                user_id=user_id,
                reply_token=reply_token,
                plan=hotpepper_guidance_plan(upcoming, lead=[_I6_EMPATHY]),
                pending=None,
                resend_last_prompt=mode in _AUTOPILOT_BOOKING_MODES,
            )
            return True
        # (1) 予約がある人：共感のあと、すでにあるご予約の変更を希望するかを聞き返す
        stamps = [_reservation_stamp(r) for r in upcoming[:_MAX_LISTED_RESERVATIONS]]
        if len(upcoming) == 1:
            ask = f"{stamps[0]}からのご予約の変更をご希望ですか？"
        else:
            ask = f"ご予約（{_listed_stamps(upcoming)}）の変更をご希望ですか？"
        facts = [_I6_EMPATHY]
        if absent:
            facts.append("お取消をご希望の場合も、このチャットで承れます。")
        await _send_i6(
            db,
            user_id=user_id,
            reply_token=reply_token,
            plan=ReplyPlan(facts=facts, ask=ask, ask_about="ご予約の変更", keep=stamps),
            pending={"kind": "change", "asked_at": now_jst().isoformat()},
        )
        return True

    if draft.get("date") and draft.get("time") and mode in _NEW_BOOKING_MODES:
        # (3) 予約が無く、日時の入った下書きがある：今取ろうとしている予約の時間を変えるかを聞く（電話にしない）
        await _send_i6(
            db,
            user_id=user_id,
            reply_token=reply_token,
            plan=ReplyPlan(
                facts=[_I6_EMPATHY],
                ask="今お取りしようとしているご予約のお時間を変更しますか？",
                ask_about="ご予約のお時間の変更",
                keep=["お取りしようとしているご予約"],
            ),
            pending={"kind": "draft", "asked_at": now_jst().isoformat()},
        )
        return True

    # (4) 予約が無く、日時の入った下書きも無い：共感の一言と医院への電話の案内だけ
    await _send_i6(
        db,
        user_id=user_id,
        reply_token=reply_token,
        plan=ReplyPlan(facts=[_I6_EMPATHY, _PHONE_GUIDANCE], keep=clinic_faq.CALL_THE_CLINIC_KEEP[:]),
        pending=None,
        form="attendance_phone",
    )
    return True


async def _remember_last_prompt(db: AsyncSession, user_id: str, sent: list[list[dict]]) -> None:
    """この1通で患者へ送った最後の返信を、会話の箱の外に覚える（I6 の聞き返しや、文字でない受信のあと、今の質問を出し直すため）。
    手続きの途中でなくなったら捨てる。ただし入口の質問（ボタンの付いた質問か、初回の人への日時の質問）は残す
    （待ちの種類は無くても、患者さんには質問をしている。正解 Q27・B6 の P06〜P08）。ここが失敗しても会話は止めない。

    届かなかった返信も覚える。下書きは先へ進んでいるので、前の確認を残すと、次に出し直す確認と「はい」で取る予約が食い違う。"""
    if _I6_THIS_TURN.get():
        return
    attempted = _LAST_ATTEMPTED_REPLY.get()
    if attempted:
        sent = [attempted]
    try:
        in_progress = await get_user_mode(db, user_id) in _AUTOPILOT_SETUP_MODES | _AUTOPILOT_BOOKING_MODES
        asked = [_without_price_guidance(message) for message in sent[-1][-1:]] if sent else []
        at_entry = bool(
            not in_progress
            and asked
            and (_ASKED_DATE_AT_ENTRY.get() or (asked[0].get("quickReply") or {}).get("items"))
        )
        if (in_progress and sent) or at_entry:
            await set_context_value(db, user_id, _LAST_PROMPT_KEY, asked)
            await set_context_value(db, user_id, STAFF_NOTICE_KEY, None)  # 知らせのあとに、会話の側で聞き直した
            await set_context_value(db, user_id, _LAST_PROMPT_RESHOWN_KEY, None)
        elif not in_progress:
            await set_context_value(db, user_id, _LAST_PROMPT_KEY, None)
            await set_context_value(db, user_id, _LAST_PROMPT_RESHOWN_KEY, None)
        await set_context_value(db, user_id, _ENTRY_ASKED_AT_KEY, now_jst().isoformat() if at_entry else None)
    except Exception:  # noqa: BLE001
        logger.warning("last prompt could not be remembered", exc_info=True)


# ── 新しい予約を作っている途中の「変更」の言葉（Q41）──
_BARE_CHANGE = re.compile(r"^(?:予約|ご予約)?(?:の|を)?(?:変更|変えたい|変えたいです|変えて)(?:したい|したいです|お願い|お願いします|をお願いします|ください|して|してください|します)?$")
_ENTRY_KEEP_DRAFT_KEY = "entry_keep_draft"


def _is_bare_change_request(text: str) -> bool:
    """何を変えるか言わない「変更したい」だけの文（正解 F11・Q41）。"""
    body = re.sub(r"[\s。、！!?？]+", "", unicodedata.normalize("NFKC", text or ""))
    return bool(_BARE_CHANGE.match(body))


def _slot_being_made(draft: dict | None, mode: str | None) -> tuple[date | None, str]:
    """いま作っている新しい予約の日付と開始時刻（"HH:MM"）。決まっていない側は None・空文字。"""
    draft = draft or {}
    picked = draft.get("autopilot_picked_slot") if mode == "autopilot_slot_confirm" else None
    source = picked if isinstance(picked, dict) and picked.get("start") else draft
    return _parse_iso_date(source.get("date")), str(source.get("start") or source.get("time") or "")[:5]


def _reservations_at_original_time(
    parsed: dict | None, reservations: list, draft: dict | None = None, mode: str | None = None
) -> list:
    """変更元の日時の読み取り（「15時の予約を16時に」の15時）が合う、すでにある予約。

    日付を言っていない時刻が、いま作っている新しい予約（draft）の時刻と同じなら、その日のこととして読む。ほかの日の
    同じ時刻の予約を、話していないのに動かさない（Q41：新しい予約の言い直し）。
    """
    current_date = _parse_iso_date((parsed or {}).get("current_date"))
    current_time = str((parsed or {}).get("current_time") or "")[:5]
    if not current_date and not current_time:
        return []
    if not current_date:
        making_date, making_time = _slot_being_made(draft, mode)
        if making_time == current_time:
            current_date = making_date
    starts = [(r, r.start_time.astimezone(JST)) for r in reservations]
    return [
        r
        for r, start in starts
        if (not current_date or start.date() == current_date)
        and (not current_time or start.strftime("%H:%M") == current_time)
    ]


def _reservations_named_by_the_patient(
    text: str, parsed: dict | None, reservations: list, draft: dict | None, mode: str | None
) -> list:
    """新しい予約の途中で、変更元の日時の読み取りが合い、本人もその予約を指している分（Q41・Q20）。

    「16時に変更してください」に、AI がすでにある予約の日時を変更元として補うことがある。言っていない日時は採らない（正解 E4）。
    日本語の文字が無い文は、言葉の手がかりを読めないので、読み取りのまま採る。
    """
    named = _reservations_at_original_time(parsed, reservations, draft, mode)
    body = unicodedata.normalize("NFKC", text or "")
    if not named or not _JAPANESE_CHAR.search(body) or _points_at_a_reservation(body):
        return named
    said = _said_cancel_scope(text, reservations)
    return [r for r in named if r.id in said.cancel | said.keep | said.unclear]


def _reservations_to_change_named_in(
    text: str, parsed: dict | None, reservations: list, draft: dict | None, mode: str | None
) -> list:
    """新しい予約の途中で、変更したいとはっきり指された、すでにある予約（Q20・Q41）。指していなければ空。
    「今の予約」のように指す言葉だけなら、どれかは言っていないので全部（2件以上は、呼ぶ側が一覧から選ばせる）。"""
    named = _reservations_named_by_the_patient(text, parsed, reservations, draft, mode)
    if named:
        return named
    points = _POINTS_AT_EXISTING_RESERVATION.search(unicodedata.normalize("NFKC", text or ""))
    return list(reservations) if points else []


def _names_existing_reservation(
    text: str, parsed: dict | None, reservations: list, draft: dict | None, mode: str | None
) -> bool:
    """文が、すでにある予約を元の日時で指しているか（「8/20の10時の予約を…」）。新しい日時の言い直しは指していない。

    日付を言っていないときの時刻は、次の予約を指しているとは読まない（たまたま同じ時刻なだけ・Q41）：
    - いま作っている新しい予約の時刻（「15時を16時に」の15時）→ ほかの日の15時の予約
    - 動かす先の時刻（「16時に変更して」の16時）→ 16時の予約。「16時の予約を」と言われたら指している
    """
    if _reservations_named_by_the_patient(text, parsed, reservations, draft, mode):
        return True
    if not _mentions_explicit_date(text):
        making_date, making_time = _slot_being_made(draft, mode)
        says_reservation = re.search(r"の(?:ご)?予約", text or "")
        moving_to = "" if says_reservation else str((parsed or {}).get("time") or "")[:5]

        def only_the_same_time(reservation) -> bool:
            start = reservation.start_time.astimezone(JST)
            begins = start.strftime("%H:%M")
            return begins == moving_to or (begins == making_time and making_date not in {None, start.date()})

        reservations = [r for r in reservations if not only_the_same_time(r)]
    return any(_matches_reservation_datetime(text, reservation) for reservation in reservations)


# 変えたいのは日時だと分かる言い方（「施術時間を変えたい」「時間を短くしたい」は施術時間のこと）
_CHANGES_WHEN = re.compile(
    r"(?:別|他|ほか|違う)の(?:日|時間|曜日)|違う日|日にち|日程|日時|時刻|曜日|" + _MOVES_START.pattern
    + r"|(?<!施術)時間[をは]?(?:変|ずら|早|遅)"
)


async def _reply_bare_change_during_booking(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    upcoming: list,
    text: str = "",
) -> None:
    """新しい予約の途中の「変更したい」だけ。予約がある人には［新しく予約する］［予約を変更する］で聞き、
    予約が1件も無い人には何を変えたいかを聞く（電話にしない）。どちらも予約と下書きは動かさない（正解 F11・Q41）。
    「別の日にします」「時間を早めたい」のように、日時を変えたいと分かっていれば、日時だけを聞く（正解 Q12）。"""
    _I6_THIS_TURN.set(True)  # 今の質問（last_prompt）を、この聞き返しで上書きしない
    if upcoming:
        await set_context_value(db, user_id, _ENTRY_KEEP_DRAFT_KEY, True)
        plan = ReplyPlan(
            facts=["ご予約の途中です。"],
            ask="新しくご予約を取りますか？それとも、すでにあるご予約を変更しますか？",
            ask_about="新しい予約か、予約の変更か",
            keep=["新しく", "変更"],
        )
        autopilot_log.note("plan", form="bare_change_entry", plan=plan)
        if reply_token:
            await reply_text_with_quick_reply(
                reply_token,
                await _polished_from_plan(plan),
                _postback_items((f"action=entry&choice={choice}", label) for choice, label in _ENTRY_CHOICES),
            )
        return
    if _CHANGES_WHEN.search(_joined_text(text)):
        plan = ReplyPlan(ask="ご希望の日時をお知らせください。", ask_about="ご希望の日時", keep=["日時"])
        autopilot_log.note("plan", form="bare_change_when", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return
    plan = ReplyPlan(
        ask="どの点を変更しますか？ご希望の日時・施術時間・担当などをお知らせください。",
        ask_about="変更したい内容",
        keep=["変更"],
    )
    autopilot_log.note("plan", form="bare_change_what", plan=plan)
    if reply_token:
        await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _ask_new_booking_practitioner(db: AsyncSession, *, reply_token: str | None) -> None:
    """新しい予約の途中の「担当を変えたい」（名前なし）。選べる施術者の名前をボタンで出す（正解 CD10）。下書きは動かさない。

    押すと名前の文が届き、文字で「◯◯先生で」と言われたときと同じ道を通る。
    """
    _I6_THIS_TURN.set(True)  # 今の質問（last_prompt）を、この聞き返しで上書きしない
    names = (
        await db.execute(
            select(Practitioner.name)
            .where(Practitioner.bookable())
            .order_by(Practitioner.display_order, Practitioner.id)
        )
    ).scalars().all()
    plan = ReplyPlan(ask="ご希望の担当者をお選びください。", ask_about="担当者", keep=["担当者"])
    autopilot_log.note("plan", form="new_booking_practitioner", plan=plan)
    if reply_token:
        await reply_text_with_quick_reply(
            reply_token,
            await _polished_from_plan(plan),
            [
                {"type": "action", "action": {"type": "message", "label": name[:20], "text": f"{name}先生でお願いします"}}
                for name in names[:_MAX_CHOICE_BUTTONS]
            ],
        )


def _event_received_epoch(event: dict, fallback: float) -> float:
    """LINE が付けた、その文を受け取った時刻（エポック秒）。無ければ fallback（処理に入った時刻）。

    読み取り（Gemini）の待ち時間や、受け箱の順番待ちに左右されないように、
    10秒のまとめ・返事の前後の判定は、この時刻で数える。
    """
    try:
        value = float(event.get("timestamp")) / 1000.0
    except (TypeError, ValueError):
        return fallback
    return min(value, fallback) if value > 0 else fallback


async def _receive_reply_to_reminder(
    db: AsyncSession, *, user_id: str, reply_token: str | None, patient: Patient, text: str, state: dict
) -> tuple[str | None, dict]:
    """前の日のリマインドへの返事（正解 N3・N4）。ここで済めば None、まだ用件があればその文を、会話の状態と一緒に返す。

    「はい」「明日10時に伺います」のような用件の無い返事には、返信しない。ただし、こちらが何かをたずねている途中なら、
    その質問への「はい」かもしれないので、いつもどおり読む。
    """
    today = now_jst().date()
    day = reminded_day(state.get("context_data"), today)
    opted_out = read_opt_out(text, just_reminded=day is not None)
    if day is None and opted_out is None:
        return text, state
    asking = state.get("mode") in _AUTOPILOT_BOOKING_MODES
    if asking and day and _conversation_is_expired(state):
        # 前の日までの途中の会話ではなく、リマインドへの返事として読む（「改めてご希望の日時を」と返さない）
        await reset_user_conversation(db, user_id, reason="after_reminder")
        state = await get_user_state(db, user_id)
        asking = False
    booked = await _find_upcoming_reservations(db, patient.id)
    if opted_out is None:
        if asking:
            return text, state
        slots = (await _slots_by_day(db, booked)).get(day, [])
        return None if only_acknowledges(text, today, slots) else text, state

    if patient.line_reminder_enabled:
        # 外すのはスタッフ（患者さんの画面のチェック1つ）
        await create_notification(db, "line_manual_mode", f"LINEの前日リマインドを止めてほしいとのこと: {patient.name}様")
        told = "かしこまりました。前日のお知らせをお送りしないよう、スタッフに申し伝えます。"
    else:
        told = "前日のお知らせは、すでにお送りしない設定になっております。"
    if opted_out:
        _REPLY_ACK.set(told)
        return opted_out, state
    if booked:
        told += "\nご予約は、そのまま承っております。"
    if asking:
        await _tell_and_reshow_question(db, user_id=user_id, reply_token=reply_token, lead=told)
    elif reply_token:
        await reply_to_line(reply_token, told)
    return None, state


# 「質問してもいいですか？」とだけ言われたとき（Claude Code が決めたこと）。中身は次の1通で受ける
_GO_AHEAD_AND_ASK = "はい、どうぞ。ご質問の内容を、このままお送りください。"


async def _slots_by_day(db: AsyncSession, reservations: list[Reservation]) -> dict[date, list[tuple[datetime, str]]]:
    """予約の日ごとの、開始と担当の名前。"""
    slots: dict[date, list[tuple[datetime, str]]] = {}
    for reservation in reservations:
        start = reservation.start_time.astimezone(JST)
        name = await _practitioner_name_of(db, reservation.practitioner_id) or ""
        slots.setdefault(start.date(), []).append((start, name))
    return slots


async def _says_will_come_as_booked(db: AsyncSession, text: str, booked: list[Reservation]) -> bool:
    today = now_jst().date()
    return any(only_says_will_come(text, today, slots) for slots in (await _slots_by_day(db, booked)).values())


async def _needs_no_reply(db: AsyncSession, *, user_id: str, patient: Patient, text: str, state: dict) -> bool:
    """手続きの外の「了解」「う〜ん…」「ありがとうございます」か（原則4・A03・A37・A43・A88）。AI の読み取りより先に決める。

    AI が「新しい予約」と読むと、いつもの内容の確認が始まっていた。確認や質問を出している場面には使わない
    （確認への「はい」を相づちと読んで、取り消しが実行されなかったことがある）。
    手続きの外でも、こちらの質問への答えになる言葉（「はい」「お願いします」）は、質問を出しているあいだは読む。
    """
    context = state.get("context_data") or {}
    if state.get("mode") not in {None, "idle"} or context.get(_I6_PENDING_KEY):
        return False
    asked = _question_being_asked(state) or context.get(_OPENINGS_ANSWERED_KEY) or _asked_business_recently(context)
    if not only_chimes_in(text, booked=False):
        if not speaks_of_coming(text):
            return False
        booked = await _find_upcoming_reservations(db, patient.id)
        if not booked:
            return False
        # 「明日お伺いします」は、予約のとおりなら連絡だけ。日時をたずねているあいだは、その答えかもしれないので読む
        if not only_chimes_in(text, booked=True) and (asked or not await _says_will_come_as_booked(db, text, booked)):
            return False
    if asked and confirmation.agrees_only(text, confirmation.BOOKING):
        return False
    autopilot_log.note("no_reply", reason="only_chimes_in")
    _I6_THIS_TURN.set(True)  # 黙った1通で、出している質問（last_prompt）を忘れない
    await set_context_value(db, user_id, STAFF_NOTICE_KEY, None)
    if context.get("recent_completed_booking"):
        await clear_recent_completed_booking(db, user_id)
    return True


async def _handle_text_message(event: dict, db: AsyncSession):
    received_epoch = _time_module.time()
    text = event.get("message", {}).get("text", "")
    source = event.get("source", {})
    user_id = source.get("userId", "")
    reply_token = event.get("replyToken")

    if not user_id:
        return

    # 返事をするのは、自動予約の人・本人確認の途中の人と、合言葉なしの始まりの1通（ここから本人確認を始める・正解 A14・A15）。
    # それ以外の1通（遅れる連絡・聞いたばかりの人のお礼など）には何もしない（返信・AI・プロフィールの取得・会話の状態・記録・通知なし）。
    # スタッフが公式アカウントの画面から手で返す。シャドーモードはここで閉じた（オーナー 2026-10-17）。
    # 全体のスイッチを切ったときも同じで、古い自動返信には落ちない。
    if not _autopilot_is_globally_enabled():
        return
    line_patient = await _find_line_patient(db, user_id)
    is_autopilot_patient = bool(line_patient and line_patient.line_autopilot_enabled)
    entry = None if is_autopilot_patient else await _setup_entry(db, user_id, text)
    if not is_autopilot_patient and entry is None:
        return
    _ANSWERING_THIS_EVENT.set(True)
    opening = entry if entry in _SETUP_OPENINGS else None
    if opening:
        await _start_identity_check(db, user_id, opening)

    user_state = await get_user_state(db, user_id)
    if "context_data" in user_state:
        _AUTOPILOT_DB_CONTEXT.set(db)
        _AUTOPILOT_USER_CONTEXT.set(user_id)
    else:
        _AUTOPILOT_DB_CONTEXT.set(None)
        _AUTOPILOT_USER_CONTEXT.set(None)
    if is_autopilot_patient and not _BUTTON_ANSWER.get() and not _ENTRY_ANSWER.get():
        text, user_state = await _receive_reply_to_reminder(
            db, user_id=user_id, reply_token=reply_token, patient=line_patient, text=text, state=user_state
        )
        if text is None:
            return
    display_name = await _get_line_display_name(user_id)
    if _conversation_is_expired(user_state):
        expired_mode = user_state.get("mode")
        clear_debounce(user_id)
        if expired_mode in _AUTOPILOT_SETUP_MODES:
            await reset_user_conversation(
                db,
                user_id,
                mode="autopilot_setup_name_phone",
                reason="identity_timeout",
            )
            await _reply_setup_start(
                reply_token,
                "一定時間が経過したため、本人確認の入力をリセットしました。最初からやり直します。",
            )
            return

        if is_autopilot_patient and _is_booking_or_change_menu_trigger(text):
            # リッチメニューを押した＝最初から始めたい。「改めてご希望の日時を」の知らせとメニューのボタンが
            # 食い違っていた（10/8 8:49 の実機）。会話を戻して、下のリッチメニューの扱いへ進む
            await reset_user_conversation(db, user_id, reason="booking_timeout")
            user_state = await get_user_state(db, user_id)
        elif is_autopilot_patient:
            await reset_user_conversation(db, user_id, reason="booking_timeout")
            if reply_token:
                quick_items = await _build_menu_quick_reply_items(db, line_user_id=user_id, patient=line_patient)
                await reply_text_with_quick_reply(
                    reply_token,
                    await _compose_autopilot_reply(
                        "conversation_expired",
                        {"patient_message": text},
                    ),
                    quick_items,
                )
            return

    if await _handle_autopilot_setup_message(
        db,
        user_id=user_id,
        text=text,
        reply_token=reply_token,
        display_name=display_name,
        state=user_state,
        opening=opening,
    ):
        return
    line_patient = await _find_line_patient(db, user_id)
    is_autopilot_patient = bool(line_patient and line_patient.line_autopilot_enabled)
    if not is_autopilot_patient:
        return
    # ここから下は自動予約の人だけ

    # 人数・同伴と、ご本人以外の予約の話か（正解 Q10・A85）。いま届いた文だけで見る。ボタンの答えは読まない
    party = None if _BUTTON_ANSWER.get() else party_request.read_party_request(text)
    _load_one_person_note(user_state.get("draft"))

    # キャンセルの依頼は「会話をやめる」の判定に回さない。変更の途中の「キャンセルだけよろしく」が
    # 会話の中止として扱われると、予約は消えずに会話だけ終わる（正解 G1）。
    # ボタンの答えも回さない。答えの意味はボタンが決めている（正解 H3・B2：AIに会話の進め方を決めさせない）。
    if (
        (user_state or {}).get("mode") in _AUTOPILOT_BOOKING_MODES
        and not _CANCEL_WORDS.search(text or "")
        and not _BUTTON_ANSWER.get()
        and not _ENTRY_ANSWER.get()
        # 受け方が決まっている文（今日の断り・別の日・ずらす文）は、会話をやめる読み取りに聞かない（D19・CD51・F9）
        and not _settled_by_code_before_control(text, user_state.get("draft") or {}, (user_state or {}).get("mode"))
        # 人数・別の人の話で、会話をやめる・やり直すと読ませない（正解 A50・A85）
        and not party
    ):
        # 「やっぱりやめます」「また連絡します」だけの文は、AI に聞かずに決める（正解 Q06・Q08）
        control = (
            {"action": "abandon_booking", "confidence": "high"}
            if _says_only_stop_procedure(text)
            else await classify_conversation_control(text, "booking")
        )
        action = control.get("action") if control.get("confidence") != "low" else None
        # 取消の確認の最中は、会話ごとはやめない。いいえ と読める文は確認の処理が受け、読めない文（「また今度で」）には
        # 同じ確認を出し直す（正解 Q06・CD15）
        if action == "abandon_booking" and user_state.get("mode") != "autopilot_cancel_confirm":
            await _stop_procedure(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                mode=user_state.get("mode"),
                reason="booking_abandoned",
            )
            return
        if action == "restart_booking":
            _ONE_PERSON_NOTICE.set(None)
            clear_debounce(user_id)
            await reset_user_conversation(db, user_id, reason="booking_restart")
            if reply_token:
                quick_items = await _build_menu_quick_reply_items(db, line_user_id=user_id, patient=line_patient)
                await reply_text_with_quick_reply(
                    reply_token,
                    await _compose_autopilot_reply(
                        "conversation_restarted",
                        {"patient_message": text},
                    ),
                    quick_items,
                )
            return

    # LINE の再送 webhook は予約会話を二重に進めてしまうため、対象患者だけで捨てる。
    if not _DEFERRED_REPLY_USER.get() and not _ENTRY_ANSWER.get() and is_duplicate_message(
        user_id, text, event_id=_LINE_WEBHOOK_EVENT_ID.get(), scope=_button_answer_scope()
    ):
        logger.info("Autopilot: duplicate message skipped (user=%s)", user_id[:12])
        return
    if not _is_booking_or_change_menu_trigger(text):
        # ★はい/いいえ を待っている間は、直前のメッセージと繋げない。
        # 繋げると本文が「やっぱりキャンセルしたい\nはい」になり、
        # ボタンの答え（本文がちょうど「はい」）として読めなくなる。
        # 2026-09-16 実機: キャンセルの「はい」が3回効かず、10秒の合成が切れた
        # 4回目でようやく実行された。
        if (user_state or {}).get("mode") in {*_CONFIRM_FORM_MODES.values(), _ENTRY_CHOICE_MODE} or _ENTRY_ANSWER.get():
            clear_debounce(user_id)
        else:
            text = merge_debounced_message(user_id, text, _event_received_epoch(event, received_epoch))

    # リッチメニューの「予約/変更」は具体的な変更依頼ではない。
    # 過去にmanualへ退避した対象者も、ここから予約会話を再開できる。
    if _is_booking_or_change_menu_trigger(text):
        trigger = (text or "").strip().replace("／", "/")
        upcoming = await _find_upcoming_reservations(db, line_patient.id) if trigger != "予約" else []
        if trigger == "変更" and not upcoming:
            # 予約が1件も無い人の「変更」（正解 Q09）。新しい予約の途中なら言い直し、そうでなければ見つからないことと電話。
            # リッチメニューの『予約/変更』は、今までどおり新しい予約を続ける
            if user_state.get("mode") in _NEW_BOOKING_MODES:
                await _reply_bare_change_during_booking(
                    db, user_id=user_id, reply_token=reply_token, patient=line_patient, upcoming=[]
                )
            else:
                await _reply_no_reservation_found(
                    db, user_id=user_id, reply_token=reply_token, notification=f"LINE変更要確認: {line_patient.name}様"
                )
            return
        await clear_user_draft(db, user_id)
        await set_user_mode(db, user_id, "idle")
        _ONE_PERSON_NOTICE.set(None)  # リッチメニューは会話の始まり。前に言われた人数は持ち越さない
        if trigger == "変更" and upcoming:
            # 「変更」は予約の変更（正解 F3・10/8 8:50 の実機：新しい予約のメニューを聞いた）
            await _start_change_from_entry(db, user_id=user_id, reply_token=reply_token, reservations=upcoming)
            return
        if trigger == "予約/変更" and upcoming:
            # 予約がある人には、新しい予約か今の予約の変更かを聞く（正解 F11・オーナー 2026-10-13）
            plan = ReplyPlan(
                ask="新しくご予約されますか、それとも今のご予約を変更されますか？",
                ask_about="ご予約",
                keep=["新しく", "変更"],
            )
            autopilot_log.note("plan", form="entry", plan=plan)
            await _mark_entry_opened(db, user_id)
            if reply_token:
                await reply_text_with_quick_reply(
                    reply_token,
                    await _polished_from_plan(plan),
                    _postback_items((f"action=entry&choice={choice}", label) for choice, label in _ENTRY_CHOICES),
                )
            return
        if upcoming or trigger == "予約":  # 「予約」だけの文では、上で今ある予約を読んでいない
            await _mark_entry_opened(db, user_id)
        await _ask_new_booking_menu(db, user_id=user_id, reply_token=reply_token, patient=line_patient, text=text)
        return

    # 管理者が「自分で返信」を選択したユーザーは自動返信停止。
    # それ以外で残っている manual（以前の料金の案内など）は、会話を止める合図にしない（正解 A10・I3）。最初からいつもどおり受ける
    if await get_user_mode(db, user_id) == "manual":
        if _looks_like_autopilot_booking_message(text) or not _stopped_by_staff(user_state.get("context_data")):
            clear_debounce(user_id)
            text = event.get("message", {}).get("text", "")
            await clear_user_draft(db, user_id)
            await set_user_mode(db, user_id, "idle")
            user_state = {**user_state, "mode": "idle", "draft": {}, "request_id": None}
        else:
            await create_notification(db, "line_manual_mode", f"手動対応中の患者から新着メッセージ: {line_patient.name}様")
            # スタッフからの返事を約束せず、医院への電話を案内する（正解 A10・I2・I3）
            if reply_token:
                await reply_to_line(reply_token, await _polished_from_plan(_phone_guidance_plan()))
            return

    prev_draft = user_state.get("draft") or {}
    current_mode = user_state.get("mode")
    # 取消の確認への「いいえ」は、どの予約にも触れずに終わるので、そのまま受ける
    declines_cancel = (
        current_mode == "autopilot_cancel_confirm" and confirmation.read_answer(text) == confirmation.NO
    )
    if not declines_cancel and await _stop_if_handed_over(
        db, user_id=user_id, reply_token=reply_token, patient_id=line_patient.id, mode=current_mode, draft=prev_draft
    ):
        return
    # 何も進んでいない場面の「また連絡します」「やっぱりやめます」（正解 Q08）。AI が取消と読んでも、予約には触れずに終える。
    # 直前の文とまとめられていることがあるので、いま届いた文だけで見る
    if (
        current_mode in {None, "idle"}
        and not _BUTTON_ANSWER.get()
        and _says_only_stop_procedure((event.get("message") or {}).get("text") or text)
    ):
        await _stop_procedure(
            db, user_id=user_id, reply_token=reply_token, patient=line_patient, mode=current_mode, reason="nothing_in_progress"
        )
        return
    said_now = (event.get("message") or {}).get("text") or text
    if not _BUTTON_ANSWER.get() and not _ENTRY_ANSWER.get():
        if await _needs_no_reply(db, user_id=user_id, patient=line_patient, text=said_now, state=user_state):
            return
        if only_leads_to_a_question(said_now):
            await _answer_and_reshow_question(
                db, user_id=user_id, reply_token=reply_token, answer=_GO_AHEAD_AND_ASK, mode=current_mode
            )
            return
    if party == party_request.OTHER_PERSON:
        # ご本人以外の予約は、作らない・消さない・変えない。電話を案内し、今の手続きはそのまま続ける（正解 A85・IN43）
        own = party_request.own_request_beside_other_person(said_now)
        if (
            await _setup_wish_kinds(db, own) - {setup_wish.PARTY}
            or _is_about_reservation(own)
            or classify_question(own) is not None
            or setup_wish.asks_something(own)
        ):
            # 「明日の15時に予約したいです。母の予約もお願いします」。ご本人の用件は、案内を頭に付けて進める
            _REPLY_ACK.set(party_request.OTHER_PERSON_NOTE)
            text = said_now = own
            party = party_request.read_party_request(own)
        else:
            clear_debounce(user_id)  # 別の人の話を、次の文とつなげて読まない
            if current_mode in _AUTOPILOT_BOOKING_MODES:
                await _tell_and_reshow_question(
                    db, user_id=user_id, reply_token=reply_token, lead=party_request.OTHER_PERSON_NOTE
                )
            elif reply_token:
                await reply_to_line(reply_token, party_request.OTHER_PERSON_NOTE)
            return
    only_party = False
    if party == party_request.PARTY:
        _ONE_PERSON_NOTICE.set("said")
        only_party = await _says_only_party(db, said_now)
        if only_party and await _receive_party_request(
            db, user_id=user_id, reply_token=reply_token, patient=line_patient, text=text, state=user_state
        ):
            return
    # 「空いたら教えて」「キャンセルが出たら連絡ください」「キャンセル待ちできますか」（正解 CD59）。AI に読ませる前に受け、
    # 空き待ちの言い方を除いた残りの文だけを読み取りへ渡す（「キャンセル」の語が、今ある予約の取消に化けない）
    beside_opening_notice = None if _BUTTON_ANSWER.get() else read_opening_notice_request(text)
    if beside_opening_notice is not None:
        if not beside_opening_notice:
            await _reply_opening_notice_not_accepted(db, user_id=user_id, reply_token=reply_token, mode=current_mode)
            return
        text = beside_opening_notice
    # 押されたメニューのボタン（保険診療／自費診療／相談したい・正解 C9）
    button_menu_kind = (_BUTTON_ANSWER.get() or {}).get("menu_kind")
    latest_reservation = await _get_latest_reservation_for_line_user(db, user_id)
    merged: dict | None = None
    parsed_intent: dict | None = None
    # 院の確定情報を1回だけ組み立て、解析にも文面生成にも同じものを渡す
    clinic_facts = await build_clinic_context(
        db,
        patient=line_patient,
        preset=await _get_patient_default_preset(db, line_patient),
    )
    _AUTOPILOT_CLINIC_CONTEXT.set(clinic_facts)
    button_answer = _BUTTON_ANSWER.get() or {}
    if button_answer:
        # ボタンの答え（はい／いいえ・メニューの種類）は AI に読ませない。意味はボタンが決めている（正解 H3）。
        # 以前は「はい」の本文で AI の読み取りを通し、AIが人に回す・キャンセル・条件の変更と読むと、
        # ボタンの「はい」でもそちらへ分かれえた。メニューのボタンも、10/7 23:19 の実機で「相談したい」が
        # 質問と読まれて引き継ぎになり、存在しない予約の作り話や「お電話ください」を返した
        parsed_intent = read_button_answer(
            text,
            **_button_answer_meaning(button_answer),
            profile_name=display_name,
            previous=prev_draft,
        )
    else:
        # 会話の履歴は解析AIに渡さない（_compose_autopilot_reply の冒頭の説明を参照）。
        # 「9月は？」のような主題の省略は、コードが覚えている直前の話題
        # （draft の last_question_category）で解決する。
        parsed_intent = await _parse_said(
            text,
            db=db,
            patient=line_patient,
            profile_name=display_name,
            previous=prev_draft,
            # 院のメニュー名の一覧（院の確定情報に入っているもの）。AIにも、AIが失敗したときの
            # 予備の読み取りにも渡す。渡していなかったため「保険延長」が読めなかった（2026-09-28）
            menu_names=[
                str(menu.get("name"))
                for menu in ((clinic_facts or {}).get("menus") or [])
                if isinstance(menu, dict) and menu.get("name")
            ],
            clinic_context=clinic_facts,
            recent_history=None,
            conversation_state=(user_state.get("context_data") or {}).get("recent_completed_booking"),
        )
        if current_mode in _CONFIRM_FORM_MODES.values():
            parsed_intent = settle_added_period(parsed_intent)
        if current_mode == "autopilot_cancel_confirm":
            parsed_intent = await _without_the_shown_practitioner(db, text, parsed_intent, prev_draft)
    if party == party_request.PARTY:
        parsed_intent = _party_as_booking_request(
            parsed_intent,
            text=said_now,
            mode=current_mode,
            only_party=only_party,
            after_change=_last_done(user_state.get("context_data")).get("kind") == "changed",
        )
    if beside_opening_notice is not None:
        parsed_intent = _wish_beside_opening_notice(text, parsed_intent, current_mode, prev_draft)
        if parsed_intent is None:
            await _reply_opening_notice_not_accepted(db, user_id=user_id, reply_token=reply_token, mode=current_mode)
            return
        if current_mode in _CANCEL_MODES and not _CANCEL_WORDS.search(text):
            # 取消の途中で、取りたい日時の話になった。取消はせずに乗り換える（正解 Q01）
            await reset_user_conversation(db, user_id, reason="opening_notice_during_cancel")
            user_state = {**user_state, "mode": "idle", "draft": {}, "request_id": None}
            prev_draft, current_mode = {}, "idle"
            _say_before_reply(_CANCEL_NOT_DONE)
        _say_before_reply(OPENING_NOTICE_NOT_ACCEPTED)
    if await _yes_may_answer_staff_notice(
        db, user_id=user_id, reply_token=reply_token, state=user_state, text=text, parsed=parsed_intent
    ):
        return

    # 予約確定直後の感謝・締めの挨拶は、Geminiが返信不要と判断できる。
    # 新しい予約操作を含まない場合だけ受け入れ、次の会話へ確定文脈を持ち越さない。
    # ただし確認待ちの最中は絶対に適用しない。確定直後にキャンセル確認へ入ると、
    # 患者の「はい」が「相槌」に見えてしまい、無言でreturnして取消が実行されなかった
    # （2026-09-04 本番: 予約選択→キャンセル選択→「はい」が黙殺され状態も残った）。
    if (
        (user_state.get("context_data") or {}).get("recent_completed_booking")
        and current_mode not in _AUTOPILOT_BOOKING_MODES
        and parsed_intent.get("reply_action") == "no_reply"
        and parsed_intent.get("intent") == "other"
        and not parsed_intent.get("has_reservation_intent")
    ):
        await clear_recent_completed_booking(db, user_id)
        return

    # 院の案内の質問（駐車場・服装・支払い方法など。A84・院長 2026-12-24）。決まった答えを返し、今の質問を出し直す。
    # ほかの用件と一緒なら、答えを次の返信の頭に置き、残りの文を下のいつもの処理で受ける
    clinic_answer, text, parsed_intent = await _set_clinic_question_aside(
        db, text, parsed_intent, mode=current_mode, draft=prev_draft
    )
    if clinic_answer:
        await _answer_and_reshow_question(
            db, user_id=user_id, reply_token=reply_token, answer=clinic_answer, mode=current_mode
        )
        return
    # キャンセル料がかかるかの質問（CD112・A84）。院の決まりを決まった文で答える（院長 2026-12-24）
    if await _asks_only_the_cancel_fee(db, text, parsed_intent, mode=current_mode, draft=prev_draft):
        await create_notification(db, "line_manual_mode", f"LINE料金問い合わせ: {line_patient.name}様")
        await _answer_and_reshow_question(
            db, user_id=user_id, reply_token=reply_token, answer=open_price.CANCEL_FEE_GUIDANCE, mode=current_mode
        )
        return
    # ほかの用件と一緒の料金の質問（A63・Q14）。料金は決まった文で答え、残りの文を下のいつもの処理で受ける
    text, parsed_intent = await _set_price_question_aside(
        db, text, parsed_intent, patient=line_patient, mode=current_mode, draft=prev_draft
    )

    # 今日のやり取りの途中の「やっぱり明日」「今日は無理です」（正解 D19・A99）。AI の読みに関係なく先に受ける
    if await _handle_today_turned_down(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=line_patient,
        text=text,
        parsed_intent=parsed_intent,
        draft=prev_draft,
        mode=current_mode,
        request_id=user_state.get("request_id"),
    ):
        return
    # 変更先が今日のときも同じ（正解 A98・A99・CD53）。取消の確認・変更の言い直しより先に受ける
    if await _handle_changed_today_refusal(
        db,
        user_id=user_id,
        reply_token=reply_token,
        text=text,
        parsed_intent=parsed_intent,
        draft=prev_draft,
        mode=current_mode,
    ):
        return

    # 意味でしか分からない連絡（正解 I6）。聞き返しへの返事（A93・変更したい）を先に、新しい連絡の聞き返しをその次に受ける。
    # 取消の言葉があるときは、いつもの取消の確認へ回す（AIが「行けない」を取消と読んでも、ここで先に受ける）
    # 「いつもの」「前回と同じ先生」と言ったのに、前に来た記録が無い人（Q42）。いつもの・前回の内容を作り出さず、
    # 新規登録にも進めない。氏名・電話番号の入力のやり直しを案内し（以前に別の名前・電話番号で登録していた可能性）、
    # それでも続くなら医院への電話を案内する
    if (
        not _BUTTON_ANSWER.get()
        and current_mode in {None, "idle"}
        and _ASKS_PREVIOUS_VISIT.search(unicodedata.normalize("NFKC", text or ""))
        and _identity_not_found_in_progress(user_state.get("context_data"))
        and latest_reservation is None
        and not await _get_patient_default_preset(db, line_patient)
    ):
        if await _identity_not_found_again(
            db, user_id=user_id, reply_token=reply_token, context=user_state.get("context_data") or {}
        ):
            return

    if not _BUTTON_ANSWER.get():
        if await _handle_attendance_followup(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            text=text,
            parsed_intent=parsed_intent,
            context=user_state.get("context_data") or {},
            mode=current_mode,
        ):
            return
        if await _handle_attendance_unsure(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            text=text,
            parsed_intent=parsed_intent,
            draft=prev_draft,
            mode=current_mode,
        ):
            return

    # 早く着く連絡（「30分早めに行きます」）。開始をずらす話（下の言い直し・F9）より先に受ける
    if await _handle_early_arrival(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=line_patient,
        text=text,
        parsed_intent=parsed_intent,
        draft=prev_draft,
        mode=current_mode,
    ):
        return

    # 遅刻・早い到着・相談の案内のすぐあとの、新しい予約の話（正解 IN45・CD01）。変更の聞き取りを閉じて、手続きの外と同じに進める。
    # 続けると、今ある予約をその日時へ動かす確認になり、「はい」で予約が動いていた。今ある予約には触れない。
    # 変更の候補・確認を見せたあとでも、「12/21の11時に新しく予約したいです」とはっきり言えば同じ（P30 の A94・2026-12-24 本物の Gemini）
    after_notice = _notice_given_and_nothing_asked(current_mode, prev_draft)
    new_one_plainly = current_mode in _CHANGE_MODES and _NAMES_A_NEW_ONE_PLAINLY.search(
        unicodedata.normalize("NFKC", text or "")
    )
    if not _BUTTON_ANSWER.get() and after_notice:
        booked_now = await _find_upcoming_reservations(db, line_patient.id)
        if _closes_with_the_booked_day(text, parsed_intent, booked_now):
            await reset_user_conversation(db, user_id, reason="late_notice_acknowledged")
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _polished_from_plan(ReplyPlan(facts=["承知いたしました。お気をつけてお越しください。"])),
                )
            return
    if (
        not _BUTTON_ANSWER.get()
        and (after_notice or new_one_plainly)
        and _asks_for_another_booking(text, parsed_intent)
    ):
        parsed_intent = _without_unsaid_wishes(text, parsed_intent)
        await reset_user_conversation(db, user_id, reason="another_booking_after_notice")
        user_state = {**user_state, "mode": "idle", "draft": {}, "request_id": None}
        prev_draft, current_mode = {}, "idle"
        if (parsed_intent or {}).get("intent") != "question":
            parsed_intent = {**(parsed_intent or {}), "intent": "new", "has_reservation_intent": True}

    if not _BUTTON_ANSWER.get():
        parsed_intent = await _drop_end_already_met(
            db, user_id, text, parsed_intent, mode=current_mode, draft=prev_draft, request_id=user_state.get("request_id")
        )
    # 休診日と伝えたすぐあとの「17時は？」。AI が質問と読んでも、時刻の希望として箱へ入れ、日にちを聞く（正解 CD82）
    only_time_after_closed = _names_only_a_time_after_closed(text, parsed_intent, prev_draft, current_mode)
    if only_time_after_closed:
        parsed_intent = {**(parsed_intent or {}), "intent": "new", "has_reservation_intent": True}

    relative_names_existing = False
    # 新しい予約を作っている途中の「30分遅らせたい」「半分に」（正解 A17・A19・Q41）。新しい予約の下書きにその元の時刻・分数が
    # あるときは、新しい予約の言い直し。ずらした時刻・半分（倍）の分数はコードが計算し、以降は「15:30で」「30分で」と
    # 言われたのと同じ道を通す（30分遅らせたい の 30分 を施術時間と読まない）。すでにある予約には触れない。
    # 「変更」の語があって予約がある人・すでにある予約を指す言葉があるときは、今までどおりすでにある予約の話
    if (
        not _BUTTON_ANSWER.get()
        and current_mode in _RELATIVE_RESTATEMENT_MODES
        and (
            _shift_request_minutes(text)
            or _ratio_request(text)
            # 「1時間後で」は、枠を見せて確かめているときだけ、その枠からの量と読む
            or (current_mode in _SHOWN_SLOT_MODES and _shift_from_shown(text))
        )
        and not _asks_to_cancel(text, parsed_intent)
        and not _POINTS_AT_EXISTING_RESERVATION.search(unicodedata.normalize("NFKC", text or ""))
    ):
        upcoming_rel = await _find_upcoming_reservations(db, line_patient.id)
        # 「ずらす」は開始をずらす（A19）そのものの動詞なので、「変更」の語には数えない（予約のある人だけ
        # 「30分後ろにずらしたい」が新しい予約の言い直しにならなかった）
        names_existing_rel = bool(upcoming_rel) and (
            _has_change_word_other_than_shift(text)
            or _names_existing_reservation(text, parsed_intent, upcoming_rel, prev_draft, current_mode)
        )
        if names_existing_rel and _shift_request_minutes(text):
            # すでにある予約の開始をずらす話（正解 A19）。30分を施術時間と読まず、すでにある予約の変更の道へ回す
            relative_names_existing = True
        if not names_existing_rel:
            draft_menu = await db.get(Menu, int(prev_draft["menu_id"])) if prev_draft.get("menu_id") else None
            fixed_minutes = (
                int(draft_menu.duration_minutes)
                if draft_menu is not None and not draft_menu.is_duration_variable and draft_menu.duration_minutes
                else None
            )
            # 選んだ枠の確認中は、元の時刻・分数は選んだ枠のもの（箱の日時・分数は前の言い方のまま残っていることがある）
            base_draft = dict(prev_draft)
            picked_now = prev_draft.get("autopilot_picked_slot") if current_mode == "autopilot_slot_confirm" else None
            if isinstance(picked_now, dict) and picked_now.get("start"):
                base_draft["time"] = picked_now["start"]
                base_draft["date"] = picked_now.get("date") or base_draft.get("date")
                shown_minutes = _shown_minutes(prev_draft, current_mode)
                if shown_minutes:
                    base_draft["duration_minutes"] = shown_minutes
            if other_day := _day_moved_beside_shift(text, parsed_intent):
                base_draft["date"] = other_day.isoformat()
            restated = new_booking_relative_restatement(text, base_draft, fixed_minutes=fixed_minutes)
            if restated is not None:
                # 一緒に言われた担当・施術時間も、言い直しの文に残す（1通に内容が2つ以上・Q14）
                said_beside = await _said_beside_shift(
                    db,
                    text=text,
                    parsed=parsed_intent,
                    shift=_shift_from_shown(text),
                    current_minutes=int(base_draft.get("duration_minutes") or 0),
                )
                text, restated_values = restated
                if other_day and "time" in restated_values:
                    text = f"{other_day.month}/{other_day.day}の{text}"  # 日も言い直している（文に日が無いと、話していた日に戻る）
                if said_beside.get("minutes") and "duration_minutes" not in restated_values:
                    text += f" {said_beside['minutes']}分で"
                    restated_values = {**restated_values, "duration_minutes": said_beside["minutes"]}
                if said_beside.get("practitioner_id"):
                    named_beside = await db.get(Practitioner, said_beside["practitioner_id"])
                    text += f" {named_beside.name}先生で"
                    restated_values = {**restated_values, "practitioner": named_beside.name}
                if isinstance(picked_now, dict) and "time" in restated_values:
                    # 選んだ枠は取り下げ、ずらした時刻で空きを探し直す（空いていれば確認・空いていなければ近い候補）
                    await merge_user_draft(
                        db,
                        user_id,
                        {
                            "date": base_draft.get("date"),
                            "time": restated_values["time"],
                            "practitioner_id": picked_now.get("practitioner_id"),
                            "practitioner_name": picked_now.get("practitioner_name"),
                            "autopilot_picked_slot": {},
                        },
                        user_state.get("request_id"),
                    )
                    # 前に出した候補は、もう選ぶ対象ではない（時刻の言い直しと同じ道。空いていれば確認になる）
                    current_mode = "waiting_datetime"
                    await set_user_mode(db, user_id, current_mode, user_state.get("request_id"))
                    prev_draft = {
                        key: value for key, value in prev_draft.items() if key != "autopilot_offered_slots"
                    } | {"autopilot_picked_slot": {}}
                parsed_intent = {
                    **(parsed_intent or {}),
                    "intent": "new",
                    "current_date": None,
                    "current_time": None,
                    "duration_minutes": None,
                    "date": None,
                    "time": None,
                    "needs_human": False,
                    "polarity": None,
                    **restated_values,
                }
                autopilot_log.note("relative_restatement", text=text, values=restated_values)

    # 確認の途中の「2番でお願いします」「はい、2番で」「やっぱり②で」：前に出した候補の選び直し（正誤表 A28）。
    # 「変更」の言葉・「はい」の読み取りより先に受ける（「やっぱり②で」は、本物の Gemini が変更の依頼と読むことがある）
    if not _BUTTON_ANSWER.get() and await _confirm_repicked(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=line_patient,
        mode=current_mode,
        draft=prev_draft,
        index=offered_slots.selected_index(text),
        request_id=user_state.get("request_id"),
    ):
        return

    # 確認の途中の「行けなくなったので別の日にしたいです」を AI が取消と読んでも、日時の話の続きとして受ける（A31・A53・A54）
    if _moves_instead_of_cancelling(text, parsed_intent, current_mode):
        parsed_intent = {**parsed_intent, "intent": "change" if current_mode in _CHANGE_MODES else "new"}

    # 新しい予約を作っている途中の「変更」の言葉（Q41）。日時・分数・メニュー・担当がついた「変更」は、今作っている予約の
    # 言い直し（すでにある予約は動かさない）。すでにある予約を元の日時で指しているときだけ、その予約の変更。
    # 何を変えるか言わない「変更したい」だけのときは、予約がある人には［新しく予約する］［予約を変更する］で聞く
    change_words_restate = False
    change_names_existing = relative_names_existing
    if (
        not _BUTTON_ANSWER.get()
        and current_mode in _NEW_BOOKING_MODES
        and offered_slots.selected_index(text) is None  # 「2番に変更してください」は候補の選び直し（A28）。下の場面の処理が受ける
        and (
            (parsed_intent or {}).get("intent") == "change"
            or _has_change_intent(text)
            or _MOVES_START.search(unicodedata.normalize("NFKC", text or ""))
        )
        and not _asks_to_cancel(text, parsed_intent)
    ):
        upcoming_now = await _find_upcoming_reservations(db, line_patient.id)
        states_conditions = (
            await _conditions_stated_in(db, text, parsed_intent)
            or _mentions_clock_time(text)
            or _mentions_explicit_date(text)
        )
        read_as = (parsed_intent or {}).get("intent")
        if _reservations_to_change_named_in(text, parsed_intent, upcoming_now, prev_draft, current_mode) and (
            read_as == "change" or (read_as != "new" and (states_conditions or _shift_request_minutes(text)))
        ):
            # 「今の予約を16時に変更したい」。新しい予約は取り下げ、手続きの外で同じことを言われたときと同じ道を通す（Q20）。
            # 続けると、候補の番号や選んだ枠の処理が先に受けて新しい予約の確認を出し、「はい」で2件目ができていた
            await reset_user_conversation(db, user_id, reason="existing_reservation_change")
            user_state = {**user_state, "mode": "idle", "draft": {}, "request_id": None}
            prev_draft, current_mode = {}, "idle"
            parsed_intent = {**(parsed_intent or {}), "intent": "change"}
            change_names_existing = True
        elif upcoming_now and (
            _names_existing_reservation(text, parsed_intent, upcoming_now, prev_draft, current_mode)
            or _POINTS_AT_EXISTING_RESERVATION.search(unicodedata.normalize("NFKC", text or ""))
        ):
            change_names_existing = True
        elif not upcoming_now and _names_reservation_outside_draft(text, parsed_intent, prev_draft):
            # 予約が1件も無い人が、今作っている予約ではない予約を名指しした（正解 Q09）
            await _reply_no_reservation_found(
                db, user_id=user_id, reply_token=reply_token, notification=f"LINE変更要確認: {line_patient.name}様"
            )
            return
        elif _is_bare_change_request(text):
            await _reply_bare_change_during_booking(
                db, user_id=user_id, reply_token=reply_token, patient=line_patient, upcoming=upcoming_now
            )
            return
        elif states_conditions and not _shift_request_minutes(text):
            change_words_restate = True
            parsed_intent = {**(parsed_intent or {}), "intent": "new"}
        elif (
            (parsed_intent or {}).get("intent") != "question"
            and not (parsed_intent or {}).get("constraints")
            and re.search(r"担当|先生|施術者", text or "")
            and not await _nomination_released(db, text, parsed_intent)
        ):
            # 名前の無い「担当を変えたい」は、今作っている予約の担当の言い直し。予約がある人も無い人も同じ（正解 CD10）
            await _ask_new_booking_practitioner(db, reply_token=reply_token)
            return
        elif not upcoming_now and (parsed_intent or {}).get("intent") != "question":
            # 予約が1件も無い人の「時間を遅くしたい」。電話にせず、今作っている予約の言い直しを聞く（正解 Q09）
            if (parsed_intent or {}).get("constraints"):
                change_words_restate = True
                parsed_intent = {**(parsed_intent or {}), "intent": "new"}
            else:
                if await _nomination_released(db, text, parsed_intent):
                    await _release_nomination(db, user_id, line_patient)
                await _reply_bare_change_during_booking(
                    db, user_id=user_id, reply_token=reply_token, patient=line_patient, upcoming=[], text=text
                )
                return

    # メニューの上限より長い施術時間（正解 Q11・A16）。いまの場面の処理（はい／いいえ・候補・取消）より先に受ける
    over_limit = await _receive_over_limit_minutes(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=line_patient,
        text=text,
        parsed_intent=parsed_intent,
        mode=current_mode,
        draft=prev_draft,
        recent_booking=(user_state.get("context_data") or {}).get("recent_completed_booking"),
        names_existing=change_names_existing,
    )
    if over_limit is True:
        return
    if isinstance(over_limit, _OverLimitWish):
        text, parsed_intent = over_limit.text, over_limit.parsed
        prev_draft = (await get_user_state(db, user_id)).get("draft") or {}
    else:
        over_limit = None

    # 取消する予約を選ぶ一覧・取消の確認の最中に来た、変更・新しい予約・別の予約の話（正解 Q01・Q04）
    turned = await _turn_from_cancel(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=line_patient,
        text=text,
        parsed_intent=parsed_intent,
        mode=current_mode,
        draft=prev_draft,
        note=over_limit.note if over_limit else None,
    )
    if turned == "replied":
        return
    if turned == "moved":
        user_state = await get_user_state(db, user_id)
        prev_draft = user_state.get("draft") or {}
        current_mode = user_state.get("mode")

    # 確認の途中で、案内した日・時刻だけを断られた（「その時間は難しいです」「いいえ、別の日で」・正解 Q38・Q40）
    if turned != "moved" and await _receive_turned_down_slot(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=line_patient,
        text=text,
        parsed_intent=parsed_intent,
        mode=current_mode,
        draft=prev_draft,
        request_id=user_state.get("request_id"),
    ):
        return

    # キャンセルの依頼は、いまの場面の処理より先に受ける（正解 G1・G2）。
    if turned != "moved" and await _route_cancel_request(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=line_patient,
        text=text,
        parsed_intent=parsed_intent,
        mode=current_mode,
        draft=prev_draft,
    ):
        return

    # 手続きの途中の料金の質問は、いまの場面の処理（はい／いいえ・候補の番号の読み取り）より先に受ける（正解 B6・Q27）
    if (
        not _BUTTON_ANSWER.get()
        and current_mode in _AUTOPILOT_BOOKING_MODES
        and await _asks_only_the_price(db, text, parsed_intent, mode=current_mode, draft=prev_draft)
    ):
        await _reply_price_guidance(
            db, user_id=user_id, reply_token=reply_token, patient=line_patient, mode=current_mode
        )
        return

    # 2択［新しく予約する］［予約を変更する］への、ボタンでない答え（正解 Q19・F11）
    if current_mode == _ENTRY_CHOICE_MODE and not _BUTTON_ANSWER.get() and not _ENTRY_ANSWER.get():
        handled = await _handle_entry_choice_reply(
            db,
            event=event,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            text=text,
            parsed_intent=parsed_intent,
            draft=prev_draft,
            told_limit=over_limit is not None,
        )
        if handled == "replied":
            return
        # 2択から離れた話（取消・今ある予約をずらす・相談）。覚えた内容は捨て、手続きの外で言われたときと同じ道を通す
        user_state = await get_user_state(db, user_id)
        prev_draft = user_state.get("draft") or {}
        current_mode = user_state.get("mode")

    # 確認・変更・取消の途中の、営業時間・休診日の質問（P20・P30・P31・P34×A33、Q27）。予約ボードの事実で答え、今の確認・候補・
    # 聞き直しを出し直す。いまの場面の処理に渡すと、分からない返事として数えられ、質問には答えないままになる。
    # 日時・候補・メニューを聞いているところは、下の質問の処理が同じ形で答える。
    # 遅刻・早い到着・相談の案内のすぐあとは、先生の休み・自分の予約の質問にも同じ形で答える（P32 の A33・A34・A83）
    if (
        not _BUTTON_ANSWER.get()
        and current_mode in {*_CONFIRM_FORM_MODES.values(), *_CHANGE_MODES, *_CANCEL_MODES}
        and (
            await _asks_only_the_clinic_hours(db, text, parsed_intent, current_mode)
            or (_notice_given_and_nothing_asked(current_mode, prev_draft) and _asks_a_board_fact(text, parsed_intent))
        )
    ):
        hours = await collect_question_facts(
            db, text, parsed_intent, patient_id=line_patient.id, conversation_date=_day_being_discussed(prev_draft)
        )
        if hours and reply_token:
            await _answer_and_reshow_question(
                db,
                user_id=user_id,
                reply_token=reply_token,
                answer=await _compose_autopilot_reply(
                    "reservation_status" if hours.get("category") == RESERVATION_STATUS_CATEGORY else "answer_question",
                    {**hours, "patient_message": text},
                    parsed_intent,
                ),
                mode=current_mode,
            )
            return

    # 同じ場面の、答えの決まっていない質問（「Wi-Fiはありますか？」）。質問に触れないまま確認だけを出し直さない（Q27）
    if (
        not _BUTTON_ANSWER.get()
        and current_mode in {*_CONFIRM_FORM_MODES.values(), *_CHANGE_MODES, *_CANCEL_MODES}
        and await _asks_what_is_not_decided(db, text, parsed_intent)
    ):
        await _send_to_the_phone_and_reshow(
            db, user_id=user_id, reply_token=reply_token, patient=line_patient, mode=current_mode
        )
        return

    # 「1日空いてない？」の「1日」（正解 E2・E3・E5）。予約を取ろうとしている日の話の途中なら、その日のこと
    # （その日が1日なら「ついたち」、そうでなければ「一日じゅう」）。聞き返さず、その日の空きを出す。
    # 日の話をしていなければ流れから決められないので「◯/1(◯)のことでしょうか？」と聞き返す。AIの読み取りには任せない。
    if (
        (current_mode in _NEW_BOOKING_MODES or current_mode in {None, "idle"})
        and current_mode != "autopilot_date_confirm"
        and not _ENTRY_ANSWER.get()
        and _mentions_bare_first_day(text)
    ):
        today = now_jst().date()
        discussed = _parse_iso_date(prev_draft.get("date")) if current_mode in _NEW_BOOKING_MODES else None
        if discussed and discussed >= today:
            if _may_name_practitioner(text, parsed_intent):
                # 「時田先生、一日空いてないの？」：一緒に言われた担当の空きを探す（正解 D21・D8）
                asked_for = await _extract_requested_practitioner(db, text, parsed_intent)
                if asked_for is not None:
                    prev_draft = await merge_user_draft(
                        db,
                        user_id,
                        {
                            "practitioner_id": asked_for.id,
                            "practitioner_name": asked_for.name,
                            "assumed_practitioner": False,
                            "practitioner_named": True,
                        },
                        user_state.get("request_id"),
                    )
            await _offer_booking_day(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                patient=line_patient,
                draft=prev_draft,
                target_date=discussed,
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        pending = _next_first_day(today)
        kept = None
        if current_mode in {None, "idle"} and not _BUTTON_ANSWER.get():
            # 予約がある人なら、日にちを確かめたあとに、どちらの予約の話かを聞く（正解 A68・Q19）
            read = await _read_wish_outside_talk(
                db, user_id=user_id, patient=line_patient, text=text, parsed=parsed_intent, state=user_state,
                late_notice_answered=False, waits_for_opening=beside_opening_notice is not None,
            )
            kept = read.get("kept")
        await _ask_which_first_day(
            db, user_id=user_id, reply_token=reply_token, pending=pending, kept=kept, request_id=user_state.get("request_id")
        )
        return

    # 候補提示中の番号返信は「明示的な選択」。
    # 確信度や needs_human の判定より先に扱う（提示直後に聞き返すのは受付として誤り）。
    explicit_choice = False
    if current_mode == "adjusting":
        pending_request = (
            await get_request(db, user_state.get("request_id"), line_user_id=user_id)
            if user_state.get("request_id")
            else None
        )
        pending_alternatives = (pending_request or {}).get("alternatives") or []
        explicit_choice = _select_offered_alternative(text, pending_alternatives) is not None

    # 遅刻の連絡（正解 I4）。本物の Gemini は「10分ほど遅れそうです」「少し遅れそうです」を予約の変更
    # （人の対応は不要）と読み、施術時間を20分に縮める確認や、変える所のボタンを返していた
    # （2026-12-14 本番の複製のテスト）。遅刻の言葉が文にあれば、AIの読み取りに関係なく遅刻の連絡として受ける。
    # 日時を言っている・「30分遅らせたい」（正解 F9）・新しい予約の途中、は今までどおり。
    # 「14時半には着きます」は時刻が入っていても遅刻の連絡（正解 Q31・CD11）。ふつうの変更の日時待ちの最中は、日時の答えとして読む。
    # 予約が無い人には電話の案内だけ（正解 I4）。「仕事で遅くなるので夜がいいです」は新しい予約の希望なので、連絡と読まない
    on_no_procedure = current_mode in {None, "idle"} and not _BUTTON_ANSWER.get()
    tells_arrival = _tells_expected_arrival(text) and (
        on_no_procedure
        or (
            current_mode == "autopilot_change_datetime"
            and prev_draft.get("autopilot_change_opened_by") == "late_notice"
        )
    )
    # 日を言った遅刻の連絡（「明日10分くらい遅れるかもしれません」）。前の日のリマインドへの返事は、この形になりやすい
    late_with_the_day = on_no_procedure and _tells_late_with_the_day(text)
    late_notice_answered = _late_notice_was_just_answered(user_state.get("context_data"))
    if _LATE_NOTICE_ANSWERED_KEY in (user_state.get("context_data") or {}):
        await set_context_value(db, user_id, _LATE_NOTICE_ANSWERED_KEY, None)  # 効くのは、案内の次の1通だけ
    if _ASKED_BUSINESS_KEY in (user_state.get("context_data") or {}) and not _reads_as_nothing(text, parsed_intent):
        await set_context_value(db, user_id, _ASKED_BUSINESS_KEY, None)  # 用件の分かる文が来たら、数え直す（Q30）
    hotpepper_guided = _hotpepper_just_guided(user_state.get("context_data"))
    if _HOTPEPPER_GUIDED_KEY in (user_state.get("context_data") or {}):
        await set_context_value(db, user_id, _HOTPEPPER_GUIDED_KEY, None)  # 同じく、次の1通だけ
    if on_no_procedure and (late_notice_answered or hotpepper_guided) and _accepts_guidance(text):
        # 案内への「わかりました」。新しい予約の希望日時は聞かない。取り消した・動かしたとも読ませない
        # （Claude Code が決めたこと：遅刻は予約が1件の人への返事と同じ文、ほかは手続きをやめたときと同じ文）
        plan = (
            ReplyPlan(facts=["承知いたしました。お気をつけてお越しください。"])
            if late_notice_answered
            else _procedure_stopped_plan(await _find_upcoming_reservations(db, line_patient.id))
        )
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return
    asks_change = on_no_procedure and _asks_to_change_reservation(text, parsed_intent)
    booked_now = (
        await _find_upcoming_reservations(db, line_patient.id)
        if asks_change or (on_no_procedure and (tells_arrival or late_with_the_day or _is_late_notice(text)))
        else []
    )
    late_with_the_day = late_with_the_day and bool(booked_now)
    if on_no_procedure and not booked_now and (parsed_intent or {}).get("intent") == "new":
        tells_arrival = False  # 予約が無い人の「行けるのは15時になります」は、新しい予約の希望（正解 Q31 は予約がある人の話）
    if (
        not explicit_choice
        and current_mode not in _NEW_BOOKING_MODES
        and (tells_arrival or late_with_the_day or _is_late_notice(text))
        and (
            tells_arrival
            or (on_no_procedure and not booked_now and (parsed_intent or {}).get("intent") != "new")
            or await _find_upcoming_reservations(db, line_patient.id)
        )
    ):
        await create_notification(db, "line_manual_mode", f"LINE遅刻の連絡: {line_patient.name}様")
        await _answer_late_notice_or_consultation(
            db, user_id=user_id, reply_token=reply_token, patient=line_patient, text=text
        )
        return
    if asks_change and not booked_now:
        # 予約が1件も無い人の「変更したい」「担当を変えたい」「半分に」「時間を遅くしたい」（正解 Q09）。
        # AI が新しい予約と読んでも、予約は作らず、見つからないことと電話を伝えて終える
        await _reply_no_reservation_found(
            db, user_id=user_id, reply_token=reply_token, notification=f"LINE変更要確認: {line_patient.name}様"
        )
        return
    if (
        on_no_procedure
        and late_notice_answered
        and (parsed_intent.get("date") or parsed_intent.get("time"))
        and parsed_intent.get("intent") != "question"
        and not _asks_to_cancel(text, parsed_intent)
        and not _WANTS_NEW_BOOKING.search(unicodedata.normalize("NFKC", text or ""))
    ):
        # 遅刻の案内（「お時間の変更はこのチャットで承れます」）の直後の「15時にして」は、今ある予約の変更（正解 Q31）
        parsed_intent = {**parsed_intent, "intent": "change"}
    elif (
        on_no_procedure
        and hotpepper_guided.get("about") == "change"
        and (parsed_intent.get("date") or parsed_intent.get("time"))
        and parsed_intent.get("intent") not in {"question", "change"}
        and not _asks_to_cancel(text, parsed_intent)
        and not _wants_change_in_words(text)
        and not _WANTS_NEW_BOOKING.search(unicodedata.normalize("NFKC", text or ""))
    ):
        # 「変更はホットペッパーかお電話で」の直後の「15時にしてください」。新しい予約として受けるが、前の予約が動いたと
        # 思われると二重の予約になるので、残っていることを先に伝える（Claude Code が決めたこと。根拠 F14・CD61）
        left = [r for r in await _find_upcoming_reservations(db, line_patient.id) if r.id in (hotpepper_guided.get("ids") or [])]
        if left:
            _say_before_reply(f"{_listed_stamps(left)}のご予約はそのままで、新しいご予約として承ります。")
    if (
        not explicit_choice
        and parsed_intent.get("needs_human")
        and (
            parsed_intent.get("intent") != "question"
            or _requires_human_priority(parsed_intent, text)
        )
    ):
        await create_notification(db, "line_manual_mode", f"LINE手動対応: {line_patient.name}様（患者へ電話をお願いする案内を送信）")
        if (
            _requires_human_priority(parsed_intent, text)
            or not parsed_intent.get("has_reservation_intent")
        ):
            # 遅刻の連絡や相談など、人が受けるべき内容。院長のLINEへの通知を待たせて
            # 宙に浮かせない（正解 I3）。失敗ではないので回数には数えない。
            # 予約がある人には、まず「お時間の変更はこのチャットで承れます」と案内し、
            # 予約が1件ならその変更を受けられる状態にする。それ以外の相談は電話（オーナー 2026-10-07）。
            await _answer_late_notice_or_consultation(
                db, user_id=user_id, reply_token=reply_token, patient=line_patient, text=text
            )
            return
    # これからの予約がある人が、手続きの外で日時・時刻・分数・担当だけを言った（正解 Q19・Q21・IN03・IN45）。新しい予約とも
    # 今ある予約の変更とも書いていなければ、内容を覚えたまま、どちらかをボタンで聞く。AI の intent には決めさせない（原則2）
    settled_change = None
    if on_no_procedure and not _ENTRY_ANSWER.get():
        read = await _read_wish_outside_talk(
            db,
            user_id=user_id,
            patient=line_patient,
            text=text,
            parsed=parsed_intent,
            state=user_state,
            late_notice_answered=late_notice_answered,
            waits_for_opening=beside_opening_notice is not None,
        )
        if read.get("kept"):
            price = None
            if read.get("price"):
                # 料金もたずねていれば、決まった案内と2択を1通にまとめる（正解 A63・B6）
                await create_notification(db, "line_manual_mode", f"LINE料金問い合わせ: {line_patient.name}様")
                price = await build_price_guidance_message(db)
            await _ask_entry_choice(
                db, user_id=user_id, reply_token=reply_token, patient=line_patient, kept=read["kept"], price=price
            )
            return
        if read.get("late"):
            await create_notification(db, "line_manual_mode", f"LINE遅刻の連絡: {line_patient.name}様")
            await _answer_late_notice_or_consultation(
                db, user_id=user_id, reply_token=reply_token, patient=line_patient, text=text
            )
            return
        if read:
            parsed_intent = {**parsed_intent, **read}
            # 行けない日・断った日を希望の日から外したときは、変更の道でも読み直さない（読み直すと、断った日の空きを案内する）
            settled_change = parsed_intent if "date" in read else None
    # 変更の確認を出している途中の「30分遅らせたい」。条件の言い直し（下の交渉）・担当の名指しより先に受ける（P34×A19）
    if (
        current_mode == "autopilot_change_confirm"
        and not _BUTTON_ANSWER.get()
        and await _shift_change_being_confirmed(
            db, user_id=user_id, reply_token=reply_token, text=text, parsed=parsed_intent, draft=prev_draft
        )
    ):
        return
    # 確認の途中の「早めにお願いします」「もう少し遅い時間で」。AI が向きを読み落としても はい と読まず、確認に出している
    # 時刻より早い（遅い）枠を探す（正解 F12・CD93、P11・P12・P19・P20・P34・P35 の A27）。下の交渉が受ける
    spoken_direction = (
        _relative_change_direction(text, parsed_intent)
        if _awaits_booking_answer(current_mode)
        and not change_names_existing
        and not build_slot_filters(parsed_intent.get("constraints")).has_condition
        else None
    )
    if spoken_direction:
        parsed_intent = {
            **parsed_intent,
            "intent": "change" if current_mode in _CHANGE_MODES else "new",
            "polarity": None,
            "constraints": [*(parsed_intent.get("constraints") or []), spoken_direction],
        }
    # 確認に出している時刻を断って、日・時間帯だけを新しく言われた（「いいえ、土曜の午後で」）。断られた時刻では探さない（Q40・A47）
    refused_time = (
        current_mode in {"autopilot_slot_confirm", "autopilot_booking_confirm"}
        and not _BUTTON_ANSWER.get()
        and not change_names_existing
        and not _mentions_clock_time(text)
        and (_has_vague_time_period(text) or (_mentions_explicit_date(text) and bool(parsed_intent.get("date"))))
        and confirmation.read_answer(text) == confirmation.NO
    )
    if refused_time:
        prev_draft = await merge_user_draft(db, user_id, {}, user_state.get("request_id"), drop=("time",))
        parsed_intent = _with_the_spoken_period(text, {**parsed_intent, "time": None})
    # 確認（はい／いいえ）の途中で、確認と違う日時・時間帯・担当・メニューを言われた（正誤表 P19・P20 の A06・A07・A11・A20・
    # A22・A25・A35・A47・A59）。前の内容の確認を出し直さず、前の内容で予約も作らず、下の予約の処理で確かめ直す（正解 D8・D13・原則1）。
    # 範囲の条件（「15時以降で」）は交渉、分数だけの言い直しは minutes_restated が受ける
    said_menu_kind = button_menu_kind
    confirm_restated = False
    if (
        current_mode in {"autopilot_slot_confirm", "autopilot_booking_confirm"}
        and not _BUTTON_ANSWER.get()
        and not change_names_existing
        and not build_slot_filters(parsed_intent.get("constraints")).has_condition
    ):
        shown_now = await _slot_being_confirmed(
            db, user_id=user_id, mode=current_mode, draft=prev_draft, request_id=user_state.get("request_id")
        )
        wishes = await _wishes_unlike_shown(db, text, parsed_intent, shown_now)
        said_menu_kind = wishes.get("menu_kind")
        if set(wishes) - {"duration_minutes"}:
            if parsed_intent.get("intent") == "question":
                parsed_intent = {**parsed_intent, "intent": "new"}
            confirm_restated = bool(said_menu_kind or wishes.get("period") or wishes.get("date_undecided"))
            if current_mode == "autopilot_slot_confirm":
                # 選んだ枠は取り下げる。言われなかった日付・開始・担当・分数は、確認に出していた値のまま
                keeps_minutes = not wishes.keys() & {"duration_minutes", "menu", "menu_kind"}
                # 短い空き枠を選んだあとで別の日を言われた。その日の空きに合わせた時刻と分数は捨て、頼まれていた
                # 施術時間で探し直す（正解 D19・CD49 と同じ）
                wished_minutes = int(prev_draft.get(_ORIGINAL_MINUTES_KEY) or 0)
                back_to_wished = bool(
                    keeps_minutes
                    and "date" in wishes
                    and wished_minutes
                    and wished_minutes != int(shown_now.get("duration_minutes") or 0)
                )
                if back_to_wished:
                    shown_now = {**shown_now, "start": None, "duration_minutes": wished_minutes}
                prev_draft = await merge_user_draft(
                    db,
                    user_id,
                    {
                        "date": shown_now["date"],
                        "time": None if refused_time else shown_now["start"],
                        "practitioner_id": shown_now["practitioner_id"],
                        "practitioner_name": prev_draft["autopilot_picked_slot"].get("practitioner_name"),
                        **({"duration_minutes": shown_now["duration_minutes"]} if keeps_minutes else {}),
                        "autopilot_picked_slot": {},
                        _CONFIRM_UNCLEAR_KEY: 0,
                    },
                    user_state.get("request_id"),
                )
                if wishes.keys() == {"date"} and (back_to_wished or _ASKS_ABOUT_OPENINGS.search(text)):
                    await _offer_booking_day(
                        db,
                        user_id=user_id,
                        reply_token=reply_token,
                        request_id=user_state.get("request_id"),
                        patient=line_patient,
                        draft=prev_draft,
                        target_date=_parse_iso_date(wishes["date"]) or now_jst().date(),
                        text=text,
                        parsed_intent=parsed_intent,
                    )
                    return
                # 前に出した候補は、もう選ぶ対象ではない（交渉の道へ戻さない）
                prev_draft = {key: value for key, value in prev_draft.items() if key != "autopilot_offered_slots"}
                current_mode = "waiting_datetime"
                await set_user_mode(db, user_id, current_mode, user_state.get("request_id"))
                parsed_intent = {
                    **parsed_intent,
                    "intent": "new",
                    "polarity": None,
                    "date": wishes.get("date"),
                    "time": wishes.get("time") or (parsed_intent.get("time") if wishes.get("period") else None),
                }
            autopilot_log.note("confirm_restated", text=text, keys=sorted(wishes))
    # 今の質問が無いところに来た、意味の読み取れない文（正解 Q30）。下で箱に いつもの を入れる前に受ける
    # （入れてしまうと、次の1通が「メニューは決まっている」予約の途中として読まれる）
    if (
        on_no_procedure
        and not said_menu_kind
        and not confirm_restated
        and _reads_as_nothing(text, parsed_intent)
        and not await _conditions_stated_in(db, text, parsed_intent)
    ):
        await _answer_unreadable_without_question(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            text=text,
            parsed_intent=parsed_intent,
            asked=_asked_business_recently(user_state.get("context_data")),
        )
        return
    # 候補を出した後も条件は動く（「やっぱり30分で」「時田先生で」）。
    # ここを idle 系のモードに限っていたため、候補提示中に何を言われても
    # スロットが更新されず、会話が進むほど埋まらなくなっていた（2026-09-04 実機）。
    if (
        (
            current_mode in {
                "idle",
                "waiting_menu",
                "waiting_datetime",
                "waiting_time_duration",
                "adjusting",
                "autopilot_booking_confirm",
            }
            # 選んだ枠の確認中は、施術時間を言い直されたときだけ箱へ入れる（「施術時間は40分にして」・10/21 0:58 の実機）
            or (current_mode == "autopilot_slot_confirm" and _stated_duration(text, parsed_intent))
        )
        and (
            # メニューのボタン（保険診療／自費診療／相談したい）・確認の途中の「自費で」は、AIの読み取りに関係なく箱へ入れる
            said_menu_kind
            or confirm_restated
            or (
                parsed_intent.get("intent") not in {"cancel", "change", "question"}
                and not _has_cancellation_intent(text)
                and (change_words_restate or not _has_change_intent(text))
            )
            # 候補・確認の途中で施術時間を言い直された（「30分でもだめですか？」「30分に変更できますか？」）。
            # AI が質問・変更と読んでも、言われた分数は箱へ入れて探し直す（正解 D17・CD42。R1・R9）
            or _restates_minutes_midway(text, parsed_intent, current_mode)
        )
    ):
        merged = await _merge_autopilot_slots(
            db,
            user_id=user_id,
            text=text,
            patient=line_patient,
            previous=prev_draft,
            parsed=parsed_intent,
            menu_kind=said_menu_kind,
        )

    if only_time_after_closed and merged is not None:
        # 今日や、休診日と伝えた日のまま探さない（E4）。時刻・担当・メニューは箱に入っている
        plan = _day_question_plan(str(parsed_intent["time"])[:5])
        autopilot_log.note("plan", form="asks_day_after_closed", plan=plan)
        if reply_token:
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return

    # 候補を出した後・選んだ枠の確認中に、施術時間（メニュー）を言い直された（「施術時間は40分にして」）。
    # 出してある候補・選んだ枠は前の施術時間のものなので、そのまま出し直さない（正解 C17・C8・D8。
    # 10/21 0:58 の実機：2回言っても15分の候補・確認を出し直し、別の枠を選ぶと「直前に埋まりました」になった）
    minutes_restated = False
    if (
        merged is not None
        and current_mode in {"adjusting", "autopilot_slot_confirm"}
        and merged.get("duration_minutes")
        and (await _conditions_stated_in(db, text, parsed_intent)) & {"duration_minutes", "menu_id"}
    ):
        shown = _shown_minutes(prev_draft, current_mode)
        # 短い空き枠を並べたあとの「やっぱり60分で」も言い直し（置き場の分数は、本人が言った60分のまま）
        listed = (prev_draft.get(offered_slots.DRAFT_KEY) or {}).get("candidates") or []
        shows_shorter = current_mode == "adjusting" and any(row.get("shortened") for row in listed)
        minutes_restated = bool(shown) and (shows_shorter or int(merged["duration_minutes"]) != int(shown))

    # 候補提示中に担当を名指しされたら、それも条件変更として扱って探し直す。
    # 黙って同じ候補を出し直すと指名が無視されたまま同じ人が並び続ける
    # （2026-09-04 実機: 「時田先生だって」を3回言われても別の施術者を出し続けた）。
    practitioner_changed = False
    # 施術者名が出ていないメッセージで施術者一覧を引かない。
    # 解析側が指名を拾えていれば必ずここを通る。
    mentions_practitioner = _may_name_practitioner(text, parsed_intent)
    # 担当の指名は、日時やメニューと違って「いまの用件が何か」に左右されない。
    # スロットの蓄積は intent が question/cancel/change だと動かないため、
    # 「時田先生です」が質問として読まれると箱が埋まらなかった（2026-09-06 実機）。
    # 指名かどうかの判断は解析側に任せてあるので、ここではモードで絞らない。
    if mentions_practitioner:
        requested = await _extract_requested_practitioner(db, text, parsed_intent)
        if requested and requested.id != (merged or prev_draft).get("practitioner_id"):
            merged = await merge_user_draft(
                db,
                user_id,
                {
                    "practitioner_id": requested.id,
                    "practitioner_name": requested.name,
                    "assumed_practitioner": False,
                    "practitioner_named": True,
                },
            )
            # 選んだ枠の確認の途中で、その枠の担当をあらためて言われた（「はい、時田先生でお願いします」）。
            # 確認している内容と同じなので、並べ直さず同じ確認を続ける（正解 D8・D13・Q30）
            practitioner_changed = not (
                current_mode == "autopilot_slot_confirm"
                and str((prev_draft.get("autopilot_picked_slot") or {}).get("practitioner_id")) == str(requested.id)
            )
        elif requested and (
            not _practitioner_is_named(prev_draft) or requested.id != prev_draft.get("practitioner_id")
        ):
            # いつもの担当・案内で出ていた担当と同じ人を、あらためて名指しされた（「時田先生で」「院長先生がいいです」）。
            # 担当は変わらないが、ここから指名になる。案内に別の担当（上田など）が並んでいたら取り下げる（正解 D8・CD48）。
            # 確認（はい／いいえ）の途中は、確認している枠がその担当なので、並べ直さない。
            # 前に別の人を名指ししていて、箱が上で新しい担当に書き換わったあとも、ここで受ける（比べる相手は、書き換わる前の箱）
            merged = await merge_user_draft(
                db, user_id, {"assumed_practitioner": False, "practitioner_named": True}
            )
            # 名指しと一緒に時刻・日を言われたとき（「上田先生で15時で」）は、探し直さず、言われた時刻を確かめる今までの流れに任せる
            picked = (prev_draft.get("autopilot_picked_slot") or {}).get("practitioner_id")
            another_than_picked = (
                current_mode == "autopilot_slot_confirm" and picked is not None and str(picked) != str(requested.id)
            )
            practitioner_changed = (current_mode == "adjusting" or another_than_picked) and not (
                _mentions_clock_time(text) or _mentions_explicit_date(text) or (parsed_intent or {}).get("time")
            )

    # 指名を取り下げる言い方（「誰でもいいので17時5分で」「どなたでも大丈夫です」「時田先生でなくても大丈夫です」）は、
    # 指名を外して「指名なし」に戻す。別の担当も案内する（正解 CD32・CD48）。別の人の名指しと一緒なら名指しが先
    nomination_released = False
    if (
        not practitioner_changed
        and (
            current_mode in {"idle", "waiting_menu", "waiting_datetime", "waiting_time_duration", "adjusting"}
            or (
                current_mode == "autopilot_booking_confirm"
                and (_mentions_clock_time(text) or _mentions_explicit_date(text) or (parsed_intent or {}).get("time"))
            )
        )
        and _practitioner_is_named(merged or prev_draft)
        and await _nomination_released(db, text, parsed_intent)
    ):
        merged = await _release_nomination(db, user_id, line_patient)
        nomination_released = True
        # 時刻・日を言われていなければ（「どなたでも大丈夫です」）、指名なしで案内を探し直す。
        # 言われていれば、言われた時刻を確かめる今までの流れに任せる
        practitioner_changed = current_mode == "adjusting" and not (
            _mentions_clock_time(text) or _mentions_explicit_date(text) or (parsed_intent or {}).get("time")
        )

    # 提示済み候補への条件変更（もっと早く/短くてもいい/別の日 等）は手動退避せず再検索する。
    parsed_intent = _with_the_time_named_beside_a_direction(text, parsed_intent, current_mode)
    negotiation_filters = build_slot_filters(parsed_intent.get("constraints"))
    if (
        current_mode
        in {
            "adjusting",
            "waiting_datetime",
            "autopilot_confirm_usual",
            "autopilot_booking_confirm",
            "autopilot_slot_confirm",
        }
        and shorten_offer.asks_longest(text)
        and parsed_intent.get("intent") not in {"cancel", "change"}
        and not _has_cancellation_intent(text)
        and not shorten_offer.is_price_topic(text)
        and await _answer_longest_for_new_booking(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=user_state.get("request_id"),
            patient=line_patient,
            draft=merged or prev_draft,
            previous=prev_draft,
            text=text,
            parsed_intent=parsed_intent,
        )
    ):
        return
    # 短い枠を案内したあとの「それしか空いてないの？」「15:40以外は？」。条件の言い直しではなく、空きの聞き返し（正解 D24）
    if current_mode in {
        "adjusting",
        "autopilot_booking_confirm",
        "autopilot_slot_confirm",
    } and await _answer_what_else_for_new_booking(
        db,
        user_id=user_id,
        reply_token=reply_token,
        request_id=user_state.get("request_id"),
        patient=line_patient,
        draft=merged or prev_draft,
        previous=prev_draft,
        text=text,
        parsed_intent=parsed_intent,
        filters=negotiation_filters,
    ):
        return
    if current_mode in {
        "autopilot_change_datetime",
        "autopilot_change_confirm",
    } and await _answer_what_else_for_change(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=line_patient,
        draft=prev_draft,
        text=text,
        parsed=parsed_intent,
        filters=negotiation_filters,
    ):
        return
    if (
        negotiation_filters.has_condition
        or practitioner_changed
        or (minutes_restated and current_mode == "adjusting")
    ):
        negotiation_state = {
            "draft": merged or prev_draft,
            "previous": prev_draft,
            "request_id": user_state.get("request_id"),
        }
        if negotiation_filters.earlier or negotiation_filters.later:
            negotiation_state["confirming_start"] = await _new_booking_start_being_confirmed(
                db, user_id, current_mode, prev_draft, user_state.get("request_id")
            )
            if current_mode == "autopilot_confirm_usual" and negotiation_state["confirming_start"]:
                # 断られたのは時刻で、メニューではない。いつもの のまま探す（P11 の A27）
                usual_preset = await _get_patient_default_preset(db, line_patient)
                if usual_preset:
                    negotiation_state["draft"] = await _accept_usual(
                        db, user_id=user_id, draft=negotiation_state["draft"], preset=usual_preset
                    )
        if current_mode == "autopilot_change_confirm" and not negotiation_filters.has_condition:
            pass  # 担当の名指しだけのときは、下の変更の確認が受ける（同じ日時でその担当に確認し直す・正誤表 P34 の A20）
        elif current_mode == "autopilot_change_confirm":
            if await _renegotiate_autopilot_change(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                state=negotiation_state,
                filters=negotiation_filters,
                nominated_practitioner_id=(merged or {}).get("practitioner_id") if practitioner_changed else None,
            ):
                return
        elif (
            prev_draft.get("autopilot_offered_slots")
            or current_mode in {"adjusting", "autopilot_booking_confirm"}
            or negotiation_state.get("confirming_start")
        ):
            if await _reoffer_autopilot_candidates(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                state=negotiation_state,
                filters=negotiation_filters,
                nominated=practitioner_changed and not nomination_released,
                unnominated=nomination_released and practitioner_changed,
            ):
                return

    # 確認の途中で条件を言い直された（「40分でお願いしたい」「11時で」）。同じ確認を出し直さず、下の予約の処理で
    # 新しい条件で探し直して確認し直す（正解 C17・C8。10/20 の実機：「40分でお願いしたい」に 10:15 の確認を出し直した）。
    # 比べるのは、この1通で本人が言った条件だけ（言っていない箱の値と確認中の予約のずれで、確認が進まなくならないように）
    restated_booking = False
    if current_mode == "autopilot_booking_confirm" and merged is not None and user_state.get("request_id"):
        restated_booking = _booking_conditions_changed(
            await get_request(db, user_state.get("request_id"), line_user_id=user_id),
            merged,
            stated=await _conditions_stated_in(db, text, parsed_intent),
        ) or confirm_restated
    if (
        restated_booking
        and (parsed_intent or {}).get("intent") == "question"
        and _restates_minutes_midway(text, parsed_intent, current_mode)
        and not (_mentions_explicit_date(text) or _mentions_clock_time(text))
    ):
        # 確認の途中の「30分でもだめですか？」を AI が質問と読んでも、質問の答え（担当者への引き継ぎ）にせず、
        # 施術時間の言い直しとして新しい予約の処理で探し直す（正解 D17・CD42）
        parsed_intent = {**parsed_intent, "intent": "new"}
    if (
        restated_booking
        and merged.get(_ORIGINAL_MINUTES_KEY)
        and int(merged[_ORIGINAL_MINUTES_KEY]) != int(merged.get("duration_minutes") or 0)
        and merged.get("date") != prev_draft.get("date")
        and _day_said_in(text, parsed_intent)
        and _stated_duration(text, parsed_intent) is None
    ):
        # 確認に出していた時刻と施術時間は、前の日の空きに合わせてコードが決めたもの。別の日の話になったら捨てて、
        # 頼まれていた施術時間で探し直す（正解 D19・CD49 と同じ）
        new_day = _parse_iso_date(merged.get("date"))
        new_time = _time_said_for_another_day(text, parsed_intent)
        merged = await _reset_today_conditions(db, user_id, user_state.get("request_id"), new_date=new_day)
        if new_time is not None:
            merged = await merge_user_draft(
                db, user_id, {"time": new_time.strftime("%H:%M")}, user_state.get("request_id")
            )
        elif new_day is not None:
            await _offer_booking_day(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                patient=line_patient,
                draft=merged,
                target_date=new_day,
                text=text,
                parsed_intent=parsed_intent,
            )
            return
    if current_mode == "autopilot_booking_confirm" and not restated_booking and not change_names_existing:
        request_id = user_state.get("request_id")
        request_data = await get_request(db, request_id, line_user_id=user_id) if request_id else None
        if not change_names_existing and (
            (parsed_intent or {}).get("intent") == "change"
            or (_has_change_intent(text) and not change_words_restate)
        ):
            await set_user_mode(db, user_id, "waiting_datetime", request_id)
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "ask_datetime",
                        {"patient_name": line_patient.name, "patient_message": text, "purpose": "別候補の検索"},
                        parsed_intent,
                    ),
                )
            return
        offered_start = _parse_request_start(request_data)
        answer = await _read_answer(
            db,
            text,
            parsed_intent,
            expected=(
                confirmation.expected_slot(
                    offered_start.date().isoformat(),
                    offered_start.strftime("%H:%M"),
                    (request_data or {}).get("duration_minutes"),
                )
                if offered_start
                else None
            ),
            shown_practitioner=await _practitioner_name_of(db, (request_data or {}).get("practitioner_id")),
        )
        if answer == confirmation.NO:
            await _ask_for_another_slot(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=request_id,
                mode=current_mode,
                draft=prev_draft,
                text=text,
            )
            return
        practitioner_name = await _practitioner_name_of(
            db, (request_data or {}).get("practitioner_id"), (request_data or {}).get("practitioner_name")
        )
        if answer != confirmation.YES or not request_data or not request_data.get("available"):
            await _reask_confirmation(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                request_id=request_id,
                form="booking",
                plan=_request_confirmation_plan(request_data, practitioner_name),
                message="恐れ入ります、こちらのご予約でよろしいでしょうか。",
                shown=_shown_slot(
                    offered_start,
                    _parse_iso_datetime((request_data or {}).get("end_time_iso")),
                    practitioner_id=(request_data or {}).get("practitioner_id"),
                    menu_id=(request_data or {}).get("menu_id"),
                ),
            )
            return
        try:
            start_dt = datetime.fromisoformat(request_data["start_time_iso"])
            end_dt = datetime.fromisoformat(request_data["end_time_iso"])
            if not await _booked_by_this_event(db):
                assert_within_horizon(start_dt)
                await _assert_bookable_duration(
                    db,
                    request_data.get("menu_id"),
                    start_dt,
                    end_dt,
                    announced_at=parse_announced_at(request_data.get("created_at")),
                )
            await ensure_not_stopped(db, user_id)
            reservation = await create_reservation(
                db,
                ReservationCreate(
                    patient_id=line_patient.id,
                    practitioner_id=int(request_data["practitioner_id"]),
                    menu_id=request_data.get("menu_id"),
                    color_id=await _autopilot_color_id(db, user_id, prev_draft, request_data.get("menu_id")),
                    start_time=start_dt,
                    end_time=end_dt,
                    channel="LINE",
                    notes="LINE AI秘書 確認後確定",
                    source_ref=_line_reservation_source_ref(),
                ),
                reject_conflicts=True,
            )
        except BookingHorizonError:
            await update_request(db, request_id, line_user_id=user_id, status="alternatives_sent")
            await _refuse_beyond_horizon(
                db,
                user_id=user_id,
                reply_token=reply_token,
                day=start_dt.astimezone(JST).date(),
                said={"time": start_dt.astimezone(JST).strftime("%H:%M")},
                request_id=request_id,
            )
            return
        except SameDayLeadError:
            # 案内した開始が過ぎた・近すぎた。「埋まりました」とは言わず、新しい最早から案内し直す（CD29）
            await _reoffer_after_lead_passed(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=request_id,
                start_dt=start_dt,
                end_dt=end_dt,
                practitioner_id=request_data.get("practitioner_id"),
                practitioner_name=practitioner_name,
                menu_name=request_data.get("menu_name"),
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        except HTTPException:
            await _reoffer_near_taken_slot(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=request_id,
                start_dt=start_dt,
                end_dt=end_dt,
                practitioner_id=int(request_data["practitioner_id"]),
                practitioner_name=practitioner_name,
                menu_name=request_data.get("menu_name"),
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        except ValueError:
            await update_request(db, request_id, line_user_id=user_id, status="alternatives_sent")
            await set_user_mode(db, user_id, "adjusting", request_id)
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply("slot_taken", {"patient_message": text}, parsed_intent),
                )
            return
        await update_request(db, request_id, line_user_id=user_id, status="confirmed", reservation_id=reservation.get("id"))
        await clear_user_draft(db, user_id)
        # 枠を選んで確定したときと同じに、いま取った予約を覚える。無いと、直後のお礼を新しい予約の始まりと受ける（P02 の A03・A37）
        await remember_completed_booking(
            db,
            user_id,
            {
                "date": start_dt.strftime("%Y/%m/%d"),
                "start": start_dt.strftime("%H:%M"),
                "end": end_dt.strftime("%H:%M"),
                "practitioner": reservation.get("practitioner_name") or practitioner_name or "担当者",
            },
        )
        await set_user_mode(db, user_id, "idle")
        await _remember_last_done(db, user_id, "booked", reservation.get("id"))
        if reply_token:
            confirmed = await _compose_autopilot_reply(
                "confirmed",
                {
                    **_done_context(
                        start_dt,
                        end_dt,
                        reservation.get("practitioner_name") or practitioner_name,
                        request_data.get("menu_name"),
                    ),
                    "patient_message": text,
                },
                parsed_intent,
            )
            await reply_to_line(reply_token, _with_one_person_note(confirmed, always=True, at_end=True))
        return

    if current_mode == "autopilot_slot_confirm" and minutes_restated:
        # 選んだ枠の開始・担当はそのままに、新しい施術時間で探し直して確認する（下の予約の処理へ進む。
        # 空いていなければ「◯:◯〜は（担当）の空きがございません」のあとに候補＝D14）
        picked = prev_draft.get("autopilot_picked_slot") or {}
        merged = await merge_user_draft(
            db,
            user_id,
            {
                "date": picked.get("date") or merged.get("date"),
                "time": picked.get("start") or merged.get("time"),
                "practitioner_id": picked.get("practitioner_id") or merged.get("practitioner_id"),
                "practitioner_name": picked.get("practitioner_name") or merged.get("practitioner_name"),
                "autopilot_picked_slot": {},
            },
            user_state.get("request_id"),
        )
    if current_mode == "autopilot_slot_confirm" and not minutes_restated:
        picked = prev_draft.get("autopilot_picked_slot")
        if not isinstance(picked, dict):
            await set_user_mode(db, user_id, "waiting_datetime", user_state.get("request_id"))
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "ask_datetime", {"patient_name": line_patient.name, "patient_message": text}, parsed_intent
                    ),
                )
            return

        answer = await _read_answer(
            db,
            text,
            parsed_intent,
            expected=confirmation.expected_slot(picked.get("date"), picked.get("start")),
            confirming_number=picked.get("index"),
            shown_practitioner=picked.get("practitioner_name"),
        )

        if answer == confirmation.NO:
            # 断られた枠も、その前に出した候補も出し直さず、日時を聞く（正解 Q38・IN57）
            await _ask_for_another_slot(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                mode=current_mode,
                draft=prev_draft,
                text=text,
            )
            return

        if answer != confirmation.YES:
            # 「15時でお願いします」のように別の時刻を述べた返事は同意ではない。
            # ここで予約を作っていた（2026-09-08 発見）。
            await _reask_confirmation(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                request_id=user_state.get("request_id"),
                form="slot",
                plan=await _picked_slot_plan_from(db, picked, prev_draft.get("menu_name")),
                shown=_shown_picked_slot(prev_draft),
            )
            return

        try:
            start_dt = datetime.combine(
                date.fromisoformat(str(picked["date"])), time.fromisoformat(str(picked["start"])), tzinfo=JST
            )
            end_dt = datetime.combine(
                date.fromisoformat(str(picked["date"])), time.fromisoformat(str(picked["end"])), tzinfo=JST
            )
        except (KeyError, TypeError, ValueError):
            await set_user_mode(db, user_id, "waiting_datetime", user_state.get("request_id"))
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "ask_datetime", {"patient_name": line_patient.name, "patient_message": text}, parsed_intent
                    ),
                )
            return

        # ★予約を作る直前の検算。画面に出ていない枠が確定した事故
        #   （2026-09-07・本番DB #2572）を、ここで構造的に止める。
        #
        #   突き合わせる相手は **別の経路から取り直した値** でなければ意味がない。
        #   2026-09-08 まで、ここは picked を picked と比べていた（引数4つとも
        #   picked 由来）ので、常に一致し、防ぎたい食い違いを検出できなかった。
        #
        #   1. 提示そのものを draft から読み直し、選んだときの提示と同じか
        #   2. その提示の同じ番号の枠と、これから create_reservation へ渡す値が同じか
        current_offer = offered_slots.from_draft(prev_draft)
        mismatch = offered_slots.verify_pick(current_offer, picked)
        if not mismatch and not offered_slots.matches_slot(
            current_offer.at(int(picked["index"])),
            practitioner_id=int(picked["practitioner_id"]),
            start_iso=start_dt.isoformat(),
            end_iso=end_dt.isoformat(),
        ):
            mismatch = "これから作る枠が提示と違う"
        if mismatch:
            logger.error(
                "LINE autopilot picked slot mismatch (%s): picked=%s start=%s",
                mismatch,
                picked,
                start_dt.isoformat(),
            )
            await _handoff_autopilot_to_human(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                notification=f"LINE予約の枠が選択と一致せず中止（{mismatch}）: {line_patient.name}様",
            )
            return

        try:
            if not await _booked_by_this_event(db):
                assert_within_horizon(start_dt)
                await _assert_bookable_duration(
                    db,
                    prev_draft.get("menu_id"),
                    start_dt,
                    end_dt,
                    announced_at=parse_announced_at(current_offer.offered_at if current_offer else None),
                )
            await ensure_not_stopped(db, user_id)
            reservation = await create_reservation(
                db,
                ReservationCreate(
                    patient_id=line_patient.id,
                    practitioner_id=int(picked["practitioner_id"]),
                    menu_id=prev_draft.get("menu_id"),
                    color_id=await _autopilot_color_id(db, user_id, prev_draft, prev_draft.get("menu_id")),
                    start_time=start_dt,
                    end_time=end_dt,
                    channel="LINE",
                    notes="LINE AI秘書 候補選択確定",
                    source_ref=_line_reservation_source_ref(),
                ),
                reject_conflicts=True,
            )
        except BookingHorizonError:
            await _refuse_beyond_horizon(
                db,
                user_id=user_id,
                reply_token=reply_token,
                day=start_dt.astimezone(JST).date(),
                said={"time": start_dt.astimezone(JST).strftime("%H:%M")},
                request_id=user_state.get("request_id"),
            )
            return
        except SameDayLeadError:
            await _reoffer_after_lead_passed(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                start_dt=start_dt,
                end_dt=end_dt,
                practitioner_id=int(picked["practitioner_id"]),
                practitioner_name=await _practitioner_name_of(
                    db, picked.get("practitioner_id"), picked.get("practitioner_name")
                ),
                menu_name=prev_draft.get("menu_name"),
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        except HTTPException:
            await _reoffer_near_taken_slot(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                start_dt=start_dt,
                end_dt=end_dt,
                practitioner_id=int(picked["practitioner_id"]),
                practitioner_name=await _practitioner_name_of(
                    db, picked.get("practitioner_id"), picked.get("practitioner_name")
                ),
                menu_name=prev_draft.get("menu_name"),
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        except ValueError:
            await set_user_mode(db, user_id, "adjusting", user_state.get("request_id"))
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply("slot_taken", {"patient_message": text}, parsed_intent),
                )
            return

        request_id = user_state.get("request_id")
        if request_id:
            await update_request(
                db, request_id, line_user_id=user_id, status="confirmed", reservation_id=reservation.get("id")
            )
        practitioner_name = (
            await _practitioner_name_of(db, picked.get("practitioner_id"), picked.get("practitioner_name")) or "担当者"
        )
        await clear_user_draft(db, user_id)
        await remember_completed_booking(
            db,
            user_id,
            {
                "date": start_dt.strftime("%Y/%m/%d"),
                "start": start_dt.strftime("%H:%M"),
                "end": end_dt.strftime("%H:%M"),
                "practitioner": practitioner_name,
            },
        )
        await set_user_mode(db, user_id, "idle")
        await _remember_last_done(db, user_id, "booked", reservation.get("id"))
        if reply_token:
            confirmed = await _compose_autopilot_reply(
                "confirmed",
                {
                    **_done_context(
                        start_dt,
                        end_dt,
                        reservation.get("practitioner_name") or picked.get("practitioner_name"),
                        prev_draft.get("menu_name"),
                    ),
                    "patient_message": text,
                },
                parsed_intent,
            )
            await reply_to_line(reply_token, _with_one_person_note(confirmed, always=True, at_end=True))
        return

    if current_mode == "autopilot_date_confirm":
        pending = _parse_iso_date(prev_draft.get("autopilot_pending_date"))
        answer = await _read_answer(db, text, parsed_intent)
        kept = prev_draft.get(_ENTRY_KEPT_KEY)
        if kept and kept.get("choice") and (answer == confirmation.NO or (pending and answer == confirmation.YES)):
            # 2択の前で日時を言って、新しい予約として進んでいた（正解 Q13）。2択には戻さない。「いいえ」なら日だけを外す
            settled = _kept_on_first_day(kept, pending if answer == confirmation.YES else None)
            if entry_choice.has_wish(settled["fields"]):
                await _answer_entry_choice(
                    db, event=event, user_id=user_id, reply_token=reply_token, patient=line_patient,
                    choice=kept["choice"], kept=settled,
                )
                return
            kept = None
        if pending and answer == confirmation.YES and kept:
            # 日にちが決まった。続けて、どちらの予約の話かを聞く（正解 A68・Q19）
            await _ask_entry_choice(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                kept=_kept_on_first_day(kept, pending),
            )
            return
        if pending and answer == confirmation.YES:
            await _offer_booking_day(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                patient=line_patient,
                draft=prev_draft,
                target_date=pending,
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        if kept and (answer == confirmation.NO or not pending):
            # どちらの予約の話かは、まだ聞いていない。新しい予約の日時待ちにせず、次の文をはじめから読む
            await clear_user_draft(db, user_id)
            await set_user_mode(db, user_id, "idle")
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "ask_datetime",
                        {"patient_name": line_patient.name, "patient_message": text},
                        parsed_intent,
                    ),
                )
            return
        taken = (
            await _take_new_wish(
                db,
                user_id=user_id,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                mode=current_mode,
                draft=prev_draft,
            )
            if answer == confirmation.NO
            else None
        )
        if taken is not None:
            # 「いいえ、土曜の午後で」。聞き返しをやめ、新しい希望で下の予約の処理へ進む（P21 の A47）
            merged = await merge_user_draft(
                db, user_id, {_CONFIRM_UNCLEAR_KEY: 0}, user_state.get("request_id"), drop=("autopilot_pending_date",)
            )
            await set_user_mode(db, user_id, "idle", user_state.get("request_id"))
            parsed_intent = {**(parsed_intent or {}), "intent": "new"}
        elif answer == confirmation.NO or not pending:
            await _ask_for_another_slot(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                mode=current_mode,
                draft=prev_draft,
                text=text,
            )
            return
        else:
            await _reask_confirmation(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                request_id=user_state.get("request_id"),
                form="date",
                plan=_date_confirmation_plan(pending),
                shown={"date": pending.isoformat()},
            )
            return

    if current_mode == "adjusting":
        # 番号は「保存した候補」にだけ照合する。本文が番号だけのときに限る。
        # 以前は本文から最初の孤立した1桁を拾い、別の場所に保存された古い候補を
        # 引いていたため、画面に出ていない枠が確定した（2026-09-07 実機）。
        stored_offer = offered_slots.from_draft(prev_draft)
        picked_index = None
        if stored_offer:
            picked_index = offered_slots.selected_index(text)
            if picked_index is None:
                # 「19:30からお願いします」のような答え方も、保存した候補にだけ照合する
                picked_index = await _index_picked_by_time(
                    db, text, parsed_intent, stored_offer, menu_id=prev_draft.get("menu_id")
                )
        if stored_offer and picked_index is not None:
            candidate = stored_offer.at(picked_index)
            if candidate is None:
                await _reply_offer(
                    reply_token,
                    stored_offer,
                    await _compose_autopilot_reply(
                        "offer_alternatives",
                        {"alternatives": stored_offer.candidates, "vague": True, "patient_message": text},
                        parsed_intent,
                    ),
                )
                return
            await _confirm_picked_slot(
                db,
                user_id,
                reply_token,
                offer=stored_offer,
                index=picked_index,
                menu_name=prev_draft.get("menu_name"),
                request_id=user_state.get("request_id"),
            )
            return

        # 保存した候補に無い時刻・日を言われたら、その時刻・その日を調べ直す（正解 D4・D10・D9・E4）。
        # 以前は条件の変更として扱わず、同じ候補をそのまま出し直した（2026-09-28 実機）。
        offered_date = _parse_iso_date(stored_offer.candidates[0].get("date")) if stored_offer else None
        explicit_date = (
            _parse_iso_date((parsed_intent or {}).get("date")) if _day_said_in(text, parsed_intent) else None
        )
        requested_time = _parse_hhmm((parsed_intent or {}).get("time"))
        if undecided_away_from(parsed_intent, offered_date) and not _has_cancellation_intent(text):
            await _ask_which_day_in_period(
                db, user_id=user_id, reply_token=reply_token, request_id=user_state.get("request_id")
            )
            return
        if requested_time and not _has_cancellation_intent(text):
            await _offer_booking_near_time(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                patient=line_patient,
                draft=merged or prev_draft,
                target_date=explicit_date or offered_date or _parse_iso_date(prev_draft.get("date")) or now_jst().date(),
                desired_time=requested_time,
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        if explicit_date and explicit_date != offered_date and not _has_cancellation_intent(text):
            await _offer_booking_day(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                patient=line_patient,
                draft=merged or prev_draft,
                target_date=explicit_date,
                text=text,
                parsed_intent=parsed_intent,
            )
            return

        # 番号でも条件変更でもない返答。黙って落とさず、保存した候補を示し直す。
        #
        # 以前はここで request の alternatives を文面に並べていた。番号の照合先は
        # 保存した候補（autopilot_offer）なので、**画面に出る一覧と番号が指す一覧が
        # 別物**になりうる。#2572 と同じ形。提示そのものから出し直す。
        if (
            (parsed_intent or {}).get("intent") not in {"cancel", "change", "question"}
            and not _has_cancellation_intent(text)
            and not _has_change_intent(text)
        ):
            if stored_offer:
                await _reply_with_loop_guard(
                    db,
                    user_id,
                    reply_token,
                    "offer_alternatives",
                    {
                        "alternatives": stored_offer.candidates,
                        "vague": True,
                        "duration_minutes": (
                            stored_offer.duration_minutes or prev_draft.get("autopilot_offer_duration")
                        ),
                        "patient_message": text,
                    },
                    parsed_intent,
                    quick_items=offered_slots.quick_reply_items(stored_offer),
                )
                return
            # 出せる候補が無いのに adjusting へ留まると、何を答えても同じ返事に戻る。
            # カウンタを足さず、状態で前の段階へ戻す。
            await set_user_mode(db, user_id, "waiting_datetime", user_state.get("request_id"))
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "ask_datetime",
                        {"patient_name": line_patient.name, "patient_message": text},
                        parsed_intent,
                    ),
                )
            return

    if current_mode == "autopilot_cancel_select":
        candidates: list[Reservation] = []
        for raw_id in prev_draft.get("autopilot_cancel_candidate_ids") or []:
            found = await _find_owned_cancellable_reservation(db, line_patient.id, int(raw_id))
            if found:
                candidates.append(found)
        if not candidates:
            # 一覧の予約がどれも無くなっていた。今ある予約で選び直す。1件も無ければ、見つからないことと電話（正解 Q09）
            await clear_user_draft(db, user_id)
            await set_user_mode(db, user_id, "idle")
            await _start_cancel_flow(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
            )
            return

        # 「両方とも行きます」「どちらもキャンセルしません」。まとめて取り消す話ではない（Q06）
        keeps_all = (
            not _BUTTON_ANSWER.get()
            and _keeps_reservation(text)
            and not _cancels_this_part(text)
            and (
                (_names_all_reservations(text) and not cancel_scope_words.says_except(text))
                or len(_said_cancel_scope(text, candidates).keep) == len(candidates)
            )
        )
        selected = [] if keeps_all else _select_cancel_targets(text, candidates, parsed_intent)
        if selected:
            await _ask_to_cancel(db, user_id=user_id, reply_token=reply_token, reservations=selected)
            return

        if keeps_all or _declines_reservation_list(text):
            await _stop_procedure(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                mode=current_mode,
                reason="cancel_list_declined",
                lead=_CANCEL_NOT_DONE,
            )
            return

        # 選べなかった。推測せず、同じ一覧をもう一度出す。繰り返すなら人へ渡す。
        failures = int(prev_draft.get("autopilot_cancel_select_failures") or 0) + 1
        await merge_user_draft(db, user_id, {"autopilot_cancel_select_failures": failures})
        if failures >= 3:
            await _handoff_autopilot_to_human(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                notification=f"LINEキャンセル対象を選べず: {line_patient.name}様",
            )
            return
        if reply_token or _DEFERRED_REPLY_USER.get():
            await reply_text_with_quick_reply(
                reply_token,
                "恐れ入ります、どちらのご予約かを教えてください。\n"
                + _compose_cancel_selection_text(candidates),
                _build_cancel_selection_items(candidates),
            )
        return

    if current_mode == "autopilot_cancel_confirm":
        # いま出している確認で見せた予約（「両方」なら2件以上）と、見せた日時
        shown_starts = _cancel_question_shown(prev_draft)
        cancel_ids = list(shown_starts)
        # 消す側なので expected は渡さない。組み立てるには判定より前にDBを引く必要があり、
        # そこまでして「はい、9/4のを」を1往復短縮する価値より、慎重に倒す方を採る。
        asked = prev_draft.get("autopilot_cancel_asked") or {}
        answer = _answer_unless_price_open(
            _read_cancel_confirmation_answer(
                text, parsed_intent, sent_before_question=_sent_before_cancel_question(event, asked)
            )
        )
        waiting = [
            found
            for reservation_id in cancel_ids
            if (found := await _find_owned_cancellable_reservation(db, line_patient.id, reservation_id))
        ]
        if answer == confirmation.UNCLEAR and len(waiting) >= 2 and _answers_for_all_shown(text, waiting):
            answer = _answer_unless_price_open(
                _read_cancel_confirmation_answer(
                    cancel_scope_words.without_the_shown_ones(
                        text, {r.id: r.start_time.astimezone(JST) for r in waiting}, today=now_jst().date()
                    ),
                    parsed_intent,
                )
            )
        if waiting and _answers_an_earlier_cancel(event, asked, _cancel_question_id(cancel_ids)):
            # 前に見せた確認への答え。いまの確認を見てからの答えでだけ取り消す（Q35）
            await _ask_to_cancel(db, user_id=user_id, reply_token=reply_token, reservations=waiting, changed=True)
            return
        if (
            answer != confirmation.NO
            and not _BUTTON_ANSWER.get()
            and _names_all_reservations(text)
            and not _keeps_reservation(text)
            and not _refuses_cancel(text)
        ):
            # 1件の確認の途中の「両方キャンセルで」。まだ見せていない予約があれば、まとめて確認し直す（Q04・CD62）。
            # これからの予約が確認中の分だけなら、確認への答えとして読む（CD73）
            told = {*cancel_ids, *(asked.get("guided") or [])}
            upcoming = await _find_upcoming_reservations(db, line_patient.id)
            if any(reservation.id not in told for reservation in _named_all_targets(text, parsed_intent, upcoming)):
                await _ask_to_cancel(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    reservations=_named_all_targets(text, parsed_intent, upcoming),
                    changed=True,
                )
                return
        # 確認を出したあとに、院の側で動かされていたら、見せていない日時の予約を取り消さない（B1）
        moved = [r for r in waiting if shown_starts.get(r.id) and _reservation_stamp(r) != shown_starts[r.id]]
        if answer != confirmation.NO and (
            # 確認を出したあとに、取り込みのメールでホットペッパーの予約と分かったものは、取り消さずに案内する（CD61）
            any(is_hotpepper_booking(reservation) for reservation in waiting)
            or (answer == confirmation.YES and moved)
        ):
            if moved:
                _REPLY_ACK.set(
                    "\n".join(f"{shown_starts[r.id]}のご予約は、{_reservation_stamp(r)}に変わっております。" for r in moved)
                )
            await _ask_to_cancel(db, user_id=user_id, reply_token=reply_token, reservations=waiting, changed=True)
            return
        if answer == confirmation.YES and cancel_ids:
            cancelled = []
            refused: list[tuple[int, HTTPException]] = []
            try:
                await ensure_not_stopped(db, user_id)
                await ensure_still_own(db, line_patient.id, cancel_ids)
                await ensure_not_hotpepper(db, cancel_ids)
                for reservation_id in cancel_ids:
                    held = await held_slot(db, reservation_id)
                    try:
                        done = await transition_status(db, reservation_id, "CANCELLED")
                    except HTTPException as error:
                        # 確認のあいだに院の側で済み・無断キャンセルにされた予約。何も書かれていないので、残りは取り消す
                        refused.append((reservation_id, error))
                        continue
                    cancelled.append(
                        _done_context(
                            done.start_time, done.end_time, await _name_of_practitioner(db, done.practitioner_id)
                        )
                    )
                    await notify_slot_to_free(db, reservation_id, held)  # 取消と同じ commit に入れる（正解 N1）
                if refused and not cancelled:
                    raise refused[0][1]
                await db.commit()
            except ReservationHandedOverError:
                # 上で読んだあと、書く直前に別の患者さんの予約になった。まだ1件も書いていない
                await _stop_if_handed_over(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    patient_id=line_patient.id,
                    mode=current_mode,
                    draft=prev_draft,
                )
                return
            except HotpepperBookingError:
                # 上で読んだあと、書く直前に紐づいた。まだ1件も書いていないので、読み直して残りだけ確認し直す
                linked = [await db.get(Reservation, raw_id, populate_existing=True) for raw_id in cancel_ids]
                await _ask_to_cancel(
                    db, user_id=user_id, reply_token=reply_token, reservations=[r for r in linked if r], changed=True
                )
                return
            except HTTPException as error:
                await db.rollback()
                await set_user_mode(db, user_id, "autopilot_cancel_confirm")
                logger.warning("LINE autopilot cancellation failed: reservation_ids=%s detail=%s", cancel_ids, error.detail)
                if reply_token:
                    await reply_to_line(
                        reply_token,
                        await _compose_autopilot_reply(
                            "cancel_failed",
                            {"patient_message": text, "reason": str(error.detail)},
                            parsed_intent,
                        ),
                    )
                return
            await clear_user_draft(db, user_id)
            refused_ids = [reservation_id for reservation_id, _error in refused]
            if refused:
                # 取り消せなかった予約を黙って落とさない（Claude Code が決めたこと：決めが無いので、事実と電話の案内だけ）
                logger.warning("LINE autopilot cancellation partly failed: reservation_ids=%s", refused_ids)
                left = "、".join(str(shown_starts[raw_id]) for raw_id in refused_ids if shown_starts.get(raw_id))
                _say_before_reply(f"{left}のご予約は、お取り消しできませんでした。{_PHONE_GUIDANCE}")
            for reservation_id in (raw_id for raw_id in cancel_ids if raw_id not in refused_ids):
                await create_notification(
                    db,
                    "reservation_cancelled",
                    f"LINE予約キャンセル: {line_patient.name}様",
                    reservation_id,
                )
            await set_user_mode(db, user_id, "idle")
            await reset_autopilot_failures(db, user_id)
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "cancel_done",
                        {
                            "done_line": "、".join(done["done_line"] for done in cancelled),
                            "done_keep": [word for done in cancelled for word in done["done_keep"]],
                            "patient_message": text,
                        },
                        parsed_intent,
                    ),
                )
            return
        if answer == confirmation.NO:
            await _stop_procedure(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                mode=current_mode,
                reason="cancel_declined",
                lead=_CANCEL_NOT_DONE,
            )
            return

        # 読めなかった。取り消しは元に戻せないので、何を消そうとしているかを出し直す。
        targets = [found for raw_id in cancel_ids if (found := await db.get(Reservation, raw_id))]
        question_id = _cancel_question_id(target.id for target in targets) if targets else None
        if targets:
            # 出し直す確認のボタンは、いまの予約への答えとして受ける
            await merge_user_draft(
                db,
                user_id,
                _cancel_asked(targets, guided_ids=asked.get("guided") or [], changed=bool(asked.get("changed"))),
            )
            if _asks_to_cancel(text, parsed_intent) and _sent_before_cancel_question(event, asked):
                # 確認が届く前に続けて送られた依頼。分からない返事ではないので、数えずに確認を出し直す（正解 Q30）
                await _reply_plan(reply_token, "cancel", _cancel_confirmation_plan(targets), question_id)
                return
        await _reask_confirmation(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            text=text,
            parsed_intent=parsed_intent,
            form="cancel",
            plan=_cancel_confirmation_plan(targets) if targets else None,
            message="恐れ入ります、こちらのご予約をキャンセルしてよろしいでしょうか。",
            shown=_shown_reservation(targets[0]) if len(targets) == 1 else None,
            reservation_id=question_id,
        )
        return

    if current_mode == "autopilot_change_select":
        candidate_ids = set(prev_draft.get("autopilot_change_candidate_ids") or [])
        reservations = [
            reservation
            for reservation in await _find_upcoming_reservations(db, line_patient.id)
            if reservation.id in candidate_ids
        ]
        chosen = _select_cancel_targets(text, reservations, parsed_intent)
        # 選ぶ前・選ぶのと同じ文で言われた動かす先は、捨てずに覚えておく（正解 Q02）
        wish = (
            None
            if _BUTTON_ANSWER.get()
            else await _change_wish_with_conditions(
                db, text, parsed_intent, reservations, kept=prev_draft.get(_CHANGE_WISH_KEY)
            )
        )
        if len(chosen) == 1:
            if wish:
                await merge_user_draft(db, user_id, {_CHANGE_WISH_KEY: wish})
            await _begin_change_for(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                reservation=chosen[0],
                text=text,
            )
            return
        if reservations and _declines_reservation_list(text):
            await _stop_procedure(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                mode=current_mode,
                reason="change_list_declined",
            )
            return
        if reservations:
            # 選べず、新しい希望も読めない返事が続いたら、同じ一覧を出し続けずに案内する（正解 Q30）
            understood = _BUTTON_ANSWER.get() or (wish or None) != (prev_draft.get(_CHANGE_WISH_KEY) or None)
            unclear = 0 if understood else int(prev_draft.get(_CONFIRM_UNCLEAR_KEY) or 0) + 1
            if unclear >= _CONFIRM_UNCLEAR_LIMIT:
                await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: 0})
                await _handoff_autopilot_to_human(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    patient=line_patient,
                    text=text,
                    parsed_intent=parsed_intent,
                    notification=f"LINE変更対象を選べず: {line_patient.name}様",
                )
                return
            await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: unclear})
            await _start_change_selection(
                db, user_id=user_id, reply_token=reply_token, reservations=reservations, wish=wish
            )
            return
        # 一覧の予約がどれも無くなっていた。今ある予約で選び直す。1件も無ければ、見つからないことと電話（正解 Q09）
        await clear_user_draft(db, user_id)
        remaining = await _find_upcoming_reservations(db, line_patient.id)
        if remaining:
            await _start_change_from_entry(db, user_id=user_id, reply_token=reply_token, reservations=remaining)
            return
        await _reply_no_reservation_found(
            db, user_id=user_id, reply_token=reply_token, notification=f"LINE変更要確認: {line_patient.name}様"
        )
        return

    if current_mode in {"autopilot_change_datetime", "autopilot_change_confirm"} and not (
        current_mode == "autopilot_change_confirm"
        and confirmation.read_answer(text, parsed_intent) == confirmation.NO
    ):
        # 変更の話を始めたあとに、取り込みのメールでホットペッパーの予約と分かった。動かさずに案内する（正解 F14・CD61）
        changing_id = prev_draft.get("autopilot_change_reservation_id")
        changing = await _find_owned_cancellable_reservation(db, line_patient.id, int(changing_id)) if changing_id else None
        if is_hotpepper_booking(changing):
            await _guide_hotpepper_booking(db, user_id=user_id, reply_token=reply_token, reservations=[changing])
            return

    if current_mode == "autopilot_change_datetime":
        reservation_id = prev_draft.get("autopilot_change_reservation_id")
        reservation = await db.get(Reservation, int(reservation_id)) if reservation_id else None
        if reservation is not None and reservation.status in _GONE_STATUSES:
            await _reply_reservation_gone(db, user_id=user_id, reply_token=reply_token, reservation=reservation)
            return
        parsed = await _parse_said(text, db=db, patient=line_patient, profile_name=display_name, previous=prev_draft)
        if not reservation:
            await clear_user_draft(db, user_id)
            await set_user_mode(db, user_id, "idle")
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply("change_target_missing", {"patient_message": text}, parsed),
                )
            return
        # 「何分ほどずらしますか？」と聞いた向きは、次の1通だけ使う（Claude Code が決めたこと）。ほかの話をはさんだあとの
        # 「30分で」（施術時間のことがある）を、ずらす量に読まないため
        shift_asked = prev_draft.get(_SHIFT_ASKED_KEY)
        if shift_asked:
            prev_draft = await merge_user_draft(db, user_id, {}, drop=(_SHIFT_ASKED_KEY,))
        # ずらす話（「やっぱり30分遅らせたい」F9）。量が無ければ何分かを聞く。何分かを聞いたあとの量だけの返事
        # （「30分です」）は、聞いた向きでずらす量に読む。量が1つに決まらなければ、もう一度聞く
        after_late_notice = prev_draft.get("autopilot_change_opened_by") == "late_notice"
        shift = None if after_late_notice and _reports_earlier_arrival(text) else _shift_request_minutes(text)
        if not shift and shift_asked in {"later", "earlier"} and not _BUTTON_ANSWER.get():
            amount = _bare_shift_amount(text)
            if amount:
                shift = -amount if shift_asked == "earlier" else amount
            elif _shift_amount_unclear(text):
                await _ask_shift_minutes(db, user_id=user_id, reply_token=reply_token, direction=shift_asked)
                return
        if not shift and not parsed.get("date") and not parsed.get("time") and not _BUTTON_ANSWER.get():
            direction = _shift_word_without_amount(text)
            if direction:
                said_beside = await _said_beside_shift(
                    db, text=text, parsed=parsed, shift=None, current_minutes=_reservation_minutes(reservation)
                )
                await _ask_shift_minutes(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    direction=direction,
                    kept={**(prev_draft.get(_SHIFT_BESIDE_KEY) or {}), **said_beside},
                )
                return
        requested_practitioner = None
        if _may_name_practitioner(text, parsed):
            requested_practitioner = await _extract_requested_practitioner(db, text, parsed)
        # 遅刻の連絡への案内のあと、何も望んでいない返事（「了解です」「急ぎます」「遅らせなくて大丈夫です」）は、
        # ただの連絡として終える。日時を聞き返し続けない（オーナー 2026-10-07：ちょっとした遅れはただの事務連絡）。
        # ずらす話（F9）・もっと早く遅く（A27）・施術時間（A14・A17・A59）・別の担当（A20）は、変更の希望なので終えない
        if (
            after_late_notice
            and not shift
            and not parsed.get("date")
            and not parsed.get("time")
            and not (_has_change_intent(text) and not _DECLINES_CHANGE.search(text or ""))
            and not _relative_words_direction(text)
            and not _wishes_treatment_minutes(text)
            and (
                requested_practitioner is None
                or requested_practitioner.id == reservation.practitioner_id
                or _PASS_ON_WORDS.search(text or "")
            )
        ):
            await reset_user_conversation(db, user_id, reason="late_notice_acknowledged")
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _polished_from_plan(ReplyPlan(facts=["承知いたしました。お気をつけてお越しください。"])),
                )
            return

        # 提示中の候補への返事（番号・時刻・ボタン）は、保存した候補にだけ照合する（正解 D8）。
        stored_offer = offered_slots.from_draft(prev_draft)
        if stored_offer:
            picked_index = offered_slots.selected_index(text)
            if picked_index is None:
                asked_so_far = change_draft.from_draft(prev_draft, reservation.id)
                picked_index = await _index_picked_by_time(
                    db,
                    text,
                    parsed,
                    stored_offer,
                    menu_id=(
                        asked_so_far.menu_id if asked_so_far.menu_kind or asked_so_far.menu_id else reservation.menu_id
                    ),
                    current_practitioner_id=reservation.practitioner_id,
                )
            if picked_index is not None and await _confirm_change_pick(
                db, user_id, reply_token, reservation=reservation, offer=stored_offer, index=picked_index
            ):
                return
        # 取れなかった変更先（F13 の起点）。今日が取れなかったあとの別の日・「今日は無理です」は、受け口
        # （_handle_changed_today_refusal）が先に受けている
        wanted = _wanted_from(prev_draft)
        # 本人が言った施術時間（正解 F6・F10）。言っていなければ、ここまでに頼まれた長さ（無ければ今の予約の長さ）のまま
        stated_minutes = None if shift else _requested_change_minutes(
            text,
            parsed,
            reservation,
            # 遅刻の案内のあとの「半分で」は、施術時間の半分（正解 A17）
            asked=prev_draft.get(_CHANGE_ASKED_KEY)
            or ("duration" if after_late_notice and _wishes_treatment_minutes(text) else None),
        )
        if over_limit and stated_minutes and stated_minutes > over_limit.longest.minutes:
            stated_minutes = None  # 読み直した AI が、伝え済みの上限超えの分数を返しても使わない
        # この1通で言われた担当・施術時間・メニューを、ここまでに頼まれた内容へ足す。言われなかったところは残す
        # （正解 原則1・D8・F2・F13・CD54）。ずらす文（F9）は、下の _propose_shifted_change が足す
        said, told = change_draft.from_draft(prev_draft, reservation.id), set()
        had_named = said.practitioner_id is not None
        if not shift:
            said, told = await _take_in_change_wishes(
                db,
                user_id=user_id,
                reservation=reservation,
                draft=prev_draft,
                text=text,
                parsed=parsed,
                named=requested_practitioner,
                stated_minutes=stated_minutes,
            )
            entry_kind = (_ENTRY_ANSWER.get() or {}).get("menu_kind")
            if entry_kind and "menu" not in told:
                # ［予約を変更する］を選ぶ前に、日時などと一緒に言っていたメニュー（正解 F7・Q14）
                with_menu = await _said_with_menu_wish(
                    db,
                    reservation,
                    said,
                    kind=entry_kind,
                    menu=None,
                    minutes=said.effective_minutes or _reservation_minutes(reservation),
                )
                if with_menu is not None and with_menu != said:
                    said, told = with_menu, told | {"menu"}
                    await _save_change_said(db, user_id, said)
            prev_draft = {**prev_draft, **said.to_draft()}
        # 「土曜の午後で」：日といっしょに時間帯を言われたら、覚えていた時刻ではなく、その時間帯で探す（P34・P35 の A53）
        names_part_of_day = _has_vague_time_period(text) or build_slot_filters(parsed.get("constraints")).has_condition
        if said.time and prev_draft.get(_CHANGE_ASKS_DAY_KEY) and names_part_of_day and not parsed.get("time"):
            said = replace(said, time=None)
            await _save_change_said(db, user_id, said)
            prev_draft = {**prev_draft, **said.to_draft()}
        contents = await _change_contents(db, said)
        # 何日に変更するかを聞いたあとの、日だけの返事（A99 のあと）。候補は勝手に出さず、何時からかを聞く（正解 A98・D19）
        if prev_draft.get(_CHANGE_ASKS_DAY_KEY) is True and not names_part_of_day and not _BUTTON_ANSWER.get():
            answered_day = _parse_iso_date(parsed.get("date"))
            if answered_day is not None and answered_day != now_jst().date() and not parsed.get("time"):
                await _turn_change_to_another_day(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    reservation=reservation,
                    text=text,
                    new_day=answered_day,
                    # 日にちより先に時刻を言われていたら、その時刻（CD82）
                    new_time=_parse_hhmm(said.time),
                    preferred_practitioner_id=said.practitioner_id,
                    apologize=False,
                )
                return
        # 「30分遅らせたい」「1時間早めたい」は開始をずらす。施術時間・担当は、言われなければそのまま（正解 F9・Q14）
        if shift:
            await merge_user_draft(db, user_id, {}, drop=(_SHIFT_ASKED_KEY, _SHIFT_BESIDE_KEY))
            await _propose_shifted_change(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                shift=shift,
                text=text,
                parsed=parsed,
                kept={
                    "practitioner_id": contents["preferred_practitioner_id"],
                    "minutes": contents["duration_minutes"],
                    "menu": _menu_change_draft(contents["menu_change"]),
                    **(prev_draft.get(_SHIFT_BESIDE_KEY) or {}),
                },
            )
            return
        # 候補を見せたあとの「もっと遅い時間」は、見せた候補の先を出す（正解 Q39）。まだ見せていなければ下のはじめの探し方
        if await _offer_change_beyond_shown(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            draft=prev_draft,
            direction=_relative_change_direction(text, parsed),
            text=text,
            parsed=parsed,
            preferred_practitioner_id=requested_practitioner.id if requested_practitioner else None,
        ):
            return
        if await _offer_relative_or_period_change(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            text=text,
            parsed=parsed,
            said=said,
        ):
            return
        if parsed.get("date_undecided"):
            await _ask_which_day_in_period(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                said=_said_besides_day(
                    wished_time=parsed.get("time"),
                    window=_said_time_window(text) or _stated_time_range(parsed) or said.window,
                ),
            )
            return
        # 担当を頼んでいない人の「どなたでも」「担当は今のままで」だけの返事（A71）。候補を出しているときの「担当は今のままで」は、
        # 今の担当の枠だけにして出し直す（下の _continue_change_with_wishes）
        if (
            not had_named
            and not parsed.get("date")
            and not parsed.get("time")
            and (
                (told == {"released"} and not stored_offer)
                or (not told and await _anyone_will_do(db, text, parsed, reservation, said))
            )
            and await _reshow_change_question(
                db, user_id=user_id, reply_token=reply_token, reservation=reservation, text=text
            )
        ):
            return
        # 休診日と伝えたすぐあと・何日かを聞いたすぐあと。日にちが決まるまでは、時刻も内容も覚えて日にちを聞く（CD82・E4）
        if (said.closed_day or prev_draft.get(_CHANGE_ASKS_DAY_KEY)) and not parsed.get("date"):
            if parsed.get("time"):
                said = replace(said, time=str(parsed["time"])[:5])
            if parsed.get("time") or told:
                await _ask_change_day_again(db, user_id=user_id, reply_token=reply_token, said=said)
                return
        # 「何分なら」「できるだけ長く」「延長できますか」には、何分かを聞き返さず、空きから答える（正解 D22）。
        # 何分にするかを聞いたあとなら、「空いてる時間あるか聞いてる」「できるだけ」「短くてもいい」もその答え
        if (
            not stated_minutes
            and not parsed.get("time")
            and not _BUTTON_ANSWER.get()
            and not shorten_offer.is_price_topic(text)
            and not _has_cancellation_intent(text)
            and (
                shorten_offer.asks_longest(text)
                or _extends_own_booking(text)
                or (
                    prev_draft.get(_CHANGE_ASKED_KEY) == "duration"
                    and wanted is None
                    and (
                        _ASKS_ABOUT_OPENINGS.search(text or "")
                        or _AS_MUCH_AS_POSSIBLE.search(text or "")
                        or shorten_offer.short_wording(text)
                        or build_slot_filters((parsed or {}).get("constraints")).duration_flexible
                    )
                )
            )
            and await _answer_longest_for_change(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                draft=prev_draft,
                contents=contents,
                wanted=wanted,
                text=text,
                parsed=parsed,
            )
        ):
            return
        # 変更先が取れなかったと伝えたあと（その近くの枠を出したあとも）の「30分でもだめですか？」「短い時間でも」は、
        # 取れなかった変更先を起点に、日時と施術時間をまとめて変える確認にする（正解 F13・CD53・CD54）。
        # 取れなかった話が無いとき（「もっと早く」から出した候補・日時を聞いている途中）は、今までどおり
        # 今の予約の施術時間だけを変える（正解 F6・原則2）
        if (
            wanted is not None
            and not parsed.get("date")
            and not parsed.get("time")
            and "released" not in told
            and (requested_practitioner is None or requested_practitioner.id == wanted.get("practitioner_id"))
            and (
                stated_minutes
                or shorten_offer.short_wording(text)
                or build_slot_filters((parsed or {}).get("constraints")).duration_flexible
            )
            and await _offer_change_shorter(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                wanted=wanted,
                text=text,
                stated_minutes=contents["duration_minutes"] if stated_minutes else None,
                menu_change=contents["menu_change"],
            )
        ):
            return
        if not parsed.get("date") and not parsed.get("time"):
            # 断ったあとは今の予約を見せて聞いている。頼まれていたのと同じメニューをもう一度言われても、今の予約から見れば変更
            # （told は、頼まれていた内容との違いだけ）
            back_to_current = (
                wanted is not None and not stored_offer and not prev_draft.get(_CHANGE_ASKED_DAY_KEY)
            )
            if (told or back_to_current) and await _continue_change_with_wishes(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                draft=prev_draft,
                said=said,
                told=told,
                text=text,
                parsed=parsed,
                named=requested_practitioner,
                stated_minutes=stated_minutes,
            ):
                return
            asked = prev_draft.get(_CHANGE_ASKED_KEY)
            if _wants_another_length(text) and await _ask_change_minutes(
                db, user_id=user_id, reply_token=reply_token, reservation=reservation, contents=contents
            ):
                return
            if asked == "duration":
                if reply_token:
                    await reply_to_line(reply_token, await _polished_from_plan(_change_duration_question_plan()))
                return
            # 変更先が取れなかったと伝えたあとの「2番で」。候補は出していないので番号と読まず、日時を聞き直す（正誤表 P31 の A28）
            number_without_offer = wanted is not None and offered_slots.selected_index(text) is not None
            if asked in {"what", "menu", "practitioner"} and not number_without_offer:
                # 読めなかった。どこを変えるかを聞き直す（予約はそのまま）
                await _ask_change_item(db, user_id=user_id, reply_token=reply_token, reservation=reservation)
                return
        if parsed.get("date") and not parsed.get("time"):
            target_date = _parse_iso_date(parsed["date"])
            # 時刻も決まっているとき（取れなかった時刻の近くの候補を出している・日にちより先に時刻を言われていた）は、その時刻で
            # 調べて確認へ進む（正誤表 P30 の A06・CD82）。空きの質問（「20日は空いてますか」）は、その日の候補（A35）
            kept_time = said.time or ((wanted or {}).get("time") if stored_offer and not said.window else None)
            if target_date and kept_time and not _ASKS_ABOUT_OPENINGS.search(text or ""):
                parsed = {**parsed, "time": kept_time}
            elif target_date:
                if not await _offer_change_day(
                    db,
                    reservation=reservation,
                    target_date=target_date,
                    user_id=user_id,
                    reply_token=reply_token,
                    patient_message=text,
                    **contents,
                    **_asked_window(reservation, said),
                ):
                    await _reply_no_change_slot_that_day(
                        db, user_id=user_id, reply_token=reply_token, reservation=reservation, target_date=target_date
                    )
                return
        if parsed.get("time") and not parsed.get("date"):
            # 日付を言っていない返事では、話している日を動かさない（正解 E4）。提示中の候補の日、取れなかった変更先の日
            # （CD13）、どちらも無ければ今の予約の日
            # おわびのあとで聞いた日があれば、その日（CD53）
            asked_day = _parse_iso_date(prev_draft.get(_CHANGE_ASKED_DAY_KEY))
            discussed = (
                (asked_day.isoformat() if asked_day and asked_day >= now_jst().date() else None)
                or (stored_offer.candidates[0].get("date") if stored_offer else None)
                or (wanted or {}).get("date")
                or reservation.start_time.astimezone(JST).date().isoformat()
            )
            parsed = {**parsed, "date": discussed}
        if not parsed.get("date") or not parsed.get("time"):
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "ask_datetime",
                        {
                            "patient_name": line_patient.name,
                            "patient_message": text,
                            "purpose": "予約変更",
                            # 聞くのは日時だけ。施術時間・担当・メニューは、頼まれたまま（無ければ今の予約のまま）
                            "missing_fields": [key for key in ("date", "time") if not parsed.get(key)],
                        },
                        parsed,
                    ),
                )
            return
        await _complete_autopilot_reschedule(
            db,
            reservation=reservation,
            desired_date=parsed["date"],
            desired_time=parsed["time"],
            user_id=user_id,
            reply_token=reply_token,
            patient_message=text,
            **contents,
        )
        return

    if current_mode == "autopilot_change_confirm":
        reservation_id = prev_draft.get("autopilot_change_reservation_id")
        start_time_iso = prev_draft.get("autopilot_change_start_time_iso")
        end_time_iso = prev_draft.get("autopilot_change_end_time_iso")
        practitioner_id = prev_draft.get("autopilot_change_practitioner_id")
        change_start = _parse_iso_datetime(start_time_iso)
        change_end = _parse_iso_datetime(end_time_iso)
        # 今の予約と同じ内容だと伝えて「このままでよろしいですか」と聞いている（正解 F8）
        keeping = bool(prev_draft.get("autopilot_change_same"))
        target = await db.get(Reservation, int(reservation_id)) if reservation_id else None
        if target is not None and target.status in _GONE_STATUSES:
            await _reply_reservation_gone(db, user_id=user_id, reply_token=reply_token, reservation=target)
            return
        pending_menu = await _pending_menu_change(db, prev_draft)
        shown_change = await _change_being_confirmed(db, prev_draft, target)
        # 確認と違う日時・時間帯・分数・メニューを言われたら、今の変更に足して確認し直す（正誤表 P34・D8・D13）。
        # 「いいえ、17時で」も同じ（P34 の A47）。扱えないときは「はい」と読まず、同じ確認を出し直す
        change_wishes = (
            {}
            if _BUTTON_ANSWER.get() or target is None or target.status in {"CANCELLED", "REJECTED", "EXPIRED"}
            else await _wishes_unlike_shown(db, text, parsed_intent, shown_change)
        )
        # 頼んだ担当の取り下げ（「どなたでも」「担当は今のままで」）は、今の担当に戻して確認し直す（P34 の A71・CD57）
        kept_said = change_draft.from_draft(prev_draft, target.id) if target is not None else None
        # 「どなたでも」か「担当は今のままで」と言われた（別の担当を名指ししていない）
        keeps_current = bool(
            shown_change
            and target is not None
            and not _BUTTON_ANSWER.get()
            and "practitioner" not in change_wishes
            and target.status not in _GONE_STATUSES
            and (
                change_draft.asks_for_the_current_practitioner(text)
                or await _anyone_will_do(db, text, parsed_intent, target, kept_said)
            )
        )
        shows_current = target is not None and (keeping or practitioner_id == target.practitioner_id)
        released = (
            keeps_current
            and not shows_current
            and (kept_said.practitioner_id is not None or change_draft.asks_for_the_current_practitioner(text))
        )
        if (change_wishes or released) and await _propose_restated_change(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=target,
            draft=prev_draft,
            text=text,
            shown=shown_change,
            wishes=change_wishes,
            released=released,
        ):
            return
        answer = confirmation.UNCLEAR if change_wishes else await _read_answer(
            db,
            text,
            parsed_intent,
            kind=confirmation.KEEP if keeping else confirmation.CHANGE,
            expected=(
                confirmation.expected_slot(change_start.date().isoformat(), change_start.strftime("%H:%M"))
                if change_start
                else None
            ),
            confirming_number=(prev_draft.get("autopilot_change_picked") or {}).get("index"),
        )
        # 担当を頼んでいない人の「どなたでも」は、意味の分かる返事。担当は今のままと伝え、同じ確認を出し直す（P34 の A71・Q30）
        understood = answer == confirmation.UNCLEAR and keeps_current and not change_wishes
        if understood and shows_current:
            _say_before_reply(await _say_practitioner_kept(db, target, text))
        if answer == confirmation.NO:
            if target is not None:
                # 予約はそのままにして、どこを変えるかを聞く（正解 F7・F8）。
                # 以前は会話の記録ごと消して日時を聞き直しており、ボタンの「いいえ」は
                # AIに「やめる」と読まれて手続きごと終わっていた（2026-10-07 実機）
                # 断られた内容は、ここまでに頼まれた担当・施術時間・メニューごと捨てる（P34 の A02・A04）
                await merge_user_draft(db, user_id, {}, drop=(change_draft.KEY,))
                await _ask_change_item(
                    db, user_id=user_id, reply_token=reply_token, reservation=target, lead="承知いたしました。"
                )
                return
            await clear_user_draft(db, user_id)
            await set_user_mode(db, user_id, "autopilot_change_datetime")
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply("change_aborted", {"patient_message": text}, parsed_intent),
                )
            return
        if (
            answer == confirmation.YES
            and target is not None
            and await _reconfirm_change_if_staff_edited(
                db, user_id=user_id, reply_token=reply_token, reservation=target, draft=prev_draft, text=text
            )
        ):
            # 確認を出したあとに、院の側がその予約を変えていた。黙って上書きせず、今の予約を伝えて確認し直した（B1）
            return
        if keeping:
            if answer == confirmation.YES:
                # 何も変えない。予約に手を付けない（備考も足さない）
                await clear_user_draft(db, user_id)
                await set_user_mode(db, user_id, "idle")
                if reply_token:
                    await reply_to_line(
                        reply_token,
                        await _polished_from_plan(
                            ReplyPlan(facts=["承知いたしました。ご予約はこのままで承っております。"], keep=["このまま"])
                        ),
                    )
                return
            await _reask_confirmation(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                form="change",
                # 今の予約の日時・担当・メニューを出し直す（最初の確認と同じ骨格・正解 F8・D13）
                plan=await _same_change_plan(db, target) if target is not None else None,
                message="恐れ入ります、今のご予約のままでよろしいでしょうか。",
                shown=shown_change,
                understood=understood,
            )
            return
        if answer != confirmation.YES or not all([reservation_id, start_time_iso, end_time_iso, practitioner_id]):
            # 既存の予約を動かす場面。読めない返事で実行しない。最初の確認と同じ骨格（元の日時・新しい日時・担当・メニュー）を出し直す
            await _reask_confirmation(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                form="change",
                plan=(
                    await _change_confirmation_plan(
                        db,
                        reservation=target,
                        start_dt=change_start,
                        end_dt=change_end,
                        practitioner_name=await _practitioner_name_of(
                            db, practitioner_id, prev_draft.get("autopilot_change_practitioner_name")
                        ),
                        menu_change=pending_menu,
                        fit=bool(prev_draft.get("autopilot_change_fit")),
                    )
                    if change_start and change_end
                    else None
                ),
                message="恐れ入ります、こちらの日時へご変更してよろしいでしょうか。",
                shown=shown_change,
                understood=understood,
            )
            return
        # 候補から選ばれた変更なら、動かす直前に、提示そのものと突き合わせる（正解 D8）
        picked = prev_draft.get("autopilot_change_picked")
        if isinstance(picked, dict):
            current_offer = offered_slots.from_draft(prev_draft)
            mismatch = offered_slots.verify_pick(current_offer, picked)
            if not mismatch and not offered_slots.matches_slot(
                current_offer.at(int(picked["index"])),
                practitioner_id=int(practitioner_id),
                start_iso=change_start.isoformat() if change_start else "",
                end_iso=change_end.isoformat() if change_end else "",
            ):
                mismatch = "これから動かす枠が提示と違う"
            if mismatch:
                logger.error("LINE autopilot change mismatch (%s): picked=%s", mismatch, picked)
                await _handoff_autopilot_to_human(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    patient=line_patient,
                    text=text,
                    parsed_intent=parsed_intent,
                    notification=f"LINE予約変更の枠が選択と一致せず中止（{mismatch}）: {line_patient.name}様",
                )
                return
        menu_change = pending_menu
        patient_id = line_patient.id
        # どこで失敗したかで、答えを分ける（read＝控えを読む・move＝予約を動かす・menu＝メニューの切り替え）
        step, moved = "read", False
        start_dt = end_dt = None
        try:
            start_dt = datetime.fromisoformat(start_time_iso)
            end_dt = datetime.fromisoformat(end_time_iso)
            # 時刻・担当が変わるときだけ動かす（メニューだけの変更で「予約変更」の記録を足さない）
            time_changed = target is None or not (
                start_dt == target.start_time
                and end_dt == target.end_time
                and int(practitioner_id) == target.practitioner_id
            )
            await ensure_not_stopped(db, user_id)
            asked_start = _parse_iso_datetime(prev_draft.get("autopilot_change_original_start_iso"))
            # 同じ「はい」の処理をやり直しているとき（1回目に日時だけ動いた）は、日時はもう変わっている
            moved = not time_changed and asked_start is not None and asked_start != start_dt
            if time_changed:
                assert_within_horizon(start_dt, unchanged_from=target.start_time if target is not None else None)
                if target is not None:
                    # 今日の予約の変更：開始がすでに過ぎていたら動かさない。前倒しは、案内から15分あったかも見る（CD31・CD33）
                    assert_change_allowed_at_confirm(
                        start_dt,
                        target.start_time.astimezone(JST),
                        now_jst(),
                        parse_announced_at(prev_draft.get("autopilot_change_announced_at")),
                    )
                    # 確認の間に、動かし先と重なる別のご自身の予約が入った（電話など）。reschedule_reservation は担当の空き
                    # だけを見るので、ここで止める。二重の予約にせず、今のご予約はそのまま、重ならない候補を出す
                    own_booking = await _own_booking_notice(
                        db, patient_id, start_dt, end_dt, moving_reservation_id=target.id
                    )
                    if own_booking:
                        _say_before_reply("恐れ入ります、今のご予約はそのままで、まだご変更はしておりません。")
                        wanted_start = start_dt.astimezone(JST)
                        await _offer_change_beside_own_booking(
                            db,
                            user_id=user_id,
                            reply_token=reply_token,
                            reservation=target,
                            own_booking=own_booking,
                            target_date=wanted_start.date(),
                            desired_time=wanted_start.time().replace(second=0, microsecond=0),
                            practitioner_id=int(practitioner_id),
                            only_preferred=(
                                int(practitioner_id) != target.practitioner_id
                                or (await _change_said(db, user_id, target)).practitioner_id == int(practitioner_id)
                            ),
                            duration_minutes=int((end_dt - start_dt).total_seconds() // 60),
                            menu_change=menu_change,
                            patient_message=text,
                        )
                        return
                step = "move"
                await reschedule_reservation(
                    db, int(reservation_id), start_dt, end_dt, int(practitioner_id), enforce_practitioner_stops=True,
                    changed_by_line=True,
                    moving_from=(target.start_time, target.end_time, target.practitioner_id) if target is not None else None,
                    patient_id=patient_id,
                )
                moved = True
            if menu_change and not await _menu_change_applied(db, target, menu_change):
                step = "menu"
                await _apply_confirmed_menu_change(db, int(reservation_id), menu_change, patient_id=patient_id)
        except ReservationHandedOverError:
            # 上で読んだあと、書く直前に別の患者さんの予約になった
            await _stop_if_handed_over(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient_id=patient_id,
                mode=current_mode,
                draft=prev_draft,
            )
            return
        except BookingHorizonError:
            await _refuse_beyond_horizon(
                db,
                user_id=user_id,
                reply_token=reply_token,
                day=start_dt.astimezone(JST).date(),
                reservation=target,
                said=_said_besides_day(
                    wished_time=start_dt.astimezone(JST).strftime("%H:%M"),
                    minutes=int((end_dt - start_dt).total_seconds() // 60),
                    menu_change=menu_change,
                ),
            )
            return
        except SameDayLeadError:
            # 動かし先の開始が過ぎた・近すぎた。予約は今のまま。新しい最早から案内し直す（CD29・CD33）
            await _reoffer_change_after_lead_passed(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation_id=int(reservation_id),
                patient_id=patient_id,
                wanted_start=start_dt.astimezone(JST),
                duration_minutes=int((end_dt - start_dt).total_seconds() // 60),
                practitioner_id=int(practitioner_id),
                menu_change=menu_change,
                text=text,
            )
            return
        except HotpepperBookingError:
            # 上で読んだあと、書く直前にホットペッパーの予約と分かった（正解 F14・CD61）
            linked = await db.get(Reservation, int(reservation_id), populate_existing=True)
            await _guide_hotpepper_booking(db, user_id=user_id, reply_token=reply_token, reservations=[linked])
            return
        except Exception as error:
            # 予約は動かさない。枠が取れなかったのなら、近い候補を出す（原則1・D14・D15）。ほかの誤りは受信箱がやり直すが、
            # 日時がもう動いたあとは待たせず、動いたことを伝える（D9）
            if not isinstance(error, (HTTPException, ValueError)):
                if step != "menu" or not moved or isinstance(error, StoppedWhileAnswering):
                    raise
                logger.exception("LINE autopilot change: menu switch failed after the move")
                await db.rollback()
            await _answer_change_not_done(
                db,
                error=error,
                step=step,
                moved=moved,
                user_id=user_id,
                reply_token=reply_token,
                # 動かす処理が取り消し（rollback）をしたあとは、読み込み済みの患者さんの値が使えない。読み直して渡す
                patient=await db.get(Patient, patient_id) or line_patient,
                reservation_id=int(reservation_id),
                practitioner_id=int(practitioner_id),
                start_dt=start_dt,
                end_dt=end_dt,
                menu_change=menu_change,
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        await clear_user_draft(db, user_id)
        await remember_completed_booking(
            db,
            user_id,
            {
                "date": start_dt.strftime("%Y/%m/%d"),
                "start": start_dt.strftime("%H:%M"),
                "end": end_dt.strftime("%H:%M"),
                "practitioner": prev_draft.get("autopilot_change_practitioner_name") or "担当者",
            },
        )
        await set_user_mode(db, user_id, "idle")
        # 次の1通の「16時で」は、いま変えた予約の続き（正解 IN45・Q21）
        await set_context_value(db, user_id, _JUST_CHANGED_KEY, now_jst().isoformat())
        await _remember_last_done(db, user_id, "changed", int(reservation_id))
        if reply_token:
            new_menu = None
            if menu_change:
                new_menu = menu_change["menu"].name if menu_change.get("menu") else _CONSULT_MENU_LABEL
            done = {
                **_done_context(
                    start_dt,
                    end_dt,
                    prev_draft.get("autopilot_change_practitioner_name")
                    or await _name_of_practitioner(db, practitioner_id),
                    new_menu,
                ),
                "patient_message": text,
            }
            changed = await _compose_autopilot_reply("change_done", done, parsed_intent)
            await reply_to_line(reply_token, _with_one_person_note(changed, always=True, at_end=True))
        return

    if current_mode == "autopilot_confirm_usual":
        preset = await _get_patient_default_preset(db, line_patient)
        if not preset:
            await set_user_mode(db, user_id, "waiting_menu")
            if reply_token:
                quick_items = await _build_menu_quick_reply_items(db, line_user_id=user_id, patient=line_patient)
                await reply_text_with_quick_reply(
                    reply_token,
                    await _compose_autopilot_reply("ask_menu", {"patient_message": text}, parsed_intent),
                    quick_items,
                )
            return
        # 「いつものでよろしいですか」に別のメニューを言われた（言い方が違ってもよい）。
        # いつものではなく、そのメニューで進む。以前は聞き直していた（正解 C13・オーナー 2026-10-07）
        other_menu = await _menu_named_by_patient(db, text, parsed_intent, current_menu_id=preset["menu_id"])
        taken = None
        # 確認しているのはメニューであって枠ではない。同じ文に日時が入っていても
        # 「別の希望」とは読まない（下でその日時を拾う）。
        usual_answer = None if other_menu else await _read_answer(
            db,
            text,
            parsed_intent,
            kind=confirmation.USUAL,
            shown_practitioner=prev_draft.get("practitioner_name") or preset.get("practitioner_name"),
        )
        # 時間帯の言い方（「土曜の午後でお願いします」）は、いつもの を聞き直さずに候補を出す（P11 の A11）
        says_period = _has_vague_time_period(text) and not _mentions_clock_time(text)
        if usual_answer == confirmation.NO or (usual_answer == confirmation.UNCLEAR and says_period):
            taken = await _take_new_wish(
                db,
                user_id=user_id,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                mode=current_mode,
                draft=prev_draft,
            )
        if other_menu is not None:
            merged = await _merge_autopilot_slots(
                db,
                user_id=user_id,
                text=text,
                patient=line_patient,
                previous=prev_draft,
                parsed={**(parsed_intent or {}), "menu_name": other_menu.name},
            )
            await set_user_mode(db, user_id, "idle")
            # メニューの質問への答え。予約の変更・質問として読まない（「メニューを変更したい」の「変更」など）
            parsed_intent = {**(parsed_intent or {}), "intent": "new"}
        elif taken is not None:
            # 「いいえ、土曜の午後で」。断られたのは日時・担当・施術時間で、メニューではない。いつもの のほかの項目は残して
            # 新しい希望で進む。メニューのボタンは出さない（正解 Q40・CD07・P11 の A47）
            merged, new_wishes = taken
            if not new_wishes.keys() & {"menu", "menu_kind"}:
                merged = await _accept_usual(db, user_id=user_id, draft=merged, preset=preset)
            await set_user_mode(db, user_id, "idle")
            parsed_intent = {**(parsed_intent or {}), "intent": "new"}
        elif usual_answer == confirmation.YES:
            merged = await _accept_usual(db, user_id=user_id, draft=prev_draft, preset=preset)
            # 「うん、それでいいよ。明日の午後どう？」のように同じ文へ日時が含まれる場合は拾う。
            # ボタンの「はい」には日時が無いので、AI で読み直さない（正解 H3）
            parsed_same = (
                parsed_intent if _BUTTON_ANSWER.get()
                else await _parse_said(text, db=db, patient=line_patient, profile_name=display_name, previous=prev_draft)
            )
            if parsed_same.get("date") or parsed_same.get("time"):
                merged = await merge_user_draft(
                    db,
                    user_id,
                    {
                        "customer_name": (line_patient.name if line_patient else None),
                        "date": parsed_same.get("date"),
                        "time": parsed_same.get("time"),
                    },
                    # 「はい、15時で」のように時刻を言われたら、前に言われた時間帯は使わない
                    drop=(_VAGUE_TIME_KEY,) if _mentions_clock_time(text) else (),
                )
            await set_user_mode(db, user_id, "idle")
        # 「変更」は予約そのものの変更依頼と語がぶつかる。ここで拾うと
        # 変更のつもりの患者が新規予約のメニュー選択へ落ちるため含めない
        # （NEGATIVE_MARKERS に「変更」は入っていないので read_answer でも同じ）。
        elif usual_answer == confirmation.NO or text.strip() == "別のメニュー":
            await set_user_mode(db, user_id, "waiting_menu")
            if reply_token:
                # いつもの は断られたので出さない。保険診療／自費診療／相談したい（正解 C9）
                quick_items = await _build_menu_quick_reply_items(
                    db, line_user_id=user_id, patient=line_patient, include_usual=False
                )
                await reply_text_with_quick_reply(
                    reply_token,
                    await _compose_autopilot_reply("ask_menu", {"patient_message": text}, parsed_intent),
                    quick_items,
                )
            return
        else:
            # 確認の途中で、日時・施術時間・担当を言い直された（「じゃあ12/17は空いてますか？」）。
            # 言い直した値を箱に入れてから、いつもの を聞き直す。入れないと［はい］の後に前の日で進む
            # （2026-12-14 本番の複製のテスト：12/15→12/17 と言い直したのに、12/15 の休診日の案内に戻った）。
            # 分からない返事ではないので、聞き直しの回数（正解 I5）には数えない
            if _restates_booking_conditions(text, parsed_intent, await _names_if_hinted(db, text)):
                prev_draft = await _merge_autopilot_slots(
                    db,
                    user_id=user_id,
                    text=text,
                    patient=line_patient,
                    previous=prev_draft,
                    parsed=parsed_intent or {},
                )
                usual = await _usual_with_stated(db, prev_draft, preset)
                await merge_user_draft(db, user_id, {_CONFIRM_UNCLEAR_KEY: 0})
                if reply_token:
                    await _reply_confirmation(
                        reply_token,
                        "usual",
                        await _compose_autopilot_reply(
                            "usual_confirm",
                            {
                                "menu": usual["menu_name"],
                                "duration": usual["duration_minutes"],
                                "practitioner": usual.get("practitioner_name"),
                                "patient_message": text,
                            },
                            parsed_intent,
                        ),
                    )
                return
            usual = await _usual_with_stated(db, prev_draft, preset)
            await _reask_confirmation(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                form="usual",
                # 送ると決まってから作る（人へ渡すときに捨てる文を履歴に残さない）
                compose_message=lambda: _compose_autopilot_reply(
                    "usual_confirm",
                    {
                        "menu": usual["menu_name"],
                        "duration": usual["duration_minutes"],
                        "practitioner": usual.get("practitioner_name"),
                        "patient_message": text,
                    },
                    parsed_intent,
                ),
                # 日時はまだ聞いていないので、メニュー・分数・担当だけを比べる（「マッスルのやつで」）
                shown={
                    "menu_id": usual.get("menu_id"),
                    "duration_minutes": usual.get("duration_minutes"),
                    "practitioner_id": usual.get("practitioner_id"),
                },
            )
            return

    if current_mode == "autopilot_confirm_previous":
        minutes = prev_draft.get("duration_minutes")
        said = _extract_duration_minutes(text) or (
            (parsed_intent or {}).get("duration_minutes")
            if re.search(r"分|時間", text or "") and not lengths_are_not_wished(text)
            else None
        )
        previous_answer = None if said else await _read_answer(db, text, parsed_intent)
        if said:
            # 「30分で」のように分数で答えた＝その分数（本人が言った）
            merged = await _merge_autopilot_slots(
                db,
                user_id=user_id,
                text=text,
                patient=line_patient,
                previous=prev_draft,
                parsed={**(parsed_intent or {}), "duration_minutes": said},
            )
            await set_user_mode(db, user_id, "idle")
            parsed_intent = {**(parsed_intent or {}), "intent": "new"}
        elif previous_answer == confirmation.YES:
            merged = await merge_user_draft(
                db,
                user_id,
                {_CONFIRM_UNCLEAR_KEY: 0, "stated_duration_minutes": minutes, "assumed_duration": False},
                drop=(_PREVIOUS_MINUTES_KEY,),
            )
            await set_user_mode(db, user_id, "idle")
            parsed_intent = {**(parsed_intent or {}), "intent": "new"}
        elif await _take_new_wish(
            db,
            user_id=user_id,
            patient=line_patient,
            text=text,
            parsed_intent=parsed_intent,
            mode=current_mode,
            draft=prev_draft,
        ):
            # 新しい希望は下書きに入れ、下の予約の処理へ進む。「いいえ、土曜の午後で」なら、前回の分数は使わずに何分かを聞く
            # （P12 の A47）。「17時でお願いします」だけなら、同じ確認を出し直す（P12 の A06〜A09）
            declined = previous_answer == confirmation.NO
            merged = await merge_user_draft(
                db,
                user_id,
                {_CONFIRM_UNCLEAR_KEY: 0},
                drop=(_PREVIOUS_MINUTES_KEY, "duration_minutes", "assumed_duration") if declined else (),
            )
            await set_user_mode(db, user_id, "idle")
            parsed_intent = {**(parsed_intent or {}), "intent": "new"}
        elif previous_answer == confirmation.NO:
            await merge_user_draft(db, user_id, {}, drop=(_PREVIOUS_MINUTES_KEY, "duration_minutes", "assumed_duration"))
            await set_user_mode(db, user_id, "waiting_time_duration")
            if reply_token:
                await reply_to_line(reply_token, await _polished_from_plan(_change_duration_question_plan()))
            return
        else:
            await _reask_confirmation(
                db,
                user_id=user_id,
                reply_token=reply_token,
                patient=line_patient,
                text=text,
                parsed_intent=parsed_intent,
                form="previous",
                plan=_previous_minutes_plan(int(minutes)) if minutes else None,
                message="恐れ入ります、前回と同じ施術時間でよろしいでしょうか。",
            )
            return

    # 「時田先生お休みの日ある？」を担当者の指名と誤読して予約フローへ流さない。
    # 休み・出勤を尋ねているのに日時を述べていなければ、intentの判定に関わらず質問として扱う。
    asks_schedule = bool(ASKS_FOR_DAYS_OFF.search(text)) and not (parsed_intent or {}).get("time")
    if asks_schedule and (parsed_intent or {}).get("intent") != "question":
        parsed_intent = {**(parsed_intent or {}), "intent": "question"}

    if (parsed_intent or {}).get("intent") == "question":
        # 直前に答えた話題を覚えておき、「9月は？」のような主題が省略された
        # 追い質問を同じ話題として解決する（人間の受付なら当然できること）。
        facts = await collect_question_facts(
            db,
            text,
            parsed_intent,
            previous_category=prev_draft.get("last_question_category"),
            patient_id=line_patient.id,
            # いま会話で扱っている日。これを渡さないと、明後日の話の最中に
            # 尋ねられた勤務時間へ、当日の勤務時間を答えてしまう。
            conversation_date=_parse_iso_date(prev_draft.get("date")),
            usual_practitioner_id=prev_draft.get("practitioner_id"),
        )
        # 予約の途中で空きを聞かれたら、AIの自由な文で答えず、その日の候補を出す（正解 D9）
        in_booking = current_mode in _NEW_BOOKING_MODES or bool(
            prev_draft.get("menu_name") or prev_draft.get("autopilot_offer")
        )
        if (
            facts
            and facts.get("category") == "availability"
            and facts.get("date") == now_jst().date().isoformat()
            and facts.get("no_slot_today_reason")
            and not facts.get("available_candidates")
        ):
            # 「今日の空き状況を教えてください」で、今日のうちに案内できる形が1つも無い。AI の自由な文に任せず、
            # おわびして何日かを聞く（正解 D18・X8・CD46）。明日以降の日付は出さない
            await _reply_no_slot_today(
                db, user_id=user_id, reply_token=reply_token, request_id=user_state.get("request_id")
            )
            return
        if facts and facts.get("category") == "availability":
            if undecided_away_from(parsed_intent, prev_draft.get("date")):
                await _ask_which_day_in_period(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    request_id=user_state.get("request_id"),
                    in_booking=in_booking,
                )
                return
            if await _refuse_beyond_horizon(
                db,
                user_id=user_id,
                reply_token=reply_token,
                day=_parse_iso_date(facts.get("date")),
                request_id=user_state.get("request_id"),
                in_booking=in_booking,
            ):
                return
        asked_time = _parse_hhmm(facts.get("asked_start")) if facts else None
        if asked_time and facts.get("date") and in_booking:
            # 「明日の3時は空いてますか？」。時刻つきの質問は、その時刻とその前後を出す（正解 A35・CD42・CD56）
            await _offer_booking_near_time(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                patient=line_patient,
                draft=prev_draft,
                target_date=date.fromisoformat(facts["date"]),
                desired_time=asked_time,
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        if facts and facts.get("category") == "availability" and facts.get("date") and in_booking:
            await _offer_booking_day(
                db,
                user_id=user_id,
                reply_token=reply_token,
                request_id=user_state.get("request_id"),
                patient=line_patient,
                draft=prev_draft,
                target_date=date.fromisoformat(facts["date"]),
                text=text,
                parsed_intent=parsed_intent,
            )
            return
        if facts and facts.get("category"):
            try:
                await merge_user_draft(
                    db,
                    user_id,
                    {"last_question_category": facts["category"]},
                    user_state.get("request_id"),
                )
            except Exception as error:
                # 話題の記憶に失敗しても回答自体は返す
                logger.warning("failed to remember question topic: %s", error)
        if facts and facts.get("category") == PRICE_CATEGORY:
            await _reply_price_guidance(
                db, user_id=user_id, reply_token=reply_token, patient=line_patient, mode=current_mode
            )
            return
        if facts:
            if current_mode in {None, "idle"} and facts.get("category") == "availability" and facts.get("date"):
                # 次の1通の「15時で」は、いま答えた日の新しい予約の話（正解 Q19）
                await set_context_value(
                    db, user_id, _OPENINGS_ANSWERED_KEY, {"date": facts["date"], "at": now_jst().isoformat()}
                )
            if reply_token:
                situation = (
                    "reservation_status"
                    if facts.get("category") == "reservation_status"
                    else "answer_question"
                )
                await _answer_and_reshow_question(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    answer=await _compose_autopilot_reply(
                        situation,
                        {**facts, "patient_message": text},
                        parsed_intent,
                    ),
                    mode=current_mode,
                )
            return
        notification = f"LINE問い合わせ対応: {line_patient.name}様"
        if (parsed_intent or {}).get("confidence") != "low":
            # 予約ボードの事実にも院の案内の一覧にも答えの無い質問（「Wi-Fiはありますか」）。答えを作らずに医院への電話を案内し、
            # 今の質問を出し直す（正解 B7・Q27）。読めなかった返事ではないので、「最初からやり直してください」と言わない
            await _send_to_the_phone_and_reshow(
                db, user_id=user_id, reply_token=reply_token, patient=line_patient, mode=current_mode
            )
            return
        await _handoff_autopilot_to_human(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            text=text,
            parsed_intent=parsed_intent,
            notification=notification,
        )
        return

    if (parsed_intent or {}).get("intent") == "cancel" or _has_cancellation_intent(text):
        await _start_cancel_flow(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            text=text,
            parsed_intent=parsed_intent,
        )
        return

    # 「施術時間を30分にしてほしい」は、今ある予約の施術時間の変更（正解 F6・F10）。「変更」の語が無いと
    # 新しい予約として読まれ、日時を聞き返していた（2026-12-14 本番の複製のテスト）。
    # 新しい予約の途中ではない・今ある予約がある、ときだけ変更として受ける（予約が無い人は今までどおり）
    duration_change = (
        current_mode not in _NEW_BOOKING_MODES
        and not _ENTRY_ANSWER.get()  # 2択に答えたあとの向きは、答え（読み取りの intent）が決めている（Q21・H3）
        and _asks_duration_change(text)
        and bool(await _find_upcoming_reservations(db, line_patient.id))
    )
    # 確認の途中の「30分に変更できますか？」は、今ある予約の変更ではなく、いま取ろうとしている予約の施術時間の
    # 言い直し（正解 D17・R9）。日付・時刻を言っていないときだけ
    minutes_only_restate = (
        current_mode in {"autopilot_booking_confirm", "autopilot_slot_confirm"}
        and (minutes_restated or restated_booking)
        and _restates_minutes_midway(text, parsed_intent, current_mode)
        and not (_mentions_explicit_date(text) or _mentions_clock_time(text))
    )
    if (
        (parsed_intent or {}).get("intent") == "change"
        or (_has_change_intent(text) and not change_words_restate)
        or duration_change
    ) and not minutes_only_restate:
        reservation = await _find_change_target_reservation(
            db,
            line_patient.id,
            (user_state.get("context_data") or {}).get("recent_completed_booking"),
        )
        # 日時で言い当てたのがホットペッパーの予約なら、別の予約の話にせずに案内する（正解 CD62）。名指しではない日時
        # （「10時がいいです」）は動かす先。たまたまホットペッパーの予約と同じ日時でも、LINE の予約の変更を止めない（X1）
        names_a_booking = any((parsed_intent or {}).get(key) for key in ("current_date", "current_time")) or bool(
            _NAMES_BY_DATETIME.search(re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")))
        )
        named = _reservations_pointed_at(text, parsed_intent, await _find_upcoming_reservations(db, line_patient.id))
        if not (names_a_booking and named and all(is_hotpepper_booking(r) for r in named)):
            named = [reservation] if is_hotpepper_booking(reservation) else []
        if named:
            await _guide_hotpepper_booking(db, user_id=user_id, reply_token=reply_token, reservations=named)
            return
        if not reservation:
            upcoming = await _find_upcoming_reservations(db, line_patient.id)
            if len(upcoming) > 1:
                # どの予約の変更か決まらない。勝手に選ばず、本人に選ばせる（正解 X1）。言われた日時は覚えておく（Q31）
                await _start_change_selection(
                    db,
                    user_id=user_id,
                    reply_token=reply_token,
                    reservations=upcoming,
                    wish=await _change_wish_with_conditions(db, text, parsed_intent, upcoming),
                )
                return
            await _reply_no_reservation_found(
                db, user_id=user_id, reply_token=reply_token, notification=f"LINE変更要確認: {line_patient.name}様"
            )
            return
        parsed_change = settled_change or await _parse_said(
            text, db=db, patient=line_patient, profile_name=display_name, previous=prev_draft
        )
        desired_date, desired_time = parsed_change.get("date"), parsed_change.get("time")
        # 前の変更の途中の中身（頼まれた内容・出していた候補）を持ち越さない
        prev_draft = await merge_user_draft(
            db,
            user_id,
            {"autopilot_change_reservation_id": reservation.id},
            drop=(_CHANGE_ASKED_KEY, change_draft.KEY, offered_slots.DRAFT_KEY, *_CHANGE_PENDING_KEYS),
        )
        # 「30分遅らせたい」「1時間早めたい」は開始をずらす。施術時間・担当は、言われなければそのまま（正解 F9・Q14）
        shift = _shift_request_minutes(text)
        if shift:
            await _propose_shifted_change(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                shift=shift,
                text=text,
                parsed=parsed_change,
            )
            return
        # ずらす語はあるが量が無い（「遅らせたいです」）。何分ずらすかを聞く（F9）
        shift_direction = _shift_word_without_amount(text)
        if shift_direction and not desired_date and not desired_time:
            await _ask_shift_minutes(
                db,
                user_id=user_id,
                reply_token=reply_token,
                direction=shift_direction,
                kept=await _said_beside_shift(
                    db, text=text, parsed=parsed_change, shift=None, current_minutes=_reservation_minutes(reservation)
                ),
            )
            return
        # 本人が言った施術時間（正解 F6・F10）。「30分にしてほしい」は日時を聞き返さずに、開始はそのままで変える
        stated_minutes = _requested_change_minutes(text, parsed_change, reservation)
        if over_limit and stated_minutes and stated_minutes > over_limit.longest.minutes:
            stated_minutes = None  # 読み直した AI が、伝え済みの上限超えの分数を返しても使わない
        requested_practitioner = None
        if _may_name_practitioner(text, parsed_change):
            requested_practitioner = await _extract_requested_practitioner(db, text, parsed_change)
        # はじめの1通で言われた担当・施術時間・メニューを、変更の下書きに残す（正解 原則1・Q14）
        said, _told = await _take_in_change_wishes(
            db,
            user_id=user_id,
            reservation=reservation,
            draft=prev_draft,
            text=text,
            parsed=parsed_change,
            named=requested_practitioner,
            stated_minutes=stated_minutes,
        )
        contents = await _change_contents(db, said)
        # 「明日の予約、延長できますか」「何分まで取れますか」には、空きから答える（正解 D22）。
        # 「予約の施術時間を変更したいです」には、何分にするかを聞く（どこを変えるかは、もう言っている）
        booked_day = reservation.start_time.astimezone(JST).date().isoformat()
        if not stated_minutes and not desired_time and not shorten_offer.is_price_topic(text):
            if (shorten_offer.asks_longest(text) or _extends_own_booking(text)) and await _answer_longest_for_change(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                draft=prev_draft,
                contents=contents,
                wanted=None,
                text=text,
                parsed=parsed_change,
            ):
                return
            if (
                _wants_another_length(text)
                and desired_date in (None, booked_day)
                and await _ask_change_minutes(
                    db, user_id=user_id, reply_token=reply_token, reservation=reservation, contents=contents
                )
            ):
                return
        if await _offer_relative_or_period_change(
            db,
            user_id=user_id,
            reply_token=reply_token,
            reservation=reservation,
            text=text,
            parsed=parsed_change,
            said=said,
        ):
            return
        if parsed_change.get("date_undecided"):
            await _ask_which_day_in_period(
                db,
                user_id=user_id,
                reply_token=reply_token,
                reservation=reservation,
                said=_said_besides_day(
                    wished_time=desired_time,
                    window=_said_time_window(text) or _stated_time_range(parsed_change) or said.window,
                ),
            )
            return
        if desired_time and not desired_date:
            # 日付を言っていなければ、今の予約の日のこと（正解 E4）
            desired_date = reservation.start_time.astimezone(JST).date().isoformat()
        if not desired_date and not desired_time:
            if stated_minutes or said.menu_kind or said.practitioner_id not in (None, reservation.practitioner_id):
                current_start = reservation.start_time.astimezone(JST)
                await _complete_autopilot_reschedule(
                    db,
                    reservation=reservation,
                    desired_date=current_start.date().isoformat(),
                    desired_time=current_start.strftime("%H:%M"),
                    user_id=user_id,
                    reply_token=reply_token,
                    patient_message=text,
                    **contents,
                )
                return
            # 何を変えるか言っていない（「予約変更して」）。どこを変えるかをボタンで聞く（正解 F7）
            await _ask_change_item(db, user_id=user_id, reply_token=reply_token, reservation=reservation)
            return
        if desired_date and not desired_time:
            target_date = _parse_iso_date(desired_date)
            if target_date:
                if not await _offer_change_day(
                    db,
                    reservation=reservation,
                    target_date=target_date,
                    user_id=user_id,
                    reply_token=reply_token,
                    patient_message=text,
                    **contents,
                ):
                    await _reply_no_change_slot_that_day(
                        db, user_id=user_id, reply_token=reply_token, reservation=reservation, target_date=target_date
                    )
                return
            await set_user_mode(db, user_id, "autopilot_change_datetime")
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "ask_datetime",
                        {"patient_name": line_patient.name, "patient_message": text, "purpose": "予約変更"},
                        parsed_change,
                    ),
                )
            return
        await _complete_autopilot_reschedule(
            db,
            reservation=reservation,
            desired_date=desired_date,
            desired_time=desired_time,
            user_id=user_id,
            reply_token=reply_token,
            patient_message=text,
            **contents,
        )
        return

    if merged is None:
        result = await _parse_said(text, db=db, patient=line_patient, profile_name=display_name, previous=prev_draft)
        if not result or not result.get("has_reservation_intent"):
            # 予約以外の一言は手動退避せず、短く応じて会話を継続する。
            if reply_token:
                await reply_to_line(
                    reply_token,
                    await _compose_autopilot_reply(
                        "small_talk",
                        {"patient_message": text},
                        result,
                    ),
                )
            return

        merged = await merge_user_draft(
            db,
            user_id,
            {
                "customer_name": (line_patient.name if line_patient else None) or result.get("customer_name"),
                "date": result.get("date"),
                "time": result.get("time"),
                "menu_name": result.get("menu_name"),
                "parse_confidence": result.get("confidence"),
            },
        )

    # 「このあとすぐ」「今から」（正解 D16・A95・CD20）。言い方の一覧はコードの決めごと（AI に読ませない）。
    # 今日の、受け取りの15分後の最早の開始を言われた時刻にして進める。時刻を言っているときは、その時刻が先
    # （15分より前なら、最早の開始に置き換える＝A96）。休診日の返事・メニューの確認は、そのあとで今までどおり。
    # 時間帯の言葉（夕方・午後など）を一緒に言っているときは、その時間帯が先（時刻を言っているときは時刻が先、と同じ・正解 A11）。
    # 「今日の夕方すぐ入れますか？」を、10:30 の案内に置き換えない
    if (
        shorten_offer.right_away_requested(text)
        and not _mentions_clock_time(text)
        and not _has_vague_time_period(text)
    ):
        today = now_jst().date()
        earliest = earliest_same_day_start_min(now_jst())
        # 文に時刻は無い（上の条件）。下書きの時刻は AI が補った値（院の事実の「今日は10:30以降」をそのまま返す等）か、
        # 前の話の残りなので、「このあとすぐ」と言われた今は最早の開始に置き換える（本物の結果 J43：AI が 10:30 を返し、
        # 15分より前ではない時刻として扱われて、D16 の案内が落ちた）
        if earliest < 24 * 60 and (not merged.get("date") or _parse_iso_date(merged.get("date")) == today):
            merged = await merge_user_draft(
                db,
                user_id,
                {
                    "date": today.isoformat(),
                    "time": f"{earliest // 60:02d}:{earliest % 60:02d}",
                    _EARLIEST_TIME_KEY: f"{earliest // 60:02d}:{earliest % 60:02d}",
                    "autopilot_right_away": True,
                },
                user_state.get("request_id"),
            )

    # 受ける期間（90日先）より先の日は、施術時間・いつもの・前回 を聞く前に断る（正解 D20・CD64）
    if await _refuse_beyond_horizon(
        db,
        user_id=user_id,
        reply_token=reply_token,
        day=_parse_iso_date(merged.get("date")),
        request_id=user_state.get("request_id"),
    ):
        return

    # メニューは予約の必須条件にしない（正解 C7・オーナー 2026-10-07）。患者さんはメニュー名を知らない。
    # 施術時間が分かっていれば（初回は60分・いつもの・前回・本人が言った）メニュー無しで進め、
    # メニューはスタッフが後から入れる（電話予約と同じ・2026-04-14 の決定）。
    # 以前はメニューが空だと聞き返して止まり、初回の人はメニューのボタンでしか先へ進めなかった。
    if current_mode == "waiting_time_duration" and not over_limit and shorten_offer.asks_longest(text):
        # 「何分をご希望でしょうか」に「最大で」。そのメニューで受けられるいちばん長い施術時間にする（正解 D22）。
        # その長さの枠が無い日は、このあとの案内がいちばん長く取れる枠を出す（D21）
        longest = await _longest_minutes_for_menu(db, await _resolve_menu(db, merged.get("menu_name")))
        if longest and not await _is_first_visit(db, user_id, merged):
            merged = await merge_user_draft(
                db, user_id, {"duration_minutes": longest.minutes}, user_state.get("request_id")
            )

    if over_limit and over_limit.asks_minutes:
        # 上限より長い施術時間を言われた。上限（_REPLY_ACK）を伝えて、何分かを聞き直す。言われた日時・担当は箱に入っている
        await set_user_mode(db, user_id, "waiting_time_duration", user_state.get("request_id"))
        if reply_token:
            await reply_to_line(
                reply_token, await _polished_from_plan(_duration_question_plan(over_limit.longest.menu_name))
            )
        return
    if not merged.get("menu_name") and not merged.get("duration_minutes"):
        # 施術時間も分からないときだけ、何分のご希望かを文字で聞く（ボタンにしない＝正解 D7）
        await set_user_mode(db, user_id, "waiting_time_duration", user_state.get("request_id"))
        if reply_token:
            # 保険診療／相談したい を選んだ人には、メニュー名を聞き返さない（選んだばかり）
            kind = merged.get("menu_kind")
            plan = (
                _change_duration_question_plan() if kind == "consult"
                else _duration_question_plan(_MENU_KIND_LABELS[kind]) if kind in _MENU_KIND_LABELS
                else _duration_question_plan()
            )
            await reply_to_line(reply_token, await _polished_from_plan(plan))
        return

    menu = await _resolve_menu(db, merged.get("menu_name"))
    if menu:
        await merge_user_draft(db, user_id, {"menu_id": menu.id, "menu_name": menu.name})
        if menu.is_duration_variable and not merged.get("duration_minutes"):
            await set_user_mode(db, user_id, "waiting_time_duration", user_state.get("request_id"))
            if reply_token:
                # 「何分をご希望ですか」と文字で聞く（正解 C7・C8・D7）。登録の最小値（マッスルセラピーは10分）は
                # 自動予約の下限（20分）を下回ることがあるので、幅を伝えない
                await reply_to_line(reply_token, await _polished_from_plan(_duration_question_plan(menu.name)))
            return

    # リピーターには最初に「いつものメニューでよろしいでしょうか」と確認する（正解 C2・オーナー 2026-09-16）。
    # 以前は登録上のいつもの（メニュー・担当）を黙って埋めて進んでいた。本人がメニューを言った・
    # 「いつもの」を押した・一度はいと答えた後は聞かない。言われた日時は draft に残っている。
    if (
        merged.get("assumed_menu")
        and not merged.get("usual_confirmed")
        and not merged.get("menu_explicit")
    ):
        usual = await _get_patient_default_preset(db, line_patient)
        if usual and usual.get("menu_name") == merged.get("menu_name"):
            await set_user_mode(db, user_id, "autopilot_confirm_usual", user_state.get("request_id"))
            if reply_token:
                shown = await _usual_with_stated(db, merged, usual)
                await _reply_confirmation(
                    reply_token,
                    "usual",
                    await _compose_autopilot_reply(
                        "usual_confirm",
                        {
                            "menu": shown["menu_name"],
                            "duration": shown["duration_minutes"],
                            "practitioner": shown.get("practitioner_name"),
                            "patient_message": text,
                        },
                        parsed_intent,
                    ),
                )
            return

    # 前回がホットペッパーからの予約の人は、施術時間を決めつけずに確かめる（正解 C15・オーナー 2026-10-07）
    if merged.get(_PREVIOUS_MINUTES_KEY) and merged.get("duration_minutes"):
        await set_user_mode(db, user_id, "autopilot_confirm_previous", user_state.get("request_id"))
        await _reply_plan(reply_token, "previous", _previous_minutes_plan(int(merged["duration_minutes"])))
        return

    # 日付が確定したら、時刻が揃うのを待たずに休診日を見る。
    # 予約できない日に「何時がご希望ですか」と聞き返さないため（2026-09-08 実機）。
    if merged.get("date"):
        requested_date = _parse_iso_date(merged.get("date"))
        if requested_date and await _reply_if_closed_day(
            db,
            user_id=user_id,
            reply_token=reply_token,
            target_date=requested_date,
            text=text,
            parsed_intent=parsed_intent,
            request_id=user_state.get("request_id"),
        ):
            return

    missing_datetime = [k for k in ["date", "time"] if not merged.get(k)]
    if missing_datetime:
        await set_user_mode(db, user_id, "waiting_datetime", user_state.get("request_id"))
        if reply_token:
            situation = "ask_datetime"
            context = {
                "patient_name": line_patient.name,
                "menu": merged.get("menu_name"),
                "patient_message": text,
            }
            if merged.get("date") and not merged.get("time"):
                situation = "ask_time_for_date"
                candidates: list[dict] = []
                # 日付の解決に失敗しても context.update で参照するため先に初期化する。
                day_availability: dict = {}
                date_label = str(merged.get("date"))
                # try で包むのは「日付と施術時間が読めるか」だけにする。
                # 状態の書き込みや返信まで包むと、途中で落ちたときに
                # 「候補は保存され mode は adjusting なのに一覧は送られず、
                # 同じ reply_token で別の文が送られる」状態になる。
                # 例外を上へ通してよい理由: _notify_webhook_failure が
                # 院長へ traceback を push し、患者へ定型文を1通だけ返す。
                target_date = None
                try:
                    target_date = date.fromisoformat(str(merged["date"]))
                    duration_for_candidates = int(
                        merged.get("duration_minutes") or (menu.duration_minutes if menu else 60)
                    )
                except (KeyError, TypeError, ValueError):
                    target_date = None

                if target_date is not None:
                    date_label = _format_date_with_weekday_jp(target_date)
                    # 前の1通で言われた「午後」も、施術時間を答えたあとまで覚えておく（正解 D3・P12 の A47）
                    said_period = _with_the_spoken_period(_vague_time_words(text, merged), merged)
                    slot_filters = build_slot_filters(said_period.get("constraints"))
                    scored = await build_same_day_candidates(
                        db,
                        target_date,
                        time(9, 0),
                        duration_for_candidates,
                        preferred_practitioner_id=merged.get("practitioner_id"),
                        window_start_min=slot_filters.window_start_min,
                        window_end_min=slot_filters.window_end_min,
                        max_results=3,
                        # いつもの担当の枠を先頭に出す（2026-09-16 オーナー）
                        preferred_first=True,
                        # 担当を指名しているときは、その担当だけ（正解 D8・A4・CD48）。今日以外の日も同じ
                        only_preferred=_named_practitioner(merged),
                        avoid_patient_id=line_patient.id,
                    )
                    candidates = [candidate.to_dict() for candidate in scored]
                    if await _offer_short_openings(
                        db,
                        user_id=user_id,
                        reply_token=reply_token,
                        request_id=user_state.get("request_id"),
                        patient=line_patient,
                        draft=merged,
                        target_date=target_date,
                        duration=duration_for_candidates,
                        others=candidates,
                        text=text,
                        parsed_intent=parsed_intent,
                        window=(slot_filters.window_start_min, slot_filters.window_end_min),
                        extra={"date_only": True},
                    ):
                        return
                    if not candidates and target_date == now_jst().date():
                        # 今日のうちに案内できる枠が1つも無い。「満席」とは言わず、何日にするかだけ聞く（CD25・CD46）
                        await _reply_no_slot_today(
                            db, user_id=user_id, reply_token=reply_token, request_id=user_state.get("request_id")
                        )
                        return
                    if not candidates and _named_practitioner(merged):
                        # 指名の担当にその日の枠が無い。別の担当を並べず、ほかの日時か担当の変更を聞く（A4・D8）
                        await _reply_named_has_no_slot(
                            db,
                            user_id=user_id,
                            reply_token=reply_token,
                            request_id=user_state.get("request_id"),
                            draft=merged,
                            target_date=target_date,
                        )
                        return
                    day_availability = await build_day_availability_summary(
                        db, target_date, duration_for_candidates, avoid_patient_id=line_patient.id
                    )
                    if candidates:
                        # 候補が0件のときに覚え書きを空で上書きしない。
                        # autopilot_offered_slots が [] になると
                        # 「候補提示済み」フラグ（line.py の再検索への分岐）が
                        # 落ち、枠確認中に「もっと早く」と言われても
                        # 再検索へ逃がせなくなる。autopilot_offer 側は
                        # 書かれないので、2つのキーが食い違いもする。
                        await merge_user_draft(
                            db,
                            user_id,
                            {
                                "autopilot_offered_slots": _to_offered_slots(candidates),
                                "autopilot_offer_duration": duration_for_candidates,
                                "autopilot_filters": slot_filters.to_dict(),
                            },
                            user_state.get("request_id"),
                        )
                        # 時刻が足りないだけなら、聞き返さずに空き枠を出して選ばせる。
                        # 以前はここで質問だけを返しており、患者が何を答えても
                        # 同じ質問に戻り続けた（2026-09-07 実機）。
                        offer = await _offer_candidates(
                            db,
                            user_id,
                            candidates,
                            duration_for_candidates,
                            user_state.get("request_id"),
                        )
                        await _reply_offer(
                            reply_token,
                            offer,
                            await _compose_autopilot_reply(
                                "offer_alternatives",
                                {
                                    "alternatives": candidates,
                                    "vague": True,
                                    "date_only": True,
                                    "menu": merged.get("menu_name"),
                                    "duration_minutes": duration_for_candidates,
                                    "day_availability": day_availability,
                                    "patient_message": text,
                                    **_preferred_practitioner_context(merged, candidates),
                                },
                                parsed_intent,
                            ),
                        )
                        return
                context.update(
                    {
                        "date": date_label,
                        "available_candidates": candidates,
                        # 候補だけ渡すと列挙以外の応対ができない。
                        # その日の空き全体を渡し、提示するか希望時間帯を尋ねるかを選ばせる。
                        "day_availability": day_availability,
                    }
                )
            elif merged.get("time") and not merged.get("date"):
                situation = "ask_date_for_time"
                context["time"] = merged.get("time")
            await reply_to_line(
                reply_token,
                await _compose_autopilot_reply(
                    situation,
                    context,
                    parsed_intent,
                ),
            )
        return

    desired_date = merged.get("date")
    desired_time = merged.get("time")
    customer_name = merged.get("customer_name") or (line_patient.name if line_patient else None) or "不明"
    menu_name = merged.get("menu_name")

    duration = int(merged.get("duration_minutes") or 0)
    if menu:
        if duration and _is_valid_duration_for_line_menu(menu, duration):
            pass
        elif menu.is_duration_variable:
            min_minutes, max_minutes = _menu_duration_bounds(menu)
            await set_user_mode(db, user_id, "waiting_time_duration", user_state.get("request_id"))
            if reply_token:
                await reply_to_line(
                    reply_token,
                    f"施術時間を確認させてください。{min_minutes}〜{max_minutes}分でお願いします。",
                )
            return
        else:
            duration = menu.duration_minutes
    if duration <= 0:
        duration = 60

    # 日付と時刻をまとめて判定していたため、時刻だけ取れないときにも
    # 「メッセージがうまく読み取れませんでした」と全否定していた。
    # 2026-09-06 実機:「明日予約したい」で日付を受け取った直後の
    # 「午前中空いてますか？」に、日付ごと読み取れなかったかのように返した。
    # 埋まっている箱は受け取ったと示し、空いている箱だけを尋ねる。
    try:
        target_date = date.fromisoformat(desired_date)
    except Exception:
        if reply_token:
            await reply_to_line(
                reply_token,
                await _compose_autopilot_reply(
                    "parse_failed",
                    {"patient_message": text},
                    parsed_intent,
                ),
            )
        return

    try:
        hh, mm = map(int, str(desired_time).split(":"))
        target_time = time(hh, mm)
    except Exception:
        await set_user_mode(db, user_id, "waiting_datetime", user_state.get("request_id"))
        if reply_token:
            await reply_to_line(
                reply_token,
                await _compose_autopilot_reply(
                    "ask_time_for_date",
                    {
                        "date": _format_date_with_weekday_jp(target_date),
                        "duration_minutes": duration,
                        "day_availability": await build_day_availability_summary(
                            db, target_date, duration, avoid_patient_id=line_patient.id
                        ),
                        "patient_message": text,
                    },
                    parsed_intent,
                ),
            )
        return

    # ── 休診日チェック（候補を探す前に必ず見る）──
    if await _reply_if_closed_day(
        db,
        user_id=user_id,
        reply_token=reply_token,
        target_date=target_date,
        text=text,
        parsed_intent=parsed_intent,
        request_id=user_state.get("request_id"),
    ):
        return

    # ── 担当・施術時間の決定ルール ──
    preferred_practitioner_id = merged.get("practitioner_id")
    prefer_director = False
    first_visit_note: str | None = None
    requested_prac = await _extract_requested_practitioner(db, text, parsed_intent)
    # 既定値で院長が入ると preferred_practitioner_id が埋まるため、
    # 初回かどうかは _resolve_booking_defaults が立てたフラグを優先して見る。
    is_new_patient = bool(merged.get("first_visit")) or (
        latest_reservation is None and not preferred_practitioner_id
    )
    if requested_prac:
        # 本人が担当を指名 → その担当固定（院長探索は不要）
        preferred_practitioner_id = requested_prac.id
    if is_new_patient:
        # 完全新規は「HPからの新規獲得」と同ロジック: 院長枠優先＋60分基本固定。
        # ただし本人が長い施術（90分マッスル等）を指定済みならその時間を優先。
        if not requested_prac:
            prefer_director = True
        if duration < FIRST_VISIT_DURATION_MINUTES:
            duration = FIRST_VISIT_DURATION_MINUTES
        first_visit_note = "初回はカウンセリングを含め60分ほどお時間をいただいております。"

    # 候補提示時の優先担当（院長優先の場合は院長IDを解決）
    candidate_practitioner_id = preferred_practitioner_id
    if prefer_director and not candidate_practitioner_id:
        director = (
            await db.execute(
                select(Practitioner)
                .where(Practitioner.bookable(), Practitioner.role == "院長")
                .order_by(Practitioner.display_order)
            )
        ).scalars().first()
        if director:
            candidate_practitioner_id = director.id

    # 時間が決まっているメニューの人が、短い分数を言った。黙って元の分数に戻さず、その分数での案内だと伝える（CD44）
    fixed_menu_note: str | None = None
    stated_minutes = _stated_duration(text, parsed_intent)
    if (
        menu is not None
        and not menu.is_duration_variable
        and stated_minutes
        and int(stated_minutes) < int(menu.duration_minutes or 0)
        and not is_new_patient
    ):
        fixed_menu_note = f"このメニューは{menu.duration_minutes}分でのご案内です。"

    # 案内した開始のまま、施術時間だけを言い直された（「30分で」）。開始はすでに案内した時刻から15分あいている
    # ので、言い直しの返事の時刻では数え直さない（正解 D16・CD18・CD29）
    announced_lead_at: datetime | None = None
    if current_mode == "autopilot_booking_confirm" and user_state.get("request_id"):
        stated_now_keys = await _conditions_stated_in(db, text, parsed_intent)
        if not stated_now_keys & {"date", "time"}:
            earlier_request = await get_request(db, user_state.get("request_id"), line_user_id=user_id)
            try:
                earlier_start = datetime.fromisoformat((earlier_request or {}).get("start_time_iso") or "")
            except ValueError:
                earlier_start = None
            if (
                earlier_start is not None
                and earlier_start.astimezone(JST).date() == target_date
                and earlier_start.astimezone(JST).time().replace(second=0, microsecond=0) == target_time
            ):
                announced_lead_at = parse_announced_at((earlier_request or {}).get("created_at"))

    # 今日このあとすぐ（正解 D16）。言われた施術時間が、最早の開始から次の予約までに収まらなければ、収まる
    # 施術時間を案内して聞く。言われた時刻が15分より前（A96）のときも、最早の開始で同じ見方をする
    right_away = bool(merged.get("autopilot_right_away"))
    if right_away:
        await merge_user_draft(db, user_id, {}, user_state.get("request_id"), drop=("autopilot_right_away",))
    if announced_lead_at is None and target_date == now_jst().date() and (
        right_away or is_too_soon(datetime.combine(target_date, target_time, tzinfo=JST), now_jst())
    ):
        if await _offer_shorter_fit_today(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            draft=merged,
            menu=menu,
            duration=duration,
            preferred_practitioner_id=preferred_practitioner_id,
            named=bool(requested_prac) or _practitioner_is_named(merged),
            first_visit=is_new_patient,
            target_date=target_date,
            target_time=target_time,
            text=text,
            parsed_intent=parsed_intent,
            request_id=user_state.get("request_id"),
        ):
            return
        # 15分より前の時刻（A96）：最早の開始を1つ案内して確認する（CD23）。収まらないときは上の D16 が受けた
        if not right_away and await _confirm_earliest_for_lead(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            draft=merged,
            menu=menu,
            duration=duration,
            preferred_practitioner_id=preferred_practitioner_id,
            prefer_director=prefer_director,
            target_date=target_date,
            target_time=target_time,
            note=first_visit_note or fixed_menu_note,
        ):
            return

    practitioner, start_dt, end_dt, gap_before, gap_after = await find_best_practitioner_for_line(
        db,
        target_date,
        target_time,
        duration,
        prefer_director=prefer_director,
        practitioner_id=preferred_practitioner_id,
        announced_at=announced_lead_at,
        avoid_patient_id=line_patient.id,
    )
    alternatives: list[dict] = []
    vague_choice = False
    vague_words = _vague_time_words(text, merged)
    needs_candidates = (not practitioner) or bool(vague_words)
    if (
        not practitioner
        and not vague_words
        and announced_lead_at is None
        and target_date == now_jst().date()
        and _lead_note(target_date, target_time) is None
    ):
        # 今日の、言われた時刻・施術時間が取れない。今日のうちに取れる形を聞き返す（正解 D18）。
        # 明日以降は、患者さんが別の日を言うまで案内しない
        await _offer_today_options(
            db,
            user_id=user_id,
            reply_token=reply_token,
            patient=line_patient,
            draft=merged,
            menu=menu,
            duration=duration,
            preferred_practitioner_id=candidate_practitioner_id,
            named=bool(requested_prac) or _practitioner_is_named(merged),
            first_visit=is_new_patient,
            target_date=target_date,
            target_time=target_time,
            text=text,
            parsed_intent=parsed_intent,
            request_id=user_state.get("request_id"),
            first_visit_note=first_visit_note,
            right_away=right_away,
        )
        return
    if needs_candidates:
        vague_choice = practitioner is not None  # 空きはあるが曖昧時間帯 → 候補から選ばせる
        slot_filters = build_slot_filters(merged.get("constraints"))
        window = _vague_time_window(vague_words)
        if window:
            # 「午後で、6時までに終わるように」。言われた始まり・終わりはそのまま、言われていない側だけ時間帯で埋める
            starts, ends = slot_filters.window_start_min, slot_filters.window_end_min
            starts, ends = window[0] if starts is None else starts, window[1] if ends is None else ends
            if starts < ends:
                slot_filters.window_start_min, slot_filters.window_end_min = starts, ends
        scored = await build_candidates_over_days(
            db,
            target_date,
            target_time,
            duration,
            preferred_practitioner_id=candidate_practitioner_id,
            window_start_min=slot_filters.window_start_min,
            window_end_min=slot_filters.window_end_min,
            exclude_dates=slot_filters.exclude_dates,
            exclude_weekdays=slot_filters.exclude_weekdays,
            max_results=3,
            search_days=1,
            # いつもの担当・指名の担当の枠を先頭に出す（2026-09-16 オーナー）
            preferred_first=True,
            # 指名の担当の枠が取れない（15分より前の時刻・時間帯の言い方・今日以外の日）とき、別の担当で埋めない（正解 D8・CD48）
            only_preferred=bool(
                candidate_practitioner_id and (bool(requested_prac) or _practitioner_is_named(merged))
            ),
            avoid_patient_id=line_patient.id,
        )
        alternatives = [s.to_dict() for s in scored]
        if (
            is_new_patient
            and not practitioner
            and not vague_words
            and not requested_prac
            and not _practitioner_is_named(merged)
            and _lead_note(target_date, target_time) is None
        ):
            # 初回の人で、院長が埋まっている。言われた時刻に他の施術者が入れるなら、それを先頭に出す（正解 A4）。
            # 院長の枠だけで候補が3つ埋まり、言われた時刻に空いている施術者が出ていなかった
            asked_start = target_time.hour * 60 + target_time.minute
            at_asked_time = await build_candidates_over_days(
                db,
                target_date,
                target_time,
                duration,
                window_start_min=asked_start,
                window_end_min=asked_start + duration,
                exclude_dates=slot_filters.exclude_dates,
                exclude_weekdays=slot_filters.exclude_weekdays,
                max_results=1,
                search_days=1,
                avoid_patient_id=line_patient.id,
            )
            first = [s.to_dict() for s in at_asked_time]
            alternatives = [*first, *(a for a in alternatives if a not in first)][:3]
        practitioner = None
        lead_note = None if vague_words else _lead_note(target_date, target_time)
        own_slot = (
            None if vague_words or lead_note else await _own_booking_notice(db, line_patient.id, start_dt, end_dt)
        )
        if await _offer_short_openings(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=user_state.get("request_id"),
            patient=line_patient,
            draft={
                **merged,
                "practitioner_id": candidate_practitioner_id,
                **({"practitioner_name": requested_prac.name, "assumed_practitioner": False} if requested_prac else {}),
            },
            target_date=target_date,
            duration=duration,
            # 言われた時刻に入れる別の担当を先に残す（ボタンは3つまで）
            others=sorted(alternatives, key=lambda a: a["start"] != target_time.strftime("%H:%M")),
            text=text,
            parsed_intent=parsed_intent,
            window=(slot_filters.window_start_min, slot_filters.window_end_min),
            extra={**(own_slot or {}), **({"lead_note": lead_note} if lead_note else {})},
        ):
            return

    if practitioner:
        gap_notes = []
        if gap_before > 0:
            earlier = start_dt - timedelta(minutes=gap_before)
            gap_notes.append(f"⚠ 直前{gap_before}分空白（{earlier.strftime('%H:%M')}〜{start_dt.strftime('%H:%M')}）→ 前詰めで連続枠に")
        if gap_after > 0:
            later = end_dt + timedelta(minutes=gap_after)
            gap_notes.append(f"⚠ 直後{gap_after}分空白（{end_dt.strftime('%H:%M')}〜{later.strftime('%H:%M')}）→ 後詰めで連続枠に")
        gap_note = ("\n" + "\n".join(gap_notes)) if gap_notes else ""
        availability_text = (
            f"空きあり: {start_dt.strftime('%Y-%m-%d %H:%M')}〜{end_dt.strftime('%H:%M')}（{practitioner.name}）"
            + gap_note
        )
    elif alternatives:
        alt_lines = "\n".join(
            f"{i}. {a['label']}" for i, a in enumerate(alternatives, 1)
        )
        availability_text = f"希望枠は取れない（予約・止めなど）。代替候補:\n{alt_lines}"
    else:
        availability_text = "希望枠は取れない（予約・止めなど）。代替候補なし"

    request_id = await create_pending_request(
        db,
        {
            "user_id": user_id,
            "customer_name": customer_name,
            "date": desired_date,
            "time": desired_time,
            "menu_name": menu.name if menu else menu_name,
            "menu_id": menu.id if menu else None,
            "duration_minutes": duration,
            "available": practitioner is not None,
            "practitioner_id": practitioner.id if practitioner else None,
            "alternatives": alternatives,
            "start_time_iso": start_dt.isoformat(),
            "end_time_iso": end_dt.isoformat(),
            "availability_text": availability_text,
            # 案内した開始のまま言い直されたときは、最初に案内した時刻を引き継ぐ（15分の数え方を変えない・CD29）
            **({"created_at": announced_lead_at.isoformat()} if announced_lead_at and practitioner else {}),
        }
    )

    if practitioner:
        # 空いていても、毎回「◯/◯ 10:00〜 担当でよろしいですか」と確認してから取る（正解 D13・オーナー 2026-10-17：
        # 復唱による互いの確認）。以前は、前回の予約があり、AIの読み取りの自信が high で、登録から補った条件が
        # 無いと、確認なしで予約を作っていた（備考「LINE AI秘書 高確信即時確定」）。確認を挟むかをAIの自己申告で決めていた。
        await update_request(db, request_id, line_user_id=user_id, status="awaiting_patient_confirmation")
        await set_user_mode(db, user_id, "autopilot_booking_confirm", request_id)
        await _reply_plan(
            reply_token,
            "booking",
            _slot_confirmation_plan(
                start_dt=start_dt,
                end_dt=end_dt,
                practitioner_name=practitioner.name,
                menu_name=menu.name if menu else menu_name,
                note=first_visit_note or fixed_menu_note,
            ),
        )
        return

    await update_request(db, request_id, line_user_id=user_id, status="alternatives_sent")
    # 言われた時刻を塞いでいるのが、患者さん自身の別のご予約か（時間帯だけの言い方・近すぎる時刻のときは見ない）
    own_booking = (
        None
        if vague_words or _lead_note(target_date, target_time)
        else await _own_booking_notice(db, line_patient.id, start_dt, end_dt)
    )
    if own_booking and not alternatives:
        _say_before_reply(own_booking["own_booking_note"])
    if not alternatives and target_date == now_jst().date():
        # 今日のうちに案内できる枠が1つも無い（閉院が近い・今日はずっと埋まっている）。
        # 「満席」「いっぱい」とは言わず、何日にするかだけを聞く（CD25・CD46）
        await _reply_no_slot_today(db, user_id=user_id, reply_token=reply_token, request_id=request_id)
        return
    if not alternatives and candidate_practitioner_id and (bool(requested_prac) or _practitioner_is_named(merged)):
        # 指名の担当に、その日（今日以外）の枠が無い。別の担当を並べず、ほかの日時か担当の変更を聞く（A4・D8）
        await _reply_named_has_no_slot(
            db,
            user_id=user_id,
            reply_token=reply_token,
            request_id=request_id,
            draft={**merged, "practitioner_name": merged.get("practitioner_name") or (requested_prac.name if requested_prac else None)},
            target_date=target_date,
            conditioned=bool(vague_words) or bool(merged.get("constraints")) or bool(own_booking),
        )
        return
    offer = offered_slots.new_offer(alternatives, duration)
    await merge_user_draft(
        db,
        user_id,
        {
            **offer.to_draft(),
            "autopilot_offered_slots": _to_offered_slots(alternatives),
            "autopilot_offer_duration": duration,
            "autopilot_negotiation_failures": 0,
        },
        request_id,
    )
    await set_user_mode(db, user_id, "adjusting", request_id)
    # 言われた時刻に空いていなかったら、何時が・誰が空いていないかを、候補の前に伝える（正解 D14・オーナー
    # 2026-10-21）。10/20 23:05 の実機：「明日10時」で時田が空いていないことを書かずに 13:20 時田・10:00 上田 を出した。
    # 「午後」のような時間帯の言い方では、時刻は言われていないので書かない
    unavailable = {}
    if not practitioner and not vague_words:
        stamp = f"{_format_date_with_weekday_jp(target_date)} {target_time.strftime('%H:%M')}"
        lead_note = _lead_note(target_date, target_time)
        if lead_note:
            # 今日の15分後より前の時刻。空いていないのではなく受けられない時刻（正解 A11・CD23・CD25）
            unavailable = {"lead_note": lead_note}
        elif own_booking:
            # 塞いでいるのはご自身のご予約。担当の空きが無いとは言わない（候補が無いときは、もう前に置いた）
            unavailable = own_booking if alternatives else {}
        else:
            unavailable = {
                "unavailable_note": f"{stamp}〜は{await _practitioner_label(db, candidate_practitioner_id)}空きがございません。"
            }
    if reply_token:
        await _reply_offer(
            reply_token,
            offer,
            await _compose_autopilot_reply(
                "offer_alternatives",
                {
                    "alternatives": alternatives,
                    "vague": vague_choice,
                    "date_only": not bool((parsed_intent or {}).get("time")),
                    "menu": menu.name if menu else menu_name,
                    "duration_minutes": duration,
                    "first_visit_note": first_visit_note,
                    **({"short_request_note": fixed_menu_note} if fixed_menu_note else {}),
                    "patient_message": text,
                    **_preferred_practitioner_context(merged or prev_draft, alternatives),
                    **unavailable,
                },
                parsed_intent,
            ),
        )


async def _handle_pick_postback(
    db: AsyncSession,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """候補のボタンで選ばれた枠を、そのまま確認へ回す。

    ボタンは「どの提示の何番目か」を持っている。文字の番号を読まないので、
    文面がどう整えられても対応がずれない。
    """
    if not actor_user_id:
        return
    patient = await _find_line_patient(db, actor_user_id)
    if not patient or not patient.line_autopilot_enabled:
        return

    state = await get_user_state(db, actor_user_id)
    draft = state.get("draft") or {}
    offer = offered_slots.from_draft(draft)
    offer_id = (query.get("offer") or [""])[0]
    try:
        index = int((query.get("index") or ["0"])[0])
    except ValueError:
        return

    # 押した時点で別の候補を提示していたら、その番号は使わない。
    if not offer or offer.offer_id != offer_id:
        if reply_token:
            await reply_to_line(
                reply_token,
                "恐れ入ります、その候補は新しい案内に入れ替わりました。改めてご希望をお知らせください。",
            )
        return

    candidate = offer.at(index)
    if candidate is None:
        if reply_token:
            await reply_to_line(reply_token, "恐れ入ります、もう一度お選びいただけますか。")
        return

    # 変更の候補（変更の日時待ちで出したもの）なら、変更の確認へ
    change_reservation_id = draft.get("autopilot_change_reservation_id")
    if state.get("mode") == "autopilot_change_datetime" and change_reservation_id:
        reservation = await _find_owned_cancellable_reservation(db, patient.id, int(change_reservation_id))
        if reservation is None:
            if reply_token:
                await reply_to_line(reply_token, "対象のご予約が見つかりませんでした。お手数ですがもう一度お知らせください。")
            return
        if is_hotpepper_booking(reservation):
            await _guide_hotpepper_booking(db, user_id=actor_user_id, reply_token=reply_token, reservations=[reservation])
            return
        await _confirm_change_pick(db, actor_user_id, reply_token, reservation=reservation, offer=offer, index=index)
        return
    # 変更の確認の途中で、前の候補が押し直された（二度押しも）：変更のまま、その枠で確認をやり直す。
    # 新しい予約の確認にすると、「はい」で予約が二重になる（P34 の A28）
    if state.get("mode") == "autopilot_change_confirm":
        if not await _confirm_repicked(
            db,
            user_id=actor_user_id,
            reply_token=reply_token,
            patient=patient,
            mode="autopilot_change_confirm",
            draft=draft,
            index=index,
            request_id=state.get("request_id"),
            pressed=True,
        ) and reply_token:
            await reply_to_line(
                reply_token,
                "恐れ入ります、その候補は新しい案内に入れ替わりました。改めてご希望をお知らせください。",
            )
        return

    await _confirm_picked_slot(
        db,
        actor_user_id,
        reply_token,
        offer=offer,
        index=index,
        menu_name=draft.get("menu_name"),
        request_id=state.get("request_id"),
    )


_FINISHED_WORDS = {
    "slot": ("booking", "確定済み"),
    "booking": ("booking", "確定済み"),
    "cancel": ("reservation_cancelled", "キャンセル済み"),
    "change": ("reservation_changed", "変更済み"),
}


async def _last_changed_reservation(db: AsyncSession, patient_id: int, since) -> Reservation | None:
    """since からあとに変更した予約のうち、いま確定しているもの（最後に変更したものから順に見る）。

    変更の知らせの番号は、変更したときの予約のまま。そのあとスタッフが作り直した予約（担当の振替・変更の承認）は、
    今の番号の予約で見る（正解 Q35：今の予約の日時を伝える）。
    """
    logged = await db.scalars(
        select(NotificationLog.reservation_id)
        .join(Reservation, Reservation.id == NotificationLog.reservation_id)
        .where(
            Reservation.patient_id == patient_id,
            NotificationLog.event_type == "reservation_changed",
            NotificationLog.created_at >= since,
        )
        .order_by(NotificationLog.id.desc())
    )
    numbers = logged.all()
    replaced = await living_replacements(db, numbers)
    for number in numbers:
        current = Reservation.id == replaced.get(number, number)
        changed = await db.scalar(select(Reservation).where(current, Reservation.status == "CONFIRMED"))
        if changed is not None:
            return changed
    return None


async def _finished_confirmation_facts(db: AsyncSession, user_id: str, form: str) -> list[str]:
    """済んだ確認の［はい］［いいえ］が押し直されたときに伝える、済んだ旨と今の予約の日時（正解 Q35）。

    会話の状態には何も覚えず、予約表と通知の記録（直近1日）から組む。該当が無ければ何も言わない。
    """
    kind, word = _FINISHED_WORDS.get(form, (None, None))
    patient = await _find_line_patient(db, user_id) if kind else None
    if getattr(patient, "line_autopilot_enabled", None) is not True:
        return []
    since = func.now() - timedelta(days=1)
    query = select(Reservation).where(
        Reservation.patient_id == patient.id,
        Reservation.status == ("CANCELLED" if form == "cancel" else "CONFIRMED"),
    )
    if kind == "booking":
        # 予約を取った順で見る。担当の振替・変更の承認で作り直した予約は、番号だけが新しくなる
        query = query.where(Reservation.source_ref.like("line:%"), Reservation.created_at >= since).order_by(
            Reservation.created_at.desc(), Reservation.id.desc()
        )
    else:
        query = (
            query.join(NotificationLog, NotificationLog.reservation_id == Reservation.id)
            .where(NotificationLog.event_type == kind, NotificationLog.created_at >= since)
            .order_by(NotificationLog.id.desc())
        )
    done = (
        await _last_changed_reservation(db, patient.id, since)
        if form == "change"
        else (await db.execute(query.limit(1))).scalars().first()
    )
    if done is None:
        return []
    return [
        f"{_reservation_stamp(done)}のご予約は{word}です。",
        *await _other_reservations_fact(db, patient.id, done.id),
    ]


async def _handle_confirmation_postback(
    db: AsyncSession,
    event: dict,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """確認ボタンの答えを、文面の解釈を挟まずに適用する。

    ボタンにはどの場面の確認かが入っている。押した時点で会話が別の場面へ
    進んでいたら、その答えは適用せずに聞き直す（古いボタンで予約を消さない）。
    """
    if not actor_user_id:
        return
    form = (query.get("form") or [""])[0]
    answer = (query.get("answer") or [""])[0]
    if answer not in {"yes", "no"}:
        return

    expected_mode = _CONFIRM_FORM_MODES.get(form)
    if expected_mode and await get_user_mode(db, actor_user_id) != expected_mode:
        if reply_token:
            facts = await _finished_confirmation_facts(db, actor_user_id, form)
            await reply_to_line(
                reply_token,
                "\n".join(["恐れ入ります、そちらの確認はすでに終了しています。", *facts, "改めてご用件をお知らせください。"])
                if facts
                else "恐れ入ります、そちらの確認はすでに終了しています。改めてご用件をお知らせください。",
            )
        return

    # 判定済みの答えを、既存の確認処理へそのまま渡す。ボタンの答えなので、AIの「やめるか」の判定には回さない（正解 H3）
    pressed = {"form": form, "answer": answer}
    if query.get("rid"):
        pressed["reservation_id"] = query["rid"][0]
    token = _BUTTON_ANSWER.set(pressed)
    try:
        await _handle_text_message(
            {
                **event,
                "type": "message",
                "message": {"type": "text", "text": "はい" if answer == "yes" else "いいえ"},
            },
            db,
        )
    finally:
        _BUTTON_ANSWER.reset(token)


async def _handle_cancel_selection(
    db: AsyncSession,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """\u9078\u629e\u3055\u308c\u305f\u4e88\u7d04\u3092\u30ad\u30e3\u30f3\u30bb\u30eb\u78ba\u8a8d\u3078\u9032\u3081\u308b\u3002

    \u4fe1\u7528\u3059\u308b\u306e\u306f postback \u306e uid \u3067\u306f\u306a\u304f\u3001LINE \u304c\u4ed8\u4e0e\u3059\u308b\u9001\u4fe1\u8005\u306e userId\u3002
    """
    if not actor_user_id:
        return

    raw_id = (query.get("reservation_id") or [""])[0]
    try:
        reservation_id = int(raw_id)
    except (TypeError, ValueError):
        return

    patient = await _find_line_patient(db, actor_user_id)
    if not patient or not patient.line_autopilot_enabled:
        return

    reservation = await _find_owned_cancellable_reservation(db, patient.id, reservation_id)
    if not reservation:
        await reply_to_line(reply_token, "\u5bfe\u8c61\u306e\u3054\u4e88\u7d04\u304c\u898b\u3064\u304b\u308a\u307e\u305b\u3093\u3067\u3057\u305f\u3002\u304a\u624b\u6570\u3067\u3059\u304c\u3082\u3046\u4e00\u5ea6\u304a\u77e5\u3089\u305b\u304f\u3060\u3055\u3044\u3002")
        return

    await _ask_to_cancel(db, user_id=actor_user_id, reply_token=reply_token, reservations=[reservation])


async def _handle_change_selection(
    db: AsyncSession,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """一覧のボタンで選ばれた予約の変更を始める。持ち主を必ず照合する。"""
    if not actor_user_id:
        return
    try:
        reservation_id = int((query.get("reservation_id") or [""])[0])
    except (TypeError, ValueError):
        return
    patient = await _find_line_patient(db, actor_user_id)
    if not patient or not patient.line_autopilot_enabled:
        return
    reservation = await _find_owned_cancellable_reservation(db, patient.id, reservation_id)
    if not reservation:
        await reply_to_line(reply_token, "対象のご予約が見つかりませんでした。お手数ですがもう一度お知らせください。")
        return
    await _begin_change_for(
        db,
        user_id=actor_user_id,
        reply_token=reply_token,
        patient=patient,
        reservation=reservation,
        text="",
    )


async def _change_postback_target(
    db: AsyncSession,
    actor_user_id: str | None,
    reply_token: str | None,
) -> Reservation | None:
    """変更のボタンが押された予約。変更の途中でなければ（古いボタン）何もしない。持ち主を必ず照合する。"""
    if not actor_user_id:
        return None
    patient = await _find_line_patient(db, actor_user_id)
    if not patient or not patient.line_autopilot_enabled:
        return None
    state = await get_user_state(db, actor_user_id)
    reservation_id = (state.get("draft") or {}).get("autopilot_change_reservation_id")
    reservation = None
    if state.get("mode") == "autopilot_change_datetime" and reservation_id:
        reservation = await _find_owned_cancellable_reservation(db, patient.id, int(reservation_id))
    if reservation is None and reply_token:
        await reply_to_line(reply_token, "恐れ入ります、そちらのご案内はすでに終了しています。改めてご用件をお知らせください。")
    if is_hotpepper_booking(reservation):
        # 変更の話を始めたあとに、ホットペッパーの予約と分かった（正解 F14・CD61）
        await _guide_hotpepper_booking(db, user_id=actor_user_id, reply_token=reply_token, reservations=[reservation])
        return None
    return reservation


async def _handle_change_item_postback(
    db: AsyncSession,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """どこを変えるか（日時・施術時間・メニュー・施術者）のボタン（正解 F7）。"""
    item = (query.get("item") or [""])[0]
    if item not in {key for key, _label in _CHANGE_ITEMS}:
        return
    reservation = await _change_postback_target(db, actor_user_id, reply_token)
    if reservation is None:
        return
    if item == "practitioner":
        await merge_user_draft(db, actor_user_id, {}, drop=(change_draft.KEY,))
        await _offer_practitioner_choice(db, user_id=actor_user_id, reply_token=reply_token, reservation=reservation)
        return
    # ［日時を変更したい］は、ここまでに頼まれた担当・施術時間・メニューのまま日時だけを聞く（原則1）。
    # ほかのボタンは、今の予約のその項目だけの話（F6・F7）なので、頼まれていた内容も捨てる
    drop = _CHANGE_PENDING_KEYS if item == "datetime" else (*_CHANGE_PENDING_KEYS, change_draft.KEY)
    await merge_user_draft(db, actor_user_id, {_CHANGE_ASKED_KEY: item}, drop=drop)
    if not reply_token:
        return
    if item == "menu":
        plan = ReplyPlan(ask="ご希望のメニューをお選びください。", ask_about="メニュー", keep=["メニュー"])
        autopilot_log.note("plan", form="change_menu", plan=plan)
        await reply_text_with_quick_reply(
            reply_token, await _polished_from_plan(plan), _menu_kind_quick_reply_items("change_menu")
        )
        return
    # 日時・施術時間は文字で受ける（正解 D7）
    plan = _change_duration_question_plan() if item == "duration" else _change_datetime_question_plan()
    await reply_to_line(reply_token, await _polished_from_plan(plan))


async def _handle_change_practitioner_postback(
    db: AsyncSession,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """担当の変更で選ばれた施術者。同じ時刻で探し、空いていなければ近い枠を候補にする。"""
    try:
        practitioner_id = int((query.get("id") or [""])[0])
    except (TypeError, ValueError):
        return
    reservation = await _change_postback_target(db, actor_user_id, reply_token)
    if reservation is None:
        return
    practitioner = await db.get(Practitioner, practitioner_id)
    if practitioner is None or not (practitioner.is_active and practitioner.is_visible):
        await _offer_practitioner_choice(db, user_id=actor_user_id, reply_token=reply_token, reservation=reservation)
        return
    start = reservation.start_time.astimezone(JST)
    await _complete_autopilot_reschedule(
        db,
        reservation=reservation,
        desired_date=start.date().isoformat(),
        desired_time=start.strftime("%H:%M"),
        user_id=actor_user_id,
        reply_token=reply_token,
        preferred_practitioner_id=practitioner.id,
    )


async def _handle_change_menu_postback(
    db: AsyncSession,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """メニューの変更で選ばれた保険診療／自費診療／相談したい（正解 F7・C10・C11）。"""
    kind = (query.get("kind") or [""])[0]
    if kind not in _MENU_KIND_LABELS:
        return
    reservation = await _change_postback_target(db, actor_user_id, reply_token)
    if reservation is None:
        return
    await _offer_menu_change(db, user_id=actor_user_id, reply_token=reply_token, reservation=reservation, kind=kind)


# リッチメニューの「予約/変更」で、予約がある人に出すボタン（正解 F11）
_ENTRY_CHOICES = (("new", "新しく予約する"), ("change", "予約を変更する"))


# ── 会話の外で日時・時刻・分数・担当だけを言われたときの2択（正解 Q19・Q21・IN03・IN45） ──
# 上の _ENTRY_CHOICES と同じ2つのボタンを、言われた内容を覚えたまま出す。文の読み分けと覚える形は services/entry_choice.py

_ENTRY_CHOICE_MODE = "autopilot_entry_choice"  # 答え待ちの場面。途中の場面と同じに、日をまたいだら捨てる（Q43・X9）
_ENTRY_KEPT_KEY = "autopilot_entry_kept"  # 覚えた内容（下書きの date・time には入れない。どちらの手続きにもまだ混ぜない）
_ENTRY_OPEN_KEY = "autopilot_entry_open_on"  # 新しい予約の入口（メニューのボタン・2択）を出した日。そのあとの日時は新しい予約（P06〜P08）
_OPENINGS_ANSWERED_KEY = "autopilot_openings_answered"  # 空きを答えた日と時刻。次の1通の時刻は、その日の新しい予約（Q19）
_JUST_CHANGED_KEY = "autopilot_changed_at"  # 予約の変更を終えた時刻。次の1通の日時は、その予約の続き（P03・Q21・IN45）


async def _mark_entry_opened(db: AsyncSession, user_id: str) -> None:
    await merge_user_draft(db, user_id, {_ENTRY_OPEN_KEY: now_jst().date().isoformat()})


def _entry_kept_today(state: dict | None) -> dict | None:
    """2択のために覚えた内容。今日聞いたものでなければ使わない（正解 X9・Q43）。"""
    kept = ((state or {}).get("draft") or {}).get(_ENTRY_KEPT_KEY)
    if isinstance(kept, dict) and kept.get("asked_on") == now_jst().date().isoformat():
        return kept
    return None


def _said_just_before(at: Any) -> bool:
    """直前の案内（空きの答え・変更の完了）から、続きの話と読める時間のうちか。遅刻の案内と同じ1時間。"""
    try:
        said_at = datetime.fromisoformat(str(at))
    except ValueError:
        return False
    return timedelta(0) <= now_jst() - said_at < _LATE_NOTICE_FOLLOWUP_WINDOW


def _says_new_booking(text: str) -> bool:
    """新しい予約を指す言葉があるか（「新しくじゃなくて」は数えない）。"""
    body = entry_choice.without_declined_new(text)
    return bool(_WANTS_NEW_BOOKING.search(body)) or entry_choice.says_new_booking(body)


# 「施術時間を90分に延ばして」「30分に短くして」：今ある長さが無ければ言えない（A18）。分数の無い「短くして」は A97 なので含めない。
# 「腰を伸ばして」を長さの話と読まないよう、時間・分・予約・日の言葉に続くものだけ
_STRETCHES_LENGTH = re.compile(
    r"(?:時間|\d\s*分|予約|日|枠)(?:[をにもへ、\s]|まで|ほど|くらい|ぐらい|だけ|もう少し|少し|ちょっと|\d+\s*(?:時間|分)半?)*[延伸]ば"
    r"|\d\s*分(?:間)?(?:[にへ]|まで|ほど|くらい|ぐらい|だけ)?(?:短く|長く)(?:し|でき)"
)


def _asks_to_move_or_resize(text: str) -> bool:
    """今ある予約を、今の時刻・長さから動かす言い方か（ずらす・半分・もっと早く・「予約の時間を30分に」。A17〜A19・A27）。

    「30分にして」「施術時間を短くして」のように、予約とも変更とも書いていない分数・長さだけの文は、ここに入れない（A59・A97・IN15）。
    """
    body = unicodedata.normalize("NFKC", text or "")
    return bool(
        _shift_request_minutes(text)
        or _shift_word_without_amount(text)
        or _slides_without_direction(text)
        or _relative_words_direction(body)
        or _ratio_request(text)
        # 「予約を30分に短くしたい」「予約を90分に延ばしたい」も、予約と書いてある長さの話（A18）
        or ("予約" in text and (_asks_duration_change(text) or re.search(r"(?:短く|長く)(?:し|でき)|[延伸]ば", text)))
        or _STRETCHES_LENGTH.search(body)
    )


async def _wish_fields(db: AsyncSession, text: str, parsed: dict | None) -> dict[str, dict]:
    """この1通で言われた予約の内容を、種類ごとに。文に無いもの（AI が補った今日の日付・いつもの分数）は入れない（B2・Q19）。"""
    body = unicodedata.normalize("NFKC", text or "")
    parsed = parsed or {}
    word, field = entry_choice.words_of, entry_choice.field
    filters = build_slot_filters(parsed.get("constraints"))
    right_away = shorten_offer.right_away_requested(body)
    said: dict[str, dict] = {}

    day, days = _parse_iso_date(parsed.get("date")), word("days", body)
    excluded = bool(days and "以外" in days)
    if day and not excluded and (_mentions_explicit_date(body) or (not right_away and _says_a_date(body))):
        said["date"] = field(_format_date_with_weekday_jp(day), entry_choice.date_words(day))
    elif days:
        refused = _REFUSED_SIDE.match(body.partition(days)[2])  # 「土日は無理です」を「土日ですね」と返さない（B2）
        said["days"] = field(None if excluded or refused else days, days)

    span, period = word("range", body), word("period", body)
    clock = parsed.get("time")
    if span:
        said["range"] = field(span, span)
    elif clock and (
        _mentions_clock_time(body)
        # 日本語でない時刻（「下午两点」）。時間帯だけの文に AI が入れた時刻は、本人の言葉ではない
        or (_says_a_time(body) and not right_away and (not period or not re.search(r"[ぁ-んァ-ヶ]", body)))
    ):
        said["time"] = field(str(clock)[:5], entry_choice.time_words(str(clock)))
    elif period:
        said["period"] = field(period, period)
    elif (filters.window_start_min is not None or filters.window_end_min is not None) and not right_away:
        said["range"] = field(None, "")
    if right_away:
        words = word("right_away", body) or "このあとすぐ"
        said["right_away"] = field(None, words)

    minutes = _stated_duration(body, parsed)
    if minutes:
        said["minutes"] = field(f"{minutes}分", f"{minutes}分")
    elif shorten_offer.short_wording(body) or filters.duration_flexible or word("shorter", body):
        said["shorter"] = field(None, word("shorter", body) or "短い時間でも")

    if await _nomination_released(db, body, parsed):
        said["anyone"] = field(None, word("anyone", body) or "誰でもいい")
    else:
        named = await _extract_requested_practitioner(db, body, parsed) if _may_name_practitioner(body, parsed) else None
        if named is not None:
            said["practitioner"] = field(f"{named.name}先生", f"{named.name}先生で")
        elif previous := word("previous", body):
            said["previous"] = field(None, previous)

    menu = await _menu_named_in_text(db, body)
    kind = _MENU_KIND_ASKED.search(body) or re.search(r"(自費|保険)診療", body)
    if menu is not None:
        said["menu"] = {**field(menu.name, f"{menu.name}で"), "kind": await _menu_side(db, menu)}
    elif kind:
        side = "self" if kind.group(1) == "自費" else "insurance"
        said["menu"] = {**field(_MENU_KIND_LABELS[side], f"{_MENU_KIND_LABELS[side]}で"), "kind": side}
    if people := word("people", body):
        said["people"] = field(None, people)
    return said


def _speaks_of_missing_the_day(text: str) -> bool:
    """予約の日に来られない・別の日にしたい・今日は無理、という文か（A38・A53・A54・A65・A92）。どれも今ある予約があって言えること。"""
    return bool(
        _SAYS_CANNOT_COME.search(_joined_text(text))
        or entry_choice.after_another_day(text) is not None
        or _declines_today(text)
    )


def _tells_being_late(text: str) -> bool:
    """遅刻の連絡か。日を言っていても受ける（「明日遅刻しそう」・正解 I4・A36）。"""
    return _is_late_notice(text) or _is_late_notice(entry_choice.without_day_words(text))


# 遅くなることを訳に、別の日時を頼んでいる文
_WISHES_ANOTHER_TIME = re.compile(r"たい(?!へん)|ほしい|欲しい|別の?日|[他ほ]か?の日|(?:が|で)(?:いい|良い|よい)|ずら")


def _tells_late_with_the_day(text: str) -> bool:
    """日を言っている遅刻の連絡だけの文か（「明日10分くらい遅れるかもしれません」）。予約がある人の、手続きの外の文に使う。"""
    said = _joined_text(text)
    return _tells_being_late(text) and not _WISHES_ANOTHER_TIME.search(said) and not _has_change_intent(text)


def _asks_but_wishes(said: str, fields: dict) -> bool:
    """たずねる形でも希望として受ける文か：分数だけの「30分でもいいですか？」（A59）・「15時お願いできますか」（A47）・「このあとすぐ行けますか」（A95）。"""
    return (
        set(fields) <= {"minutes", "shorter"}
        or "right_away" in fields
        or (entry_choice.asks_a_favor(said) and classify_question(said) is None)
    )


def _only_mentions_a_day(said: str, fields: dict, parsed: dict) -> bool:
    """予約の希望ではなく、話の中に日が出てきただけの文か（「明日は雨ですね」「明日よろしくお願いします」）。"""
    return (
        parsed.get("intent") in {"question", "other"}
        and not parsed.get("has_reservation_intent")
        and not (entry_choice.asks_a_favor(said) and classify_question(said) is None)
        and not entry_choice.only_the_wish(said, fields)
    )


async def _read_wish_outside_talk(
    db: AsyncSession,
    *,
    user_id: str,
    patient: Patient,
    text: str,
    parsed: dict | None,
    state: dict,
    late_notice_answered: bool,
    waits_for_opening: bool = False,
) -> dict:
    """これからの予約がある人が手続きの外で言った文が、新しい予約・今ある予約の変更・どちらとも書いていない、のどれか。

    言葉で決まるものを先に外し、残りを「どちらとも書いていない」とする（原則2。AI の intent には決めさせない）。返すもの：
    - {}：今までの道のまま（取消・変更・予約したい・たずねる文・雑談など、読み取りがもう合っているもの）
    - {"intent": …}：書いてあること・直前の案内から決まる向きに、読み取りを直す
    - {"late": True}：遅刻の連絡
    - {"kept": …, "price": …}：内容を覚えて2択を出す
    """
    context = state.get("context_data") or {}
    openings, changed_at = context.get(_OPENINGS_ANSWERED_KEY) or {}, context.get(_JUST_CHANGED_KEY)
    for key in (_OPENINGS_ANSWERED_KEY, _JUST_CHANGED_KEY):
        if context.get(key):
            await set_context_value(db, user_id, key, None)  # 効くのは、案内の次の1通だけ
    said = entry_choice.without_price(text)
    upcoming = await _find_upcoming_reservations(db, patient.id) if said else []
    if not upcoming:
        return {}
    parsed = parsed or {}
    intent = parsed.get("intent")
    # 取消の話
    if intent == "cancel" or _asks_to_cancel(text, parsed) or _has_cancellation_intent(text):
        return {}
    new_words = _says_new_booking(text)
    if not new_words and _extends_own_booking(text) and not shorten_offer.is_price_topic(text):
        # 「明日の予約、延長できますか」。延ばせるのは今ある予約だけ。AI が質問・新しい予約と読んでも変更として受ける（D22）
        return {"intent": "change"}
    # 変更の言葉がある
    if _asks_to_move_or_resize(text):
        # ずらす・半分・もっと早く は、今ある予約があって言えること。AI が新しい予約と読んでも変更として受ける（A17・A19・A27）
        return {} if new_words or intent in {"change", "question", "other"} else {"intent": "change"}
    if _has_change_intent(text) or _wants_change_in_words(text):
        return {}
    fields = await _wish_fields(db, said, parsed)
    # 新しい予約の言葉がある（A81・A94・A26）
    if new_words or entry_choice.says_the_usual(said):
        return {"intent": "new"} if intent == "change" else {}
    # 今ある予約を名指ししている・その日時を言って別の日時を言っている（A48・A49）
    joined = _joined_text(text)
    if (
        _reservations_at_original_time(parsed, upcoming)
        or _POINTS_AT_EXISTING_RESERVATION.search(unicodedata.normalize("NFKC", text or ""))
        or _NAMES_BY_DATETIME.search(joined)
        or entry_choice.moves_from_one_to_another(text)
    ):
        stays = intent in {"question", "other"} or entry_choice.asks(text) or not entry_choice.has_wish(fields)
        return {} if stays else {"intent": "change"}
    # 「行けなくなったので◯日に」「別の日で」は、今ある予約があって言えること（正解 Q03・IN01・IN27・A53・A54・A65）
    cannot_come, after = _SAYS_CANNOT_COME.search(joined), entry_choice.after_another_day(text)
    if cannot_come or after is not None:
        rest = joined[cannot_come.end():] if after is None else after
        asked_after = await _wish_fields(db, rest, parsed)
        if after is None and not entry_choice.has_wish(asked_after) and not _says_a_date(rest):
            # 「行けなくなりました」だけなら取消の確認（正解 Q03・A38）。「行けないかも」は言い切っていない（I6・A92）
            if intent in {"question", "other"} or entry_choice.asks(text):
                return {}
            return {"intent": "change", "date": None} if entry_choice.not_sure(text) else {"intent": "cancel"}
        if "date" in asked_after:
            return {"intent": "change"}
        # 「今日行けなくなったので別の日で」の今日は、希望の日ではない。日が決まっていなければ、何日にするかから聞く（A65）
        return {"intent": "change", "date": None, **({} if after is None else {"time": None})}
    if not entry_choice.has_wish(fields):
        return {}
    # 日を言っている遅刻の連絡（「明日遅刻しそう」・正解 I4・A36）
    if _tells_being_late(text):
        return {"late": True}
    # 「今日は無理です」は、今日を断っている文。今日を希望の日と読まない（取消とも変更とも決めず、変更の聞き返しへ・A92）
    if _declines_today(said) and set(fields) == {"date"} and fields["date"]["words"] == entry_choice.date_words(now_jst().date()):
        return {} if intent in {"question", "other"} else {"intent": "change", "date": None, "time": None}
    # 遅刻の案内のすぐ後は、今ある予約の話（Q21・Q31・P32）
    if late_notice_answered:
        return {} if intent == "question" else {"intent": "change"}
    # 「空いたら教えて」（正解 CD59・CD104）。空きをたずねる文と同じに、空き待ちを断って近い空きを出す。読み取りは
    # _wish_beside_opening_notice が決めている
    if waits_for_opening:
        return {}
    # 空き・予約できるかをたずねる文（A35）。今ある予約には触れない
    if entry_choice.asks_about_openings(said, set(fields)):
        if intent != "change":
            return {}
        return {"intent": "question" if classify_question(text) == "availability" else "new"}
    # 空きを答えたすぐ後は、その日の新しい予約の話（Q19）
    if _said_just_before(openings.get("at")) and intent != "question":
        day = {} if {"date", "days", "right_away"} & set(fields) else {"date": openings.get("date")}
        return {"intent": "new", **day}
    # 変更を終えたすぐ後は、いま変えた予約の続き（P03・Q21・IN45）
    if _said_just_before(changed_at) and intent != "question":
        return {"intent": "change"}
    # 新しい予約の入口を通ったあと（P06〜P08）
    if (state.get("draft") or {}).get(_ENTRY_OPEN_KEY) == now_jst().date().isoformat():
        return {"intent": "new"} if intent == "change" else {}
    if _only_mentions_a_day(said, fields, parsed):
        return {}
    if entry_choice.asks(said) and not _asks_but_wishes(said, fields):
        # 営業時間・出勤・予約の内容などの質問。料金だけは、答えと2択を1通にまとめる（A63）
        if intent == "question" or classify_question(said) not in {None, PRICE_CATEGORY}:
            return {}
    kept = entry_choice.keep(said, parsed, fields, now_jst().date())
    return {"kept": kept, "price": said != text}


def _kept_on_first_day(kept: dict, day: date | None) -> dict:
    """「1日」が何月の1日かを確かめたあとの、覚えた内容（正解 A68）。違うと言われた（day が None）なら、日だけを外す。"""
    body = unicodedata.normalize("NFKC", str(kept.get("text") or "")).replace("一日", "1日")
    fields = {key: value for key, value in (kept.get("fields") or {}).items() if key not in {"date", "days"}}
    parsed = {key: value for key, value in (kept.get("parsed") or {}).items() if key != "date"}
    if day is None:
        return {**kept, "text": re.sub(_BARE_FIRST_DAY.pattern + "[のはでに]?", "", body, count=1), "parsed": parsed, "fields": fields}
    words = entry_choice.date_words(day)
    fields["date"] = entry_choice.field(_format_date_with_weekday_jp(day), words)
    return {
        **kept,
        "text": _BARE_FIRST_DAY.sub(words, body, count=1),
        "parsed": {**parsed, "date": day.isoformat()},
        "fields": fields,
    }


async def _ask_which_first_day(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    pending: date,
    kept: dict | None,
    request_id: str | None = None,
) -> None:
    """「1日」が何月の1日かを確かめる（正解 E2・A68）。kept は、確かめたあとで使う、一緒に言われた内容。"""
    await merge_user_draft(
        db,
        user_id,
        {"autopilot_pending_date": pending.isoformat(), **({_ENTRY_KEPT_KEY: kept} if kept else {})},
        request_id,
        drop=() if kept else (_ENTRY_KEPT_KEY,),
    )
    await set_user_mode(db, user_id, "autopilot_date_confirm", request_id)
    await _reply_plan(reply_token, "date", _date_confirmation_plan(pending))


async def _ask_entry_choice(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    kept: dict,
    price: str | None = None,
    unclear: int = 0,
) -> None:
    """言われた内容を覚えたまま、［新しく予約する］［予約を変更する］で聞く（正解 Q19・Q21・IN03）。予約には触らない。

    price は料金の決まった案内（A63）。AI に言い直させず、そのまま先に置いて1通にまとめる（B6）。
    """
    upcoming = await _find_upcoming_reservations(db, patient.id)
    await clear_user_draft(db, user_id)
    await merge_user_draft(
        db, user_id, {_ENTRY_KEPT_KEY: kept, **({_CONFIRM_UNCLEAR_KEY: unclear} if unclear else {})}
    )
    await set_user_mode(db, user_id, _ENTRY_CHOICE_MODE)
    booked = [_reservation_stamp(reservation) for reservation in upcoming[:_MAX_LISTED_RESERVATIONS]]
    plan = entry_choice.question_plan(kept.get("fields") or {}, booked)
    autopilot_log.note("plan", form="entry", plan=plan)
    if not reply_token and not _DEFERRED_REPLY_USER.get():
        return
    body = await _polished_from_plan(plan)
    await reply_text_with_quick_reply(
        reply_token,
        f"{price}\n\n{body}" if price else body,
        _postback_items((f"action=entry&choice={choice}", label) for choice, label in _ENTRY_CHOICES),
    )


async def _menu_change_to_kind(
    db: AsyncSession, reservation: Reservation, kind: str, minutes: int | None = None
) -> dict | None:
    """日時などと一緒に言われたメニュー（自費／保険）への切り替え（正解 F7）。今と同じ側なら None（そのまま）。"""
    current = await db.get(Menu, reservation.menu_id) if reservation.menu_id else None
    if current is not None and await _menu_side(db, current) == kind:
        return None
    menu = await _menu_for_kind_and_minutes(db, kind, minutes or _reservation_minutes(reservation))
    return {"kind": kind, "menu": menu} if menu is not None else None


async def _answer_entry_choice(
    db: AsyncSession,
    *,
    event: dict,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    choice: str,
    kept: dict,
    target: Reservation | None = None,
) -> None:
    """2択の答え。覚えた内容を入れて、選ばれたほうのいつもの道へ進む（正解 Q19・Q21）。

    新しい予約・変更の確認や候補、取れないときの伝え方（過ぎた日時・休診日・15分前など）は、どちらもいつもの処理がそのまま行う。
    ここで予約は書かない。target は、答えの文が名指しした、変える予約。
    """
    clear_debounce(user_id)
    await clear_user_draft(db, user_id)
    await set_user_mode(db, user_id, "idle")
    reading = entry_choice.as_reading(kept, choice)
    fields = kept.get("fields") or {}
    menu_kind = (fields.get("menu") or {}).get("kind")
    if choice == entry_choice.CHANGE:
        upcoming = await _find_upcoming_reservations(db, patient.id)
        if not upcoming:
            await _reply_no_reservation_found(
                db, user_id=user_id, reply_token=reply_token, notification=f"LINE変更要確認: {patient.name}様"
            )
            return
        if target is None and len(upcoming) > 1:
            # 2件以上。内容を覚えたまま、どの予約かを選んでもらう（正解 X1）
            wish = await _change_wish_with_conditions(db, kept["text"], reading, upcoming) or {}
            if not wish.get("shift"):
                wish.update({key: reading[key] for key in ("date", "time") if reading.get(key)})
            window = None if reading.get("time") else _vague_time_window(kept["text"]) or _stated_time_range(reading)
            if window:
                wish["window"] = list(window)
            if menu_kind:
                wish["menu_kind"] = menu_kind
            await _start_change_selection(
                db, user_id=user_id, reply_token=reply_token, reservations=upcoming, wish=wish or None
            )
            return
        target = target or upcoming[0]
        if menu_kind and set(fields) <= {"menu", "people"}:
            await _offer_menu_change(
                db, user_id=user_id, reply_token=reply_token, reservation=target, kind=menu_kind
            )
            return
        if menu_kind:
            reading["menu_kind"] = menu_kind
        await merge_user_draft(
            db, user_id, {"autopilot_change_reservation_id": target.id, _CHANGE_ASKED_KEY: "what"}
        )
        await set_user_mode(db, user_id, "autopilot_change_datetime")
    token, pressed = _ENTRY_ANSWER.set(reading), _BUTTON_ANSWER.set(None)  # 流すのは覚えた文。押した「はい」の答えにしない
    try:
        await _handle_text_message(
            {**event, "type": "message", "message": {"type": "text", "text": kept["text"]}}, db
        )
    finally:
        _ENTRY_ANSWER.reset(token)
        _BUTTON_ANSWER.reset(pressed)


async def _handle_entry_choice_reply(
    db: AsyncSession,
    *,
    event: dict,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
    parsed_intent: dict | None,
    draft: dict,
    told_limit: bool = False,
) -> str:
    """2択の答え待ちに届いた、ボタンでない返事（正誤表 P08）。予約には触らない。

    日時・担当・メニュー・施術時間を言われたら、覚えた内容に足して、新しい予約として進める（正解 Q13・A94）。2択を出し直すのは、
    「誰でもいい」だけ（A71）・上限より長い施術時間を伝えた1通（told_limit・A16）・質問に答えたあと（Q27）・読めない返事（I1）のとき。

    - "replied"：返事まで済ませた
    - "moved"：2択から離れた話。覚えた内容を捨てて手続きの外に戻した（呼び出した側が、いつもの道で受ける）
    """
    parsed = parsed_intent or {}

    async def leave() -> str:
        await clear_user_draft(db, user_id)
        await set_user_mode(db, user_id, "idle")
        return "moved"

    async def go_on(choice: str, kept: dict, target: Reservation | None = None) -> str:
        if choice == entry_choice.NEW and has_wish and _mentions_bare_first_day(said):
            # 「1日の午後で」は、何月の1日かを先に確かめる。確かめたあとは、2択に戻さず新しい予約として進む（E2・A68）
            await _ask_which_first_day(
                db, user_id=user_id, reply_token=reply_token, pending=_next_first_day(today), kept={**kept, "choice": choice}
            )
            return "replied"
        await _answer_entry_choice(
            db, event=event, user_id=user_id, reply_token=reply_token, patient=patient, choice=choice, kept=kept,
            target=target,
        )
        return "replied"

    kept = _entry_kept_today({"draft": draft})
    if kept is None or _asks_to_cancel(text, parsed) or _has_cancellation_intent(text):
        return await leave()
    if _tells_being_late(text) or _tells_expected_arrival(text):
        # 遅刻の連絡（A36・A89・A90）。いつもの返事をして、2択を出し直す
        await create_notification(db, "line_manual_mode", f"LINE遅刻の連絡: {patient.name}様")
        await _answer_and_reshow_question(
            db, user_id=user_id, reply_token=reply_token, answer=await _polished_from_plan(_late_notice_plan()),
            mode=_ENTRY_CHOICE_MODE,
        )
        return "replied"
    if (
        parsed.get("needs_human")
        or _requires_human_priority(parsed, text)
        or _asks_to_move_or_resize(text)
        or _speaks_of_missing_the_day(text)
    ):
        return await leave()

    said = entry_choice.without_price(text)
    fields = await _wish_fields(db, said, parsed)
    has_wish = entry_choice.has_wish(fields) and not _only_mentions_a_day(said, fields, parsed)
    today = now_jst().date()
    choice = entry_choice.read_choice(
        said,
        wants_change=_wants_change_in_words(text),
        wants_new=_says_new_booking(text) or entry_choice.says_the_usual(said),  # 「いつもので」は新しい予約（A26）
    )
    if choice:
        target = None
        if choice == entry_choice.CHANGE:
            pointed = _reservations_pointed_at(text, parsed, await _find_upcoming_reservations(db, patient.id))
            if pointed and (parsed.get("current_date") or parsed.get("current_time")) and has_wish:
                return await leave()  # 「12/29の予約を15時に変更」。元の日時も先の日時も言っている
            if len(pointed) == 1:
                target, has_wish = pointed[0], False
        if has_wish:
            kept = entry_choice.fold(kept, said, parsed, fields, today)
        return await go_on(choice, kept, target)

    about_openings = classify_question(text) == "availability" or (
        parsed.get("intent") == "question" and entry_choice.asks_about_openings(said, set(fields))
    )
    asks_something = entry_choice.asks(said) and (not has_wish or classify_question(said) is not None)
    if about_openings or (asks_something and not (has_wish and _asks_but_wishes(said, fields))):
        # 途中の質問には答えて、2択を出し直す（Q27。覚えた内容は変えない）
        facts = await collect_question_facts(
            db,
            text,
            parsed,
            previous_category="availability" if about_openings else None,
            patient_id=patient.id,
            conversation_date=_parse_iso_date((kept.get("parsed") or {}).get("date")),
        )
        if facts:
            situation = "reservation_status" if facts.get("category") == "reservation_status" else "answer_question"
            answer = await _compose_autopilot_reply(situation, {**facts, "patient_message": text}, parsed)
            await _answer_and_reshow_question(
                db, user_id=user_id, reply_token=reply_token, answer=answer, mode=_ENTRY_CHOICE_MODE
            )
            return "replied"
        if not has_wish and await _asks_what_is_not_decided(db, text, parsed):
            await _send_to_the_phone_and_reshow(
                db, user_id=user_id, reply_token=reply_token, patient=patient, mode=_ENTRY_CHOICE_MODE
            )
            return "replied"
    # AI が返信不要と読んでも、承知の一言は2択への返事。無言にせず、下で出し直す（A04・Q30）
    needs_no_reply = parsed.get("reply_action") == "no_reply" and not confirmation.agrees_only(text, confirmation.BOOKING)
    if not has_wish and (entry_choice.only_thanks(text) or needs_no_reply):
        return "replied"  # お礼・了解だけ。返信せず、2択はそのまま（A37・A43・A51）
    if has_wish:
        if said != text and not (_PRICE_BESIDE_WISH.get() or {}).get("price"):
            # 料金の決まった案内は、次に出す文の頭に置く（A63・B6）
            await create_notification(db, "line_manual_mode", f"LINE料金問い合わせ: {patient.name}様")
            _place_answer_first(await build_price_guidance_message(db))
        kept = entry_choice.fold(kept, said, parsed, fields, today)
        if told_limit or set(fields) <= {"anyone", "people"}:
            await _ask_entry_choice(db, user_id=user_id, reply_token=reply_token, patient=patient, kept=kept)
            return "replied"
        return await go_on(entry_choice.NEW, kept)
    # どちらとも読めない返事。1回目は出し直し、続いたら「最初からやり直し」・電話（I1・Q30）
    unclear = int(draft.get(_CONFIRM_UNCLEAR_KEY) or 0) + 1
    if unclear < _CONFIRM_UNCLEAR_LIMIT:
        await _ask_entry_choice(
            db, user_id=user_id, reply_token=reply_token, patient=patient, kept=kept, unclear=unclear
        )
        return "replied"
    await _handoff_autopilot_to_human(
        db,
        user_id=user_id,
        reply_token=reply_token,
        patient=patient,
        text=text,
        parsed_intent=parsed_intent,
        notification=f"LINE確認の返答が読み取れず: {patient.name}様",
    )
    return "replied"


async def _ask_new_booking_menu(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
    text: str,
) -> None:
    """新しい予約の入口。いつもの・リピーターにはメニューのボタン（正解 C9）、初回の人には日時を聞く（正解 C7）。"""
    if _ONE_PERSON_NOTICE.get():
        # 本人確認の途中で人数・同伴を言われた人（正解 A50 の P36〜P38）。会話はまだ idle なので、ここで印を残す
        await merge_user_draft(db, user_id, {_ONE_PERSON_NOTE_KEY: now_jst().date().isoformat()})
    if not reply_token:
        return
    quick_items = await _build_menu_quick_reply_items(db, line_user_id=user_id, patient=patient)
    if quick_items:
        await reply_text_with_quick_reply(
            reply_token,
            await _compose_autopilot_reply("ask_menu", {"patient_name": patient.name, "patient_message": text}),
            quick_items,
        )
        return
    # 初回は60分と決まっているので、施術時間は聞かない（正解 A4・Q33）
    _ASKED_DATE_AT_ENTRY.set(True)
    await reply_to_line(
        reply_token,
        await _compose_autopilot_reply(
            "ask_datetime",
            {"patient_name": patient.name, "patient_message": text, "missing_fields": ["date", "time"]},
        ),
    )


async def _start_change_from_entry(
    db: AsyncSession,
    *,
    user_id: str,
    reply_token: str | None,
    reservations: list[Reservation],
) -> None:
    """入口から変更を始める。予約が1件ならどこを変えるかを聞き（正解 F7）、2件以上ならどの予約かを選んでもらう（正解 X1）。"""
    await merge_user_draft(db, user_id, {}, drop=(change_draft.KEY,))
    if len(reservations) == 1:
        await _ask_change_item(db, user_id=user_id, reply_token=reply_token, reservation=reservations[0])
        return
    await _start_change_selection(db, user_id=user_id, reply_token=reply_token, reservations=reservations)


async def _handle_entry_postback(
    db: AsyncSession,
    event: dict,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """［新しく予約する］［予約を変更する］（正解 F11）。"""
    choice = (query.get("choice") or [""])[0]
    if choice not in {key for key, _label in _ENTRY_CHOICES} or not actor_user_id:
        return
    patient = await _find_line_patient(db, actor_user_id)
    if not patient or not patient.line_autopilot_enabled:
        return
    # 新しい予約の途中の「変更したい」で聞かれた［新しく予約する］は、内容を覚えたまま、さっきの質問に戻る（Q41）
    state = await get_user_state(db, actor_user_id)
    keep = bool((state.get("context_data") or {}).get(_ENTRY_KEEP_DRAFT_KEY))
    await set_context_value(db, actor_user_id, _ENTRY_KEEP_DRAFT_KEY, None)
    if keep and choice == "new" and state.get("mode") in _NEW_BOOKING_MODES:
        saved = (state.get("context_data") or {}).get(_LAST_PROMPT_KEY)
        if reply_token and isinstance(saved, list) and saved:
            await _reply_messages(reply_token, [m for m in saved if isinstance(m, dict)])
            _I6_THIS_TURN.set(True)
            return
    # 日時などを覚えたまま聞いた2択（正解 Q19）。その2択の答え待ちのときだけ、覚えた内容を使う（古いボタンでは使わない）
    waiting = state.get("mode") == _ENTRY_CHOICE_MODE and not _conversation_is_expired(state)
    kept = _entry_kept_today(state) if waiting else None
    if kept:
        await _answer_entry_choice(
            db, event=event, user_id=actor_user_id, reply_token=reply_token, patient=patient, choice=choice, kept=kept
        )
        return
    await clear_user_draft(db, actor_user_id)
    await set_user_mode(db, actor_user_id, "idle")
    _ONE_PERSON_NOTICE.set(None)  # 入口のボタンは会話の始まり。前に言われた人数は持ち越さない
    upcoming = await _find_upcoming_reservations(db, patient.id) if choice == "change" else []
    if upcoming:
        await _start_change_from_entry(db, user_id=actor_user_id, reply_token=reply_token, reservations=upcoming)
        return
    if choice == "change":
        # ［予約を変更する］を押したときには予約が無くなっていた。文字の「変更したい」と同じに受ける
        # （正解 Q09。Claude Code が決めたこと：変更を選んだ人に、新しい予約の質問をしない）
        await _reply_no_reservation_found(
            db, user_id=actor_user_id, reply_token=reply_token, notification=f"LINE変更要確認: {patient.name}様"
        )
        return
    await _mark_entry_opened(db, actor_user_id)
    await _ask_new_booking_menu(
        db, user_id=actor_user_id, reply_token=reply_token, patient=patient, text=_ENTRY_CHOICES[0][1]
    )


async def _handle_menu_kind_postback(
    db: AsyncSession,
    event: dict,
    query: dict,
    reply_token: str | None,
    actor_user_id: str | None,
) -> None:
    """新しい予約で選ばれた保険診療／自費診療／相談したい（正解 C9〜C11）。

    ボタンの答えとして新しい予約の処理へ渡す（「保険診療」の文字を院のメニュー名として読まない）。
    """
    kind = (query.get("kind") or [""])[0]
    if kind not in _MENU_KIND_LABELS or not actor_user_id:
        return
    patient = await _find_line_patient(db, actor_user_id)
    if not patient or not patient.line_autopilot_enabled:
        return
    mode = await get_user_mode(db, actor_user_id)
    finished = mode in _CHANGE_MODES or (mode in _CONFIRM_FORM_MODES.values() and mode != "autopilot_confirm_usual")
    if finished:
        if reply_token:
            await reply_to_line(reply_token, "恐れ入ります、そちらのご案内はすでに終了しています。改めてご用件をお知らせください。")
        return
    if mode == "autopilot_confirm_usual":
        # 「いつものでよろしいですか」の途中で別のメニューを選んだ＝いつものではない
        await set_user_mode(db, actor_user_id, "waiting_menu")
    if mode == _ENTRY_CHOICE_MODE:
        # 前に出したメニューのボタン＝新しい予約の話。2択のために覚えた内容は混ぜない
        await clear_user_draft(db, actor_user_id)
        await set_user_mode(db, actor_user_id, "idle")
    token = _BUTTON_ANSWER.set({"menu_kind": kind})
    try:
        await _handle_text_message(
            {**event, "type": "message", "message": {"type": "text", "text": _MENU_KIND_LABELS[kind]}},
            db,
        )
    finally:
        _BUTTON_ANSWER.reset(token)


async def _expire_conversation_across_days(
    db: AsyncSession,
    user_id: str,
    reply_token: str | None,
    patient: Patient,
) -> bool:
    """前の日の下書き・確認待ちのボタンが押されたら、会話を捨てて始まりの案内を返す（Q43）。日をまたいでいなければ何もしない。"""
    state = await get_user_state(db, user_id)
    raw = state.get("last_activity_at")
    if state.get("mode") not in _AUTOPILOT_SETUP_MODES | _AUTOPILOT_BOOKING_MODES or not raw:
        return False
    try:
        last = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=JST)
    if last.astimezone(JST).date() >= now_jst().date():
        return False
    clear_debounce(user_id)
    await reset_user_conversation(db, user_id, reason="booking_timeout")
    if reply_token:
        quick_items = await _build_menu_quick_reply_items(db, line_user_id=user_id, patient=patient)
        await reply_text_with_quick_reply(
            reply_token,
            await _compose_autopilot_reply("conversation_expired", {"patient_message": ""}),
            quick_items,
        )
    return True


async def _handle_postback(event: dict, db: AsyncSession):
    reply_token = event.get("replyToken")
    actor_user_id = event.get("source", {}).get("userId")
    data_str = event.get("postback", {}).get("data", "")
    if not data_str:
        return

    # ボタンも、自動予約の人のものだけ受ける（文字のメッセージと同じ。オーナー 2026-10-17）
    if not _autopilot_is_globally_enabled() or not actor_user_id:
        return
    actor_patient = await _find_line_patient(db, actor_user_id)
    if not (actor_patient and actor_patient.line_autopilot_enabled):
        return
    _ANSWERING_THIS_EVENT.set(True)

    q = parse_qs(data_str)
    action = (q.get("action") or [""])[0]

    # 日をまたいだ会話のボタンは、何も実行せず会話の始まりとして扱う（Q43）。
    # 確認の［はい］［いいえ］は、下の文字の処理に入った先で同じ判定を受ける。入口のボタンは始まりそのもの
    if action not in {"entry", "confirm"} and await _expire_conversation_across_days(
        db, actor_user_id, reply_token, actor_patient
    ):
        return
    # ボタンを押した＝その質問への答え。その前の聞き返し（I6「ご予約の変更をご希望でしょうか」）への返事は、もう待たない
    # （残すと、このあとの「お願いします」を変更の依頼と読む。Claude Code が決めたこと・Q43 と同じく古い質問を引きずらない）
    await set_context_value(db, actor_user_id, _I6_PENDING_KEY, None)
    _load_one_person_note(((await peek_user_state(db, actor_user_id)).get("context_data") or {}).get("draft"))

    if action == "pick":
        await _handle_pick_postback(db, q, reply_token, actor_user_id)
        return

    if action == "confirm":
        await _handle_confirmation_postback(db, event, q, reply_token, actor_user_id)
        return

    if action == "cancel_select":
        await _handle_cancel_selection(db, q, reply_token, actor_user_id)
        return

    if action == "change_select":
        await _handle_change_selection(db, q, reply_token, actor_user_id)
        return

    if action == "change_item":
        await _handle_change_item_postback(db, q, reply_token, actor_user_id)
        return

    if action == "change_practitioner":
        await _handle_change_practitioner_postback(db, q, reply_token, actor_user_id)
        return

    if action == "change_menu":
        await _handle_change_menu_postback(db, q, reply_token, actor_user_id)
        return

    if action == "menu_kind":
        await _handle_menu_kind_postback(db, event, q, reply_token, actor_user_id)
        return

    if action == "entry":
        await _handle_entry_postback(db, event, q, reply_token, actor_user_id)
        return


# ── 文字でない受信（画像・音声・動画・位置情報・ファイル・スタンプ。正解 A8・Q28・Q29・Q34、原則4・原則6）──
_NON_TEXT_LABELS = {"image": "画像", "video": "動画", "audio": "音声", "location": "位置情報", "file": "ファイル"}
# スタンプに確認を出し直す場面＝はい／いいえ の確認を待っているところ（「新規登録として進めるか」も確認・Q36）
_WAITING_YES_NO_MODES = {*_CONFIRM_FORM_MODES.values(), "autopilot_setup_confirm_new"}


def _stopped_by_staff(context: dict | None) -> bool:
    """スタッフが「自分で返信」を選んで自動返信を止めた会話か（会話が指している依頼に、その印が残っている）。"""
    requests = (context or {}).get("requests")
    request = requests.get((context or {}).get("request_id")) if isinstance(requests, dict) else None
    return isinstance(request, dict) and request.get("status") == "manual_reply"


def _last_prompt_with_buttons(state: dict) -> list[dict]:
    """いま聞いている確認・候補・質問・入口のボタンのうち、押すと消えるボタンの付いたもの。付いていなければ空。"""
    return [m for m in _question_being_asked(state) if (m.get("quickReply") or {}).get("items")]


async def _handle_non_text_message(event: dict, db: AsyncSession) -> None:
    """文字でない受信。相手は文字のときと同じ（それ以外の人には何もしない・A8）。
    下書き・確認・候補・待ちの種類は動かさず、分からない返事の回数にも数えない。

    - スタンプ：確認を待っているときは同じ確認を1回だけ出し直し、続いたら返信せずに待つ（Q34）。ほかは返信しない（Q28・Q29）。
      まだつながっていない人のスタンプ（お知らせへの返事に多い）からは、本人確認を始める（A15）
    - そのほか：文字で送ってほしい旨を一言返す（原則6・Q28。決まった文）。続けて届いた分には返さない
    - 期限の切れた会話（Q43）は出し直さず、触らない。次の文が「時間がたった」の案内を受ける

    Claude Code が決めたこと：ボタンのある確認・候補の最中は、一言のあとに同じ質問をボタンごと付け直す。
    LINE の画面のボタンは、患者さんが何か送った時点で消えるため（答えたあとに今の質問を出し直す Q27 と同じ形）。
    """
    user_id = (event.get("source") or {}).get("userId")
    if not user_id or not _autopilot_is_globally_enabled():
        return
    patient = await _find_line_patient(db, user_id)
    state = await peek_user_state(db, user_id, wait_for_turn=True)
    mode, context = state["mode"], state["context_data"]
    message = event.get("message") or {}
    if not (patient and patient.line_autopilot_enabled):
        entry = await _setup_entry(db, user_id, None, sticker=message.get("type") == "sticker")
        if entry is None:
            return
        if entry is _SetupEntry.HELLO:
            _ANSWERING_THIS_EVENT.set(True)
            await _start_identity_check(db, user_id, entry)
            await _reply_identity_question(
                event.get("replyToken"), mode="autopilot_setup_name_phone", draft={}, lead=_SETUP_OPENINGS[entry], first=True
            )
            return
    if mode == "manual" and _stopped_by_staff(context):
        return

    in_progress = mode in _AUTOPILOT_SETUP_MODES | _AUTOPILOT_BOOKING_MODES and not _conversation_is_expired(state)
    question = _last_prompt_with_buttons(state)
    if message.get("type") == "sticker":
        if mode not in _WAITING_YES_NO_MODES or not question or context.get(_LAST_PROMPT_RESHOWN_KEY):
            return
        messages = question
    else:
        # まとめて送られた画像は1枚ごとに受信が来るので、1枚目の分だけに返す。
        # 1枚ずつ続けて送られた分は、同じ文が続けて届いたときと同じ重複の扱い（数秒以内は1回）
        if (message.get("imageSet") or {}).get("index") not in {None, 1}:
            return
        event_id = None if _DEFERRED_REPLY_USER.get() else _LINE_WEBHOOK_EVENT_ID.get()
        if is_duplicate_message(user_id, "non_text", event_id=event_id, scope="non_text"):
            return
        label = _NON_TEXT_LABELS.get(message.get("type"), "いただいた内容")
        text = f"恐れ入りますが、{label}は読み取れないため、文字でお送りください。"
        messages = [{"type": "text", "text": text}, *question]

    _ANSWERING_THIS_EVENT.set(True)
    _I6_THIS_TURN.set(True)  # 今の質問（last_prompt）を、この返信で上書きしない
    if in_progress:
        await get_user_state(db, user_id)  # 会話は続いているので、最後に話した時刻を進める
    if question:
        # 出し直した確認が今の質問になる。その前の聞き返し（I6）への返事は、もう待たない（料金の案内のあとと同じ）
        await set_context_value(db, user_id, _I6_PENDING_KEY, None)
    sent = await _reply_messages(event.get("replyToken"), messages)
    if sent and message.get("type") == "sticker":
        await set_context_value(db, user_id, _LAST_PROMPT_RESHOWN_KEY, True)


async def _notify_webhook_failure(event: dict, error: Exception) -> None:
    """例外で返信できなかったことを管理者へ伝え、患者を無言にしない。

    webhook が例外を上げると 500 になり、返信も db.commit() も実行されない。
    患者から見ると「送ったのに何も返ってこない」状態になり、原因も残らない。
    """
    detail = f"{type(error).__name__}: {error}"
    admin_user_id = settings.admin_line_developer_user_id or settings.line_admin_user_id
    if admin_user_id:
        try:
            await push_message(
                admin_user_id,
                "[LINE処理エラー] 返信できませんでした。手動で対応をお願いします。\n"
                f"{detail}\n{traceback.format_exc()[-800:]}",
            )
        except Exception:
            logger.exception("failed to notify admin about webhook failure")
    reply_token = event.get("replyToken")
    # 謝罪は、返事をする相手（自動予約の人・本人確認の途中の人）にだけ送る。それ以外の人には何も送らない（正解 A8）
    if reply_token and _ANSWERING_THIS_EVENT.get():
        try:
            # スタッフがあとから返す前提にしない（正解 A10・I3）。医院への電話の案内（I2 と同じ文・決まった文のまま送る）
            await reply_to_line(reply_token, "\n".join(_phone_guidance_plan().facts))
        except Exception:
            logger.exception("failed to reply after webhook failure")


async def _is_setup_turn(event: dict, db: AsyncSession, text: str | None, mode: str | None) -> bool:
    """自動予約とつながっていない人の1通を、記録に残すか。受ける1通だけ（受け口と同じ判定・正解 A8・A14・A15）。"""
    if event.get("type") == "postback":
        return mode in _AUTOPILOT_SETUP_MODES
    sticker = (event.get("message") or {}).get("type") == "sticker"
    return await _setup_entry(db, (event.get("source") or {}).get("userId"), text, sticker=sticker) is not None


async def _dispatch_line_event(event: dict, db: AsyncSession) -> None:
    event_context = _LINE_WEBHOOK_EVENT_ID.set(event.get("webhookEventId"))
    # 返信を作る処理（挨拶の判定など）が読むセッションと相手は、1通ごとに入れ直して最後に戻す。
    # 戻さないと、受信キューのように1つのタスクで続けて処理するとき、前の1通の閉じたセッションが
    # 次の1通（ボタンなど）に残る。そのセッションで会話状態を書くと、いまのセッションが握っている
    # 行の鍵を待って止まり、以後のLINEが一切処理されなくなる（2026-10-07 テストで発見）。
    db_context = _AUTOPILOT_DB_CONTEXT.set(db)
    user_context = _AUTOPILOT_USER_CONTEXT.set((event.get("source") or {}).get("userId"))
    clinic_context_token = _AUTOPILOT_CLINIC_CONTEXT.set({})
    button_token = _BUTTON_ANSWER.set(None)
    ack_token = _REPLY_ACK.set(None)
    price_token = _PRICE_BESIDE_WISH.set(None)
    attempted_token = _LAST_ATTEMPTED_REPLY.set(None)
    i6_token = _I6_THIS_TURN.set(False)
    asked_date_token = _ASKED_DATE_AT_ENTRY.set(False)
    one_person_token = _ONE_PERSON_NOTICE.set(None)
    sent_box, capture_token = _start_reply_capture()
    try:
        # 全体のスイッチを切ったら、記録も含めて何もしない（正解 A8）
        if not _autopilot_is_globally_enabled():
            return
        # グループのトークには何もしない。名前・電話番号・予約の内容を、ほかの人も見ている所でやり取りしない（正解 A15）
        if (event.get("source") or {}).get("type") in {"group", "room"}:
            return
        # スタッフが自動の返事を止めた患者さんの LINE にも、何もしない（正解 A12・CD65）。どの受け方でも、処理する時点で決める
        if await is_stopped_line(db, (event.get("source") or {}).get("userId")):
            return
        # LINE自動予約の記録。autopilot の人と登録の途中の人の分だけ、1通ごとに1行残す
        async with autopilot_log.recording(event, db, in_setup=lambda text, mode: _is_setup_turn(event, db, text, mode)):
            if event.get("type") == "message" and event.get("message", {}).get("type") == "text":
                await _handle_text_message(event, db)
            elif event.get("type") == "postback":
                await _handle_postback(event, db)
            elif event.get("type") == "message":
                await _handle_non_text_message(event, db)
            actor = (event.get("source") or {}).get("userId")
            if actor and _ANSWERING_THIS_EVENT.get():
                await _keep_one_person_note(db, actor)
                await _remember_last_prompt(db, actor, sent_box)
    except StoppedWhileAnswering:
        # 処理している最中に、スタッフが止めた。予約には触らず、返事もしないで終わる（正解 A12）
        await db.rollback()
    finally:
        # 返事を送ったら、溜まっている文は「返事が済んだ履歴」。このあとに届く文とはまとめない（B5）。
        # 処理が途中で例外になっても、それまでに送った返事は数える
        replied_user = (event.get("source") or {}).get("userId")
        if replied_user and sent_box:
            mark_replied(replied_user)
        _end_reply_capture(capture_token)
        _ASKED_DATE_AT_ENTRY.reset(asked_date_token)
        _ONE_PERSON_NOTICE.reset(one_person_token)
        _I6_THIS_TURN.reset(i6_token)
        _LAST_ATTEMPTED_REPLY.reset(attempted_token)
        _REPLY_ACK.reset(ack_token)
        _PRICE_BESIDE_WISH.reset(price_token)
        _BUTTON_ANSWER.reset(button_token)
        _AUTOPILOT_CLINIC_CONTEXT.reset(clinic_context_token)
        _AUTOPILOT_USER_CONTEXT.reset(user_context)
        _AUTOPILOT_DB_CONTEXT.reset(db_context)
        _LINE_WEBHOOK_EVENT_ID.reset(event_context)


def _event_moment(event: dict) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(event["timestamp"]) / 1000, JST)
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return None


async def _partition_line_events(
    events: list[dict],
    db: AsyncSession,
) -> tuple[list[dict], list[dict]]:
    """受信経路を切り替える。AI自動返信の対象者ゲート自体は変更しない。"""
    rollout = getattr(settings, "line_inbox_rollout", "legacy")
    if rollout == "all":
        return events, []
    if rollout == "legacy" or not _autopilot_is_globally_enabled():
        return [], events

    user_ids = {
        user_id
        for event in events
        if (user_id := (event.get("source") or {}).get("userId"))
    }
    if not user_ids:
        return [], events

    result = await db.execute(
        select(Patient.line_id).where(
            Patient.line_id.in_(user_ids),
            Patient.line_autopilot_enabled.is_(True),
        )
    )
    autopilot_user_ids = set(result.scalars().all()) - await stopped_line_ids(db, user_ids)
    queued_events = [
        event
        for event in events
        if (event.get("source") or {}).get("userId") in autopilot_user_ids
    ]
    legacy_events = [event for event in events if event not in queued_events]
    return queued_events, legacy_events


async def process_pending_line_events(limit: int = 20) -> int:
    """DBに残った受信イベントを1件ずつ処理する。

    同じ患者の2通目が1通目を追い越すと会話状態が壊れるため、直列に処理する。
    Webhook のリクエストとは別のセッションを使う（Depends のセッションは
    レスポンス返却時に閉じられている）。
    """
    if _LINE_EVENT_WORKER_LOCK.locked():
        return 0

    async with _LINE_EVENT_WORKER_LOCK:
        async with async_session() as db:
            given_up = await give_up_exhausted_events(db)
            claimed = await claim_pending_events(db, limit=limit)
            await db.commit()
        for user_id in given_up:
            await _report_given_up_event(user_id)

        processed = 0
        for record in claimed:
            payload = record["payload"] or {}
            user_context = _DEFERRED_REPLY_USER.set(record["line_user_id"])
            reply_context = _DEFERRED_REPLY_TOKEN.set(payload.get("replyToken"))
            received_at_context = _DEFERRED_REPLY_RECEIVED_AT.set(record.get("received_at"))
            used_context = _DEFERRED_REPLY_TOKEN_USED.set(False)
            answering_context = _ANSWERING_THIS_EVENT.set(False)
            try:
                async with async_session() as db:
                    try:
                        # 「今日」や15分後の決まりは、患者さんが送った時刻で数える（正解 A11・E1）
                        with received_now(_event_moment(payload)):
                            await _dispatch_line_event(payload, db)
                        await mark_event_done(db, record["id"])
                        await db.commit()
                        processed += 1
                    except Exception as error:
                        await db.rollback()
                        logger.exception("LINE webhook event processing failed")
                        if not _DEFERRED_REPLY_TOKEN_USED.get():
                            forget_messages(record["line_user_id"])
                        # おわびと管理者への知らせは、やり直しても返せなかったときに1回だけ（Claude Code が決めたこと）。
                        # 途中の失敗では送らない：やり直しが通れば、患者さんには本来の返事だけが届く
                        if int(record.get("attempts") or MAX_ATTEMPTS) >= MAX_ATTEMPTS:
                            await _notify_webhook_failure(payload, error)
                        async with async_session() as fail_db:
                            await mark_event_failed(fail_db, record["id"], f"{type(error).__name__}: {error}")
                            await fail_db.commit()
            finally:
                _ANSWERING_THIS_EVENT.reset(answering_context)
                _DEFERRED_REPLY_TOKEN_USED.reset(used_context)
                _DEFERRED_REPLY_RECEIVED_AT.reset(received_at_context)
                _DEFERRED_REPLY_TOKEN.reset(reply_context)
                _DEFERRED_REPLY_USER.reset(user_context)
        return processed


@router.post("/webhook")
async def line_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    x_line_signature: Optional[str] = Header(None),
):
    """LINE Webhook受信。署名検証後は保存だけして即 200 を返す。"""
    if not settings.line_channel_access_token or settings.line_channel_access_token == "xxx":
        logger.info("LINE_CHANNEL_ACCESS_TOKEN が未設定のため Webhook をスキップします")
        return {"status": "skipped"}

    body = await request.body()
    _verify_signature(body, x_line_signature)

    payload = json.loads(body)

    events = payload.get("events", [])
    try:
        queued_events, legacy_events = await _partition_line_events(events, db)
    except Exception:
        logger.exception("LINE inbox routing lookup failed; falling back to legacy")
        await db.rollback()
        queued_events, legacy_events = [], events

    queued = 0
    if queued_events:
        queued = await enqueue_line_events(db, queued_events)
        await db.commit()

    for event in legacy_events:
        answering_context = _ANSWERING_THIS_EVENT.set(False)
        try:
            await _dispatch_line_event(event, db)
        except Exception as error:
            logger.exception("LINE webhook handler failed")
            await db.rollback()
            await _notify_webhook_failure(event, error)
        finally:
            _ANSWERING_THIS_EVENT.reset(answering_context)

    if legacy_events:
        await db.commit()

    logger.info(
        "LINE webhook routed (rollout=%s queued=%d legacy=%d)",
        getattr(settings, "line_inbox_rollout", "legacy"),
        len(queued_events),
        len(legacy_events),
    )
    return {"status": "ok", "queued": queued}
