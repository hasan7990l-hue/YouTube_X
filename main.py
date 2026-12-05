import os
import re
import json
import time
import uuid
import asyncio
import threading
import traceback
import math
import telebot
import yt_dlp

# محاولة استيراد مكتبات البث الصوتي مع إصلاح مشكلة Event Loop
VOICE_SUPPORT = False
try:
    from pyrogram import Client
    from pyrogram.errors import SessionPasswordNeeded
    from pytgcalls import PyTgCalls
    from pytgcalls.types.input_stream import AudioPiped
    VOICE_SUPPORT = True
except ImportError:
    pass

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
STATE_FILE = "bot_state.json"
DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

MAX_CONCURRENT = 3
AUDIO_BITRATE = "192"
RESULTS_PER_PAGE = 5
MAX_TOTAL_RESULTS = 20

bot = telebot.TeleBot(TOKEN)
slot_semaphore = threading.Semaphore(MAX_CONCURRENT)
state_lock = threading.Lock()
active_lock = threading.Lock()

active_downloads = 0
pending_admin_actions = {}
search_sessions = {}
user_sessions = {} 

assistant_client = None
pytgcalls_instance = None

# ================== السجل ==================
def log_error(context: str, err, include_trace: bool = False) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    detail = "".join(traceback.format_exception(type(err), err, err.__traceback__)) if include_trace else str(err)
    try:
        with open("error.log", "a", encoding="utf-8") as f: f.write(f"[{timestamp}] [{context}] {detail}\n{'-'*40}\n")
    except: pass

# ================== الحالة (State) ==================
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
        "stats": {"downloads_ok": 0, "downloads_failed": 0},
        "users": {},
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

def is_admin(user_id) -> bool: return bool(user_id and user_id in ADMIN_IDS)
def escape_html(text) -> str: return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") if text else ""
def format_duration(seconds) -> str:
    if not seconds or int(seconds) <= 0: return "00:00"
    mins, secs = divmod(int(seconds), 60); return f"{mins:02d}:{secs:02d}"

def safe_delete_message(chat_id, mid):
    if not chat_id or not mid: return
    try: bot.delete_message(chat_id, mid)
    except: pass

def replace_with_new_message(chat_id, old_mid, text, reply_markup=None):
    if old_mid: safe_delete_message(chat_id, old_mid)
    try: return bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)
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

# ================== الأزرار الأساسية ==================
def build_welcome_text(user):
    return f"<b>أهلاً بك {escape_html(user.first_name)} في بوت التحميل</b>\n\n<b>يدعم 5 منصات: SoundCloud, Dailymotion, Bandcamp, Audiomack, Anghami.</b>\n\n<b>للبث الصوتي:</b> <code>/play اسم الأغنية</code>"

def build_start_markup(user_id):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("لمحة عن البوت", callback_data="user|about"), 
           telebot.types.InlineKeyboardButton("دليل الاستخدام", callback_data="user|guide"))
    kb.add(telebot.types.InlineKeyboardButton("السورس", url=SOURCE_CHANNEL_URL))
    if is_admin(user_id): 
        kb.add(telebot.types.InlineKeyboardButton("لوحة التحكم", callback_data="panel|home"))
    return kb

# ================== لوحة التحكم (كاملة) ==================
def build_admin_dashboard_text() -> str:
    st = load_state(); sess = "متصل" if st.get("pyrogram_session") else "غير متصل"
    return f"<b>لوحة التحكم</b>\n\n<b>• حالة السيشين: <code>{sess}</code></b>\n<b>• المستخدمون: <code>{len(st.get('users', {}))}</code></b>"

def build_admin_dashboard_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=2)
    kb.add(telebot.types.InlineKeyboardButton("ربط السيشين", callback_data="session|menu"), telebot.types.InlineKeyboardButton("الاشتراك الإجباري", callback_data="fsub|menu"))
    kb.add(telebot.types.InlineKeyboardButton("الوسائط", callback_data="media|menu"), telebot.types.InlineKeyboardButton("الحقوق", callback_data="rights|menu"))
    kb.add(telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|welcome"))
    return kb
    # ================== 1. الوسائط والحقوق ==================
MEDIA_TARGETS = {"welcome": "الترحيب", "force_sub": "الاشتراك", "download_alert": "التنبيهات", "voice_chat": "الاتصال الصوتي"}
def media_type_label(m_type) -> str: return {"video": "فيديو", "photo": "صورة", "animation": "متحركة"}.get(m_type or "", "نص فقط")

def build_media_menu_text() -> str:
    st = load_state(); m = st.get("media", {})
    return f"<b>إعدادات الوسائط</b>\n\n<b>• الترحيب: <code>{media_type_label(m.get('welcome', {}).get('type'))}</code></b>\n<b>• الاشتراك: <code>{media_type_label(m.get('force_sub', {}).get('type'))}</code></b>\n<b>• التنبيهات: <code>{media_type_label(m.get('download_alert', {}).get('type'))}</code></b>\n<b>• الاتصال الصوتي: <code>{media_type_label(m.get('voice_chat', {}).get('type'))}</code></b>"

def build_media_menu_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("الترحيب", callback_data="media|target|welcome"), telebot.types.InlineKeyboardButton("الاشتراك", callback_data="media|target|force_sub"), telebot.types.InlineKeyboardButton("التنبيهات", callback_data="media|target|download_alert"), telebot.types.InlineKeyboardButton("الاتصال الصوتي", callback_data="media|target|voice_chat"), telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
    return kb

def build_media_type_choice_text(target_key: str) -> str:
    st = load_state(); curr = st.get("media", {}).get(target_key, {})
    return f"<b>تعيين: {escape_html(MEDIA_TARGETS.get(target_key, target_key))}</b>\n\nالحالة: <code>{media_type_label(curr.get('type'))}</code>"

def build_media_type_choice_markup(target_key: str):
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("فيديو", callback_data=f"media|settype|{target_key}|video"), telebot.types.InlineKeyboardButton("صورة", callback_data=f"media|settype|{target_key}|photo"), telebot.types.InlineKeyboardButton("متحركة", callback_data=f"media|settype|{target_key}|animation"), telebot.types.InlineKeyboardButton("إزالة", callback_data=f"media|clear|{target_key}"), telebot.types.InlineKeyboardButton("رجوع", callback_data="media|menu"))
    return kb

def build_media_upload_wait_text(target_key: str, m_type: str) -> str: return f"<b>رفع {media_type_label(m_type)}</b>\n\nأرسل الملف الآن."
def build_media_upload_wait_markup(target_key: str):
    kb = telebot.types.InlineKeyboardMarkup(row_width=2); kb.add(telebot.types.InlineKeyboardButton("إلغاء", callback_data=f"media|target|{target_key}"), telebot.types.InlineKeyboardButton("رجوع", callback_data="media|menu")); return kb

def build_rights_menu_text() -> str:
    st = load_state(); r = st.get("audio_rights", {})
    return f"<b>حقوق الملف</b>\n\n<b>• الفنان: <code>{escape_html(r.get('artist'))}</code></b>\n<b>• الملف: <code>{escape_html(r.get('title'))}</code></b>\n<b>• الوصف: <code>{escape_html(r.get('description'))}</code></b>\n<b>• الصورة: <code>{'مضبوطة' if r.get('thumb_file_id') else 'غير مضبوطة'}</code></b>"

def build_rights_menu_markup():
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(telebot.types.InlineKeyboardButton("اسم الفنان", callback_data="rights|edit|artist"), telebot.types.InlineKeyboardButton("اسم الملف", callback_data="rights|edit|title"), telebot.types.InlineKeyboardButton("الوصف", callback_data="rights|edit|description"), telebot.types.InlineKeyboardButton("تعيين صورة", callback_data="rights|thumb"), telebot.types.InlineKeyboardButton("حذف الصورة", callback_data="rights|clear_thumb"), telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
    return kb

# ================== 2. الاشتراك الإجباري ==================
def get_active_force_channels() -> list: return list(load_state().get("force_channels", []))[:MAX_FORCE_CHANNELS]
def check_user_force_subscription(user_id: int):
    if is_admin(user_id): return True, []
    channels = get_active_force_channels(); missing = []
    for ch in channels:
        try:
            member = bot.get_chat_member(ch.get("query_ref"), user_id)
            if getattr(member, "status", "") not in ("member", "administrator", "creator"): missing.append(ch)
        except: missing.append(ch)
    return (len(missing) == 0), missing

def build_force_menu_text() -> str:
    channels = get_active_force_channels(); lines = ["<b>الاشتراك الإجباري</b>\n", f"<b>المضاف: {len(channels)}/{MAX_FORCE_CHANNELS}</b>\n"]
    for idx, ch in enumerate(channels): lines.append(f"<b>{idx+1}. {escape_html(ch.get('title'))}</b>")
    return "\n".join(lines)

def build_force_menu_markup():
    channels = get_active_force_channels(); kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    if len(channels) < MAX_FORCE_CHANNELS: kb.add(telebot.types.InlineKeyboardButton("إضافة قناة", callback_data="fsub|add_ask"))
    for idx, ch in enumerate(channels): kb.add(telebot.types.InlineKeyboardButton(f"{idx+1} - {ch.get('title')}", callback_data=f"fsub|view|{idx}"))
    kb.add(telebot.types.InlineKeyboardButton("رجوع", callback_data="panel|home"))
    return kb

def build_force_sub_prompt_text(user, missing_channels: list) -> str:
    lines = [f"<b>عذراً {escape_html(user.first_name)}، اشترك أولاً:</b>\n"]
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

# ================== 3. محرك البحث والتحميل ==================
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
    return None

def perform_search_by_platform(platform: str, query: str, limit: int = 20) -> list:
    ydl_opts = {"quiet": True, "no_warnings": True, "extract_flat": True}
    target = f"scsearch{limit}:{query}" if platform == "soundcloud" else f"dmsearch{limit}:{query}" if platform == "dailymotion" else f"bandcampsearch{limit}:{query}" if platform == "bandcamp" else f"https://audiomack.com/search/{query}" if platform == "audiomack" else query
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target, download=False)
            entries = info.get("entries", []) if "entries" in info else ([info] if info else [])
            return [{"id": str(e.get("id")), "title": e.get("title") or "بدون عنوان", "uploader": e.get("uploader") or "غير معروف", "duration": int(e.get("duration") or 0), "url": e.get("webpage_url") or e.get("url")} for e in entries[:limit] if e]
    except: return []

def process_download(selected: dict, chat_id: int, status_mid: int):
    try:
        with active_lock: active_downloads += 1
        prefix = f"{chat_id}_{int(time.time())}"
        out_tmpl = os.path.join(DOWNLOAD_DIR, f"{prefix}.%(ext)s")
        with yt_dlp.YoutubeDL(build_ydl_opts(out_tmpl)) as ydl: ydl.download([selected["url"]])
        mp3 = find_output_mp3(prefix)
        if mp3:
            st = load_state(); r = st.get("audio_rights", {})
            thumb = open(r.get("thumb_local_path"), "rb") if r.get("thumb_local_path") and os.path.exists(r.get("thumb_local_path")) else None
            with open(mp3, "rb") as f: bot.send_audio(chat_id, f, title=r.get("title"), performer=r.get("artist"), caption=r.get("description"), thumbnail=thumb)
            if thumb: thumb.close()
            safe_delete_message(chat_id, status_mid); os.remove(mp3); record_stat("downloads_ok")
    except Exception as e:
        safe_delete_message(chat_id, status_mid); record_stat("downloads_failed"); log_error("download", e)
    finally:
        with active_lock: active_downloads -= 1

def build_results_view(session_id: str, page: int = 0) -> tuple:
    sess = search_sessions.get(session_id)
    if not sess: return None, None
    results = sess["results"]; start, end = page * 5, page * 5 + 5; items = results[start:end]
    text = f"<b>النتائج (صفحة {page+1})</b>\n\n"
    for i, r in enumerate(items): text += f"<b>{start+i+1}. {escape_html(r['title'])}</b>\n"
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    for i, r in enumerate(items): kb.add(telebot.types.InlineKeyboardButton(f"تحميل {start+i+1}", callback_data=f"dl|{session_id}|{start+i}"))
    if page > 0: kb.add(telebot.types.InlineKeyboardButton("السابق", callback_data=f"page|{session_id}|{page-1}"))
    if end < len(results): kb.add(telebot.types.InlineKeyboardButton("التالي", callback_data=f"page|{session_id}|{page+1}"))
    return text, kb
    # ================== الكولباكات العامة ==================
@bot.callback_query_handler(func=lambda c: c.data.startswith("user|") or c.data.startswith("panel|") or c.data.startswith("media|") or c.data.startswith("rights|") or c.data.startswith("fsub|") or c.data.startswith("session|"))
def on_all_callbacks(c):
    if not is_admin(c.from_user.id) and c.data.startswith(("panel|", "media|", "rights|", "fsub|", "session|")): return bot.answer_callback_query(c.id, "للمبرمج فقط", show_alert=True)
    chat_id, mid, data = c.message.chat.id, c.message.message_id, c.data
    if data == "user|about": replace_with_new_message(chat_id, mid, "<b>لمحة</b>\n\nبوت تحميل من 5 منصات.", reply_markup=build_start_markup(c.from_user.id))
    elif data == "user|guide": replace_with_new_message(chat_id, mid, "<b>دليل</b>\n\nأرسل: يوت [اسم].", reply_markup=build_start_markup(c.from_user.id))
    elif data == "panel|home": replace_with_new_message(chat_id, mid, build_admin_dashboard_text(), reply_markup=build_admin_dashboard_markup())
    elif data == "panel|welcome": send_configured_media_message(chat_id, "welcome", build_welcome_text(c.from_user), reply_markup=build_start_markup(c.from_user.id)); safe_delete_message(chat_id, mid)
    elif data == "media|menu": replace_with_new_message(chat_id, mid, build_media_menu_text(), reply_markup=build_media_menu_markup())
    elif data.startswith("media|target|"): replace_with_new_message(chat_id, mid, build_media_type_choice_text(data.split("|")[2]), reply_markup=build_media_type_choice_markup(data.split("|")[2]))
    elif data == "rights|menu": replace_with_new_message(chat_id, mid, build_rights_menu_text(), reply_markup=build_rights_menu_markup())
    elif data.startswith("rights|edit|"): pending_admin_actions[c.from_user.id] = {"step": "rights_edit", "key": data.split("|")[2], "prompt_mid": mid}; replace_with_new_message(chat_id, mid, "<b>أرسل القيمة الجديدة.</b>")
    elif data == "rights|thumb": pending_admin_actions[c.from_user.id] = {"step": "rights_thumb", "prompt_mid": mid}; replace_with_new_message(chat_id, mid, "<b>أرسل صورة الغلاف.</b>")
    elif data == "fsub|menu": replace_with_new_message(chat_id, mid, build_force_menu_text(), reply_markup=build_force_menu_markup())
    elif data == "fsub|add_ask": pending_admin_actions[c.from_user.id] = {"step": "fsub_add", "prompt_mid": mid}; replace_with_new_message(chat_id, mid, build_force_add_prompt_text(), reply_markup=build_force_add_prompt_markup())
    elif data == "session|menu": replace_with_new_message(chat_id, mid, build_session_menu_text(), reply_markup=build_session_menu_markup())
    elif data == "session|add": pending_admin_actions[c.from_user.id] = {"step": "session_phone", "prompt_mid": mid}; replace_with_new_message(chat_id, mid, "<b>أرسل رقم الهاتف بالصيغة الدولية.</b>")
    bot.answer_callback_query(c.id)

# ================== مدخلات المطور ==================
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
            pending_admin_actions[uid]["step"] = "session_code"; replace_with_new_message(chat_id, prompt_mid, "<b>أرسل كود التحقق.</b>")
        except Exception as e: replace_with_new_message(chat_id, prompt_mid, f"<b>خطأ:</b> {escape_html(str(e))}"); pending_admin_actions.pop(uid, None)
        return True
    if step == "session_code":
        sess_data = user_sessions.get(uid)
        if sess_data:
            try:
                sess_data["client"].sign_in(sess_data["phone"], sess_data["phone_code_hash"], m.text.strip())
                def _save(st): st["pyrogram_session"] = sess_data["client"].export_session_string()
                mutate_state(_save); sess_data["client"].disconnect(); user_sessions.pop(uid, None); pending_admin_actions.pop(uid, None)
                replace_with_new_message(chat_id, prompt_mid, "<b>تم الربط بنجاح!</b>", reply_markup=build_admin_dashboard_markup())
            except SessionPasswordNeeded:
                pending_admin_actions[uid]["step"] = "session_password"; replace_with_new_message(chat_id, prompt_mid, "<b>أرسل كلمة مرور 2FA.</b>")
            except Exception as e: replace_with_new_message(chat_id, prompt_mid, f"<b>خطأ:</b> {escape_html(str(e))}"); pending_admin_actions.pop(uid, None)
        return True
    if step == "rights_edit":
        def _save(st): st["audio_rights"][state_act["key"]] = m.text.strip()[:128]
        mutate_state(_save); pending_admin_actions.pop(uid, None); replace_with_new_message(chat_id, prompt_mid, build_rights_menu_text(), reply_markup=build_rights_menu_markup()); return True
    if step == "rights_thumb" and m.content_type == "photo":
        file_info = bot.get_file(m.photo[-1].file_id); downloaded = bot.download_file(file_info.file_path)
        p = os.path.join(DOWNLOAD_DIR, "custom_audio_thumb.jpg")
        with open(p, "wb") as f: f.write(downloaded)
        def _save(st): st["audio_rights"]["thumb_file_id"] = m.photo[-1].file_id; st["audio_rights"]["thumb_local_path"] = p
        mutate_state(_save); pending_admin_actions.pop(uid, None); replace_with_new_message(chat_id, prompt_mid, build_rights_menu_text(), reply_markup=build_rights_menu_markup()); return True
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

# ================== أوامر البوت العامة ==================
@bot.message_handler(commands=['start'])
def send_welcome(message):
    safe_delete_message(message.chat.id, message.message_id)
    bot.send_message(message.chat.id, build_welcome_text(message.from_user), parse_mode="HTML", reply_markup=build_start_markup(message.from_user.id))

@bot.message_handler(content_types=["text"])
def handle_messages(m):
    user = m.from_user; uid = user.id if user else None
    if uid and is_admin(uid) and m.chat.type == "private" and handle_pending_admin_input(m): return
    if m.text.startswith("/"): return
    parsed = parse_user_request(m.text)
    if not parsed: return
    platform, query = parsed
    safe_delete_message(m.chat.id, m.message_id)
    status_msg = bot.send_message(m.chat.id, "<b>جارٍ البحث...</b>", parse_mode="HTML")
    def _search():
        res = perform_search_by_platform(platform, query)
        if not res:
            bot.edit_message_text("<b>لا توجد نتائج.</b>", chat_id=m.chat.id, message_id=status_msg.message_id, parse_mode="HTML"); return
        sid = uuid.uuid4().hex[:8]; search_sessions[sid] = {"results": res, "user_id": uid}
        text, kb = build_results_view(sid, 0)
        bot.edit_message_text(text, chat_id=m.chat.id, message_id=status_msg.message_id, reply_markup=kb, parse_mode="HTML")
    threading.Thread(target=_search).start()

@bot.callback_query_handler(func=lambda c: c.data.startswith("dl|") or c.data.startswith("page|"))
def on_download_or_page(c):
    parts = c.data.split("|")
    if parts[0] == "dl":
        sess = search_sessions.get(parts[1])
        if sess:
            bot.answer_callback_query(c.id, "بدأ التحميل..."); safe_delete_message(c.message.chat.id, c.message.message_id)
            status = bot.send_message(c.message.chat.id, "<b>جارٍ التحميل...</b>", parse_mode="HTML")
            threading.Thread(target=process_download, args=(sess["results"][int(parts[2])], c.message.chat.id, status.message_id)).start()
    elif parts[0] == "page":
        text, kb = build_results_view(parts[1], int(parts[2]))
        if text: bot.edit_message_text(text, chat_id=c.message.chat.id, message_id=c.message.message_id, reply_markup=kb, parse_mode="HTML")
        bot.answer_callback_query(c.id)

# ================== تشغيل البوت ==================
if __name__ == "__main__":
    print("Bot Started Successfully!")
    while True:
        try: bot.infinity_polling(skip_pending=True, timeout=25)
        except Exception as e: print(f"Error: {e}"); time.sleep(5)
