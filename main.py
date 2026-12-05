import os
import re
import json
import time
import uuid
import asyncio
import urllib.request
import threading
import traceback
import math
import telebot
import yt_dlp

# محاولة استيراد مكتبات البث الصوتي (لن ينهار البوت إذا لم تكن موجودة)
try:
    from pyrogram import Client
    from pyrogram.errors import SessionPasswordNeeded
    from pytgcalls import PyTgCalls
    from pytgcalls.types.input_stream import AudioPiped
    VOICE_SUPPORT = True
except ImportError:
    VOICE_SUPPORT = False

# ================== الإعدادات ==================
TOKEN = os.getenv("BOT_TOKEN", "9138191298:AAFpVMDMgUxsGDCpaZfMumhJLjuaUZmGgsU")
API_ID = int(os.getenv("API_ID", "27485469"))
API_HASH = os.getenv("API_HASH", "544459a0701b32741254945b08daebfe")

RAW_ADMINS = os.getenv("ADMIN_IDS", "8456056018")
ADMIN_IDS = {int(x.strip()) for x in RAW_ADMINS.split(",") if x.strip().isdigit()}
ADMIN_IDS.add(8456056018)

SOURCE_CHANNEL_USERNAME = "BoT_600"
SOURCE_CHANNEL_URL = f"https://t.me/{SOURCE_CHANNEL_USERNAME}"

MAX_FORCE_CHANNELS = 4
COOKIES_FILE = "cookies.txt"
CACHE_FILE = "cache.json"
STATE_FILE = "bot_state.json"
ERROR_LOG_FILE = "error.log"
DOWNLOAD_DIR = "downloads"

MAX_CONCURRENT = 3
MAX_DURATION_SEC = 2100
MAX_FILE_MB = 48
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
AUDIO_BITRATE = "192"
RESULTS_PER_PAGE = 5
MAX_TOTAL_RESULTS = 20
STALE_FILE_AGE_SEC = 3600

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
bot = telebot.TeleBot(TOKEN)

slot_semaphore = threading.Semaphore(MAX_CONCURRENT)
cache_lock = threading.Lock()
state_lock = threading.Lock()
active_lock = threading.Lock()
log_lock = threading.Lock()
inflight_lock = threading.Lock()

active_downloads = 0
inflight_keys = set()
pending_admin_actions = {}
search_sessions = {}
user_sessions = {} 

assistant_client = None
pytgcalls_instance = None

# ================== السجل ==================
def log_error(context: str, err, include_trace: bool = False) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    detail = "".join(traceback.format_exception(type(err), err, err.__traceback__)) if include_trace else str(err)
    with log_lock:
        try:
            with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f: f.write(f"[{timestamp}] [{context}] {detail}\n{'-'*40}\n")
        except: pass

# ================== الحالة ==================
def default_state_payload() -> dict:
    return {
        "force_channels": [],
        "media": {
            "welcome": {"type": None, "file_id": None},
            "force_sub": {"type": None, "file_id": None},
            "download_alert": {"type": None, "file_id": None},
            "voice_chat": {"type": None, "file_id": None},
        },
        "audio_rights": {"artist": "المبرمج", "title": "أغنية", "description": "تم التحميل", "thumb_file_id": None, "thumb_local_path": None},
        "pyrogram_session": None,
        "notifications": {"join": True, "ban": True, "force_sub": True, "group_add": True},
        "stats": {"starts": 0, "interactions": 0, "downloads_ok": 0, "downloads_failed": 0, "cache_hits": 0},
        "users": {},
        "chats": {},
    }

def load_state() -> dict:
    with state_lock:
        base = default_state_payload()
        if not os.path.exists(STATE_FILE): return base
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for k, v in base.items():
                if k not in raw: raw[k] = v
                elif isinstance(v, dict) and isinstance(raw[k], dict):
                    merged = dict(v); merged.update(raw[k]); raw[k] = merged
            return raw
        except: return base

def mutate_state(fn):
    with state_lock:
        base = load_state()
        result = fn(base)
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f: json.dump(base, f, ensure_ascii=False, indent=2)
        except: pass
        return result

def record_stat(key: str, amount: int = 1) -> None:
    def _op(st): st["stats"][key] = int(st["stats"].get(key, 0)) + amount
    mutate_state(_op)

def track_user_and_chat(user, chat) -> bool:
    is_new = False; now_ts = int(time.time())
    def _op(st):
        nonlocal is_new
        if user and getattr(user, "id", None):
            uid = str(user.id)
            if uid not in st["users"]:
                is_new = True
                st["users"][uid] = {"id": user.id, "name": user.first_name or "", "username": user.username or "", "blocked": False}
            st["users"][uid]["last_seen"] = now_ts
        if chat and getattr(chat, "id", None) and chat.type in ("group", "supergroup", "channel"):
            st["chats"][str(chat.id)] = {"id": chat.id, "title": chat.title, "type": chat.type, "active": True}
    mutate_state(_op); return is_new

def is_admin(user_id) -> bool: return bool(user_id and user_id in ADMIN_IDS)

def escape_html(text) -> str: return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") if text else ""
def format_user_mention(user) -> str: return f'<a href="tg://user?id={user.id}"><b>{escape_html(user.first_name)}</b></a>' if user else "المستخدم"
def format_duration(seconds) -> str:
    if not seconds or int(seconds) <= 0: return "00:00"
    mins, secs = divmod(int(seconds), 60); return f"{mins:02d}:{secs:02d}"

def safe_delete_message(chat_id, message_id) -> None:
    if not chat_id or not message_id: return
    try: bot.delete_message(chat_id, message_id)
    except: pass

def replace_with_new_message(chat_id, old_message_id, text, reply_markup=None, parse_mode="HTML"):
    if old_message_id: safe_delete_message(chat_id, old_message_id)
    try: return bot.send_message(chat_id, text, parse_mode=parse_mode, reply_markup=reply_markup)
    except: return None

def send_configured_media_message(chat_id, media_key, text, reply_markup=None):
    st = load_state(); m = st.get("media", {}).get(media_key, {})
    if m.get("type") and m.get("file_id"):
        try:
            if m["type"] == "photo": return bot.send_photo(chat_id, m["file_id"], caption=text, parse_mode="HTML", reply_markup=reply_markup)
            if m["type"] == "video": return bot.send_video(chat_id, m["file_id"], caption=text, parse_mode="HTML", reply_markup=reply_markup)
            if m["type"] == "animation": return bot.send_animation(chat_id, m["file_id"], caption=text, parse_mode="HTML", reply_markup=reply_markup)
        except: pass
    return bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)

# ================== الأزرار والترحيب ==================
def build_welcome_text(user) -> str:
    mention = format_user_mention(user)
    return f"<b>أهلاً بك {mention} في بوت التحميل</b>\n\n<b>يدعم 5 منصات: SoundCloud, Dailymotion, Bandcamp, Audiomack, Anghami.</b>\n\n<b>للبث الصوتي استخدم:</b> <code>/play اسم الأغنية</code> أو قم بالرد على ملف صوتي."

def build_start_markup(user_id):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("لمحة عن البوت", callback_data="user|about"), telebot.types.InlineKeyboardButton("دليل الاستخدام", callback_data="user|guide"))
    kb.add(telebot.types.InlineKeyboardButton("السورس", url=SOURCE_CHANNEL_URL))
    if is_admin(user_id): kb.add(telebot.types.InlineKeyboardButton("لوحة التحكم", callback_data="panel|home"))
    return kb

# ================== لوحة التحكم الأساسية ==================
def build_admin_dashboard_text() -> str:
    st = load_state(); sess = "متصل" if st.get("pyrogram_session") else "غير متصل"
    return f"<b>لوحة التحكم</b>\n\n<b>• حالة السيشين: <code>{sess}</code></b>\n<b>• المستخدمون: <code>{len(st.get('users', {}))}</code></b>"

def build_admin_dashboard_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("ربط السيشين", callback_data="session|menu"), telebot.types.InlineKeyboardButton("الاشتراك الإجباري", callback_data="fsub|menu"))
    kb.add(telebot.types.InlineKeyboardButton("الوسائط", callback_data="media|menu"), telebot.types.InlineKeyboardButton("الحقوق", callback_data="rights|menu"))
    kb.add(telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|welcome"))
    return kb

def build_session_menu_text() -> str:
    st = load_state(); return f"<b>إدارة السيشين</b>\n\nالحالة: <code>{'متصل' if st.get('pyrogram_session') else 'غير متصل'}</code>"

def build_session_menu_markup():
    st = load_state(); kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if st.get("pyrogram_session"): kb.add(telebot.types.InlineKeyboardButton("حذف السيشين", callback_data="session|delete"))
    else: kb.add(telebot.types.InlineKeyboardButton("إضافة حساب", callback_data="session|add"))
    kb.add(telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
    return kb

def build_session_prompt(text):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2); kb.add(telebot.types.InlineKeyboardButton("إلغاء", callback_data="session|menu"), telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home")); return text, kb
    # ================== 1. دوال الوسائط والحقوق والاشتراك ==================
MEDIA_TARGETS = {"welcome": "الترحيب", "force_sub": "الاشتراك الإجباري", "download_alert": "التنبيهات", "voice_chat": "الاتصال الصوتي"}

def media_type_label(m_type) -> str:
    return {"video": "فيديو", "photo": "صورة", "animation": "متحركة"}.get(m_type or "", "نص فقط")

def build_media_menu_text() -> str:
    st = load_state(); m = st.get("media", {})
    return ("<b>إعدادات الوسائط</b>\n\n"
            f"<b>• الترحيب: <code>{media_type_label(m.get('welcome', {}).get('type'))}</code></b>\n"
            f"<b>• الاشتراك: <code>{media_type_label(m.get('force_sub', {}).get('type'))}</code></b>\n"
            f"<b>• التنبيهات: <code>{media_type_label(m.get('download_alert', {}).get('type'))}</code></b>\n"
            f"<b>• الاتصال الصوتي: <code>{media_type_label(m.get('voice_chat', {}).get('type'))}</code></b>")

def build_media_menu_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("ميديا الترحيب", callback_data="media|target|welcome"),
           telebot.types.InlineKeyboardButton("ميديا الاشتراك", callback_data="media|target|force_sub"),
           telebot.types.InlineKeyboardButton("ميديا التنبيهات", callback_data="media|target|download_alert"),
           telebot.types.InlineKeyboardButton("ميديا الاتصال الصوتي", callback_data="media|target|voice_chat"),
           telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
    return kb

def build_media_type_choice_text(target_key: str) -> str:
    st = load_state(); curr = st.get("media", {}).get(target_key, {})
    return f"<b>تعيين: {escape_html(MEDIA_TARGETS.get(target_key, target_key))}</b>\n\nالحالة: <code>{media_type_label(curr.get('type'))}</code>"

def build_media_type_choice_markup(target_key: str):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("تعيين فيديو", callback_data=f"media|settype|{target_key}|video"),
           telebot.types.InlineKeyboardButton("تعيين صورة", callback_data=f"media|settype|{target_key}|photo"),
           telebot.types.InlineKeyboardButton("تعيين متحركة", callback_data=f"media|settype|{target_key}|animation"),
           telebot.types.InlineKeyboardButton("إزالة", callback_data=f"media|clear|{target_key}"),
           telebot.types.InlineKeyboardButton("رجوع", callback_data="media|menu"))
    return kb

def build_media_upload_wait_text(target_key: str, m_type: str) -> str:
    return f"<b>رفع {media_type_label(m_type)}</b>\n\nأرسل الملف الآن."

def build_media_upload_wait_markup(target_key: str):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("إلغاء", callback_data=f"media|target|{target_key}"), telebot.types.InlineKeyboardButton("رجوع", callback_data="media|menu"))
    return kb

def build_rights_menu_text() -> str:
    st = load_state(); r = st.get("audio_rights", {})
    return (f"<b>حقوق الملف</b>\n\n<b>• الفنان: <code>{escape_html(r.get('artist'))}</code></b>\n"
            f"<b>• الملف: <code>{escape_html(r.get('title'))}</code></b>\n"
            f"<b>• الوصف: <code>{escape_html(r.get('description'))}</code></b>\n"
            f"<b>• الصورة: <code>{'مضبوطة' if r.get('thumb_file_id') else 'غير مضبوطة'}</code></b>")

def build_rights_menu_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("اسم الفنان", callback_data="rights|edit|artist"),
           telebot.types.InlineKeyboardButton("اسم الملف", callback_data="rights|edit|title"),
           telebot.types.InlineKeyboardButton("الوصف", callback_data="rights|edit|description"),
           telebot.types.InlineKeyboardButton("تعيين صورة", callback_data="rights|thumb"),
           telebot.types.InlineKeyboardButton("حذف الصورة", callback_data="rights|clear_thumb"),
           telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
    return kb

def get_active_force_channels() -> list:
    return list(load_state().get("force_channels", []))[:MAX_FORCE_CHANNELS]

def check_user_force_subscription(user_id: int):
    if is_admin(user_id): return True, []
    channels = get_active_force_channels()
    missing = []
    for ch in channels:
        try:
            member = bot.get_chat_member(ch.get("query_ref"), user_id)
            if getattr(member, "status", "") not in ("member", "administrator", "creator"): missing.append(ch)
        except: missing.append(ch)
    return (len(missing) == 0), missing

def build_force_menu_text() -> str:
    channels = get_active_force_channels()
    lines = ["<b>الاشتراك الإجباري</b>\n", f"<b>المضاف: {len(channels)}/{MAX_FORCE_CHANNELS}</b>\n"]
    for idx, ch in enumerate(channels): lines.append(f"<b>{idx+1}. {escape_html(ch.get('title'))}</b>")
    return "\n".join(lines)

def build_force_menu_markup():
    channels = get_active_force_channels(); kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if len(channels) < MAX_FORCE_CHANNELS: kb.add(telebot.types.InlineKeyboardButton("إضافة قناة", callback_data="fsub|add_ask"))
    for idx, ch in enumerate(channels): kb.add(telebot.types.InlineKeyboardButton(f"{idx+1} - {ch.get('title')}", callback_data=f"fsub|view|{idx}"))
    kb.add(telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
    return kb

def build_force_sub_prompt_text(user, missing_channels: list) -> str:
    lines = [f"<b>عذراً {format_user_mention(user)}، اشترك أولاً:</b>\n"]
    for idx, ch in enumerate(missing_channels): lines.append(f"<b>{idx+1}. <a href=\"{ch.get('url')}\">{escape_html(ch.get('title'))}</a></b>")
    return "\n".join(lines)

def build_force_sub_prompt_markup(missing_channels: list):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for ch in missing_channels:
        if ch.get("url"): kb.add(telebot.types.InlineKeyboardButton(f"اشتراك: {ch.get('title')}", url=ch.get("url")))
    kb.add(telebot.types.InlineKeyboardButton("تحقق", callback_data="fsub_check|verify"))
    return kb

def build_force_add_prompt_text() -> str: return "<b>أرسل رابط القناة أو معرفها.</b>"
def build_force_add_prompt_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2); kb.add(telebot.types.InlineKeyboardButton("إلغاء", callback_data="fsub|menu"), telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home")); return kb

# ================== 2. محرك البحث والتحميل ==================
def parse_user_request(text: str):
    c = text.strip()
    if re.match(r"^https?://(?:www\.|m\.|on\.)?soundcloud\.com/", c, re.IGNORECASE): return ("soundcloud", c)
    if re.match(r"^https?://(?:www\.|play\.)?anghami\.com/", c, re.IGNORECASE): return ("anghami", c)
    m = re.match(r"^(ديلي|دلي|dailymotion|dm)\s+(.+)$", c, re.IGNORECASE)
    if m: return ("dailymotion", m.group(2).strip())
    m = re.match(r"^(باند|bandcamp|bc)\s+(.+)$", c, re.IGNORECASE)
    if m: return ("bandcamp", m.group(2).strip())
    m = re.match(r"^(اوديو|أوديو|audiomack|am)\s+(.+)$", c, re.IGNORECASE)
    if m: return ("audiomack", m.group(2).strip())
    m = re.match(r"^(انغامي|أغاني|anghami)\s+(https?://\S+)$", c, re.IGNORECASE)
    if m: return ("anghami", m.group(2).strip())
    m = re.match(r"^(?:يوت|بحث|ساوند|sc|yut|yt)\s+(.+)$", c, re.IGNORECASE)
    if m: return ("soundcloud", m.group(1).strip())
    return None

def build_ydl_opts(out_tmpl: str) -> dict:
    opts = {"format": "bestaudio/best", "outtmpl": out_tmpl, "noplaylist": True, "quiet": True, "no_warnings": True, "socket_timeout": 15, "retries": 3, "concurrent_fragment_downloads": 5, "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": AUDIO_BITRATE}]}
    if os.path.exists(COOKIES_FILE): opts["cookiefile"] = COOKIES_FILE
    return opts

def find_output_mp3(prefix: str):
    p = os.path.join(DOWNLOAD_DIR, f"{prefix}.mp3")
    if os.path.exists(p): return p
    for f in os.listdir(DOWNLOAD_DIR):
        if f.startswith(prefix) and not f.endswith(".jpg"): return os.path.join(DOWNLOAD_DIR, f)
    return None

def perform_search_by_platform(platform: str, query: str, limit: int = 20) -> list:
    ydl_opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "socket_timeout": 20, "retries": 2}
    if os.path.exists(COOKIES_FILE): ydl_opts["cookiefile"] = COOKIES_FILE
    target, label = "", ""
    if platform == "soundcloud": target, label = f"scsearch{limit}:{query}", "SoundCloud"
    elif platform == "dailymotion": target, label = f"dmsearch{limit}:{query}", "Dailymotion"
    elif platform == "bandcamp": target, label = f"bandcampsearch{limit}:{query}", "Bandcamp"
    elif platform == "audiomack": target, label = f"https://audiomack.com/search/{query}", "Audiomack"
    elif platform == "anghami": target, label = query, "Anghami"
    else: return []
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target, download=False)
            entries = info.get("entries", []) if "entries" in info else ([info] if info else [])
            results = []
            for e in entries[:limit]:
                if not e: continue
                results.append({"id": str(e.get("id") or uuid.uuid4().hex[:10]), "title": e.get("title") or "بدون عنوان", "uploader": e.get("uploader") or e.get("artist") or "غير معروف", "duration": int(e.get("duration") or 0), "url": e.get("webpage_url") or e.get("url"), "thumbnail": e.get("thumbnail"), "source": label})
            return results
    except: return []

def perform_search_first_result(platform: str, query: str):
    res = perform_search_by_platform(platform, query, limit=1); return res[0] if res else None

class AnimatedMessage:
    def __init__(self, chat_id, message_id, base_text: str): self.chat_id, self.message_id, self.base_text = chat_id, message_id, base_text; self._running = False
    def start(self): self._running = True; threading.Thread(target=self._loop, daemon=True).start()
    def stop(self): self._running = False
    def _loop(self):
        i = 0
        while self._running:
            try: bot.edit_message_text(f"<b>{self.base_text}{'.' * (i % 3 + 1)}</b>", chat_id=self.chat_id, message_id=self.message_id, parse_mode="HTML")
            except: pass
            i += 1; time.sleep(1.2)

def start_animated_status(chat_id, text: str):
    try:
        msg = bot.send_message(chat_id, f"<b>{text}...</b>", parse_mode="HTML")
        if not msg: return None, None
        anim = AnimatedMessage(chat_id, msg.message_id, text); anim.start(); return msg.message_id, anim
    except: return None, None

def process_download(selected_result: dict, query: str, chat_id, user_id, status_mid=None) -> None:
    global active_downloads
    anim = AnimatedMessage(chat_id, status_mid, "Downloading") if status_mid else None
    if anim: anim.start()
    try:
        with slot_semaphore:
            with active_lock: active_downloads += 1
            prefix = f"{chat_id}_{int(time.time() * 1000)}"
            out_tmpl = os.path.join(DOWNLOAD_DIR, f"{prefix}.%(ext)s")
            with yt_dlp.YoutubeDL(build_ydl_opts(out_tmpl)) as ydl: ydl.download([selected_result["url"]])
            mp3_path = find_output_mp3(prefix)
            if not mp3_path: raise Exception("فشل التحميل.")
            st = load_state(); r = st.get("audio_rights", {})
            thumb_file = open(r.get("thumb_local_path"), "rb") if r.get("thumb_local_path") and os.path.exists(r.get("thumb_local_path")) else None
            if anim: anim.stop()
            try:
                with open(mp3_path, "rb") as f:
                    sent = bot.send_audio(chat_id, f, title=r.get("title"), performer=r.get("artist"), caption=r.get("description"), thumbnail=thumb_file, reply_markup=telebot.types.InlineKeyboardMarkup().add(telebot.types.InlineKeyboardButton("السورس", url=SOURCE_CHANNEL_URL)))
            finally:
                if thumb_file: thumb_file.close()
            safe_delete_message(chat_id, status_mid); cleanup_files(prefix); record_stat("downloads_ok")
    except Exception as e:
        if anim: anim.stop()
        safe_delete_message(chat_id, status_mid)
        bot.send_message(chat_id, f"<b>خطأ: {escape_html(str(e))}</b>", parse_mode="HTML"); record_stat("downloads_failed")
    finally:
        with active_lock: active_downloads -= 1

def cleanup_files(prefix: str) -> None:
    try:
        for f in os.listdir(DOWNLOAD_DIR):
            if f.startswith(prefix): os.remove(os.path.join(DOWNLOAD_DIR, f))
    except: pass

def build_results_view(session_id: str) -> tuple:
    sess = search_sessions.get(session_id)
    if not sess: return None, None
    results, page, query = sess["results"], sess["page"], sess["query"]
    start, end = page * 5, page * 5 + 5; items = results[start:end]; pages = max(1, math.ceil(len(results) / 5))
    lines = [f"<b>نتائج: {escape_html(query)}</b>\n<b>صفحة {page+1}/{pages}</b>\n"]
    for idx, r in enumerate(items, start=start+1): lines.append(f"<b>{idx}. {escape_html(r['title'])}</b>\n<i>{escape_html(r['uploader'])}</i>\n")
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    btns = [telebot.types.InlineKeyboardButton(f"تحميل {start+i+1}", callback_data=f"dlsess|{session_id}|{start+i}") for i in range(len(items))]
    for i in range(0, len(btns), 2): kb.row(*btns[i:i+2])
    nav = []
    if page > 0: nav.append(telebot.types.InlineKeyboardButton("السابق", callback_data=f"dlpage|{session_id}|{page-1}"))
    if page < pages - 1: nav.append(telebot.types.InlineKeyboardButton("التالي", callback_data=f"dlpage|{session_id}|{page+1}"))
    if nav: kb.row(*nav)
    kb.row(telebot.types.InlineKeyboardButton("إلغاء", callback_data=f"dlcancel|{session_id}"))
    return "\n".join(lines), kb
    # ================== 1. كولباكات عامة ==================
@bot.callback_query_handler(func=lambda c: c.data == "user|about")
def on_about(c):
    text = "<b>لمحة عن البوت</b>\n\nبوت تحميل أغاني من 5 منصات مختلفة، سريع ومجاني وبدون إعلانات."
    replace_with_new_message(c.message.chat.id, c.message.message_id, text, reply_markup=build_start_markup(c.from_user.id))
    bot.answer_callback_query(c.id)

@bot.callback_query_handler(func=lambda c: c.data == "user|guide")
def on_guide(c):
    text = "<b>دليل الاستخدام</b>\n\nأرسل: <code>يوت اسم الأغنية</code>\nأو أرسل رابطاً مباشراً.\n\nالمنصات المدعومة:\n• يوت / بحث / ساوند (SoundCloud)\n• ديلي (Dailymotion)\n• باند (Bandcamp)\n• اوديو (Audiomack)\n• انغامي (Anghami)\n\nللبث الصوتي: أرسل <code>/play اسم الأغنية</code>"
    replace_with_new_message(c.message.chat.id, c.message.message_id, text, reply_markup=build_start_markup(c.from_user.id))
    bot.answer_callback_query(c.id)

@bot.callback_query_handler(func=lambda c: c.data == "fsub_check|verify")
def on_force_sub_verify_callback(c):
    ok, missing = check_user_force_subscription(c.from_user.id)
    if ok:
        safe_delete_message(c.message.chat.id, c.message.message_id)
        send_configured_media_message(c.message.chat.id, "welcome", build_welcome_text(c.from_user), reply_markup=build_start_markup(c.from_user.id))
        bot.answer_callback_query(c.id, "تم التحقق")
    else:
        replace_with_new_message(c.message.chat.id, c.message.message_id, build_force_sub_prompt_text(c.from_user, missing), reply_markup=build_force_sub_prompt_markup(missing))
        bot.answer_callback_query(c.id, "لم تشترك بعد", show_alert=True)

@bot.callback_query_handler(func=lambda c: c.data.startswith("dlsess|"))
def on_download_session_callback(c):
    try: session_id, real_index = c.data.split("|")[1], int(c.data.split("|")[2])
    except: return bot.answer_callback_query(c.id, "Invalid request")
    sess = search_sessions.get(session_id)
    if not sess or sess["user_id"] != c.from_user.id: return bot.answer_callback_query(c.id, "انتهت الجلسة", show_alert=True)
    selected = sess["results"][real_index]; chat_id = c.message.chat.id
    safe_delete_message(chat_id, c.message.message_id)
    mid, _ = start_animated_status(chat_id, "Downloading")
    threading.Thread(target=process_download, args=(selected, sess["query"], chat_id, c.from_user.id, mid), daemon=True).start()
    bot.answer_callback_query(c.id, "Started")

@bot.callback_query_handler(func=lambda c: c.data.startswith("dlpage|"))
def on_download_page_callback(c):
    try: session_id, new_page = c.data.split("|")[1], int(c.data.split("|")[2])
    except: return bot.answer_callback_query(c.id)
    sess = search_sessions.get(session_id)
    if not sess or sess["user_id"] != c.from_user.id: return bot.answer_callback_query(c.id)
    sess["page"] = new_page; text, kb = build_results_view(session_id)
    if text:
        try: bot.edit_message_text(text, chat_id=c.message.chat.id, message_id=c.message.message_id, parse_mode="HTML", reply_markup=kb)
        except: pass
    bot.answer_callback_query(c.id)

@bot.callback_query_handler(func=lambda c: c.data.startswith("dlcancel|"))
def on_download_cancel_callback(c):
    safe_delete_message(c.message.chat.id, c.message.message_id)
    bot.answer_callback_query(c.id, "Cancelled")

# ================== 2. كولباكات السيشين ولوحة التحكم ==================
@bot.callback_query_handler(func=lambda c: c.data.startswith("session|"))
def on_session_callbacks(c):
    if not is_admin(c.from_user.id): return bot.answer_callback_query(c.id, "Admins only", show_alert=True)
    chat_id, mid, data = c.message.chat.id, c.message.message_id, c.data
    if data == "session|menu":
        pending_admin_actions.pop(c.from_user.id, None)
        replace_with_new_message(chat_id, mid, build_session_menu_text(), reply_markup=build_session_menu_markup())
    elif data == "session|add":
        pending_admin_actions[c.from_user.id] = {"step": "session_phone", "prompt_mid": mid}
        txt, kb = build_session_prompt("<b>أرسل رقم الهاتف بالصيغة الدولية (مثال: +9647701234567).</b>")
        replace_with_new_message(chat_id, mid, txt, reply_markup=kb)
    elif data == "session|delete":
        def _del(st): st["pyrogram_session"] = None
        mutate_state(_del); replace_with_new_message(chat_id, mid, build_session_menu_text(), reply_markup=build_session_menu_markup())
    bot.answer_callback_query(c.id)

@bot.callback_query_handler(func=lambda c: bool(c.data and c.data.startswith(("panel|", "fsub|", "media|", "rights|"))))
def on_admin_panel_callbacks(c):
    if not is_admin(c.from_user.id): return bot.answer_callback_query(c.id, "Admins only", show_alert=True)
    chat_id, mid, data = c.message.chat.id, c.message.message_id, c.data

    if data == "panel|home":
        pending_admin_actions.pop(c.from_user.id, None)
        replace_with_new_message(chat_id, mid, build_admin_dashboard_text(), reply_markup=build_admin_dashboard_markup())
    elif data == "panel|welcome":
        send_configured_media_message(chat_id, "welcome", build_welcome_text(c.from_user), reply_markup=build_start_markup(c.from_user.id))
        safe_delete_message(chat_id, mid)
    elif data == "rights|menu": replace_with_new_message(chat_id, mid, build_rights_menu_text(), reply_markup=build_rights_menu_markup())
    elif data.startswith("rights|edit|"):
        pending_admin_actions[c.from_user.id] = {"step": "rights_edit", "key": data.split("|")[2], "prompt_mid": mid}
        replace_with_new_message(chat_id, mid, "<b>أرسل القيمة الجديدة.</b>", reply_markup=build_session_menu_markup())
    elif data == "rights|thumb":
        pending_admin_actions[c.from_user.id] = {"step": "rights_thumb", "prompt_mid": mid}
        replace_with_new_message(chat_id, mid, "<b>أرسل صورة الغلاف.</b>", reply_markup=build_session_menu_markup())
    elif data == "rights|clear_thumb":
        def _clr(st): st["audio_rights"]["thumb_file_id"] = None; st["audio_rights"]["thumb_local_path"] = None
        mutate_state(_clr); replace_with_new_message(chat_id, mid, build_rights_menu_text(), reply_markup=build_rights_menu_markup())
    elif data == "media|menu": replace_with_new_message(chat_id, mid, build_media_menu_text(), reply_markup=build_media_menu_markup())
    elif data.startswith("media|target|"):
        target_key = data.split("|")[2]; replace_with_new_message(chat_id, mid, build_media_type_choice_text(target_key), reply_markup=build_media_type_choice_markup(target_key))
    elif data.startswith("media|settype|"):
        _, _, target_key, m_type = data.split("|")
        pending_admin_actions[c.from_user.id] = {"step": "media_upload", "target_key": target_key, "media_type": m_type, "prompt_mid": mid}
        replace_with_new_message(chat_id, mid, build_media_upload_wait_text(target_key, m_type), reply_markup=build_media_upload_wait_markup(target_key))
    elif data == "fsub|menu": replace_with_new_message(chat_id, mid, build_force_menu_text(), reply_markup=build_force_menu_markup())
    elif data == "fsub|add_ask":
        pending_admin_actions[c.from_user.id] = {"step": "fsub_add", "prompt_mid": mid}
        replace_with_new_message(chat_id, mid, build_force_add_prompt_text(), reply_markup=build_force_add_prompt_markup())
    elif data.startswith("fsub|view|"):
        idx = int(data.split("|")[2]); channels = get_active_force_channels()
        if 0 <= idx < len(channels):
            ch = channels[idx]; kb = telebot.types.InlineKeyboardMarkup(row_width=1)
            if ch.get("url"): kb.add(telebot.types.InlineKeyboardButton("دخول", url=ch["url"]))
            kb.add(telebot.types.InlineKeyboardButton("حذف", callback_data=f"fsub|del_now|{idx}"), telebot.types.InlineKeyboardButton("رجوع", callback_data="fsub|menu"))
            replace_with_new_message(chat_id, mid, f"<b>اسم القناة: {escape_html(ch.get('title'))}</b>", reply_markup=kb)
    elif data.startswith("fsub|del_now|"):
        idx = int(data.split("|")[2])
        def _rm(st):
            chs = list(st.get("force_channels", [])); chs.pop(idx) if 0 <= idx < len(chs) else None; st["force_channels"] = chs
        mutate_state(_rm); replace_with_new_message(chat_id, mid, build_force_menu_text(), reply_markup=build_force_menu_markup())
    bot.answer_callback_query(c.id)

# ================== 3. مدخلات المطور ==================
def handle_pending_admin_input(m) -> bool:
    uid = m.from_user.id if m.from_user else None
    if not uid or not is_admin(uid): return False
    state_act = pending_admin_actions.get(uid)
    if not state_act: return False
    step, prompt_mid, chat_id = state_act.get("step"), state_act.get("prompt_mid"), m.chat.id
    safe_delete_message(chat_id, m.message_id)

    if step == "session_phone":
        phone = m.text.strip(); client = Client(f"session_{uid}", api_id=API_ID, api_hash=API_HASH, in_memory=True)
        try:
            client.connect(); sent_code = client.send_code(phone); user_sessions[uid] = {"client": client, "phone": phone, "phone_code_hash": sent_code.phone_code_hash}
            pending_admin_actions[uid]["step"] = "session_code"
            replace_with_new_message(chat_id, prompt_mid, "<b>أرسل كود التحقق.</b>", reply_markup=build_session_menu_markup())
        except Exception as e:
            replace_with_new_message(chat_id, prompt_mid, f"<b>خطأ:</b> {escape_html(str(e))}", reply_markup=build_session_menu_markup()); pending_admin_actions.pop(uid, None)
        return True

    if step == "session_code":
        sess_data = user_sessions.get(uid)
        if sess_data:
            try:
                sess_data["client"].sign_in(sess_data["phone"], sess_data["phone_code_hash"], m.text.strip())
                def _save(st): st["pyrogram_session"] = sess_data["client"].export_session_string()
                mutate_state(_save); sess_data["client"].disconnect(); user_sessions.pop(uid, None); pending_admin_actions.pop(uid, None)
                replace_with_new_message(chat_id, prompt_mid, "<b>تم الربط بنجاح!</b>", reply_markup=build_session_menu_markup())
            except SessionPasswordNeeded:
                pending_admin_actions[uid]["step"] = "session_password"
                replace_with_new_message(chat_id, prompt_mid, "<b>أرسل كلمة مرور 2FA.</b>", reply_markup=build_session_menu_markup())
            except Exception as e:
                replace_with_new_message(chat_id, prompt_mid, f"<b>خطأ:</b> {escape_html(str(e))}", reply_markup=build_session_menu_markup()); pending_admin_actions.pop(uid, None)
        return True

    if step == "session_password":
        sess_data = user_sessions.get(uid)
        if sess_data:
            try:
                sess_data["client"].check_password(m.text.strip())
                def _save(st): st["pyrogram_session"] = sess_data["client"].export_session_string()
                mutate_state(_save); sess_data["client"].disconnect(); user_sessions.pop(uid, None); pending_admin_actions.pop(uid, None)
                replace_with_new_message(chat_id, prompt_mid, "<b>تم الربط بنجاح!</b>", reply_markup=build_session_menu_markup())
            except Exception as e:
                replace_with_new_message(chat_id, prompt_mid, f"<b>خطأ:</b> {escape_html(str(e))}", reply_markup=build_session_menu_markup()); pending_admin_actions.pop(uid, None)
        return True

    if step == "rights_edit":
        def _save(st): st["audio_rights"][state_act["key"]] = m.text.strip()[:128]
        mutate_state(_save); pending_admin_actions.pop(uid, None); replace_with_new_message(chat_id, prompt_mid, build_rights_menu_text(), reply_markup=build_rights_menu_markup()); return True

    if step == "rights_thumb" and m.content_type == "photo" and m.photo:
        file_info = bot.get_file(m.photo[-1].file_id); downloaded = bot.download_file(file_info.file_path)
        p = os.path.join(DOWNLOAD_DIR, "custom_audio_thumb.jpg")
        with open(p, "wb") as f: f.write(downloaded)
        def _save(st): st["audio_rights"]["thumb_file_id"] = m.photo[-1].file_id; st["audio_rights"]["thumb_local_path"] = p
        mutate_state(_save); pending_admin_actions.pop(uid, None); replace_with_new_message(chat_id, prompt_mid, build_rights_menu_text(), reply_markup=build_rights_menu_markup()); return True

    if step == "media_upload":
        detected, file_id = None, None
        if m.content_type == "video" and m.video: detected, file_id = "video", m.video.file_id
        elif m.content_type == "photo" and m.photo: detected, file_id = "photo", m.photo[-1].file_id
        elif m.content_type == "animation" and m.animation: detected, file_id = "animation", m.animation.file_id
        if detected == state_act["media_type"]:
            def _save(st): st["media"][state_act["target_key"]] = {"type": detected, "file_id": file_id}
            mutate_state(_save); pending_admin_actions.pop(uid, None); replace_with_new_message(chat_id, prompt_mid, build_media_type_choice_text(state_act["target_key"]), reply_markup=build_media_type_choice_markup(state_act["target_key"]))
        return True

    if step == "fsub_add":
        try:
            chat = bot.get_chat(m.text.strip())
            new_entry = {"query_ref": str(chat.id), "chat_id": chat.id, "title": chat.title, "url": f"https://t.me/{chat.username}" if chat.username else None}
            def _add(st):
                chs = list(st.get("force_channels", [])); chs.append(new_entry); st["force_channels"] = chs
            mutate_state(_add); pending_admin_actions.pop(uid, None); replace_with_new_message(chat_id, prompt_mid, build_force_menu_text(), reply_markup=build_force_menu_markup())
        except: replace_with_new_message(chat_id, prompt_mid, "<b>تعذّر جلب القناة.</b>", reply_markup=build_force_add_prompt_markup())
        return True
    return False

# ================== 4. البث الصوتي ==================
async def _async_join_and_play(chat_id, mp3_path):
    global pytgcalls_instance
    if not pytgcalls_instance: return
    try: await pytgcalls_instance.join_group_call(chat_id, AudioPiped(mp3_path))
    except Exception as e: log_error("_async_join_and_play", e)

def build_voice_chat_card(title, artist, duration, status="جاري البث"):
    divider = "ـــــــــــــــــــــــــــــــــــــــــــــــــــــــ"
    text = f"<b>YTX | البث الصوتي</b>\n<b>الحالة:</b> <code>{status}</code>\n{divider}\n<b>الأغنية:</b> {escape_html(title)}\n<b>الفنان:</b> {escape_html(artist)}\n<b>المدة:</b> <code>{format_duration(duration)}</code>\n{divider}\n<b>السورس:</b> @{SOURCE_CHANNEL_USERNAME}"
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("إيقاف", callback_data="vc|stop"), telebot.types.InlineKeyboardButton("السورس", url=SOURCE_CHANNEL_URL))
    return text, kb

@bot.message_handler(commands=["play", "تشغيل"])
def play_voice_chat(m):
    if not is_admin(m.from_user.id): return
    chat_id = m.chat.id; safe_delete_message(chat_id, m.message_id)
    if not load_state().get("pyrogram_session"): return bot.send_message(chat_id, "<b>لم يتم ربط السيشين.</b>", parse_mode="HTML")

    if m.reply_to_message:
        replied = m.reply_to_message; file_id, title, artist, duration = None, "ملف", "المبرمج", 0
        if replied.audio: file_id, title, artist, duration = replied.audio.file_id, replied.audio.title or title, replied.audio.performer or artist, replied.audio.duration or 0
        elif replied.voice: file_id, title, duration = replied.voice.file_id, "رسالة صوتية", replied.voice.duration or 0
        elif replied.document: file_id = replied.document.file_id
        elif replied.video: file_id = replied.video.file_id
        if file_id:
            mid, anim = start_animated_status(chat_id, "Preparing")
            def _stream():
                file_info = bot.get_file(file_id); downloaded = bot.download_file(file_info.file_path)
                p = os.path.join(DOWNLOAD_DIR, f"vc_{uuid.uuid4().hex[:8]}.mp3")
                with open(p, "wb") as f: f.write(downloaded)
                if anim: anim.stop()
                txt, kb = build_voice_chat_card(title, artist, duration, "جاري الاتصال...")
                send_configured_media_message(chat_id, "voice_chat", txt, reply_markup=kb); safe_delete_message(chat_id, mid)
                if assistant_client and pytgcalls_instance: asyncio.run_coroutine_threadsafe(_async_join_and_play(chat_id, p), assistant_client.loop)
            threading.Thread(target=_stream, daemon=True).start(); return

    query = m.text.split(maxsplit=1)[1].strip() if len(m.text.split()) > 1 else ""
    if not query: return bot.reply_to(m, "<b>الاستخدام:</b> <code>/play اسم الأغنية</code> أو قم بالرد على ملف صوتي.", parse_mode="HTML")
    mid, anim = start_animated_status(chat_id, "Searching")
    def _worker():
        res = perform_search_by_platform("soundcloud", query, 1)
        if not res: 
            if anim: anim.stop()
            bot.edit_message_text("<b>لم يتم العثور.</b>", chat_id=chat_id, message_id=mid, parse_mode="HTML"); return
        sel = res[0]
        if anim: anim.stop()
        bot.edit_message_text("<b>Downloading...</b>", chat_id=chat_id, message_id=mid, parse_mode="HTML")
        p = os.path.join(DOWNLOAD_DIR, f"vc_{chat_id}_{int(time.time())}.%(ext)s")
        with yt_dlp.YoutubeDL(build_ydl_opts(p)) as ydl: ydl.download([sel["url"]])
        mp3 = find_output_mp3(f"vc_{chat_id}")
        if not mp3: return bot.edit_message_text("<b>فشل التحميل.</b>", chat_id=chat_id, message_id=mid, parse_mode="HTML")
        txt, kb = build_voice_chat_card(sel["title"], sel["uploader"], sel["duration"], "جاري الاتصال...")
        send_configured_media_message(chat_id, "voice_chat", txt, reply_markup=kb); safe_delete_message(chat_id, mid)
        if assistant_client and pytgcalls_instance: asyncio.run_coroutine_threadsafe(_async_join_and_play(chat_id, mp3), assistant_client.loop)
    threading.Thread(target=_worker, daemon=True).start()

@bot.callback_query_handler(func=lambda c: c.data.startswith("vc|"))
def on_vc_control(c):
    if not is_admin(c.from_user.id): return bot.answer_callback_query(c.id, "Admins only", show_alert=True)
    chat_id = c.message.chat.id
    if c.data == "vc|stop" and assistant_client and pytgcalls_instance:
        try: asyncio.run_coroutine_threadsafe(pytgcalls_instance.leave_group_call(chat_id), assistant_client.loop)
        except: pass
        safe_delete_message(chat_id, c.message.message_id); bot.answer_callback_query(c.id, "Stopped")
    else: bot.answer_callback_query(c.id, "Not supported")

# ================== 5. التشغيل ==================
def init_voice_chat():
    global assistant_client, pytgcalls_instance
    if not VOICE_SUPPORT: return
    sess = load_state().get("pyrogram_session")
    if not sess: return
    try:
        assistant_client = Client("assistant", api_id=API_ID, api_hash=API_HASH, session_string=sess, in_memory=True)
        pytgcalls_instance = PyTgCalls(assistant_client); assistant_client.start(); pytgcalls_instance.start()
    except Exception as e: log_error("init_voice_chat", e)

@bot.message_handler(content_types=["text", "photo", "video", "animation", "audio", "voice", "document"], func=lambda m: True)
def handle_all_messages(m):
    user = m.from_user; uid = user.id if user else None
    track_user_and_chat(user, m.chat)
    if uid and is_admin(uid) and m.chat.type == "private" and handle_pending_admin_input(m): return
    if m.content_type != "text" or not m.text or m.text.startswith("/"): return
    parsed = parse_user_request(m.text)
    if not parsed or not uid: return
    platform, query = parsed; record_stat("interactions")
    subscribed, missing = check_user_force_subscription(uid)
    if not subscribed:
        safe_delete_message(m.chat.id, m.message_id)
        send_configured_media_message(m.chat.id, "force_sub", build_force_sub_prompt_text(user, missing), reply_markup=build_force_sub_prompt_markup(missing)); return
    safe_delete_message(m.chat.id, m.message_id)
    if m.chat.type == "private":
        mid, anim = start_animated_status(m.chat.id, "Searching")
        def _search():
            results = perform_search_by_platform(platform, query, MAX_TOTAL_RESULTS)
            if anim: anim.stop()
            if not results: return bot.edit_message_text("<b>No results.</b>", chat_id=m.chat.id, message_id=mid, parse_mode="HTML")
            sid = uuid.uuid4().hex[:12]; search_sessions[sid] = {"results": results, "page": 0, "query": query, "platform": platform, "user_id": uid}
            txt, kb = build_results_view(sid); bot.edit_message_text(txt, chat_id=m.chat.id, message_id=mid, parse_mode="HTML", reply_markup=kb)
        threading.Thread(target=_search, daemon=True).start(); return
    mid, anim = start_animated_status(m.chat.id, "Downloading")
    def _group():
        first = perform_search_first_result(platform, query)
        if anim: anim.stop()
        if not first: return bot.edit_message_text("<b>No results.</b>", chat_id=m.chat.id, message_id=mid, parse_mode="HTML")
        process_download(first, query, m.chat.id, uid, mid)
    threading.Thread(target=_group, daemon=True).start()

@bot.message_handler(commands=["start"])
def start(m):
    track_user_and_chat(m.from_user, m.chat)
    if m.chat.type == "private": safe_delete_message(m.chat.id, m.message_id)
    send_configured_media_message(m.chat.id, "welcome", build_welcome_text(m.from_user), reply_markup=build_start_markup(m.from_user.id))

@bot.message_handler(commands=["stop", "إيقاف"])
def stop_voice_chat(m):
    if not is_admin(m.from_user.id): return
    if assistant_client and pytgcalls_instance:
        try: asyncio.run_coroutine_threadsafe(pytgcalls_instance.leave_group_call(m.chat.id), assistant_client.loop)
        except: pass
    bot.reply_to(m, "<b>تم إيقاف البث.</b>", parse_mode="HTML")

if __name__ == "__main__":
    init_voice_chat()
    while True:
        try: bot.infinity_polling(skip_pending=True, timeout=25, long_polling_timeout=20)
        except Exception as e: log_error("infinity_polling", e); time.sleep(5)
