# Wanger Rap News — PLAN

فازها طبق مشخصات مالک. هر فاز فقط با دستور مالک شروع می‌شود؛ بعد از هر فاز گزارش و توقف.

| فاز | محدوده (مشخصات §۱۰–۱۱) | وضعیت |
|---|---|---|
| ۱ | کانال‌های منبع دستی ← مقصد: COPY کامل، آلبوم، لینک‌ها، Attribution، تکراری، ویرایش، بازبینی، توقف، دستورهای ادمین، `/health`، Docker | ✅ ساخته شد و مالک تأیید کرد (۱۴۰۵/۰۹/۳۰) |
| ۲ | منابع عمومی (RSS/وب)، فیلتر ارتباط با رپ هر زبان، ترجمه، خلاصه، REWRITE/SUMMARIZE/SMART واقعی (Gemini)، فرهنگ اصطلاحات؛ به درخواست مالک: هر زبان یک کانال (D-26) | ✅ ساخته شد و مالک تأیید کرد (۱۴۰۵/۱۰/۰۲) |
| ۳ | استخراج موجودیت‌ها، Story Clustering با pgvector، تکراری معنایی، تأیید چندمنبعی، Claim/Evidence | ✅ ساخته شد و مالک تأیید کرد (۱۴۰۵/۱۰/۰۳) |
| ۴ | خبر فوری، امتیاز اهمیت، ترند، Timeline هنرمند، Release و Diss Intelligence | ✅ ساخته شد و مالک تأیید کرد (۱۴۰۵/۱۰/۰۳) |
| ۵ | بازبینی کامل با سطح هر دسته، سیستم اصلاحیه، گزارش روزانه/هفتگی، آمار، سلامت منابع | ✅ ساخته شد و مالک تأیید کرد (۱۴۰۵/۱۰/۰۳) |
| ۶ | داشبورد وب، چند مقصد و مسیریابی (کانال‌های مسیر)، خروجی چندزبانه، اتصال به «بات مادر» | ✅ ساخته شد و مالک تأیید کرد (۱۴۰۵/۱۰/۰۳) |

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

## فاز ۲ — چه ساخته شد

- **منابع عمومی** (`sources/`): فید RSS/Atom و صفحهٔ وب (فهرست خبرها + الگوی لینک)، با اعتبار، اولویت، scope،
  حالت، بازبینی، فاصلهٔ خواندن و زبان؛ اولین خواندن خط پایه است (D-16)؛ سلامت هر منبع در `source_health`، عقب‌نشینی
  نمایی و یک هشدار بعد از ۳ خطای پیاپی.
- **امنیت خواندن** (D-17): محافظ SSRF در هر درخواست و هر redirect، اتصال به IP بررسی‌شده، سقف حجم و redirect،
  robots.txt طبق RFC 9309، تأیید شرایط سایت برای منبع وب (D-15).
- **مقاله‌ها** (`articles`): canonical URL، تکراری exact/near در هر زبان، فیلتر ارتباط قاعده + AI (D-19)، انتشار
  فقط تیتر + خلاصهٔ کوتاه + ≤۲۸۰ نویسه از متن منبع + لینک (D-18)، رعایت paywall و `nosnippet`.
- **AI** (D-21): `GeminiProvider` با خروجی JSON Schema، مدل جایگزین در 503، بودجهٔ روزانه و دقیقه‌ای، کلید خاموش
  `/settings ai off`؛ REWRITE / SUMMARIZE / SMART واقعی برای پست‌ها و خبرها؛ ترجمه به زبان کانال؛ promptهای v3؛
  post-check فارسی، انگلیسی و روسی؛ بررسی حساس بودن با AI برای خبر غیرفارسی (D-25)؛ حسابرسی در `summaries` و
  `translations` (D-24).
- **فرهنگ اصطلاحات** (D-23): `config/terminology.yaml` + `/addterm` و `/removeterm`؛ فقط اصطلاح‌های داخل متن به
  prompt می‌روند.
- **هر زبان یک کانال** (D-26، درخواست مالک): `config/languages.yaml` (فارسی و روسی)، `scene` برای هر منبع، قالب‌ها و
  برچسب‌های روسی، ویرایش در همان کانالی که پست منتشر شده (رفع باگ فاز ۱).
- **دستورها** (D-27): `/sources`، `/addsource`، `/source`، `/removesource`، `/fetch`، `/publish`، `/terms`،
  `/addterm`، `/removeterm`، `/settings`، `/removedestination`؛ `/approve`، `/reject`، `/retry`، `/post`،
  `/pending` و `/failed` برای خبرها هم؛ آمار منابع عمومی و مصرف AI در `/status` و `/stats`.
- **دیتابیس:** مهاجرت‌های `0002` (شش جدول تازه و `article_id` در چهار جدول) و `0003` (`scene`)؛ همه افزودنی.

## فاز ۳ — چه ساخته شد

- **رویداد = خوشهٔ خبر** (D-29): هر پست کانال و هر خبر سایت عضو یک رویدادِ زبانِ خودش می‌شود؛ embedding
  ‏`gemini-embedding-001` (CLUSTERING، ۷۶۸ بُعد، بودجهٔ جدا، D-30)، شباهت محافظه‌کارانه (cosine + نام مشترک + زمان
  + دسته). `/event <id> merge <id>` برای رویدادهایی که ماشین جدا نگه داشت.
- **تکراری معنایی** (D-31): «فلان رپر آلبوم جدیدش را منتشر کرد» و «آلبوم جدید فلان رپر منتشر شد» یک پست‌اند؛ تکراری
  قبل از نوشتن متن AI شناخته می‌شود، منتشر نمی‌شود ولی منبع دیگرِ همان خبر است؛ پست کانال و خبر سایت در یک رویداد.
- **ادعا و شاهد** (D-32): یک فراخوانی AI برای هر عضو؛ نام، نقل‌قول، مقدار و گوینده فقط اگر در خودِ متن باشند.
- **شش وضعیت** (D-33، D-35): 🟢 رسمی، 🔵 تأییدشده (دو منبع مستقل)، 🟡 گزارش، 🟠 شایعه، 🔴 تأییدنشده، ⚠️ متناقض؛
  خط «📌» فقط بالا می‌رود (با منبع دوم) و پیام منتشرشده در جا ویرایش می‌شود؛ تناقض: پیام به ادمین‌ها و نگه داشتن
  پستِ منتشرنشده.
- **فهرست هنرمندها** (D-34): نامزدهای AI («پیشنهادی») جدا از هنرمندهای تأییدشدهٔ ادمین؛ اطلاعات شخصی فقط از ادمین.
- **دستورها:** `/artists`، `/artist`، `/events`، `/event`.
- **دیتابیس:** مهاجرت `0004` با ۱۱ جدول تازه (`artists`، `artist_aliases`، `labels`، `tracks`، `albums`، `events`،
  `event_members`، `event_entities`، `claims`، `evidence`، `embeddings`)؛ افزودنی؛ روی PostgreSQL به pgvector نیاز دارد.

## فاز ۴ — چه ساخته شد

- **امتیاز اهمیت** (D-37): ۰ تا ۱۰۰ برای هر رویداد. میانگین وزن‌دار دسته، اولویت خبری هنرمند، منبع‌های مستقل،
  وضعیت، اولویت منبع و امتیاز AI. وزن‌ها در `pipeline.yaml`‌اند و نشانهٔ غایب از میانگین بیرون می‌ماند.
- **خبر فوری «🚨»** (D-38): فقط برای خبر رسمی یا تأییدشده، مهم و تازه. با دو سقف (ساعتی و روزانه) و کلید ادمین
  `/settings breaking off`. موقع انتشار روی همان پیام می‌آید، یا بعد از منبع دوم با یک بار ویرایش پیام منتشرشده.
- **ترند** (D-39): منبع‌های مستقل پنجره در برابر نرخ معمول. `/trending` و یک عکس ساعتی در `trending_topics`.
- **خط زمانی هنرمند:** `/timeline`، با وضعیت هر خبر، «🚨» و «⚔️».
- **Release Intelligence** (D-40): جزئیات انتشار هر اثر از نقل‌قول عینی. هر فیلد وضعیت خودش را دارد و فقط فیلد
  رسمی یا تأییدشده به ستون می‌رود. تاریخ شمسی تبدیل می‌شود و پلتفرم از لینک‌ها هم خوانده می‌شود. دستورها:
  `/releases` و `/release`.
- **دیس و بیف** (D-41): فقط از ادعای صریح منبع ثبت می‌شود. بدون منبع کافی «تأییدنشده (Unconfirmed)» است. دستورها:
  `/disses` و `/beef`.
- **دیتابیس:** مهاجرت `0005`، افزودنی: دو جدول تازه (`trending_topics` و `disses`)، به‌علاوهٔ
  `events.importance_details` و `breaking_at` روی پست‌ها و خبرها.

## فاز ۵ — چه ساخته شد

- **سطح بازبینی هر دسته** (D-42): خودکار، نیمه‌خودکار یا دستی، در `pipeline.yaml` یا با `/review`.
  - خبری با چند دسته سخت‌گیرانه‌ترین سطح را می‌گیرد.
  - خبر نیمه‌خودکار کارت می‌گیرد و اگر تا `semi_delay_minutes` (۳۰ دقیقه) کسی رد نکند، خودش منتشر می‌شود.
  - دسته‌های حساس (مرگ، بازداشت، حقوقی، آزادی از بازداشت، آسیب) همیشه دستی‌اند (🔒، قانون طلایی ۸).
  - در شروع `controversy` نیمه‌خودکار است.
- **سیستم اصلاحیه** (D-43): `/correct <id> edit|delete|<متن>` و `/corrections`.
  - ویرایش در جای خود پیام؛ اگر تلگرام نپذیرد، طبق `edit_fallback` کانال یا «⚠️ اصلاح خبر» یا فقط ثبت.
  - حذف تا ۴۸ ساعت (محدودیت تلگرام). بعد از آن یک یادداشت «این خبر از سوی کانال پس گرفته شد».
  - یادداشت «⚠️ اصلاح خبر» زیر خبر، با منبع اصلی.
  - خبر پس‌گرفته دیگر ویرایش نمی‌شود و در گزارش روزانه نمی‌آید.
- **گزارش روزانه «🎤 Wanger Persian Rap Daily»** (D-44): هر کانال ساعت ۲۱ به وقت خودش.
  - تاریخ شمسی برای کانال فارسی و میلادی برای روسی.
  - هر رویداد یک خط: تیتر، «📌»، منبع، و لینک به پیام خودِ کانال.
  - روزی یک بار (کلید `daily:<chat>:<تاریخ>`). کمتر از ۳ خبر یعنی آن روز گزارشی نیست.
  - دستورها: `/daily preview|send|status` و `/settings daily`.
- **گزارش هفتگی** (D-45): جمعه ساعت ۲۰ به وقت تهران، فقط برای ادمین‌ها: آمار، مهم‌ترین خبرها، هنرمندان پرخبر، آثار،
  دیس‌ها و سلامت منابع. دستورها: `/weekly [send]` و `/settings weekly`.
- **آمار و سلامت منابع** (D-46): `/analytics [روز]` و `/sourcehealth` (⚠️ خطای پشت‌سرهم، 💤 منبع بی‌خبر).
- **دیتابیس:** مهاجرت `0006`، افزودنی: جدول `corrections`، به‌علاوهٔ `auto_approve_at` و `withdrawn_at` روی پست‌ها
  و خبرها (۳۳ جدول).

## فاز ۶ — چه ساخته شد

- **کانال‌های مسیر** (D-47): کانال اصلی هر زبان مثل قبل همهٔ خبرهای آن زبان را می‌گیرد. هر کانال دیگر با یک قاعده
  نسخه‌ای از خبرهای منتشرشده می‌گیرد، مثلاً «انتشار ← کانال A، خبر فوری ← A و B».
  - قاعده: صحنه‌ها (زبان خبرها) و یکی از شرط‌ها: دسته‌ها، خبر فوری، یا حداقل اهمیت. بدون شرط یعنی همهٔ خبرهای آن
    صحنه‌ها. هر شرط به‌تنهایی کافی است.
  - دستورها: `/route add @channel [زبان]`، `/route @channel scenes|categories|breaking|importance …`،
    `/route @channel on|off`، `/route remove @channel` و `/routes`.
  - فقط خبرهای بعد از قاعده: هر تغییر قاعده از همان لحظه است و خبرهای قبلی دوباره بررسی نمی‌شوند.
  - هر خبر در هر کانال یک بار (کلید `route:<chat>:<item>`)، با قالب و CTA خودِ کانال مسیر، و آلبوم یکجا.
  - کانال منبع هیچ‌وقت کانال مسیر نمی‌شود (قانون طلایی ۵)، و پست‌های کانال مسیر هیچ‌وقت خبر نمی‌شوند.
  - نسخه دنبال خبرش می‌رود: پس‌گرفتن (حذف تا ۴۸ ساعت، بعد یادداشت)، ویرایش ادمین و خط «📌» (ویرایش در جای خود)،
    و یادداشت ادمین. خبری که منتظر تصمیم ادمین است (ویرایش حساس منبع) در این مدت نسخه نمی‌گیرد.
- **خروجی چندزبانه** (D-48): کانالی به زبان دیگر متن AI به زبان خودش می‌گیرد.
  - ترجمه از متن منتشرشده است: اصلاح ادمین، وگرنه متن منبع. نقل‌قول ترجمه‌شده نشان «ترجمهٔ نقل‌قول اصلی» را دارد
    و بررسی قطعی (عدد، تاریخ، نام) روی آن اجرا می‌شود.
  - اگر خبر حساس بوده، بازبینی شده، یا بررسی قطعی چیزی دیده، ترجمه منتظر «✅ انتشار ترجمه» ادمین می‌ماند.
  - بدون AI صبر می‌کند و بعد کنار می‌رود. متن منبع هیچ‌وقت به زبان دیگر منتشر نمی‌شود.
  - هر متن AI در `summaries` / `translations` می‌ماند.
- **داشبورد وب فقط‌خواندنی** (D-49): `/dashboard` در نقش app؛ صفحه‌های نمای کلی، خبرها، بازبینی، رویدادها، منابع،
  اصلاحیه‌ها و مسیرها، فارسی و راست‌به‌چپ.
  - خاموش است تا `WANGER_RAPNEWS_DASHBOARD_TOKEN` (۳۲ نویسه یا بیشتر) تنظیم شود؛ بدون آن صفحه ۴۰۴ است.
  - ورود با توکن، کوکی امضاشده (HttpOnly، Secure، SameSite=Strict)، قفل بعد از ۵ تلاش ناموفق، هدرهای امنیتی
    کامل و بدون هیچ اسکریپتی.
  - هیچ دکمهٔ تصمیمی ندارد: هر تصمیم در ربات تلگرام گرفته می‌شود. فقط از راه تونل SSH یا HTTPS باز شود.
- **اتصال به «بات مادر»** (D-50): نقطهٔ اتصال `ecosystem/mother.py`.
  - با `WANGER_RAPNEWS_MOTHER_URL` (https) و `WANGER_RAPNEWS_MOTHER_SECRET` (۳۲ نویسه یا بیشتر) روشن می‌شود.
  - رویدادهای امضاشده (HMAC-SHA256) می‌فرستد: `news.published`، `news.copied`، `news.corrected`،
    `daily.published`؛ فقط آنچه کانال‌ها نشان می‌دهند.
  - دست‌کم یک بار (هر رویداد شناسهٔ ثابت دارد)، با عقب‌نشینی نمایی بعد از خطا. یک‌طرفه است: ربات از بات مادر
    دستوری نمی‌گیرد.
- **دیتابیس:** مهاجرت `0007`، افزودنی: جدول‌های `routes` و `route_copies` (۳۵ جدول).

## پیگیری‌های بعد از فاز ۶ — نسخهٔ 0.6.1 (TODOهای کدی که خبر واقعی لازم نداشتند)

بدون migration تازه؛ فاز همان ۶ می‌ماند.

- **پست کانالی که زبانش کانال مقصد ندارد** (D-51): بدون AI منتظر می‌ماند. با `/setdestination` همان لحظه بیدار
  می‌شود. پستی که بیش از ۴۸ ساعت منتظر مانده، منتشر نمی‌شود.
- **`/event <id> split <خبر>`** (D-52): خبری که اشتباهی به یک رویداد پیوسته، با شواهدش رویداد خودش را می‌گیرد.
  - خبر اصلیِ رویداد و کپی دقیق/نزدیک جدا نمی‌شوند.
  - رفع باگ: ادغام رویدادی که دیس دارد روی PostgreSQL خطای کلید خارجی می‌داد.
- **یادداشت ادمین زیر نسخهٔ ترجمه‌شده** (D-53): فقط ترجمه، با post-check، و وقتی لازم باشد با ✅ ادمین
  (`rn:a:<copy>.<note>`).
- **بررسی حساس بودن با AI برای پست و ویرایشِ غیرفارسی** (D-54): جواب «حساس» یا جواب‌نیامده یعنی بازبینی انسانی.
- **سه اصلاح کوچک:**
  - `/analytics` کانال مسیر را با نام و زبانش نشان می‌دهد.
  - `/status` درخواست خودش را «پردازش‌نشده» نمی‌شمارد.
  - کارت بازبینی نسخهٔ ترجمه‌شده با همان شمارشی بریده می‌شود که تلگرام دارد (نویسه‌های دیدنی). تگ‌ها و
    entityها سالم می‌مانند؛ قبلاً HTML خام در ۳۸۹۰ نویسه بریده می‌شد.

## پیگیری‌های بعد از فاز ۶ — نسخهٔ 0.6.2 (بقیهٔ TODOهای کدی که خبر واقعی لازم ندارند)

فاز همان ۶ می‌ماند.

- **ادغام رویداد و آنچه منتظر است** (D-55): پست یا خبرِ منتظرِ طرف دیگر «تکراری» خبر اصلی می‌شود. اگر فقط رویداد
  ادغام‌شده منتشر شده بود، خبر اصلی همان می‌شود. آنچه تأیید یا منتشر شده، دست نمی‌خورد و در پاسخ نامش می‌آید.
- **ویرایش منبع بعد از استخراج ادعا** (D-56): شاهدی که نقل‌قولش در متن ویرایش‌شده نیست حذف می‌شود (بدون AI)، و
  دو دقیقه بعد AI متن تازه را یک بار می‌خواند. برای هر خبر حداکثر ۵ بار (`facts_max_edits`).
- **اثری که هنوز نیامده** (D-57): اگر AI بگوید «منتشر شد» و نقل‌قولش «به‌زودی»، soon یا скоро داشته باشد، آن برداشت
  کنار می‌رود (فهرست `upcoming` در `classification.yaml`).
- **اصلاح دستی اثر** (D-58): `/release a12 date ۱۴۰۵/۰۹/۲۵`، `status`، `url`، `feat`، `producer`، `platform` و
  `artist`. منبع بعدی آن را عوض نمی‌کند. با `-` برمی‌گردد به آنچه منبع‌ها می‌گویند.
- **گزارش هفتگی بعد از خطا** (D-59): ادمینی که ارسالش خطا داد، ۳۰ دقیقه بعد دوباره می‌گیرد (تا ۵ بار). هیچ ادمینی
  دو بار نمی‌گیرد. `run-once --no-telegram` دیگر گزارش روزانه یا هفتگی را «نامعلوم» نمی‌کند.
- **گزارش روزانهٔ کانال مسیر** (D-60): فهرست نسخه‌هایی که آن کانال نشان داده، به زبان خودش، با لینک پیام نسخه. AI
  تازه‌ای در کار نیست. `daily.routed: false` آن را خاموش می‌کند.
- **قفل ورود ناموفق داشبورد بعد از راه‌اندازی دوباره می‌ماند** (D-61): در `settings`، زیر HMAC نشانی با کلیدی
  از توکن. اگر پایگاه داده خطا بدهد، شمارش حافظه تصمیم می‌گیرد.
- **فرهنگ اصطلاحات برای هر زبان** (D-62): `/terms ru`، `/addterm ru …`، `/removeterm ru …`. متن فارسی اصطلاح روسی
  را از روی شکل فارسی‌اش پیدا می‌کند («آلبوم» ← Album)، ولی فقط شکل روسی به prompt می‌رود. فهرست روسی خالی است
  تا ادمین‌ها پرش کنند.
- **ترند و خط زمانی بدون AI** (D-63): هنرمند تأییدشده‌ای که نوشتارش عیناً در متن خبر آمده، «نام برده شده» به
  رویداد وصل می‌شود. پیش‌فرض فقط نوشتار لاتین یا سیریلیکِ با حرف بزرگ است؛ `/artists match <id> on|off|default`.
  خط زمانی هر رویداد را یک بار نشان می‌دهد، با قوی‌ترین نقش.
- **دیتابیس:** مهاجرت `0008`: ستون `terminology.language` و یکتایی (زبان، اصطلاح). اصطلاح‌های موجود فارسی می‌شوند.

## معیارهای پذیرش فاز ۶ (مشخصات §۱۱)

| # | نیاز فاز ۶ | چطور بررسی شد |
|---|---|---|
| ۱ | چند Destination با Channel Routing (مثلاً Release ← A، Breaking ← A + B) | `test_a_routed_channel_gets_a_copy_with_its_own_cta_once`، `test_rules_never_reach_back_and_any_condition_is_enough`، `test_the_main_channel_is_not_given_its_own_news`، `test_any_one_condition_is_enough` |
| ۲ | هیچ پستی دو بار منتشر نمی‌شود و مقصد منبع نمی‌شود (قواعد ۵ و ۶) | `test_a_routed_channel_gets_a_copy_with_its_own_cta_once`، `test_a_routed_channels_posts_are_never_news` |
| ۳ | خروجی چندزبانه بی‌آنکه AI چیزی بسازد (قواعد ۲، ۳ و ۸) | `test_a_translated_copy_is_an_ai_text_in_the_channels_language`، `test_a_reviewed_news_translation_waits_for_an_admins_ok`، `test_without_ai_a_translated_copy_waits_then_is_skipped`، `test_a_translation_waits_for_an_admin_when_the_news_needed_one` |
| ۴ | نسخه‌ها دنبال اصلاحیه می‌روند (حذف، ویرایش، یادداشت) | `test_a_withdrawn_news_takes_its_copies_with_it`، `test_a_copy_older_than_48_hours_gets_a_withdrawal_note`، `test_an_admins_edit_and_note_reach_the_copy`، `test_a_post_waiting_for_a_human_is_never_copied_meanwhile` |
| ۵ | Web Dashboard امن | `test_without_a_token_there_is_no_dashboard`، `test_the_dashboard_needs_the_token_and_a_signed_cookie`، `test_every_dashboard_response_has_the_security_headers`، `test_failed_logins_lock_the_address_out`، `test_the_dashboard_shows_the_news_escaped_and_no_secret`، `test_a_session_cookie_is_signed_expires_and_never_holds_the_token` |
| ۶ | اتصال به «بات مادر» (فعلاً یک نقطهٔ اتصال) | `test_the_mother_bot_gets_signed_events_of_what_was_published`، `test_a_refused_delivery_waits_and_comes_again_with_the_same_ids`، `test_without_the_mother_settings_nothing_is_sent`، `test_the_signature_covers_the_timestamp_and_the_exact_body` |
| ۷ | مهاجرت افزودنی، بالا و پایین | `test_migrations_on_an_empty_sqlite_database`، `test_migrations_on_an_empty_postgres_database` (بدون drift با مدل‌ها) |

## معیارهای پذیرش فاز ۵ (مشخصات §۱۱)

| # | نیاز فاز ۵ | چطور بررسی شد |
|---|---|---|
| ۱ | سطح بازبینی Automatic / Semi-Automatic / Manual برای هر دسته | `test_a_semi_post_waits_for_a_veto_then_goes_out_by_itself`، `test_a_rejected_or_approved_semi_post_is_decided_by_the_admin`، `test_review_levels_change_but_sensitive_categories_stay_manual`، `test_a_semi_article_goes_out_after_the_delay_and_can_be_corrected`، `test_the_strictest_category_wins_and_sensitive_ones_are_always_manual` |
| ۲ | خبر حساس همیشه با بازبینی انسانی (قاعدهٔ ۸) | `test_a_sensitive_category_cannot_be_configured_below_manual`، `test_review_levels_change_but_sensitive_categories_stay_manual` (🔒)، `test_a_level_only_adds_review` |
| ۳ | Correction: Edit | `test_correct_edit_rewrites_the_published_message`، `test_a_semi_article_goes_out_after_the_delay_and_can_be_corrected` |
| ۴ | ویرایش ناموفق ← fallback قابل تنظیم (Log یا «⚠️ اصلاح خبر»؛ مشخصات §۴) | `test_a_refused_edit_falls_back_as_the_channel_says` |
| ۵ | Correction: Delete (و محدودیت ۴۸ ساعت) | `test_delete_within_48_hours_removes_the_news_for_good`، `test_delete_after_48_hours_is_a_withdrawal_note` |
| ۶ | «⚠️ اصلاح خبر» با منبع اصلی (قاعدهٔ ۴) | `test_a_note_goes_under_the_news_with_its_source` |
| ۷ | ورودی ادمین معتبرسنجی و متن بریده نمی‌شود | `test_correct_refuses_unpublished_news_and_bad_input`، `test_correct_arguments`، `test_a_long_correction_reaches_the_service_whole` |
| ۸ | Daily Brief «🎤 Wanger Persian Rap Daily»، یک بار در روز | `test_the_daily_brief_lists_the_days_news_once`، `test_too_few_news_means_no_brief_and_withdrawn_news_is_left_out`، `test_the_admins_switch_stops_the_brief`، `test_jalali_dates_round_trip`، `test_one_line_per_event_the_most_important_first` |
| ۹ | Weekly Report | `test_the_weekly_report_goes_to_the_admins_once` |
| ۱۰ | Analytics پایه و Source Health | `test_analytics_and_source_health`، `test_source_health_warns_about_a_failing_site` |
| ۱۱ | مهاجرت افزودنی، بالا و پایین | `test_migrations_on_an_empty_sqlite_database`، `test_migrations_on_an_empty_postgres_database` (بدون drift با مدل‌ها) |

## معیارهای پذیرش فاز ۴ (مشخصات §۱۱)

| # | نیاز فاز ۴ | چطور بررسی شد |
|---|---|---|
| ۱ | امتیاز اهمیت ۰–۱۰۰ با وزن قابل تنظیم | `test_importance_is_the_weighted_mean_of_the_signals_it_has`، `test_a_missing_signal_leaves_the_mean_it_never_counts_as_zero` |
| ۲ | Artist News Priority فقط برای ترتیب خبر | `test_a_second_source_makes_it_breaking_and_the_published_post_gets_the_mark` (اولویت ۹۵ در جزئیات اهمیت) |
| ۳ | خبر فوری 🚨؛ هرگز شایعه | `test_an_official_post_goes_out_breaking_and_a_rumour_never_does`، `test_breaking_needs_importance_a_strong_line_a_fresh_event_and_room` |
| ۴ | سقف و کلید خاموش | `test_the_caps_and_the_admins_switch` |
| ۵ | ترند با پنجرهٔ قابل تنظیم | `test_trends_compare_the_window_with_the_baseline_rate`، `test_trending_names_and_the_artist_timeline`، `test_the_collector_stores_a_trending_snapshot` |
| ۶ | Timeline هنرمند | `test_trending_names_and_the_artist_timeline` |
| ۷ | Release Intelligence با وضعیت هر فیلد | `test_release_fields_each_with_its_status`، `test_one_source_reports_a_release_two_independent_ones_confirm_it`، `test_only_a_full_date_is_read` |
| ۸ | دیس بدون منبع کافی `Unconfirmed` | `test_a_diss_is_unconfirmed_until_a_second_source`، `test_a_diss_stands_only_on_a_diss_or_beef_claim_and_needs_a_strong_line` |
| ۹ | AI چیزی نمی‌سازد (قاعدهٔ ۲) | `test_release_details_are_kept_only_inside_the_works_own_quote`، `test_a_release_quote_must_be_in_the_text_and_name_its_work` |

## معیارهای پذیرش فاز ۳ (مشخصات §۷، §۱۱)

| # | نیاز فاز ۳ | چطور بررسی شد |
|---|---|---|
| ۱ | استخراج Artist، Producer، Label، Track، Album، Event | `test_verbatim_names_and_claims_are_kept`، `test_candidates_events_and_a_merge` |
| ۲ | Story Clustering با embedding و pgvector | `test_the_same_news_from_two_channels_is_published_once` (SQLite و PostgreSQL با pgvector) |
| ۳ | تکراری معنایی؛ دو جملهٔ مشخصات §۷ یک پست | همان تست + `test_an_article_about_a_published_post_is_not_published_again` |
| ۴ | Claim → Evidence → Source → Confidence | `test_two_independent_sources_confirm_and_the_published_line_is_raised` |
| ۵ | شش وضعیت | `test_the_six_states`، `test_different_dates_or_numbers_conflict_other_values_are_versions` |
| ۶ | یک منبع به‌تنهایی تأیید نمی‌کند | `test_one_origin_never_confirms_by_itself`، `test_one_channel_twice_is_one_origin` |
| ۷ | AI چیزی نمی‌سازد (قاعدهٔ ۲) | `test_invented_facts_are_dropped`، `test_an_invented_quote_is_never_evidence` |
| ۸ | تناقض به انسان | `test_a_conflict_goes_to_the_admins_and_holds_the_unpublished_post` |
| ۹ | اطلاعات تأییدنشدهٔ افراد ذخیره نمی‌شود (قاعدهٔ ۹) | `test_the_artist_registry_is_the_admins` |

## معیارهای پذیرش فاز ۲ (مشخصات §۱۱)

| # | نیاز فاز ۲ | چطور بررسی شد |
|---|---|---|
| 1 | منبع RSS/Web با اعتبار و اولویت قابل تنظیم | `test_addsource_registers_a_feed_and_its_first_read_is_a_baseline`، `test_source_settings_are_validated`، `test_a_web_source_needs_the_terms_and_a_channel_for_its_language`، `test_web_source_baseline_then_new_pages` |
| 2 | فقط تیتر + خلاصه + excerpt محدود + لینک؛ بدون کپی محتوای پولی | `test_first_fetch_is_a_baseline_then_new_items_are_published_once`، `test_web_page_snippet_rules_and_paywall`، `test_excerpt_rules`، `test_paywalled_page_keeps_metadata_only` |
| 3 | robots و شرایط سایت | `test_robots_txt_disallow_is_respected`، `test_our_own_robots_group_is_followed`، `test_web_source_needs_the_admins_terms_confirmation`، `test_publish_follows_robots_and_reports_a_broken_link`، تست‌های واحد robots |
| 4 | URL validation و SSRF (private، loopback، metadata، redirect، حجم) | `test_guard_blocks`، `test_every_redirect_hop_is_checked`، `test_redirect_to_a_name_resolving_privately_is_blocked`، `test_size_limit_on_declared_and_streamed_bodies`، `test_gzip_bomb_stops_at_the_limit`، `test_a_source_on_a_private_address_is_never_requested`، `test_addsource_refuses_internal_and_malformed_links`، `test_precheck` |
| 5 | نرمال‌سازی و تکراری | `test_canonical_urls_and_keys`، `test_exact_duplicate_on_another_site_is_left_out`، `test_duplicates_are_found_within_one_language_only`، `test_publish_of_a_duplicate_page_tells_the_admins` |
| 6 | فیلتر ارتباط | `test_mixed_source_relevance_filter`، `test_relevance_rules`، `test_relevance_follows_the_channels_scene`، `test_ambiguous_words_are_not_topics` |
| 7 | ترجمه و خلاصه؛ REWRITE/SUMMARIZE/SMART واقعی | `test_article_summary_is_short_direct_and_uses_glossary_and_cap`، `test_smart_translates_into_the_channels_language`، `test_gemini_request_shape_and_answer`، `test_gemini_writes_in_the_channels_language` |
| 8 | AI چیزی نمی‌سازد؛ نقل‌قول ترجمه‌شده برچسب دارد | `test_postcheck_sends_an_invented_number_to_review`، `test_postcheck_translations`، `test_postcheck_reads_russian_numbers_and_months`، `test_postcheck_translated_quotes_need_the_channels_mark` |
| 9 | خبر حساس و عدد استریم بدون بازبینی منتشر نشود | `test_sensitive_english_item_waits_for_a_human`، `test_ai_says_sensitive_for_a_foreign_item`، `test_stream_numbers_need_a_human`، `test_stream_numbers_in_an_ai_post_wait_for_a_human` (پست کانال، D-28)، `test_russian_sensitive_words_are_found` |
| 10 | فرهنگ اصطلاحات قابل تنظیم | `test_the_admins_terms`، `test_admin_terms_override_and_switch_off`، `test_glossary_finds_only_terms_in_the_text` |
| 11 | دو بار منتشر نشود؛ ارسال نامعلوم تکرار نشود | `test_first_fetch_is_a_baseline_then_new_items_are_published_once` (بخش آخر)، `test_an_uncertain_send_is_never_repeated`، `test_publish_reads_the_page_and_publishes_it` |
| 12 | بودجه و خرابی AI | `test_an_exhausted_ai_budget_makes_articles_wait`، `test_a_failing_ai_is_retried_then_a_dead_letter`، `test_daily_budget_stops_calls`، `test_settings_switch_the_sources_and_the_ai` |
| 13 | هر زبان کانال خودش (درخواست مالک) | `test_a_russian_channel_gets_the_russian_sources_posts_in_russian`، `test_russian_articles_are_read_only_with_a_russian_channel`، `test_setdestination_replaces_only_the_channel_of_the_same_language`، `test_an_edit_goes_to_the_channel_the_post_was_published_in` |
| 14 | دستورهای ادمین و بازبینی خبرها | `test_articles_in_the_review_commands`، `test_failed_articles_are_listed_and_retried`، `test_publish_*`، `test_a_stranger_cannot_use_the_source_commands` |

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
§۳). به‌علاوه PostgreSQL با pgvector (از فاز ۳ لازم است) و Redis اختیاری. اعداد زیر مال زمان نوشتن است (آذر ۱۴۰۵) و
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
| PostgreSQL در Docker روی همان سرور (ایمیج `pgvector/pgvector:pg16`) | رایگان، بدون سقف ساعت، نزدیک‌ترین | پشتیبان‌گیری با خودتان (TODO)؛ روی e2-micro حافظه کم است |

**Redis:** لازم نیست (D-03). روی سرور مشترک ربات با یک سرویس `serve` اجرا می‌شود (هر سه نقش در یک پروسه) و
بیدارباش‌ها داخل حافظه است. Upstash Free (۵۰۰ هزار دستور در ماه) برای سه پروسهٔ جدا که هر ۳۰ ثانیه PING هم
می‌فرستند تنگ است؛ اگر روزی لازم شد، یک `redis` در Docker روی همان سرور.

**پیشنهاد:** سرور مشترک + Supabase Free (یا PostgreSQL در Docker روی Oracle) + بدون Redis + GitHub Actions به‌عنوان
پشتیبان. سرویس `wanger-rap-news` در `deploy/docker-compose.yml` پشت profile است و تا مالک روشنش نکند اجرا نمی‌شود.

## ریسک‌ها

- **محدودیت‌های تلگرام** (`ARCHITECTURE.md` §۴): ربات باید ادمین منبع باشد؛ تاریخچهٔ قبل از ادمین شدن را نمی‌بیند؛
  حذف، بازدید و forward را نمی‌بیند؛ updateهای خوانده‌نشده بعد از ۲۴ ساعت از بین می‌روند.
- **تشخیص حساس با کلمه‌ها**: ممکن است خبر حساسی با کلمه‌ای خارج از فهرست بیاید. فهرست قابل افزودن است و
  `require_review` برای منبع‌های پرریسک هست؛ فاز ۲ برای خبر سایتِ غیرفارسی `detect_sensitive_content` با AI را
  اضافه کرد (D-25)؛ پست کانال تلگرامِ غیرفارسی و ویرایشش هم حالا با AI سنجیده می‌شود (D-54)، ولی ربات بدون AI
  فقط فهرست کلمات (فارسی، انگلیسی، روسی) را دارد.
- **منابع عمومی:** ساختار سایت‌ها عوض می‌شود (منبع وب ممکن است دیگر خبری پیدا نکند؛ سلامت منبع و هشدار هست)؛
  سایت ممکن است robots.txt یا شرایطش را عوض کند (robots هر ۲۴ ساعت دوباره خوانده می‌شود؛ شرایط را ادمین باید
  گاهی دوباره ببیند). سطح رایگان Gemini را Google عوض می‌کند (بودجه در `pipeline.yaml`).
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

**کارهای مالک برای فاز ۲:**
5. کلید Gemini: در Google AI Studio یک کلید برای **همین ربات** بسازد و آن را به‌عنوان Secret
   `WANGER_RAPNEWS_GEMINI_API_KEY` در GitHub و در `/opt/wanger/env/wanger-rap-news.env` روی سرور بگذارد. بدون آن
   ربات کار می‌کند ولی خبرهای سایت‌ها و پست‌های حالت AI منتظر تأیید می‌مانند.
6. انتخاب منابع عمومی (`/addsource`)؛ برای هر منبع وب، خواندن شرایط سایت و بعد `/source <id> terms on`.
7. کانال روسی (یا هر زبان دیگر): کانال بسازد، ربات را ادمین کند، `/setdestination @channel ru`، بعد منبع‌های روسی با
   `/addsourcechannel @x ru` یا `/addsource <لینک> ru`.
8. اختیاری: نام هنرمندهای هر صحنه را در `config/languages.yaml` (`artists`) اضافه کند تا فیلتر ارتباط دقیق‌تر شود.

**کارهای مالک برای فاز ۶ (همه اختیاری):**
9. کانال مسیر: کانال را بسازد، ربات را با اجازهٔ «ارسال» و «ویرایش» ادمین کند، بعد `/route add @channel [زبان]` و
   شرط‌ها (مثلاً `/route @channel categories album,ep,single`). برای زبان دیگر کلید Gemini لازم است.
10. داشبورد: یک توکن بسازد (`python -c "import secrets; print(secrets.token_urlsafe(32))"`)، آن را
    `WANGER_RAPNEWS_DASHBOARD_TOKEN` در `/opt/wanger/env/wanger-rap-news.env` بگذارد و از راه تونل SSH باز کند:
    `ssh -L 8082:127.0.0.1:8082 <سرور>` و بعد `http://localhost:8082/dashboard`. هرگز پورت را روی اینترنت باز نکند.
11. «بات مادر»: وقتی ساخته شد، نشانی https و یک کلید ۳۲ نویسه‌ای را `WANGER_RAPNEWS_MOTHER_URL` و
    `WANGER_RAPNEWS_MOTHER_SECRET` بگذارد؛ گیرنده امضا را بررسی کند (`ecosystem/mother.py`).

**کد:**
- پشتیبان‌گیری خودکار اگر PostgreSQL روی سرور خودمیزبان شد.
- ~~پست کانال تلگرامی که زبانش هنوز کانال مقصد ندارد پردازش می‌شود (با AI) و صفش یکجا منتشر می‌شود~~ — ساخته شد
  (D-51): بدون AI منتظر کانال می‌ماند و پستی که بیش از ۴۸ ساعت منتظر مانده، منتشر نمی‌شود.
- ~~بررسی حساس بودن با AI برای پست غیرفارسیِ کانال تلگرام (مثل D-25)~~ — ساخته شد (D-54): پست و ویرایش
  غیرفارسی؛ جواب «حساس» یا جواب‌نیامده یعنی بازبینی انسانی. یک درخواست AI به ازای هر پست.
- ~~تکراریِ بین پست کانال و خبر سایت~~ — در فاز ۳ ساخته شد (D-31).
- **فاز ۳:** آستانه‌های شباهت (`min_cosine` ۰٫۸۶، `strong_cosine` ۰٫۹۳) روی embedding واقعیِ خبرهای رپ کالیبره
  نشده‌اند (تست‌ها با بردار ساختگی‌اند). بعد از یکی دو هفته کار، امتیازهای ذخیره‌شده در `event_members.similarity`
  را ببینید و در `pipeline.yaml` تنظیم کنید.
- ~~**فاز ۳:** ویرایشِ منبع بعد از استخراج ادعا، ادعاها را دوباره استخراج نمی‌کند~~ — ساخته شد (D-56): شاهدی که
  متن ویرایش‌شده دیگر ندارد حذف می‌شود (بدون AI)، و AI متن تازه را یک بار دیگر می‌خواند.
- ~~**فاز ۳:** ادغام دو رویداد با دستور ادمین پست‌های منتظرِ رویداد ادغام‌شده را خودکار «تکراری» نمی‌کند (ادمین
  رد می‌کند)~~ — ساخته شد (D-55): آنچه منتظر است تکراریِ خبر اصلیِ رویداد ادغام‌شده می‌شود؛ اگر فقط طرف دیگر
  منتشر شده بود، خبر اصلی همان می‌شود.
- ~~**فاز ۳:** جدا کردن یک خبر از رویدادی که اشتباهی به آن پیوسته (split) دستور ندارد~~ — ساخته شد (D-52):
  `/event <id> split <شناسه>`؛ انتشار خبرِ جداشده همچنان با `/approve` است.
- **فاز ۴:** آستانهٔ خبر فوری (`breaking.min_importance` ۷۵) و وزن‌های اهمیت روی خبرهای واقعی کالیبره نشده‌اند.
  جزئیات هر امتیاز در `events.importance_details` و `/event` هست؛ بعد از چند هفته از روی آن‌ها تنظیم شود.
- ~~**فاز ۴:** ترند و خط زمانی فقط نام‌هایی را می‌بینند که AI در خبرها پیدا کرده؛ بدون کلید Gemini هر دو خالی‌اند~~
  — ساخته شد (D-63): بدون AI، هنرمند تأییدشده‌ای که نوشتارش عیناً در متن آمده «نام برده شده» به رویداد وصل می‌شود
  (پیش‌فرض فقط لاتین یا سیریلیکِ با حرف بزرگ؛ `/artists match <id> on` همهٔ نوشتارها).
- ~~**فاز ۴:** وضعیت انتشار (`released` یا `announced`) برداشت AI از یک نقل‌قول عینی است. فقط با منبع رسمی یا دو منبع
  مستقل به ستون می‌رود، ولی یک بررسی واژه‌ای (مثل «به‌زودی» و «soon») می‌تواند آن را محکم‌تر کند~~ — ساخته شد
  (D-57): نقل‌قولی با «به‌زودی»، soon یا скоро نه اثر را «منتشرشده» می‌کند و نه ادعای «انتشار رخ داد» را نگه می‌دارد.
- ~~**فاز ۴:** ادمین هنوز نمی‌تواند فیلدهای یک اثر را دستی درست کند (مثل `/release a12 date …`)؛ فعلاً فقط از
  منبع‌ها پر می‌شوند~~ — ساخته شد (D-58): `/release a12 date|status|url|feat|producer|platform|artist …`.
- **فاز ۴:** متن `/help` به ۳۰۰۷ نویسه از سقف ۴۰۹۶ رسیده؛ دستورهای فاز ۵ و ۶ راهنما را چندبخشی می‌کنند. (فاز ۵:
  ۳۷۱۷ نویسه. اگر از ۴۰۹۶ بگذرد، `split_reply` آن را در چند پیام می‌فرستد.) 0.6.2: ۴۲۵۴ واحد UTF-16، یعنی دو پیام
  (هر بخش حداکثر ۴۰۰۰، فقط بین خط‌ها بریده می‌شود).
- **فاز ۵:** مهلت نیمه‌خودکار در چرخهٔ worker بررسی می‌شود. اگر سرور خاموش باشد و فقط پشتیبان GitHub Actions کار کند،
  انتشار ممکن است تا فاصلهٔ اجرای آن (حدود ۵ دقیقه) دیرتر شود.
- **فاز ۵:** بعد از `/correct … edit` متن ادمین متن خبر است. ویرایش بعدی منبع آن را عوض نمی‌کند (ثبت می‌شود)، تا
  اصلاح ادمین گم نشود. ادمین می‌تواند دوباره `/correct … edit` بفرستد.
- **فاز ۵:** خبری که در چند پیام منتشر شده، فقط وقتی در جای خود ویرایش می‌شود که شمار و نوع پیام‌هایش عوض نشود.
  وگرنه طبق `edit_fallback` عمل می‌شود.
- **فاز ۵:** تغییر سطح با `/review` فقط روی خبرهای تازه اثر دارد. خبر منتظر، سطحی را که گرفته نگه می‌دارد.
- **فاز ۵:** ترتیب گزارش روزانه با امتیاز اهمیت فاز ۴ است. بدون کلید Gemini همهٔ امتیازها صفرند و ترتیب، ترتیب
  انتشار است.
- ~~**فاز ۵:** اگر ارسال گزارش هفتگی وسط کار خطا بدهد، آن هفته دوباره فرستاده نمی‌شود (نشانگر اول ثبت می‌شود).
  `/weekly send` همیشه هست~~ — ساخته شد (D-59): هر بخش برای هر ادمین claim خودش را دارد. خطای قطعی ۳۰ دقیقه بعد
  دوباره فرستاده می‌شود؛ نتیجهٔ نامعلوم هیچ‌وقت.
- ~~**فاز ۶:** یادداشت ادمین فقط زیر نسخه‌های همان زبان می‌رود~~ — ساخته شد (D-53): نسخهٔ ترجمه‌شده هم یادداشت
  ترجمه‌شده می‌گیرد، با post-check و، وقتی D-48 بخواهد، ✅ ادمین. اگر متن خبر عوض شود، نسخهٔ ترجمه‌شده دوباره
  ترجمه و ویرایش می‌شود.
- ~~**فاز ۶:** نسخه‌ها در گزارش روزانهٔ کانال مسیر نمی‌آیند؛ گزارش روزانه فقط برای کانال‌های اصلی است~~ — ساخته شد
  (D-60): کانال مسیر گزارش روزانهٔ نسخه‌های خودش را به زبان خودش می‌گیرد. `/daily @کانال` هم هست.
- **فاز ۶:** اگر شکل خبر عوض شود (مثلاً متن به رسانه)، نسخه در جای خود ویرایش نمی‌شود و ادمین‌ها خبر می‌گیرند.
- ~~**فاز ۶:** قفل تلاش‌های ناموفق داشبورد در حافظهٔ همان پردازه است و با راه‌اندازی دوباره صفر می‌شود~~ — ساخته
  شد (D-61): قفل در `settings` می‌ماند، زیر HMAC نشانی (نه خود نشانی). بقیهٔ این بند هنوز درست است (توکن ۳۲
  نویسه‌ای حدس‌زدنی نیست). پشت پراکسی همهٔ درخواست‌ها یک نشانی دارند و قفل برای همه است.
- **فاز ۶:** «بات مادر» هنوز وجود ندارد. قالب رویدادهای v1 حدسی است و با ساخته شدن آن شاید عوض شود. تاریخچه فرستاده
  نمی‌شود: رویدادها از اولین اجرای روشن به بعدند.
- **فاز ۶:** متن `/help` حالا در دو پیام می‌آید: راهنمای قبلی کامل در پیام اول، و کانال‌های مسیر در پیام دوم.
- ~~**فاز ۶:** در `/analytics` کانال مسیر با شناسهٔ عددی‌اش دیده می‌شود~~ — درست شد: با نام، زبان و «کانال مسیر»
  (یا «مقصد قبلی» برای کانال اصلیِ سابق).
- ~~فرهنگ اصطلاحات فقط برای فارسی است؛ اگر کانال روسی هم فرهنگ بخواهد، یک فهرست برای هر زبان (D-23)~~ — ساخته
  شد (D-62): هر زبان فرهنگ خودش را دارد (`/addterm ru …`، migration `0008`).
- ~~`/status` درخواست خودش را هم «پردازش‌نشده» می‌شمارد~~ — درست شد: update خودِ درخواست شمرده نمی‌شود.
- `views` و `forwards` خالی می‌مانند تا یک Telegram Client (MTProto) اضافه شود (فقط با تصمیم مالک؛ §۴).
- وقتی هستهٔ مشترک (فاز ۸ Wanger News) ساخته شد، `core/` با آن جایگزین شود (D-01).
- همهٔ فازهای مشخصات (۱ تا ۶) ساخته شده‌اند و مالک همه را تأیید کرد (۱۴۰۵/۱۰/۰۳). کار بعدی با تصمیم مالک است (مثلاً هستهٔ مشترک، D-01).
