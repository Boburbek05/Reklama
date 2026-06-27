import asyncio
import sqlite3
import logging
import os
import time
from typing import Any, Awaitable, Callable, Dict
from aiogram import BaseMiddleware, Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = 7321532345

bot = Bot(token=TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

# ── Database ──────────────────────────────────────────────────────────────────
conn = sqlite3.connect("/var/data/users.db",check_same_thread=False)
cursor = conn.cursor()

cursor.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id  INTEGER PRIMARY KEY,
        balance  INTEGER DEFAULT 0,
        frozen   INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS campaigns (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        file_id    TEXT,
        view_count INTEGER DEFAULT 0,
        active     INTEGER DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS withdrawals (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        amount      INTEGER NOT NULL,
        card_number TEXT    NOT NULL,
        status      TEXT    DEFAULT 'pending'
    );
""")
conn.commit()

# Schema migrations
for _col, _def in [("msg_type", "TEXT NOT NULL DEFAULT 'video'"), ("caption", "TEXT")]:
    try:
        cursor.execute(f"ALTER TABLE campaigns ADD COLUMN {_col} {_def}")
        conn.commit()
    except Exception:
        pass

try:
    cursor.execute("ALTER TABLE users ADD COLUMN frozen INTEGER DEFAULT 0")
    conn.commit()
except Exception:
    pass

cursor.execute("""
    CREATE TABLE IF NOT EXISTS channels (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        username  TEXT    NOT NULL,
        link      TEXT    NOT NULL,
        sub_count INTEGER DEFAULT 0,
        active    INTEGER DEFAULT 1
    )
""")
cursor.execute("""
    CREATE TABLE IF NOT EXISTS user_ad_views (
        user_id     INTEGER NOT NULL,
        campaign_id INTEGER NOT NULL,
        PRIMARY KEY (user_id, campaign_id)
    )
""")
cursor.execute("""
    CREATE TABLE IF NOT EXISTS active_ad_sessions (
        user_id     INTEGER PRIMARY KEY,
        campaign_id INTEGER NOT NULL,
        start_time  REAL    NOT NULL
    )
""")
conn.commit()

# ── FSM States ────────────────────────────────────────────────────────────────
class WithdrawStates(StatesGroup):
    waiting_amount = State()
    waiting_card   = State()
    waiting_name   = State()

class AdminStates(StatesGroup):
    waiting_video     = State()
    waiting_channel   = State()
    waiting_receipt   = State()   # admin sending payment proof photo
    waiting_broadcast = State()   # admin typing a custom broadcast message

# ── DB-backed helpers for ad session tracking ─────────────────────────────────
def _session_get(user_id: int) -> tuple | None:
    """Return (campaign_id, start_time) for user's active session, or None."""
    cursor.execute(
        "SELECT campaign_id, start_time FROM active_ad_sessions WHERE user_id = ?",
        (user_id,)
    )
    return cursor.fetchone()

def _session_set(user_id: int, campaign_id: int, start_time: float) -> None:
    cursor.execute(
        "INSERT OR REPLACE INTO active_ad_sessions (user_id, campaign_id, start_time) VALUES (?, ?, ?)",
        (user_id, campaign_id, start_time)
    )
    conn.commit()

def _session_clear(user_id: int) -> None:
    cursor.execute("DELETE FROM active_ad_sessions WHERE user_id = ?", (user_id,))
    conn.commit()

async def safe_edit(msg: types.Message, markup=None) -> None:
    """Edit a message's reply markup, silently ignoring 'message not found' errors."""
    try:
        await msg.edit_reply_markup(reply_markup=markup)
    except Exception:
        pass

BROADCAST_TEXT = (
    "🚀 Yangi reklama tayyor!\n"
    "Hozirroq botga kiring va daromad qilishni boshlang! 💰"
)

async def _broadcast_new_ad() -> None:
    """Send a notification to every registered user when a new ad is added.
    Sends in batches of 25 per second to stay well under Telegram flood limits.
    Per-user errors (blocked, deactivated, etc.) are caught and skipped silently.
    """
    cursor.execute("SELECT user_id FROM users")
    user_ids = [row[0] for row in cursor.fetchall()]
    sent = 0
    for uid in user_ids:
        try:
            await bot.send_message(uid, BROADCAST_TEXT)
            sent += 1
        except Exception:
            pass                      # user blocked bot or account deactivated
        if sent % 25 == 0:
            await asyncio.sleep(1)    # pause 1 s after every 25 messages

# ── Keyboards ─────────────────────────────────────────────────────────────────
def main_menu() -> types.ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.row(types.KeyboardButton(text="📺 Reklama ko'rish"))
    kb.row(types.KeyboardButton(text="💰 Balansni tekshirish"))
    kb.row(types.KeyboardButton(text="💳 Pulni yechish"))
    return kb.as_markup(resize_keyboard=True)

def admin_menu() -> types.ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.row(types.KeyboardButton(text="📊 Statistika"))
    kb.row(types.KeyboardButton(text="📢 Reklama joylash"),
           types.KeyboardButton(text="🗑️ Reklamani o'chirish"))
    kb.row(types.KeyboardButton(text="💳 Pul yechish so'rovlari"))
    kb.row(types.KeyboardButton(text="🔗 Kanal qo'shish"),
           types.KeyboardButton(text="❌ Kanalni o'chirish"))
    kb.row(types.KeyboardButton(text="📊 Kanal statistikasi"))
    kb.row(types.KeyboardButton(text="📢 Foydalanuvchilarga e'lon yuborish"))
    kb.row(types.KeyboardButton(text="🔙 Asosiy menyu"))
    return kb.as_markup(resize_keyboard=True)

# ── Subscription helpers ──────────────────────────────────────────────────────
logger = logging.getLogger(__name__)

def get_all_active_channels() -> list[tuple]:
    """Return list of (id, username, link) for every active channel."""
    cursor.execute("SELECT id, username, link FROM channels WHERE active = 1")
    return cursor.fetchall()

async def check_user_subscriptions(user_id: int) -> list[tuple]:
    """
    Returns list of (id, username, link) for channels the user has NOT joined.
    Returns [] if user is subscribed to everything (or no channels are active).
    """
    channels = get_all_active_channels()
    unsubscribed = []
    for cid, username, link in channels:
        try:
            member = await bot.get_chat_member(f"@{username}", user_id)
            if member.status not in ("member", "administrator", "creator"):
                unsubscribed.append((cid, username, link))
        except Exception as e:
            # Log the real error so we can diagnose bot-permission issues
            logger.warning("get_chat_member failed for @%s user %s: %s", username, user_id, e)
            # Treat as NOT subscribed — gate must work even if bot isn't admin yet
            unsubscribed.append((cid, username, link))
    return unsubscribed

def build_sub_prompt(unsubscribed: list[tuple]) -> tuple[str, types.InlineKeyboardMarkup]:
    """Build the block message + inline keyboard from a list of unsubscribed channels."""
    text = "❌ Botdan foydalanish uchun homiy kanallarga a'zo bo'lishingiz shart!\n\n"
    kb = InlineKeyboardBuilder()
    for _, username, link in unsubscribed:
        text += f"📢 @{username}\n"
        kb.row(types.InlineKeyboardButton(
            text=f"➡️ @{username} ga obuna bo'lish",
            url=link
        ))
    kb.row(types.InlineKeyboardButton(text="🔄 Tekshirish", callback_data="check_sub"))
    return text.strip(), kb.as_markup()

# ── Global subscription middleware ────────────────────────────────────────────
class SubscriptionMiddleware(BaseMiddleware):
    """
    Intercepts every message and callback_query.
    If the user is not subscribed to the active channel, the update is blocked
    and the subscription prompt is sent instead.

    Exemptions (always allowed through):
      • Admin user (ADMIN_ID)
      • /start and /admin commands  — they manage their own flow
      • check_sub callback          — so users can verify subscription
    """

    async def __call__(
        self,
        handler: Callable[[types.TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: types.TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        # Determine user_id; exempt certain events unconditionally
        if isinstance(event, types.Message):
            user_id = event.from_user.id
            # /start and /admin manage their own subscription flow
            if event.text and event.text.startswith(("/start", "/admin")):
                return await handler(event, data)
        elif isinstance(event, types.CallbackQuery):
            user_id = event.from_user.id
            # The verify button must always reach its handler
            if event.data == "check_sub":
                return await handler(event, data)
        else:
            return await handler(event, data)

        # Admin is never gated
        if user_id == ADMIN_ID:
            return await handler(event, data)

        # No active channels → no gate
        if not get_all_active_channels():
            return await handler(event, data)

        # Find which channels this user has NOT joined
        unsubscribed = await check_user_subscriptions(user_id)
        if not unsubscribed:
            return await handler(event, data)

        # Block the update and send the subscription prompt
        prompt_text, markup = build_sub_prompt(unsubscribed)
        if isinstance(event, types.Message):
            await event.answer(prompt_text, reply_markup=markup)
        elif isinstance(event, types.CallbackQuery):
            await event.message.answer(prompt_text, reply_markup=markup)
            await event.answer()
        return  # Do NOT forward to the original handler

# ── /start ────────────────────────────────────────────────────────────────────
@dp.message(Command("start"))
async def start_handler(message: types.Message, state: FSMContext):
    user_id = message.from_user.id

    # Always reset: clear FSM state and any stuck ad session
    await state.clear()
    _session_clear(user_id)

    cursor.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    conn.commit()

    # Check active channel subscriptions
    unsubscribed = await check_user_subscriptions(user_id)
    if unsubscribed:
        prompt_text, markup = build_sub_prompt(unsubscribed)
        await message.answer(prompt_text, reply_markup=markup)
        return

    await message.answer(
        f"Xush kelibsiz, {message.from_user.first_name}!\n"
        f"Bu botda reklama ko'rib pul ishlashingiz mumkin.",
        reply_markup=main_menu()
    )

# ── /admin ────────────────────────────────────────────────────────────────────
@dp.message(Command("admin"))
async def admin_handler(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("❌ Sizda admin huquqi yo'q.")
        return
    await message.answer("🔧 Admin Panel:", reply_markup=admin_menu())

# ── Admin panel text-button handlers (registered BEFORE FSM handlers) ─────────
@dp.message(F.text == "📊 Statistika", StateFilter("*"))
async def admin_stats(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    cursor.execute("SELECT COUNT(*) FROM users")
    total_users = cursor.fetchone()[0]
    cursor.execute("SELECT id, view_count FROM campaigns WHERE active = 1")
    campaigns = cursor.fetchall()
    text = f"📊 Statistika\n👥 Jami foydalanuvchilar: {total_users}\n\n📢 Faol reklamalar:\n"
    if campaigns:
        for cid, views in campaigns:
            text += f"  • Reklama #{cid}: {views} ta ko'rish\n"
    else:
        text += "  Hozircha faol reklama yo'q."
    await message.answer(text)

@dp.message(F.text == "📢 Reklama joylash", StateFilter("*"))
async def admin_add_ad_prompt(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await message.answer(
        "📢 Reklama materialini yuboring:\n"
        "• Matn — oddiy xabar\n"
        "• Rasm — foto (caption ixtiyoriy)\n"
        "• Video — video fayl (caption ixtiyoriy)"
    )
    await state.set_state(AdminStates.waiting_video)

@dp.message(F.text == "🗑️ Reklamani o'chirish", StateFilter("*"))
async def admin_delete_ad(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    cursor.execute("SELECT id FROM campaigns WHERE active = 1")
    campaigns = cursor.fetchall()
    if not campaigns:
        await message.answer("❌ Faol reklama yo'q.")
        return
    kb = InlineKeyboardBuilder()
    for (cid,) in campaigns:
        kb.row(types.InlineKeyboardButton(
            text=f"🗑️ Reklama #{cid}",
            callback_data=f"del_campaign:{cid}"
        ))
    await message.answer("O'chirmoqchi bo'lgan reklamani tanlang:", reply_markup=kb.as_markup())

async def _show_next_pending(target: types.Message | types.CallbackQuery) -> None:
    """Fetch the first pending withdrawal and show it to admin, or report empty queue."""
    cursor.execute(
        "SELECT id, user_id, amount, card_number FROM withdrawals "
        "WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
    )
    row = cursor.fetchone()
    send = target.answer if isinstance(target, types.Message) else target.message.answer
    if not row:
        await send("✅ Navbatda so'rovlar qolmadi.")
        return
    wid, uid, amount, card = row
    # Count remaining so admin knows queue depth
    cursor.execute("SELECT COUNT(*) FROM withdrawals WHERE status = 'pending'")
    total = cursor.fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.row(
        types.InlineKeyboardButton(
            text="✅ Tasdiqlash",
            callback_data=f"approve_withdraw:{wid}:{uid}:{amount}"
        ),
        types.InlineKeyboardButton(
            text="❌ Rad etish",
            callback_data=f"reject_withdraw:{wid}:{uid}:{amount}"
        )
    )
    await send(
        f"💳 So'rov #{wid}  |  Navbatda: {total} ta\n"
        f"👤 User ID: {uid}\n"
        f"💰 Miqdor: {amount} so'm\n"
        f"💳 Karta ma'lumotlari: {card}",
        reply_markup=kb.as_markup()
    )

@dp.message(F.text == "💳 Pul yechish so'rovlari", StateFilter("*"))
async def admin_withdrawals(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await _show_next_pending(message)

@dp.message(F.text == "🔙 Asosiy menyu", StateFilter("*"))
async def back_to_main(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("🏠 Asosiy menyu:", reply_markup=main_menu())

# ── Admin: Channel management buttons ─────────────────────────────────────────
@dp.message(F.text == "🔗 Kanal qo'shish", StateFilter("*"))
async def admin_add_channel_prompt(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await message.answer(
        "📢 Kanal username'ini yuboring.\n"
        "Misol: @MyChannel\n\n"
        "⚠️ Bot kanalda admin bo'lishi shart!"
    )
    await state.set_state(AdminStates.waiting_channel)

@dp.message(F.text == "❌ Kanalni o'chirish", StateFilter("*"))
async def admin_remove_channel(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    cursor.execute("SELECT id, username FROM channels WHERE active = 1")
    rows = cursor.fetchall()
    if not rows:
        await message.answer("❌ Hozircha o'chirish uchun faol kanal yo'q.")
        return
    kb = InlineKeyboardBuilder()
    for cid, username in rows:
        kb.row(types.InlineKeyboardButton(
            text=f"❌ @{username}",
            callback_data=f"del_channel:{cid}"
        ))
    await message.answer(
        "🗑️ Qaysi kanalni o'chirmoqchisiz?",
        reply_markup=kb.as_markup()
    )

@dp.callback_query(F.data.startswith("del_channel:"))
async def admin_confirm_delete_channel(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Ruxsat yo'q!", show_alert=True)
        return
    cid = int(callback.data.split(":")[1])
    cursor.execute("SELECT username FROM channels WHERE id = ?", (cid,))
    row = cursor.fetchone()
    if not row:
        await callback.answer("⚠️ Kanal topilmadi.", show_alert=True)
        await safe_edit(callback.message)
        return
    username = row[0]
    cursor.execute("UPDATE channels SET active = 0 WHERE id = ?", (cid,))
    conn.commit()
    try:
        await callback.message.edit_text(
            f"✅ @{username} kanali o'chirildi. Obuna tekshiruvi ushbu kanal uchun to'xtatildi."
        )
    except Exception:
        await callback.message.answer(
            f"✅ @{username} kanali o'chirildi. Obuna tekshiruvi ushbu kanal uchun to'xtatildi."
        )
    await callback.answer()

@dp.message(F.text == "📊 Kanal statistikasi", StateFilter("*"))
async def admin_channel_stats(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    cursor.execute("SELECT username, link, sub_count FROM channels WHERE active = 1")
    rows = cursor.fetchall()
    if not rows:
        await message.answer("❌ Hozircha faol kanal yo'q.")
        return
    text = "📊 Kanal statistikasi\n\n"
    for i, (username, link, sub_count) in enumerate(rows, start=1):
        text += (
            f"{i}. 📢 @{username}\n"
            f"   🔗 {link}\n"
            f"   👥 Bot orqali obuna bo'lganlar: {sub_count} ta\n\n"
        )
    await message.answer(text.strip())

# ── Admin: Custom broadcast ────────────────────────────────────────────────────
@dp.message(F.text == "📢 Foydalanuvchilarga e'lon yuborish", StateFilter("*"))
async def admin_broadcast_prompt(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await message.answer(
        "📝 Foydalanuvchilarga yuboriladigan xabarni kiriting:\n\n"
        "(Bekor qilish uchun /admin yozing)"
    )
    await state.set_state(AdminStates.waiting_broadcast)

@dp.message(AdminStates.waiting_broadcast, F.text)
async def admin_broadcast_send(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    broadcast_text = message.text.strip()
    await state.clear()

    cursor.execute("SELECT COUNT(*) FROM users")
    total = cursor.fetchone()[0]
    await message.answer(
        f"📤 Xabar {total} ta foydalanuvchiga yuborilmoqda...",
        reply_markup=admin_menu()
    )

    async def _do_broadcast():
        cursor.execute("SELECT user_id FROM users")
        user_ids = [row[0] for row in cursor.fetchall()]
        sent = 0
        failed = 0
        for uid in user_ids:
            try:
                await bot.send_message(uid, broadcast_text)
                sent += 1
            except Exception:
                failed += 1
            if (sent + failed) % 25 == 0:
                await asyncio.sleep(1)
        await bot.send_message(
            ADMIN_ID,
            f"✅ Xabar yuborish yakunlandi!\n"
            f"📨 Yuborildi: {sent} ta\n"
            f"❌ Xato (bloklangan): {failed} ta"
        )

    asyncio.create_task(_do_broadcast())

@dp.message(AdminStates.waiting_broadcast)
async def admin_broadcast_invalid(message: types.Message):
    await message.answer("❌ Iltimos, faqat matn yuboring:")

# ── User main-menu handlers (registered BEFORE all FSM handlers) ──────────────
@dp.message(F.text == "📺 Reklama ko'rish", StateFilter("*"))
async def view_ads(message: types.Message):
    user_id = message.from_user.id
    if _session_get(user_id):
        await message.answer("⏳ Oldingi reklamani avval tugatib oling!")
        return
    # Only show ads this user has NOT completed yet
    cursor.execute(
        """
        SELECT id, msg_type, file_id, caption
        FROM campaigns
        WHERE active = 1
          AND id NOT IN (
              SELECT campaign_id FROM user_ad_views WHERE user_id = ?
          )
        ORDER BY RANDOM()
        LIMIT 1
        """,
        (user_id,)
    )
    row = cursor.fetchone()
    if not row:
        await message.answer(
            "🎉 Hozircha barcha reklamalarni ko'rib bo'ldingiz! "
            "Tez orada yangi reklamalar qo'shiladi."
        )
        return
    campaign_id, msg_type, file_id, caption = row
    if msg_type == "video":
        await message.answer_video(video=file_id, caption=caption or None)
    elif msg_type == "photo":
        await message.answer_photo(photo=file_id, caption=caption or None)
    else:
        await message.answer(text=caption)
    _session_set(user_id, campaign_id, time.time())
    asyncio.create_task(_reveal_confirm_button(user_id, campaign_id, message.chat.id))

@dp.message(F.text == "💰 Balansni tekshirish", StateFilter("*"))
async def balance_handler(message: types.Message):
    user_id = message.from_user.id
    cursor.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    conn.commit()
    cursor.execute("SELECT balance, frozen FROM users WHERE user_id = ?", (user_id,))
    res = cursor.fetchone()
    balance = res[0] if res else 0
    frozen  = res[1] if res else 0
    await message.answer(
        f"💰 Sizning balansingiz: {balance} so'm\n"
        f"❄️ Muzlatilgan: {frozen} so'm"
    )

@dp.message(F.text == "💳 Pulni yechish", StateFilter("*"))
async def withdraw_start(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    await state.clear()                          # always start fresh

    cursor.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    res = cursor.fetchone()
    balance = res[0] if res else 0

    if balance < 5000:
        await message.answer(
            f"❌ Balans yetarli emas!\nMinimal: 5,000 so'm\nSizniki: {balance} so'm"
        )
        return

    await message.answer(
        f"💰 Qancha so'm yechmoqchisiz?\n"
        f"Mavjud balans: {balance} so'm | Minimal: 5,000 so'm"
    )
    await state.set_state(WithdrawStates.waiting_amount)   # ← state set LAST

# ── Admin: FSM ad upload handlers ─────────────────────────────────────────────
@dp.message(AdminStates.waiting_video, F.video)
async def admin_receive_video(message: types.Message, state: FSMContext):
    cursor.execute(
        "INSERT INTO campaigns (msg_type, file_id, caption) VALUES (?, ?, ?)",
        ("video", message.video.file_id, message.caption or "")
    )
    conn.commit()
    campaign_id = cursor.lastrowid
    await state.clear()
    await message.answer(f"✅ Video reklama #{campaign_id} qo'shildi!", reply_markup=admin_menu())
    asyncio.create_task(_broadcast_new_ad())

@dp.message(AdminStates.waiting_video, F.photo)
async def admin_receive_photo(message: types.Message, state: FSMContext):
    cursor.execute(
        "INSERT INTO campaigns (msg_type, file_id, caption) VALUES (?, ?, ?)",
        ("photo", message.photo[-1].file_id, message.caption or "")
    )
    conn.commit()
    campaign_id = cursor.lastrowid
    await state.clear()
    await message.answer(f"✅ Rasm reklama #{campaign_id} qo'shildi!", reply_markup=admin_menu())
    asyncio.create_task(_broadcast_new_ad())

@dp.message(AdminStates.waiting_video, F.text)
async def admin_receive_text_ad(message: types.Message, state: FSMContext):
    cursor.execute(
        "INSERT INTO campaigns (msg_type, file_id, caption) VALUES (?, ?, ?)",
        ("text", "", message.text)
    )
    conn.commit()
    campaign_id = cursor.lastrowid
    await state.clear()
    await message.answer(f"✅ Matn reklama #{campaign_id} qo'shildi!", reply_markup=admin_menu())
    asyncio.create_task(_broadcast_new_ad())

@dp.message(AdminStates.waiting_video)
async def admin_receive_invalid(message: types.Message):
    await message.answer("❌ Matn, rasm yoki video yuboring!")

# ── Admin: Channel FSM receive ────────────────────────────────────────────────
@dp.message(AdminStates.waiting_channel, F.text)
async def admin_receive_channel(message: types.Message, state: FSMContext):
    raw = message.text.strip()

    # Accept full URLs like https://t.me/username or t.me/username
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix):]
            break

    # Strip leading @ and any trailing slashes/spaces
    username = raw.lstrip("@").rstrip("/").strip()

    # Remove any query params or path suffixes (e.g. username?start=xxx)
    username = username.split("?")[0].split("/")[0]

    if not username:
        await message.answer("❌ Noto'g'ri format. @ChannelUsername yoki https://t.me/Username yuboring:")
        return

    link = f"https://t.me/{username}"
    cursor.execute(
        "INSERT INTO channels (username, link) VALUES (?, ?)",
        (username, link)
    )
    conn.commit()
    await message.answer(
        f"✅ Kanal qo'shildi!\n📢 @{username}\n🔗 {link}\n\n"
        f"⚠️ Botni kanalga admin qilib qo'ying, aks holda obuna tekshiruvi ishlamaydi.",
        reply_markup=admin_menu()
    )
    await state.clear()

@dp.message(AdminStates.waiting_channel)
async def admin_receive_channel_invalid(message: types.Message):
    await message.answer("❌ Iltimos, kanal username'ini matn ko'rinishida yuboring (@ChannelName):")

# ── Admin: Delete campaign inline callback ────────────────────────────────────
@dp.callback_query(F.data.startswith("del_campaign:"))
async def delete_campaign(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Ruxsat yo'q!", show_alert=True)
        return
    campaign_id = int(callback.data.split(":")[1])
    cursor.execute("UPDATE campaigns SET active = 0 WHERE id = ?", (campaign_id,))
    conn.commit()
    try:
        await callback.message.edit_text(f"✅ Reklama #{campaign_id} o'chirildi.")
    except Exception:
        await callback.message.answer(f"✅ Reklama #{campaign_id} o'chirildi.")
    await callback.answer()

async def _reveal_confirm_button(user_id: int, campaign_id: int, chat_id: int):
    await asyncio.sleep(15)
    # Only send the button if this session is still active in the DB
    session = _session_get(user_id)
    if not session or session[0] != campaign_id:
        return
    kb = InlineKeyboardBuilder()
    kb.row(types.InlineKeyboardButton(
        text="✅ Tasdiqlash",
        callback_data=f"confirm_watch:{campaign_id}"
    ))
    try:
        await bot.send_message(chat_id, "✅ Reklama tugadi! Mukofot olish uchun bosing:", reply_markup=kb.as_markup())
    except Exception:
        pass

@dp.callback_query(F.data.startswith("confirm_watch:"))
async def confirm_watch(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    campaign_id = int(callback.data.split(":")[1])

    # Look up the session from the DB — survives Telegram minimise / app restarts
    session = _session_get(user_id)

    if not session or session[0] != campaign_id:
        await callback.answer("⚠️ Avval reklama boshlang!", show_alert=True)
        return

    elapsed = time.time() - session[1]

    if elapsed < 15:
        await callback.answer("⏳ Iltimos, reklamani oxirigacha ko'ring!", show_alert=True)
        return

    # 15 seconds have passed — reward the user and record the view
    cursor.execute("UPDATE users SET balance = balance + 50 WHERE user_id = ?", (user_id,))
    cursor.execute("UPDATE campaigns SET view_count = view_count + 1 WHERE id = ?", (campaign_id,))
    cursor.execute(
        "INSERT OR IGNORE INTO user_ad_views (user_id, campaign_id) VALUES (?, ?)",
        (user_id, campaign_id)
    )
    conn.commit()
    _session_clear(user_id)

    await callback.answer("✅ Hisobingizga 50 so'm qo'shildi!", show_alert=True)
    await safe_edit(callback.message)

# ── Withdrawal FSM ────────────────────────────────────────────────────────────
# Step 1 reply: user sends the amount
@dp.message(WithdrawStates.waiting_amount)
async def withdraw_amount(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    try:
        amount = int(message.text.strip())
    except ValueError:
        await message.answer("❌ Iltimos, faqat raqam kiriting:")
        return

    if amount < 5000:
        await message.answer("❌ Minimal yechish miqdori 5,000 so'm:")
        return

    cursor.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    res = cursor.fetchone()
    balance = res[0] if res else 0

    if amount > balance:
        await message.answer(f"❌ Balans yetarli emas! Mavjud: {balance} so'm")
        return

    # Amount is valid — save it, do NOT touch balance yet, do NOT notify admin
    await state.update_data(amount=amount)
    await message.answer(
        "💳 Karta raqamingiz va ism-familiyangizni kiriting:\n\n"
        "(Masalan: 8600 1234 5678 9012, Eshmatov Toshmat)"
    )
    await state.set_state(WithdrawStates.waiting_card)   # ← state set LAST

# Step 2 reply: user sends card details + name
@dp.message(WithdrawStates.waiting_card)
async def withdraw_card(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    card_details = message.text.strip()
    if not card_details:
        await message.answer(
            "❌ Karta ma'lumotlarini kiriting:\n\n"
            "(Masalan: 8600 1234 5678 9012, Eshmatov Toshmat)"
        )
        return

    data = await state.get_data()
    amount = data.get("amount")
    if not amount:
        await state.clear()
        await message.answer("❌ Xatolik yuz berdi. Iltimos, qaytadan boshlang.")
        return

    # Only NOW: freeze balance and add to the pending queue
    cursor.execute(
        "UPDATE users SET balance = balance - ?, frozen = frozen + ? WHERE user_id = ?",
        (amount, amount, user_id)
    )
    cursor.execute(
        "INSERT INTO withdrawals (user_id, amount, card_number) VALUES (?, ?, ?)",
        (user_id, amount, card_details)
    )
    conn.commit()
    await state.clear()

    await message.answer(
        "⏳ So'rovingiz qabul qilindi va navbatga qo'yildi.\n"
        "Admin tasdiqlaganidan keyin sizga chek yuboriladi."
    )

# ── Admin: Approve withdrawal → ask for receipt photo ─────────────────────────
@dp.callback_query(F.data.startswith("approve_withdraw:"))
async def approve_withdraw(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Ruxsat yo'q!", show_alert=True)
        return
    _, wid, uid, amount = callback.data.split(":")
    wid, uid, amount = int(wid), int(uid), int(amount)

    cursor.execute("SELECT status FROM withdrawals WHERE id = ?", (wid,))
    row = cursor.fetchone()
    if not row or row[0] != "pending":
        await callback.answer("⚠️ Bu so'rov allaqachon ko'rib chiqilgan.", show_alert=True)
        return

    # Store context in admin FSM — wait for receipt photo
    await state.update_data(wid=wid, uid=uid, amount=amount)
    await state.set_state(AdminStates.waiting_receipt)

    try:
        await callback.message.edit_text(
            callback.message.text + "\n\n📸 Endi to'lov chekini (rasmini) yuboring:"
        )
    except Exception:
        await callback.message.answer("📸 To'lov chekini (rasmini) yuboring:")
    await callback.answer()

# ── Admin: Receipt photo → forward to user, load next ─────────────────────────
@dp.message(AdminStates.waiting_receipt, F.photo)
async def admin_receipt_photo(message: types.Message, state: FSMContext):
    data = await state.get_data()
    wid = data.get("wid")
    uid = data.get("uid")
    amount = data.get("amount")
    await state.clear()

    if not wid or not uid or not amount:
        await message.answer("❌ Xatolik: ma'lumot topilmadi. Qaytadan boshlang.")
        return

    cursor.execute("UPDATE withdrawals SET status = 'approved' WHERE id = ?", (wid,))
    cursor.execute("UPDATE users SET frozen = frozen - ? WHERE user_id = ?", (amount, uid))
    conn.commit()

    # Forward receipt to user
    await bot.send_photo(
        uid,
        message.photo[-1].file_id,
        caption="✅ Sizning pulingiz o'tkazildi!"
    )
    await message.answer(f"✅ So'rov #{wid} tasdiqlandi. Chek foydalanuvchiga yuborildi.")

    # Auto-load next pending request
    await _show_next_pending(message)

@dp.message(AdminStates.waiting_receipt)
async def admin_receipt_invalid(message: types.Message):
    await message.answer("❌ Iltimos, faqat rasm (chek/kvitansiya) yuboring:")

# ── Admin: Reject withdrawal ──────────────────────────────────────────────────
@dp.callback_query(F.data.startswith("reject_withdraw:"))
async def reject_withdraw(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Ruxsat yo'q!", show_alert=True)
        return
    _, wid, uid, amount = callback.data.split(":")
    wid, uid, amount = int(wid), int(uid), int(amount)

    cursor.execute("SELECT status FROM withdrawals WHERE id = ?", (wid,))
    row = cursor.fetchone()
    if not row or row[0] != "pending":
        await callback.answer("⚠️ Bu so'rov allaqachon ko'rib chiqilgan.", show_alert=True)
        return

    cursor.execute("UPDATE withdrawals SET status = 'rejected' WHERE id = ?", (wid,))
    cursor.execute(
        "UPDATE users SET balance = balance + ?, frozen = frozen - ? WHERE user_id = ?",
        (amount, amount, uid)
    )
    conn.commit()

    await safe_edit(callback.message)
    await callback.answer("❌ Rad etildi!")
    await bot.send_message(uid, "❌ Pul yechish so'rovingiz rad etildi.\nMablag' balansingizga qaytarildi.")

    # Auto-load next pending request
    await _show_next_pending(callback)
    await bot.send_message(
        uid,
        "❌ Pul yechish so'rovingiz rad etildi.\n"
        "Mablag' balansingizga qaytarildi."
    )

# ── Subscription check callback ───────────────────────────────────────────────
@dp.callback_query(F.data == "check_sub")
async def check_sub_handler(callback: types.CallbackQuery):
    user_id = callback.from_user.id

    # No active channels at all → let the user straight in
    channels = get_all_active_channels()
    if not channels:
        await safe_edit(callback.message)
        await callback.message.answer(
            f"Xush kelibsiz, {callback.from_user.first_name}!\n"
            f"Bu botda reklama ko'rib pul ishlashingiz mumkin.",
            reply_markup=main_menu()
        )
        await callback.answer()
        return

    # Check which channels are still unjoined
    unsubscribed = await check_user_subscriptions(user_id)
    if unsubscribed:
        # Still missing some — refresh the prompt inline
        prompt_text, markup = build_sub_prompt(unsubscribed)
        await callback.answer("❌ Hali barcha kanallarga a'zo bo'lmadingiz!", show_alert=True)
        await safe_edit(callback.message, markup)
        return

    # Fully subscribed — increment sub_count for every channel and open the bot
    for cid, _, _ in channels:
        cursor.execute(
            "UPDATE channels SET sub_count = sub_count + 1 WHERE id = ?", (cid,)
        )
    conn.commit()

    await safe_edit(callback.message)
    await callback.message.answer(
        f"✅ Rahmat! Obuna tasdiqlandi.\n\n"
        f"Xush kelibsiz, {callback.from_user.first_name}!\n"
        f"Bu botda reklama ko'rib pul ishlashingiz mumkin.",
        reply_markup=main_menu()
    )
    await callback.answer()

# ── Run ───────────────────────────────────────────────────────────────────────
async def main():
    # Register global subscription gate on every message and callback
    dp.message.outer_middleware(SubscriptionMiddleware())
    dp.callback_query.outer_middleware(SubscriptionMiddleware())

    print("Bot muvaffaqiyatli ishga tushmoqda...")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
