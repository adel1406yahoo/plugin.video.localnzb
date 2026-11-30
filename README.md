# Adel Kodi Repository — Local NZB Streaming

المستودع الرسمي لإضافة **Local NZB Streaming** لتشغيل وبث ملفات `.nzb` مباشرة في كودي عبر اليوزنت.

## طريقة التثبيت في كودي (Installation)

### الطريقة الأولى: عبر مدير الملفات (Kodi File Manager)
1. افتح كودي ← **Settings (الإعدادات)** ← **File manager (مدير الملفات)** ← **Add source (إضافة مصدر)**.
2. أدخل الرابط التالي:
   ```
   https://adel1406yahoo.github.io/plugin.video.localnzb/
   ```
3. سمِّ المصدر `Adel Repo` واضغط **OK**.
4. ارجع إلى **Add-ons (الإضافات)** ← **Install from zip file** ← اختر `Adel Repo` ← ثبّت `repository.adel-1.0.0.zip`.
5. اختر **Install from repository** ← **Adel Repository** ← **Video add-ons** ← **Local NZB Streaming**.

### الطريقة الثانية: التحميل المباشر
حمّل ملف `repository.adel-1.0.0.zip` من الصفحة الرئيسية للمستودع وثبّته عبر **Install from zip file** ثم ثبّت الإضافة من **Adel Repository**.

## تحديث الإضافة مستقبلاً (For Maintainer)
1. عدّل ملفات الإضافة داخل `repo/plugin.video.localnzb/` وارفع رقم الإصدار في `addon.xml`.
2. شغّل السكربت:
   ```bash
   python generate_repo.py
   ```
3. ارفع التغييرات إلى GitHub (`git add . && git commit -m "Release vX.Y.Z" && git push`).
