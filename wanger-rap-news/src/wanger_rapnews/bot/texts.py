"""Every Persian text the bot sends (spec §8: Persian replies). Dynamic values are escaped by
the callers (``esc``) — these are HTML templates."""

from __future__ import annotations

ACCESS_DENIED = "دسترسی ندارید."

HELP = """<b>🎤 ربات اخبار رپ فارسی — راهنما</b>

<b>وضعیت</b>
/status — وضعیت ربات، صف و سرور
/stats — آمار پست‌ها
/test — یک پیام آزمایشی به کانال مقصد

<b>کانال‌های منبع</b> (ربات باید ادمین کانال منبع باشد)
/addsourcechannel @channel — افزودن منبع (برای کانال خصوصی: شناسهٔ عددی -100…)
/removesourcechannel @channel — غیرفعال‌کردن منبع
/sourceschannels — فهرست منابع
/testsourcechannel @channel — بررسی دسترسی ربات به منبع
/sourcesettings @channel [کلید مقدار] — تنظیمات منبع

<b>کانال مقصد</b> (ربات باید ادمین با اجازهٔ ارسال و ویرایش باشد)
/setdestination @channel — تعیین مقصد
/destination [کلید مقدار] — مقصد و تنظیمات آن

<b>بازبینی</b>
/pending — پست‌های منتظر تأیید
/approve &lt;id&gt; — تأیید و انتشار
/reject &lt;id&gt; — رد
/post &lt;id&gt; — گزارش کامل یک پست
/failed — کارهای ناموفق (dead letter)
/retry &lt;id&gt; — تلاش دوباره برای انتشار یک پست ناموفق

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
}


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
