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


def build_kb(buttons: list[dict], per_row: int = 2, strip_emoji: bool = False):
    if not buttons:
        return None
    rows = []
    for i in range(0, len(buttons), per_row):
        row = []
        for btn in buttons[i : i + per_row]:
            label = btn["label"]
            url = btn["url"]
            emoji_id = None if strip_emoji else btn.get("emoji_id")
            if emoji_id:
                row.append(
                    InlineKeyboardButton(
                        label,
                        url=url,
                        api_kwargs={"icon_custom_emoji_id": emoji_id},
                    )
                )
            else:
                row.append(InlineKeyboardButton(label, url=url))
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def _build_post_payload(bot, post: dict, strip_emoji: bool = False) -> dict:
    raw_entities = post.get("entities") or []
    entities = [MessageEntity.de_json(e, bot) for e in raw_entities] or None
    text = post.get("text") or None
    kb = build_kb(post.get("buttons", []), per_row=2, strip_emoji=strip_emoji)

    if post.get("photo"):
        return {
            "is_photo": True,
            "photo": post["photo"],
            "caption": text,
            "caption_entities": entities,
            "reply_markup": kb,
        }

    if not text:
        raise ValueError("A post must contain either a photo or text.")

    return {
        "is_photo": False,
        "text": text,
        "entities": entities,
        "reply_markup": kb,
    }


async def send_post(bot, chat_id: int, post: dict):
    payload = _build_post_payload(bot, post, strip_emoji=False)
    logger.info(
        "SEND_POST payload chat_id=%s entities=%s btn_emojis=%s markup=%s",
        chat_id,
        post.get("entities"),
        [b.get("emoji_id") for b in post.get("buttons", [])],
        payload["reply_markup"].to_dict() if payload["reply_markup"] else None,
    )

    try:
        if payload["is_photo"]:
            msg = await bot.send_photo(
                chat_id=chat_id,
                photo=payload["photo"],
                caption=payload["caption"],
                caption_entities=payload["caption_entities"],
                reply_markup=payload["reply_markup"],
            )
        else:
            msg = await bot.send_message(
                chat_id=chat_id,
                text=payload["text"],
                entities=payload["entities"],
                reply_markup=payload["reply_markup"],
            )
        logger.info(
            "SEND_POST response chat_id=%s msg_id=%s caption_entities=%s entities=%s markup=%s",
            chat_id,
            msg.message_id,
            [e.to_dict() for e in (msg.caption_entities or [])],
            [e.to_dict() for e in (msg.entities or [])],
            msg.reply_markup.to_dict() if msg.reply_markup else None,
        )
        return msg
    except Exception as e:
        logger.error("SEND_POST failed chat_id=%s err=%s", chat_id, e)
        if "icon_custom_emoji_id" in str(e).lower() and post.get("buttons"):
            fallback_payload = _build_post_payload(bot, post, strip_emoji=True)
            logger.warning(
                "Retrying SEND_POST without icon_custom_emoji_id chat_id=%s", chat_id
            )
            if fallback_payload["is_photo"]:
                return await bot.send_photo(
                    chat_id=chat_id,
                    photo=fallback_payload["photo"],
                    caption=fallback_payload["caption"],
                    caption_entities=fallback_payload["caption_entities"],
                    reply_markup=fallback_payload["reply_markup"],
                )
            return await bot.send_message(
                chat_id=chat_id,
                text=fallback_payload["text"],
                entities=fallback_payload["entities"],
                reply_markup=fallback_payload["reply_markup"],
            )
        raise


async def publish_post(bot, chat_id: int, post: dict) -> None:
    logger.info(
        "PUBLISH_START chat_id=%s stored_entities=%s stored_btn_emojis=%s",
        chat_id,
        post.get("entities"),
        [b.get("emoji_id") for b in post.get("buttons", [])],
    )
    msg = await send_post(bot, chat_id, post)
    logger.info(
        "PUBLISH_DONE chat_id=%s published_message_id=%s", chat_id, msg.message_id
    )


# ---------- commands ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Welcome! Commands:\n"
        "/addchannel - Add the bot to your channel\n"
        "/mychannels - View your saved channels\n"
        "/newpost - Create and publish a post\n"
        "/cancel - Cancel current draft"
    )


async def addchannel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    username = context.bot.username
    link = f"https://t.me/{username}?startchannel&admin=post_messages"
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("➕ Add to Channel", url=link)]]
    )
    await update.message.reply_text(
        "Tap the button below, select your channel, and promote the bot to admin.",
        reply_markup=kb,
    )


async def mychannels(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    channels = await get_user_channels(user_id)
    if not channels:
        await update.message.reply_text(
            "No channels linked to your account yet. Use /addchannel first."
        )
        return

    lines = ["Your channels:"]
    for ch in channels:
        lines.append(f"• {ch['title']} (`{ch['chat_id']}`)")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ---------- /newpost flow ----------
async def newpost(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["post"] = {
        "photo": None,
        "text": "",
        "entities": [],
        "buttons": [],
    }
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⏭ Skip", callback_data="skip")]]
    )
    await update.message.reply_text("Send a photo, or tap Skip.", reply_markup=kb)
    return PHOTO


async def got_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["post"]["photo"] = update.message.photo[-1].file_id
    await update.message.reply_text(
        "Now send the caption (premium emojis are supported), or type `skip`."
    )
    return CAPTION


async def skip_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    await update.callback_query.edit_message_text(
        "Now send the text/caption (premium emojis are supported)."
    )
    return CAPTION


async def got_caption(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    post = context.user_data["post"]
    raw_text = update.message.text or ""
    if raw_text.strip().lower() == "skip" and post.get("photo"):
        post["text"] = ""
        post["entities"] = []
    else:
        post["text"] = raw_text
        post["entities"] = [e.to_dict() for e in (update.message.entities or [])]

    await update.message.reply_text(
        "Send buttons (auto 2 per row, or type `skip`):\n"
        "Label1 - https://t.me/xyz\n"
        "Label2 - https://t.me/abc\n"
        "Label3 - https://t.me/def"
    )
    return BUTTONS


async def got_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        buttons = extract_buttons_from_message(update.message)
    except ValueError as e:
        await update.message.reply_text(f"Invalid format: {e}\nPlease try again.")
        return BUTTONS

    post = context.user_data["post"]
    post["buttons"] = buttons

    if not post.get("photo") and not post.get("text"):
        await update.message.reply_text(
            "Both photo and text cannot be empty. Start over with /newpost."
        )
        context.user_data.pop("post", None)
        return ConversationHandler.END

    await update.message.reply_text("👇 Preview:")
    await send_post(context.bot, update.effective_chat.id, post)

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Publish", callback_data="post_go")],
            [InlineKeyboardButton("❌ Cancel", callback_data="cancel_post")],
        ]
    )
    await update.message.reply_text("Publish this post?", reply_markup=kb)
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("post", None)
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


# ---------- channel selection ----------
async def post_go(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    if "post" not in context.user_data:
        await query.edit_message_text("Post data not found. Create one with /newpost.")
        return

    channels = await get_user_channels(query.from_user.id)
    if not channels:
        await query.edit_message_text(
            "No channels linked to your account. Run /addchannel first."
        )
        return

    channel_buttons = [(ch["title"], f"send:{ch['chat_id']}") for ch in channels]
    rows = [
        [InlineKeyboardButton(title, callback_data=cb) for title, cb in channel_buttons[i : i + 2]]
        for i in range(0, len(channel_buttons), 2)
    ]
    await query.edit_message_text(
        "Which channel should I publish to?",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def send_to(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    post = context.user_data.get("post")
    if not post:
        await query.edit_message_text("Post data not found. Create one with /newpost.")
        return

    chat_id = int(query.data.split(":", 1)[1])
    user_id = query.from_user.id

    if not await is_channel_admin(context.bot, chat_id, user_id):
        await remove_user_channel(user_id, chat_id)
        await query.edit_message_text(
            "You are no longer an admin of this channel. Removed from your list."
        )
        return

    try:
        await publish_post(context.bot, chat_id, post)
        await query.edit_message_text("Published ✅")
        context.user_data.pop("post", None)
    except Exception as e:
        logger.exception("Failed to send post to %s", chat_id)
        await query.edit_message_text(f"Failed to publish: {e}")


async def cancel_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    context.user_data.pop("post", None)
    await query.edit_message_text("Cancelled.")


# ---------- main ----------
def main() -> None:
    app = Application.builder().token(TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("newpost", newpost)],
        states={
            PHOTO: [
                MessageHandler(filters.PHOTO, got_photo),
                CallbackQueryHandler(skip_photo, pattern="^skip$"),
            ],
            CAPTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_caption)
            ],
            BUTTONS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_buttons)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("addchannel", addchannel))
    app.add_handler(CommandHandler("mychannels", mychannels))
    app.add_handler(conv)
    app.add_handler(ChatMemberHandler(track_channel, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(post_go, pattern="^post_go$"))
    app.add_handler(CallbackQueryHandler(send_to, pattern=r"^send:-?\d+$"))
    app.add_handler(CallbackQueryHandler(cancel_post, pattern="^cancel_post$"))

    webhook_path = f"webhook/{TOKEN}"
    full_webhook_url = f"{WEBHOOK_URL}/{webhook_path}"

    app.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=webhook_path,
        webhook_url=full_webhook_url,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
