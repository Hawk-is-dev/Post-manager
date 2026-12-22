import asyncio
import logging
import os
from pymongo import MongoClient
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

TOKEN = os.environ["BOT_TOKEN"].strip()
MONGO_URI = os.environ["MONGO_URI"].strip()
MONGO_DB = os.environ.get("MONGO_DB", "channel_poster_bot").strip()
WEBHOOK_URL = os.environ["WEBHOOK_URL"].strip().rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))

mongo_client = MongoClient(MONGO_URI)
db = mongo_client[MONGO_DB]
user_channels_col = db["user_channels"]
user_channels_col.create_index([("user_id", 1), ("chat_id", 1)], unique=True)

PHOTO, CAPTION, BUTTONS = range(3)


# ---------- MongoDB helpers ----------
def _upsert_channel(user_id: int, chat_id: int, title: str) -> None:
    user_channels_col.update_one(
        {"user_id": user_id, "chat_id": chat_id},
        {"$set": {"title": title}},
        upsert=True,
    )


def _remove_channel(user_id: int, chat_id: int) -> None:
    user_channels_col.delete_one({"user_id": user_id, "chat_id": chat_id})


def _remove_channel_all_users(chat_id: int) -> None:
    user_channels_col.delete_many({"chat_id": chat_id})


def _get_user_channels(user_id: int) -> list[dict]:
    return list(user_channels_col.find({"user_id": user_id}))


async def save_user_channel(user_id: int, chat_id: int, title: str) -> None:
    await asyncio.to_thread(_upsert_channel, user_id, chat_id, title)


async def remove_user_channel(user_id: int, chat_id: int) -> None:
    await asyncio.to_thread(_remove_channel, user_id, chat_id)


async def remove_channel_everywhere(chat_id: int) -> None:
    await asyncio.to_thread(_remove_channel_all_users, chat_id)


async def get_user_channels(user_id: int) -> list[dict]:
    return await asyncio.to_thread(_get_user_channels, user_id)


async def is_channel_admin(bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


# ---------- channel tracking ----------
async def track_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fires when the bot is added to or removed from a channel."""
    change = update.my_chat_member
    if not change:
        return
    chat = change.chat
    if chat.type != "channel":
        return

    actor_id = change.from_user.id if change.from_user else None
    new_status = change.new_chat_member.status

    if new_status in ("administrator", "creator"):
        if actor_id is not None:
            await save_user_channel(actor_id, chat.id, chat.title or str(chat.id))
    elif new_status in ("left", "kicked"):
        await remove_channel_everywhere(chat.id)


# ---------- UTF-16 & button helpers ----------
def _py_idx_to_utf16(text: str, py_idx: int) -> int:
    return len(text[:py_idx].encode("utf-16-le")) // 2


def extract_buttons_from_message(message) -> list[dict]:
    text = message.text or ""
    if text.strip().lower() in ("skip", "none", "-"):
        return []

    entities = message.entities or []
    custom_emoji_entities = [
        e for e in entities if e.type == MessageEntity.CUSTOM_EMOJI and e.custom_emoji_id
    ]

    buttons: list[dict] = []
    search_from = 0

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for part in line.split("|"):
            part = part.strip()
            if not part:
                continue
            if " - " not in part:
                raise ValueError(part)

            label, url = part.rsplit(" - ", 1)
            label = label.strip()
            url = url.strip()
            if not url.startswith(("http://", "https://", "tg://")):
                raise ValueError(part)

            start_idx = text.find(label, search_from)
            if start_idx == -1:
                start_idx = text.find(label)
            emoji_id = None

            if start_idx != -1:
                end_idx = start_idx + len(label)
                u16_start = _py_idx_to_utf16(text, start_idx)
                u16_end = _py_idx_to_utf16(text, end_idx)
                search_from = end_idx

                for ent in custom_emoji_entities:
                    ent_start = ent.offset
                    ent_end = ent.offset + ent.length
                    if ent_start >= u16_start and ent_end <= u16_end:
                        emoji_id = str(ent.custom_emoji_id)
                        break

            buttons.append({"label": label, "url": url, "emoji_id": emoji_id})

    return buttons


def build_kb(buttons: list[dict], per_row: int = 2):
    if not buttons:
        return None
    rows = []
    for i in range(0, len(buttons), per_row):
        row = []
        for btn in buttons[i : i + per_row]:
            label = btn["label"]
            url = btn["url"]
            emoji_id = btn.get("emoji_id")
            if emoji_id:
                try:
                    row.append(
                        InlineKeyboardButton(
                            label,
                            url=url,
                            api_kwargs={"icon_custom_emoji_id": emoji_id},
                        )
                    )
                except Exception:
                    row.append(InlineKeyboardButton(label, url=url))
            else:
                row.append(InlineKeyboardButton(label, url=url))
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def send_post(bot, chat_id: int, post: dict) -> None:
    kb = build_kb(post.get("buttons", []), per_row=2)
    raw_entities = post.get("entities") or []
    entities = [MessageEntity.de_json(e, bot) for e in raw_entities] or None
    text = post.get("text") or None

    try:
        if post.get("photo"):
            await bot.send_photo(
                chat_id=chat_id,
                photo=post["photo"],
                caption=text,
                caption_entities=entities,
                reply_markup=kb,
            )
        else:
            if not text:
                raise ValueError("A post must contain either a photo or text.")
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                entities=entities,
                reply_markup=kb,
            )
    except Exception as e:
        # Fallback if Telegram rejects icon_custom_emoji_id on a specific chat/channel
        if "icon_custom_emoji_id" in str(e
