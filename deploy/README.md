# سرور همیشه‌روشن رایگان برای ربات‌های Wanger

همهٔ ربات‌های این مخزن روی **یک سرور کوچک رایگان** اجرا می‌شوند (تصمیم مالک، ۱۴۰۵/۰۹/۲۶: گزینهٔ «ج»).
روی سرور، هر ربات تلگرام را **همیشه** می‌خواند (جواب دکمه‌ها و دستورها در چند ثانیه) و هر ۱۰ دقیقه یک اجرای کامل
(فیدها، AI، انتشار) انجام می‌دهد. دیتابیس همان Neon قبلی است؛ چیزی جابه‌جا نمی‌شود.

**GitHub Actions پشتیبان می‌ماند:** تا وقتی سرور «علامت حیات» (heartbeat) می‌فرستد، اجراهای cron-job.org کاری
نمی‌کنند (چند ثانیه و تمام). اگر سرور خاموش شود یا از کار بیفتد، بعد از ۱۵ دقیقه همان اجراها خودشان کار را برمی‌دارند
و یک بار به مالک پیام می‌دهند. پس cron-job.org را **خاموش نکنید**.

## کدام سرور رایگان؟

| | Oracle Cloud Always Free (پیشنهاد) | Google Cloud e2-micro |
|---|---|---|
| سخت‌افزار رایگان | پردازندهٔ ARM (Ampere A1)، تا چند هسته و چند ده گیگ حافظه | ۱ هستهٔ اشتراکی، ۱ گیگ حافظه |
| جا برای چند ربات | زیاد | کم (یکی دو ربات) |
| کارت بانکی | لازم برای ثبت‌نام (فقط تأیید) | لازم (حساب Billing) |
| نکتهٔ مهم | ممکن است «Out of capacity» بدهد؛ سرور خیلی کم‌مصرف ممکن است بیکار حساب شود (پایین را ببینید) | فقط در منطقه‌های آمریکا رایگان است |

مقدارهای دقیق رایگان را هر دو شرکت گاهی عوض می‌کنند؛ موقع ساختن، صفحهٔ «Always Free» / «Free Tier» خودشان
را نگاه کنید. ثبت‌نام از کشورهای تحریم‌شده ممکن نیست.

## قدم‌به‌قدم: Oracle Cloud

1. **ثبت‌نام:** [oracle.com/cloud/free](https://www.oracle.com/cloud/free/) ← Start for free. ایمیل، تلفن و کارت.
   **Home Region** را با دقت انتخاب کنید (بعداً عوض نمی‌شود)؛ منطقه‌ای نزدیک و نه خیلی شلوغ.
2. **ساخت سرور:** منو ← Compute ← Instances ← **Create instance**
   - Name: `wanger-bots`
   - Image: **Canonical Ubuntu 24.04**
   - Shape: Ampere ← **VM.Standard.A1.Flex**، مثلاً ۲ OCPU و ۱۲ GB حافظه (داخل سهم رایگان).
     اگر «Out of capacity» داد: چند ساعت بعد دوباره، یا Shape کوچکِ AMD به اسم **VM.Standard.E2.1.Micro**.
   - Networking: پیش‌فرض (با Public IP).
   - SSH keys: **Generate a key pair for me** ← **Save private key** (این فایل کلید ورود است؛ جایی منتشرش نکنید).
   - Create. بعد از یکی دو دقیقه **Public IP address** را بردارید.
3. **وصل شدن:** در ترمینال (ویندوز: PowerShell):
   ```bash
   ssh -i مسیر-کلید.key ubuntu@PUBLIC_IP
   ```
4. **نصب (یک بار):**
   ```bash
   sudo apt-get install -y git
   git clone https://github.com/arazshirafkan/public-bot-wanger.git /tmp/pbw
   sudo bash /tmp/pbw/deploy/bootstrap.sh
   ```
   این اسکریپت Docker را نصب می‌کند، روی سرورهای کم‌حافظه swap می‌سازد، مخزن را در `/opt/wanger` می‌گذارد
   و به‌روزرسانی خودکار را روشن می‌کند.
5. **رمزها:** همان مقدارهای Secretهای GitHub را در فایل سرور بگذارید:
   ```bash
   sudo nano /opt/wanger/env/wanger-news.env
   ```
   `WANGER_NEWS_BOT_TOKEN`، `WANGER_NEWS_DATABASE_URL` (رشتهٔ Neon) و `WANGER_NEWS_GEMINI_API_KEY`. ذخیره:
   Ctrl+O، Enter، Ctrl+X. این فایل فقط برای root خواندنی است و هیچ‌وقت در git نمی‌رود.
6. **روشن کردن:**
   ```bash
   sudo systemctl start wanger-bots
   ```
   اولین بار ساختن image چند دقیقه طول می‌کشد. بعد در ربات `/status` بزنید: باید
   «اجرا: 🖥 سرور همیشه‌روشن» ببینید، و دکمه‌های پنل در چند ثانیه جواب بدهند.

## قدم‌به‌قدم: Google Cloud (جایگزین)

[console.cloud.google.com](https://console.cloud.google.com) ← یک حساب Billing ← Compute Engine ← VM instances ←
**Create instance**: Region یکی از `us-west1` / `us-central1` / `us-east1`، Machine type **e2-micro**، Boot disk
**Ubuntu 24.04 LTS** با **Standard persistent disk** و ۳۰ GB. بعد دکمهٔ **SSH** کنار سرور، و از قدم ۴ بالا ادامه.

## کارهای روزمره

| کار | دستور |
|---|---|
| وضعیت | `sudo docker compose -f /opt/wanger/public-bot-wanger/deploy/docker-compose.yml ps` |
| لاگ زنده | `sudo docker compose -f /opt/wanger/public-bot-wanger/deploy/docker-compose.yml logs -f --tail 100 wanger-news` |
| سلامت | `sudo docker compose -f /opt/wanger/public-bot-wanger/deploy/docker-compose.yml exec wanger-news python -m wanger_news health` |
| ری‌استارت | `sudo systemctl restart wanger-bots` |
| خاموش (Actions جایش کار می‌کند) | `sudo systemctl stop wanger-bots` |
| به‌روزرسانی فوری | `sudo bash /opt/wanger/public-bot-wanger/deploy/update.sh --force` |

**به‌روزرسانی خودکار:** هر ۵ دقیقه سرور نگاه می‌کند؛ اگر `main` تغییر کرده باشد، همان را می‌سازد و ربات‌ها را از
نو بالا می‌آورد (migrationها خودکار). اگر ساختن خطا بدهد، نسخهٔ قبلی روشن می‌ماند. روی سرور فایلی را دستی
عوض نکنید: به‌روزرسانی بعدی آن را برمی‌گرداند.

## امنیت

- هیچ پورتی جز SSH لازم نیست: ربات خودش به تلگرام وصل می‌شود (long polling)، کسی به سرور وصل نمی‌شود.
- کلید SSH و فایل‌های `/opt/wanger/env` را جایی منتشر نکنید. اگر کلیدی لو رفت، در کنسول کلید تازه بگذارید.
- به‌روزرسانی امنیتی خودکار اوبونتو (unattended-upgrades) روی این imageها به‌طور پیش‌فرض روشن است.

## اگر Oracle سرور را پس گرفت

Oracle طبق قوانین فعلی‌اش ممکن است سرور رایگانی را که چند روز «بیکار» (مصرف خیلی کم) بوده پس بگیرد؛ این ربات
کم‌مصرف است. دو راه: (۱) حساب را به **Pay As You Go** ارتقا دهید (منابع Always Free همچنان رایگان می‌مانند و این
قاعده برایشان اجرا نمی‌شود؛ یک Budget alert یک‌دلاری هم بگذارید)، یا (۲) اگر اتفاق افتاد، تا ساختن سرور تازه
(قدم ۲ تا ۶، حدود ۱۵ دقیقه) GitHub Actions کار را ادامه می‌دهد و ربات به شما خبر می‌دهد.

## ربات تازه روی همین سرور

اسم پوشه‌اش را به `deploy/bots` اضافه کنید، دو سرویس `<پوشه>-migrate` و `<پوشه>` را مثل Wanger News در
`deploy/docker-compose.yml` بنویسید و `deploy/env/<پوشه>.env.example` بسازید. بعد از merge، روی سرور
`sudo bash /opt/wanger/public-bot-wanger/deploy/bootstrap.sh` (فایل رمز تازه را می‌سازد) و پر کردن آن.

## Wanger Sports روی همین سرور (خاموش تا وقتی خودتان روشنش کنید)

سرویس‌های Wanger Sports در `docker-compose.yml` پشت **profile** هستند: تا روشنش نکنید روی سرور اجرا نمی‌شود و
نبودن فایل رمزش هیچ‌وقت به‌روزرسانی Wanger News را خراب نمی‌کند. روشن کردن (بعد از merge):

```bash
sudo bash /opt/wanger/public-bot-wanger/deploy/bootstrap.sh      # فایل رمز تازه را می‌سازد
sudo nano /opt/wanger/env/wanger-sports.env                      # همان مقدارهای Secretهای GitHub
echo 'COMPOSE_PROFILES=wanger-sports' | sudo tee /opt/wanger/public-bot-wanger/deploy/.env
sudo systemctl restart wanger-bots
```

بعد در ربات Sports دستور `/status` یا با `python -m wanger_sports health` وضعیت را ببینید. تا وقتی سرور علامت
حیات می‌فرستد، اجراهای زمان‌بندی‌شدهٔ Actions کاری نمی‌کنند (standby) و اگر سرور بیش از ۵ دقیقه خاموش باشد خودشان
کار را برمی‌دارند.

**داشبورد فقط‌خواندنی:** اگر `WANGER_SPORTS_DASHBOARD_TOKEN` (دست‌کم ۱۶ نویسهٔ تصادفی) را در فایل رمز بگذارید،
داشبورد روی `127.0.0.1:8081` سرور باز می‌شود (از اینترنت در دسترس نیست). از رایانهٔ خودتان:

```bash
ssh -i مسیر-کلید.key -L 8081:127.0.0.1:8081 ubuntu@PUBLIC_IP
```

و در مرورگر `http://localhost:8081` را باز کنید و توکن را وارد کنید.

## Wanger Rap News روی همین سرور (خاموش تا وقتی خودتان روشنش کنید)

مثل Sports پشت **profile** است. یک سرویس `wanger-rap-news` همهٔ نقش‌ها را اجرا می‌کند (خواندن تلگرام، پردازش،
انتشار، کارهای دوره‌ای) و Redis لازم ندارد. پیشوند متغیرهایش `WANGER_RAPNEWS_` است (بدون `_` بین RAP و NEWS).
روشن کردن (بعد از merge):

```bash
sudo bash /opt/wanger/public-bot-wanger/deploy/bootstrap.sh      # فایل رمز تازه را می‌سازد
sudo nano /opt/wanger/env/wanger-rap-news.env                    # توکن، دیتابیس، شناسهٔ ادمین‌ها
echo 'COMPOSE_PROFILES=wanger-rap-news' | sudo tee /opt/wanger/public-bot-wanger/deploy/.env
sudo systemctl restart wanger-bots
```

اگر Sports هم روشن است، هر دو را با کاما بنویسید: `COMPOSE_PROFILES=wanger-sports,wanger-rap-news`.
بررسی: `curl http://127.0.0.1:8082/health` روی سرور، یا `/status` در خود ربات. دیتابیس: `wanger-rap-news/PLAN.md`
(«گزینه‌های Deploy رایگان»): این ربات دیتابیس را هیچ‌وقت بیکار نمی‌گذارد، پس سهمیهٔ ساعتی Neon Free را زود تمام
می‌کند؛ Supabase Free یا PostgreSQL روی همین سرور مناسب‌تر است.

از فاز ۳ دیتابیس این ربات باید افزونهٔ **pgvector** داشته باشد (Neon و Supabase دارند). برای PostgreSQL روی همین سرور
ایمیج `pgvector/pgvector:pg16` را بگذارید (همان که `wanger-rap-news/docker-compose.yml` دارد؛ برای amd64 و arm64 هست).
بدون آن، `wanger-rap-news-migrate` در مهاجرت `0004` با یک پیام روشن متوقف می‌شود و ربات بالا نمی‌آید.
