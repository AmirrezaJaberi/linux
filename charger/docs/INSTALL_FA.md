# نصب و به‌روزرسانی

1. Raspberry Pi OS Lite **64-bit** را با Imager بنویسید و Verify را کامل کنید. اگر کارت در Windows دیده نمی‌شود، مالکیت USB در VMware و Eject خودکار Imager را بررسی کنید.
2. در Provisioner مدل Raspberry، پروژه، **نوع LCD صحیح**، سورس پروژه و Splash دلخواه را انتخاب کنید. Waveshare کلاسیک 4.3-inch 800×480 با `vc4-kms-dsi-waveshare-800x480` و نمایشگر رسمی Raspberry با `vc4-kms-dsi-7inch` متفاوت‌اند. مدل‌های Touch-A/QLED/DPI را به‌جای این دو حدس نزنید.
3. با کارت داخل کارت‌خوان، **Config SD Card** را بزنید. اتصال USB Gadget و overlay مخصوص LCD انتخاب‌شده در این مرحله تنظیم می‌شوند.
4. کنار همان دکمه، **Fast Kernel Boot** را بزنید. بسته و Splash مستقل انتخاب می‌شوند؛ ترتیب و صحت فایل‌ها قبل از فعال‌سازی بررسی می‌شود. این مرحله از Windows به پارتیشن ext4 دسترسی مستقیم ندارد: فایل‌های نصب یک‌بارمصرف روی boot قرار می‌گیرند. انتخاب LCD باید با Config SD Card یکی باشد؛ در غیر این صورت دوباره Config کنید. تنظیمات LCD در این مرحله تعویض نمی‌شوند.
5. کارت را امن جدا کنید و رزبری را روشن کنید. اولین بوت با کرنل اصلی بستهٔ متناظر را نصب و خودکار reboot می‌کند. این بوتِ نصب، معیار زمان بوت عادی نیست. نتیجه در `niawell-fastboot/first-boot.log` و `installed.ok` روی boot ثبت می‌شود. تنظیمات اولیهٔ Imager/اتصال شبکه در مرحلهٔ bootstrap حذف نمی‌شوند.
6. پس از بازگشت login، کابل USB داده را وصل کنید، COM را Connect کنید و **INSTALL / DEPLOY** را بزنید. این مرحله سورس انتخاب‌شده، وابستگی‌ها، Splash، اجرای خودکار Qt و پروفایل نهایی را اعمال می‌کند و سپس بوت جدید را بررسی می‌کند.

برای تغییر سورس، Project Folder را عوض کنید. برای تغییر Splash، تصویر را انتخاب و Deploy/Repair Splash را اجرا کنید. کرنل و تصویر دو دارایی مستقل‌اند. ZIP کرنل را از فیلد Kernel package انتخاب کنید؛ EXE آن را از مسیر کنار خودش نیز پیدا می‌کند.

تنها دکمهٔ اصلی **Fast Kernel Boot** باقی مانده است؛ ابزار قدیمی Fast Boot (Optimize) از رابط حذف شده است. ابزارهای تشخیصی و بازگشت برای تعمیر نگه داشته شده‌اند.

## حفظ تنظیم LCD

Config SD Card مالک انتخاب LCD است. نصب کرنل فقط انتخاب Image، مسیر DTB/overlay متناظر و cmdline بوت سفارشی را اضافه می‌کند؛ `dtoverlay` پنل، `display_auto_detect`، چرخش و timing انتخاب‌شده را جایگزین نمی‌کند. ماژول/overlayهای بسته باید با همان کرنل متناظر باشند؛ به همین دلیل مسیر فایل‌های DTB جداست. بسته برای panel-simple، ATTINY، TC358762 و EDT لازم ساخته شده است؛ زمان Waveshare باید روی همان پنل اندازه‌گیری شود.

## بازیابی

- اگر staging نخستین بوت شکست خورد، SD را برگردانید و `niawell-fastboot/first-boot.log` را بخوانید. برای لغو اجرای خودکار، `niawell-fastboot/cmdline.txt.before-fast-kernel` را به `cmdline.txt` برگردانید.
- برای بازگشت از کرنل، `config.txt.before-charger-fast1` و `cmdline.txt.before-charger-fast1` در boot موجودند. ابتدا انتخاب config اصلی را برگردانید؛ کرنل/ماژول‌های stock حذف نشده‌اند.
- روی دستگاه: `journalctl -b -u charger-splash -u niawell-kiosk --no-pager` و `systemd-analyze` را بخوانید. زمان systemd شامل firmware نیست.
- پس از نوشتن مشکوک، نتیجهٔ cache را موفقیت فرض نکنید: fsync، خروج امن و بازخوانی واقعی لازم است. خرابی فایل‌سیستم به‌تنهایی خرابی سخت‌افزاری SD را اثبات نمی‌کند.

سازوکار بوت یک‌بارمصرف بر پایهٔ [systemd-run-generator](https://www.freedesktop.org/software/systemd/man/253/systemd-run-generator.html) است. متن کامل گزارش در [BOOT_REPORT_FA.md](BOOT_REPORT_FA.md) قرار دارد.
