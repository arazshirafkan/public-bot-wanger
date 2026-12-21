# Wanger Persian Rap News Bot

ربات تلگرامی جمع‌آوری و انتشار اخبار **رپ و هیپ‌هاپ فارسی**. فاز ۱: ادمین یک یا چند کانال تلگرام را
«منبع» تعریف می‌کند؛ هر پست آن‌ها (متن، عکس، ویدیو، صوت، فایل، آلبوم) با ذکر منبع، لینک پست اصلی و CTA در
کانال «مقصد» منتشر می‌شود. ویرایش پست منبع، مقصد را به‌روز می‌کند. خبر حساس، شایعه و هر چیز مشکوک به
بازبینی انسانی می‌رود. هیچ پستی دو بار منتشر نمی‌شود، آلبوم شکسته نمی‌شود و پست‌های مقصد هیچ‌وقت دوباره
پردازش نمی‌شوند.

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
{"version":"0.1.0","phase":1,"mode":"polling","paused":false,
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

آستانه‌ها و محدودیت‌ها (پنجرهٔ آلبوم، تکراری، فاصلهٔ ارسال، retry …) در `config/pipeline.yaml`، کلمات حساس و
دسته‌ها در `config/classification.yaml` و قالب پست در `templates/` هستند. بعد از تغییر:
`python -m wanger_rapnews validate-config`.

## دستورهای ربات (فقط ادمین‌ها؛ بقیه «دسترسی ندارید.» می‌گیرند)

| دستور | کار |
|---|---|
| `/start` `/help` | خوش‌آمد و راهنما |
| `/status` | وضعیت ربات، صف، سرور، توقف |
| `/stats` | آمار پست‌ها |
| `/addsourcechannel @x` | افزودن منبع (کانال خصوصی: شناسهٔ `-100…`) |
| `/removesourcechannel @x` | غیرفعال کردن منبع |
| `/sourceschannels` | فهرست منابع |
| `/testsourcechannel @x` | آیا ربات ادمین منبع است و پست‌ها را می‌گیرد؟ |
| `/sourcesettings @x [کلید مقدار]` | تنظیمات منبع (با دکمه هم) |
| `/setdestination @x` | تعیین کانال مقصد |
| `/destination [کلید مقدار]` | مقصد و تنظیماتش (با دکمه هم) |
| `/pending` `/approve <id>` `/reject <id>` | بازبینی (کارت‌ها دکمهٔ ✅ / ❌ هم دارند) |
| `/post <id>` | گزارش کامل یک پست (همهٔ مراحل و خطاها) |
| `/failed` `/retry <id>` | کارهای ناموفق (dead letter) و تلاش دوباره |
| `/pause` `/resume` | توقف و ادامهٔ انتشار (دریافت و پردازش ادامه دارد) |
| `/test` | یک پیام آزمایشی در مقصد |
| `/markdeleted <لینک>` | ثبت حذف یک پست منبع (تلگرام حذف‌ها را به ربات خبر نمی‌دهد) |

کلیدهای `/sourcesettings`: `mode` (`copy` / `rewrite` / `summarize` / `smart` / `default`)، `preserve_media`،
`add_source_link`، `add_destination_link`، `require_review`، `edit_behavior` (`ignore` / `update_destination` /
`create_correction`)، `priority` (۰ تا ۱۰۰). مقدار روشن/خاموش: `on` / `off` (یا «روشن» / «خاموش»).

کلیدهای `/destination`: `default_mode`، `default_language` (`fa` / `en`)، `auto_publish`، `minimum_confidence`،
`minimum_importance`، `cta_text`، `caption_overflow` (`separate_text` / `truncate`)، `edit_fallback`
(`log` / `correction`)، `mirror_deletes`.

در فاز ۱ هوش مصنوعی وصل نیست (D-07): پستی که mode آن `rewrite` / `summarize` / `smart` باشد به بازبینی می‌رود و
ادمین می‌تواند آن را به‌صورت COPY تأیید کند.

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

**حالت webhook (اختیاری):** یک آدرس HTTPS عمومی (مثلاً reverse proxy با TLS جلوی پورت ۸۰۸۰) لازم است. در
`.env`: `WANGER_RAPNEWS_TELEGRAM_MODE=webhook`، `WANGER_RAPNEWS_WEBHOOK_URL=https://…/telegram/webhook` و
`WANGER_RAPNEWS_WEBHOOK_SECRET`. ربات خودش `setWebhook` را با secret صدا می‌زند و درخواست بدون secret درست را با
401 رد می‌کند. برگشت به polling: مقدار را `polling` کنید؛ ربات webhook را برمی‌دارد.

## Deploy

مقایسهٔ گزینه‌های رایگان در `PLAN.md` است. پیشنهاد: همان سرور همیشه‌روشن ربات‌های دیگر (`../deploy/`، سرویس
`wanger-rap-news` که تا روشن کردنش خاموش است) و GitHub Actions (`.github/workflows/wanger-rap-news.yml`) فقط
به‌عنوان پشتیبان وقتی سرور خاموش است.
