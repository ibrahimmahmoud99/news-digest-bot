# News Digest Bot (Telegram + Gemini + GitHub Actions)

بوت تيليجرام مجاني بالكامل (بدون سيرفر) يعمل عبر **GitHub Actions** كل 12 ساعة:
- **12:00 ظهراً** بتوقيت `UTC+3` (`09:00 UTC`)
- **12:00 صباحاً** بتوقيت `UTC+3` (`21:00 UTC`)

يجلب البوت أحدث التقارير من **WSJ** و **Washington Post** و **AP News** و **Reuters**، يركّز على أخبار **الشرق الأوسط والعالم العربي** إلى جانب أهم الأخبار العالمية، يمنع التكرار عبر `state/seen.json`، ويلخّصها عبر **Gemini API (`gemini-4-hydrogen`)** بحيث يظهر **العنوان الأصلي بالإنجليزية** متبوعاً **بملخص موجز بالعربية** ورابط التقرير.

---

## خطوات التشغيل (مرة واحدة فقط — تستغرق ~5 دقائق)

### 1. إنشاء بوت تيليجرام والحصول على `TELEGRAM_BOT_TOKEN`
1. افتح تيليجرام وابحث عن `@BotFather`.
2. أرسل له `/newbot` واختر اسماً ومعرّفاً للبوت (ينتهي بـ `bot`).
3. انسخ الـ **Token** الذي سيعطيك إياه.
4. افتح البوت الجديد واضغط **Start** (مهم حتى يتمكن من إرسال رسائل لك).

### 2. معرفة `TELEGRAM_CHAT_ID`
- أرسل أي رسالة لبوتك الجديد، ثم افتح الرابط التالي في المتصفح (مع استبدال `YOUR_TOKEN`):
  ```text
  https://api.telegram.org/botYOUR_TOKEN/getUpdates
  ```
- ابحث عن `"chat":{"id": 123456789}` وانسخ الرقم (إن أردت الإرسال لقناة أو مجموعة، أضف البوت كمشرف فيها وانسخ رقمها الذي يبدأ بـ `-100`).

### 3. الحصول على مفتاح `GEMINI_API_KEY`
1. ادخل إلى [Google AI Studio](https://aistudio.google.com/apikey).
2. اضغط **Create API key** وانسخ المفتاح.

### 4. رفع المشروع إلى GitHub وإضافة المفاتيح (Secrets)
1. أنشئ مستودعاً (Repository) جديداً على GitHub — يُفضَّل أن يكون **Private**.
2. ارفع جميع ملفات هذا المجلد إليه (تأكد من وجود مجلد `.github/workflows/news-digest.yml`).
3. داخل المستودع اذهب إلى:
   **Settings → Secrets and variables → Actions → New repository secret**
4. أضف المفاتيح الثلاثة التالية بالضبط:
   - `GEMINI_API_KEY`
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`

### 5. التجربة اليدوية فوراً
1. اذهب إلى تبويب **Actions** في المستودع.
2. اختر **News Digest Bot** من القائمة الجانبية.
3. اضغط **Run workflow** ثم **Run workflow** (يمكنك تفعيل خيار `dry_run` للتجربة داخل السجلات فقط دون إرسال رسالة).

---

## تعديل المصادر أو الإعدادات

افتح ملف `sources.json`:
- **إضافة مصدر جديد:** أضف عنصراً داخل `"sources"` برابط RSS مباشر أو رابط Google News RSS مثل:
  ```json
  {
    "name": "Financial Times",
    "feeds": [
      "https://news.google.com/rss/search?q=site:ft.com+when:14h&hl=en-US&gl=US&ceid=US:en"
    ]
  }
  ```
- **عدد الأخبار:** عدّل `max_regional` (الافتراضي `6`) و `max_global` (الافتراضي `4`).
- **تغيير التوقيت:** عدّل سطر `cron` في `.github/workflows/news-digest.yml` (بالتوقيت العالمي UTC) وقيمة `timezone_offset_hours` في `sources.json`.

---

## ملاحظات مهمة
- **الجدار المدفوع (Paywall):** مقالات WSJ و Washington Post الكاملة مدفوعة، لذلك يلتزم البوت بالتلخيص من **العنوان والملخص الافتتاحي المتاح علناً فقط** دون اختلاق تفاصيل، ويشير بوضوح عندما تكون التفاصيل محدودة.
- **دقة موعد GitHub Actions:** قد يتأخر التشغيل المجدول على GitHub بين **5 إلى 20 دقيقة** في أوقات الذروة؛ لذلك تم ضبط نافذة البحث على **14 ساعة** بدلاً من 12 حتى لا يفوت أي خبر، بينما يمنع `state/seen.json` أي تكرار.
