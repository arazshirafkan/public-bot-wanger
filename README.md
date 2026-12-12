# Wanger — ربات‌های خبری

این مخزن ربات‌های خبری Wanger را نگه می‌دارد: ربات‌های پایتونی که GitHub Actions اجرایشان می‌کند تا خبر جمع
کنند، با هوش مصنوعی خلاصه و راستی‌آزمایی کنند و در کانال تلگرام منتشر کنند. **هر ربات در پوشه‌ی خودش است.**
ربات‌های Telegram Serverless در مخزن جدای [Wanger-bot](https://github.com/arazshirafkan/Wanger-bot) هستند.

> این مخزن باید **public** بماند: GitHub Actions فقط در مخزن public بدون سقف ماهانه رایگان است و این ربات‌ها
> هر چند دقیقه اجرا می‌شوند.

| پوشه | ربات | workflow | پیشوند Secretها |
|---|---|---|---|
| [`wanger-news/`](wanger-news/) | Wanger News — جمع‌آوری، راستی‌آزمایی و انتشار خبر | `wanger-news.yml` | `WANGER_NEWS_` |

## قواعد مخزن

- هر ربات یک پروژه‌ی مستقل است: `pyproject.toml`، تنظیمات، promptها، migrationها، تست‌ها، README و
  `CLAUDE.md` خودش را دارد و از کد ربات دیگری import نمی‌کند.
- هر ربات workflow خودش را دارد: `.github/workflows/<پوشه>.yml`.
- Secretها و Variableها با پیشوند همان ربات نام‌گذاری می‌شوند (مثلاً `WANGER_NEWS_…`). هیچ رباتی توکن، دیتابیس یا
  کانال ربات دیگر را به کار نمی‌برد.
- هر ربات تایمر cron-job.org جدای خودش را دارد.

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
