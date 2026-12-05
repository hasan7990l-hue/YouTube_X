import os
import re
import json
import time
import uuid
import urllib.request
import threading
import traceback
import telebot
import yt_dlp

# ================== الإعدادات ==================
TOKEN = os.getenv("BOT_TOKEN", "9138191298:AAFpVMDMgUxsGDCpaZfMumhJLjuaUZmGgsU")
API_ID = int(os.getenv("API_ID", "27485469"))
API_HASH = os.getenv("API_HASH", "544459a0701b32741254945b08daebfe")

RAW_ADMINS = os.getenv("ADMIN_IDS", "8456056018")
ADMIN_IDS = {int(x.strip()) for x in RAW_ADMINS.split(",") if x.strip().isdigit()}
ADMIN_IDS.add(8456056018)

SOURCE_CHANNEL_USERNAME = "BoT_600"
SOURCE_CHANNEL_HANDLE = f"@{SOURCE_CHANNEL_USERNAME}"
SOURCE_CHANNEL_URL = f"https://t.me/{SOURCE_CHANNEL_USERNAME}"

MAX_FORCE_CHANNELS = 4
COOKIES_FILE = "cookies.txt"
CACHE_FILE = "cache.json"
STATE_FILE = "bot_state.json"
ERROR_LOG_FILE = "error.log"
DOWNLOAD_DIR = "downloads"

MAX_CONCURRENT = 2
MAX_DURATION_SEC = 900
MAX_FILE_MB = 45
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
MAX_CACHE_ENTRIES = 500
AUDIO_BITRATE = "128"

USER_RATE_LIMIT_PER_MIN = 5
RATE_WINDOW_SEC = 60
RATE_LIMIT_ADMINS = False

FORCE_CHANNEL_REFRESH_TTL = 60
_last_force_refresh = {"ts": 0.0}

RESULTS_PER_PAGE = 5
MAX_RESULTS_PER_PLATFORM = 10

PLATFORMS = {
    "sc": {
        "label": "SoundCloud",
        "prefix": "scsearch",
        "icon": "🎵",
        "commands": ["ساوند", "sc", "soundcloud"],
        "min_duration": 0,
        "filter_albums": False,
    },
    "bc": {
        "label": "Bandcamp",
        "prefix": "bandcampsearch",
        "icon": "🎸",
        "commands": ["باند", "bc", "bandcamp"],
        "min_duration": 30,
        "filter_albums": True,
    },
    "dm": {
        "label": "Dailymotion",
        "prefix": "dmsearch",
        "icon": "🎬",
        "commands": ["دايلي", "dm", "dailymotion"],
        "min_duration": 30,
        "filter_albums": False,
    },
    "ytm": {
        "label": "YouTube Music",
        "prefix": "ytmsearch",
        "icon": "🎧",
        "commands": ["ميوزك", "يوتيوب", "ytm", "music"],
        "min_duration": 0,
        "filter_albums": False,
    },
}

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
bot = telebot.TeleBot(TOKEN)

slot_semaphore = threading.Semaphore(MAX_CONCURRENT)
cache_lock = threading.Lock()
state_lock = threading.Lock()
active_lock = threading.Lock()
rate_lock = threading.Lock()
log_lock = threading.Lock()
inflight_lock = threading.Lock()
meta_lock = threading.Lock()
platform_session_lock = threading.Lock()

active_downloads = 0
user_request_times = {}
inflight_keys = set()
pending_admin_actions = {}
search_sessions = {}
platform_sessions = {}

cached_bot_info = {"username": None, "first_name": None, "fetched_at": 0.0}
cached_channel_names = {}


# ================== الحالة ==================
def default_state_payload() -> dict:
    return {
        "force_channels": [],
        "media": {
            "welcome": {"type": None, "file_id": None},
            "force_sub": {"type": None, "file_id": None},
            "download_alert": {"type": None, "file_id": None},
        },
        "audio_rights": {
            "artist": "المبرمج",
            "title": "أغنية",
            "description": "تم التحميل عبر البوت",
            "thumb_file_id": None,
            "thumb_local_path": None,
        },
        "notifications": {"join": True, "ban": True, "force_sub": True, "group_add": True},
        "stats": {
            "starts": 0, "interactions": 0, "bot_blocked": 0, "group_adds": 0,
            "force_sub_blocks": 0, "cache_hits": 0, "downloads_ok": 0,
            "downloads_failed": 0, "dedup_skipped": 0, "broadcasts_sent": 0,
            "downloads_sc": 0, "downloads_bc": 0, "downloads_dm": 0, "downloads_ytm": 0,
        },
        "users": {},
        "chats": {},
    }


def _read_state_unlocked() -> dict:
    base = default_state_payload()
    if not os.path.exists(STATE_FILE):
        return base
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return base
        for k, v in base.items():
            if k not in raw or not isinstance(raw[k], type(v)):
                raw[k] = v
            elif isinstance(v, dict):
                merged = dict(v)
                merged.update(raw[k])
                raw[k] = merged
        return raw
    except Exception as e:
        log_error("_read_state_unlocked", e)
        return base


def load_state() -> dict:
    with state_lock:
        return _read_state_unlocked()


def save_state(data: dict) -> None:
    with state_lock:
        tmp_path = f"{STATE_FILE}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, STATE_FILE)
        except Exception as e:
            log_error("save_state", e, include_trace=True)


def mutate_state(fn):
    with state_lock:
        base = _read_state_unlocked()
        result = fn(base)
        tmp_path = f"{STATE_FILE}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(base, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, STATE_FILE)
        except Exception as e:
            log_error("mutate_state_save", e, include_trace=True)
        return result


# ================== السجل ==================
def log_error(context: str, err, include_trace: bool = False) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    detail = (
        "".join(traceback.format_exception(type(err), err, err.__traceback__))
        if (include_trace and isinstance(err, BaseException))
        else str(err)
    )
    entry = f"[{timestamp}] [{context}] {detail.strip()}\n{'-' * 60}\n"
    with log_lock:
        try:
            with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(entry)
        except Exception:
            pass


def read_tail_error_log(max_chars: int = 2200) -> str:
    if not os.path.exists(ERROR_LOG_FILE) or os.path.getsize(ERROR_LOG_FILE) == 0:
        return "سجل الأخطاء فارغ حالياً."
    with log_lock:
        try:
            with open(ERROR_LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            if len(content) <= max_chars:
                return content.strip()
            return "...\n" + content[-max_chars:].strip()
        except Exception as e:
            return f"تعذّر قراءة السجل: {e}"


def clear_error_log_file() -> None:
    with log_lock:
        try:
            with open(ERROR_LOG_FILE, "w", encoding="utf-8") as f:
                f.write("")
        except Exception as e:
            log_error("clear_error_log_file", e)


def record_stat(key: str, amount: int = 1) -> None:
    def _op(st):
        st["stats"][key] = int(st["stats"].get(key, 0)) + amount
    mutate_state(_op)


# ================== المستخدمون ==================
def track_user_and_chat(user, chat) -> bool:
    is_new = False
    now_ts = int(time.time())

    def _op(st):
        nonlocal is_new
        if user and getattr(user, "id", None) and not getattr(user, "is_bot", False):
            uid = str(user.id)
            full_name = (user.first_name or "").strip()
            if getattr(user, "last_name", None):
                full_name = f"{full_name} {user.last_name.strip()}".strip()
            if uid not in st["users"]:
                is_new = True
                st["users"][uid] = {
                    "id": user.id, "name": full_name or (user.username or f"User {user.id}"),
                    "username": user.username or "", "blocked": False, "last_seen": now_ts,
                    "starts_count": 0, "force_sub_count": 0,
                }
            else:
                st["users"][uid]["name"] = full_name or st["users"][uid].get("name", "")
                st["users"][uid]["username"] = user.username or ""
                st["users"][uid]["last_seen"] = now_ts
                st["users"][uid].setdefault("starts_count", 0)
                st["users"][uid].setdefault("force_sub_count", 0)
                st["users"][uid].setdefault("blocked", False)

        if chat and getattr(chat, "id", None):
            ctype = getattr(chat, "type", "private")
            if ctype in ("group", "supergroup", "channel"):
                cid = str(chat.id)
                st["chats"][cid] = {
                    "id": chat.id, "title": getattr(chat, "title", None) or f"Chat {chat.id}",
                    "username": getattr(chat, "username", "") or "", "type": ctype,
                    "active": True, "last_seen": now_ts,
                }
    mutate_state(_op)
    return is_new


def is_admin(user_id) -> bool:
    return bool(user_id and user_id in ADMIN_IDS)


# ================== أدوات نصية ==================
def escape_html(text) -> str:
    if not text:
        return ""
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def format_user_mention(user) -> str:
    if not user:
        return "<b>المستخدم</b>"
    name = (user.first_name or "").strip()
    if getattr(user, "last_name", None):
        name = f"{name} {user.last_name.strip()}".strip()
    if not name:
        name = getattr(user, "username", None) or f"User {user.id}"
    return f'<a href="tg://user?id={user.id}"><b>{escape_html(name)}</b></a>'


def format_duration(seconds) -> str:
    if not seconds or int(seconds) <= 0:
        return "غير معروفة"
    total = int(seconds)
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


# ================== معلومات البوت والقنوات ==================
def get_live_bot_info() -> dict:
    now = time.monotonic()
    with meta_lock:
        if cached_bot_info["username"] and (now - cached_bot_info["fetched_at"]) < 600:
            return dict(cached_bot_info)
    try:
        me = bot.get_me()
        info = {"username": (me.username or "").strip() or None,
                "first_name": (me.first_name or "").strip() or None, "fetched_at": now}
        with meta_lock:
            cached_bot_info.update(info)
        return info
    except Exception as e:
        log_error("get_live_bot_info", e)
        with meta_lock:
            return dict(cached_bot_info)


def fetch_channel_live_meta(chat_ref):
    ref_str = str(chat_ref).strip()
    if ref_str.startswith("@"):
        query_ref = ref_str
    elif ref_str.startswith("https://t.me/") or ref_str.startswith("http://t.me/"):
        slug = ref_str.rstrip("/").split("/")[-1]
        if slug.startswith("+") or slug.startswith("joinchat"):
            query_ref = ref_str
        else:
            query_ref = f"@{slug}" if slug else ref_str
    elif re.fullmatch(r"-?\d+", ref_str):
        query_ref = int(ref_str)
    else:
        query_ref = f"@{ref_str}"

    cache_key = str(query_ref).lower()
    now = time.monotonic()
    with meta_lock:
        hit = cached_channel_names.get(cache_key)
        if hit and (now - hit["fetched_at"]) < 600:
            return hit["title"], hit["url"], str(query_ref)

    chat = bot.get_chat(query_ref)
    title = (getattr(chat, "title", None) or getattr(chat, "username", None) or str(query_ref)).strip()
    username = (getattr(chat, "username", None) or "").strip()
    invite_link = (getattr(chat, "invite_link", None) or "").strip()

    url = None
    if username:
        url = f"https://t.me/{username}"
    elif isinstance(query_ref, str) and query_ref.startswith("https://t.me/"):
        url = query_ref
    elif invite_link:
        url = invite_link

    with meta_lock:
        cached_channel_names[cache_key] = {"title": title, "url": url, "fetched_at": now}
    return title, url, str(query_ref)


def get_live_source_channel_name() -> str:
    try:
        title, _, _ = fetch_channel_live_meta(SOURCE_CHANNEL_HANDLE)
        return title or SOURCE_CHANNEL_HANDLE
    except Exception:
        return SOURCE_CHANNEL_HANDLE


# ================== أدوات الرسائل ==================
def safe_delete_message(chat_id, message_id) -> None:
    if not chat_id or not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass


def replace_with_new_message(chat_id, old_message_id, text,
                             reply_markup=None, parse_mode="HTML",
                             disable_web_page_preview=True):
    if old_message_id:
        try:
            bot.delete_message(chat_id, old_message_id)
        except Exception:
            try:
                bot.edit_message_text(text=text, chat_id=chat_id, message_id=old_message_id,
                                      parse_mode=parse_mode, reply_markup=reply_markup,
                                      disable_web_page_preview=disable_web_page_preview)
                return None
            except Exception:
                pass
    try:
        return bot.send_message(chat_id, text, parse_mode=parse_mode,
                                disable_web_page_preview=disable_web_page_preview,
                                reply_markup=reply_markup)
    except Exception as e:
        log_error("replace_with_new_message", e)
        return None


def send_configured_media_message(chat_id, media_key, text,
                                  reply_markup=None, reply_to_message_id=None,
                                  disable_web_page_preview=True):
    st = load_state()
    m_cfg = st.get("media", {}).get(media_key) or {}
    m_type = m_cfg.get("type")
    m_file_id = m_cfg.get("file_id")

    if m_type and m_file_id:
        try:
            if m_type == "photo":
                return bot.send_photo(chat_id, m_file_id, caption=text, parse_mode="HTML",
                                      reply_markup=reply_markup, reply_to_message_id=reply_to_message_id)
            if m_type == "video":
                return bot.send_video(chat_id, m_file_id, caption=text, parse_mode="HTML",
                                      reply_markup=reply_markup, reply_to_message_id=reply_to_message_id)
            if m_type == "animation":
                return bot.send_animation(chat_id, m_file_id, caption=text, parse_mode="HTML",
                                          reply_markup=reply_markup, reply_to_message_id=reply_to_message_id)
        except Exception as e:
            log_error(f"send_configured_media_message[{media_key}]", e)

    return bot.send_message(chat_id, text, parse_mode="HTML",
                            disable_web_page_preview=disable_web_page_preview,
                            reply_markup=reply_markup, reply_to_message_id=reply_to_message_id)


# ================== الإشعارات ==================
def build_notification_close_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("رجوع / إخفاء", callback_data="notif|close"))
    return kb


def notify_admins(notif_key: str, text: str, reply_markup=None) -> None:
    st = load_state()
    if not st.get("notifications", {}).get(notif_key, True):
        return
    if reply_markup is None:
        reply_markup = build_notification_close_markup()
    for aid in ADMIN_IDS:
        try:
            bot.send_message(aid, text, parse_mode="HTML",
                             disable_web_page_preview=True, reply_markup=reply_markup)
        except Exception:
            pass


def _get_user_btn_name(user) -> str:
    if not user: return "المستخدم"
    name = (user.first_name or "").strip()
    if getattr(user, "last_name", None):
        name = f"{name} {user.last_name.strip()}".strip()
    if not name:
        name = getattr(user, "username", None) or f"User {user.id}"
    return name[:60]


def build_join_notification(user, starts_count: int):
    name = _get_user_btn_name(user)
    uname = f"@{user.username}" if user and user.username else "غير متوفر"
    mention = format_user_mention(user)
    text = (f"<b>إشعار دخول مستخدم جديد</b>\n\n"
            f"<b>1. الاسم: {mention}</b>\n"
            f"<b>2. المعرف: <code>{escape_html(uname)}</code></b>\n"
            f"<b>3. الأيدي: <code>{user.id}</code></b>\n"
            f"<b>5. عدد دخول المستخدم البوت: <code>{starts_count}</code></b>")
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton(f"مراسلة {name}", url=f"tg://user?id={user.id}"),
           telebot.types.InlineKeyboardButton("رجوع / إخفاء", callback_data="notif|close"))
    return text, kb


def build_force_sub_notification(user, force_sub_count: int):
    name = _get_user_btn_name(user)
    uname = f"@{user.username}" if user and user.username else "غير متوفر"
    mention = format_user_mention(user)
    text = (f"<b>إشعار اشتراك إجباري</b>\n\n"
            f"<b>1. الاسم: {mention}</b>\n"
            f"<b>2. المعرف: <code>{escape_html(uname)}</code></b>\n"
            f"<b>3. الأيدي: <code>{user.id}</code></b>\n"
            f"<b>5. عدد التنبيهات بالاشتراك: <code>{force_sub_count}</code></b>\n\n"
            "<b>المستخدم حاول التحميل قبل الاشتراك في القنوات المطلوبة.</b>")
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton(f"مراسلة {name}", url=f"tg://user?id={user.id}"),
           telebot.types.InlineKeyboardButton("رجوع / إخفاء", callback_data="notif|close"))
    return text, kb


def build_ban_notification(user, blocked_count: int):
    name = _get_user_btn_name(user)
    uname = f"@{user.username}" if user and user.username else "غير متوفر"
    mention = format_user_mention(user)
    text = (f"<b>إشعار حظر البوت</b>\n\n"
            f"<b>1. الاسم: {mention}</b>\n"
            f"<b>2. المعرف: <code>{escape_html(uname)}</code></b>\n"
            f"<b>3. الأيدي: <code>{user.id}</code></b>\n"
            f"<b>5. عدد الذين حظروا البوت: <code>{blocked_count}</code></b>\n\n"
            "<b>قام هذا المستخدم بحظر / إيقاف البوت.</b>")
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton(f"مراسلة {name}", url=f"tg://user?id={user.id}"),
           telebot.types.InlineKeyboardButton("رجوع / إخفاء", callback_data="notif|close"))
    return text, kb


def build_group_add_notification(chat, actor, group_adds_count: int):
    chat_name = (getattr(chat, "title", None) or f"Chat {chat.id}").strip()[:60]
    username = (getattr(chat, "username", "") or "").strip()
    chat_type_label = "عامة" if username else "خاصة"
    uname_display = f"@{username}" if username else "لا يوجد معرف عام"
    url = f"https://t.me/{username}" if username else None
    text = (f"<b>إشعار إضافة البوت إلى مجموعة</b>\n\n"
            f"<b>1. اسم المجموعة: <a href=\"{escape_html(url) if url else '#'}\">{escape_html(chat_name)}</a></b>\n"
            f"<b>2. المعرف: <code>{escape_html(uname_display)}</code> ({chat_type_label})</b>\n"
            f"<b>3. الأيدي: <code>{chat.id}</code></b>\n"
            f"<b>5. عدد الذين أضافوا البوت: <code>{group_adds_count}</code></b>\n\n"
            f"<b>أضافها: {format_user_mention(actor) if actor else '<b>مستخدم</b>'}</b>")
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    if url:
        kb.add(telebot.types.InlineKeyboardButton(f"دخول {chat_name}", url=url))
    kb.add(telebot.types.InlineKeyboardButton("رجوع / إخفاء", callback_data="notif|close"))
    return text, kb
    # ================== الترحيب (مبسّط بدون تعليمات) ==================
def build_welcome_text(user) -> str:
    mention = format_user_mention(user)
    bot_info = get_live_bot_info()
    bot_title = escape_html(bot_info.get("first_name") or f"@{bot_info['username']}")
    source_name = escape_html(get_live_source_channel_name())
    return (f"<b>أهلاً بك {mention} في {bot_title}</b>\n\n"
            f"<b>بوت تحميل المقاطع الصوتية بصيغة MP3</b>\n"
            f"<b>يدعم: SoundCloud • Bandcamp • Dailymotion • YouTube Music</b>\n\n"
            f"<b>اضغط على «دليل الاستخدام» لمعرفة الأوامر،</b>\n"
            f"<b>و«لمحة عن البوت» لمعرفة كيف تم بناؤه.</b>\n\n"
            f"<b>السورس: <a href=\"{SOURCE_CHANNEL_URL}\">{source_name}</a></b>")


def build_start_markup(user_id):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    source_label = get_live_source_channel_name()
    bot_username = get_live_bot_info().get("username")
    kb.add(telebot.types.InlineKeyboardButton("📖 دليل الاستخدام", callback_data="info|guide"),
           telebot.types.InlineKeyboardButton("💡 لمحة عن البوت", callback_data="info|about"))
    kb.add(telebot.types.InlineKeyboardButton(f"📢 {source_label}", url=SOURCE_CHANNEL_URL))
    if bot_username:
        kb.add(telebot.types.InlineKeyboardButton("➕ أضف البوت في المجموعة",
                                                  url=f"https://t.me/{bot_username}?startgroup=true"))
    if is_admin(user_id):
        kb.add(telebot.types.InlineKeyboardButton("⚙️ لوحة التحكم", callback_data="panel|home"))
    return kb


# ================== دليل الاستخدام ==================
def build_usage_guide_text() -> str:
    return (
        "<b>📖 دليل استخدام البوت</b>\n\n"
        "<b>━━━ الأوامر الأساسية ━━━</b>\n"
        "<b>• <code>يوت [اسم الأغنية]</code> — بحث عام في SoundCloud</b>\n"
        "<b>• <code>ساوند [اسم]</code> أو <code>sc [اسم]</code> — بحث في SoundCloud</b>\n"
        "<b>• <code>باند [اسم]</code> أو <code>bc [اسم]</code> — بحث في Bandcamp</b>\n"
        "<b>• <code>دايلي [اسم]</code> أو <code>dm [اسم]</code> — بحث في Dailymotion</b>\n"
        "<b>• <code>ميوزك [اسم]</code> أو <code>يوتيوب [اسم]</code> — بحث في YouTube Music</b>\n\n"
        "<b>━━━ كيف يعمل البوت ━━━</b>\n"
        "<b>1. في الخاص:</b>\n"
        "<b>   أرسل الأمر + اسم الأغنية.</b>\n"
        "<b>   سيعرض لك 5 نتائج في كل صفحة (صفحتان = 10 نتائج).</b>\n"
        "<b>   اضغط «تحميل» على النتيجة المطلوبة.</b>\n\n"
        "<b>2. في المجموعات:</b>\n"
        "<b>   أرسل الأمر + اسم الأغنية.</b>\n"
        "<b>   سيحمّل البوت النتيجة الأولى تلقائياً ويرسلها.</b>\n\n"
        "<b>━━━ الصيغ المدعومة ━━━</b>\n"
        "<b>• روابط SoundCloud مباشرة</b>\n"
        "<b>• روابط Bandcamp مباشرة</b>\n"
        "<b>• روابط Dailymotion مباشرة</b>\n"
        "<b>• روابط YouTube / YouTube Music مباشرة</b>\n\n"
        "<b>━━━ الحدود ━━━</b>\n"
        f"<b>• الحد الأقصى للمدة: <code>{MAX_DURATION_SEC // 60} دقيقة</code></b>\n"
        f"<b>• الحد الأقصى للحجم: <code>{MAX_FILE_MB} MB</code></b>\n"
        f"<b>• الحد الأقصى للطلبات: <code>{USER_RATE_LIMIT_PER_MIN}</code> طلب / دقيقة</b>\n\n"
        "<b>━━━ ملاحظات ━━━</b>\n"
        "<b>• يجب الاشتراك في قنوات الاشتراك الإجباري أولاً (إن وُجدت).</b>\n"
        "<b>• النتائج المتاحة تُخزّن مؤقتاً لتسريع التحميل لاحقاً.</b>\n"
        "<b>• إذا لم تظهر نتائج، جرّب كلمات أبسط أو بالإنجليزية.</b>\n"
        "<b>• في حال ظهور خطأ في يوتيوب، قد يحتاج المبرمج لتحديث ملف الكوكيز.</b>"
    )


def build_usage_guide_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("💡 لمحة عن البوت", callback_data="info|about"),
           telebot.types.InlineKeyboardButton("🔙 رجوع", callback_data="info|back"))
    return kb


# ================== لمحة عن البوت ==================
def build_about_bot_text() -> str:
    bot_info = get_live_bot_info()
    bot_name = escape_html(bot_info.get("first_name") or "البوت")
    source_name = escape_html(get_live_source_channel_name())
    return (
        f"<b>💡 لمحة عن {bot_name}</b>\n\n"
        "<b>━━━ الفكرة ━━━</b>\n"
        "<b>بوت تلغرام متكامل لتحميل المقاطع الصوتية بصيغة MP3 من عدة منصات،</b>\n"
        "<b>مع لوحة تحكم كاملة للمبرمج، ونظام اشتراك إجباري، وكاش ذكي.</b>\n\n"
        "<b>━━━ كيف تم بناؤه ━━━</b>\n"
        "<b>1. اللغة: Python 3</b>\n"
        "<b>2. مكتبة تلغرام: pyTelegramBotAPI (telebot)</b>\n"
        "<b>3. محرك التحميل: yt-dlp (يدعم +1000 موقع)</b>\n"
        "<b>4. تحويل الصوت: FFmpeg (إلى MP3)</b>\n"
        "<b>5. التخزين: ملفات JSON (الحالة + الكاش)</b>\n"
        "<b>6. التزامن: Threading + Semaphore</b>\n"
        "<b>7. المعالجة: Polling طويل المدى</b>\n\n"
        "<b>━━━ البنية ━━━</b>\n"
        "<b>• طبقة الاستقبال: message handlers + callback handlers</b>\n"
        "<b>• طبقة المنطق: بحث، تحميل، كاش، تحقق اشتراك</b>\n"
        "<b>• طبقة الإدارة: لوحة تحكم، إذاعة، إحصائيات، صيانة</b>\n"
        "<b>• طبقة التخزين: bot_state.json + cache.json + error.log</b>\n\n"
        "<b>━━━ مميزات التصميم ━━━</b>\n"
        "<b>• فصل كامل بين واجهة المستخدم ولوحة المبرمج.</b>\n"
        "<b>• كاش ذكي بـ file_id لتسريع التحميل المتكرر.</b>\n"
        "<b>• نظام إشعارات لحظي للمبرمج (دخول، حظر، اشتراك، إضافة).</b>\n"
        "<b>• حماية من الطلبات المكررة والسبام.</b>\n"
        "<b>• تسجيل أخطاء منظّم مع إمكانية العرض والمسح من اللوحة.</b>\n\n"
        f"<b>━━━ السورس ━━━</b>\n"
        f"<b><a href=\"{SOURCE_CHANNEL_URL}\">{source_name}</a></b>"
    )


def build_about_bot_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("📖 دليل الاستخدام", callback_data="info|guide"),
           telebot.types.InlineKeyboardButton("🔙 رجوع", callback_data="info|back"))
    return kb


# ================== لوحة التحكم ==================
def build_admin_dashboard_text() -> str:
    st = load_state()
    ch_count = len(st.get("force_channels", []))
    users_count = len(st.get("users", {}))
    chats_count = len(st.get("chats", {}))
    return ("<b>لوحة التحكم الخاصة بالمبرمج</b>\n\n"
            "<b>تحكم كامل بالبوت: الاشتراك الإجباري، الإحصائيات، الوسائط، حقوق الملف، الإشعارات، والإذاعة.</b>\n\n"
            f"<b>• قنوات الاشتراك الإجباري: <code>{ch_count}/{MAX_FORCE_CHANNELS}</code></b>\n"
            f"<b>• المستخدمون المسجلون: <code>{users_count}</code> | المجموعات: <code>{chats_count}</code></b>")


def build_admin_dashboard_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("الاشتراك الإجباري", callback_data="fsub|menu"),
           telebot.types.InlineKeyboardButton("إحصائيات البوت", callback_data="bstats|menu"))
    kb.add(telebot.types.InlineKeyboardButton("إعدادات الوسائط", callback_data="media|menu"),
           telebot.types.InlineKeyboardButton("حقوق الملف الصوتي", callback_data="rights|menu"))
    kb.add(telebot.types.InlineKeyboardButton("إعدادات الإشعارات", callback_data="notif|menu"),
           telebot.types.InlineKeyboardButton("نظام الإذاعة", callback_data="bcast|menu"))
    kb.add(telebot.types.InlineKeyboardButton("سجل الأخطاء والكاش", callback_data="maint|menu"))
    kb.add(telebot.types.InlineKeyboardButton("العودة للترحيب", callback_data="panel|welcome"))
    return kb


# ================== حقوق الملف الصوتي ==================
def build_rights_menu_text() -> str:
    st = load_state()
    r = st.get("audio_rights", {})
    thumb_status = "مضبوطة" if (r.get("thumb_file_id") or r.get("thumb_local_path")) else "غير مضبوطة"
    return ("<b>إعدادات حقوق الملف الصوتي</b>\n\n"
            f"<b>• اسم الفنان: <code>{escape_html(r.get('artist', 'المبرمج'))}</code></b>\n"
            f"<b>• اسم الملف: <code>{escape_html(r.get('title', 'أغنية'))}</code></b>\n"
            f"<b>• الوصف: <code>{escape_html(r.get('description', 'تم التحميل عبر البوت'))}</code></b>\n"
            f"<b>• صورة الملف: <code>{thumb_status}</code></b>")


def build_rights_menu_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("تعديل اسم الفنان", callback_data="rights|edit|artist"),
           telebot.types.InlineKeyboardButton("تعديل اسم الملف", callback_data="rights|edit|title"),
           telebot.types.InlineKeyboardButton("تعديل الوصف", callback_data="rights|edit|description"),
           telebot.types.InlineKeyboardButton("تعيين صورة الملف", callback_data="rights|thumb"),
           telebot.types.InlineKeyboardButton("حذف الصورة", callback_data="rights|clear_thumb"),
           telebot.types.InlineKeyboardButton("رجوع إلى لوحة التحكم", callback_data="panel|home"))
    return kb


# ================== الاشتراك الإجباري ==================
def refresh_force_channel_entry(entry: dict) -> dict:
    updated = dict(entry)
    ref = entry.get("query_ref") or entry.get("username") or entry.get("chat_id")
    if ref:
        try:
            title, url, norm_ref = fetch_channel_live_meta(ref)
            if title: updated["title"] = title
            if url: updated["url"] = url
            updated["query_ref"] = norm_ref
        except Exception:
            pass
    return updated


def get_active_force_channels() -> list:
    st = load_state()
    raw_list = list(st.get("force_channels", []))[:MAX_FORCE_CHANNELS]
    now = time.monotonic()
    if (now - _last_force_refresh["ts"]) > FORCE_CHANNEL_REFRESH_TTL:
        refreshed = [refresh_force_channel_entry(item) for item in raw_list]
        if refreshed != raw_list:
            mutate_state(lambda d: d.__setitem__("force_channels", refreshed))
        _last_force_refresh["ts"] = now
        return refreshed
    return raw_list


def check_user_force_subscription(user_id: int):
    if is_admin(user_id):
        return True, []
    channels = get_active_force_channels()
    if not channels:
        return True, []

    missing = []
    for ch in channels:
        ref = ch.get("query_ref") or ch.get("chat_id")
        if not ref:
            continue
        query_id = int(ref) if re.fullmatch(r"-?\d+", str(ref)) else str(ref)
        try:
            member = bot.get_chat_member(query_id, user_id)
            status = getattr(member, "status", "")
            if status not in ("member", "administrator", "creator"):
                missing.append(ch)
        except Exception as e:
            log_error(f"check_force_sub ch={ref} user={user_id}", e)
            missing.append(ch)
    return (len(missing) == 0), missing


def build_force_sub_prompt_text(user, missing_channels: list) -> str:
    mention = format_user_mention(user)
    lines = [f"<b>عذراً {mention}، يجب الاشتراك في قنوات الاشتراك الإجباري أولاً لاستخدام البوت:</b>\n"]
    for idx, ch in enumerate(missing_channels, start=1):
        ch_title = escape_html(ch.get("title") or ch.get("query_ref") or f"قناة {idx}")
        ch_url = ch.get("url")
        if ch_url:
            lines.append(f"<b>{idx}. <a href=\"{escape_html(ch_url)}\">{ch_title}</a></b>")
        else:
            lines.append(f"<b>{idx}. {ch_title}</b>")
    lines.append("\n<b>بعد الاشتراك، اضغط على زر تحقق من الاشتراك.</b>")
    return "\n".join(lines)


def build_force_sub_prompt_markup(missing_channels: list):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for idx, ch in enumerate(missing_channels, start=1):
        ch_title = ch.get("title") or ch.get("query_ref") or f"قناة {idx}"
        ch_url = ch.get("url")
        if ch_url:
            kb.add(telebot.types.InlineKeyboardButton(f"اشتراك: {ch_title}", url=ch_url))
    kb.add(telebot.types.InlineKeyboardButton("تحقق من الاشتراك", callback_data="fsub_check|verify"))
    return kb


def build_force_menu_text() -> str:
    channels = get_active_force_channels()
    lines = ["<b>إدارة نظام الاشتراك الإجباري</b>\n",
             f"<b>الحد الأقصى المسموح: <code>{MAX_FORCE_CHANNELS}</code> قنوات</b>",
             f"<b>القنوات المضافة حالياً: <code>{len(channels)}/{MAX_FORCE_CHANNELS}</code></b>\n"]
    if not channels:
        lines.append("<b>لا توجد قنوات مضافة حالياً. اضغط على (إضافة قناة) لإضافة قناة.</b>")
    else:
        lines.append("<b>اضغط على أي قناة من الأزرار أدناه لعرض تفاصيلها أو حذفها:</b>")
        for idx, ch in enumerate(channels, start=1):
            lines.append(f"<b>{idx}. {escape_html(ch.get('title') or ch.get('query_ref'))}</b>")
    return "\n".join(lines)


def build_force_menu_markup():
    channels = get_active_force_channels()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if len(channels) < MAX_FORCE_CHANNELS:
        kb.add(telebot.types.InlineKeyboardButton("إضافة قناة", callback_data="fsub|add_ask"))
    for idx, ch in enumerate(channels):
        title = ch.get("title") or ch.get("query_ref") or f"قناة {idx + 1}"
        kb.add(telebot.types.InlineKeyboardButton(f"{idx + 1} - {title}", callback_data=f"fsub|view|{idx}"))
    kb.add(telebot.types.InlineKeyboardButton("رجوع إلى لوحة التحكم", callback_data="panel|home"))
    return kb


def build_force_add_prompt_text() -> str:
    return ("<b>إضافة قناة اشتراك إجباري</b>\n\n"
            "<b>أرسل الآن معرف القناة (مثل <code>@ChannelUsername</code>) أو رابط القناة أو الأيدي الرقمي.</b>\n"
            "<b>ملاحظة: يجب أن يكون البوت مشرفاً في القناة ليتمكن من التحقق من اشتراك الأعضاء.</b>")


def build_force_add_prompt_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("إلغاء الأمر", callback_data="fsub|cancel_add"),
           telebot.types.InlineKeyboardButton("رجوع", callback_data="fsub|menu"))
    return kb


def build_force_channel_detail_text(idx: int, ch: dict) -> str:
    title = escape_html(ch.get("title") or "قناة")
    ref = escape_html(str(ch.get("query_ref") or ch.get("chat_id") or ""))
    url = ch.get("url")
    link_line = f"<b>الرابط: <a href=\"{escape_html(url)}\">{title}</a></b>" if url else "<b>الرابط: غير متاح رابط عام</b>"
    return (f"<b>تفاصيل قناة الاشتراك الإجباري #{idx + 1}</b>\n\n"
            f"<b>اسم القناة: {title}</b>\n"
            f"<b>المعرف/المرجع: <code>{ref}</code></b>\n{link_line}")


def build_force_channel_detail_markup(idx: int, ch: dict):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if ch.get("url"):
        kb.add(telebot.types.InlineKeyboardButton("دخول إلى القناة", url=ch["url"]))
    kb.add(telebot.types.InlineKeyboardButton("حذف القناة", callback_data=f"fsub|del_ask|{idx}"))
    kb.add(telebot.types.InlineKeyboardButton("رجوع", callback_data="fsub|menu"))
    return kb


def build_force_delete_confirm_text(idx: int, ch: dict) -> str:
    title = escape_html(ch.get("title") or ch.get("query_ref") or f"قناة {idx + 1}")
    return ("<b>تأكيد حذف قناة الاشتراك الإجباري</b>\n\n"
            f"<b>هل أنت متأكد من حذف القناة: {title} ؟</b>\n"
            "<b>لن يُطلب من المستخدمين الاشتراك فيها بعد الحذف.</b>")


def build_force_delete_confirm_markup(idx: int):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("أحذف الآن", callback_data=f"fsub|del_now|{idx}"),
           telebot.types.InlineKeyboardButton("رجوع", callback_data=f"fsub|view|{idx}"))
    return kb


# ================== إحصائيات البوت ==================
def build_full_bot_stats_text() -> str:
    st = load_state()
    s = st.get("stats", {})
    users_dict = st.get("users", {})
    chats_dict = st.get("chats", {})

    total_users = len(users_dict)
    blocked_users = sum(1 for u in users_dict.values() if isinstance(u, dict) and u.get("blocked"))
    active_users = max(0, total_users - blocked_users)

    groups_count = sum(1 for c in chats_dict.values() if isinstance(c, dict) and c.get("type") in ("group", "supergroup") and c.get("active", True))
    channels_tracked = sum(1 for c in chats_dict.values() if isinstance(c, dict) and c.get("type") == "channel" and c.get("active", True))

    cache = load_cache()
    by_track = cache.get("by_track_id", {})
    total_hits = sum(int(v.get("hits", 0)) for v in by_track.values() if isinstance(v, dict))

    with active_lock:
        current_active = active_downloads

    return (
        "<b>إحصائيات البوت الشاملة</b>\n\n"
        "<b>المستخدمون والمجموعات:</b>\n"
        f"<b>• إجمالي المستخدمين: <code>{total_users}</code></b>\n"
        f"<b>• المستخدمون النشطون: <code>{active_users}</code></b>\n"
        f"<b>• حظروا / أوقفوا البوت: <code>{blocked_users}</code></b>\n"
        f"<b>• المجموعات النشطة: <code>{groups_count}</code></b>\n"
        f"<b>• القنوات المتتبعة: <code>{channels_tracked}</code></b>\n\n"
        "<b>الدخول والتفاعل والطلبات:</b>\n"
        f"<b>• مرات الدخول (/start): <code>{s.get('starts', 0)}</code></b>\n"
        f"<b>• إجمالي التفاعل: <code>{s.get('interactions', 0)}</code></b>\n"
        f"<b>• مرات إضافة البوت للمجموعات: <code>{s.get('group_adds', 0)}</code></b>\n"
        f"<b>• تنبيهات الاشتراك الإجباري: <code>{s.get('force_sub_blocks', 0)}</code></b>\n"
        f"<b>• التحميلات الناجحة: <code>{s.get('downloads_ok', 0)}</code> | الفاشلة: <code>{s.get('downloads_failed', 0)}</code></b>\n"
        f"<b>• تحميلات SoundCloud: <code>{s.get('downloads_sc', 0)}</code></b>\n"
        f"<b>• تحميلات Bandcamp: <code>{s.get('downloads_bc', 0)}</code></b>\n"
        f"<b>• تحميلات Dailymotion: <code>{s.get('downloads_dm', 0)}</code></b>\n"
        f"<b>• تحميلات YouTube Music: <code>{s.get('downloads_ytm', 0)}</code></b>\n"
        f"<b>• التسليم من الكاش: <code>{s.get('cache_hits', 0)}</code> | إجمالي مرات الكاش: <code>{total_hits}</code></b>\n"
        f"<b>• الطلبات المكررة المتجاوزة: <code>{s.get('dedup_skipped', 0)}</code></b>\n"
        f"<b>• الرسائل المرسلة في الإذاعة: <code>{s.get('broadcasts_sent', 0)}</code></b>\n"
        f"<b>• التحميلات الجارية الآن: <code>{current_active}/{MAX_CONCURRENT}</code></b>"
    )


def build_full_bot_stats_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("تحديث الإحصائيات", callback_data="bstats|refresh"),
        telebot.types.InlineKeyboardButton("رجوع إلى لوحة التحكم", callback_data="panel|home"),
    )
    return kb


# ================== إعدادات الوسائط ==================
MEDIA_TARGETS = {
    "welcome": "كليشة الترحيب",
    "force_sub": "كليشة الاشتراك الإجباري",
    "download_alert": "كليشة التنبيهات والتحميل",
}


def media_type_label(m_type) -> str:
    mapping = {"video": "فيديو", "photo": "صورة", "animation": "متحركة"}
    return mapping.get(m_type or "", "غير معيّن (نص فقط)")


def build_media_menu_text() -> str:
    st = load_state()
    m = st.get("media", {})
    return (
        "<b>إعدادات الوسائط</b>\n\n"
        "<b>اختر القسم الذي تريد تعيين ميديا له (فيديو، صورة، أو متحركة):</b>\n\n"
        f"<b>• كليشة الترحيب: <code>{media_type_label(m.get('welcome', {}).get('type'))}</code></b>\n"
        f"<b>• كليشة الاشتراك الإجباري: <code>{media_type_label(m.get('force_sub', {}).get('type'))}</code></b>\n"
        f"<b>• كليشة التنبيهات والتحميل: <code>{media_type_label(m.get('download_alert', {}).get('type'))}</code></b>"
    )


def build_media_menu_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("ميديا كليشة الترحيب", callback_data="media|target|welcome"),
        telebot.types.InlineKeyboardButton("ميديا الاشتراك الإجباري", callback_data="media|target|force_sub"),
        telebot.types.InlineKeyboardButton("ميديا التنبيهات والتحميل", callback_data="media|target|download_alert"),
        telebot.types.InlineKeyboardButton("رجوع إلى لوحة التحكم", callback_data="panel|home"),
    )
    return kb


def build_media_type_choice_text(target_key: str) -> str:
    label = MEDIA_TARGETS.get(target_key, target_key)
    st = load_state()
    curr = st.get("media", {}).get(target_key, {})
    return (
        f"<b>تعيين وسائط: {escape_html(label)}</b>\n\n"
        f"<b>الحالة الحالية: <code>{media_type_label(curr.get('type'))}</code></b>\n\n"
        "<b>اختر نوع الوسائط الذي تريد رفعه وتعيينه:</b>"
    )


def build_media_type_choice_markup(target_key: str):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("تعيين فيديو", callback_data=f"media|settype|{target_key}|video"),
        telebot.types.InlineKeyboardButton("تعيين صورة", callback_data=f"media|settype|{target_key}|photo"),
        telebot.types.InlineKeyboardButton("تعيين متحركة", callback_data=f"media|settype|{target_key}|animation"),
        telebot.types.InlineKeyboardButton("إزالة الميديا الحالية", callback_data=f"media|clear|{target_key}"),
        telebot.types.InlineKeyboardButton("رجوع", callback_data="media|menu"),
    )
    return kb


def build_media_upload_wait_text(target_key: str, m_type: str) -> str:
    label = MEDIA_TARGETS.get(target_key, target_key)
    type_ar = media_type_label(m_type)
    return (
        f"<b>رفع {type_ar} — {escape_html(label)}</b>\n\n"
        f"<b>أرسل الآن ملف ({type_ar}) مباشرة في المحادثة ليتم حفظه وتعيينه.</b>"
    )


def build_media_upload_wait_markup(target_key: str):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("إلغاء الأمر", callback_data=f"media|target|{target_key}"),
        telebot.types.InlineKeyboardButton("رجوع", callback_data="media|menu"),
    )
    return kb


# ================== إعدادات الإشعارات ==================
NOTIF_LABELS = {
    "join": "إشعارات الدخول",
    "ban": "إشعارات الحظر",
    "force_sub": "إشعارات الاشتراك الإجباري",
    "group_add": "إشعارات إضافة البوت",
}


def build_notif_menu_text() -> str:
    st = load_state()
    n = st.get("notifications", {})
    status_str = lambda k: "مفعّلة" if n.get(k, True) else "معطّلة"
    return (
        "<b>إعدادات الإشعارات</b>\n\n"
        "<b>اختر نوع الإشعار للتحكم بتفعيله أو تعطيله:</b>\n\n"
        f"<b>• إشعارات الدخول: <code>{status_str('join')}</code></b>\n"
        f"<b>• إشعارات الحظر: <code>{status_str('ban')}</code></b>\n"
        f"<b>• إشعارات الاشتراك الإجباري: <code>{status_str('force_sub')}</code></b>\n"
        f"<b>• إشعارات إضافة البوت: <code>{status_str('group_add')}</code></b>"
    )


def build_notif_menu_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("إشعارات الدخول", callback_data="notif|item|join"),
        telebot.types.InlineKeyboardButton("إشعارات الحظر", callback_data="notif|item|ban"),
    )
    kb.add(
        telebot.types.InlineKeyboardButton("إشعارات الاشتراك الإجباري", callback_data="notif|item|force_sub"),
        telebot.types.InlineKeyboardButton("إشعارات إضافة البوت", callback_data="notif|item|group_add"),
    )
    kb.add(
        telebot.types.InlineKeyboardButton("رجوع إلى لوحة التحكم", callback_data="panel|home"),
    )
    return kb


def build_notif_item_text(notif_key: str) -> str:
    st = load_state()
    enabled = bool(st.get("notifications", {}).get(notif_key, True))
    label = NOTIF_LABELS.get(notif_key, notif_key)
    return (
        f"<b>إعدادات: {escape_html(label)}</b>\n\n"
        f"<b>الحالة الحالية: <code>{'مفعّلة' if enabled else 'معطّلة'}</code></b>\n\n"
        "<b>اختر تفعيل الإشعارات أو تعطيلها:</b>"
    )


def build_notif_item_markup(notif_key: str):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("تفعيل الإشعارات", callback_data=f"notif|set|{notif_key}|on"),
        telebot.types.InlineKeyboardButton("تعطيل الإشعارات", callback_data=f"notif|set|{notif_key}|off"),
    )
    kb.add(telebot.types.InlineKeyboardButton("رجوع", callback_data="notif|menu"))
    return kb


# ================== نظام الإذاعة ==================
BCAST_MODES = {
    "all": "إذاعة للكل",
    "forward": "إذاعة بالتوجيه",
    "private": "إذاعة للخاص",
    "groups": "إذاعة للمجموعات",
}


def build_bcast_menu_text() -> str:
    st = load_state()
    users_cnt = len(st.get("users", {}))
    groups_cnt = sum(
        1 for c in st.get("chats", {}).values()
        if isinstance(c, dict) and c.get("type") in ("group", "supergroup") and c.get("active", True)
    )
    return (
        "<b>نظام الإذاعة الشامل</b>\n\n"
        "<b>يدعم الإذاعة بكافة الصيغ: كليشة نصية، صورة مع كليشة، فيديو، متحركة، صوت، أو توجيه رسالة.</b>\n"
        "<b>يمكنك أيضاً إرفاق زر عبر كتابة سطر في نهاية الكليشة بالصيغة:</b>\n"
        "<code>[زر: اسم الزر | https://example.com]</code>\n\n"
        f"<b>• مستهدفوا الخاص: <code>{users_cnt}</code> | المجموعات: <code>{groups_cnt}</code></b>"
    )


def build_bcast_menu_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("إذاعة للكل", callback_data="bcast|mode|all"),
        telebot.types.InlineKeyboardButton("إذاعة بالتوجيه", callback_data="bcast|mode|forward"),
    )
    kb.add(
        telebot.types.InlineKeyboardButton("إذاعة للخاص", callback_data="bcast|mode|private"),
        telebot.types.InlineKeyboardButton("إذاعة للمجموعات", callback_data="bcast|mode|groups"),
    )
    kb.add(
        telebot.types.InlineKeyboardButton("رجوع إلى لوحة التحكم", callback_data="panel|home"),
    )
    return kb


def build_bcast_wait_text(mode: str) -> str:
    label = BCAST_MODES.get(mode, mode)
    extra = (
        "<b>أرسل أو وجّه الرسالة التي تريد توجيهها الآن.</b>"
        if mode == "forward"
        else "<b>أرسل الآن محتوى الإذاعة (نص، صورة مع كليشة، فيديو، متحركة، أو مقطع صوتي).</b>"
    )
    return (
        f"<b>بدء {escape_html(label)}</b>\n\n"
        f"{extra}\n"
        "<b>يمكنك إلغاء الأمر أو الرجوع في أي وقت.</b>"
    )


def build_bcast_wait_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("إلغاء الأمر", callback_data="bcast|cancel"),
        telebot.types.InlineKeyboardButton("رجوع", callback_data="bcast|menu"),
    )
    return kb


def extract_optional_button_from_text(raw_text):
    if not raw_text:
        return "", None
    lines = raw_text.splitlines()
    if not lines:
        return raw_text, None

    last_line = lines[-1].strip()
    m = re.match(r"^\[زر:\s*([^|]+?)\s*\|\s*(https?://\S+)\s*\]$", last_line)
    if not m:
        return raw_text, None

    btn_text = m.group(1).strip()[:64]
    btn_url = m.group(2).strip()
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton(btn_text, url=btn_url))
    cleaned_body = "\n".join(lines[:-1]).rstrip()
    return cleaned_body, kb


def get_broadcast_targets(mode: str) -> list:
    st = load_state()
    targets = []
    if mode in ("all", "private"):
        for uid_str, u_info in st.get("users", {}).items():
            if isinstance(u_info, dict) and not u_info.get("blocked"):
                try:
                    targets.append(int(uid_str))
                except ValueError:
                    pass
    if mode in ("all", "groups"):
        for cid_str, c_info in st.get("chats", {}).items():
            if isinstance(c_info, dict) and c_info.get("type") in ("group", "supergroup") and c_info.get("active", True):
                try:
                    targets.append(int(cid_str))
                except ValueError:
                    pass
    seen = set()
    unique = []
    for t in targets:
        if t not in seen:
            seen.add(t)
            unique.append(t)
    return unique


def execute_broadcast_worker(admin_id, status_chat_id, status_mid, mode, source_msg) -> None:
    targets = get_broadcast_targets(mode)
    total = len(targets)
    sent_ok = 0
    sent_fail = 0

    raw_caption = source_msg.caption if source_msg.caption is not None else (source_msg.text if source_msg.content_type == "text" else "")
    clean_text, markup = extract_optional_button_from_text(raw_caption)

    def _send_to_target(target_id: int):
        if mode == "forward":
            bot.forward_message(target_id, source_msg.chat.id, source_msg.message_id)
            return

        ctype = source_msg.content_type
        if ctype == "text":
            bot.send_message(target_id, clean_text or " ", parse_mode="HTML",
                             disable_web_page_preview=True, reply_markup=markup)
        elif ctype == "photo":
            bot.send_photo(target_id, source_msg.photo[-1].file_id, caption=clean_text or None,
                           parse_mode="HTML", reply_markup=markup)
        elif ctype == "video":
            bot.send_video(target_id, source_msg.video.file_id, caption=clean_text or None,
                           parse_mode="HTML", reply_markup=markup)
        elif ctype == "animation":
            bot.send_animation(target_id, source_msg.animation.file_id, caption=clean_text or None,
                               parse_mode="HTML", reply_markup=markup)
        elif ctype == "audio":
            bot.send_audio(target_id, source_msg.audio.file_id, caption=clean_text or None,
                           parse_mode="HTML", reply_markup=markup)
        elif ctype == "voice":
            bot.send_voice(target_id, source_msg.voice.file_id, caption=clean_text or None,
                           parse_mode="HTML", reply_markup=markup)
        elif ctype == "document":
            bot.send_document(target_id, source_msg.document.file_id, caption=clean_text or None,
                              parse_mode="HTML", reply_markup=markup)
        else:
            bot.copy_message(target_id, source_msg.chat.id, source_msg.message_id, reply_markup=markup)

    for idx, tid in enumerate(targets, start=1):
        try:
            _send_to_target(tid)
            sent_ok += 1
        except Exception as e:
            sent_fail += 1
            err_s = str(e).lower()
            if "blocked" in err_s or "deactivated" in err_s or "chat not found" in err_s or "bot was kicked" in err_s:
                def _mark_inactive(st, k=str(tid)):
                    if k in st["users"]:
                        st["users"][k]["blocked"] = True
                    if k in st["chats"]:
                        st["chats"][k]["active"] = False
                mutate_state(_mark_inactive)
        if idx % 25 == 0 or idx == total:
            try:
                bot.edit_message_text(
                    f"<b>جارٍ تنفيذ الإذاعة...</b>\n<b>التقدم: <code>{idx}/{total}</code> | ناجح: <code>{sent_ok}</code> | فاشل: <code>{sent_fail}</code></b>",
                    chat_id=status_chat_id,
                    message_id=status_mid,
                    parse_mode="HTML",
                )
            except Exception:
                pass
        time.sleep(0.05)

    record_stat("broadcasts_sent", sent_ok)
    summary_text = (
        "<b>اكتملت الإذاعة</b>\n\n"
        f"<b>• إجمالي المستهدفين: <code>{total}</code></b>\n"
        f"<b>• تم الإرسال بنجاح: <code>{sent_ok}</code></b>\n"
        f"<b>• تعذّر الإرسال: <code>{sent_fail}</code></b>"
    )
    replace_with_new_message(status_chat_id, status_mid, summary_text, reply_markup=build_bcast_menu_markup())


# ================== الصيانة ==================
def build_maint_text() -> str:
    cache = load_cache()
    by_track = cache.get("by_track_id", {})
    cache_size = format_size(os.path.getsize(CACHE_FILE)) if os.path.exists(CACHE_FILE) else "0 B"
    log_size = format_size(os.path.getsize(ERROR_LOG_FILE)) if os.path.exists(ERROR_LOG_FILE) else "0 B"
    return (
        "<b>إدارة الكاش وسجل الأخطاء</b>\n\n"
        f"<b>• مقاطع الكاش: <code>{len(by_track)}/{MAX_CACHE_ENTRIES}</code></b>\n"
        f"<b>• حجم cache.json: <code>{cache_size}</code></b>\n"
        f"<b>• حجم error.log: <code>{log_size}</code></b>"
    )


def build_maint_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        telebot.types.InlineKeyboardButton("مسح الكاش", callback_data="maint|cache_ask"),
        telebot.types.InlineKeyboardButton("عرض الأخطاء", callback_data="maint|log_view"),
    )
    kb.add(
        telebot.types.InlineKeyboardButton("مسح سجل الأخطاء", callback_data="maint|log_ask"),
        telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"),
    )
    return kb


# ================== الكاش ==================
def empty_cache_payload() -> dict:
    return {"by_query": {}, "by_track_id": {}}


def trim_cache_locked(data: dict) -> None:
    by_track = data.get("by_track_id", {})
    if len(by_track) > MAX_CACHE_ENTRIES:
        sorted_tracks = sorted(
            by_track.items(),
            key=lambda item: (
                int(item[1].get("hits", 0)) if isinstance(item[1], dict) else 0,
                int(item[1].get("updated_at", 0)) if isinstance(item[1], dict) else 0,
            ),
        )
        remove_count = len(by_track) - MAX_CACHE_ENTRIES
        removed_ids = set()
        for tid, _ in sorted_tracks[:remove_count]:
            by_track.pop(tid, None)
            removed_ids.add(str(tid))
        by_query = data.get("by_query", {})
        stale_queries = [
            qk for qk, qv in by_query.items()
            if isinstance(qv, dict) and str(qv.get("track_id") or "") in removed_ids
        ]
        for qk in stale_queries:
            by_query.pop(qk, None)


def load_cache() -> dict:
    with cache_lock:
        if not os.path.exists(CACHE_FILE):
            return empty_cache_payload()
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if not isinstance(data, dict):
                    return empty_cache_payload()
                data.setdefault("by_query", {})
                data.setdefault("by_track_id", {})
                return data
        except Exception as e:
            log_error("load_cache", e)
            return empty_cache_payload()


def save_cache(data: dict) -> None:
    with cache_lock:
        trim_cache_locked(data)
        tmp_path = f"{CACHE_FILE}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, CACHE_FILE)
        except Exception as e:
            log_error("save_cache", e, include_trace=True)


def clear_cache_data() -> None:
    save_cache(empty_cache_payload())


# ================== حد الطلبات ==================
def check_user_rate_limit(user_id: int):
    if is_admin(user_id) and not RATE_LIMIT_ADMINS:
        return True, 0
    now = time.monotonic()
    cutoff = now - RATE_WINDOW_SEC
    with rate_lock:
        timestamps = [t for t in user_request_times.get(user_id, []) if t > cutoff]
        if len(timestamps) >= USER_RATE_LIMIT_PER_MIN:
            oldest = timestamps[0]
            retry_after = max(1, int(RATE_WINDOW_SEC - (now - oldest)) + 1)
            user_request_times[user_id] = timestamps
            return False, retry_after
        timestamps.append(now)
        user_request_times[user_id] = timestamps
        return True, 0


# ================== أدوات البحث والتحميل ==================
def normalize_query(query: str) -> str:
    cleaned = query.strip().lower()
    cleaned = re.sub(r"[\u064b-\u065f\u0670]", "", cleaned)
    if re.match(r"^https?://", cleaned):
        return re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"[إأآا]", "ا", cleaned)
    cleaned = re.sub(r"ى", "ي", cleaned)
    cleaned = re.sub(r"ة", "ه", cleaned)
    cleaned = re.sub(r"[^\w\s\u0600-\u06ff-]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_url(text: str) -> bool:
    return bool(re.match(r"^https?://", text.strip(), re.IGNORECASE))


def is_soundcloud_url(text: str) -> bool:
    return bool(re.match(r"^https?://(?:www\.|m\.|on\.)?soundcloud\.com/", text.strip(), re.IGNORECASE))


def is_bandcamp_url(text: str) -> bool:
    return bool(re.match(r"^https?://[\w.-]+\.bandcamp\.com/", text.strip(), re.IGNORECASE))


def is_dailymotion_url(text: str) -> bool:
    return bool(re.match(r"^https?://(?:www\.)?(?:dai\.ly|dailymotion\.com)/", text.strip(), re.IGNORECASE))


def is_youtube_url(text: str) -> bool:
    return bool(re.match(r"^https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be|music\.youtube\.com)/", text.strip(), re.IGNORECASE))


def detect_platform_from_text(text: str):
    cleaned = text.strip()
    if is_soundcloud_url(cleaned):
        return "sc", cleaned
    if is_bandcamp_url(cleaned):
        return "bc", cleaned
    if is_dailymotion_url(cleaned):
        return "dm", cleaned
    if is_youtube_url(cleaned):
        return "ytm", cleaned

    for key, p in PLATFORMS.items():
        for cmd in p["commands"]:
            pattern = rf"^(?:{re.escape(cmd)})\s+(.+)$"
            m = re.match(pattern, cleaned, re.IGNORECASE)
            if m:
                return key, m.group(1).strip()
    return None, None


def parse_user_request(text: str):
    cleaned = text.strip()
    if is_url(cleaned):
        platform, query = detect_platform_from_text(cleaned)
        if platform:
            return platform, query
        return "sc", cleaned

    platform, query = detect_platform_from_text(cleaned)
    if platform:
        return platform, query

    m = re.match(r"^(?:يوت|بحث|yt)\s+(.+)$", cleaned, re.IGNORECASE)
    if m:
        return "sc", m.group(1).strip()
    return None, None


def build_ydl_opts(out_tmpl: str) -> dict:
    opts = {
        "format": "bestaudio/best",
        "outtmpl": out_tmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 15,
        "retries": 2,
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": AUDIO_BITRATE}
        ],
    }
    if os.path.exists(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0:
        opts["cookiefile"] = COOKIES_FILE
    return opts


def estimate_size_bytes(info: dict) -> int:
    size = info.get("filesize") or info.get("filesize_approx") or 0
    if size:
        return int(size)
    duration = info.get("duration") or 0
    abr = info.get("abr") or info.get("tbr") or int(AUDIO_BITRATE)
    if duration and abr:
        return int((float(duration) * float(abr) * 1000) / 8)
    return 0


def cleanup_files(prefix: str) -> None:
    for fname in os.listdir(DOWNLOAD_DIR):
        if fname.startswith(prefix):
            try:
                os.remove(os.path.join(DOWNLOAD_DIR, fname))
            except Exception as e:
                log_error("cleanup_files", f"{fname}: {e}")


def download_thumbnail_if_possible(info: dict, prefix: str):
    thumb_url = info.get("thumbnail")
    if not thumb_url or not isinstance(thumb_url, str) or not thumb_url.startswith("http"):
        return None
    thumb_path = os.path.join(DOWNLOAD_DIR, f"{prefix}_thumb.jpg")
    try:
        req = urllib.request.Request(thumb_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = resp.read(250 * 1024)
            if not data:
                return None
            with open(thumb_path, "wb") as f:
                f.write(data)
        return thumb_path
    except Exception:
        return None


def find_output_mp3(prefix: str):
    preferred_path = os.path.join(DOWNLOAD_DIR, f"{prefix}.mp3")
    if os.path.exists(preferred_path):
        return preferred_path
    for fname in os.listdir(DOWNLOAD_DIR):
        if fname.startswith(prefix) and not fname.endswith("_thumb.jpg"):
            return os.path.join(DOWNLOAD_DIR, fname)
    return None


def delete_all_temp_status_messages(chat_id, status_mids: list) -> None:
    for mid in status_mids:
        if mid:
            try:
                safe_delete_message(chat_id, mid)
            except Exception:
                pass


def build_source_only_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    source_name = get_live_source_channel_name()
    kb.add(telebot.types.InlineKeyboardButton(source_name, url=SOURCE_CHANNEL_URL))
    return kb
    # ================== البحث متعدد المنصات ==================
def perform_search_results(query: str, platform: str = "sc", limit: int = MAX_RESULTS_PER_PLATFORM) -> list:
    """يبحث في المنصة المحددة ويعيد حتى limit نتيجة مع فلترة."""
    p = PLATFORMS.get(platform, PLATFORMS["sc"])
    search_target = query if is_url(query) else f"{p['prefix']}{limit}:{query}"
    results = []
    try:
        ydl_opts = {
            "quiet": True, "no_warnings": True, "extract_flat": True,
            "socket_timeout": 20, "retries": 2,
        }
        if os.path.exists(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0:
            ydl_opts["cookiefile"] = COOKIES_FILE

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(search_target, download=False)
            entries = info.get("entries", []) if "entries" in info else [info]
            for e in entries:
                if not e:
                    continue
                title = e.get("title") or ""
                url = e.get("webpage_url") or e.get("url")
                if not title or not url:
                    continue
                dur = int(e.get("duration") or 0)

                if p.get("min_duration") and dur and dur < p["min_duration"]:
                    continue
                if p.get("filter_albums") and dur and dur > MAX_DURATION_SEC:
                    continue

                results.append({
                    "id": str(e.get("id") or uuid.uuid4().hex[:10]),
                    "title": title,
                    "uploader": e.get("uploader") or e.get("artist") or "غير معروف",
                    "duration": dur,
                    "url": url,
                    "thumbnail": e.get("thumbnail"),
                    "platform": platform,
                })
                if len(results) >= limit:
                    break
    except Exception as e:
        log_error(f"perform_search_results[{platform}]", e)
    return results


def perform_search_first_result(query: str, platform: str = "sc"):
    """يبحث ويعيد النتيجة الأولى فقط (للمجموعات)."""
    results = perform_search_results(query, platform=platform, limit=1)
    return results[0] if results else None


def build_results_text(query: str, platform: str, results: list, page: int) -> str:
    p = PLATFORMS.get(platform, PLATFORMS["sc"])
    total_pages = max(1, (len(results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    start = page * RESULTS_PER_PAGE
    end = min(start + RESULTS_PER_PAGE, len(results))
    page_results = results[start:end]

    lines = [f"<b>{p['icon']} نتائج {escape_html(p['label'])} عن: {escape_html(query)}</b>",
             f"<b>الصفحة {page + 1} من {total_pages}</b>\n"]
    for idx, r in enumerate(page_results, start=1):
        real_idx = start + idx
        lines.append(
            f"<b>{real_idx}. {escape_html(r['title'])}</b>\n"
            f"<b>الفنان: {escape_html(r['uploader'])}</b>\n"
            f"<b>المدة: {format_duration(r['duration'])}</b>\n"
        )
    return "\n".join(lines)


def build_results_markup(session_code: str, results: list, page: int):
    total_pages = max(1, (len(results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    start = page * RESULTS_PER_PAGE
    end = min(start + RESULTS_PER_PAGE, len(results))

    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    buttons = []
    for i in range(start, end):
        buttons.append(telebot.types.InlineKeyboardButton(
            f"تحميل {i + 1}",
            callback_data=f"dl|{session_code}|{i}"
        ))
    if buttons:
        kb.add(*buttons)

    nav_buttons = []
    if page > 0:
        nav_buttons.append(telebot.types.InlineKeyboardButton(
            "⬅️ السابق", callback_data=f"page|{session_code}|{page - 1}"
        ))
    if page < total_pages - 1:
        nav_buttons.append(telebot.types.InlineKeyboardButton(
            "التالي ➡️", callback_data=f"page|{session_code}|{page + 1}"
        ))
    if nav_buttons:
        kb.add(*nav_buttons)

    kb.add(telebot.types.InlineKeyboardButton("❌ إغلاق", callback_data="results|close"))
    return kb


# ================== التحميل الفعلي ==================
def process_download(selected_result: dict, query: str, chat_id, user_id, status_mid) -> None:
    global active_downloads
    inflight_key = f"{user_id}:{selected_result['id']}"

    with inflight_lock:
        if inflight_key in inflight_keys:
            record_stat("dedup_skipped")
            return
        inflight_keys.add(inflight_key)

    temp_status_mids = [status_mid]

    try:
        with slot_semaphore:
            with active_lock:
                active_downloads += 1
            try:
                prefix = f"{chat_id}_{int(time.time() * 1000)}"
                out_tmpl = os.path.join(DOWNLOAD_DIR, f"{prefix}.%(ext)s")
                ydl_opts = build_ydl_opts(out_tmpl)

                track_url = selected_result["url"]
                track_id = selected_result["id"]
                title = selected_result["title"]
                duration = selected_result["duration"]
                performer = selected_result["uploader"]
                platform = selected_result.get("platform", "sc")

                if duration and duration > MAX_DURATION_SEC:
                    raise RuntimeError(f"مدة المقطع أطول من الحد المسموح ({MAX_DURATION_SEC // 60} دقيقة).")

                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([track_url])

                mp3_path = find_output_mp3(prefix)
                if not mp3_path or not os.path.exists(mp3_path):
                    raise RuntimeError("فشل تجهيز الملف الصوتي النهائي.")

                actual_bytes = os.path.getsize(mp3_path)
                if actual_bytes > MAX_FILE_BYTES:
                    raise RuntimeError(f"حجم الملف النهائي يتجاوز الحد المسموح ({MAX_FILE_MB} MB).")

                st = load_state()
                rights = st.get("audio_rights", {})
                display_artist = rights.get("artist") or "المبرمج"
                display_title = rights.get("title") or title
                display_desc = rights.get("description") or "تم التحميل عبر البوت"
                custom_thumb_local = rights.get("thumb_local_path")

                thumb_file = None
                if custom_thumb_local and os.path.exists(custom_thumb_local):
                    thumb_file = open(custom_thumb_local, "rb")
                else:
                    thumb_path = download_thumbnail_if_possible({"thumbnail": selected_result.get("thumbnail")}, prefix)
                    if thumb_path and os.path.exists(thumb_path):
                        thumb_file = open(thumb_path, "rb")

                markup = build_source_only_markup()

                try:
                    with open(mp3_path, "rb") as audio_file:
                        sent = bot.send_audio(
                            chat_id,
                            audio_file,
                            title=display_title[:64],
                            performer=display_artist[:64],
                            duration=duration if duration > 0 else None,
                            caption=display_desc,
                            parse_mode="HTML",
                            thumbnail=thumb_file,
                            reply_markup=markup,
                        )
                finally:
                    if thumb_file:
                        thumb_file.close()

                sent_file_id = sent.audio.file_id if (sent and sent.audio) else None

                delete_all_temp_status_messages(chat_id, temp_status_mids)

                if sent_file_id:
                    cache = load_cache()
                    cache["by_track_id"][track_id] = {
                        "track_id": track_id,
                        "title": title,
                        "performer": performer,
                        "duration": duration,
                        "audio_file_id": sent_file_id,
                        "platform": platform,
                        "hits": int(cache["by_track_id"].get(track_id, {}).get("hits", 0)) + 1,
                        "updated_at": int(time.time()),
                    }
                    save_cache(cache)

                record_stat("downloads_ok")
                record_stat(f"downloads_{platform}")
                cleanup_files(prefix)

            except yt_dlp.utils.DownloadError as e:
                record_stat("downloads_failed")
                log_error(f"yt_dlp_{selected_result.get('platform', 'sc')} user={user_id}", e)
                delete_all_temp_status_messages(chat_id, temp_status_mids)
                try:
                    bot.send_message(chat_id, "<b>تعذّر التحميل: المقطع غير متاح أو محمي.</b>", parse_mode="HTML")
                except Exception:
                    pass
            except Exception as e:
                record_stat("downloads_failed")
                log_error(f"process_download user={user_id}", e, include_trace=True)
                delete_all_temp_status_messages(chat_id, temp_status_mids)
                try:
                    bot.send_message(chat_id, f"<b>تعذّر إتمام الطلب: {escape_html(str(e))}</b>", parse_mode="HTML")
                except Exception:
                    pass
            finally:
                with active_lock:
                    active_downloads = max(0, active_downloads - 1)
    finally:
        with inflight_lock:
            inflight_keys.discard(inflight_key)


# ================== كولباكات معلومات البوت ==================
@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("info|"))
def on_info_callbacks(c):
    data = c.data
    chat_id = c.message.chat.id
    mid = c.message.message_id

    if data == "info|guide":
        replace_with_new_message(chat_id, mid, build_usage_guide_text(),
                                 reply_markup=build_usage_guide_markup())
        bot.answer_callback_query(c.id)
        return

    if data == "info|about":
        replace_with_new_message(chat_id, mid, build_about_bot_text(),
                                 reply_markup=build_about_bot_markup())
        bot.answer_callback_query(c.id)
        return

    if data == "info|back":
        safe_delete_message(chat_id, mid)
        send_configured_media_message(chat_id, "welcome", build_welcome_text(c.from_user),
                                      reply_markup=build_start_markup(c.from_user.id))
        bot.answer_callback_query(c.id)
        return


# ================== إخفاء الإشعارات ==================
@bot.callback_query_handler(func=lambda c: c.data == "notif|close")
def on_notification_close_callback(c):
    try:
        safe_delete_message(c.message.chat.id, c.message.message_id)
        bot.answer_callback_query(c.id, "تم إخفاء الإشعار")
    except Exception:
        bot.answer_callback_query(c.id)


@bot.callback_query_handler(func=lambda c: c.data == "results|close")
def on_results_close_callback(c):
    safe_delete_message(c.message.chat.id, c.message.message_id)
    bot.answer_callback_query(c.id, "تم الإغلاق")


# ================== كولباكات التحقق من الاشتراك ==================
@bot.callback_query_handler(func=lambda c: c.data == "fsub_check|verify")
def on_force_sub_verify_callback(c):
    ok, missing = check_user_force_subscription(c.from_user.id)
    if ok:
        safe_delete_message(c.message.chat.id, c.message.message_id)
        send_configured_media_message(
            c.message.chat.id, "welcome", build_welcome_text(c.from_user),
            reply_markup=build_start_markup(c.from_user.id),
        )
        bot.answer_callback_query(c.id, "تم التحقق من الاشتراك بنجاح")
    else:
        record_stat("force_sub_blocks")

        def _inc_fs(st):
            uid = str(c.from_user.id)
            if uid in st["users"]:
                st["users"][uid]["force_sub_count"] = int(st["users"][uid].get("force_sub_count", 0)) + 1
        mutate_state(_inc_fs)
        st_now = load_state()
        fs_count = int(st_now.get("users", {}).get(str(c.from_user.id), {}).get("force_sub_count", 0))
        txt, kb = build_force_sub_notification(c.from_user, fs_count)
        notify_admins("force_sub", txt, reply_markup=kb)

        replace_with_new_message(
            c.message.chat.id, c.message.message_id,
            build_force_sub_prompt_text(c.from_user, missing),
            reply_markup=build_force_sub_prompt_markup(missing),
        )
        bot.answer_callback_query(c.id, "لم يتم العثور على اشتراكك بعد", show_alert=True)


# ================== كولباكات Pagination ==================
@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("page|"))
def on_page_callback(c):
    parts = c.data.split("|")
    if len(parts) < 3:
        bot.answer_callback_query(c.id)
        return
    code = parts[1]
    try:
        new_page = int(parts[2])
    except ValueError:
        bot.answer_callback_query(c.id)
        return

    session = search_sessions.get(code)
    if not session:
        bot.answer_callback_query(c.id, "انتهت صلاحية البحث. أعد البحث.", show_alert=True)
        return
    if session["user_id"] != c.from_user.id:
        bot.answer_callback_query(c.id, "هذا البحث ليس لك.", show_alert=True)
        return

    results = session.get("results", [])
    if not results:
        bot.answer_callback_query(c.id, "لا توجد نتائج.", show_alert=True)
        return

    total_pages = max(1, (len(results) + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    if new_page < 0 or new_page >= total_pages:
        bot.answer_callback_query(c.id)
        return

    session["page"] = new_page
    text = build_results_text(session["query"], session["platform"], results, new_page)
    kb = build_results_markup(code, results, new_page)

    try:
        bot.edit_message_text(text=text, chat_id=c.message.chat.id,
                              message_id=c.message.message_id, parse_mode="HTML",
                              reply_markup=kb, disable_web_page_preview=True)
    except Exception:
        pass
    bot.answer_callback_query(c.id)


# ================== كولباكات التحميل من نتائج البحث ==================
@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("dl|"))
def on_download_callback(c):
    parts = c.data.split("|")
    if len(parts) < 3:
        bot.answer_callback_query(c.id)
        return
    code = parts[1]
    try:
        result_idx = int(parts[2])
    except ValueError:
        bot.answer_callback_query(c.id)
        return

    session = search_sessions.get(code)
    if not session:
        bot.answer_callback_query(c.id, "انتهت صلاحية البحث. أعد البحث.", show_alert=True)
        return
    if session["user_id"] != c.from_user.id:
        bot.answer_callback_query(c.id, "هذا البحث ليس لك.", show_alert=True)
        return
    results = session.get("results", [])
    if result_idx < 0 or result_idx >= len(results):
        bot.answer_callback_query(c.id, "النتيجة غير موجودة.", show_alert=True)
        return

    safe_delete_message(c.message.chat.id, c.message.message_id)

    uid = c.from_user.id
    subscribed, missing_channels = check_user_force_subscription(uid)
    if not subscribed:
        record_stat("force_sub_blocks")
        send_configured_media_message(
            c.message.chat.id, "force_sub",
            build_force_sub_prompt_text(c.from_user, missing_channels),
            reply_markup=build_force_sub_prompt_markup(missing_channels),
        )
        return

    selected = results[result_idx]
    status_msg = None
    try:
        status_msg = bot.send_message(c.message.chat.id, "<b>جارٍ التحميل...</b>", parse_mode="HTML")
    except Exception:
        pass
    status_mid = status_msg.message_id if status_msg else None

    threading.Thread(
        target=process_download,
        args=(selected, session["query"], c.message.chat.id, uid, status_mid),
        daemon=True,
    ).start()
    bot.answer_callback_query(c.id, "بدأ التحميل...")


# ================== كولباكات لوحة التحكم ==================
@bot.callback_query_handler(
    func=lambda c: bool(c.data and c.data.startswith(("panel|", "fsub|", "bstats|", "media|", "notif|", "bcast|", "maint|", "rights|")))
)
def on_admin_panel_callbacks(c):
    uid = c.from_user.id
    if not is_admin(uid):
        bot.answer_callback_query(c.id, "هذا القسم مخصص للمبرمج فقط", show_alert=True)
        return

    msg = c.message
    chat_id = msg.chat.id
    mid = msg.message_id
    data = c.data

    if data == "panel|home":
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, mid, build_admin_dashboard_text(),
                                 reply_markup=build_admin_dashboard_markup())
        bot.answer_callback_query(c.id)
        return

    if data == "panel|welcome":
        pending_admin_actions.pop(uid, None)
        safe_delete_message(chat_id, mid)
        send_configured_media_message(chat_id, "welcome", build_welcome_text(c.from_user),
                                      reply_markup=build_start_markup(uid))
        bot.answer_callback_query(c.id)
        return

    if data == "rights|menu":
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, mid, build_rights_menu_text(),
                                 reply_markup=build_rights_menu_markup())
        bot.answer_callback_query(c.id)
        return

    if data.startswith("rights|edit|"):
        key = data.split("|")[2]
        if key not in ("artist", "title", "description"):
            bot.answer_callback_query(c.id)
            return
        pending_admin_actions[uid] = {"step": "rights_edit", "key": key, "prompt_mid": mid}
        labels = {"artist": "اسم الفنان", "title": "اسم الملف", "description": "الوصف"}
        kb = telebot.types.InlineKeyboardMarkup(row_width=2)
        kb.add(telebot.types.InlineKeyboardButton("إلغاء", callback_data="rights|menu"),
               telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
        replace_with_new_message(chat_id, mid,
                                 f"<b>تعديل: {labels[key]}</b>\n\n"
                                 "<b>أرسل القيمة الجديدة الآن كنص.</b>",
                                 reply_markup=kb)
        bot.answer_callback_query(c.id)
        return

    if data == "rights|thumb":
        pending_admin_actions[uid] = {"step": "rights_thumb", "prompt_mid": mid}
        kb = telebot.types.InlineKeyboardMarkup(row_width=2)
        kb.add(telebot.types.InlineKeyboardButton("إلغاء", callback_data="rights|menu"),
               telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
        replace_with_new_message(chat_id, mid,
                                 "<b>تعيين صورة الملف الصوتي</b>\n\n"
                                 "<b>أرسل الآن صورة مباشرة في المحادثة.</b>",
                                 reply_markup=kb)
        bot.answer_callback_query(c.id)
        return

    if data == "rights|clear_thumb":
        def _clear_thumb(st):
            st["audio_rights"]["thumb_file_id"] = None
            st["audio_rights"]["thumb_local_path"] = None
        mutate_state(_clear_thumb)
        replace_with_new_message(chat_id, mid, build_rights_menu_text(),
                                 reply_markup=build_rights_menu_markup())
        bot.answer_callback_query(c.id, "تم حذف الصورة")
        return

    if data == "fsub|menu":
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, mid, build_force_menu_text(),
                                 reply_markup=build_force_menu_markup())
        bot.answer_callback_query(c.id)
        return

    if data == "fsub|add_ask":
        st = load_state()
        if len(st.get("force_channels", [])) >= MAX_FORCE_CHANNELS:
            bot.answer_callback_query(c.id, "وصلت للحد الأقصى (4 قنوات)", show_alert=True)
            return
        pending_admin_actions[uid] = {"step": "fsub_add", "prompt_mid": mid}
        replace_with_new_message(chat_id, mid, build_force_add_prompt_text(),
                                 reply_markup=build_force_add_prompt_markup())
        bot.answer_callback_query(c.id)
        return

    if data == "fsub|cancel_add":
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, mid, build_force_menu_text(),
                                 reply_markup=build_force_menu_markup())
        bot.answer_callback_query(c.id, "تم إلغاء الأمر")
        return

    if data.startswith("fsub|view|"):
        pending_admin_actions.pop(uid, None)
        try:
            idx = int(data.split("|")[2])
        except (IndexError, ValueError):
            bot.answer_callback_query(c.id)
            return
        channels = get_active_force_channels()
        if idx < 0 or idx >= len(channels):
            replace_with_new_message(chat_id, mid, build_force_menu_text(),
                                     reply_markup=build_force_menu_markup())
            bot.answer_callback_query(c.id)
            return
        ch = refresh_force_channel_entry(channels[idx])
        replace_with_new_message(chat_id, mid, build_force_channel_detail_text(idx, ch),
                                 reply_markup=build_force_channel_detail_markup(idx, ch))
        bot.answer_callback_query(c.id)
        return

    if data.startswith("fsub|del_ask|"):
        try:
            idx = int(data.split("|")[2])
        except (IndexError, ValueError):
            bot.answer_callback_query(c.id)
            return
        channels = get_active_force_channels()
        if idx < 0 or idx >= len(channels):
            replace_with_new_message(chat_id, mid, build_force_menu_text(),
                                     reply_markup=build_force_menu_markup())
            bot.answer_callback_query(c.id)
            return
        replace_with_new_message(chat_id, mid, build_force_delete_confirm_text(idx, channels[idx]),
                                 reply_markup=build_force_delete_confirm_markup(idx))
        bot.answer_callback_query(c.id)
        return

    if data.startswith("fsub|del_now|"):
        try:
            idx = int(data.split("|")[2])
        except (IndexError, ValueError):
            bot.answer_callback_query(c.id)
            return

        def _remove_ch(st):
            chs = list(st.get("force_channels", []))
            if 0 <= idx < len(chs):
                chs.pop(idx)
                st["force_channels"] = chs
                return True
            return False
        deleted = mutate_state(_remove_ch)
        replace_with_new_message(chat_id, mid, build_force_menu_text(),
                                 reply_markup=build_force_menu_markup())
        bot.answer_callback_query(c.id, "تم حذف القناة" if deleted else "القناة غير موجودة")
        return

    if data in ("bstats|menu", "bstats|refresh"):
        replace_with_new_message(chat_id, mid, build_full_bot_stats_text(),
                                 reply_markup=build_full_bot_stats_markup())
        bot.answer_callback_query(c.id, "تم التحديث" if data == "bstats|refresh" else "")
        return

    if data == "media|menu":
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, mid, build_media_menu_text(),
                                 reply_markup=build_media_menu_markup())
        bot.answer_callback_query(c.id)
        return

    if data.startswith("media|target|"):
        pending_admin_actions.pop(uid, None)
        target_key = data.split("|")[2]
        if target_key not in MEDIA_TARGETS:
            bot.answer_callback_query(c.id)
            return
        replace_with_new_message(chat_id, mid, build_media_type_choice_text(target_key),
                                 reply_markup=build_media_type_choice_markup(target_key))
        bot.answer_callback_query(c.id)
        return

    if data.startswith("media|settype|"):
        parts = data.split("|")
        if len(parts) < 4:
            bot.answer_callback_query(c.id)
            return
        target_key, m_type = parts[2], parts[3]
        if target_key not in MEDIA_TARGETS or m_type not in ("video", "photo", "animation"):
            bot.answer_callback_query(c.id)
            return
        pending_admin_actions[uid] = {
            "step": "media_upload", "target_key": target_key,
            "media_type": m_type, "prompt_mid": mid,
        }
        replace_with_new_message(chat_id, mid, build_media_upload_wait_text(target_key, m_type),
                                 reply_markup=build_media_upload_wait_markup(target_key))
        bot.answer_callback_query(c.id)
        return

    if data.startswith("media|clear|"):
        target_key = data.split("|")[2]
        if target_key in MEDIA_TARGETS:
            def _clear_m(st):
                st["media"][target_key] = {"type": None, "file_id": None}
            mutate_state(_clear_m)
        replace_with_new_message(chat_id, mid, build_media_type_choice_text(target_key),
                                 reply_markup=build_media_type_choice_markup(target_key))
        bot.answer_callback_query(c.id, "تمت إزالة الميديا")
        return

    if data == "notif|menu":
        replace_with_new_message(chat_id, mid, build_notif_menu_text(),
                                 reply_markup=build_notif_menu_markup())
        bot.answer_callback_query(c.id)
        return

    if data.startswith("notif|item|"):
        n_key = data.split("|")[2]
        if n_key not in NOTIF_LABELS:
            bot.answer_callback_query(c.id)
            return
        replace_with_new_message(chat_id, mid, build_notif_item_text(n_key),
                                 reply_markup=build_notif_item_markup(n_key))
        bot.answer_callback_query(c.id)
        return

    if data.startswith("notif|set|"):
        parts = data.split("|")
        if len(parts) < 4:
            bot.answer_callback_query(c.id)
            return
        n_key, mode_val = parts[2], parts[3]
        if n_key in NOTIF_LABELS and mode_val in ("on", "off"):
            val = (mode_val == "on")
            def _set_n(st):
                st["notifications"][n_key] = val
            mutate_state(_set_n)
        replace_with_new_message(chat_id, mid, build_notif_item_text(n_key),
                                 reply_markup=build_notif_item_markup(n_key))
        bot.answer_callback_query(c.id, "تم تفعيل الإشعارات" if mode_val == "on" else "تم تعطيل الإشعارات")
        return

    if data == "bcast|menu":
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, mid, build_bcast_menu_text(),
                                 reply_markup=build_bcast_menu_markup())
        bot.answer_callback_query(c.id)
        return

    if data.startswith("bcast|mode|"):
        mode = data.split("|")[2]
        if mode not in BCAST_MODES:
            bot.answer_callback_query(c.id)
            return
        pending_admin_actions[uid] = {"step": "bcast_wait", "mode": mode, "prompt_mid": mid}
        replace_with_new_message(chat_id, mid, build_bcast_wait_text(mode),
                                 reply_markup=build_bcast_wait_markup())
        bot.answer_callback_query(c.id)
        return

    if data == "bcast|cancel":
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, mid, build_bcast_menu_text(),
                                 reply_markup=build_bcast_menu_markup())
        bot.answer_callback_query(c.id, "تم إلغاء الإذاعة")
        return

    if data == "maint|menu":
        replace_with_new_message(chat_id, mid, build_maint_text(),
                                 reply_markup=build_maint_markup())
        bot.answer_callback_query(c.id)
        return

    if data == "maint|cache_ask":
        kb = telebot.types.InlineKeyboardMarkup(row_width=2)
        kb.add(telebot.types.InlineKeyboardButton("أحذف الآن", callback_data="maint|cache_confirm"),
               telebot.types.InlineKeyboardButton("رجوع", callback_data="maint|menu"))
        replace_with_new_message(chat_id, mid,
                                 "<b>تأكيد مسح الكاش</b>\n<b>هل أنت متأكد من حذف جميع سجلات الكاش؟</b>",
                                 reply_markup=kb)
        bot.answer_callback_query(c.id)
        return

    if data == "maint|cache_confirm":
        clear_cache_data()
        replace_with_new_message(chat_id, mid, build_maint_text(),
                                 reply_markup=build_maint_markup())
        bot.answer_callback_query(c.id, "تم مسح الكاش")
        return

    if data == "maint|log_view":
        tail = read_tail_error_log(2000)
        kb = telebot.types.InlineKeyboardMarkup(row_width=1)
        kb.add(telebot.types.InlineKeyboardButton("رجوع", callback_data="maint|menu"))
        replace_with_new_message(chat_id, mid,
                                 f"<b>آخر سجلات الأخطاء</b>\n\n<pre>{escape_html(tail)}</pre>",
                                 reply_markup=kb)
        bot.answer_callback_query(c.id)
        return

    if data == "maint|log_ask":
        kb = telebot.types.InlineKeyboardMarkup(row_width=2)
        kb.add(telebot.types.InlineKeyboardButton("أحذف الآن", callback_data="maint|log_confirm"),
               telebot.types.InlineKeyboardButton("رجوع", callback_data="maint|menu"))
        replace_with_new_message(chat_id, mid,
                                 "<b>تأكيد مسح سجل الأخطاء</b>\n<b>سيتم تفريغ ملف error.log بالكامل.</b>",
                                 reply_markup=kb)
        bot.answer_callback_query(c.id)
        return

    if data == "maint|log_confirm":
        clear_error_log_file()
        replace_with_new_message(chat_id, mid, build_maint_text(),
                                 reply_markup=build_maint_markup())
        bot.answer_callback_query(c.id, "تم مسح السجل")


# ================== معالجة مدخلات المبرمج ==================
def handle_pending_admin_input(m) -> bool:
    uid = m.from_user.id if m.from_user else None
    if not uid or not is_admin(uid):
        return False

    state_act = pending_admin_actions.get(uid)
    if not state_act:
        return False

    step = state_act.get("step")
    prompt_mid = state_act.get("prompt_mid")
    chat_id = m.chat.id

    safe_delete_message(chat_id, m.message_id)

    if step == "rights_edit":
        key = state_act["key"]
        if m.content_type != "text" or not m.text:
            return True
        new_val = m.text.strip()[:128]
        def _save_rights(st):
            st["audio_rights"][key] = new_val
        mutate_state(_save_rights)
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, prompt_mid, build_rights_menu_text(),
                                 reply_markup=build_rights_menu_markup())
        return True

    if step == "rights_thumb":
        if m.content_type != "photo" or not m.photo:
            return True
        file_id = m.photo[-1].file_id
        try:
            file_info = bot.get_file(file_id)
            downloaded = bot.download_file(file_info.file_path)
            thumb_local_path = os.path.join(DOWNLOAD_DIR, "custom_audio_thumb.jpg")
            with open(thumb_local_path, "wb") as f:
                f.write(downloaded)

            def _save_thumb(st):
                st["audio_rights"]["thumb_file_id"] = file_id
                st["audio_rights"]["thumb_local_path"] = thumb_local_path
            mutate_state(_save_thumb)
        except Exception as e:
            log_error("save_custom_thumb", e)

        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, prompt_mid, build_rights_menu_text(),
                                 reply_markup=build_rights_menu_markup())
        return True

    if step == "fsub_add":
        if m.content_type != "text" or not m.text:
            replace_with_new_message(chat_id, prompt_mid,
                "<b>يرجى إرسال معرف القناة أو رابطها أو الأيدي الرقمي كنص.</b>\n\n" + build_force_add_prompt_text(),
                reply_markup=build_force_add_prompt_markup())
            return True

        raw_ref = m.text.strip()
        try:
            title, url, norm_ref = fetch_channel_live_meta(raw_ref)
            new_entry = {
                "query_ref": norm_ref,
                "chat_id": int(norm_ref) if re.fullmatch(r"-?\d+", norm_ref) else None,
                "title": title, "url": url,
            }

            def _add_ch(st):
                chs = list(st.get("force_channels", []))
                if len(chs) >= MAX_FORCE_CHANNELS:
                    return False, "limit"
                for existing in chs:
                    if str(existing.get("query_ref", "")).lower() == norm_ref.lower():
                        return False, "dup"
                chs.append(new_entry)
                st["force_channels"] = chs
                return True, "ok"

            ok, reason = mutate_state(_add_ch)
            pending_admin_actions.pop(uid, None)
            if ok:
                replace_with_new_message(chat_id, prompt_mid,
                    f"<b>تمت إضافة القناة بنجاح: {escape_html(title)}</b>\n\n" + build_force_menu_text(),
                    reply_markup=build_force_menu_markup())
            else:
                replace_with_new_message(chat_id, prompt_mid, build_force_menu_text(),
                                         reply_markup=build_force_menu_markup())
        except Exception as e:
            log_error("fsub_add_fetch", e)
            replace_with_new_message(chat_id, prompt_mid,
                "<b>تعذّر جلب بيانات القناة.</b>\n\n" + build_force_add_prompt_text(),
                reply_markup=build_force_add_prompt_markup())
        return True

    if step == "media_upload":
        target_key = state_act["target_key"]
        expected_type = state_act["media_type"]
        detected_type = None
        file_id = None
        if m.content_type == "video" and m.video:
            detected_type = "video"; file_id = m.video.file_id
        elif m.content_type == "photo" and m.photo:
            detected_type = "photo"; file_id = m.photo[-1].file_id
        elif m.content_type == "animation" and m.animation:
            detected_type = "animation"; file_id = m.animation.file_id

        if detected_type != expected_type or not file_id:
            replace_with_new_message(chat_id, prompt_mid,
                f"<b>النوع المرسل لا يطابق المطلوب ({media_type_label(expected_type)}). أعد الإرسال.</b>\n\n"
                + build_media_upload_wait_text(target_key, expected_type),
                reply_markup=build_media_upload_wait_markup(target_key))
            return True

        def _save_m(st):
            st["media"][target_key] = {"type": detected_type, "file_id": file_id}
        mutate_state(_save_m)
        pending_admin_actions.pop(uid, None)
        replace_with_new_message(chat_id, prompt_mid,
            f"<b>تم تعيين {media_type_label(detected_type)} بنجاح لـ ({escape_html(MEDIA_TARGETS.get(target_key, target_key))}).</b>\n\n"
            + build_media_type_choice_text(target_key),
            reply_markup=build_media_type_choice_markup(target_key))
        return True

    if step == "bcast_wait":
        mode = state_act["mode"]
        pending_admin_actions.pop(uid, None)
        prog_msg = replace_with_new_message(chat_id, prompt_mid, "<b>جارٍ تجهيز وبدء الإذاعة...</b>")
        prog_mid = prog_msg.message_id if prog_msg else None
        threading.Thread(target=execute_broadcast_worker,
                         args=(uid, chat_id, prog_mid, mode, m), daemon=True).start()
        return True

    return False


# ================== مراقبة الحظر والإضافة ==================
@bot.my_chat_member_handler()
def on_my_chat_member_update(update):
    chat = update.chat
    actor = update.from_user
    new_status = getattr(update.new_chat_member, "status", "")
    old_status = getattr(update.old_chat_member, "status", "")

    if chat.type == "private":
        uid_str = str(chat.id)
        if new_status in ("kicked", "left"):
            def _mark_blocked(st):
                if uid_str not in st["users"]:
                    st["users"][uid_str] = {
                        "id": chat.id,
                        "name": (actor.first_name if actor else f"User {chat.id}"),
                        "username": (actor.username if actor else ""),
                        "blocked": True, "last_seen": int(time.time()),
                        "starts_count": 0, "force_sub_count": 0,
                    }
                else:
                    st["users"][uid_str]["blocked"] = True
                st["stats"]["bot_blocked"] = int(st["stats"].get("bot_blocked", 0)) + 1
            mutate_state(_mark_blocked)
            st_now = load_state()
            blocked_count = int(st_now.get("stats", {}).get("bot_blocked", 0))
            txt, kb = build_ban_notification(actor or chat, blocked_count)
            notify_admins("ban", txt, reply_markup=kb)
        elif new_status == "member":
            def _mark_unblocked(st):
                if uid_str in st["users"]:
                    st["users"][uid_str]["blocked"] = False
            mutate_state(_mark_unblocked)

    elif chat.type in ("group", "supergroup", "channel"):
        cid_str = str(chat.id)
        if old_status in ("left", "kicked", "") and new_status in ("member", "administrator"):
            def _mark_group_added(st):
                st["chats"][cid_str] = {
                    "id": chat.id, "title": chat.title or f"Chat {chat.id}",
                    "username": getattr(chat, "username", "") or "", "type": chat.type,
                    "active": True, "last_seen": int(time.time()),
                }
                st["stats"]["group_adds"] = int(st["stats"].get("group_adds", 0)) + 1
            mutate_state(_mark_group_added)
            st_now = load_state()
            adds_count = int(st_now.get("stats", {}).get("group_adds", 0))
            txt, kb = build_group_add_notification(chat, actor, adds_count)
            notify_admins("group_add", txt, reply_markup=kb)
        elif new_status in ("left", "kicked"):
            def _mark_group_left(st):
                if cid_str in st["chats"]:
                    st["chats"][cid_str]["active"] = False
            mutate_state(_mark_group_left)


# ================== أمر /start ==================
@bot.message_handler(commands=["start"])
def start(m):
    user = m.from_user
    uid = user.id if user else None
    is_new_user = track_user_and_chat(user, m.chat)

    def _inc_start(st):
        st["stats"]["starts"] = int(st["stats"].get("starts", 0)) + 1
        st["stats"]["interactions"] = int(st["stats"].get("interactions", 0)) + 1
        if uid:
            ukey = str(uid)
            if ukey in st["users"]:
                st["users"][ukey]["starts_count"] = int(st["users"][ukey].get("starts_count", 0)) + 1
    mutate_state(_inc_start)

    if m.chat.type == "private":
        safe_delete_message(m.chat.id, m.message_id)

    if uid and is_new_user:
        st_now = load_state()
        starts_count = int(st_now.get("users", {}).get(str(uid), {}).get("starts_count", 0))
        txt, kb = build_join_notification(user, starts_count)
        notify_admins("join", txt, reply_markup=kb)

    if uid:
        subscribed, missing_channels = check_user_force_subscription(uid)
        if not subscribed:
            record_stat("force_sub_blocks")

            def _inc_fs(st):
                ukey = str(uid)
                if ukey in st["users"]:
                    st["users"][ukey]["force_sub_count"] = int(st["users"][ukey].get("force_sub_count", 0)) + 1
            mutate_state(_inc_fs)
            st_now = load_state()
            fs_count = int(st_now.get("users", {}).get(str(uid), {}).get("force_sub_count", 0))
            txt, kb = build_force_sub_notification(user, fs_count)
            notify_admins("force_sub", txt, reply_markup=kb)

            send_configured_media_message(
                m.chat.id, "force_sub",
                build_force_sub_prompt_text(user, missing_channels),
                reply_markup=build_force_sub_prompt_markup(missing_channels),
            )
            return

    send_configured_media_message(
        m.chat.id, "welcome", build_welcome_text(user),
        reply_markup=build_start_markup(uid),
    )


# ================== معالج الرسائل (خاص: 10 نتائج / مجموعات: مباشر) ==================
@bot.message_handler(
    content_types=["text", "photo", "video", "animation", "audio", "voice", "document"],
    func=lambda m: True,
)
def handle_all_messages(m):
    user = m.from_user
    uid = user.id if user else None
    track_user_and_chat(user, m.chat)

    if uid and is_admin(uid) and m.chat.type == "private" and handle_pending_admin_input(m):
        return

    if m.content_type != "text" or not m.text or m.text.startswith("/"):
        return

    platform, query = parse_user_request(m.text)
    if not platform or not query or not uid:
        return

    record_stat("interactions")

    subscribed, missing_channels = check_user_force_subscription(uid)
    if not subscribed:
        record_stat("force_sub_blocks")

        def _inc_fs(st):
            ukey = str(uid)
            if ukey in st["users"]:
                st["users"][ukey]["force_sub_count"] = int(st["users"][ukey].get("force_sub_count", 0)) + 1
        mutate_state(_inc_fs)
        st_now = load_state()
        fs_count = int(st_now.get("users", {}).get(str(uid), {}).get("force_sub_count", 0))
        txt, kb = build_force_sub_notification(user, fs_count)
        notify_admins("force_sub", txt, reply_markup=kb)

        safe_delete_message(m.chat.id, m.message_id)
        send_configured_media_message(
            m.chat.id, "force_sub",
            build_force_sub_prompt_text(user, missing_channels),
            reply_markup=build_force_sub_prompt_markup(missing_channels),
        )
        return

    allowed, retry_after = check_user_rate_limit(uid)
    if not allowed:
        safe_delete_message(m.chat.id, m.message_id)
        bot.send_message(m.chat.id,
            f"<b>تجاوزت الحد المسموح. حاول بعد <code>{retry_after}</code> ثانية.</b>",
            parse_mode="HTML")
        return

    safe_delete_message(m.chat.id, m.message_id)

    # ============ في الخاص: عرض النتائج مع Pagination ============
    if m.chat.type == "private":
        prompt_msg = None
        try:
            prompt_msg = bot.send_message(m.chat.id, "<b>جارٍ البحث...</b>", parse_mode="HTML")
        except Exception:
            pass
        prompt_mid = prompt_msg.message_id if prompt_msg else None

        def _search_and_send_private():
            results = perform_search_results(query, platform=platform, limit=MAX_RESULTS_PER_PLATFORM)
            if not results:
                if prompt_mid:
                    try:
                        bot.edit_message_text("<b>لا توجد نتائج. جرّب كلمة أخرى.</b>",
                                              chat_id=m.chat.id, message_id=prompt_mid, parse_mode="HTML")
                    except Exception:
                        pass
                return

            code = uuid.uuid4().hex[:10]
            search_sessions[code] = {
                "user_id": uid,
                "query": query,
                "platform": platform,
                "results": results,
                "page": 0,
                "created_at": time.time(),
            }

            text = build_results_text(query, platform, results, 0)
            kb = build_results_markup(code, results, 0)

            if prompt_mid:
                try:
                    bot.edit_message_text(text=text, chat_id=m.chat.id,
                                          message_id=prompt_mid, parse_mode="HTML",
                                          reply_markup=kb, disable_web_page_preview=True)
                except Exception:
                    bot.send_message(m.chat.id, text, parse_mode="HTML",
                                     reply_markup=kb, disable_web_page_preview=True)
            else:
                bot.send_message(m.chat.id, text, parse_mode="HTML",
                                 reply_markup=kb, disable_web_page_preview=True)

            now = time.time()
            old_keys = [k for k, v in search_sessions.items() if now - v.get("created_at", 0) > 1800]
            for k in old_keys:
                search_sessions.pop(k, None)

        threading.Thread(target=_search_and_send_private, daemon=True).start()
        return

    # ============ في المجموعات: تحميل مباشر للنتيجة الأولى ============
    prompt_msg = None
    try:
        prompt_msg = bot.send_message(m.chat.id, "<b>جارٍ التحميل...</b>", parse_mode="HTML")
    except Exception:
        pass
    prompt_mid = prompt_msg.message_id if prompt_msg else None

    def _search_and_send_group():
        first_result = perform_search_first_result(query, platform=platform)
        if not first_result:
            if prompt_mid:
                try:
                    bot.edit_message_text("<b>لا توجد نتائج.</b>", chat_id=m.chat.id,
                                          message_id=prompt_mid, parse_mode="HTML")
                except Exception:
                    pass
            return
        process_download(first_result, query, m.chat.id, uid, prompt_mid)

    threading.Thread(target=_search_and_send_group, daemon=True).start()


# ================== التشغيل ==================
if __name__ == "__main__":
    while True:
        try:
            bot.infinity_polling(
                skip_pending=True,
                timeout=25,
                long_polling_timeout=20,
                allowed_updates=["message", "callback_query", "my_chat_member"],
            )
        except Exception as e:
            log_error("infinity_polling", e, include_trace=True)
            time.sleep(5)
