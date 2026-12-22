# EdLink TUI

Scraper & organizer materi kuliah EdLink dengan antarmuka terminal (TUI) pure Python stdlib.
Tampilan mengikuti estetika box-drawing EdLink, responsif 52–94 kolom, tanpa emoji, dan
mendukung warna ANSI (bisa dimatikan dengan `--no-color`).

## Fitur

- Login aman via `.env` (`EDLINK_IDENTIFIER`, `EDLINK_PASSWORD`); token & device id disimpan
  di `_SYSTEM_AGENT/token_cache.json` (mode 0600, gitignored), login maksimal sekali saat cache
  kosong atau 401.
- Enam layar TUI:
  - **Beranda** — profil (tersamar), total kelas, status folder kuliah, `Semester_01..08`.
  - **Daftar Kelas** — daftar mata kuliah + status file lokal.
  - **Ruang Kelas** — tab `M` Pertemuan & Materi, `T` Tugas/Assessment, `F` Semua File Kelas.
  - **Detail & Unduh** — deskripsi, deadline, daftar lampiran `[OK]`/`[x]`/`[ ]`.
  - **Proses Unduh** — progress bar ASCII, unduhan 2 langkah ke `.part` lalu rename.
  - **AI Organizer** — placeholder Fase 4 (`core/ai_organizer.py`).
- Struktur folder kuliah otomatis:
  `00_INBOX`, `Semester_01..08`, `<kode>_<nama>_<id>/{01_Profil,02_Materi,03_Tugas,04_Praktikum,05_UTS_UAS,06_Lainnya}`.
- Penamaan file aman untuk Windows/Linux (sanitizer NFKC, reserved name, batas panjang).
- Anti-duplikat unduhan via `_SYSTEM_AGENT/sync_state.json`.
- Cache metadata di memori + `_SYSTEM_AGENT/edlink_map.json`.

## Instalasi

Butuh Python 3.10+ dan paket `requests`.

```bash
pip install requests
cp .env.example .env
# edit .env sesuai akun EdLink Anda
```

## Pemakaian

```bash
python3 main.py init             # buat struktur folder kuliah di KULIAH_BASE_DIR
python3 main.py                  # buka TUI interaktif (prompt: Pilih aksi >)
python3 main.py tui --no-color   # TUI tanpa warna ANSI
python3 main.py sync --dry-run   # rencana unduhan (tidak mengunduh)
python3 main.py sync             # tarik metadata + unduh file baru
```

Di dalam TUI, masukkan angka (`1`, `12`), multi-pilih (`1,3,5`), atau huruf pintasan
(`m`, `t`, `f`, `d`, `s`, `b`, `r`, `q`, dst). Tekan `b` untuk kembali, `q` untuk keluar.

## Struktur Proyek

```text
edlink/
├── config.py               # .env loader, KULIAH_BASE_DIR, sanitizer nama file
├── main.py                 # CLI: tui (default), init, sync [--dry-run]
├── core/
│   ├── edlink_client.py    # auth, cache token, request helper, unduhan 2 langkah
│   ├── edlink_sync.py      # fetch metadata, normalisasi, job unduhan, peta kelas
│   ├── folder_init.py      # struktur 00_INBOX + Semester_01..08 + subfolder
│   └── ai_organizer.py     # placeholder organizer Fase 4
├── tui/
│   ├── renderer.py         # mesin frame/panel box-drawing + warna ANSI
│   ├── screens.py          # 6 layar TUI + pagination
│   └── app.py              # router stack push/pop + loop interaktif
├── tools/                  # skrip discovery & verifikasi endpoint (read-only)
└── _SYSTEM_AGENT/          # cache runtime (gitignored, dibuat otomatis)
```

## Keamanan

- `.env`, `edlink_cookies.json`, `_SYSTEM_AGENT/token_cache.json`, dan seluruh cache JSON
  runtime tidak pernah di-commit.
- Kredensial, token, nama profil, email, dan nama dosen tidak dicetak/ditampilkan mentah;
  tampilan TUI menyamarkannya.
- `_SYSTEM_AGENT/token_cache.json` dan `_SYSTEM_AGENT/edlink_map.json` ditulis dengan mode 0600.

---

Built by ☠ SYSTEM BREACHED ☠ —◥꧁ SHΔDØW HΛCKΞR ꧂◤
