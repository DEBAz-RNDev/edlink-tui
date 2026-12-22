#!/usr/bin/env python3
"""Placeholder rapi untuk AI Organizer Fase 4 (DeepSeek).

Fase 4 belum aktif. Modul ini menyediakan kontrak minimum agar TUI dan
`main.py` dapat memanggilnya sekarang tanpa error:

* `is_active()`      -> False selama Fase 4 belum diimplementasikan.
* `status()`         -> ringkasan folder `00_INBOX` + status modul.
* `dry_run()`        -> daftar rencana pemindahan (kosong saat placeholder).
* `apply(plan)`      -> dipanggil hanya bila aktif; raise AIOrganizerNotReady.
* `undo()`           -> dipanggil hanya bila aktif; raise AIOrganizerNotReady.

Saat Fase 4 diaktifkan, ganti implementasi method di bawah (atau subkelas
`AIOrganizer` dan set `AIOrganizer.ACTIVE = True`) tanpa mengubah layar TUI.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from config import INBOX_DIR


class AIOrganizerNotReady(RuntimeError):
    """AI Organizer Fase 4 belum aktif."""


class AIOrganizer:
    """Kontrak AI Organizer; Fase 4 (DeepSeek) belum diimplementasikan."""

    ACTIVE = False  # Fase 4 akan men-set True setelah modul DeepSeek siap.

    def __init__(self, base_dir: Path | str) -> None:
        self.base_dir = Path(base_dir)
        self.inbox_dir = self.base_dir / INBOX_DIR

    # ------------------------------------------------------------------ #
    # status
    # ------------------------------------------------------------------ #

    def is_active(self) -> bool:
        return bool(self.ACTIVE)

    def count_inbox(self) -> int:
        if not self.inbox_dir.exists():
            return 0
        total = 0
        for path in self.inbox_dir.rglob("*"):
            if path.is_file() and not path.name.startswith("."):
                total += 1
        return total

    def status(self) -> dict[str, Any]:
        active = self.is_active()
        return {
            "active": active,
            "count_inbox": self.count_inbox(),
            "inbox_dir": str(self.inbox_dir),
            "module": "core/ai_organizer.py",
            "phase": "Fase 4 (DeepSeek)" if active else "Placeholder - Fase 4 belum aktif",
            "message": (
                "AI Organizer aktif; siap menjalankan dry-run."
                if active
                else "Modul DeepSeek Fase 4 belum aktif. Placeholder siap diintegrasikan."
            ),
        }

    # ------------------------------------------------------------------ #
    # kontrak Fase 4 (akan diisi saat aktif)
    # ------------------------------------------------------------------ #

    def dry_run(self) -> dict[str, Any]:
        if not self.is_active():
            return {"active": False, "plan": [], "message": "AI Organizer Fase 4 belum aktif."}
        # Hook implementasi Fase 4: kembalikan daftar
        # [{"file": relative_path, "target": relative_path, "confidence": 0.0-1.0}]
        return {"active": True, "plan": []}

    def apply(self, plan: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if not self.is_active():
            raise AIOrganizerNotReady("AI Organizer Fase 4 belum aktif; Apply belum tersedia.")
        raise AIOrganizerNotReady("Hook apply() Fase 4 belum diisi.")

    def undo(self) -> dict[str, Any]:
        if not self.is_active():
            raise AIOrganizerNotReady("AI Organizer Fase 4 belum aktif; Undo belum tersedia.")
        raise AIOrganizerNotReady("Hook undo() Fase 4 belum diisi.")
