# Zavodga o'rnatish — tekshiruv ro'yxati

O'rnatuvchi: `installer\Output\SafeZone-Setup-1.2.0.exe` (Python yoki boshqa dastur kerak emas).

## 1. Borishdan oldin
- [ ] O'rnatuvchi fayl fleshkada, NVIDIA drayveri ham
- [ ] Har bir kameraning RTSP manzili, logini va paroli yozib olingan
- [ ] Xodimlarning yuz rasmlari: har biridan 3–5 ta, **har xil burchakdan** (bir xil rasm foyda bermaydi)

## 2. Kompyuter
- [ ] NVIDIA drayveri o'rnatilgan (`nvidia-smi` video kartani ko'rsatadi)
- [ ] Windows'da sana, vaqt va **vaqt mintaqasi** to'g'ri
- [ ] BIOS: elektr qaytganda kompyuter o'zi yonsin (Restore on AC Power Loss → Power On)
- [ ] Windows yangilanishi uchun ish vaqti belgilangan (kunduzi o'zi qayta yonmasin)
- [ ] Windows hisobiga kirish: dastur foydalanuvchi **tizimga kirgandan keyin** ochiladi. Parol
      so'ralsa, elektr uzilishidan keyin kimdir kirishi kerak — kim ekanini kelishib oling
- [ ] Kompyuter UPS orqali ulangan

## 3. Dastur
- [ ] O'rnatildi va ochildi, versiya 1.2.0 (Sozlamalar → Dastur haqida)
- [ ] Sozlamalar → Ko'rinish: **Windows bilan birga ochilsin** — yoqilgan
- [ ] Sozlamalar → Ko'rinish: obyekt nomi kiritilgan
- [ ] AI model tanlangan va "Test" muvaffaqiyatli, GPU yoqilgan
- [ ] Sozlamalar → AI model: **Eski fayllarni avtomatik tozalash** — yoqilgan
- [ ] Sozlamalar → Saqlash: rasmlar papkasi katta diskda, muddat mijoz bilan kelishilgan
- [ ] Telegram ishlatilsa: "Tekshirish" xabari keldi

## 4. Kameralar
- [ ] Hammasi "Ulangan", bitta kamera ikki marta qo'shilmagan
- [ ] Kamerada WDR/BLC yoqilgan (orqa yorug'da yuz qorong'i chiqmasin)
- [ ] Shlem talab qilinmaydigan joylar zona bilan chiqarib tashlangan
- [ ] Taqiqlangan vaqt kerak bo'lsa: soatlar va kameralar belgilangan

## 5. Topshirishdan oldin sinov
- [ ] Shlemsiz odam o'tdi → hodisa chiqdi, rasmi bor
- [ ] Shlemli odam o'tdi → hodisa **chiqmadi**
- [ ] Bitta kamera kabeli uzilib qayta ulandi → video o'zi qaytdi
- [ ] Kompyuter qayta yondi → dastur o'zi ochildi va kameralar ulandi
- [ ] Kamida 1–2 soat ishladi, hodisalar ko'z bilan tekshirildi

## Muammo bo'lsa
Fayllar: `C:\ProgramData\SafeZone\logs`

| Fayl | Nima bor |
|---|---|
| `smartgui.log` | umumiy ish jurnali |
| `supervisor.log` | dastur qachon va nega qayta ochilgan |
| `native_crash.log` | drayver yoki tizim darajasidagi qulash |
