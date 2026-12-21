# Wanger Rap News — PLAN

فازها طبق مشخصات مالک. هر فاز فقط با دستور مالک شروع می‌شود؛ بعد از هر فاز گزارش و توقف.

| فاز | محدوده (مشخصات §۱۰–۱۱) | وضعیت |
|---|---|---|
| ۱ | کانال‌های منبع دستی ← مقصد: COPY کامل، آلبوم، لینک‌ها، Attribution، تکراری، ویرایش، بازبینی، توقف، دستورهای ادمین، `/health`، Docker | ✅ ساخته شد و مالک تأیید کرد (۱۴۰۵/۰۹/۳۰) |
| ۲ | منابع عمومی (RSS/وب)، فیلتر ارتباط با رپ فارسی، ترجمه، خلاصه، REWRITE/SUMMARIZE/SMART واقعی، فرهنگ اصطلاحات | فقط طراحی (`ARCHITECTURE.md` §۹) |
| ۳ | استخراج موجودیت‌ها، Story Clustering با pgvector، تکراری معنایی، تأیید چندمنبعی، Claim/Evidence | فقط طراحی |
| ۴ | خبر فوری، امتیاز اهمیت، ترند، Timeline هنرمند، Release و Diss Intelligence | فقط طراحی |
| ۵ | بازبینی کامل با سطح هر دسته، سیستم اصلاحیه، گزارش روزانه/هفتگی، آمار، سلامت منابع | فقط طراحی |
| ۶ | داشبورد وب، چند مقصد و مسیریابی، چندزبانه، اتصال به «بات مادر» | فقط طراحی |

## فاز ۱ — چه ساخته شد

- **پوشه و قوانین مخزن:** `wanger-rap-news/` مستقل (`pyproject`، مهاجرت، تست، workflow و سرویس سرور خودش)؛
  همهٔ متغیرها با پیشوند `WANGER_RAPNEWS_`؛ هستهٔ ربات‌های Wanger در `src/wanger_rapnews/core/` کپی شده (D-01).
- **دیتابیس:** مهاجرت Alembic `0001` با ۱۳ جدول: ده جدول مشخصات (`admins`، `channels`، `source_channel_settings`،
  `destination_settings`، `telegram_posts`، `published_posts`، `processing_jobs`، `ai_runs`، `settings`،
  `system_logs`) + `bot_messages` (D-10)، `telegram_updates` و `locks` (D-04). pgvector از اول نصب می‌شود (اگر
  سرور PostgreSQL آن را داشته باشد).
- **دریافت:** polling یا webhook (با `secret_token`)، با انتخاب در config؛ هر update قبل از هر کاری ذخیره می‌شود.
  رابط `TelegramIngestionAdapter` برای یک Telegram Client آینده.
- **Pipeline:** guard (فقط منبع فعال؛ مقصد و پیام‌های خود ربات هرگز) ← idempotency ← بافر آلبوم ۲٫۵ ثانیه ← استخراج
  ← نرمال‌سازی فارسی ← تکراری exact و SimHash ← دسته‌بندی قاعده‌محور (حساس، شایعه، احتیاط، ۲۶ دسته) ← mode ←
  Attribution + CTA ← بازبینی ← صف انتشار ← ثبت و log.
- **انتشار COPY:** متن با قالب‌بندی اصلی (entities ← HTML امن)، رسانه با `file_id`، آلبوم با یک `sendMediaGroup`،
  محدودیت ۱۰۲۴/۴۰۹۶ با `separate_text` یا `truncate`، ویرایش و اصلاحیه، `RetryAfter`، فاصلهٔ ارسال.
- **AI:** پورت `AIProvider` با ده متد، `FakeAIProvider`، promptهای نسخه‌دار، post-check قطعی، ثبت `ai_runs`؛ در فاز ۱
  provider ندارد و mode‌های AI به بازبینی می‌روند (D-07).
- **ادمین:** همهٔ ۱۸ دستور مشخصات + `/post`، `/failed`، `/retry`؛ دکمه‌های inline برای تنظیمات و بازبینی؛ پیام‌ها فارسی.
- **اجرا:** `serve` (نقش‌های app/worker/scheduler در یک یا چند پروسه)، `run-once` برای GitHub Actions، `health`،
  `doctor`، `migrate`، `db-check`، `validate-config`؛ Dockerfile و `docker-compose.yml`.

## معیارهای پذیرش فاز ۱

| # | معیار | چطور بررسی شد |
|---|---|---|
| 1 | `docker compose up` و جواب `/health` | واقعاً اجرا شد: از volume خالی، migrate، سه نقش healthy، `/health` ← 200 با `database: ok` و `redis: ok` |
| 2 | مهاجرت روی دیتابیس خالی | `test_migrations_on_an_empty_{sqlite,postgres}_database` (upgrade، `alembic check` بدون اختلاف، downgrade، upgrade دوباره) + compose |
| 3 | ثبت منبع و مقصد؛ یک کانال در دو نقش رد شود | `test_register_source_and_destination`، `test_one_chat_can_never_have_both_roles`، `test_a_former_destination_stays_out_of_the_sources` |
| 4 | متن، عکس، ویدیو، صوت، فایل، آلبوم | `test_each_media_type_is_stored_and_sent_by_file_id`، `test_text_post_is_stored_with_its_entities`، تست‌های آلبوم |
| 5 | آلبوم = یک Event و یک آلبوم | `test_an_album_is_one_event_and_one_album_post`، `…arriving_slowly…`، `…redelivered_album_part…`، `…late_album_part…` |
| 6 | لینک عمومی و خصوصی | `test_private_source_links_use_t_me_c`، `test_public_link_and_no_link_when_turned_off`، تست‌های واحد لینک |
| 7 | COPY با Attribution و CTA در مرز ۱۰۲۴ | `test_caption_that_fits_exactly_is_one_message`، `test_long_caption_goes_to_a_separate_text`، `test_long_caption_truncated_keeps_link_and_attribution`، `test_text_over_4096_…` |
| 8 | update تکراری پست تکراری نسازد | `test_a_redelivered_update_makes_no_duplicate`، `test_same_message_under_a_new_update_id_…`، `test_crash_after_the_send_is_never_resent` |
| 9 | Loop غیرممکن | `test_destination_posts_are_never_processed`، `test_own_messages_and_forwards_of_them_are_ignored` |
| 10 | ویرایش طبق تنظیمات | `test_edit_updates_the_destination_by_default`، `…ignored_when…`، `…creates_a_correction…`، `test_sensitive_edit_waits_for_a_human`، `test_edit_failure_follows_the_fallback_setting` |
| 11 | `require_review` ← `/pending` ← `/approve` | `test_require_review_then_pending_then_approve`، `test_reject_by_button_never_publishes` |
| 12 | `/pause` و `/resume` | `test_pause_stops_publishing_but_not_processing` |
| 13 | log کامل هر پست | `test_every_step_of_a_post_is_logged` (`/post <id>`) |

همهٔ تست‌های یکپارچه هم روی SQLite و هم روی PostgreSQL واقعی اجرا می‌شوند؛ تست‌های Redis روی Redis واقعی.
تست با تلگرام واقعی کار مالک است (`README.md` §«تست دستی»).

## گزینه‌های Deploy رایگان

نیاز: یک پروسهٔ **همیشه‌روشن** (polling) یا یک آدرس HTTPS **همیشه در دسترس** (webhook)؛ cron کافی نیست (مشخصات
§۳). به‌علاوه PostgreSQL (ترجیحاً با pgvector) و Redis اختیاری. اعداد زیر مال زمان نوشتن است (آذر ۱۴۰۵) و
شرکت‌ها عوضشان می‌کنند؛ موقع ساختن صفحهٔ Free Tier خودشان را ببینید.

**اجرای ربات**

| گزینه | مزیت | ریسک |
|---|---|---|
| **سرور مشترک Wanger** (`../deploy/`: Oracle Always Free یا Google e2-micro) — **پیشنهاد** | همیشه روشن، از قبل هست، Docker، به‌روزرسانی خودکار از `main` | Oracle ممکن است سرور «بیکار» را پس بگیرد (راه‌حل در `deploy/README.md`)؛ e2-micro فقط ۱ گیگ حافظه دارد |
| GitHub Actions (با cron-job.org) | در مخزن عمومی بی‌سقف؛ از قبل برای ربات‌های دیگر هست | تأخیر چند دقیقه‌ای، webhook ممکن نیست؛ اگر بیش از ۲۴ ساعت کسی getUpdates نخواند تلگرام updateها را دور می‌ریزد. **فقط پشتیبان** |
| Render (Free web service) | webhook با HTTPS آماده | بعد از ۱۵ دقیقه بی‌ترافیکی می‌خوابد (polling می‌میرد، webhook با تأخیر بیدار می‌شود)؛ PostgreSQL رایگانش بعد از ۳۰ روز منقضی می‌شود |
| Koyeb (Free) | یک instance کوچک رایگان | فقط یکی؛ خوابیدن و محدودیت‌هایش را قبل از استفاده بررسی کنید |

**دیتابیس**

| گزینه | مزیت | ریسک |
|---|---|---|
| Neon Free | ربات‌های دیگر همین را دارند؛ pgvector دارد | ۱۰۰ CU-hour در ماه؛ این ربات دیتابیس را هیچ‌وقت بیکار نمی‌گذارد، پس با کوچک‌ترین compute (0.25 CU) حدود ۱۶–۱۷ روز دوام می‌آورد |
| Supabase Free | ۵۰۰ مگابایت، pgvector دارد، سقف ساعت compute ندارد | بعد از ۷ روز بی‌فعالیتی pause می‌شود (ربات روشن فعال است)؛ اتصال مستقیم IPv6 است: روی سرور بدون IPv6 رشتهٔ «Session pooler» را بردارید |
| PostgreSQL در Docker روی همان سرور | رایگان، بدون سقف ساعت، نزدیک‌ترین | پشتیبان‌گیری با خودتان (TODO)؛ روی e2-micro حافظه کم است |

**Redis:** لازم نیست (D-03). روی سرور مشترک ربات با یک سرویس `serve` اجرا می‌شود (هر سه نقش در یک پروسه) و
بیدارباش‌ها داخل حافظه است. Upstash Free (۵۰۰ هزار دستور در ماه) برای سه پروسهٔ جدا که هر ۳۰ ثانیه PING هم
می‌فرستند تنگ است؛ اگر روزی لازم شد، یک `redis` در Docker روی همان سرور.

**پیشنهاد:** سرور مشترک + Supabase Free (یا PostgreSQL در Docker روی Oracle) + بدون Redis + GitHub Actions به‌عنوان
پشتیبان. سرویس `wanger-rap-news` در `deploy/docker-compose.yml` پشت profile است و تا مالک روشنش نکند اجرا نمی‌شود.

## ریسک‌ها

- **محدودیت‌های تلگرام** (`ARCHITECTURE.md` §۴): ربات باید ادمین منبع باشد؛ تاریخچهٔ قبل از ادمین شدن را نمی‌بیند؛
  حذف، بازدید و forward را نمی‌بیند؛ updateهای خوانده‌نشده بعد از ۲۴ ساعت از بین می‌روند.
- **تشخیص حساس با کلمه‌ها**: ممکن است خبر حساسی با کلمه‌ای خارج از فهرست بیاید. فهرست قابل افزودن است و
  `require_review` برای منبع‌های پرریسک هست؛ فاز ۲ `detect_sensitive_content` با AI را اضافه می‌کند.
- **حق نشر:** COPY پست کامل منبع را بازنشر می‌کند. فقط کانال‌هایی را منبع کنید که اجازهٔ بازنشر دارید؛ Attribution
  و لینک پست اصلی همیشه هست.
- **Free tierها** عوض می‌شوند یا سرویس را می‌خوابانند؛ بدون پشتیبان‌گیری، دیتابیس خودمیزبان در خطر است.
- **نرخ ارسال:** حداکثر حدود ۲۰ پیام در دقیقه به یک کانال؛ در ازدحام پست‌ها در صف می‌مانند (گم نمی‌شوند).

## TODOهای واقعی

**کارهای مالک (برای راه‌اندازی):**
1. ساخت ربات در @BotFather و کانال‌های منبع و مقصد (اول آزمایشی)؛ ربات را ادمین هر دو کند.
2. انتخاب دیتابیس (بالا) و ساخت Secretها در GitHub: `WANGER_RAPNEWS_BOT_TOKEN`، `WANGER_RAPNEWS_DATABASE_URL`،
   `WANGER_RAPNEWS_ADMIN_IDS` (variable). تا `WANGER_RAPNEWS_DATABASE_URL` نباشد workflow کاری نمی‌کند.
3. روی سرور: `bootstrap.sh`، پر کردن `/opt/wanger/env/wanger-rap-news.env` و اضافه کردن `wanger-rap-news` به
   `COMPOSE_PROFILES` (`deploy/README.md`). اختیاری: یک job در cron-job.org برای پشتیبان.
4. تست دستی `README.md` با کانال‌های آزمایشی.

**کد:**
- پشتیبان‌گیری خودکار اگر PostgreSQL روی سرور خودمیزبان شد.
- `/status` درخواست خودش را هم «پردازش‌نشده» می‌شمارد (فقط ظاهری).
- `views` و `forwards` خالی می‌مانند تا یک Telegram Client (MTProto) اضافه شود (فقط با تصمیم مالک؛ §۴).
- وقتی هستهٔ مشترک (فاز ۸ Wanger News) ساخته شد، `core/` با آن جایگزین شود (D-01).
- فاز ۲ به بعد طبق جدول بالا، هر کدام با دستور مالک.
