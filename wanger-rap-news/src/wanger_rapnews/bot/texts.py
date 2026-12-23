"""Every Persian text the bot sends (spec §8: Persian replies). Dynamic values are escaped by
the callers (``esc``) — these are HTML templates."""

from __future__ import annotations

ACCESS_DENIED = "دسترسی ندارید."

HELP = """<b>🎤 ربات اخبار رپ — راهنما</b>

<b>وضعیت</b>
/status — وضعیت ربات، صف و سرور
/stats — آمار پست‌ها
/test [زبان] — یک پیام آزمایشی به کانال‌های مقصد (هر کدام به زبان خودش)

<b>کانال‌های منبع</b> (ربات باید ادمین کانال منبع باشد)
/addsourcechannel @channel [زبان] — افزودن منبع (برای کانال خصوصی: شناسهٔ عددی -100…)
/removesourcechannel @channel — غیرفعال‌کردن منبع
/sourceschannels — فهرست منابع
/testsourcechannel @channel — بررسی دسترسی ربات به منبع
/sourcesettings @channel [کلید مقدار] — تنظیمات منبع (زبان: کلید scene)

<b>کانال‌های مقصد</b> (هر زبان یک کانال؛ ربات باید ادمین با اجازهٔ ارسال و ویرایش باشد)
/setdestination @channel [زبان] — کانال مقصدِ یک زبان، مثل <code>/setdestination @rus ru</code>
/destination [زبان یا @channel] [کلید مقدار] — مقصدها و تنظیمات آن‌ها
/removedestination @channel — دیگر پستی به این کانال نرود
خبرِ هر منبع به کانالِ زبانِ همان منبع می‌رود: منبع روسی ← کانال روسی، به زبان روسی.

<b>منابع عمومی: سایت‌ها و RSS</b> (فقط تیتر، خلاصهٔ کوتاه، بخش کوتاهی از متن و لینک منتشر می‌شود)
/sources — فهرست منابع عمومی
/addsource &lt;لینک&gt; [web] [زبان] [نام] — افزودن فید RSS/Atom یا صفحهٔ وب
    مثل <code>/addsource https://site.example/feed.xml ru</code>
/source &lt;id&gt; [کلید مقدار] — جزئیات و تنظیمات منبع (اعتبار، اولویت، حالت، زبان …)
/removesource &lt;id&gt; — غیرفعال‌کردن منبع
/fetch &lt;id&gt; — خواندن فوری منبع
/publish &lt;لینک&gt; [زبان] — خلاصه و انتشار یک خبر مشخص
منبع وب فقط بعد از تأیید شرایط سایت خوانده می‌شود: <code>/source &lt;id&gt; terms on</code>
robots.txt همیشه رعایت می‌شود.

<b>فرهنگ اصطلاحات و تنظیمات</b>
/terms — اصطلاح‌ها و معادل فارسی‌شان
/addterm Term = معادل [| توضیح] — افزودن یا تغییر
/removeterm Term — کنار گذاشتن یک اصطلاح
/settings [ai|sources|breaking] [on|off] — هوش مصنوعی، خواندن منابع و خبر فوری

<b>هنرمندها و رویدادها</b> (هر رویداد = یک خبر از چند منبع؛ خبرِ تکراری دوباره منتشر نمی‌شود)
/artists [candidates|search|add|alias|verify|priority|remove|merge] — ثبت هنرمندها
/artist &lt;id یا نام&gt; [کلید مقدار] — جزئیات و خبرهای یک هنرمند
/events [زبان] — رویدادهای اخیر و وضعیتشان
    🟢 رسمی 🔵 تأییدشده 🟡 گزارش 🟠 شایعه 🔴 تأییدنشده ⚠️ متناقض
/event &lt;id&gt; [merge &lt;id&gt;] — منبع‌ها، ادعاها و نسخه‌های یک خبر
نامی که AI در خبرها می‌بیند فقط «پیشنهادی» است تا ادمین تأییدش کند.

<b>هوش رپ</b> (اهمیت ۰ تا ۱۰۰ فقط برای ترتیب خبرهاست، نه ارزش هنری)
/trending [زبان] [ساعت] — نام‌هایی که بیش از معمول خبر دارند
/timeline &lt;هنرمند&gt; [روز] — خبرهای یک هنرمند به ترتیب زمان
/releases [زبان] · /release &lt;a12 یا t7&gt; — انتشارها و جزئیاتشان با وضعیت هر مورد
/disses [زبان] · /beef &lt;هنرمند&gt; [| هنرمند دوم] — دیس‌ها؛ بی منبع کافی «تأییدنشده»
🚨 خبر فوری فقط برای خبر رسمی یا تأییدشدهٔ بسیار مهم و تازه است.

<b>بازبینی</b> (شناسهٔ پست کانال یا خبر سایت)
/pending — پست‌ها و خبرهای منتظر تأیید
/approve &lt;id&gt; — تأیید و انتشار
/reject &lt;id&gt; — رد
/post &lt;id&gt; — گزارش کامل یک پست یا خبر
/failed — کارهای ناموفق (dead letter)
/retry &lt;id&gt; — تلاش دوباره برای یک پست یا خبر ناموفق

<b>کنترل</b>
/pause — توقف انتشار (پردازش ادامه دارد)
/resume — ادامهٔ انتشار
/markdeleted &lt;لینک پست&gt; — ثبت حذف پست در کانال منبع

ربات خودش از حذف پست‌ها باخبر نمی‌شود (محدودیت Bot API)؛ برای همین /markdeleted هست."""

UNKNOWN_COMMAND = "این دستور را نمی‌شناسم. راهنما: /help"
NOT_A_COMMAND = "برای دیدن دستورها /help را بفرستید."

MODE_FA = {
    "copy": "کپی",
    "rewrite": "بازنویسی",
    "summarize": "خلاصه",
    "smart": "هوشمند",
}
STATUS_FA = {
    "received": "دریافت‌شده",
    "buffered": "در انتظار تکمیل آلبوم",
    "processing": "در حال پردازش",
    "pending_review": "منتظر تأیید",
    "approved": "تأییدشده (در صف انتشار)",
    "published": "منتشرشده",
    "rejected": "ردشده",
    "failed": "ناموفق",
    "uncertain": "نامعلوم (شاید منتشر شده)",
    "ignored_duplicate": "تکراری",
    "ignored_loop": "حلقه (نادیده)",
    "ignored_unsupported": "پشتیبانی‌نشده",
    # Phase 2: public-source articles
    "ignored_irrelevant": "نامرتبط (دربارهٔ رپِ کانالش نیست)",
    "ignored_old": "قدیمی یا از قبل در منبع (منتشر نمی‌شود)",
}
EDIT_FA = {
    "ignore": "نادیده گرفتن",
    "update_destination": "ویرایش در مقصد",
    "create_correction": "پیام اصلاحیه",
}
REASON_FA = {
    "require_review": "بازبینی دستی این منبع روشن است",
    "ai_unavailable": "هوش مصنوعی در دسترس نیست (با تأیید، کپی منتشر می‌شود)",
    "ai_failed": "پاسخ هوش مصنوعی معتبر نبود (با تأیید، کپی منتشر می‌شود)",
    "summary_too_long": "خلاصه از حد مجاز بلندتر است",
    "below_confidence": "اطمینان کمتر از حد مقصد",
    "below_importance": "اهمیت کمتر از حد مقصد",
    "auto_publish_off": "انتشار خودکار مقصد خاموش است",
    # Phase 2: public-source articles
    "ai_blocked": "هوش مصنوعی به دلایل ایمنی پاسخ نداد (با تأیید، کپی منتشر می‌شود)",
    "ai_budget": "سهمیهٔ روزانهٔ هوش مصنوعی تمام شده است",
    "foreign_language": "متن منبع به زبان کانال نیست (با تأیید، عنوان اصلیِ منبع منتشر می‌شود)",
    "stream_numbers": "عدد استریم یا چارت دارد؛ منبع و زمانِ عدد را بررسی کنید",
    "sensitive_ai": "هوش مصنوعی آن را خبر حساس دانست",
    "sensitive_unchecked": "منبع غیرفارسی است و بررسی حساس‌بودن با هوش مصنوعی انجام نشد",
    "relevance_unsure": "معلوم نیست دربارهٔ رپِ کانالش باشد",
    # Phase 3 (D-33): never published while independent sources disagree
    "conflicting": "⚠️ منابع مستقل دربارهٔ این خبر با هم تناقض دارند (جزئیات: /event)",
}


# Phase 3: claims (D-32)
CLAIM_KIND_FA = {
    "release": "انتشار",
    "announcement": "اعلام",
    "collaboration": "همکاری",
    "concert": "کنسرت",
    "diss": "دیس",
    "beef": "بیف",
    "label": "لیبل",
    "legal": "حقوقی",
    "arrest": "بازداشت",
    "release_from_custody": "آزادی",
    "death": "درگذشت",
    "injury": "آسیب",
    "award": "جایزه",
    "chart": "چارت",
    "streaming": "استریم",
    "interview": "مصاحبه",
    "social_media": "شبکهٔ اجتماعی",
    "other": "دیگر",
}
CLAIM_SLOT_FA = {
    "happened": "رخ‌داد",
    "date": "تاریخ",
    "title": "نام اثر",
    "artist": "هنرمند",
    "target": "طرف مقابل",
    "place": "مکان",
    "number": "عدد",
    "platform": "پلتفرم",
}
ROLE_FA = {"lead": "اصلی", "duplicate": "تکراری", "admin": "ادمین"}
LINKED_FA = {
    "new": "تازه",
    "exact": "کپی دقیق",
    "near": "تقریباً یکسان",
    "semantic": "هم‌معنا",
    "admin": "ادمین",
}
#: Phase 4 (D-39 … D-41)
ENTITY_KIND_FA = {"artist": "هنرمند", "label": "لیبل", "track": "آهنگ", "album": "آلبوم"}
ENTITY_ROLE_FA = {
    "main": "اصلی",
    "featured": "همکار (فیت)",
    "producer": "پرودیوسر",
    "target": "طرف مقابل",
    "mentioned": "نام برده شده",
}
WORK_KIND_FA = {
    "single": "تک‌آهنگ",
    "track": "آهنگ",
    "music_video": "موزیک‌ویدیو",
    "album": "آلبوم",
    "ep": "EP",
    "mixtape": "میکس‌تیپ",
}
RELEASE_STATUS_FA = {
    "released": "منتشرشده",
    "announced": "اعلام‌شده",
    "unconfirmed": "تأییدنشده",
}
RELEASE_FIELD_FA = {
    "status": "انتشار",
    "release_date": "تاریخ انتشار",
    "featured": "همکار (فیت)",
    "producers": "پرودیوسر",
    "label": "لیبل",
    "platforms": "پلتفرم",
}
DISS_KIND_FA = {"diss": "دیس", "diss_response": "جواب دیس", "beef": "بیف"}
DISS_STATUS_FA = {"confirmed": "تأییدشده", "unconfirmed": "تأییدنشده (Unconfirmed)"}
ARTIST_CATEGORY_FA = {
    "rapper": "رپر",
    "producer": "پرودیوسر",
    "beatmaker": "بیت‌میکر",
    "dj": "دی‌جی",
    "group": "گروه",
    "singer": "خواننده",
    "other": "دیگر",
}


def claim_fa(kind: str, slot: str) -> str:
    return f"{CLAIM_KIND_FA.get(kind, kind)} · {CLAIM_SLOT_FA.get(slot, slot)}"


def reason_fa(reason: str, sensitive_labels: dict[str, str]) -> str:
    if reason.startswith("sensitive:"):
        topic = reason.split(":", 1)[1]
        return f"خبر حساس ({sensitive_labels.get(topic, topic)})"
    if reason.startswith("postcheck:"):
        detail = reason.split(":", 1)[1]
        return f"بررسی خودکار متن AI: «{detail}» در متن اصلی نیست"
    return REASON_FA.get(reason, reason)


def on_off(value: bool) -> str:
    return "روشن ✅" if value else "خاموش ⛔️"
