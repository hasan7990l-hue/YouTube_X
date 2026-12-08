# -*- coding: utf-8 -*-
import os
import logging
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

# تحميل المتغيرات من ملف .env
load_dotenv()

# إعداد السجلات
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# قراءة التوكن
TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    logger.error("Error: BOT_TOKEN not found. Please set it in your environment variables.")
    exit(1)

# ==========================================
# 1. قاموس الزخارف (الأنماط المتاحة)
# ==========================================
ENGLISH_STYLES = [
    # نمط 1: Gothic
    lambda t: ''.join([{'a':'𝖆','b':'𝖇','c':'𝖈','d':'𝖉','e':'𝖊','f':'𝖋','g':'𝖌','h':'𝖍','i':'𝖎','j':'𝖏','k':'𝖐','l':'𝖑','m':'𝖒','n':'𝖓','o':'𝖔','p':'𝖕','q':'𝖖','r':'𝖗','s':'𝖘','t':'𝖙','u':'𝖚','v':'𝖛','w':'𝖜','x':'𝖝','y':'𝖞','z':'𝖟'}.get(c.lower(), c) for c in t]),
    # نمط 2: Curly
    lambda t: ''.join([{'a':'ᥲ','b':'ᑲ','c':'ᥴ','d':'ᑯ','e':'ᥱ','f':'ᨳ','g':'ɠ','h':'ɦ','i':'ᥙ','j':'ʝ','k':'ƙ','l':'ᥣ','m':'ɱ','n':'ᥒ','o':'᥆','p':'ρ','q':'φ','r':'ɾ','s':'᥉','t':'ƚ','u':'ᥙ','v':'᥎','w':'ɯ','x':'᥊','y':'ყ','z':'ȥ'}.get(c.lower(), c) for c in t]),
    # نمط 3: Bold Italic
    lambda t: ''.join([{'a':'𝙖','b':'𝙗','c':'𝙘','d':'𝙙','e':'𝙚','f':'𝙛','g':'𝙜','h':'𝙝','i':'𝙞','j':'𝙟','k':'𝙠','l':'𝙡','m':'𝙢','n':'𝙣','o':'𝙤','p':'𝙥','q':'𝙦','r':'𝙧','s':'𝙨','t':'𝙩','u':'𝙪','v':'𝙫','w':'𝙬','x':'𝙭','y':'𝙮','z':'𝙯'}.get(c.lower(), c) for c in t]),
    # نمط 4: Double Struck
    lambda t: ''.join([{'a':'𝕒','b':'𝕓','c':'𝕔','d':'𝕕','e':'𝕖','f':'𝕗','g':'𝕘','h':'𝕙','i':'𝕚','j':'𝕛','k':'𝕜','l':'𝕝','m':'𝕞','n':'𝕟','o':'𝕠','p':'𝕡','q':'𝕢','r':'𝕣','s':'𝕤','t':'𝕥','u':'𝕦','v':'𝕧','w':'𝕨','x':'𝕩','y':'𝕪','z':'𝕫'}.get(c.lower(), c) for c in t]),
    # نمط 5: Script
    lambda t: ''.join([{'a':'𝓪','b':'𝓫','c':'𝓬','d':'𝓭','e':'𝓮','f':'𝓯','g':'𝓰','h':'𝓱','i':'𝓲','j':'𝓳','k':'𝓴','l':'𝓵','m':'𝓶','n':'𝓷','o':'𝓸','p':'𝓹','q':'𝓺','r':'𝓻','s':'𝓼','t':'𝓽','u':'𝓾','v':'𝓿','w':'𝔀','x':'𝔁','y':'𝔂','z':'𝔃'}.get(c.lower(), c) for c in t]),
    # نمط 6: Sans Serif Italic
    lambda t: ''.join([{'a':'𝘢','b':'𝘣','c':'𝘤','d':'𝘥','e':'𝘦','f':'𝘧','g':'𝘨','h':'𝘩','i':'𝘪','j':'𝘫','k':'𝘬','l':'𝘭','m':'𝘮','n':'𝘯','o':'𝘰','p':'𝘱','q':'𝘲','r':'𝘳','s':'𝘴','t':'𝘵','u':'𝘶','v':'𝘷','w':'𝘸','x':'𝘹','y':'𝘺','z':'𝘻'}.get(c.lower(), c) for c in t]),
]

# ==========================================
# 2. دوال إنشاء لوحات المفاتيح (Keyboards)
# ==========================================
def kb_welcome():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("بدء الزخرفة", callback_data='start_styling')],
        [InlineKeyboardButton("دليل الاستخدام", callback_data='guide')],
        [InlineKeyboardButton("معلومات البوت", callback_data='info')]
    ])

def kb_back_to_welcome():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("رجوع للقائمة الرئيسية", callback_data='back_home')]
    ])

def get_zakhrafa_keyboard(name, style_index):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("زخرفة أخرى", callback_data=f'next_{name}_{style_index + 1}')],
        [InlineKeyboardButton("حذف الكليشة", callback_data='delete_card')],
        [InlineKeyboardButton("الرجوع للقائمة", callback_data='back_home')]
    ])

# ==========================================
# 3. دوال المعالجة (Handlers)
# ==========================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # حذف رسالة /start التي أرسلها المستخدم
    try:
        await update.message.delete()
    except Exception:
        pass
    
    text = (
        "<b>مرحباً بك في بوت الزخرفة الاحترافي</b>\n\n"
        "هذا البوت مخصص لتحويل الأسماء الإنجليزية إلى أشكال فنية مزخرفة.\n"
        "يمكنك البدء بالضغط على الزر أدناه."
    )
    # إرسال رسالة الترحيب
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=text,
        reply_markup=kb_welcome(),
        parse_mode='HTML'
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == 'start_styling':
        await query.edit_message_text(
            text="<b>أرسل الاسم الآن</b>\n\n"
                 "يرجى كتابة الاسم باللغة الإنجليزية (مثال: Hello).",
            parse_mode='HTML'
        )
    
    elif data == 'guide':
        await query.edit_message_text(
            text="<b>دليل الاستخدام</b>\n\n"
                 "1. اضغط على 'بدء الزخرفة'.\n"
                 "2. أرسل الاسم بالإنجليزية.\n"
                 "3. سيظهر لك البوت بطاقة تحتوي على الزخرفة.\n"
                 "4. اضغط على الزخرفة لنسخها فوراً.\n"
                 "5. يمكنك الضغط على 'زخرفة أخرى' لتغيير الشكل.",
            reply_markup=kb_back_to_welcome(),
            parse_mode='HTML'
        )
    
    elif data == 'info':
        await query.edit_message_text(
            text="<b>معلومات البوت</b>\n\n"
                 "تم تطوير هذا البوت لتوفير أشكال زخرفية احترافية للاستخدام في المحادثات والمنشورات.",
            reply_markup=kb_back_to_welcome(),
            parse_mode='HTML'
        )

    elif data == 'back_home':
        await query.edit_message_text(
            text="<b>القائمة الرئيسية</b>\n\nمرحباً بك مجدداً، يرجى اختيار الإجراء:",
            reply_markup=kb_welcome(),
            parse_mode='HTML'
        )

    elif data == 'delete_card':
        # حذف الكليشة بالكامل
        await query.message.delete()
    
    elif data.startswith('next_'):
        # استخراج الاسم ورقم الزخرفة من الزر
        _, name, idx = data.split('_', 2)
        new_idx = int(idx)
        
        # تطبيق الزخرفة الجديدة
        style_func = ENGLISH_STYLES[new_idx % len(ENGLISH_STYLES)]
        zakhrafa_text = style_func(name)
        
        card_text = (
            f"<b>الاسم:</b> {name}\n\n"
            f"<b>الزخرفة:</b>\n"
            f"<code>{zakhrafa_text}</code>\n\n"
            f"<i>اضغط على الزخرفة لنسخها.</i>"
        )
        
        # تعديل الرسالة الحالية (حذف القديمة وإظهار الجديدة)
        await query.edit_message_text(
            text=card_text,
            reply_markup=get_zakhrafa_keyboard(name, new_idx),
            parse_mode='HTML'
        )

async def handle_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # 1. حذف رسالة المستخدم (الاسم) لتنظيف الشاشة
    try:
        await update.message.delete()
    except Exception:
        pass

    name = update.message.text.strip()
    if not name:
        return

    # 2. إرسال رسالة "جاري التوليد" وإمساكها في متغير
    wait_msg = await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="<i>جاري توليد الزخرفة، يرجى الانتظار...</i>",
        parse_mode='HTML'
    )

    # 3. توليد الكليشة الأولى
    style_func = ENGLISH_STYLES[0]
    zakhrafa_text = style_func(name)
    
    card_text = (
        f"<b>الاسم:</b> {name}\n\n"
        f"<b>الزخرفة:</b>\n"
        f"<code>{zakhrafa_text}</code>\n\n"
        f"<i>اضغط على الزخرفة لنسخها.</i>"
    )

    # 4. تعديل رسالة الانتظار لتظهر النتيجة النهائية
    await wait_msg.edit_text(
        text=card_text,
        reply_markup=get_zakhrafa_keyboard(name, 0),
        parse_mode='HTML'
    )

# ==========================================
# 4. التشغيل الرئيسي
# ==========================================
def main():
    application = ApplicationBuilder().token(TOKEN).build()
    
    # إضافة المعالجات
    application.add_handler(CommandHandler("start", start))
    # معالج الرسائل النصية (أي رسالة يرسلها المستخدم ستُمرر هنا ليتم حذفها ثم معالجتها)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_name))
    # معالج الأزرار التفاعلية
    application.add_handler(CallbackQueryHandler(button_handler))
    
    logger.info("بوت الزخرفة يعمل الآن...")
    application.run_polling()

if __name__ == '__main__':
    main()
