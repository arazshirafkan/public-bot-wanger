# Wanger Persian Rap News Bot

ربات تلگرامی جمع‌آوری و انتشار اخبار **رپ و هیپ‌هاپ**: رپ فارسی به فارسی در کانال فارسی، و برای هر زبان دیگر
(فعلاً روسی) کانال خودش به زبان خودش. فاز ۱: ادمین یک یا چند کانال تلگرام را «منبع» تعریف می‌کند؛ هر پست آن‌ها
(متن، عکس، ویدیو، صوت، فایل، آلبوم) با ذکر منبع، لینک پست اصلی و CTA در کانال «مقصد» منتشر می‌شود. ویرایش پست
منبع، مقصد را به‌روز می‌کند. فاز ۲: **سایت‌ها و فیدهای RSS** هم منبع می‌شوند (فقط تیتر، خلاصهٔ کوتاه، بخش کوتاهی از
متن و لینک منتشر می‌شود)، هوش مصنوعی (Gemini) خلاصه، بازنویسی و ترجمه می‌کند و فرهنگ اصطلاحات رپ در دست ادمین
است. خبر حساس، شایعه و هر چیز مشکوک به بازبینی انسانی می‌رود. هیچ پستی دو بار منتشر نمی‌شود، آلبوم شکسته نمی‌شود
و پست‌های مقصد هیچ‌وقت دوباره پردازش نمی‌شوند.

این پوشه یکی از ربات‌های مخزن `public-bot-wanger` است (قوانین مشترک: `../AGENTS.md`). طرح و فازها:
`PLAN.md` · معماری و محدودیت‌های تلگرام: `ARCHITECTURE.md` · تصمیم‌ها: `docs/DECISIONS.md`.

## اجرا با Docker (ساده‌ترین راه)

```bash
cd wanger-rap-news
cp .env.example .env        # توکن ربات، شناسهٔ ادمین‌ها و یک POSTGRES_PASSWORD را بنویسید
docker compose up -d --build
curl http://127.0.0.1:8080/health
```

`docker compose` این سرویس‌ها را بالا می‌آورد: `postgres` (با pgvector)، `redis`، `migrate` (یک بار، جدول‌ها را
می‌سازد)، `app` (‏`/health` و webhook؛ تنها خوانندهٔ تلگرام)، `worker` (پردازش و انتشار) و `scheduler`
(کارهای دوره‌ای). جواب `/health` شبیه این است:

```json
{"version":"0.2.0","phase":2,"mode":"polling","paused":false,
 "heartbeats":{"app":10,"worker":10,"scheduler":10},"database":"ok","redis":"ok","status":"ok"}
```

بدون Docker: Python 3.12+، یک PostgreSQL (و اختیاری Redis):

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/python -m wanger_rapnews migrate
.venv/bin/python -m wanger_rapnews doctor      # همه چیز را بررسی می‌کند (توکن، دیتابیس، Redis، config)
.venv/bin/python -m wanger_rapnews serve       # هر سه نقش در یک پروسه
```

## تنظیمات

همهٔ متغیرها با پیشوند `WANGER_RAPNEWS_` هستند و توضیحشان در `.env.example` آمده. مهم‌ترین‌ها:

| متغیر | توضیح |
|---|---|
| `WANGER_RAPNEWS_BOT_TOKEN` | توکن از @BotFather (فقط در `.env` یا Secret؛ هیچ‌وقت در git) |
| `WANGER_RAPNEWS_DATABASE_URL` | PostgreSQL |
| `WANGER_RAPNEWS_REDIS_URL` | اختیاری (`docs/DECISIONS.md` D-03) |
| `WANGER_RAPNEWS_ADMIN_IDS` | شناسه‌های عددی ادمین‌ها، با کاما؛ اولی مالک است (`5557901897`) |
| `WANGER_RAPNEWS_TELEGRAM_MODE` | `polling` (پیش‌فرض) یا `webhook` |
| `WANGER_RAPNEWS_WEBHOOK_URL` و `_WEBHOOK_SECRET` | فقط حالت webhook: آدرس HTTPS عمومی و رمز ۱۶ تا ۲۵۶ نویسه |
| `WANGER_RAPNEWS_GEMINI_API_KEY` | فاز ۲: کلید Gemini **مخصوص همین ربات** (Google AI Studio). بدون آن ربات کار می‌کند ولی خبرهای سایت‌ها و پست‌های حالت AI منتظر تأیید می‌مانند |
| `WANGER_RAPNEWS_AI_PROVIDER` | `gemini` (پیش‌فرض) یا `none` |

آستانه‌ها و محدودیت‌ها (پنجرهٔ آلبوم، تکراری، فاصلهٔ ارسال، retry، منابع عمومی، بودجهٔ AI …) در
`config/pipeline.yaml`، کلمات حساس و دسته‌ها در `config/classification.yaml`، زبان‌های کانال (فارسی، روسی …) در
`config/languages.yaml`، فرهنگ اصطلاحات در `config/terminology.yaml`، قالب‌ها در `templates/` و promptها در `prompts/`
هستند. بعد از تغییر: `python -m wanger_rapnews validate-config`.

## دستورهای ربات (فقط ادمین‌ها؛ بقیه «دسترسی ندارید.» می‌گیرند)

| دستور | کار |
|---|---|
| `/start` `/help` | خوش‌آمد و راهنما |
| `/status` | وضعیت ربات، صف، سرور، توقف |
| `/stats` | آمار پست‌ها |
| `/addsourcechannel @x [زبان]` | افزودن کانال تلگرام منبع (کانال خصوصی: شناسهٔ `-100…`)؛ زبان، کانال مقصدش را تعیین می‌کند |
| `/removesourcechannel @x` | غیرفعال کردن منبع |
| `/sourceschannels` | فهرست کانال‌های منبع |
| `/testsourcechannel @x` | آیا ربات ادمین منبع است و پست‌ها را می‌گیرد؟ |
| `/sourcesettings @x [کلید مقدار]` | تنظیمات منبع (با دکمه هم؛ زبان: کلید `scene`) |
| `/setdestination @x [زبان]` | کانال مقصدِ یک زبان، مثل `/setdestination @rus ru` (هر زبان یک کانال) |
| `/destination [زبان یا @x] [کلید مقدار]` | مقصدها و تنظیمات هر کدام (با دکمه هم) |
| `/removedestination @x` | دیگر پست تازه‌ای به این کانال نرود (ویرایش پست‌های قبلی‌اش ادامه دارد) |
| `/sources` | فاز ۲: فهرست منابع عمومی (سایت‌ها و RSS) با وضعیت سلامت |
| `/addsource <لینک> [web] [زبان] [نام]` | افزودن فید RSS/Atom (پیش‌فرض) یا صفحهٔ وب |
| `/source <id> [کلید مقدار]` | جزئیات و تنظیمات یک منبع عمومی |
| `/removesource <id>` | غیرفعال کردن منبع عمومی (سابقه می‌ماند) |
| `/fetch <id>` | خواندن فوری یک منبع عمومی (در چرخهٔ بعدی، حدود ۳۰ ثانیه) |
| `/publish <لینک> [زبان]` | خلاصه و انتشار یک خبر مشخص از یک سایت |
| `/terms` `/addterm Term = معادل \| توضیح` `/removeterm Term` | فرهنگ اصطلاحات (فقط متن فارسی) |
| `/settings [ai\|sources] [on\|off]` | روشن و خاموش کردن هوش مصنوعی و خواندن منابع؛ مصرف امروز AI |
| `/pending` `/approve <id>` `/reject <id>` | بازبینی پست‌ها و خبرها (کارت‌ها دکمهٔ ✅ / ❌ هم دارند) |
| `/post <id>` | گزارش کامل یک پست یا خبر (همهٔ مراحل و خطاها) |
| `/failed` `/retry <id>` | کارهای ناموفق (dead letter) و تلاش دوباره |
| `/pause` `/resume` | توقف و ادامهٔ انتشار (دریافت و پردازش ادامه دارد) |
| `/test [زبان]` | یک پیام آزمایشی در هر کانال مقصد، به زبان خودش |
| `/markdeleted <لینک>` | ثبت حذف یک پست منبع (تلگرام حذف‌ها را به ربات خبر نمی‌دهد) |

کلیدهای `/sourcesettings`: `mode` (`copy` / `rewrite` / `summarize` / `smart` / `default`)، `preserve_media`،
`add_source_link`، `add_destination_link`، `require_review`، `edit_behavior` (`ignore` / `update_destination` /
`create_correction`)، `priority` (۰ تا ۱۰۰)، `scene` (زبان و کانال مقصد: `fa` / `ru`). مقدار روشن/خاموش: `on` /
`off` (یا «روشن» / «خاموش»).

کلیدهای `/destination`: `default_mode`، `language` (زبان کانال: `fa` / `ru`؛ هر زبان فقط یک کانال)،
`auto_publish`، `minimum_confidence`، `minimum_importance`، `cta_text`، `caption_overflow` (`separate_text` /
`truncate`)، `edit_fallback` (`log` / `correction`)، `mirror_deletes`. با چند کانال: `/destination ru auto_publish off`.

کلیدهای `/source <id>` (منبع عمومی): `name`، `reliability` (`official` / `high` / `medium` / `low` — سقف خط
«📌 وضعیت»: رسمی، گزارش، گزارش، تأییدنشده)، `priority` (۰ تا ۱۰۰)، `scope` (`dedicated`: فقط رپ؛ `mixed`: همه چیز،
فیلتر ارتباط اجرا می‌شود)، `mode`، `review`، `interval` (دقیقه، ۱۰ تا ۱۴۴۰)، `language` (زبان متن منبع، یا `auto`)،
`scene` (زبان و کانال مقصد)، `active`؛ فقط منبع وب: `terms` (شرایط سایت را خواندم و اجازه می‌دهد) و `pattern` (بخشی
از لینک خبرها: `*` یعنی هر چیزی و `#` یعنی یک عدد، مثل `/news/#`).

**هوش مصنوعی (فاز ۲):** با `WANGER_RAPNEWS_GEMINI_API_KEY` حالت‌های `rewrite` / `summarize` / `smart` واقعاً اجرا
می‌شوند و خبرِ سایت‌ها به زبان کانالش خلاصه و در صورت نیاز ترجمه می‌شود. هر عدد، تاریخ، اسم یا نقل‌قولی که در منبع
نباشد پست را به بازبینی می‌فرستد. سقف درخواست‌ها: ۱۵۰ در روز و ۸ در دقیقه (`config/pipeline.yaml`)؛ مصرف امروز در
`/settings` و `/status`. بدون کلید (یا با `/settings ai off`) ربات کار می‌کند: پست‌های `copy` منتشر می‌شوند و بقیه
به بازبینی می‌روند (ادمین می‌تواند آن‌ها را به‌صورت COPY تأیید کند)؛ خبرهای سایت‌ها منتظر تأیید می‌مانند.

## تست خودکار

```bash
.venv/bin/pytest -q                                                    # بدون شبکه؛ تست‌های PostgreSQL و Redis رد می‌شوند
WANGER_RAPNEWS_TEST_POSTGRES_URL=postgresql://user:pass@localhost:5432/test_db \
WANGER_RAPNEWS_TEST_REDIS_URL=redis://localhost:6379/0 .venv/bin/pytest -q   # همه
.venv/bin/ruff check src tests migrations && .venv/bin/ruff format --check src tests migrations
.venv/bin/mypy
```

هیچ تستی به تلگرام یا AI واقعی وصل نمی‌شود: Telegram یک شبیه‌ساز است که قواعد واقعی را اجرا می‌کند (طول ۴۰۹۶ و
۱۰۲۴ با UTF-16، تگ‌های HTML مجاز، قواعد آلبوم، ادمین بودن ربات، خطای 409 در حالت webhook).

## تست دستی با کانال واقعی

از کانال‌های **آزمایشی** استفاده کنید، نه کانال اصلی.

**آماده‌سازی**

1. در @BotFather یک ربات بسازید و توکن را در `.env` بگذارید. شناسهٔ عددی خودتان را در
   `WANGER_RAPNEWS_ADMIN_IDS` بنویسید (مثلاً با @userinfobot).
2. دو کانال بسازید: **منبع** (مثلاً عمومی `@my_rap_src`) و **مقصد** (`@my_rap_dst`). ربات را در **هر دو** ادمین
   کنید. منبع: هر سطح ادمین (بدون ادمین بودن، تلگرام پست‌ها را به ربات نمی‌دهد). مقصد: «ارسال پیام» و «ویرایش
   پیام» (و «حذف پیام» فقط اگر `mirror_deletes` را روشن می‌کنید).
3. `docker compose up -d --build` و `curl http://127.0.0.1:8080/health` ← باید `"status":"ok"` بدهد.

**قدم‌ها و نتیجهٔ درست**

| # | کار | نتیجهٔ درست |
|---|---|---|
| 1 | در چت خصوصی با ربات: `/start` و `/help` | راهنمای فارسی |
| 2 | با یک حساب دیگر (غیر ادمین) به ربات پیام بدهید | «دسترسی ندارید.» (حداکثر یک بار در ۱۰ دقیقه) |
| 3 | `/addsourcechannel @my_rap_src` و `/testsourcechannel @my_rap_src` | ✅ و «ربات ادمین است» |
| 4 | `/setdestination @my_rap_dst` و بعد `/test` | پیام آزمایشی در مقصد |
| 5 | `/addsourcechannel @my_rap_dst` (مقصد به‌عنوان منبع) | رد می‌شود (حلقه) |
| 6 | در منبع یک متن با **بولد** و لینک بنویسید | همان متن با قالب‌بندی + «📰 منبع: @my_rap_src»، «🔗 پست اصلی: https://t.me/my_rap_src/…»، CTA و @my_rap_dst |
| 7 | یک عکس، یک ویدیو، یک فایل صوتی و یک فایل با caption کوتاه | هر کدام با همان رسانه و caption + Attribution |
| 8 | یک عکس با caption بلند (بیش از ۱۰۲۴ نویسه) | عکس با caption کوتاه و Attribution، متن کامل در پیام بعدی (`caption_overflow`) |
| 9 | یک آلبوم ۳ عکسی با caption | **یک** آلبوم در مقصد، caption روی همان عکس |
| 10 | پست مرحلهٔ ۶ را در منبع ویرایش کنید | همان پیام مقصد ویرایش می‌شود |
| 11 | `/sourcesettings @my_rap_src require_review on` و یک پست تازه | کارت بازبینی با ✅ / ❌؛ در `/pending` هست؛ `/approve <id>` منتشرش می‌کند |
| 12 | پستی با کلمهٔ «بازداشت» یا «درگذشت» | حتی بدون `require_review` به بازبینی می‌رود |
| 13 | `/pause`، یک پست در منبع، `/status` | منتشر نمی‌شود؛ در صف دیده می‌شود. `/resume` ← منتشر می‌شود |
| 14 | یک پست مقصد را به منبع forward کنید | منتشر نمی‌شود (`ignored_loop`؛ در `/post <id>`) |
| 15 | همان متن مرحلهٔ ۶ را دوباره در منبع بفرستید | منتشر نمی‌شود (`ignored_duplicate`) |
| 16 | `/markdeleted https://t.me/my_rap_src/<id>` | ثبت می‌شود؛ پیام مقصد پاک **نمی‌شود** مگر `mirror_deletes` روشن باشد |
| 17 | یک کانال **خصوصی** را با شناسهٔ `-100…` منبع کنید و در آن پست بگذارید | لینک پست اصلی `https://t.me/c/…/…` است |
| 18 | `/post <id>` برای یکی از پست‌ها | گزارش کامل: منبع، message_id، زمان‌ها، mode، وضعیت، شناسهٔ پیام مقصد، خطاها |
| 19 | `docker compose restart worker` وسط کار | بعد از بالا آمدن، پست‌های در صف منتشر می‌شوند؛ هیچ پستی دو بار نمی‌آید |

**فاز ۲: سایت‌ها، RSS، هوش مصنوعی و کانال روسی** (بعد از قدم‌های بالا؛ کلید Gemini در `.env`)

| # | کار | نتیجهٔ درست |
|---|---|---|
| 20 | `/settings` | «ai (هوش مصنوعی): روشن — ارائه‌دهنده: gemini»، «مصرف امروز: ۰ از ۱۵۰ درخواست» و روشن بودن خواندن منابع |
| 21 | `/addsource https://<سایت رپ فارسی>/feed` (فید RSS یک سایت خبری) | ✅ منبع با شناسه، و «اولین خواندن فقط خبرهای فعلیِ منبع را «دیده‌شده» علامت می‌زند و چیزی منتشر نمی‌کند» |
| 22 | `/sources` و بعد از حدود یک دقیقه `/source <id>` | «آخرین خواندن: … · موفق: …» و هیچ پستی منتشر **نشده** (خبرهای قدیمی فید منتشر نمی‌شوند) |
| 23 | صبر تا خبر تازه‌ای در فید بیاید (یا `/fetch <id>` بعد از انتشار خبر تازه در سایت) | یک پیام در کانال: «🎤» و تیتر، خلاصهٔ کوتاه، «📝 از متن منبع» (حداکثر ۲۸۰ نویسه از توضیح خود سایت)، «📌 وضعیت»، منبع و لینک؛ متن کامل مقاله **نه**. خبر نامرتبط با رپ فارسی منتشر نمی‌شود (`/post <id>`: «نامرتبط») |
| 24 | `/publish <لینک یک خبر رپ در همان سایت>` | خبر خلاصه می‌شود و منتشر یا (اگر حساس است) کارت بازبینی |
| 25 | `/publish` همان لینک دوباره | «ℹ️ این لینک قبلاً ثبت شده: … (وضعیت: منتشرشده)»؛ دو بار منتشر نمی‌شود |
| 26 | `/addsource http://127.0.0.1/feed` و `/publish http://localhost/x` | هر دو رد می‌شوند (آدرس داخلی) |
| 27 | `/addsource https://<سایت>/news web` و بعد `/fetch <id>` | «شرایط سایت تأیید نشده»؛ بعد از خواندن شرایط سایت: `/source <id> terms on` و `/source <id> pattern /news/#` |
| 28 | `/addterm Diss track = دیس‌ترک \| آهنگ حمله به رپر دیگر` و `/terms` | اصطلاح در فهرست است؛ در خلاصه‌های بعدی همین معادل به کار می‌رود |
| 29 | `/settings ai off`، یک پست در منبعی با `mode smart`، بعد `/settings ai on` | پست به بازبینی می‌رود (منتشر نمی‌شود)؛ `/status` «⏸ خاموش» را نشان می‌دهد |
| 30 | یک کانال روسی آزمایشی بسازید و ربات را ادمینش کنید؛ `/setdestination @my_rus_dst ru` | کانال روسی ثبت می‌شود؛ کانال فارسی همچنان مقصد فارسی است (`/destination`) |
| 31 | `/test` | پیام آزمایشی در **هر دو** کانال، هر کدام به زبان خودش |
| 32 | `/addsourcechannel @rus_rap_src ru` (یک کانال تلگرام روسی که ربات ادمینش است) و یک پست در آن | پست در کانال **روسی** منتشر می‌شود، با برچسب‌های روسی؛ در کانال فارسی **نه** |
| 33 | `/addsource https://<سایت رپ روسی>/rss ru` | خبرهای تازه‌اش به روسی خلاصه و در کانال روسی منتشر می‌شوند |
| 34 | `/sourcesettings @rus_rap_src scene fa` | از این به بعد پست‌های آن کانال به کانال فارسی می‌روند: در حالت `smart` به فارسی، در حالت `copy` همان متن اصلی |

**حالت webhook (اختیاری):** یک آدرس HTTPS عمومی (مثلاً reverse proxy با TLS جلوی پورت ۸۰۸۰) لازم است. در
`.env`: `WANGER_RAPNEWS_TELEGRAM_MODE=webhook`، `WANGER_RAPNEWS_WEBHOOK_URL=https://…/telegram/webhook` و
`WANGER_RAPNEWS_WEBHOOK_SECRET`. ربات خودش `setWebhook` را با secret صدا می‌زند و درخواست بدون secret درست را با
401 رد می‌کند. برگشت به polling: مقدار را `polling` کنید؛ ربات webhook را برمی‌دارد.

## Deploy

مقایسهٔ گزینه‌های رایگان در `PLAN.md` است. پیشنهاد: همان سرور همیشه‌روشن ربات‌های دیگر (`../deploy/`، سرویس
`wanger-rap-news` که تا روشن کردنش خاموش است) و GitHub Actions (`.github/workflows/wanger-rap-news.yml`) فقط
به‌عنوان پشتیبان وقتی سرور خاموش است.
