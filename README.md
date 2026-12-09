# Hermes Monitor

Aplikasi Android (Capacitor) untuk memantau **Hermes Agent** dan **9router** secara visual dari HP:
kantor agen beranimasi, kartu status per agen, panel router, dan sisa kuota per koneksi.

<p>
  <img src="qa/office-390x780.png" width="24%" alt="Tab Kantor">
  <img src="qa/cards-390x780.png" width="24%" alt="Tab Agen">
  <img src="qa/router-390x780.png" width="24%" alt="Tab Router">
  <img src="qa/quota-390x780.png" width="24%" alt="Tab Kuota">
</p>

<sub>Screenshot memakai mode demo (data simulasi).</sub>

## Fitur

| Tab | Isi |
|---|---|
| **Kantor** | Animasi hingga 9 agen (reviewer diprioritaskan) yang terhubung ke 9router dan provider (maksimal 6), dengan paket request bergerak |
| **Agen** | Status, model, token, jumlah pesan, waktu aktif terakhir, dan grafik kecil pemakaian token. Ketuk kartu untuk melihat daftar sesi |
| **Router** | Total request, token, estimasi biaya, grafik harian 7/30 hari, kondisi Raspi, serta data per provider |
| **Kuota** | Sisa kuota dan waktu reset per koneksi, plus ringkasan yang paling sedikit. Data live **hanya di mode bridge** |
| **Setelan** | Pilihan animasi (Kantor, Gudang, Luar angkasa, Radar), mode demo, mode bridge, URL, kredensial, interval refresh, dan Tes Koneksi |

Arti status agen:

| Status | Kondisi |
|---|---|
| Bekerja | Aktivitas terakhir kurang dari 20 detik lalu |
| Error | Sesi terakhir gagal, dalam 60 detik terakhir |
| Standby | Selain kondisi di atas |
| Offline | Gateway Hermes, atau gateway profil tersebut, tidak berjalan |

## Instalasi

Unduh `app-debug.apk` dari halaman [Releases](https://github.com/irfanFRizki/hermes-monitor/releases), lalu pasang di HP
(izinkan instalasi dari sumber tidak dikenal).

Kalau [tanda tangan tetap](#tanda-tangan-tetap) sudah diatur, pembaruan bisa langsung ditimpa.
Pindah dari APK lama ke APK bertanda tangan baru tetap perlu hapus aplikasi sekali.

## Cara pakai

Saat pertama dibuka, **mode demo** aktif. Untuk data asli, buka tab **Setelan**, matikan mode demo,
pilih salah satu mode di bawah, lalu tekan **Simpan & Terapkan**.

### Mode bridge (Option A)

Aplikasi hanya bicara ke satu service bridge, yang membaca metadata sesi Hermes secara read-only
dan meneruskan data 9router.

| Isian | Contoh |
|---|---|
| Mode bridge lokal | aktif |
| URL Hermes bridge | `http://192.168.7.1:8799` |
| Bridge key | key milik bridge |
| Cloudflare Access Client ID / Secret | opsional, jika bridge ada di belakang Cloudflare Access |

#### Memasang bridge di Raspi

Kodenya ada di `raspi/bridge.py`. Ia mendengarkan di `192.168.7.1:8799` dan `127.0.0.1:8799`;
kalau IP LAN Raspi berbeda, ubah `LISTEN` di file itu.

```sh
mkdir -p /root/hermes-bridge && chmod 700 /root/hermes-bridge
B=https://raw.githubusercontent.com/irfanFRizki/hermes-monitor/feature/hermes-monitor-app/raspi
wget -O /root/hermes-bridge/bridge.py $B/bridge.py
wget -O /etc/init.d/hermes-bridge $B/hermes-bridge.init
chmod +x /etc/init.d/hermes-bridge
# isi password dashboard 9router
(umask 077; echo 'ROUTER_PASSWORD=ganti-ini' > /root/hermes-bridge/.env)
vi /root/hermes-bridge/.env
/etc/init.d/hermes-bridge enable && /etc/init.d/hermes-bridge start
cat /root/hermes-bridge/bridge.key   # dibuat otomatis, isikan ke aplikasi
```

File `.env` dan `bridge.key` berisi rahasia. Jangan di-commit.

### Mode langsung

| Isian | Contoh |
|---|---|
| URL dashboard Hermes | `http://IP:9119` |
| Token sesi Hermes | kosongkan agar diambil otomatis dari halaman dashboard |
| URL 9router | `http://IP:20128` |
| Password dashboard 9router | password atau token JWT |

Di Raspi, jalankan dashboard agar bisa diakses dari LAN:

```bash
hermes dashboard --host 0.0.0.0
```

Daftar agen dibaca dari `/api/profiles` dengan format `{ profiles: [{ profile, sessions: [] }] }`.
Jika dashboard Hermes tidak mengembalikan format itu, tab Agen akan kosong. Gunakan mode bridge.

## Statistik Raspi

Layanan kecil terpisah (`raspi/hm-stats.py`) yang mengirim suhu, CPU, RAM, disk, dan uptime. Di Raspi (OpenWrt):

```bash
opkg update && opkg install python3
# salin raspi/hm-stats.py dan raspi/hm-stats.init ke /tmp di Raspi, lalu:
cp /tmp/hm-stats.py /usr/bin/hm-stats.py
cp /tmp/hm-stats.init /etc/init.d/hm-stats
chmod +x /etc/init.d/hm-stats
(umask 077; head -c 24 /dev/urandom | hexdump -e '24/1 "%02x"' > /etc/hm-stats.key)
/etc/init.d/hm-stats enable && /etc/init.d/hm-stats start
cat /etc/hm-stats.key
```

Di aplikasi: **URL statistik Raspi** `http://IP-RASPI:8800`, dan **Key** diisi hasil `cat` tadi.
Jangan buka port 8800 ke WAN.

## Grafik harian

Data diambil dari `/api/usage/chart?period=7d|30d` milik 9router. Di mode bridge, bridge harus
meneruskan `/router/api/usage/chart` beserta parameter `period`.

## Keamanan

- Gunakan di jaringan lokal atau jalur privat. Jangan membuka port dashboard atau bridge langsung ke internet.
- Aplikasi mengizinkan HTTP tanpa enkripsi (cleartext) agar bisa mengakses perangkat di LAN.
- Kredensial disimpan di penyimpanan lokal aplikasi **tanpa enkripsi**.

## Endpoint

Mode langsung:

| Layanan | Endpoint |
|---|---|
| Hermes | `/api/status`, `/api/profiles` |
| 9router | `/api/usage/stats?period=24h`, `/api/usage/request-details`, `/api/analytics/usage` (cadangan), `/api/auth/login` |

Mode bridge memakai header `Authorization: Bearer <bridge key>`:

| Endpoint bridge | Fungsi |
|---|---|
| `/hermes/api/status`, `/hermes/api/profiles` | Status gateway dan sesi per profil |
| `/router/api/usage/stats`, `/router/api/usage/request-details`, `/router/api/analytics/usage` | Data pemakaian 9router |
| `/router/api/quota` | `{ connections: [{ id, provider, account, active, supported, error, quotas: [{ label, remaining_pct, used, total, reset_at }] }] }` |

**Tes Koneksi** di Setelan menampilkan status HTTP, waktu respons, dan nama field dari `/api/status`,
`/api/profiles`, `/api/usage/stats`, dan `/api/usage/request-details`.

## Build APK

### Lewat GitHub Actions

Workflow **Build APK** (`.github/workflows/build-apk.yml`):

| Pemicu | Hasil |
|---|---|
| Pull request ke `main` | Cek sintaks JavaScript saja |
| Jalankan manual (Run workflow) | APK debug sebagai artifact `hermes-monitor-apk` |
| Push tag `v*` | APK debug sebagai artifact dan lampiran Release |

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

### Build lokal

Butuh Node.js 20, JDK 21, dan Android SDK.

```bash
npm install
npx cap add android
# izinkan HTTP ke jaringan lokal
sed -i 's/<application/<application android:usesCleartextTraffic="true"/' android/app/src/main/AndroidManifest.xml
npx cap sync android
npx @capacitor/assets generate --android
cd android && ./gradlew assembleDebug
```

Hasil: `android/app/build/outputs/apk/debug/app-debug.apk`

### Tanda tangan tetap

Buat keystore **sekali** di PC yang punya Java, lalu simpan cadangannya. Repo ini publik, jadi jangan di-commit.

```bash
keytool -genkeypair -keystore hermes.jks -alias hermes -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Hermes Monitor"
base64 -w0 hermes.jks > hermes.jks.b64
```

Di GitHub: **Settings → Secrets and variables → Actions → New repository secret**

| Nama secret | Isi |
|---|---|
| `SIGNING_KEYSTORE_BASE64` | isi file `hermes.jks.b64` |
| `SIGNING_KEYSTORE_PASSWORD` | password yang diketik saat membuat keystore |

Tanpa kedua secret itu, build tetap jalan dengan tanda tangan debug.

## Struktur

```
www/index.html        seluruh aplikasi (HTML, CSS, JavaScript)
assets/               ikon aplikasi
raspi/                bridge dan layanan statistik Raspi
qa/                   screenshot tampilan
capacitor.config.json konfigurasi Capacitor (com.irfan.hermesmonitor)
.github/workflows/    build APK
```
