# Wanger Gaming News — ربات خبر گیم

رباتی که **فقط خبر بازی‌های ویدیویی** را از فیدهای عمومی جمع می‌کند، غیرگیم و تکراری را کنار می‌گذارد، خبر حساس را
نگه می‌دارد و بقیه را با نام منبع و لینک منتشر می‌کند. هدف نهایی: هر خبر به چند زبان، هر زبان در کانال خودش.

- وضعیت: **فاز ۱**: فقط کانال **آزمایشی**، با تیتر اصلی منبع (هنوز بدون AI، خلاصه و ترجمه). جزئیات: `PLAN.md`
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
   | Variable | `WANGER_GAMING_OWNER_ID` | شناسهٔ عددی تلگرام شما |
   | Variable | `WANGER_GAMING_TELEGRAM_TEST_CHANNEL_ID` | `-100…` یا `@username` کانال آزمایشی |

   تا Secret دیتابیس نباشد، workflow هیچ کاری نمی‌کند (جز `sources test` که فقط می‌خواند).
5. **Actions ← Wanger Gaming News ← Run workflow:** اول `migrate`، بعد `run-once --dry-run`. اولین اجرا خبرهای
   موجود را فقط ذخیره می‌کند (خط پایه) و چیزی نشان نمی‌دهد؛ از اجرای بعد خبرهای تازه پیش‌نمایش می‌شوند.
6. وقتی پیش‌نمایش‌ها خوب بودند، Variable با نام `WANGER_GAMING_PUBLISH_MODE` را `test` کنید.
7. (اختیاری) زمان‌بند GitHub گاهی دیر اجرا می‌کند؛ مثل بقیهٔ ربات‌ها یک job در cron-job.org بسازید که
   `workflow_dispatch` را با `command=run-once` و `trigger=cron` صدا بزند (راهنما: `wanger-news/README.md`، قدم ۷).

کلید Gemini فقط برای فاز ۲ لازم است و باید از یک **پروژهٔ جداگانهٔ Google** باشد.

## سرور همیشه‌روشن (فعلاً خاموش)

سرویس‌ها در `deploy/docker-compose.yml` پشت profile خاموش‌اند. **قبل از روشن کردن این دو را بررسی کنید:**

- **حافظه:** `free -h` و `docker stats --no-stream` روی سرور. این ربات در آزمایش محلی حدود ۱۰۵ مگابایت RAM گرفت.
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
| `BOT_TOKEN`، `DATABASE_URL` | — | Secret |
| `OWNER_ID`، `ADMIN_IDS` | — | مالک و ادمین‌های دیگر |
| `TELEGRAM_TEST_CHANNEL_ID` | — | تنها کانالی که فاز ۱ به آن می‌فرستد |
| `PUBLISH_MODE` | `dry_run` | `dry_run` یا `test`؛ `main` در فاز ۱ رد می‌شود |
| `MAX_POSTS_PER_RUN`، `MAX_ARTICLE_AGE_HOURS` | ۵، ۶ | سقف پست در هر اجرا، بیشترین سن خبر |
| `LOG_LEVEL`، `LOG_FORMAT` | `INFO`، `json` | لاگ بدون رمز |

منابع در `config/sources.yaml`، کلمه‌های کلیدی و قواعد در `config/gaming.yaml` و آستانه‌ها در `config/pipeline.yaml`.

## دستورها

```bash
pip install -e ".[dev]"
python -m wanger_gaming validate-config
python -m wanger_gaming sources test [--all]     # تست زندهٔ فیدها؛ فقط می‌خواند
python -m wanger_gaming run-once --dry-run       # فیدهای واقعی، بدون ارسال
python -m wanger_gaming migrate | db-check | seed | health | serve
ruff check . && ruff format --check . && mypy && pytest -q
```
