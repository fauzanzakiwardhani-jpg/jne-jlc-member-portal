# JLC Member Verification Portal (Python + Streamlit)

Aplikasi web internal untuk mempermudah admin loket JNE memverifikasi status keanggotaan JLC pelanggan menggunakan **Nomor Telepon** dan/atau **Alamat Email**, dilengkapi mesin **Auto-Cleaning CSV** untuk mengimpor data export JLC mentah.

## Cara Menjalankan

1. Install dependensi:
   ```bash
   pip install -r requirements.txt
   ```

2. Jalankan aplikasi:
   ```bash
   streamlit run app.py
   ```

3. Login menggunakan PIN default: `1234` (dapat diubah di variabel `ADMIN_PIN` pada `app.py`).
4. Masuk ke menu **Upload & Auto-Clean CSV**, unggah file `Member JLC.csv`, lalu klik **Simpan / Update ke Database Sekarang**.

## Tampilan & Tema

- Tema warna ada di `.streamlit/config.toml` (biru JNE, latar lembut). Ubah `primaryColor` untuk mengganti warna utama.
- Styling tambahan (kartu member, sidebar, stepper) ada di variabel `APP_CSS` pada `app.py`.
