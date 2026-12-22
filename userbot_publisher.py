import asyncio
import logging
import os
import tempfile
from typing import Any

from telethon import TelegramClient
from telethon.errors import AuthKeyUnregisteredError, RPCError, SessionPasswordNeededError
from telethon.sessions import StringSession
from telethon.tl.types import (
    KeyboardButtonRow,
    KeyboardButtonUrl,
    MessageEntityBold,
    MessageEntityCode,
    MessageEntityCustomEmoji,
    MessageEntityItalic,
    MessageEntityPre,
    MessageEntitySpoiler,
    MessageEntityStrike,
    MessageEntityTextUrl,
    MessageEntityUnderline,
    MessageEntityUrl,
    ReplyInlineMarkup,
)

logger = logging.getLogger(__name__)

_CLIENT_LOCK = asyncio.Lock()
_CLIENT: TelegramClient | None = None


def _get_userbot_credentials() -> tuple[int, str, str]:
    api_id_raw = os.environ.get("API_ID", "").strip()
    api_hash = os.environ.get("API_HASH", "").strip()
    session_str = os.environ.get("USERBOT_SESSION", "").strip()

    if not api_id_raw or not api_hash or not session_str:
        raise RuntimeError(
            "Userbot credentials missing. Set API_ID, API_HASH, and USERBOT_SESSION env vars."
        )
    return int(api_id_raw), api_hash, session_str


async def _get_client() -> TelegramClient:
    global _CLIENT
    async with _CLIENT_LOCK:
        if _CLIENT is None:
            api_id, api_hash, session_str = _get_userbot_credentials()
            _CLIENT = TelegramClient(StringSession(session_str), api_id, api_hash)

        if not _CLIENT.is_connected():
            await _CLIENT.connect()

        if not await _CLIENT.is_user_authorized():
            raise RuntimeError(
                "USERBOT_SESSION is invalid or expired. Generate a fresh Telethon StringSession."
            )
        return _CLIENT


def convert_entities(raw_entities: list[dict[str, Any]] | None) -> tuple[list, int]:
    """Converts PTB dict entities (UTF-16 offset/length) to Telethon MessageEntity objects."""
    if not raw_entities:
        return [], 0

    converted = []
    skipped = 0

    for ent in raw_entities:
        etype = ent.get("type")
        offset = int(ent.get("offset", 0))
        length = int(ent.get("length", 0))

        try:
            if etype == "custom_emoji":
                raw_doc_id = ent.get("custom_emoji_id")
                if raw_doc_id is None:
                    logger.warning("Skipping custom_emoji entity without custom_emoji_id: %s", ent)
                    skipped += 1
                    continue
                converted.append(
                    MessageEntityCustomEmoji(
                        offset=offset,
                        length=length,
                        document_id=int(raw_doc_id),
                    )
                )
            elif etype == "bold":
                converted.append(MessageEntityBold(offset=offset, length=length))
            elif etype == "italic":
                converted.append(MessageEntityItalic(offset=offset, length=length))
            elif etype == "underline":
                converted.append(MessageEntityUnderline(offset=offset, length=length))
            elif etype == "strikethrough":
                converted.append(MessageEntityStrike(offset=offset, length=length))
            elif etype == "spoiler":
                converted.append(MessageEntitySpoiler(offset=offset, length=length))
            elif etype == "code":
                converted.append(MessageEntityCode(offset=offset, length=length))
            elif etype == "pre":
                converted.append(
                    MessageEntityPre(
                        offset=offset,
                        length=length,
                        language=ent.get("language") or "",
                    )
                )
            elif etype == "url":
                converted.append(MessageEntityUrl(offset=offset, length=length))
            elif etype == "text_link":
                url = ent.get("url")
                if not url:
                    skipped += 1
                    continue
                converted.append(
                    MessageEntityTextUrl(offset=offset, length=length, url=url)
                )
            else:
                logger.info("Skipping unsupported entity type=%s entity=%s", etype, ent)
                skipped += 1
        except Exception:
            logger.exception("Failed converting entity=%s", ent)
            skipped += 1

    logger.info(
        "Entities converted: count=%d skipped=%d from raw=%d",
        len(converted),
        skipped,
        len(raw_entities),
    )
    return converted, skipped


def build_telethon_markup(buttons: list[dict[str, Any]] | None) -> ReplyInlineMarkup | None:
    """Builds a 2-button-per-row Telethon ReplyInlineMarkup."""
    if not buttons:
        logger.info("Buttons sent: 0")
        return None

    emoji_icons_present = [b.get("emoji_id") for b in buttons if b.get("emoji_id")]
    if emoji_icons_present:
        logger.warning(
            "Telethon KeyboardButtonUrl does not support custom emoji icons in this setup; "
            "falling back to plain label text for %d button(s): %s",
            len(emoji_icons_present),
            emoji_icons_present,
        )

    rows: list[KeyboardButtonRow] = []
    for i in range(0, len(buttons), 2):
        chunk = buttons[i : i + 2]
        row_buttons = [
            KeyboardButtonUrl(text=btn["label"], url=btn["url"])
            for btn in chunk
        ]
        rows.append(KeyboardButtonRow(buttons=row_buttons))

    logger.info("Buttons sent: %d across %d row(s)", len(buttons), len(rows))
    return ReplyInlineMarkup(rows=rows)


async def _download_photo_to_temp(bot, photo_file_id: str) -> str:
    tg_file = await bot.get_file(photo_file_id)
    ext = os.path.splitext(tg_file.file_path or "")[1] or ".jpg"
    fd, temp_path = tempfile.mkstemp(prefix="tg_post_", suffix=ext)
    os.close(fd)
    await tg_file.download_to_drive(custom_path=temp_path)
    logger.info("Downloaded photo_file_id=%s to temp file=%s", photo_file_id, temp_path)
    return temp_path


async def publish_via_userbot(
    bot,
    chat_id: int,
    text: str | None,
    entities: list[dict[str, Any]] | None,
    photo_file_id: str | None,
    buttons: list[dict[str, Any]] | None,
) -> int:
    """Publishes a post to chat_id using the Telethon userbot and returns message_id."""
    temp_path: str | None = None
    try:
        client = await _get_client()
        tl_entities, _ = convert_entities(entities)
        markup = build_telethon_markup(buttons)
        caption_or_text = text or ""

        if photo_file_id:
            temp_path = await _download_photo_to_temp(bot, photo_file_id)
            sent = await client.send_file(
                entity=chat_id,
                file=temp_path,
                caption=caption_or_text,
                formatting_entities=tl_entities or None,
                buttons=markup,
            )
        else:
            if not caption_or_text:
                raise ValueError("A post must contain either a photo or text.")
            sent = await client.send_message(
                entity=chat_id,
                message=caption_or_text,
                formatting_entities=tl_entities or None,
                buttons=markup,
            )

        msg_id = getattr(sent, "id", None)
        if msg_id is None and isinstance(sent, list) and sent:
            msg_id = sent[0].id
        logger.info("Userbot published chat_id=%s message_id=%s", chat_id, msg_id)
        return int(msg_id)
    except (AuthKeyUnregisteredError, SessionPasswordNeededError) as e:
        logger.exception("Userbot session invalid/unauthorized")
        raise RuntimeError(
            "Userbot session invalid or expired. Please regenerate USERBOT_SESSION."
        ) from e
    except RPCError as e:
        logger.exception("Telethon RPCError while publishing to chat_id=%s", chat_id)
        raise RuntimeError(f"Userbot failed to publish to channel ({chat_id}): {e}") from e
    except Exception as e:
        logger.exception("Unexpected error in publish_via_userbot for chat_id=%s", chat_id)
        raise RuntimeError(f"Publish failed: {e}") from e
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
                logger.info("Deleted temp file=%s", temp_path)
            except OSError:
                logger.warning("Failed to delete temp file=%s", temp_path)
