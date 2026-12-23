# Wanger Trade News

ربات خبر بازارهای مالی: کریپتو، فارکس، طلا و نقره، نفت و کالا، سهام و شاخص‌ها، اوراق، بانک‌های مرکزی و دادهٔ
اقتصادی. **فقط خبر است؛ سیگنال، توصیه و پیش‌بینی قیمت نمی‌دهد.** این نسخه **فاز ۱** است: خبرها با تیتر اصلی منبع
فقط در کانال **آزمایشی** منتشر می‌شوند. ترجمه و خلاصهٔ فارسی، بازبینی و کانال اصلی در فاز ۲ می‌آیند (`PLAN.md`).

## چه می‌کند

هر ۱۵ دقیقه: خواندن فیدهای رسمی و خبری ← پاک‌سازی ← تشخیص بازار، دارایی و نوع رویداد ← غربال ← حذف تکراری ← انتشار.

| نتیجهٔ غربال | برای | وضعیت |
|---|---|---|
| عبور | خبر عادی بازار؛ تصمیم رسمی نرخ بهره و دادهٔ اقتصادی رسمی | منتشر می‌شود |
| نگه‌داشتن | شایعه، نظر تحلیلگر، شکایت، هک، ورشکستگی، تحریم و تعرفه، اتهام، عبارت سیگنال‌گونه | `held`؛ منتشر نمی‌شود (کارت بازبینی: فاز ۲) |
| رد | ایردراپ، پیش‌فروش، رفرال، رپورتاژ، تحلیل تکنیکال، حرکت کوچک قیمت، خبر غیرمالی | `rejected` با دلیل |

## راه‌اندازی رایگان (GitHub Actions)

1. **ربات:** در [@BotFather](https://t.me/BotFather) با `/newbot` یک ربات تازه بسازید و توکن را بردارید.
2. **کانال آزمایشی:** یک کانال خصوصی بسازید و ربات را ادمین کنید (دسترسی «Post messages»). شناسهٔ عددی آن با `-100` شروع می‌شود.
3. **دیتابیس:** یک پروژهٔ تازهٔ PostgreSQL فقط برای این ربات بسازید (Neon یا Supabase) و connection string را بردارید.
4. در GitHub: **Settings ← Secrets and variables ← Actions**.

   | نوع | نام | مقدار |
   |---|---|---|
   | Secret | `WANGER_TRADE_BOT_TOKEN` | توکن ربات |
   | Secret | `WANGER_TRADE_DATABASE_URL` | connection string |
   | Variable | `WANGER_TRADE_OWNER_ID` | شناسهٔ عددی شما |
   | Variable | `WANGER_TRADE_TELEGRAM_TEST_CHANNEL_ID` | شناسهٔ کانال آزمایشی |
   | Variable | `WANGER_TRADE_PUBLISH_MODE` | اول نگذارید (`dry_run`)، بعد `test` |

5. **Actions ← Wanger Trade News ← Run workflow:** اول `migrate`، بعد `db-check`، بعد `run-once --dry-run`.
6. متغیر `WANGER_TRADE_PUBLISH_MODE` را `test` کنید. اجرای اول هر منبع فقط خط پایه است و چیزی نمی‌فرستد؛ خبرهای بعدی منتشر می‌شوند.
7. اختیاری: در cron-job.org یک کار جدا بسازید که workflow را با `trigger=cron` اجرا کند (زمان‌بندی GitHub گاهی دیر می‌شود).

بدون `WANGER_TRADE_DATABASE_URL` هیچ اجرایی کاری نمی‌کند، جز `sources test`.

## سرور همیشه‌روشن (اختیاری، خاموش)

سرویس‌ها در `deploy/docker-compose.yml` پشت profile خاموش‌اند. **قبل از روشن کردن بررسی کنید:**

- حافظهٔ آزاد سرور: `free -m` و `sudo docker stats --no-stream`.
- سقف رایگان دیتابیس: `serve` هر دقیقه اجرا می‌شود و دیتابیس را **همیشه بیدار** نگه می‌دارد. سقف ۱۰۰ CU-hour ماهانهٔ
  Neon Free با کوچک‌ترین compute حدود ۱۶ تا ۱۷ روز دوام می‌آورد؛ Supabase Free سقف ساعت ندارد ولی ۵۰۰ مگابایت فضا دارد.
  یا `worker.interval_seconds` و `heartbeat_seconds` را در `config/pipeline.yaml` بیشتر کنید.

```bash
sudo bash /opt/wanger/public-bot-wanger/deploy/bootstrap.sh    # فایل رمز تازه را می‌سازد
sudo nano /opt/wanger/env/wanger-trade.env
sudo nano /opt/wanger/public-bot-wanger/deploy/.env            # wanger-trade را با کاما به COMPOSE_PROFILES اضافه کنید
sudo systemctl restart wanger-bots
```

تا وقتی سرور زنده است، اجراهای زمان‌بندی‌شدهٔ Actions کنار می‌مانند.

## اجرا روی رایانه

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
cp .env.example .env
.venv/bin/python -m wanger_trade sources test --all     # آزمایش زندهٔ فیدها، بدون دیتابیس
.venv/bin/python -m wanger_trade run-once --dry-run     # همه‌چیز جز ارسال
.venv/bin/pytest -q
```

بدون دیتابیس، dry run روی حافظهٔ موقت است و چون هر منبع «اولین خواندن» است پستی نشان نمی‌دهد. برای دیدن پست‌ها
یک دیتابیس بدهید (SQLite هم کافی است) و دو بار با فاصله اجرا کنید:
`WANGER_TRADE_DATABASE_URL=sqlite+aiosqlite:///local.db`.

## تنظیم بدون کد

`config/sources.yaml` منابع و امتیازها · `config/markets.yaml` بازارها، دارایی‌ها، کلمه‌ها و آستانهٔ حرکت قیمت ·
`config/events.yaml` نوع رویدادها · `config/editorial.yaml` کلمه‌های حساس، ممنوع و تبلیغاتی · `config/pipeline.yaml` بقیهٔ عددها.
بعد از هر تغییر: `python -m wanger_trade validate-config`. نتیجهٔ آزمایش منابع: `docs/SOURCES_CHECK.md`.
