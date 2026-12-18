# News Digest Bot (Telegram + Gemini + GitHub Actions)

بوت تيليجرام مجاني بالكامل (بدون سيرفر) يعمل عبر **GitHub Actions** كل 12 ساعة:
- **12:00 ظهراً** بتوقيت `UTC+3` (`09:00 UTC`)
- **12:00 صباحاً** بتوقيت `UTC+3` (`21:00 UTC`)

يجلب البوت أحدث التقارير من **22 مصدراً صحفياً** (مع خلاصة تعزيز إقليمية)، يركّز على أخبار **الشرق الأوسط ومصر والمشرق** إلى جانب أهم الأخبار العالمية، يمنع التكرار عبر `state/seen.json`، ويلخّصها عبر **Gemini API (`gemini-4-hydrogen`)** مع تحويل تلقائي لنماذج احتياطية (**`gemini-3.5-flash-lite`** ثم **`gemini-3.1-flash-lite`**) عند أي ضغط مؤقت (`503`). تظهر النشرة **بالعنوان الأصلي بالإنجليزية** متبوعاً **بملخص موجز بالعربية** ورابط التقرير.

---

## المصادر المعتمدة (22 مصدراً)

| المجموعة | المصادر |
|---|---|
| **الشرق الأوسط (5)** | Al-Monitor، Middle East Eye، Al Jazeera (EN)، Asharq Al-Awsat (EN)، The National |
| **مصر والمشرق (5)** | Mada Masr (EN)، Ahram Online، Haaretz، Times of Israel، L'Orient Today |
| **وكالات أنباء (3)** | Reuters، AP News، AFP |
| **صحافة دولية (9)** | WSJ، Washington Post، Financial Times، The Guardian، BBC، France 24، DW، CNBC، NPR |

---

## خطوات التشغيل (تستغرق ~5 دقائق)

### 1. عمل Fork أو نسخ المستودع
اضغط **Fork** أعلى الصفحة أو أنشئ مستودعاً جديداً وانسخ إليه جميع الملفات (بما فيها `.github/workflows/news-digest.yml`).

### 2. إنشاء بوت تيليجرام والحصول على `TELEGRAM_BOT_TOKEN`
1. افتح تيليجرام وابحث عن `@BotFather`.
2. أرسل له `/newbot` واختر اسماً ومعرّفاً للبوت (ينتهي بـ `bot`).
3. انسخ الـ **Token** الذي سيعطيك إياه.
4. افتح البوت الجديد واضغط **Start** وأرسل له أي رسالة (مهم حتى يتمكن من إرسال رسائل لك).

### 3. معرفة `TELEGRAM_CHAT_ID`
- افتح الرابط التالي في المتصفح (مع استبدال `YOUR_TOKEN`):
  ```text
  https://api.telegram.org/botYOUR_TOKEN/getUpdates
  ```
- ابحث عن `"chat":{"id": 123456789}` وانسخ الرقم (إن أردت الإرسال لقناة أو مجموعة، أضف البوت كمشرف فيها وانسخ رقمها الذي يبدأ بـ `-100`).

### 4. الحصول على مفتاح `GEMINI_API_KEY`
1. ادخل إلى [Google AI Studio](https://aistudio.google.com/apikey).
2. اضغط **Create API key** وانسخ المفتاح.

### 5. إضافة المفاتيح السرية (GitHub Secrets)
داخل مستودعك اذهب إلى:
**Settings → Secrets and variables → Actions → New repository secret**

أضف المفاتيح الثلاثة التالية بالضبط:
- `GEMINI_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

### 6. التجربة اليدوية فوراً
1. اذهب إلى تبويب **Actions** في المستودع.
2. اختر **News Digest Bot** من القائمة الجانبية.
3. اضغط **Run workflow** (يمكنك تفعيل خيار `dry_run` للتجربة داخل السجلات فقط دون إرسال رسالة).

---

## تعديل المصادر أو الإعدادات

افتح ملف `sources.json`:
- **إضافة مصدر جديد:** أضف عنصراً داخل `"sources"` برابط RSS مباشر أو رابط Google News RSS.
- **عدد الأخبار:** عدّل `max_regional` (الافتراضي `8`) و `max_global` (الافتراضي `4`) و `max_per_source` (الافتراضي `7`).
- **النماذج الاحتياطية:** عدّل `model` و `fallback_models` حسب حاجتك.
- **تغيير التوقيت:** عدّل سطر `cron` في `.github/workflows/news-digest.yml` (بالتوقيت العالمي UTC) وقيمة `timezone_offset_hours` في `sources.json`.

---

## ملاحظات مهمة
- **الجدار المدفوع (Paywall):** المقالات خلف اشتراك (مثل WSJ و Washington Post و Financial Times و Haaretz) تُلخّص من **العنوان والنبذة المتاحة علناً فقط** دون أي تجاوز أو اختلاق تفاصيل، مع إدراج مصادر مجانية قوية موازية (BBC، France 24، DW، CNBC، NPR، The Guardian، Al Jazeera...).
- **مرونة الاتصال (`503`):** لكل طلب إلى Gemini مهلة **90 ثانية**، وعند حدوث خطأ مؤقت (`503` / `429` / `timeout`) ينتقل البوت تلقائياً إلى النموذج الاحتياطي التالي.
- **منع التكرار:** يُحفظ سجل الأخبار المرسلة آخر 7 أيام في `state/seen.json` (كبصمات hash للعناوين وتواريخ فقط بدون أي بيانات شخصية).
- **دقة موعد GitHub Actions:** قد يتأخر التشغيل المجدول بين **5 إلى 20 دقيقة** في أوقات الذروة؛ لذلك تم ضبط نافذة البحث على **14 ساعة** حتى لا يفوت أي خبر.

---

## الترخيص (License)
هذا المشروع مرخّص بموجب رخصة [MIT](LICENSE).
