# Hermes Monitor

Aplikasi Android (Capacitor) untuk memantau Hermes Agent dan 9router secara visual:
kantor agen animasi, kartu status per agen, dan panel router.

## Pakai
1. Buka app, mode demo aktif secara default.
2. Tab Setelan: matikan demo, isi URL Hermes (`http://IP:9119`) dan 9router (`http://IP:20128`), simpan.
3. Di Raspi: `hermes dashboard --host 0.0.0.0` (jaringan lokal saja).

## Build APK
Push ke GitHub, lalu jalankan workflow "Build APK" atau push tag `v1.0.0`.
APK debug otomatis jadi artifact/release, tanpa keystore manual.

## Endpoint yang dipakai
- Hermes: `/api/status`, `/api/sessions`
- 9router: `/api/usage/stats`, `/api/usage/request-details`
Nama field JSON belum terdokumentasi lengkap, jadi parser dibuat toleran.
Pakai "Tes Koneksi" di Setelan; kalau ada field yang meleset, kirim hasilnya untuk disesuaikan.
