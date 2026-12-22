#!/usr/bin/env python3
"""Konfigurasi aplikasi EdLink TUI + sanitasi nama file yang aman untuk Windows.

Semua path dan nama folder mengalir lewat modul ini agar tidak ada karakter
terlarang Windows (<>:"/\\|?*) atau nama device reserved (CON, NUL, COM1, dll).
"""
from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
DEFAULT_BASE_DIR = "~/KULIAH_SANDBOX"

# Struktur folder kuliah (dibuat oleh core.folder_init).
INBOX_DIR = "00_INBOX"
SEMESTER_DIRS = tuple(f"Semester_{i:02d}" for i in range(1, 9))
COURSE_SUBFOLDERS = (
    "01_Profil",
    "02_Materi",
    "03_Tugas",
    "04_Praktikum",
    "05_UTS_UAS",
    "06_Lainnya",
)

# Nama perangkat Windows yang tidak boleh dipakai sebagai nama file/folder.
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

# Karakter yang aman dipertahankan (selain huruf/angka Unicode).
_SAFE_PUNCT = set("._-()+&,=@#[]{}!'~^%$")
_FORBIDDEN_MAP = {'<': '_', '>': '_', ':': '_', '"': '_', '/': '_', '\\': '_', '|': '_', '?': '_', '*': '_'}


def parse_env_file(env_file: Path | str | None = None) -> dict[str, str]:
    """Parser .env sederhana (key=value, komentar #, kutip tunggal/ganda)."""
    path = Path(env_file) if env_file else ENV_FILE
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def load_base_dir(env_file: Path | str | None = None) -> Path:
    """Ambil KULIAH_BASE_DIR dari environment / .env, fallback ~/KULIAH_SANDBOX."""
    values = parse_env_file(env_file)
    raw = os.environ.get("KULIAH_BASE_DIR") or values.get("KULIAH_BASE_DIR") or DEFAULT_BASE_DIR
    raw = os.path.expandvars(str(raw).strip())
    raw = os.path.expanduser(raw)
    return Path(raw)


def sanitize_filename(name: object, max_length: int = 120, fallback: str = "file") -> str:
    """Sanitasi nama file/folder agar aman di Windows, Linux, Android/Termux.

    - NFKC normalize; ganti karakter terlarang/whitespace/kontrol dengan '_'.
    - Buang emoji/simbol dekoratif (kategori So/Sk) agar tidak merusak lebar UI.
    - Hindari nama reserved Windows (CON, PRN, AUX, NUL, COM1-9, LPT1-9).
    - Potong panjang dengan tetap mempertahankan ekstensi.
    """
    if name is None:
        return fallback
    text = unicodedata.normalize("NFKC", str(name)).strip()
    if not text:
        return fallback

    chars: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in _FORBIDDEN_MAP:
            chars.append("_")
        elif cat.startswith("C") or cat in ("So", "Sk", "Cs", "Co", "Cn"):
            chars.append("_")
        elif ch.isspace():
            chars.append("_")
        elif ch in _SAFE_PUNCT or ch.isalnum():
            chars.append(ch)
        else:
            chars.append("_")
    cleaned = "".join(chars)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = cleaned.strip(" ._")
    if not cleaned:
        return fallback

    # Reserved device name (cek bagian sebelum titik pertama/ekstensi).
    stem, dot, ext = cleaned.partition(".")
    if stem.upper() in _WINDOWS_RESERVED:
        cleaned = "_" + cleaned
        stem, dot, ext = cleaned.partition(".")

    # Batas panjang, ekstensi dipertahankan jika memungkinkan.
    if len(cleaned) > max_length:
        if dot and len(ext) <= 12:
            keep = max(1, max_length - len(ext) - 1)
            cleaned = stem[:keep].rstrip(" ._") + "." + ext
        else:
            cleaned = cleaned[:max_length].rstrip(" ._")
        if not cleaned:
            return fallback
    return cleaned


def holiday_safe_relative(path: str | Path) -> str:
    """Representasi path relatif dengan '/' untuk tampilan lintas platform."""
    return str(path).replace("\\", "/")


@dataclass(frozen=True)
class AppConfig:
    base_dir: Path
    env_file: Path = ENV_FILE
    agent_dir: Path = ROOT / "_SYSTEM_AGENT"

    @property
    def inbox_dir(self) -> Path:
        return self.base_dir / INBOX_DIR

    @property
    def map_file(self) -> Path:
        return self.agent_dir / "edlink_map.json"

    @property
    def state_file(self) -> Path:
        return self.agent_dir / "sync_state.json"

    @property
    def has_credentials(self) -> bool:
        vals = parse_env_file(self.env_file)
        return bool(vals.get("EDLINK_IDENTIFIER") and vals.get("EDLINK_PASSWORD"))


def load_config() -> AppConfig:
    return AppConfig(base_dir=load_base_dir())
