import json
import logging
import os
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
ADMIN_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_IDS", "").split(",")
    if x.strip().lstrip("-").isdigit()
}
WEBHOOK_URL = os.environ["WEBHOOK_URL"].strip().rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
DB_FILE = os.environ.get("DB_FILE", "channels.json")

if not ADMIN_IDS:
    logger.warning("ADMIN_IDS is empty! Admin commands will not match anyone.")

ADMIN = filters.User(user_id=list(ADMIN_IDS))
PHOTO, CAPTION, BUTTONS = range(3)


# ---------- channel storage ----------
def load_channels() -> dict:
    if os.path.exists(DB_FILE):
        with open(DB_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_channels(data: dict) -> None:
    parent = os.path.dirname(DB_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_file = f"{DB_FILE}.tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_file, DB_FILE)


async def track_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fires when the bot is added to or removed from a channel."""
    change = update.my_chat_member
    if not change:
        return
    chat = change.chat
    if chat.type != "channel":
        return

    channels = load_channels()
    new_status = change.new_chat_member.status
    if new_status in ("administrator", "creator"):
        channels[str(chat.id)] = chat.title
        save_channels(channels)
    elif new_status in ("left", "kicked"):
        channels.pop(str(chat.id), None)
        save_channels(channels)


# ---------- helpers ----------
def parse_buttons(text: str) -> list[tuple[str, str]]:
    if text.strip().lower() in ("skip", "none", "-"):
        return []

    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if " - " not in line:
            raise ValueError(line)
        label, url = line.rsplit(" - ", 1)
        url = url.strip()
        if not url.startswith(("http://", "https://", "tg://")):
            raise ValueError(line)
        rows.append((label.strip(), url))
    return rows


def build_kb(buttons: list[tuple[str, str]]):
    if not buttons:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, url=url)] for label, url in buttons]
    )


async def send_post(bot, chat_id: int, post: dict) -> None:
    kb = build_kb(post.get("buttons", []))
    raw_entities = post.get("entities") or []
    entities = [MessageEntity.de_json(e, bot) for e in raw_entities] or None
    text = post.get("text") or None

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


# ---------- /addchannel ----------
async def addchannel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    username = context.bot.username
    link = f"https://t.me/{username}?startchannel&admin=post_messages"
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("➕ Add to Channel", url=link)]]
    )
    await update.message.reply_text(
        "Tap the button below, select a channel, and promote the bot to admin.",
        reply_markup=kb,
    )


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
        "Send buttons, one per line (or type `skip`):\n"
        "Label - https://t.me/xyz\n"
        "Label2 - https://t.me/abc"
    )
    return BUTTONS


async def got_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        buttons = parse_buttons(update.message.text or "")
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
    if query.from_user.id not in ADMIN_IDS:
        await query.answer("Admins only.", show_alert=True)
        return

    if "post" not in context.user_data:
        await query.edit_message_text("Post data not found. Create one with /newpost.")
        return

    channels = load_channels()
    if not channels:
        await query.edit_message_text(
            "No channels saved yet. Run /addchannel first."
        )
        return

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(title, callback_data=f"send:{cid}")]
            for cid, title in channels.items()
        ]
    )
    await query.edit_message_text("Which channel should I publish to?", reply_markup=kb)


async def send_to(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.from_user.id not in ADMIN_IDS:
        await query.answer("Admins only.", show_alert=True)
        return

    post = context.user_data.get("post")
    if not post:
        await query.edit_message_text("Post data not found. Create one with /newpost.")
        return

    chat_id = int(query.data.split(":", 1)[1])
    try:
        await send_post(context.bot, chat_id, post)
        await query.edit_message_text("Published ✅")
        context.user_data.pop("post", None)
    except Exception as e:
        logger.exception("Failed to send post to %s", chat_id)
        await query.edit_message_text(f"Failed to publish: {e}")


async def cancel_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.from_user.id not in ADMIN_IDS:
        await query.answer("Admins only.", show_alert=True)
        return

    context.user_data.pop("post", None)
    await query.edit_message_text("Cancelled.")


# ---------- main ----------
def main() -> None:
    app = Application.builder().token(TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("newpost", newpost, filters=ADMIN)],
        states={
            PHOTO: [
                MessageHandler(filters.PHOTO & ADMIN, got_photo),
                CallbackQueryHandler(skip_photo, pattern="^skip$"),
            ],
            CAPTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & ADMIN, got_caption)
            ],
            BUTTONS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND & ADMIN, got_buttons)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel, filters=ADMIN)],
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("addchannel", addchannel, filters=ADMIN))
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
