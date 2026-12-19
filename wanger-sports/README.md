# Wanger Sports — ربات خبر ورزشی

ربات خبری ورزشی Wanger: خبرها را از فیدهای RSS عمومی و معتبر جمع می‌کند، تمیز و یکدست می‌کند،
رشتهٔ ورزشی را تشخیص می‌دهد، تکراری‌ها را حذف می‌کند، با AI یک **خلاصهٔ کوتاه فارسی** می‌سازد که با
متن منبع مقایسه و بررسی می‌شود، اهمیت و اطمینان را می‌سنجد، خبرهای حساس را برای تأیید به مالک
می‌فرستد و خبر را با **نام منبع + لینک + هشتگ** در کانال تلگرام منتشر می‌کند (متن کامل هیچ‌وقت
بازنشر نمی‌شود).

- وضعیت: **Phase 2** (خلاصهٔ فارسی با AI، نام‌های فارسی، اهمیت و اطمینان، بررسی انسانی، کانال
  اصلی). جزئیات: `PLAN.md`
- معماری و تصمیم‌ها (ADR): `ARCHITECTURE.md` — بررسی زندهٔ منابع: `docs/SOURCES_CHECK.md`
- این پوشه یکی از ربات‌های مخزن `public-bot-wanger` است و قوانین `AGENTS.md` ریشه را رعایت می‌کند.

## اجرای رایگان

| بخش | سرویس رایگان |
|---|---|
| اجرا | GitHub Actions با cron هر ۱۵ دقیقه (مخزن عمومی = بدون سقف دقیقه) |
| پایگاه داده | PostgreSQL مدیریت‌شده: Neon یا Supabase |
| AI | Google Gemini، سطح رایگان (free tier) |

هر اجرا idempotent است: قفل اجرا و وضعیت انتشار در پایگاه داده است، پس اجرای دیرهنگام، تکراری یا
هم‌زمان هیچ پستی را دوبار نمی‌فرستد. Docker و docker-compose فقط برای توسعه‌اند. Redis لازم نیست.

### سهمیهٔ رایگان پایگاه داده (بررسی‌شده در ۲۰۲۶-۱۲-۱۸؛ پیش از انتخاب صفحهٔ قیمت را دوباره ببینید)

- **Neon Free:** ۱ گیگابایت فضا برای هر پروژه، ۱۰۰ CU-hour محاسبه در ماه برای هر پروژه، ۵ گیگابایت
  ترافیک خروجی، بدون کارت بانکی. بعد از ۵ دقیقه بی‌کاری خاموش می‌شود و با اولین اتصال روشن می‌شود
  (چند ثانیه تأخیر). پر شدن فضا فقط نوشتن را متوقف می‌کند و هزینه‌ای ندارد.
  ([neon.com/pricing](https://neon.com/pricing)، [Neon free plan](https://neon.com/docs/introduction/free-plan))
- **Supabase Free:** ۵۰۰ مگابایت پایگاه داده برای هر پروژه، دو پروژهٔ فعال، ۵ گیگابایت ترافیک خروجی.
  پروژهٔ بدون فعالیت کافی در یک هفته **متوقف (pause)** می‌شود و تا روشن‌کردن دستی خاموش می‌ماند.
  ([supabase.com/pricing](https://supabase.com/pricing)، [Project pausing](https://supabase.com/docs/guides/platform/free-project-pausing))

پیشنهاد: **Neon** (برخلاف Supabase متوقف نمی‌شود). برآورد مصرف: هر اجرا Neon را بیدار می‌کند و
تا ۵ دقیقه بعد روشن می‌ماند؛ با ۹۶ اجرا در روز و کوچک‌ترین اندازه (0.25 CU) حدود ۲ CU-hour در روز،
یعنی حدود ۶۰ از ۱۰۰ CU-hour ماهانه. اگر فاصله کمتر از ۱۰ دقیقه شود از سقف می‌گذرد. pgvector در هر
دو موجود است (از Phase 3).

## راه‌اندازی (مالک)

1. **ربات:** در @BotFather یک ربات جدید بسازید (ربات جدا، نه ربات‌های دیگر Wanger).
2. **کانال تست:** یک کانال بسازید و ربات را **ادمین با اجازهٔ «ارسال پیام»** کنید. اگر ربات ادمین
   نباشد، اجرا خطای روشن «not an admin» می‌دهد و چیزی منتشر نمی‌شود.
3. **پایگاه داده:** یک پروژهٔ Neon بسازید و connection string را بردارید.
4. **GitHub → Settings → Secrets and variables → Actions:**

   | نوع | نام | مقدار |
   |---|---|---|
   | Secret | `WANGER_SPORTS_BOT_TOKEN` | توکن BotFather |
   | Secret | `WANGER_SPORTS_DATABASE_URL` | آدرس PostgreSQL |
   | Variable | `WANGER_SPORTS_OWNER_ID` | شناسهٔ عددی تلگرام مالک (مثلاً `5557901897`) |
   | Variable | `WANGER_SPORTS_ADMIN_IDS` | (اختیاری) شناسه‌های دیگر، با کاما |
   | Variable | `WANGER_SPORTS_TELEGRAM_TEST_CHANNEL_ID` | `@username` یا `-100…` کانال تست |
   | Secret | `WANGER_SPORTS_GEMINI_API_KEY` | API key از Google AI Studio (Phase 2) |
   | Variable | `WANGER_SPORTS_TELEGRAM_CHANNEL_ID` | کانال اصلی (فقط برای حالت `main`) |
   | Variable | `WANGER_SPORTS_PUBLISH_MODE` | `dry_run` (پیش‌فرض)، `test` یا `main` |

   تا Secret پایگاه داده نباشد، workflow کاری نمی‌کند (جز `sources test` که فقط می‌خواند).
5. **Actions → Wanger Sports → Run workflow:** اول `migrate`، بعد `run-once --dry-run`. اولین اجرا
   همهٔ خبرهای موجود را فقط ذخیره می‌کند (baseline) و چیزی نمی‌فرستد. بعد از بررسی، متغیر
   `WANGER_SPORTS_PUBLISH_MODE` را `test` کنید.
6. **AI (Phase 2):** در [Google AI Studio](https://aistudio.google.com) یک API key بسازید و آن را
   Secret با نام `WANGER_SPORTS_GEMINI_API_KEY` ذخیره کنید، بعد از Actions دستور `ai-check` را اجرا
   کنید (یک درخواست واقعی روی یک خبر ساختگی؛ چیزی ذخیره یا منتشر نمی‌شود). سهمیهٔ رایگان برای هر
   پروژهٔ گوگل است و گوگل آن را تغییر می‌دهد (در AI Studio بخش Rate limits را ببینید)؛ ربات طوری
   تنظیم شده که سهمیهٔ روزانه را در طول روز پخش کند (`config/pipeline.yaml` → `ai`). بدون key، ربات
   مثل Phase 1 کار می‌کند: فقط عنوان اصلی، فقط کانال تست.
7. **بررسی انسانی:** مالک (و هر ادمین) یک بار ربات را در تلگرام باز کند و Start بزند؛ وگرنه ربات
   نمی‌تواند کارت بررسی بفرستد. کارت‌ها و دستورها در اجرای بعدی (حداکثر حدود ۱۵ دقیقه) خوانده
   می‌شوند.
8. **کانال اصلی:** بعد از دیدن خبرهای فارسی در کانال تست، `WANGER_SPORTS_TELEGRAM_CHANNEL_ID` را
   بگذارید، ربات را آنجا هم ادمین با «ارسال پیام» کنید و `WANGER_SPORTS_PUBLISH_MODE` را `main`
   کنید. حالت `main` بدون Gemini key رد می‌شود: در کانال اصلی فقط خبر فارسیِ بررسی‌شده منتشر
   می‌شود.
9. (اختیاری) زمان‌بند GitHub دیر اجرا می‌کند و بعد از ۶۰ روز بی‌فعالیتی مخزن غیرفعال می‌شود؛ مثل
   Wanger News می‌توانید یک job در cron-job.org بسازید که `workflow_dispatch` را با
   `command=run-once` و `trigger=cron` صدا بزند.

## متغیرهای محیطی

همه با پیشوند `WANGER_SPORTS_` (نمونه: `.env.example`). Secretها فقط در `.env` و GitHub Secrets.

| متغیر | پیش‌فرض | توضیح |
|---|---|---|
| `BOT_TOKEN` | — | توکن ربات (secret) |
| `DATABASE_URL` | — | PostgreSQL (secret). خالی = فقط dry run روی پایگاه دادهٔ موقت در حافظه |
| `GEMINI_API_KEY` | — | خلاصهٔ فارسی با Gemini (secret). خالی = بدون AI |
| `OWNER_ID` | — | مالک (شناسهٔ عددی)؛ در کد hard-code نشده |
| `ADMIN_IDS` | — | ادمین‌های دیگر |
| `TELEGRAM_TEST_CHANNEL_ID` | — | کانال تست |
| `TELEGRAM_CHANNEL_ID` | — | کانال اصلی (فقط با `PUBLISH_MODE=main` و AI روشن) |
| `PUBLISH_MODE` | `dry_run` | `dry_run` / `test` / `main` |
| `MAX_POSTS_PER_RUN` | ۵ | سقف پست در هر اجرا |
| `MAX_ARTICLE_AGE_HOURS` | ۶ | خبر قدیمی‌تر هرگز منتشر نمی‌شود |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `json` | لاگ JSON، بدون secret |

بقیهٔ آستانه‌ها در `config/pipeline.yaml` هستند؛ منابع در `config/sources.yaml` (امتیاز اعتبار
`reliability_score` را فقط انسان تعیین می‌کند)، ورزش‌ها/لیگ‌ها/کلیدواژه‌ها/هشتگ‌ها در
`config/sports.yaml`، قواعد بررسی انسانی و حالت انتشار هر نوع خبر در `config/editorial.yaml` و
املای فارسی نام‌ها در `config/glossary.yaml` (فقط مالک `verified: true` می‌گذارد).

## بررسی انسانی و دستورهای ادمین (Phase 2)

این خبرها هرگز خودکار منتشر نمی‌شوند و کارت بررسی برای مالک/ادمین‌ها می‌رود: شایعهٔ نقل‌وانتقال،
درگذشت، محرومیت، خبر پزشکی و مصدومیت، اتهام و موضوعات حقوقی، خبر بسیار مهم (اهمیت ≥ ۹۰)، خبری که
واژهٔ حساس دارد، خبری با اطمینان کمتر از ۵۰، خبری که بررسی دقت را رد کرده یا اطلاعات کافی ندارد.
کارت دلیل، امتیازها، مشکلات بررسی و **دقیقاً همان پستی را که منتشر می‌شود** نشان می‌دهد:

`✅ تأیید` (در صف انتشار) · `📤 انتشار فوری` · `✏️ ویرایش` (متن تازه را در پاسخ بفرستید: خط اول
عنوان، بعد متن؛ خط‌های • نکته‌اند) · `❌ رد`

دستورها (فقط از شناسه‌های مالک و ادمین؛ به بقیه جوابی داده نمی‌شود):
`/status` · `/pending` · `/approve N` · `/publish N` · `/reject N` · `/names` (نام‌های تأییدنشده) ·
`/name ID` یا `/name ID املای درست` · `/help`

خبرِ منتظر تصمیم اگر از `MAX_ARTICLE_AGE_HOURS` قدیمی‌تر شود منقضی می‌شود (خبر کهنه هرگز منتشر
نمی‌شود).

## توسعه

```bash
cd wanger-sports
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/pytest -q -rs                       # آفلاین
WANGER_SPORTS_TEST_POSTGRES_URL=postgresql://… .venv/bin/pytest -q   # با PostgreSQL واقعی
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy

python -m wanger_sports run-once --dry-run    # همه‌چیز جز ارسال
python -m wanger_sports sources list
python -m wanger_sports sources test --all    # بررسی زندهٔ فیدها و robots.txt
python -m wanger_sports seed | validate-config | db-check | migrate [upgrade|downgrade] [rev]
python -m wanger_sports ai-check              # یک درخواست واقعی به Gemini (نیاز به key)

cp .env.example .env && docker compose up --build   # postgres (pgvector) + migrate + app
```

## قالب پست (Phase 2، بخش C14)

```
⚽ آرسنال با گلزنی ساکا چلسی را شکست داد

آرسنال در ورزشگاه امارات ۲ بر ۱ چلسی را برد و بوکایو ساکا (Bukayo Saka) دو گل زد.

• …

🏆 لیگ برتر انگلیس
📌 وضعیت: گزارش اولیه
📰 منبع: BBC Sport
🔗 bbc.co.uk

#فوتبال #لیگ_برتر_انگلیس #نتیجه
```

قالب‌ها: عادی 📰، نقل‌وانتقال 🔄 (با «📊 سطح اطمینان»: 🔴 شایعه / 🟡 گزارش قوی / 🟢 توافق /
🔵 رسمی)، نتیجه ⚽ (با 🏆 رقابت)، مصدومیت 🏥 (با «⏳ زمان بازگشت» یا «زمان بازگشت هنوز مشخص
نیست.»)، فوری 🚨. حداکثر ۳ هشتگ. «وضعیت» از امتیاز اطمینان می‌آید: یک منبعِ تنها هرگز «تأییدشده»
نیست (از Phase 3، با چند منبع مستقل). بدون AI (بدون key) پست Phase 1 است: 📰 عنوان اصلی + منبع +
لینک، فقط در کانال تست.

همه‌چیز با `parse_mode=HTML` و escape کامل. تصویر ارسال نمی‌شود (فقط `image_url` ذخیره می‌شود) و
هیچ تصویری تولید نمی‌شود.
