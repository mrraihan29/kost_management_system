# Prosedur Penanganan Kegagalan Pelindungan Data Pribadi (UU 27/2022 Pasal 46)

Dokumen ini menjadi panduan operasional **Evy Kost Management (EKM)** saat terjadi atau diduga terjadi kebocoran/akses tidak sah terhadap Data Pribadi (foto KTP, data kontrak, bukti bayar, akun Staff/Owner).

## 1. Pengambil Keputusan & Eskalasi

- **Pengambil keputusan**: **Owner** (Pemilik Kost) memutuskan apakah insiden termasuk kegagalan pelindungan Data Pribadi yang wajib dilaporkan dan menyetujui isi pemberitahuan resmi.
- **Kewajiban Staff**: Segera melaporkan dugaan insiden kepada Owner secara langsung (telepon/pesan pribadi) tanpa menunggu jam kerja dan tanpa menyebarkan tangkapan layar data pribadi di grup publik.

## 2. Batas Waktu Wajib: 3 x 24 Jam (72 Jam)

Sesuai **UU No. 27 Tahun 2022 Pasal 46**, pemberitahuan tertulis wajib disampaikan paling lambat **3 x 24 jam** terhitung sejak insiden pertama kali diketahui:

| Waktu | Langkah | Penanggung Jawab |
|---|---|---|
| 0–2 jam | Isolasi akses: cabut sesi, reset 2FA Staff yang terdampak (`Reset 2FA`), rotasi kredensial/DB/secret bila perlu, dan amankan log JSON dari `stdout` container. | Owner |
| 2–24 jam | Identifikasi cakupan data (jenis data, jumlah Penghuni/Staff terdampak, periode waktu, dan penyebab insiden) dari log audit (`security` logger). | Owner |
| <= 3 x 24 jam | Kirim pemberitahuan tertulis resmi kepada **Subjek Data Pribadi** dan **Lembaga Pelindungan Data Pribadi (Otoritas PDP)**. | Owner |

## 3. Pihak yang Wajib Diberitahu

1. **Subjek Data Pribadi** yang terdampak (Penghuni dan/atau Staff terkait) melalui kontak pribadi langsung (WhatsApp/telepon/email terdaftar).
2. **Lembaga Pelindungan Data Pribadi (Otoritas PDP)** sesuai kanal pelaporan resmi pemerintah yang berlaku.

## 4. Isi Wajib Pemberitahuan Tertulis

Setiap pemberitahuan kepada Subjek Data dan Lembaga PDP sekurang-kurangnya memuat:

1. **Data Pribadi yang terungkap**: jenis data yang terdampak (misalnya nama lengkap, nomor HP, atau foto KTP — jangan lampirkan berkas KTP/bukti bayar mentah).
2. **Waktu dan kronologi**: kapan dan bagaimana kegagalan pelindungan Data Pribadi terjadi serta kapan pertama kali diketahui.
3. **Upaya penanganan dan pemulihan**: langkah penanggulangan yang telah dilakukan (misalnya pencabutan akses, reset perangkat 2FA, penghapusan berkas rentan) dan saran tindak lanjut bagi Subjek Data.
