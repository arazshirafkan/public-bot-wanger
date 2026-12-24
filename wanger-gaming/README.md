# Wanger Gaming News — ربات خبر گیم

رباتی که **فقط خبر بازی‌های ویدیویی** را از فیدهای عمومی جمع می‌کند، غیرگیم و تکراری را کنار می‌گذارد، خبر حساس را
برای تأیید مالک می‌فرستد و بقیه را خلاصه، با نام منبع و لینک منتشر می‌کند: هر خبر به چند زبان، هر زبان در کانال خودش.

- وضعیت: **فاز ۵ (آخرین فاز)**: خبر فوری، ترند، خلاصهٔ روز و هفته، قواعد سردبیری، آمار، داشبورد و اتصال به بات مادر؛
  بازی‌های رایگان، تخفیف‌های بزرگ فصلی و تقویم انتشار؛ هر ماجرا یک پست با منابع مستقلش؛
  خلاصهٔ راستی‌آزمایی‌شده به ۱۳ زبان (`fa`، `en` و `ru` روشن)، بازبینی انسانی و کانال آزمایشی.
  کانال‌های عمومی فقط با تصمیم مالک باز می‌شوند. جزئیات: `PLAN.md`
- معماری و تصمیم‌ها: `ARCHITECTURE.md` — نتیجهٔ تست زندهٔ منابع: `docs/SOURCES_CHECK.md`

## راه‌اندازی (مالک)

1. **ربات:** در @BotFather یک ربات تازه بسازید (نه ربات‌های دیگر Wanger).
2. **کانال آزمایشی:** یک کانال خصوصی بسازید و ربات را **ادمین با اجازهٔ «ارسال پیام»** کنید.
3. **دیتابیس:** یک پروژهٔ PostgreSQL رایگان جدا بسازید (Neon یا Supabase) و connection string را بردارید.
4. **GitHub ← Settings ← Secrets and variables ← Actions:**

   | نوع | نام | مقدار |
   |---|---|---|
   | Secret | `WANGER_GAMING_BOT_TOKEN` | توکن BotFather |
   | Secret | `WANGER_GAMING_DATABASE_URL` | آدرس PostgreSQL |
   | Secret | `WANGER_GAMING_GEMINI_API_KEY` | کلید Gemini (قدم ۵) |
   | Variable | `WANGER_GAMING_OWNER_ID` | شناسهٔ عددی تلگرام شما |
   | Variable | `WANGER_GAMING_TELEGRAM_TEST_CHANNEL_ID` | `-100…` یا `@username` کانال آزمایشی |

   تا Secret دیتابیس نباشد، workflow هیچ کاری نمی‌کند (جز `sources test` که فقط می‌خواند).
5. **کلید Gemini:** در Google AI Studio یک **پروژهٔ تازه** بسازید (سهمیهٔ رایگان برای هر پروژه جداست)، بدون فعال
   کردن پرداخت کلید بگیرید و در Secret بگذارید. سهمیهٔ روزانهٔ واقعی را در AI Studio ← Rate limits ببینید و اگر با ۲۰۰
   فرق دارد، `ai.max_calls_per_day` را در `config/pipeline.yaml` عوض کنید.
6. **ربات را Start کنید:** در چت خصوصی ربات `/start` بزنید؛ بدون آن کارت‌های بازبینی به شما نمی‌رسند.
7. **Actions ← Wanger Gaming News ← Run workflow:** `migrate`، بعد `ai-check`، بعد `run-once --dry-run`. اولین اجرا خبرهای
   موجود را فقط ذخیره می‌کند (خط پایه) و چیزی نشان نمی‌دهد؛ از اجرای بعد خبرهای تازه پیش‌نمایش می‌شوند.
8. Variable با نام `WANGER_GAMING_PUBLISH_MODE` را `test` کنید: همهٔ زبان‌های روشن با برچسب زبان به کانال آزمایشی
   می‌روند. چند روز متن هر زبان را بررسی کنید.
9. **تقویم انتشار (اختیاری، رایگان):** در https://dev.twitch.tv/console با حساب Twitch (ورود دومرحله‌ای روشن) یک
   Application بسازید: OAuth Redirect URL برابر `http://localhost`، Category برابر `Application Integration` و Client Type
   برابر `Confidential`. `Client ID` و `Client Secret` را در Secretهای `WANGER_GAMING_IGDB_CLIENT_ID` و
   `WANGER_GAMING_IGDB_CLIENT_SECRET` بگذارید و `calendar-check` را از Run workflow اجرا کنید. بدون این کلیدها فقط تقویم
   IGDB و پست هفتگی‌اش نیست؛ بقیه کار می‌کند. استفادهٔ رایگان IGDB فقط **غیرتجاری** است.
10. (اختیاری) زمان‌بند GitHub گاهی دیر اجرا می‌کند؛ مثل بقیهٔ ربات‌ها یک job در cron-job.org بسازید که
   `workflow_dispatch` را با `command=run-once` و `trigger=cron` صدا بزند (راهنما: `wanger-news/README.md`، قدم ۷).

### باز کردن کانال‌های عمومی (فقط وقتی از متن‌ها راضی بودید)

برای هر زبان یک کانال جدا بسازید، ربات را ادمین کنید و Variable آن را بگذارید: `WANGER_GAMING_CHANNEL_FA`،
`WANGER_GAMING_CHANNEL_EN`، `WANGER_GAMING_CHANNEL_RU` (بقیه: `AR ZH UZ ES UK FR ID DE PT TR`). بعد
`WANGER_GAMING_PUBLISH_MODE` را `main` کنید. زبانی که کانال ندارد رد می‌شود و روی بقیه اثری ندارد.

## کار با ربات (چت خصوصی)

کارت بازبینی: ✅ تأیید · 📤 انتشار فوری · ✏️ ویرایش · ❌ رد. **متن ویرایش باید انگلیسی باشد**، چون همهٔ زبان‌ها از روی آن
ترجمه می‌شوند. دستورها: `/languages`، `/lang on|off کد`، `/game نام`، `/releases`، `/free`، `/pending`، `/names`، `/pause` و
بقیه در `/help`.

یک خبر در چند رسانه یک **ماجرا** است و یک پست می‌گیرد: `/stories` فهرست، `/story N` منابع و اختلاف‌ها و شواهد، و
`/split N` جدا کردن خبری که اشتباهی ادغام شده. اگر منابع با هم نخوانند، ربات طرفی را انتخاب نمی‌کند و کارت
بازبینی می‌فرستد. `/game نام` تاریخچهٔ تاریخ انتشار و تأخیرها را نشان می‌دهد.

**بازی رایگان:** از GamerPower، فقط بازی کامل در فروشگاه‌های بزرگ و با مهلت معلوم؛ `/free` فهرست فعلی است.
**تقویم:** `/releases` اول تاریخ‌های خبرهای خود ربات و بعد ۳۰ روز آیندهٔ IGDB را نشان می‌دهد. دوشنبه‌ها از ساعت ۸ UTC
یک پست «بازی‌های این هفته» به هر زبان می‌رود (خاموش کردن: `calendar.weekly_post` در `config/pipeline.yaml`).

**فوری 🚨:** خبر تازه و خیلی مهم، حداکثر ۲ در ساعت و ۶ در روز. شایعه هیچ‌وقت فوری نمی‌شود و خبر حساس فقط بعد از تأیید
شما. **شب بی‌صدا:** بین ۲۳ تا ۸ به وقت هر زبان پست‌ها بدون صدا می‌روند، جز خبر فوری (`publish.quiet_from/quiet_to`).
**خلاصه‌ها:** هر شب ساعت ۲۱ و یکشنبه‌ها ساعت ۱۹ به وقت هر زبان، فقط از پست‌های همان کانال و بدون AI. روز کم‌خبر
(کمتر از ۴ پست) خلاصه ندارد. خاموش کردن: `/settings digest off` و `/settings breaking off`.
**ترند:** `/trends`؛ تا دو روز سابقه جمع نشود خالی است. **آمار:** `/stats` یا `/stats 7`.
**قواعد سردبیری:** در `config/editorial.yaml` با `rules` و `daily_limits` می‌توانید نوع، منبع، بازی یا کلمه‌ای را کنار بگذارید،
برای بازبینی بفرستید یا اهمیتش را کم و زیاد کنید؛ `/rules` فهرست را نشان می‌دهد. قاعده هیچ‌وقت ایمنی را شل نمی‌کند.

**بات مادر (اختیاری):** اگر `WANGER_GAMING_MOTHER_URL` (فقط https) و `WANGER_GAMING_MOTHER_SECRET` هر دو باشند، بعد از هر اجرای
پرخبر یک گزارش امضاشده فقط با تعدادها و شناسه‌ها می‌رود (پروتکل: `src/wanger_gaming/adapters/mother.py`).

با GitHub Actions جواب‌ها تا ۱۵ دقیقه (گاهی بیشتر) طول می‌کشند؛ با سرور حدود یک دقیقه.

## سرور همیشه‌روشن (فعلاً خاموش)

سرویس‌ها در `deploy/docker-compose.yml` پشت profile خاموش‌اند. **قبل از روشن کردن این دو را بررسی کنید:**

- **حافظه:** `free -h` و `docker stats --no-stream` روی سرور. این ربات در آزمایش محلی حدود ۱۱۰ تا ۱۴۰ مگابایت RAM گرفت
  (با داشبورد ۱۱۲ مگابایت، بدون پردازش AI).
- **دیتابیس:** `serve` هر دقیقه به دیتابیس وصل می‌شود، پس دیتابیسی که با بی‌کاری خاموش می‌شود همیشه بیدار می‌ماند
  و سهمیهٔ ساعتی Neon Free تا آخر ماه نمی‌رسد (برآورد: ۰٫۲۵ × ۷۲۰ = ۱۸۰ CU-hour، سقف ۱۰۰). برای سرور،
  Supabase Free یا PostgreSQL روی خود سرور مناسب‌تر است. با GitHub Actions (هر ۱۵ دقیقه) Neon کافی است.

```bash
sudo bash /opt/wanger/public-bot-wanger/deploy/bootstrap.sh      # فایل رمز تازه را می‌سازد
sudo nano /opt/wanger/env/wanger-gaming.env                      # همان مقدارهای GitHub
sudo nano /opt/wanger/public-bot-wanger/deploy/.env              # wanger-gaming را به COMPOSE_PROFILES اضافه کنید، با کاما
sudo systemctl restart wanger-bots
```

پورت `127.0.0.1:8083` برای داشبورد فاز ۵ رزرو است.

## متغیرها (همه با پیشوند `WANGER_GAMING_`؛ نمونه: `.env.example`)

| متغیر | پیش‌فرض | توضیح |
|---|---|---|
| `BOT_TOKEN`، `DATABASE_URL`، `GEMINI_API_KEY` | — | Secret؛ بدون کلید Gemini فقط تیتر منبع به کانال آزمایشی می‌رود |
| `IGDB_CLIENT_ID`، `IGDB_CLIENT_SECRET` | — | Secret؛ تقویم انتشار (اختیاری) |
| `OWNER_ID`، `ADMIN_IDS` | — | مالک و ادمین‌های دیگر |
| `TELEGRAM_TEST_CHANNEL_ID` | — | کانال آزمایشی: همهٔ زبان‌ها با برچسب |
| `CHANNEL_FA`، `CHANNEL_EN`، … | — | کانال هر زبان؛ فقط در حالت `main` |
| `PUBLISH_MODE` | `dry_run` | `dry_run`، `test` یا `main` (کانال‌های عمومی، تصمیم مالک) |
| `MAX_POSTS_PER_RUN`، `MAX_ARTICLE_AGE_HOURS` | ۵، ۶ | سقف پست هر زبان در هر اجرا، بیشترین سن خبر |
| `LOG_LEVEL`، `LOG_FORMAT` | `INFO`، `json` | لاگ بدون رمز |

منابع در `config/sources.yaml`، کلمه‌های کلیدی و قواعد در `config/gaming.yaml` ، آستانه‌ها در
`config/pipeline.yaml`، زبان‌ها در `config/languages.yaml`، نام‌های محلی در `config/glossary.yaml` و قواعد انتشار در
`config/editorial.yaml`.

## دستورها

```bash
pip install -e ".[dev]"
python -m wanger_gaming validate-config
python -m wanger_gaming sources test [--all]     # تست زندهٔ فیدها؛ فقط می‌خواند
python -m wanger_gaming run-once --dry-run       # فیدهای واقعی، بدون ارسال
python -m wanger_gaming languages                # زبان‌ها، کانال‌ها و بودجهٔ AI
python -m wanger_gaming ai-check                 # یک درخواست واقعی به Gemini
python -m wanger_gaming calendar-check           # یک درخواست واقعی به IGDB
python -m wanger_gaming migrate | db-check | seed | health | serve
ruff check . && ruff format --check . && mypy && pytest -q
```

**داشبورد فقط‌خواندنی:** `WANGER_GAMING_DASHBOARD_TOKEN` (دست‌کم ۱۶ نویسهٔ تصادفی) را در فایل رمز بگذارید. داشبورد فقط روی
خود سرور باز است؛ از رایانهٔ خودتان:

```bash
ssh -i KEY -L 8083:127.0.0.1:8083 ubuntu@SERVER_IP      # بعد http://localhost:8083
```
