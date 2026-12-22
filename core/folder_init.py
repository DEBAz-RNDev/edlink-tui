#!/usr/bin/env python3
"""Generator struktur folder kuliah:

    KULIAH_BASE_DIR/
    ├── 00_INBOX/
    ├── Semester_01/
    │   └── <KODE_NAMA_MATKUL_ID>/
    │       ├── 01_Profil/
    │       ├── 02_Materi/
    │       ├── 03_Tugas/
    │       ├── 04_Praktikum/
    │       ├── 05_UTS_UAS/
    │       └── 06_Lainnya/
    ...
    └── Semester_08/

Semua nama folder disanitasi lewat `config.sanitize_filename`.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from config import (
    COURSE_SUBFOLDERS,
    INBOX_DIR,
    SEMESTER_DIRS,
    sanitize_filename,
)


def semester_dir_name(semester: int) -> str:
    sem = max(1, min(8, int(semester or 1)))
    return f"Semester_{sem:02d}"


def ensure_inbox(base_dir: Path) -> Path:
    path = Path(base_dir) / INBOX_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_semester(base_dir: Path, semester: int) -> Path:
    path = Path(base_dir) / semester_dir_name(semester)
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_course(base_dir: Path, semester: int, folder_name: str) -> dict[str, Any]:
    """Buat folder matkul + 6 subfolder. Idempoten."""
    safe_folder = sanitize_filename(folder_name, max_length=80, fallback="MATKUL")
    course_path = ensure_semester(base_dir, semester) / safe_folder
    created: list[str] = []
    if not course_path.exists():
        course_path.mkdir(parents=True, exist_ok=True)
        created.append(str(course_path))
    for sub in COURSE_SUBFOLDERS:
        sub_path = course_path / sub
        if not sub_path.exists():
            sub_path.mkdir(parents=True, exist_ok=True)
            created.append(str(sub_path))
    return {
        "semester": max(1, min(8, int(semester or 1))),
        "folder": safe_folder,
        "path": course_path,
        "created": created,
    }


def init_base_structure(base_dir: Path) -> dict[str, Any]:
    """Buat base dir, 00_INBOX, dan Semester_01..Semester_08."""
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    inbox = ensure_inbox(base)
    semesters: list[Path] = []
    for i in range(1, 9):
        sem_path = base / SEMESTER_DIRS[i - 1]
        if not sem_path.exists():
            sem_path.mkdir(parents=True, exist_ok=True)
            created.append(str(sem_path))
        semesters.append(sem_path)
    return {
        "base_dir": base,
        "inbox": inbox,
        "semesters": semesters,
        "created": created,
    }


def init_all(base_dir: Path, plans: Iterable[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Inisialisasi lengkap: struktur dasar + folder tiap matkul (bila plans ada).

    `plans` berisi dict: {"semester": int, "folder": str, "name": str, "id": ...}.
    """
    result = init_base_structure(base_dir)
    course_results: list[dict[str, Any]] = []
    for plan in plans or []:
        semester = int(plan.get("semester") or 1)
        folder = str(plan.get("folder") or sanitize_filename(plan.get("name") or "MATKUL"))
        info = ensure_course(base_dir, semester, folder)
        info["name"] = plan.get("name") or ""
        info["id"] = plan.get("id")
        course_results.append(info)
    result["courses"] = course_results
    result["total_created"] = len(result["created"]) + sum(len(c["created"]) for c in course_results)
    return result
