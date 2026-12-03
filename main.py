import os
import re
import json
import time
import threading
import traceback
import telebot
import yt_dlp

TOKEN = os.getenv("BOT_TOKEN", "توكن_البوت_هنا")
RAW_ADMINS = os.getenv("ADMIN_IDS", "")
ADMIN_IDS = {
    int(x.strip())
    for x in RAW_ADMINS.split(",")
    if x.strip().isdigit()
}  # مثال عبر البيئة: ADMIN_IDS=123456789,987654321

COOKIES_FILE = "cookies.txt"
CACHE_FILE = "cache.json"
ERROR_LOG_FILE = "error.log"
DOWNLOAD_DIR = "downloads"
MAX_CONCURRENT = 2
MAX_DURATION_SEC = 900  # 15 دقيقة كحد أقصى
MAX_FILE_MB = 45  # حد أقصى لحجم الملف (ميغابايت) للاستضافة المجانية
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024

USER_RATE_LIMIT_PER_MIN = 3  # الحد الأقصى لطلبات كل مستخدم خلال 60 ثانية
RATE_WINDOW_SEC = 60
RATE_LIMIT_ADMINS = False  # True لتطبيق حد المعدل على الأدمن أيضاً

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
bot = telebot.TeleBot(TOKEN)
slot_semaphore = threading.Semaphore(MAX_CONCURRENT)
cache_lock = threading.Lock()
active_lock = threading.Lock()
rate_lock = threading.Lock()
log_lock = threading.Lock()

active_downloads = 0
user_request_times = {}  # user_id -> list[float]


def log_error(context: str, err: BaseException | str, include_trace: bool = False) -> None:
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


def is_admin(user_id: int | None) -> bool:
    return bool(user_id and user_id in ADMIN_IDS)


def check_user_rate_limit(user_id: int) -> tuple[bool, int]:
    """
    يرجع (allowed, retry_after_sec).
    إذا كان مسموحاً يسجل وقت الطلب الحالي ويرجع (True, 0).
    """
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


def empty_cache_payload() -> dict:
    return {"by_query": {}, "by_track_id": {}}


def load_cache() -> dict:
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
        tmp_path = f"{CACHE_FILE}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, CACHE_FILE)
        except Exception as e:
            log_error("save_cache", e, include_trace=True)


def clear_cache_data() -> None:
    save_cache(empty_cache_payload())


def normalize_query(query: str) -> str:
    return re.sub(r"\s+", " ", query.strip().lower())


def is_url(text: str) -> bool:
    return bool(re.match(r"^https?://", text.strip(), re.IGNORECASE))


def is_soundcloud_url(text: str) -> bool:
    return bool(re.match(r"^https?://(?:www\.|m\.|on\.)?soundcloud\.com/", text.strip(), re.IGNORECASE))


def parse_user_request(text: str) -> str | None:
    """
    يدعم:
    يوت [اسم الأغنية أو رابط ساوندكلاود]
    بحث [اسم الأغنية]
    sc [اسم الأغنية أو رابط ساوندكلاود]
    أو إرسال رابط SoundCloud مباشرة.
    """
    cleaned = text.strip()
    if is_soundcloud_url(cleaned):
        return cleaned

    m = re.match(r"^(?:يوت|بحث|ساوند|sc|yut|yt)\s+(.+)$", cleaned, re.IGNORECASE)
    if not m:
        return None
    return m.group(1).strip()


def build_ydl_opts(out_tmpl: str) -> dict:
    opts = {
        "format": "bestaudio/best",
        "outtmpl": out_tmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 2,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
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
    abr = info.get("abr") or info.get("tbr") or 128
    if duration and abr:
        return int((float(duration) * float(abr) * 1000) / 8)
    return 0


def safe_edit_or_send(chat_id: int, msg_id: int | None, text: str, reply_markup=None) -> None:
    if msg_id:
        try:
            bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=msg_id,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            return
        except Exception:
            pass
    try:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)
    except Exception as e:
        log_error("safe_edit_or_send", e)


def cleanup_files(prefix: str) -> None:
    for fname in os.listdir(DOWNLOAD_DIR):
        if fname.startswith(prefix):
            try:
                os.remove(os.path.join(DOWNLOAD_DIR, fname))
            except Exception as e:
                log_error("cleanup_files", f"{fname}: {e}")


def send_cached_audio(chat_id: int, reply_to_id: int, entry: dict, fallback_title: str) -> bool:
    file_id = entry.get("audio_file_id")
    if not file_id:
        return False
    title = (entry.get("title") or fallback_title)[:64]
    performer = (entry.get("performer") or "")[:64] or None
    try:
        bot.send_audio(
            chat_id,
            file_id,
            title=title,
            performer=performer,
            reply_to_message_id=reply_to_id,
        )
        return True
    except Exception as e:
        log_error("send_cached_audio", e)
        return False


def find_output_mp3(prefix: str) -> str | None:
    preferred_path = os.path.join(DOWNLOAD_DIR, f"{prefix}.mp3")
    if os.path.exists(preferred_path):
        return preferred_path

    for fname in os.listdir(DOWNLOAD_DIR):
        if fname.startswith(prefix):
            return os.path.join(DOWNLOAD_DIR, fname)
    return None


def build_stats_text() -> str:
    cache = load_cache()
    by_track = cache.get("by_track_id", {})
    by_q = cache.get("by_query", {})

    audio_cached = sum(1 for v in by_track.values() if isinstance(v, dict) and v.get("audio_file_id"))
    cookies_ready = os.path.exists(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0
    log_exists = os.path.exists(ERROR_LOG_FILE) and os.path.getsize(ERROR_LOG_FILE) > 0

    with active_lock:
        current_active = active_downloads

    return (
        "📊 <b>إحصائيات الكاش وحالة البوت (SoundCloud)</b>\n\n"
        f"• المقاطع المخزّنة (Track ID): <code>{len(by_track)}</code>\n"
        f"• الاستعلامات المحفوظة: <code>{len(by_q)}</code>\n"
        f"• ملفات الصوت في الكاش: <code>{audio_cached}</code>\n"
        f"• التحميلات النشطة حالياً: <code>{current_active}/{MAX_CONCURRENT}</code>\n"
        f"• حد الطلبات لكل مستخدم: <code>{USER_RATE_LIMIT_PER_MIN} / {RATE_WINDOW_SEC}ث</code>\n"
        f"• ملف الكوكيز (cookies.txt): <code>{'مفعّل' if cookies_ready else 'غير موجود'}</code>\n"
        f"• سجل الأخطاء (error.log): <code>{'يحتوي سجلات' if log_exists else 'فارغ'}</code>\n"
        f"• الحد الأقصى للمدة/الحجم: <code>{MAX_DURATION_SEC // 60} دقيقة / {MAX_FILE_MB} MB</code>"
    )


def build_admin_stats_markup() -> telebot.types.InlineKeyboardMarkup:
    kb = telebot.types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        telebot.types.InlineKeyboardButton("🗑️ مسح الكاش", callback_data="admin_cache|ask")
    )
    return kb


@bot.callback_query_handler(func=lambda c: bool(c.data and c.data.startswith("admin_cache|")))
def on_admin_cache_callback(c):
    if not is_admin(c.from_user.id):
        bot.answer_callback_query(c.id, "هذا الإجراء متاح للأدمن فقط", show_alert=True)
        return

    action = c.data.split("|", 1)[1]
    if action == "ask":
        kb = telebot.types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            telebot.types.InlineKeyboardButton("✅ تأكيد المسح", callback_data="admin_cache|confirm"),
            telebot.types.InlineKeyboardButton("❌ إلغاء", callback_data="admin_cache|cancel"),
        )
        try:
            bot.edit_message_text(
                "⚠️ <b>تأكيد مسح الكاش</b>\nهل أنت متأكد من حذف جميع سجلات الكاش المحفوظة؟",
                chat_id=c.message.chat.id,
                message_id=c.message.message_id,
                parse_mode="HTML",
                reply_markup=kb,
            )
        except Exception:
            pass
        bot.answer_callback_query(c.id)
        return

    if action == "confirm":
        clear_cache_data()
        try:
            bot.edit_message_text(
                "🗑️ <b>تم مسح الكاش بنجاح.</b>\n\n" + build_stats_text(),
                chat_id=c.message.chat.id,
                message_id=c.message.message_id,
                parse_mode="HTML",
                reply_markup=build_admin_stats_markup(),
            )
        except Exception:
            pass
        bot.answer_callback_query(c.id, "تم مسح الكاش")
        return

    if action == "cancel":
        try:
            bot.edit_message_text(
                build_stats_text(),
                chat_id=c.message.chat.id,
                message_id=c.message.message_id,
                parse_mode="HTML",
                reply_markup=build_admin_stats_markup(),
            )
        except Exception:
            pass
        bot.answer_callback_query(c.id, "تم الإلغاء")


def process_download(
    query: str,
    chat_id: int,
    user_id: int,
    reply_to_id: int,
    status_mid: int | None,
) -> None:
    global active_downloads

    q_key = normalize_query(query)
    cache = load_cache()

    # 1. فحص الكاش حسب نص البحث/الرابط أولاً
    q_entry = cache["by_query"].get(q_key)
    if q_entry:
        track_id = str(q_entry.get("track_id") or "")
        target_entry = cache["by_track_id"].get(track_id, q_entry) if track_id else q_entry
        if send_cached_audio(chat_id, reply_to_id, target_entry, query):
            if status_mid:
                try:
                    bot.delete_message(chat_id, status_mid)
                except Exception:
                    pass
            return

    # 2. الانتظار في الطابور المحدود
    safe_edit_or_send(chat_id, status_mid, "⏳ <b>في قائمة الانتظار...</b>")
    with slot_semaphore:
        with active_lock:
            active_downloads += 1
        try:
            safe_edit_or_send(chat_id, status_mid, "🎵 <b>جارٍ البحث والتحميل من SoundCloud...</b>")

            prefix = f"{chat_id}_{reply_to_id}_{int(time.time() * 1000)}"
            out_tmpl = os.path.join(DOWNLOAD_DIR, f"{prefix}.%(ext)s")
            ydl_opts = build_ydl_opts(out_tmpl)

            if is_url(query):
                if not is_soundcloud_url(query):
                    raise RuntimeError("يرجى إرسال اسم الأغنية أو رابط SoundCloud صالح.")
                search_target = query
            else:
                search_target = f"scsearch1:{query}"

            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(search_target, download=False)
                    if "entries" in info and info["entries"]:
                        info = info["entries"][0]
                    if not info:
                        raise RuntimeError("لم يتم العثور على نتيجة مطابقة في SoundCloud.")

                    track_id = str(info.get("id") or "")
                    duration = info.get("duration") or 0
                    if duration > MAX_DURATION_SEC:
                        raise RuntimeError(f"مدة المقطع أطول من الحد المسموح ({MAX_DURATION_SEC // 60} دقيقة).")

                    est_bytes = estimate_size_bytes(info)
                    if est_bytes > MAX_FILE_BYTES:
                        raise RuntimeError(f"حجم الملف المتوقع يتجاوز الحد المسموح ({MAX_FILE_MB} MB).")

                    title = info.get("title") or query
                    performer = info.get("uploader") or info.get("artist") or ""

                    # التحقق من الكاش حسب Track ID قبل التحميل الفعلي
                    cache = load_cache()
                    if track_id and track_id in cache["by_track_id"]:
                        track_entry = cache["by_track_id"][track_id]
                        if send_cached_audio(chat_id, reply_to_id, track_entry, title):
                            cache["by_query"][q_key] = {
                                "track_id": track_id,
                                "title": track_entry.get("title") or title,
                                "performer": track_entry.get("performer") or performer,
                                "audio_file_id": track_entry.get("audio_file_id"),
                            }
                            save_cache(cache)
                            if status_mid:
                                try:
                                    bot.delete_message(chat_id, status_mid)
                                except Exception:
                                    pass
                            return

                    # تنفيذ التحميل الفعلي
                    ydl.download([info.get("webpage_url") or search_target])

                mp3_path = find_output_mp3(prefix)
                if not mp3_path or not os.path.exists(mp3_path):
                    raise RuntimeError("فشل تجهيز الملف الصوتي النهائي.")

                actual_bytes = os.path.getsize(mp3_path)
                if actual_bytes > MAX_FILE_BYTES:
                    raise RuntimeError(
                        f"حجم الملف النهائي ({actual_bytes // (1024 * 1024)} MB) يتجاوز الحد المسموح ({MAX_FILE_MB} MB)."
                    )

                sent_file_id = None
                with open(mp3_path, "rb") as f:
                    sent = bot.send_audio(
                        chat_id,
                        f,
                        title=title[:64],
                        performer=performer[:64] if performer else None,
                        reply_to_message_id=reply_to_id,
                    )
                    if sent and sent.audio:
                        sent_file_id = sent.audio.file_id

                # تحديث الكاش حسب Track ID وحسب الاستعلام
                cache = load_cache()
                track_record = cache["by_track_id"].get(track_id, {}) if track_id else {}
                track_record["title"] = title
                track_record["performer"] = performer
                track_record["updated_at"] = int(time.time())
                if sent_file_id:
                    track_record["audio_file_id"] = sent_file_id

                if track_id:
                    cache["by_track_id"][track_id] = track_record

                cache["by_query"][q_key] = {
                    "track_id": track_id,
                    "title": title,
                    "performer": performer,
                    "audio_file_id": track_record.get("audio_file_id"),
                }
                save_cache(cache)

                if status_mid:
                    try:
                        bot.delete_message(chat_id, status_mid)
                    except Exception:
                        pass

            except yt_dlp.utils.DownloadError as e:
                log_error(f"yt_dlp_sc user={user_id} query={query!r}", e)
                safe_edit_or_send(chat_id, status_mid, "⚠️ <b>تعذّر التحميل:</b> المقطع غير متاح أو محمي على SoundCloud.")

            except Exception as e:
                log_error(f"process_download user={user_id} query={query!r}", e, include_trace=True)
                safe_edit_or_send(chat_id, status_mid, f"⚠️ <b>تعذّر إتمام الطلب:</b> {e}")

            finally:
                cleanup_files(prefix)
        finally:
            with active_lock:
                active_downloads = max(0, active_downloads - 1)


@bot.message_handler(commands=["stats"])
def stats_cmd(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "⛔ هذا الأمر متاح للأدمن فقط.")
        return

    bot.send_message(
        m.chat.id,
        build_stats_text(),
        parse_mode="HTML",
        reply_to_message_id=m.message_id,
        reply_markup=build_admin_stats_markup(),
    )


@bot.message_handler(commands=["clearcache"])
def clear_cache_cmd(m):
    if not is_admin(m.from_user.id):
        bot.reply_to(m, "⛔ هذا الأمر متاح للأدمن فقط.")
        return

    clear_cache_data()
    bot.reply_to(m, "🗑️ تم مسح الكاش بنجاح.")


@bot.message_handler(commands=["start"])
def start(m):
    me = bot.get_me()
    cap = (
        f"<b>مرحباً بك في {me.first_name}</b>\n\n"
        "لتحميل أي أغنية بصيغة MP3 أرسل:\n"
        "<code>يوت [اسم الأغنية]</code>\n"
        "أو أرسل رابط <b>SoundCloud</b> مباشرة."
    )
    bot.send_message(m.chat.id, cap, parse_mode="HTML")


@bot.message_handler(func=lambda m: bool(m.text and not m.text.startswith("/")))
def handle(m):
    query = parse_user_request(m.text)
    if not query:
        return

    user_id = m.from_user.id
    allowed, retry_after = check_user_rate_limit(user_id)
    if not allowed:
        bot.reply_to(
            m,
            f"⏳ لقد تجاوزت الحد المسموح (<code>{USER_RATE_LIMIT_PER_MIN}</code> طلبات في الدقيقة). حاول بعد <code>{retry_after}</code> ثانية.",
            parse_mode="HTML",
        )
        return

    status_mid = None
    try:
        msg = bot.send_message(
            m.chat.id,
            "⌯ جارٍ استلام الطلب...",
            parse_mode="HTML",
            reply_to_message_id=m.message_id,
        )
        status_mid = msg.message_id
    except Exception as e:
        log_error("send_status_message", e)
        status_mid = None

    threading.Thread(
        target=process_download,
        args=(query, m.chat.id, user_id, m.message_id, status_mid),
        daemon=True,
    ).start()


if __name__ == "__main__":
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=25, long_polling_timeout=20)
        except Exception as e:
            log_error("infinity_polling", e, include_trace=True)
            time.sleep(5)
