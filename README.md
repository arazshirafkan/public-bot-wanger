# Wanger — ربات‌های خبری

این مخزن ربات‌های خبری Wanger را نگه می‌دارد: ربات‌های پایتونی که GitHub Actions اجرایشان می‌کند تا خبر جمع
کنند، با هوش مصنوعی خلاصه و راستی‌آزمایی کنند و در کانال تلگرام منتشر کنند. **هر ربات در پوشه‌ی خودش است.**
ربات‌های Telegram Serverless در مخزن جدای [Wanger-bot](https://github.com/arazshirafkan/Wanger-bot) هستند.

> این مخزن باید **public** بماند: GitHub Actions فقط در مخزن public بدون سقف ماهانه رایگان است و این ربات‌ها
> هر چند دقیقه اجرا می‌شوند.

| پوشه | ربات | workflow | پیشوند Secretها |
|---|---|---|---|
| [`wanger-news/`](wanger-news/) | Wanger News — جمع‌آوری، راستی‌آزمایی و انتشار خبر | `wanger-news.yml` | `WANGER_NEWS_` |
| [`wanger-sports/`](wanger-sports/) | Wanger Sports — خبر ورزشی چندرشته‌ای (Phase 7) | `wanger-sports.yml` | `WANGER_SPORTS_` |
| [`wanger-rap-news/`](wanger-rap-news/) | Wanger Rap News — خبر رپ و هیپ‌هاپ فارسی از کانال‌های منبع (Phase 1) | `wanger-rap-news.yml` | `WANGER_RAPNEWS_` |
| [`wanger-gaming/`](wanger-gaming/) | Wanger Gaming News — خبر گیم، هر زبان در کانال خودش (Phase 3) | `wanger-gaming.yml` | `WANGER_GAMING_` |
| [`wanger-trade/`](wanger-trade/) | Wanger Trade News — خبر بازارهای مالی و کریپتو (Phase 3) | `wanger-trade.yml` | `WANGER_TRADE_` |
| [`wanger-study/`](wanger-study/) | Wanger Study Abroad — بورسیه، پذیرش، ویزای دانشجویی و آزمون‌ها (Phase 1) | `wanger-study.yml` | `WANGER_STUDY_` |

## سرور همیشه‌روشن

همهٔ ربات‌های این مخزن روی یک سرور رایگان اجرا می‌شوند ([`deploy/`](deploy/)، راهنمای فارسی قدم‌به‌قدم در
[`deploy/README.md`](deploy/README.md)). روی سرور هر ربات تلگرام را همیشه می‌خواند و جواب‌ها چندثانیه‌ای است؛
GitHub Actions و cron-job.org پشتیبان‌اند و تا سرور زنده است کاری نمی‌کنند. سرور خودش هر ۵ دقیقه آخرین نسخهٔ
`main` را می‌گیرد.

## قواعد مخزن

- هر ربات یک پروژه‌ی مستقل است: `pyproject.toml`، تنظیمات، promptها، migrationها، تست‌ها، README و
  `CLAUDE.md` خودش را دارد و از کد ربات دیگری import نمی‌کند.
- هر ربات workflow خودش را دارد: `.github/workflows/<پوشه>.yml`.
- Secretها و Variableها با پیشوند همان ربات نام‌گذاری می‌شوند (مثلاً `WANGER_NEWS_…`). هیچ رباتی توکن، دیتابیس یا
  کانال ربات دیگر را به کار نمی‌برد.
- هر ربات تایمر cron-job.org جدای خودش را دارد (پشتیبان سرور).
- هر ربات روی سرور همیشه‌روشن دو سرویس در `deploy/docker-compose.yml` و فایل رمز خودش دارد.
- **هستهٔ مشترک** (تصمیم مالک، ۱۴۰۵/۰۹/۲۶): در فاز ۸ ساخته می‌شود؛ تا آن موقع قاعدهٔ «هر ربات مستقل» برقرار است.

## افزودن ربات خبری تازه

1. پوشه‌ی تازه‌ای با نام `wanger-<موضوع>` بسازید؛ ساختارش مثل `wanger-news/` باشد (پکیج پایتون مستقل با
   `pyproject.toml`، `README.md` و `CLAUDE.md`).
2. فایل `.github/workflows/wanger-news.yml` را به `.github/workflows/wanger-<موضوع>.yml` کپی کنید و در آن
   `wanger-news` (پوشه، `paths` و گروه‌های `concurrency`)، `wanger_news` (پکیج پایتون) و `WANGER_NEWS_`
   (Secretها و Variableها) را به نام‌های ربات تازه عوض کنید. مرحله‌ای را که تا ساخته شدن Secret دیتابیس هیچ
   اجرایی انجام نمی‌دهد نگه دارید.
3. در **Settings ← Secrets and variables ← Actions**، Secretها و Variableهای ربات تازه را با پیشوند خودش بسازید.
4. در cron-job.org یک job جدا برای workflow تازه بسازید (راهنما: `wanger-news/README.md`، قدم ۷).
5. یک ردیف به جدول بالا و به جدول `AGENTS.md` اضافه کنید.
