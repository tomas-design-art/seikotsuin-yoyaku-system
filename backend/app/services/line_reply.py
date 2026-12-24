"""LINE返信サービス"""
import logging
from contextvars import ContextVar

import httpx
from typing import Optional

from app.config import settings
from app.services import autopilot_log

logger = logging.getLogger(__name__)


# 1通の処理で患者へ送った返信（送れたもの）を集める箱。None なら集めない。
# 「いま聞いている質問」をあとで出し直すために、最後に送った返信を覚えておく用（正解 I6・CD03）
_SENT_CAPTURE: ContextVar[list | None] = ContextVar("line_sent_capture", default=None)


def start_capture() -> tuple[list, object]:
    box: list = []
    return box, _SENT_CAPTURE.set(box)


def end_capture(token: object) -> None:
    _SENT_CAPTURE.reset(token)  # type: ignore[arg-type]


def capture_sent(messages: list[dict]) -> None:
    """患者へ送れた返信を箱に入れる（集めているときだけ）。"""
    box = _SENT_CAPTURE.get()
    if box is not None:
        box.append(messages)


async def reply_messages(reply_token: str, messages: list[dict]) -> bool:
    """作ってあるメッセージ（文・ボタン）をそのまま返信する。"""
    return await _post_line_reply(reply_token, messages)


async def _post_line_reply(reply_token: str, messages: list[dict]) -> bool:
    ok = await _send_line_reply(reply_token, messages)
    if ok:
        capture_sent(messages)
    autopilot_log.note_send(via="reply", to=None, messages=messages, ok=ok)
    return ok


async def _send_line_reply(reply_token: str, messages: list[dict]) -> bool:
    if not settings.line_channel_access_token or settings.line_channel_access_token == "xxx":
        logger.warning("LINE access token not configured, skipping reply")
        return False

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.line.me/v2/bot/message/reply",
                headers={
                    "Authorization": f"Bearer {settings.line_channel_access_token}",
                    "Content-Type": "application/json",
                },
                json={
                    "replyToken": reply_token,
                    "messages": messages,
                },
                timeout=10,
            )
            if response.status_code == 200:
                logger.info("LINE reply sent successfully")
                return True
            logger.error(f"LINE reply failed: {response.status_code} {response.text}")
            return False
    except Exception as e:
        logger.error(f"LINE reply error: {e}")
        return False


async def reply_to_line(reply_token: str, message: str) -> bool:
    """LINE Messaging APIで返信"""
    return await _post_line_reply(reply_token, [{"type": "text", "text": message}])


async def reply_text_with_quick_reply(reply_token: str, message: str, items: list[dict]) -> bool:
    """LINE QuickReply付きテキスト返信。ボタンが無ければ普通の文として送る（空の一覧は LINE が受け付けない）。"""
    if not items:
        return await reply_to_line(reply_token, message)
    payload = {
        "type": "text",
        "text": message,
        "quickReply": {
            "items": items,
        },
    }
    return await _post_line_reply(reply_token, [payload])


async def push_message(user_id: str, message: str, *, retry_key: str | None = None) -> bool:
    """LINEプッシュメッセージ。

    retry_key（UUID）を付けると、同じ鍵のやり直しは LINE の側で1通にまとめてくれる（24時間のあいだ。
    同じ鍵では宛先と文を変えない）。
    """
    return await push_message_with_access_token(
        user_id, message, settings.line_channel_access_token, retry_key=retry_key
    )


async def is_friend(user_id: str) -> bool | None:
    """この LINE に送れば届くか。友だちから外れた・ブロックしたなら False、確かめられなければ None。

    プッシュは、届かない相手にも成功（200）が返るので、送った結果からは分からない。
    """
    if not settings.line_channel_access_token or settings.line_channel_access_token == "xxx":
        return None
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"https://api.line.me/v2/bot/profile/{user_id}",
                headers={"Authorization": f"Bearer {settings.line_channel_access_token}"},
                timeout=5,
            )
    except Exception as e:
        logger.warning("LINE friend check failed: %s", type(e).__name__)
        return None
    return {200: True, 404: False}.get(response.status_code)


async def push_text_with_quick_reply(user_id: str, message: str, items: list[dict]) -> bool:
    """LINE QuickReply付きプッシュメッセージ。ボタンが無ければ普通の文として送る。"""
    if not items:
        return await push_message(user_id, message)
    ok = await _send_push_text_with_quick_reply(user_id, message, items)
    autopilot_log.note_send(
        via="push",
        to=user_id,
        messages=[{"type": "text", "text": message, "quickReply": {"items": items}}],
        ok=ok,
    )
    return ok


async def _send_push_text_with_quick_reply(user_id: str, message: str, items: list[dict]) -> bool:
    if not settings.line_channel_access_token or settings.line_channel_access_token == "xxx":
        logger.warning("LINE access token not configured, skipping push")
        return False

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.line.me/v2/bot/message/push",
                headers={
                    "Authorization": f"Bearer {settings.line_channel_access_token}",
                    "Content-Type": "application/json",
                },
                json={
                    "to": user_id,
                    "messages": [
                        {
                            "type": "text",
                            "text": message,
                            "quickReply": {"items": items},
                        }
                    ],
                },
                timeout=10,
            )
            return response.status_code == 200
    except Exception as e:
        logger.error(f"LINE push error: {e}")
        return False


async def push_messages(user_id: str, messages: list[dict]) -> bool:
    """作ってあるメッセージ（文・ボタン）をそのままプッシュする（reply_messages のプッシュ版）。"""
    ok = await _send_push_messages(user_id, messages)
    autopilot_log.note_send(via="push", to=user_id, messages=messages, ok=ok)
    return ok


async def _send_push_messages(user_id: str, messages: list[dict]) -> bool:
    if not settings.line_channel_access_token or settings.line_channel_access_token == "xxx":
        logger.warning("LINE access token not configured, skipping push")
        return False

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.line.me/v2/bot/message/push",
                headers={
                    "Authorization": f"Bearer {settings.line_channel_access_token}",
                    "Content-Type": "application/json",
                },
                json={"to": user_id, "messages": messages},
                timeout=10,
            )
            return response.status_code == 200
    except Exception as e:
        logger.error(f"LINE push error: {e}")
        return False


async def push_message_with_access_token(
    user_id: str, message: str, access_token: str | None, *, retry_key: str | None = None
) -> bool:
    """任意トークンでLINEプッシュメッセージ"""
    ok = await _send_push_message_with_access_token(user_id, message, access_token, retry_key)
    autopilot_log.note_send(via="push", to=user_id, messages=[{"type": "text", "text": message}], ok=ok)
    return ok


async def _send_push_message_with_access_token(
    user_id: str, message: str, access_token: str | None, retry_key: str | None = None
) -> bool:
    if not access_token or access_token == "xxx":
        logger.warning("LINE access token not configured, skipping push")
        return False

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.line.me/v2/bot/message/push",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    **({"X-Line-Retry-Key": retry_key} if retry_key else {}),
                },
                json={
                    "to": user_id,
                    "messages": [
                        {"type": "text", "text": message}
                    ],
                },
                timeout=10,
            )
            # 鍵を付けたときの 409 は「同じ鍵の1通をもう受け取っている」＝届いている
            return response.status_code == 200 or (retry_key is not None and response.status_code == 409)
    except Exception as e:
        logger.error(f"LINE push error: {e}")
        return False


async def reply_flex_message(reply_token: str, alt_text: str, contents: dict) -> bool:
    """LINE Messaging APIでFlex返信"""
    return await _post_line_reply(
        reply_token,
        [
            {
                "type": "flex",
                "altText": alt_text,
                "contents": contents,
            }
        ],
    )


async def push_flex_message(user_id: str, alt_text: str, contents: dict) -> bool:
    """LINE Messaging APIでFlexプッシュ"""
    ok = await _send_push_flex_message(user_id, alt_text, contents)
    autopilot_log.note_send(
        via="push",
        to=user_id,
        messages=[{"type": "flex", "altText": alt_text, "contents": contents}],
        ok=ok,
    )
    return ok


async def _send_push_flex_message(user_id: str, alt_text: str, contents: dict) -> bool:
    if not settings.line_channel_access_token or settings.line_channel_access_token == "xxx":
        logger.warning("LINE access token not configured, skipping flex push")
        return False

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.line.me/v2/bot/message/push",
                headers={
                    "Authorization": f"Bearer {settings.line_channel_access_token}",
                    "Content-Type": "application/json",
                },
                json={
                    "to": user_id,
                    "messages": [
                        {
                            "type": "flex",
                            "altText": alt_text,
                            "contents": contents,
                        }
                    ],
                },
                timeout=10,
            )
            if response.status_code == 200:
                logger.info("LINE flex push sent successfully")
                return True
            logger.error(f"LINE flex push failed: {response.status_code} {response.text}")
            return False
    except Exception as e:
        logger.error(f"LINE flex push error: {e}")
        return False
