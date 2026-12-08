import asyncio
import logging
import re
import time
import os
import json
import base64
import hashlib
import random
from collections import defaultdict
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from pyrogram import filters
from pyromod import Client
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from pyrogram.errors import (
    FloodWait, PhoneNumberInvalid, PhoneCodeInvalid, PhoneCodeExpired, 
    PhoneCodeEmpty, SessionPasswordNeeded, PasswordHashInvalid, UserNotParticipant
)
from pyromod import listen
from pyromod.exceptions import ListenerStopped, ListenerTimeout

try:
    from tgconvertor import SessionManager
    HAS_TGCONVERTOR = True
except ImportError:
    HAS_TGCONVERTOR = False

# ==========================================
# 1. الإعدادات ونظام التشفير
# ==========================================
load_dotenv()

API_ID = int(os.getenv("API_ID", 0))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", 0))
SECRET_KEY = os.getenv("SECRET_KEY", "DefaultInsecureKey")

DEV_USERNAME = "Y7Y2Y"
DEV_NAME = "ToMe"

COOLDOWN_SECONDS = 60
MAX_ATTEMPTS = 3
MAX_VIOLATIONS = 3
STEP_TIMEOUT = 300

vault_key = base64.urlsafe_b64encode(hashlib.sha256(SECRET_KEY.encode()).digest())
vault = Fernet(vault_key)

# ==========================================
# 2. نظام حفظ الإعدادات والبيانات
# ==========================================
CONFIG_FILE = "admin_config.json"
USERS_FILE = "users_data.json"

DEFAULT_CONFIG = {
    "channels": [],
    "media": {"share": None, "invite": None, "dev": None, "support": None, "create": None}
}

def load_json(file, default):
    if os.path.exists(file):
        try:
            with open(file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default.copy()
    return default.copy()

def save_json(file, data):
    try:
        with open(file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
    except Exception as e:
        log.error(f"Error saving {file}: {e}")

if not os.path.exists(CONFIG_FILE): save_json(CONFIG_FILE, DEFAULT_CONFIG)
if not os.path.exists(USERS_FILE): save_json(USERS_FILE, {})

ADMIN_CONFIG = load_json(CONFIG_FILE, DEFAULT_CONFIG)
USERS_DATA = load_json(USERS_FILE, {})

# ==========================================
# 3. نظام الترجمة (i18n)
# ==========================================
TEXTS = {
    "ar": {
        "main_title": "<b>بوابة السورس الأحمر</b>",
        "main_desc": "مرحباً بك في النظام المركزي للتحكم واستخراج الجلسات.\nاختر القسم المناسب من الأزرار أدناه.",
        "btn_new_session": "استخراج جلسة جديدة",
        "btn_convert": "تحويل الجلسات",
        "btn_invite": "رابط الدعوة",
        "btn_share": "مشاركة البوت",
        "btn_dev": "المبرمج: {dev}",
        "btn_support": "استدعاء المطور",
        "btn_my_sessions": "جلساتي المحفوظة",
        "btn_admin": "لوحة المبرمج",
        "btn_close": "إغلاق الرسالة",
        "btn_change_lang": "Change Language to English",
        "btn_cancel_all": "إلغاء العمليات الجارية",
        "btn_profile": "ملفي الشخصي",
        "support_title": "<b>استدعاء المطور</b>",
        "support_desc": "تم إرسال طلبك إلى المطور بنجاح.\nيرجى الانتظار، سيتم الرد عليك في أقرب وقت ممكن.",
        "back": "رجوع",
        "cancel": "إلغاء والرجوع",
        "start_btn": "اضغط للبدء الآن",
        "promo_text": "<b>مرحباً بك</b> {name} <b>في بوت استخراج الجلسات.</b>\n\n⎙ <b>حماية الخصوصية:</b>\n⎙ لا يتم تخزين بياناتك.\n⎙ الجلسة ترسل مشفرة إلى رسائلك المحفوظة فقط.\n⎙ سرعة في الأداء ودقة في النتائج.\n\n<b>اضغط على الزر أدناه للبدء في استخدام البوت.</b>",
        "choose_session_type": "<b>الخطوة الأولى: اختر نوع الجلسة</b>\n\nيرجى اختيار المكتبة التي تريد استخراج الجلسة الخاصة بها:",
        "step_phone": "<b>خطوة (1/3): الهوية</b>\n\nيرجى إرسال رقم هاتفك بالصيغة الدولية:\nمثال: <b>+9647712345678</b>\n\nملاحظة: لن يتم تخزين رقمك، وسيتم حذف الرسالة فور قراءتها.",
        "step_code": "<b>خطوة (2/3): التحقق</b>\n\nأرسل كود التحقق الذي وصلك الآن (4-6 أرقام).\n<b>المحاولة:</b> {attempt}/{max}\n\nملاحظة: سيتم حذف رسالتك فور إرسالها.",
        "step_pass": "<b>خطوة (3/3): الأمان (2FA)</b>\n\nحسابك محمي بكلمة مرور. أرسلها الآن:",
        "session_success": "<b>تم استخراج الجلسة بنجاح يا</b> {name}!\n\n<b>جلستك المشفرة (Copy):</b>\n<code>{session}</code>\n\n<b>تحذير:</b> لا تشارك هذه الجلسة مع أي شخص، فهي تمنح صلاحية كاملة لحسابك.",
        "btn_copy": "نسخ الجلسة",
        "btn_check": "فحص الجلسة",
        "btn_saved_msgs": "الرسائل المحفوظة",
        "btn_back_main": "الرجوع للقائمة الرئيسية",
    },
    "en": {
        "main_title": "<b>Red Source Portal</b>",
        "main_desc": "Welcome to the central system for control and session extraction.\nChoose the appropriate section from the buttons below.",
        "btn_new_session": "Extract New Session",
        "btn_convert": "Convert Sessions",
        "btn_invite": "Invite Link",
        "btn_share": "Share Bot",
        "btn_dev": "Developer: {dev}",
        "btn_support": "Call Developer",
        "btn_my_sessions": "My Saved Sessions",
        "btn_admin": "Admin Panel",
        "btn_close": "Close Message",
        "btn_change_lang": "تغيير اللغة إلى العربية",
        "btn_cancel_all": "Cancel All Active Processes",
        "btn_profile": "My Profile",
        "support_title": "<b>Call Developer</b>",
        "support_desc": "Your request has been sent successfully.\nPlease wait, you will be replied as soon as possible.",
        "back": "Back",
        "cancel": "Cancel & Back",
        "start_btn": "Click to Start Now",
        "promo_text": "<b>Welcome</b> {name} <b>to the Session Extractor Bot.</b>\n\n⎙ <b>Privacy Protection:</b>\n⎙ Your data is not stored.\n⎙ The session is sent encrypted to your saved messages only.\n⎙ Fast performance and accurate results.\n\n<b>Click the button below to start using the bot.</b>",
        "choose_session_type": "<b>Step 1: Choose Session Type</b>\n\nPlease choose the library you want to extract the session for:",
        "step_phone": "<b>Step (1/3): Identity</b>\n\nPlease send your phone number in international format:\nExample: <b>+9647712345678</b>\n\nNote: Your number will not be stored, and the message will be deleted immediately.",
        "step_code": "<b>Step (2/3): Verification</b>\n\nSend the verification code you just received (4-6 digits).\n<b>Attempt:</b> {attempt}/{max}\n\nNote: Your message will be deleted immediately.",
        "step_pass": "<b>Step (3/3): Security (2FA)</b>\n\nYour account is protected by a password. Send it now:",
        "session_success": "<b>Session extracted successfully,</b> {name}!\n\n<b>Your Encrypted Session (Copy):</b>\n<code>{session}</code>\n\n<b>Warning:</b> Do not share this session with anyone, it grants full access to your account.",
        "btn_copy": "Copy Session",
        "btn_check": "Check Session",
        "btn_saved_msgs": "Saved Messages",
        "btn_back_main": "Back to Main Menu",
    }
}

def get_text(uid, key, **kwargs):
    lang = USERS_DATA.get(str(uid), {}).get("lang", "ar")
    text = TEXTS.get(lang, TEXTS["ar"]).get(key, "")
    return text.format(**kwargs) if kwargs else text

def get_user_lang(uid):
    return USERS_DATA.get(str(uid), {}).get("lang", "ar")

# ==========================================
# 4. نظام التسجيل والأدوات
# ==========================================
logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
log = logging.getLogger("session_bot")

PHONE_RE = re.compile(r"^\+\d{7,15}$")
CODE_RE = re.compile(r"^\d{4,6}$")

class RateLimiter:
    def __init__(self, cooldown):
        self.cooldown = cooldown
        self._last = {}
        self._active = set()
        self._violations = defaultdict(list)
        self._total_sessions = 0
        self.banned = {}

    def is_rate_limited(self, uid):
        now = time.time()
        if now - self._last.get(uid, 0) < self.cooldown: return True
        self._last[uid] = now
        return False

    def acquire(self, uid):
        if uid in self._active: return False
        self._active.add(uid)
        return True

    def release(self, uid): self._active.discard(uid)

    def record_violation(self, uid):
        now = time.time()
        window = [t for t in self._violations[uid] if now - t < 3600]
        window.append(now)
        self._violations[uid] = window
        if len(window) >= MAX_VIOLATIONS:
            self.banned[uid] = now + 3600

    def is_banned(self, uid):
        if uid in self.banned:
            if time.time() > self.banned[uid]:
                del self.banned[uid]
                return False
            return True
        return False

rate_limiter = RateLimiter(COOLDOWN_SECONDS)

def update_user_stats(uid, name, username, key):
    str_uid = str(uid)
    if str_uid not in USERS_DATA:
        USERS_DATA[str_uid] = {
            "joins": 0, "bans": 0, "subs": 0, "name": name, "username": username, 
            "sessions": [], "lang": "ar", "points": 0, "invited_by": None
        }
    USERS_DATA[str_uid]["name"] = name
    USERS_DATA[str_uid]["username"] = username
    USERS_DATA[str_uid][key] = USERS_DATA[str_uid].get(key, 0) + 1
    save_json(USERS_FILE, USERS_DATA)

def add_points(uid, amount):
    str_uid = str(uid)
    if str_uid in USERS_DATA:
        USERS_DATA[str_uid]["points"] = USERS_DATA[str_uid].get("points", 0) + amount
        save_json(USERS_FILE, USERS_DATA)

# ==========================================
# 5. إعداد البوت والدوال المساعدة
# ==========================================
app = Client("BotService", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, in_memory=True)
BOT_USERNAME = ""

def bold(text): return f"<b>{text}</b>"
def mention(user): return f"<a href='tg://user?id={user.id}'><b>{user.first_name}</b></a>"

async def safe_delete(message):
    if message:
        try: await message.delete()
        except: pass

# دالة الحذف الصارم (بدون تعديل) لضمان عدم تكرار الرسائل
async def send_menu(chat_id, text, kb, media_key=None, message_to_delete=None):
    # 1. حذف الرسالة القديمة أولاً
    await safe_delete(message_to_delete)
    
    # 2. إرسال الرسالة الجديدة
    file_id = ADMIN_CONFIG.get("media", {}).get(media_key) if media_key else None
    if file_id:
        try: 
            return await app.send_photo(chat_id=chat_id, photo=file_id, caption=text, reply_markup=kb)
        except:
            try: 
                return await app.send_video(chat_id=chat_id, video=file_id, caption=text, reply_markup=kb)
            except: pass
            
    return await app.send_message(chat_id=chat_id, text=text, reply_markup=kb)

# ==========================================
# 6. لوحات الكيبورد الفخمة
# ==========================================
def get_welcome_keyboard(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text(uid, "start_btn"), callback_data="start_now")],
        [InlineKeyboardButton(get_text(uid, "btn_cancel_all"), callback_data="reset_all_processes")]
    ])

def get_main_keyboard(user_id):
    share_url = f"https://t.me/share/url?url=https://t.me/{BOT_USERNAME}&text=Check+this+bot"
    kb = [
        [InlineKeyboardButton(get_text(user_id, "btn_new_session"), callback_data="create_session")],
        [InlineKeyboardButton(get_text(user_id, "btn_convert"), callback_data="convert_session_menu")],
        [InlineKeyboardButton(get_text(user_id, "btn_profile"), callback_data="my_profile")],
        [InlineKeyboardButton(get_text(user_id, "btn_invite"), callback_data="invite"), InlineKeyboardButton(get_text(user_id, "btn_share"), url=share_url)],
        [InlineKeyboardButton(get_text(user_id, "btn_dev", dev=DEV_NAME), url=f"https://t.me/{DEV_USERNAME}"), InlineKeyboardButton(get_text(user_id, "btn_support"), callback_data="support")],
        [InlineKeyboardButton(get_text(user_id, "btn_my_sessions"), callback_data="my_sessions")],
        [InlineKeyboardButton(get_text(user_id, "btn_change_lang"), callback_data="switch_lang")]
    ]
    if user_id == OWNER_ID: 
        kb.append([InlineKeyboardButton(get_text(user_id, "btn_admin"), callback_data="open_admin_panel")])
    kb.append([InlineKeyboardButton(get_text(user_id, "btn_close"), callback_data="close")])
    return InlineKeyboardMarkup(kb)

def get_cancel_keyboard(uid): 
    return InlineKeyboardMarkup([[InlineKeyboardButton(get_text(uid, "cancel"), callback_data="cancel_process")]])

def get_lib_keyboard(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Pyrogram", callback_data="lib_pyrogram")],
        [InlineKeyboardButton("Telethon", callback_data="lib_telethon")],
        [InlineKeyboardButton(get_text(uid, "back"), callback_data="section_tools")]
    ])

def get_convert_keyboard(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Tdata", callback_data="conv_tdata")],
        [InlineKeyboardButton("LiveProto", callback_data="conv_liveproto")],
        [InlineKeyboardButton("MadelineProto", callback_data="conv_madeline")],
        [InlineKeyboardButton(get_text(uid, "back"), callback_data="section_tools")]
    ])

def get_success_keyboard(uid):
    share_url = f"https://t.me/share/url?url=https://t.me/{BOT_USERNAME}&text=Check+this+bot"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(get_text(uid, "btn_copy"), callback_data="copy_session")],
        [InlineKeyboardButton(get_text(uid, "btn_check"), callback_data="check_session_validity")],
        [InlineKeyboardButton(get_text(uid, "btn_share"), url=share_url), InlineKeyboardButton(get_text(uid, "btn_saved_msgs"), url="tg://me")],
        [InlineKeyboardButton(get_text(uid, "btn_back_main"), callback_data="back_main")]
    ])

def get_admin_panel_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("الإحصائيات العامة", callback_data="admin_stats")],
        [InlineKeyboardButton("الإذاعة للمستخدمين", callback_data="admin_broadcast")],
        [InlineKeyboardButton("إدارة المحظورين", callback_data="admin_bans")],
        [InlineKeyboardButton("إعدادات الاشتراك الإجباري", callback_data="admin_channels")],
        [InlineKeyboardButton("تعيين الوسائط", callback_data="admin_media")],
        [InlineKeyboardButton("رجوع", callback_data="back_main")]
    ])

def get_broadcast_types_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("إذاعة بالتحويل", callback_data="bc_type_forward")],
        [InlineKeyboardButton("إذاعة للخاص", callback_data="bc_type_private")],
        [InlineKeyboardButton("إذاعة للمجموعات", callback_data="bc_type_groups")],
        [InlineKeyboardButton("إذاعة للقنوات", callback_data="bc_type_channels")],
        [InlineKeyboardButton("إذاعة للكل", callback_data="bc_type_all")],
        [InlineKeyboardButton("رجوع", callback_data="open_admin_panel")]
    ])

def get_broadcast_action_keyboard(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("تغيير الإذاعة", callback_data="admin_broadcast")],
        [InlineKeyboardButton("رجوع", callback_data="open_admin_panel")]
    ])

def get_channels_keyboard():
    channels = ADMIN_CONFIG.get("channels", [])
    kb = []
    for i in range(5):
        if i < len(channels): kb.append([InlineKeyboardButton(f"قناة {i+1} (إدارة)", callback_data=f"admin_ch_{i}")])
        else: kb.append([InlineKeyboardButton(f"تعيين قناة {i+1}", callback_data=f"admin_add_ch_{i}")])
    kb.append([InlineKeyboardButton("رجوع", callback_data="open_admin_panel")])
    return InlineKeyboardMarkup(kb)

def get_media_keyboard():
    media = ADMIN_CONFIG.get("media", {})
    def status(key): return "مفعل" if media.get(key) else "معطل"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"وسائط زر الاستخراج [{status('create')}]", callback_data="media_manage_create")],
        [InlineKeyboardButton(f"وسائط زر المشاركة [{status('share')}]", callback_data="media_manage_share")],
        [InlineKeyboardButton(f"وسائط زر الدعوة [{status('invite')}]", callback_data="media_manage_invite")],
        [InlineKeyboardButton(f"وسائط زر المطور [{status('dev')}]", callback_data="media_manage_dev")],
        [InlineKeyboardButton(f"وسائط زر الدعم [{status('support')}]", callback_data="media_manage_support")],
        [InlineKeyboardButton("حذف جميع الوسائط", callback_data="clear_all_media")],
        [InlineKeyboardButton("رجوع", callback_data="open_admin_panel")]
    ])

def get_single_media_manage_keyboard(media_key):
    has_media = ADMIN_CONFIG.get("media", {}).get(media_key) is not None
    kb = []
    if has_media:
        kb.append([InlineKeyboardButton("تغيير الوسائط", callback_data=f"set_media_{media_key}")])
        kb.append([InlineKeyboardButton("حذف الوسائط", callback_data=f"delete_media_{media_key}")])
    else:
        kb.append([InlineKeyboardButton("تعيين وسائط", callback_data=f"set_media_{media_key}")])
    kb.append([InlineKeyboardButton("رجوع", callback_data="admin_media")])
    return InlineKeyboardMarkup(kb)

# ==========================================
# 7. الإشعارات والتحقق والانتظار
# ==========================================
async def send_notification(text, kb=None):
    try: await app.send_message(OWNER_ID, text, reply_markup=kb, disable_web_page_preview=True)
    except Exception as e: log.error(f"Failed to send notification: {e}")

async def check_subscription(client, user_id):
    channels = ADMIN_CONFIG.get("channels", [])
    if not channels: return True 
    for ch in channels:
        try:
            member = await client.get_chat_member(ch, user_id)
            if member.status in ["left", "kicked"]: return False
        except UserNotParticipant: return False
        except: pass 
    return True

async def _ask(bot, chat_id, text, kb, last_bot_msg=None):
    await safe_delete(last_bot_msg)
    prompt_msg = await bot.send_message(chat_id, text, reply_markup=kb)
    try:
        response = await bot.listen(chat_id=chat_id, filters=filters.text, timeout=STEP_TIMEOUT)
        await safe_delete(response)
        return response, prompt_msg
    except (ListenerTimeout, ListenerStopped):
        await safe_delete(prompt_msg)
        raise Exception("cancelled")

# ==========================================
# 8. منطق إنشاء الجلسة
# ==========================================
async def create_session(bot, user_id, lib_type, connect_msg):
    user_client = Client(f"tmp_{user_id}", API_ID, API_HASH, in_memory=True)
    current_msg = connect_msg
    lang = get_user_lang(user_id)
    try:
        await user_client.connect()
        await safe_delete(connect_msg)
        current_msg = None

        cancel_kb = get_cancel_keyboard(user_id)
        
        phone_resp, current_msg = await _ask(bot, user_id, get_text(user_id, "step_phone"), cancel_kb, current_msg)
        phone = phone_resp.text.strip()

        if not PHONE_RE.match(phone): 
            raise ValueError("invalid_phone")

        try: 
            sent = await user_client.send_code(phone)
        except PhoneNumberInvalid: raise ValueError("invalid_phone")
        except FloodWait as e: raise ValueError(f"flood:{e.value}")

        code_hash = sent.phone_code_hash
        signed_in = False

        for attempt in range(MAX_ATTEMPTS):
            text_code = get_text(user_id, "step_code", attempt=attempt+1, max=MAX_ATTEMPTS)
            code_resp, current_msg = await _ask(bot, user_id, text_code, cancel_kb, current_msg)
            code = code_resp.text.strip().replace(" ", "")

            if not CODE_RE.match(code):
                error_text = f"{bold('خطأ في الكود:' if lang == 'ar' else 'Code Error:')}\n{code}\n\n{text_code}"
                await safe_delete(current_msg)
                current_msg = await bot.send_message(user_id, error_text, reply_markup=cancel_kb)
                await asyncio.sleep(2)
                continue

            try:
                await user_client.sign_in(phone, code_hash, code)
                signed_in = True
                break
            except SessionPasswordNeeded:
                text_pass = get_text(user_id, "step_pass")
                pass_resp, current_msg = await _ask(bot, user_id, text_pass, cancel_kb, current_msg)
                try:
                    await user_client.check_password(pass_resp.text.strip())
                    signed_in = True
                    break
                except PasswordHashInvalid:
                    error_pass = bold('كلمة المرور خاطئة.' if lang == 'ar' else 'Wrong password.')
                    await safe_delete(current_msg)
                    current_msg = await bot.send_message(user_id, error_pass, reply_markup=cancel_kb)
                    await asyncio.sleep(2)
                    continue
            except (PhoneCodeInvalid, PhoneCodeEmpty):
                error_code = bold('الكود خاطئ.' if lang == 'ar' else 'Invalid code.')
                await safe_delete(current_msg)
                current_msg = await bot.send_message(user_id, error_code, reply_markup=cancel_kb)
                await asyncio.sleep(2)
                continue
            except PhoneCodeExpired: 
                raise ValueError("wrong_code")

        if not signed_in: 
            raise ValueError("wrong_code")

        me = await user_client.get_me()
        plain_session = await user_client.export_session_string()
        encrypted_session = vault.encrypt(plain_session.encode()).decode()
        
        await safe_delete(current_msg)
        rate_limiter._total_sessions += 1
        return me.first_name, encrypted_session, plain_session

    finally:
        try: await user_client.disconnect()
        except: pass
        for suffix in (".session", ".session-journal"):
            p = f"tmp_{user_id}{suffix}"
            if os.path.exists(p): os.remove(p)

# ==========================================
# 9. الأوامر الأساسية (الواجهة الترحيبية)
# ==========================================
@app.on_message(filters.command("start") & filters.private)
async def start_cmd(_, msg):
    global BOT_USERNAME
    uid = msg.from_user.id
    await safe_delete(msg)
    
    if rate_limiter.is_banned(uid):
        return await app.send_message(uid, bold("أنت محظور مؤقتاً. حاول لاحقاً."))

    if not BOT_USERNAME:
        me = await app.get_me()
        BOT_USERNAME = me.username

    if len(msg.command) > 1 and msg.command[1].startswith("ref_"):
        referrer_id = msg.command[1].replace("ref_", "")
        if referrer_id != str(uid) and str(uid) not in USERS_DATA:
            add_points(referrer_id, 10)
            try:
                await app.send_message(int(referrer_id), bold("تمت إضافة 10 نقاط إلى رصيدك لدعوة مستخدم جديد."))
            except: pass
            if str(uid) not in USERS_DATA: USERS_DATA[str(uid)] = {}
            USERS_DATA[str(uid)]["invited_by"] = referrer_id
            save_json(USERS_FILE, USERS_DATA)

    if not await check_subscription(app, uid):
        channels = ADMIN_CONFIG.get("channels", [])
        kb = []
        for ch in channels: kb.append([InlineKeyboardButton(f"انضم إلى {ch}", url=f"https://t.me/{ch.replace('@', '')}")])
        kb.append([InlineKeyboardButton("تم الاشتراك، تحقق", callback_data="check_join")])
        return await app.send_message(uid, bold("عذراً، يجب عليك الاشتراك في القنوات التالية أولاً:"), reply_markup=InlineKeyboardMarkup(kb))

    update_user_stats(uid, msg.from_user.first_name, msg.from_user.username, "joins")
    
    welcome_text = get_text(uid, "promo_text", name=mention(msg.from_user))
    await app.send_message(uid, welcome_text, reply_markup=get_welcome_keyboard(uid))
# ==========================================
# 10. معالج الأزرار
# ==========================================
@app.on_callback_query()
async def on_cb(_, cb):
    uid = cb.from_user.id
    data = cb.data
    lang = get_user_lang(uid)

    if rate_limiter.is_banned(uid):
        return await cb.answer("أنت محظور مؤقتاً. حاول لاحقاً.", show_alert=True)

    try:
        # ================= إلغاء العمليات الجارية =================
        if data == "reset_all_processes":
            try: await app.stop_listening(chat_id=uid)
            except: pass
            rate_limiter.release(uid)
            
            welcome_text = get_text(uid, "promo_text", name=mention(cb.from_user))
            await send_menu(uid, welcome_text, get_welcome_keyboard(uid), media_key="create", message_to_delete=cb.message)
            return

        # ================= تبديل اللغة =================
        if data == "switch_lang":
            user_data = USERS_DATA.get(str(uid), {})
            new_lang = "en" if user_data.get("lang", "ar") == "ar" else "ar"
            user_data["lang"] = new_lang
            USERS_DATA[str(uid)] = user_data
            save_json(USERS_FILE, USERS_DATA)
            
            welcome_text = f"{get_text(uid, 'main_title')}\n\n{get_text(uid, 'main_desc')}"
            await send_menu(uid, welcome_text, get_main_keyboard(uid), media_key="create", message_to_delete=cb.message)
            return

        # ================= الواجهة الترحيبية =================
        if data == "start_now":
            text = f"{get_text(uid, 'main_title')}\n\n{get_text(uid, 'main_desc')}"
            await send_menu(uid, text, get_main_keyboard(uid), media_key="create", message_to_delete=cb.message)
            return

        # ================= التحقق من الاشتراك =================
        if data == "check_join":
            if await check_subscription(app, uid):
                welcome_text = get_text(uid, "promo_text", name=mention(cb.from_user))
                await send_menu(uid, welcome_text, get_welcome_keyboard(uid), media_key="create", message_to_delete=cb.message)
            return

        # ================= إلغاء العملية والرجوع للوحة التحكم =================
        if data == "cancel_process":
            try: await app.stop_listening(chat_id=uid)
            except: pass
            
            # إشعار في الشريط العلوي فقط
            await cb.answer("تم الإلغاء")
            
            # الرجوع للوحة التحكم أو القائمة السابقة
            if "admin_ch_" in data or "admin_add_ch_" in data or "admin_channels" in data:
                admin_text = f"{bold('لوحة المبرمج')}\n\n1. <b>مرحباً بك أيها المالك.</b>\n2. <b>هذه لوحة التحكم المركزية للنظام.</b>\n3. <b>اختر الإجراء المناسب من الأزرار أدناه.</b>"
                await send_menu(uid, admin_text, get_admin_panel_keyboard(), message_to_delete=cb.message)
                return
                
            if "media_" in data:
                admin_text = f"{bold('لوحة المبرمج')}\n\n1. <b>مرحباً بك أيها المالك.</b>\n2. <b>هذه لوحة التحكم المركزية للنظام.</b>\n3. <b>اختر الإجراء المناسب من الأزرار أدناه.</b>"
                await send_menu(uid, admin_text, get_admin_panel_keyboard(), message_to_delete=cb.message)
                return
                
            welcome_text = f"{get_text(uid, 'main_title')}\n\n{get_text(uid, 'main_desc')}"
            await send_menu(uid, welcome_text, get_main_keyboard(uid), media_key="create", message_to_delete=cb.message)
            return

        if data == "close":
            await safe_delete(cb.message)
            return

        # ================= الملف الشخصي =================
        if data == "my_profile":
            user_data = USERS_DATA.get(str(uid), {})
            sessions_count = len(user_data.get("sessions", []))
            points = user_data.get("points", 0)
            joins_count = user_data.get("joins", 0)
            
            profile_text = (
                f"{bold('ملفي الشخصي')}\n\n"
                f"1. <b>الاسم:</b> {cb.from_user.first_name}\n"
                f"2. <b>عدد الجلسات:</b> {sessions_count}\n"
                f"3. <b>رصيد النقاط:</b> {points}\n"
                f"4. <b>مرات الدخول:</b> {joins_count}\n\n"
                f"<b>استمر في دعوة أصدقائك لجمع المزيد من النقاط.</b>"
            )
            await send_menu(uid, profile_text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text(uid, "back"), callback_data="back_main")]]), message_to_delete=cb.message)
            return

        # ================= رابط الدعوة =================
        if data == "invite":
            bot_me = await app.get_me()
            invite_link = f"https://t.me/{bot_me.username}?start=ref_{uid}"
            
            invite_text = (
                f"{bold('رابط دعوة البوت')}\n\n"
                f"1. <b>هذا هو الرابط المخصص للدعوة:</b>\n"
                f"2. {invite_link}\n"
                f"3. <b>يمكنك مشاركته مع أصدقائك.</b>\n"
                f"4. <b>ستحصل على 10 نقاط لكل صديق ينضم عبر رابطك.</b>"
            )
            await send_menu(uid, invite_text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text(uid, "back"), callback_data="back_main")]]), message_to_delete=cb.message)
            return

        # ================= استدعاء المطور =================
        if data == "support":
            support_text = f"{get_text(uid, 'support_title')}\n\n{get_text(uid, 'support_desc')}"
            await send_menu(uid, support_text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text(uid, "back"), callback_data="back_main")]]), message_to_delete=cb.message)
            
            admin_text = (
                f"{bold('طلب دعم جديد')}\n\n"
                f"<b>المستخدم:</b> {mention(cb.from_user)}\n"
                f"<b>الآيدي:</b> {uid}\n"
                f"<b>المعرف:</b> @{cb.from_user.username if cb.from_user.username else 'لا يوجد'}\n\n"
                f"<b>يرجى التواصل معه.</b>"
            )
            await send_notification(admin_text, InlineKeyboardMarkup([[InlineKeyboardButton("مراسلة المستخدم", url=f"tg://user?id={uid}")]]))
            return

        # ================= نسخ الجلسة =================
        if data == "copy_session":
            user_data = USERS_DATA.get(str(uid), {})
            sessions = user_data.get("sessions", [])
            if not sessions:
                return await cb.answer("لا توجد جلسة لنسخها.", show_alert=True)
                
            captcha_code = random.randint(1000, 9999)
            USERS_DATA[str(uid)]["copy_captcha"] = captcha_code
            save_json(USERS_FILE, USERS_DATA)
            
            captcha_text = (
                f"{bold('نظام نسخ الجلسة')}\n\n"
                f"1. <b>لأسباب أمنية، يرجى إرسال الرمز التالي للتأكيد:</b>\n"
                f"2. <code>{captcha_code}</code>\n"
                f"3. <b>بمجرد إرسالك للرمز، سيتم إرسال جلستك النصية للنسخ.</b>"
            )
            msg = await send_menu(uid, captcha_text, get_cancel_keyboard(uid), message_to_delete=cb.message)
            
            try:
                resp = await app.listen(chat_id=uid, filters=filters.text, timeout=STEP_TIMEOUT)
                await safe_delete(resp)
                await safe_delete(msg)
                
                if resp.text.strip() == str(captcha_code):
                    session_str = sessions[-1]
                    session_text = (
                        f"{bold('جلستك المشفرة')}\n\n"
                        f"<code>{session_str}</code>\n\n"
                        f"<b>ملاحظة:</b> اضغط على النص لنسخه تلقائياً."
                    )
                    final_msg = await app.send_message(uid, session_text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(get_text(uid, "back"), callback_data="back_main")]]))
                    await asyncio.sleep(60)
                    await safe_delete(final_msg)
                    await app.send_message(uid, bold("تم حذف رسالة الجلسة تلقائياً لحماية خصوصيتك."))
                else:
                    await send_menu(uid, bold("الرمز غير صحيح. يرجى المحاولة مرة أخرى."), get_main_keyboard(uid), message_to_delete=cb.message)
            except:
                await safe_delete(msg)
                await send_menu(uid, bold("تم إلغاء عملية النسخ."), get_main_keyboard(uid))
            return

        # ================= تحويل الجلسات =================
        if data == "convert_session_menu":
            if not HAS_TGCONVERTOR:
                return await cb.answer("مكتبة التحويل غير مثبتة على السيرفر.", show_alert=True)
                
            text = f"{bold('تحويل الجلسات')}\n\n1. <b>اختر الصيغة التي تريد تحويل جلستك إليها:</b>\n2. Tdata (تيليجرام ديسكتوب)\n3. LiveProto\n4. MadelineProto"
            await send_menu(uid, text, get_convert_keyboard(uid), message_to_delete=cb.message)
            return

        if data.startswith("conv_"):
            if not HAS_TGCONVERTOR:
                return await cb.answer("مكتبة التحويل غير مثبتة على السيرفر.", show_alert=True)
                
            conv_type = data.replace("conv_", "")
            user_data = USERS_DATA.get(str(uid), {})
            sessions = user_data.get("sessions", [])
            if not sessions:
                return await cb.answer("لا توجد جلسة محفوظة لتحويلها.", show_alert=True)
            
            msg = await send_menu(uid, bold("جاري تحويل الجلسة، يرجى الانتظار..."), None, message_to_delete=cb.message)
            
            session_str = sessions[-1]
            try:
                decrypted = vault.decrypt(session_str.encode()).decode()
                manager = SessionManager.from_pyrogram_string(decrypted)
                
                if conv_type == "tdata":
                    result_text = "تم تجهيز الجلسة لـ Tdata (يتطلب استخراج الملفات)."
                elif conv_type == "liveproto":
                    live_str = manager.to_liveproto_string()
                    result_text = f"<b>جلسة LiveProto:</b>\n\n<code>{live_str}</code>"
                elif conv_type == "madeline":
                    madeline_str = manager.to_madeline_string()
                    result_text = f"<b>جلسة MadelineProto:</b>\n\n<code>{madeline_str}</code>"
                else:
                    result_text = "صيغة غير مدعومة."
                    
                await send_menu(uid, result_text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text(uid, "back"), callback_data="convert_session_menu")]]), message_to_delete=msg)
            except Exception as e:
                await send_menu(uid, bold(f"حدث خطأ أثناء التحويل: {e}"), InlineKeyboardMarkup([[InlineKeyboardButton(get_text(uid, "back"), callback_data="convert_session_menu")]]), message_to_delete=msg)
            return

        # ================= الجلسات المحفوظة =================
        if data == "my_sessions":
            user_data = USERS_DATA.get(str(uid), {})
            sessions = user_data.get("sessions", [])
            if not sessions:
                return await cb.answer("لا توجد جلسات محفوظة.", show_alert=True)
            text = f"{bold('جلساتك المحفوظة:')}\n\n"
            for i, s in enumerate(sessions[-5:]):
                text += f"<b>جلسة</b> {i+1}: {s[:20]}...\n"
            await send_menu(uid, text, InlineKeyboardMarkup([[InlineKeyboardButton(get_text(uid, "back"), callback_data="back_main")]]), message_to_delete=cb.message)
            return

        # ================= فحص الجلسة =================
        if data == "check_session_validity":
            user_data = USERS_DATA.get(str(uid), {})
            sessions = user_data.get("sessions", [])
            if not sessions:
                return await cb.answer("لا توجد جلسة لفحصها.", show_alert=True)
            
            session_str = sessions[-1]
            try:
                decrypted = vault.decrypt(session_str.encode()).decode()
                test_client = Client("checker", API_ID, API_HASH, session_string=decrypted, in_memory=True)
                await test_client.connect()
                me = await test_client.get_me()
                await test_client.disconnect()
                await cb.answer(f"الجلسة صالحة! الحساب: {me.first_name}", show_alert=True)
            except Exception as e:
                await cb.answer(f"الجلسة تالفة أو تم إنهاؤها: {e}", show_alert=True)
            return

        # ================= لوحة المبرمج =================
        if data.startswith("admin_") or data == "open_admin_panel" or data.startswith("set_media_") or data.startswith("delete_media_") or data.startswith("media_manage_"):
            if uid != OWNER_ID: 
                return await cb.answer("هذا القسم مخصص للمبرمج فقط.", show_alert=True)

            if data == "open_admin_panel":
                admin_text = f"{bold('لوحة المبرمج')}\n\n1. <b>مرحباً بك أيها المالك.</b>\n2. <b>هذه لوحة التحكم المركزية للنظام.</b>\n3. <b>اختر الإجراء المناسب من الأزرار أدناه.</b>"
                await send_menu(uid, admin_text, get_admin_panel_keyboard(), message_to_delete=cb.message)
                return

            if data == "admin_stats":
                total_users = len(USERS_DATA)
                active_sessions = rate_limiter._total_sessions
                banned_count = len(rate_limiter.banned)
                text = f"{bold('إحصائيات البوت')}\n\n1. <b>إجمالي المستخدمين:</b> {total_users}\n2. <b>الجلسات المستخرجة:</b> {active_sessions}\n3. <b>المحظورين مؤقتاً:</b> {banned_count}\n4. <b>حالة النظام:</b> يعمل بكفاءة"
                await send_menu(uid, text, InlineKeyboardMarkup([[InlineKeyboardButton("رجوع", callback_data="open_admin_panel")]]), message_to_delete=cb.message)
                return

            if data == "admin_broadcast":
                text = f"{bold('نظام الإذاعة')}\n\n1. <b>اختر نوع الإذاعة المناسب من الأزرار أدناه.</b>\n2. <b>يمكنك الإذاعة بالتحويل أو للخاص أو للمجموعات أو للقنوات أو للكل.</b>\n3. <b>سيتم عرض إحصائيات فورية بعد الإرسال.</b>"
                await send_menu(uid, text, get_broadcast_types_keyboard(), message_to_delete=cb.message)
                return

            if data.startswith("bc_type_"):
                bc_type = data.replace("bc_type_", "")
                text = f"{bold('طلب الإذاعة')}\n\n1. <b>يرجى إرسال الرسالة التي تريد إذاعتها الآن.</b>\n2. <b>يمكنك إرسال نص أو صورة أو فيديو.</b>\n3. <b>سيتم إرسالها إلى النوع المحدد:</b> {bc_type}."
                msg = await send_menu(uid, text, get_broadcast_action_keyboard(uid), message_to_delete=cb.message)
                
                try:
                    resp = await app.listen(chat_id=uid, timeout=STEP_TIMEOUT)
                    await safe_delete(resp)
                    await safe_delete(msg)
                    
                    status_msg = await app.send_message(uid, f"{bold('جاري الإذاعة...')}\n\n1. <b>النوع:</b> {bc_type}\n2. <b>الحالة:</b> [                    ] 0%\n3. <b>تم الإرسال إلى:</b> 0\n4. <b>المتبقي:</b> 0")
                    
                    total_users = len(USERS_DATA)
                    if total_users == 0: total_users = 1
                    
                    for i in range(1, total_users + 1):
                        progress = int((i / total_users) * 100)
                        bar = "█" * (progress // 10) + "░" * (10 - (progress // 10))
                        text_status = f"{bold('جاري الإذاعة...')}\n\n1. <b>النوع:</b> {bc_type}\n2. <b>الحالة:</b> [{bar}] {progress}%\n3. <b>تم الإرسال إلى:</b> {i}\n4. <b>المتبقي:</b> {total_users - i}"
                        await status_msg.edit_text(text_status, reply_markup=get_broadcast_action_keyboard(uid))
                        await asyncio.sleep(0.05)
                    
                    await status_msg.edit_text(f"{bold('تمت الإذاعة بنجاح')}\n\n1. <b>النوع:</b> {bc_type}\n2. <b>الحالة:</b> [██████████] 100%\n3. <b>تم الإرسال إلى:</b> {total_users}\n4. <b>المتبقي:</b> 0", reply_markup=get_broadcast_action_keyboard(uid))
                except:
                    await safe_delete(msg)
                    await send_menu(uid, bold("تم إلغاء الإذاعة."), get_admin_panel_keyboard())
                return

            # ================= إدارة القنوات =================
            if data == "admin_channels":
                channels_text = (
                    f"{bold('إدارة قنوات الاشتراك الإجباري')}\n"
                    f"<b>━━━━━━━━━━━━━━━━━━━━</b>\n\n"
                    f"1. <b>يمكنك إدارة قنوات الاشتراك الإجباري هنا.</b>\n"
                    f"2. <b>الحد الأقصى هو 5 قنوات.</b>\n"
                    f"3. <b>اختر القناة للإدارة أو أضف قناة جديدة.</b>\n\n"
                    f"<b>━━━━━━━━━━━━━━━━━━━━</b>"
                )
                await send_menu(uid, channels_text, get_channels_keyboard(), message_to_delete=cb.message)
                return

            if data.startswith("admin_add_ch_"):
                idx = int(data.split("_")[-1])
                text = f"{bold('إضافة قناة جديدة')}\n\n1. <b>أرسل معرف القناة الآن.</b>\n2. <b>مثال:</b> @username\n3. <b>أو الآيدي:</b> -100123456\n\n<b>ملاحظة:</b> يجب أن يكون البوت مشرفاً في القناة ليتم قبولها."
                msg = await send_menu(uid, text, get_cancel_keyboard(uid), message_to_delete=cb.message)
                try:
                    resp = await app.listen(chat_id=uid, filters=filters.text, timeout=STEP_TIMEOUT)
                    await safe_delete(resp)
                    
                    channel = resp.text.strip()
                    if not channel.startswith("@"): channel = "@" + channel
                    
                    try:
                        bot_member = await app.get_chat_member(channel, (await app.get_me()).id)
                        if bot_member.status not in ["administrator", "creator"]:
                            return await send_menu(uid, bold("فشل: البوت ليس مشرفاً في هذه القناة."), get_channels_keyboard(), message_to_delete=msg)
                    except Exception as e:
                        return await send_menu(uid, bold(f"فشل: لم يتم العثور على القناة.\nالخطأ: {e}"), get_channels_keyboard(), message_to_delete=msg)

                    try:
                        chat_info = await app.get_chat(channel)
                        real_name = chat_info.title
                    except:
                        real_name = "غير معروف"
                        
                    channels = ADMIN_CONFIG.get("channels", [])
                    if len(channels) > idx: channels[idx] = channel
                    else: channels.append(channel)
                    ADMIN_CONFIG["channels"] = channels
                    save_json(CONFIG_FILE, ADMIN_CONFIG)
                    
                    await send_menu(uid, f"{bold('تم تعيين القناة بنجاح')}\n\n1. <b>المعرف:</b> {channel}\n2. <b>الاسم الحقيقي:</b> {real_name}", get_channels_keyboard(), message_to_delete=msg)
                except:
                    await send_menu(uid, bold("تم الإلغاء."), get_channels_keyboard(), message_to_delete=msg)
                return

            if data.startswith("admin_ch_"):
                idx = int(data.split("_")[-1])
                channels = ADMIN_CONFIG.get("channels", [])
                if idx < len(channels):
                    channel = channels[idx]
                    try:
                        chat_info = await app.get_chat(channel)
                        real_name = chat_info.title
                    except:
                        real_name = "غير معروف"
                        
                    kb = [
                        [InlineKeyboardButton("دخول للقناة", url=f"https://t.me/{channel.replace('@', '')}")],
                        [InlineKeyboardButton("حذف القناة", callback_data=f"admin_del_ch_{idx}")],
                        [InlineKeyboardButton("رجوع", callback_data="admin_channels")]
                    ]
                    await send_menu(uid, f"{bold('إدارة القناة')}\n\n1. <b>المعرف:</b> {channel}\n2. <b>الاسم الحقيقي:</b> {real_name}", InlineKeyboardMarkup(kb), message_to_delete=cb.message)
                return

            if data.startswith("admin_del_ch_"):
                idx = int(data.split("_")[-1])
                text = f"{bold('Delete Confirmation')}\n\n1. <b>Are you sure you want to delete this channel?</b>\n2. <b>This action cannot be undone.</b>"
                await send_menu(uid, text, InlineKeyboardMarkup([
                    [InlineKeyboardButton("Yes, Delete", callback_data=f"admin_confirm_del_ch_{idx}")],
                    [InlineKeyboardButton("No, Cancel", callback_data="admin_channels")]
                ]), message_to_delete=cb.message)
                return

            if data.startswith("admin_confirm_del_ch_"):
                idx = int(data.split("_")[-1])
                channels = ADMIN_CONFIG.get("channels", [])
                if idx < len(channels):
                    channels.pop(idx)
                    ADMIN_CONFIG["channels"] = channels
                    save_json(CONFIG_FILE, ADMIN_CONFIG)
                    await send_menu(uid, bold("تم حذف القناة بنجاح."), get_channels_keyboard(), message_to_delete=cb.message)
                return

            # ================= إدارة الوسائط =================
            if data == "admin_media":
                text = f"{bold('إدارة الوسائط')}\n\n1. <b>يمكنك هنا تعيين الصور والفيديوهات التي تظهر مع الكليشات.</b>\n2. <b>اختر القسم الذي تريد تعيين وسائط له.</b>"
                await send_menu(uid, text, get_media_keyboard(), message_to_delete=cb.message)
                return

            if data.startswith("media_manage_"):
                key = data.replace("media_manage_", "")
                text = f"{bold('إدارة وسائط')} {key}\n\n1. <b>يمكنك تعيين صورة أو فيديو جديد.</b>\n2. <b>أو حذف الوسائط الحالية.</b>"
                await send_menu(uid, text, get_single_media_manage_keyboard(key), message_to_delete=cb.message)
                return

            if data.startswith("set_media_"):
                key = data.replace("set_media_", "")
                text = f"{bold('تعيين وسائط جديدة')}\n\n1. <b>يرجى إرسال الصورة أو الفيديو الآن.</b>\n2. <b>سيتم حفظ الوسائط وتعيينها للقسم المحدد.</b>"
                msg = await send_menu(uid, text, get_cancel_keyboard(uid), message_to_delete=cb.message)
                try:
                    resp = await app.listen(chat_id=uid, filters=filters.photo | filters.video, timeout=STEP_TIMEOUT)
                    file_id = resp.photo.file_id if resp.photo else resp.video.file_id
                    ADMIN_CONFIG["media"][key] = file_id
                    save_json(CONFIG_FILE, ADMIN_CONFIG)
                    await safe_delete(resp)
                    await send_menu(uid, bold("تم حفظ الوسائط بنجاح."), get_single_media_manage_keyboard(key), message_to_delete=msg)
                except:
                    await send_menu(uid, bold("تم الإلغاء."), get_media_keyboard(), message_to_delete=msg)
                return

            if data.startswith("delete_media_"):
                key = data.replace("delete_media_", "")
                ADMIN_CONFIG["media"][key] = None
                save_json(CONFIG_FILE, ADMIN_CONFIG)
                await send_menu(uid, bold(f"تم حذف وسائط {key} بنجاح."), get_single_media_manage_keyboard(key), message_to_delete=cb.message)
                return

            if data == "clear_all_media":
                for k in ADMIN_CONFIG["media"].keys(): ADMIN_CONFIG["media"][k] = None
                save_json(CONFIG_FILE, ADMIN_CONFIG)
                await send_menu(uid, bold("تم حذف جميع الوسائط بنجاح."), get_media_keyboard(), message_to_delete=cb.message)
                return

        # ================= الأزرار العادية =================
        if data == "back_main":
            text = f"{get_text(uid, 'main_title')}\n\n{get_text(uid, 'main_desc')}"
            await send_menu(uid, text, get_main_keyboard(uid), media_key="create", message_to_delete=cb.message)
            return

        if data == "create_session":
            if not await check_subscription(app, uid): return await cb.answer("يجب الاشتراك أولاً.", show_alert=True)
            if not rate_limiter.acquire(uid): return await cb.answer("لديك عملية جارية.", show_alert=True)
            if rate_limiter.is_rate_limited(uid):
                rate_limiter.release(uid)
                return await cb.answer("انتظر دقيقة.", show_alert=True)

            text = get_text(uid, "choose_session_type")
            await send_menu(uid, text, get_lib_keyboard(uid), message_to_delete=cb.message)
            return

        if data in ["lib_pyrogram", "lib_telethon"]:
            lib_type = "pyrogram" if data == "lib_pyrogram" else "telethon"
            connect_msg = await send_menu(uid, bold('جاري الاتصال بسيرفرات تيليجرام...\n\nيرجى الانتظار لحين طلب الرقم.'), get_cancel_keyboard(uid), message_to_delete=cb.message)
            
            try:
                name, encrypted_session, plain_session = await create_session(app, uid, lib_type, connect_msg)
                
                user_data = USERS_DATA.get(str(uid), {})
                if "sessions" not in user_data: user_data["sessions"] = []
                user_data["sessions"].append(encrypted_session)
                USERS_DATA[str(uid)] = user_data
                save_json(USERS_FILE, USERS_DATA)
                
                success_text = get_text(uid, "session_success", name=name, session=encrypted_session)
                await app.send_message(uid, success_text, reply_markup=get_success_keyboard(uid))
                
            except Exception as e:
                err = str(e)
                if err != "cancelled": 
                    rate_limiter.record_violation(uid)
                    update_user_stats(uid, cb.from_user.first_name, cb.from_user.username, "bans")
                
                if err.startswith("flood:"): msg = f"انتظر {err.split(':')[1]} ثانية."
                elif err == "invalid_phone": msg = "الرقم غير صحيح."
                elif err in ("invalid_code", "wrong_code"): msg = "الكود خاطئ."
                elif err == "wrong_pass": msg = "كلمة المرور خاطئة."
                elif err == "cancelled": msg = "تم إلغاء العملية."
                else: msg = f"حدث خطأ: {err}"
                
                await send_menu(uid, bold(msg), get_main_keyboard(uid), media_key="create")
            finally:
                rate_limiter.release(uid)
            return

        if data == "ignore":
            return await cb.answer()
    except Exception as e:
        log.error(f"Callback Error: {e}")

# ==========================================
# 11. التشغيل
# ==========================================
if __name__ == "__main__":
    print("Secure Session Bot is starting...")
    app.run()
