#!/usr/bin/env python3
"""Enam layar navigasi EdLink TUI.

1. HomeScreen        - Beranda & Semester
2. ClassListScreen   - Daftar Kelas
3. ClassDetailScreen - Ruang Kelas multi-tab (M/T/F)
4. DetailScreen      - Detail Pertemuan / Tugas & picker download
5. SyncScreen        - Proses unduh & sinkronisasi
6. OrganizerScreen   - Panel AI Organizer (Fase 4 placeholder)
"""
from __future__ import annotations

import math
import sys
import time
from pathlib import Path
from typing import Any

from config import SEMESTER_DIRS
from core.ai_organizer import AIOrganizer, AIOrganizerNotReady
from core.folder_init import init_all
from core.edlink_sync import (
    EdLinkError,
    SyncError,
    human_size,
    mask_person_name,
    strip_html,
)
from tui.renderer import Renderer, clear_screen, pad_text


class QuitTUI(Exception):
    """Sinyal keluar dari aplikasi TUI."""


def parse_number_list(raw: str) -> list[int]:
    """Parse input '1', '12', '1,3,5', '1 3 5' -> [1, 12, ...] (unik, urut)."""
    cleaned = raw.strip().replace(";", ",").replace(" ", ",")
    out: list[int] = []
    for part in cleaned.split(","):
        part = part.strip()
        if part.isdigit():
            num = int(part)
            if num > 0 and num not in out:
                out.append(num)
    return out


def media_status_token(done: int, total: int) -> tuple[str, str]:
    if total <= 0:
        return ("[--]", "dim")
    if done >= total:
        return ("[OK]", "green")
    if done > 0:
        return ("[~]", "yellow")
    return ("[ ]", "")


def short_type_tag(assessment: dict[str, Any]) -> str:
    label = str(assessment.get("type_label") or "Tugas")
    if label == "Aktivitas":
        label = "Lainnya"
    elif label.startswith("Tipe "):
        label = label[:9]
    else:
        label = label[:7]
    return f"[{label}]"


def paginate(items: list[Any], page: int, page_size: int) -> tuple[list[Any], int, int]:
    pages = max(1, math.ceil(len(items) / page_size)) if items else 1
    page = max(0, min(int(page), pages - 1))
    start = page * page_size
    return items[start : start + page_size], page, pages


class Screen:
    title = "EDLINK TUI"
    crumb_index = 0

    def __init__(self, app: Any) -> None:
        self.app = app
        self.renderer: Renderer = app.renderer
        self.notice = ""
        self.notice_style = "yellow"

    # ------------------------------------------------------------------ #
    # util layar
    # ------------------------------------------------------------------ #

    def set_notice(self, text: str, style: str = "yellow") -> None:
        self.notice = str(text or "")[:200]
        self.notice_style = style

    def clear_notice(self) -> None:
        self.notice = ""

    def header_info(self) -> tuple[str, str]:
        return self.app.header_info()

    def crumb(self) -> list[tuple[str, str]]:
        return self.renderer.stepper_segments(self.crumb_index)

    def summary_block(self, title: str, rows: list[tuple]) -> tuple[list[str], int]:
        r = self.renderer
        lines = [r.panel_top(title)]
        kv = r.kv_segment_lines(rows)
        for segs in kv:
            lines.append(r.panel_line_segments(segs))
        lines.append(r.panel_bottom())
        return lines, len(kv)

    def compute_page(
        self,
        total: int,
        reserved_base: int,
        base_option_count: int,
        max_size: int = 8,
        min_size: int = 1,
    ) -> tuple[int, int]:
        height = self.renderer.height

        def size_for(opt_count: int) -> int:
            reserved = reserved_base + 3 + self.renderer.footer_rows(opt_count)
            return max(min_size, min(max_size, height - reserved))

        page_size = size_for(base_option_count)
        pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
        if pages > 1:
            page_size = size_for(base_option_count + 2)
            pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
        return page_size, pages

    def notice_line(self) -> list[str]:
        if not self.notice:
            return []
        return [self.renderer.outer_text_line([("! ", self.notice_style), (self.notice, self.notice_style)])]

    def render(self) -> str:
        raise NotImplementedError

    def handle(self, raw: str) -> None:
        raise NotImplementedError

    def on_enter(self) -> None:
        """Hook opsional saat layar pertama kali menjadi aktif."""
        return None


# --------------------------------------------------------------------------- #
# 1. Beranda & Semester
# --------------------------------------------------------------------------- #


class HomeScreen(Screen):
    title = "EDLINK TUI | BERANDA"
    crumb_index = 0

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.page = 0

    def _semesters(self) -> list[dict[str, Any]]:
        classes = self.app.sync.classes
        base = self.app.sync.base_dir
        rows: list[dict[str, Any]] = []
        for i, sdir in enumerate(SEMESTER_DIRS, start=1):
            count = sum(1 for c in classes if int(c.get("semester") or 1) == i)
            rows.append(
                {
                    "num": i,
                    "label": sdir,
                    "count": count,
                    "exists": (base / sdir).is_dir(),
                }
            )
        return rows

    def _base_options(self) -> list[str]:
        return [
            "[1-8] Masuk Semester",
            "[L] Lihat Semua Kelas",
            "[S] Sync Metadata",
            "[I] Init Folder Kuliah",
            "[A] AI Organizer",
            "[Q] Keluar",
        ]

    def _layout(self) -> dict[str, Any]:
        r = self.renderer
        profile = self.app.sync.profile or {}
        classes = self.app.sync.classes
        status = str(profile.get("status") or "-")
        status_style = "green" if status.upper() == "ACTIVE" else "yellow"
        rows = [
            ("Nama", profile.get("name_masked") or "(belum sync)"),
            ("Email", profile.get("email_masked") or "(belum sync)"),
            ("Status", f"{status} | {len(classes)} kelas", status_style),
            ("Folder Kuliah", str(self.app.sync.base_dir)),
        ]
        summary_lines, kv_count = self.summary_block("RINGKASAN PROFIL & RUANG KULIAH", rows)
        base_opts = self._base_options()
        reserved_base = 5 + (2 + kv_count) + 2 + (1 if self.notice else 0)
        page_size, pages = self.compute_page(8, reserved_base, len(base_opts))
        semesters = self._semesters()
        page = max(0, min(self.page, pages - 1))
        self.page = page
        page_rows = semesters[page * page_size : (page + 1) * page_size]
        opts = list(base_opts)
        if pages > 1:
            opts += ["[N] Next Page", "[P] Prev Page"]
        return {
            "summary_lines": summary_lines,
            "sections": (summary_lines, kv_count),
            "semesters": semesters,
            "page_rows": page_rows,
            "page_size": page_size,
            "pages": pages,
            "page": page,
            "opts": opts,
        }

    def render(self) -> str:
        r = self.renderer
        lay = self._layout()
        tw = r.text_width
        title = "SEMESTER & FOLDER KULIAH"
        if lay["pages"] > 1:
            title += f" (hal {lay['page'] + 1}/{lay['pages']})"
        list_lines = [r.panel_top(title)]
        if not lay["page_rows"]:
            list_lines.append(r.panel_line("(Tidak ada semester.)", "dim"))
        for sem in lay["page_rows"]:
            num = sem["num"]
            count_style = "green" if sem["count"] > 0 else "dim"
            mark, mark_style = ("[v]", "green") if sem["exists"] else ("[ ]", "yellow")
            segs = [
                (f"[{num}] ", "bold_cyan"),
                (pad_text(sem["label"], 13), ""),
                (" | ", "dim"),
                (pad_text(f"{sem['count']} kelas", 9), count_style),
                (" | ", "dim"),
                (mark, mark_style),
                (" siap" if sem["exists"] else " belum", mark_style),
            ]
            list_lines.append(r.panel_line_segments(segs))
        list_lines.append(r.panel_bottom())
        blocks = [lay["summary_lines"], list_lines]
        lines = r.assemble(
            title=self.title,
            right=self.header_info(),
            crumb=self.crumb(),
            blocks=blocks,
            footer_options=lay["opts"],
        )
        if self.notice:
            # sisipkan baris notifikasi sebelum footer (setelah blok list)
            notice = r.outer_text_line([("! ", self.notice_style), (self.notice, self.notice_style)])
            marker = "\n" + r.outer_sep("double")
            idx = lines.rfind(marker)
            if idx >= 0:
                lines = lines[:idx] + "\n" + notice + lines[idx:]
            else:
                lines += "\n" + notice
        return lines

    def handle(self, raw: str) -> None:
        text = raw.strip()
        if not text:
            return
        low = text.lower()
        lay = self._layout()
        if low == "q":
            raise QuitTUI()
        if low == "n":
            if lay["page"] + 1 < lay["pages"]:
                self.page = lay["page"] + 1
                self.clear_notice()
            else:
                self.set_notice("Sudah di halaman terakhir.")
            return
        if low == "p":
            if lay["page"] > 0:
                self.page = lay["page"] - 1
                self.clear_notice()
            else:
                self.set_notice("Sudah di halaman pertama.")
            return
        if low == "l":
            self.clear_notice()
            self.app.push(ClassListScreen(self.app, semester=None))
            return
        if low == "s":
            self.set_notice(self.app.sync_metadata_interactive(), "green")
            return
        if low == "i":
            self.set_notice(self.app.init_folders_interactive(), "green")
            return
        if low == "a":
            self.clear_notice()
            self.app.push(OrganizerScreen(self.app))
            return
        nums = parse_number_list(text)
        if len(nums) == 1 and 1 <= nums[0] <= 8:
            sem = nums[0]
            if any(s["num"] == sem and s["count"] > 0 for s in lay["semesters"]):
                self.clear_notice()
                self.app.push(ClassListScreen(self.app, semester=sem))
            else:
                self.set_notice(f"Semester_{sem:02d} belum punya kelas.")
            return
        self.set_notice("Aksi tidak dikenal. Lihat OPSI NAVIGASI.")


# --------------------------------------------------------------------------- #
# 2. Daftar Kelas
# --------------------------------------------------------------------------- #


class ClassListScreen(Screen):
    title = "EDLINK TUI | DAFTAR KELAS"
    crumb_index = 1

    def __init__(self, app: Any, semester: int | None = None) -> None:
        super().__init__(app)
        self.semester = semester
        self.page = 0
        self._classes: list[dict[str, Any]] = []
        self._load_classes()

    def _load_classes(self) -> None:
        classes = self.app.sync.classes
        if self.semester is not None:
            classes = [c for c in classes if int(c.get("semester") or 1) == int(self.semester)]
        self._classes = sorted(classes, key=lambda c: str(c.get("name") or "").lower())

    def _base_options(self) -> list[str]:
        return [
            "[1-9] Buka Ruang Kelas",
            "[D] Download File",
            "[R] Refresh dari API",
            "[B] Kembali",
        ]

    def _layout(self) -> dict[str, Any]:
        r = self.renderer
        self._load_classes()
        classes = self._classes
        sem_label = f"Semester_{self.semester:02d}" if self.semester else "Semua Semester"
        rows = [
            ("Semester", sem_label),
            ("Jumlah Kelas", f"{len(classes)} kelas"),
            ("Folder Kuliah", str(self.app.sync.base_dir)),
        ]
        summary_lines, kv_count = self.summary_block("RINGKASAN DAFTAR KELAS", rows)
        base_opts = self._base_options()
        reserved_base = 5 + (2 + kv_count) + 2 + (1 if self.notice else 0)
        page_size, pages = self.compute_page(len(classes), reserved_base, len(base_opts))
        page = max(0, min(self.page, pages - 1))
        self.page = page
        page_items = classes[page * page_size : (page + 1) * page_size]
        opts = list(base_opts)
        if pages > 1:
            opts += ["[N] Next Page", "[P] Prev Page"]
        return {
            "summary_lines": summary_lines,
            "kv_count": kv_count,
            "classes": classes,
            "page_items": page_items,
            "page": page,
            "pages": pages,
            "page_size": page_size,
            "opts": opts,
            "sem_label": sem_label,
        }

    @staticmethod
    def _class_row(cls: dict[str, Any], local_idx: int, sync: Any, tw: int) -> list[tuple[str, str]]:
        prog = sync.class_progress(cls["id"])
        total = int(prog["total"])
        done = int(prog["done"])
        if not prog["checked"]:
            status_text, status_style = "?", "dim"
        elif total <= 0:
            status_text, status_style = "[--] 0 file", "dim"
        else:
            token, token_style = media_status_token(done, total)
            status_text, status_style = f"{token} {done}/{total}", token_style
        code = cls.get("shortName") or str(cls.get("id"))
        fixed = 4 + 3 + 8 + 3 + 11
        name_w = max(6, tw - fixed)
        segs = [
            (f"[{local_idx}] ", "bold_cyan"),
            (pad_text(cls.get("name") or "-", name_w), ""),
            (" | ", "dim"),
            (pad_text(code, 8), "cyan"),
            (" | ", "dim"),
            (pad_text(status_text, 11), status_style),
        ]
        return segs

    def render(self) -> str:
        r = self.renderer
        lay = self._layout()
        tw = r.text_width
        title = f"DAFTAR KELAS - {lay['sem_label']}"
        if lay["pages"] > 1:
            title += f" (hal {lay['page'] + 1}/{lay['pages']})"
        list_lines = [r.panel_top(title)]
        if not lay["page_items"]:
            list_lines.append(r.panel_line("(Belum ada kelas pada semester ini.)", "dim"))
        else:
            base_idx = lay["page"] * lay["page_size"]
            for offset, cls in enumerate(lay["page_items"]):
                segs = self._class_row(cls, offset + 1, self.app.sync, tw)
                list_lines.append(r.panel_line_segments(segs))
        list_lines.append(r.panel_bottom())
        blocks = [lay["summary_lines"], list_lines]
        lines = r.assemble(
            title=self.title,
            right=self.header_info(),
            crumb=self.crumb(),
            blocks=blocks,
            footer_options=lay["opts"],
        )
        if self.notice:
            notice = r.outer_text_line([("! ", self.notice_style), (self.notice, self.notice_style)])
            marker = "\n" + r.outer_sep("double")
            idx = lines.rfind(marker)
            lines = lines[:idx] + "\n" + notice + lines[idx:] if idx >= 0 else lines + "\n" + notice
        return lines

    def handle(self, raw: str) -> None:
        text = raw.strip()
        if not text:
            return
        low = text.lower()
        lay = self._layout()
        if low == "b":
            self.app.pop()
            return
        if low == "n":
            if lay["page"] + 1 < lay["pages"]:
                self.page = lay["page"] + 1
                self.clear_notice()
            else:
                self.set_notice("Sudah di halaman terakhir.")
            return
        if low == "p":
            if lay["page"] > 0:
                self.page = lay["page"] - 1
                self.clear_notice()
            else:
                self.set_notice("Sudah di halaman pertama.")
            return
        if low == "r":
            _, err = self.app.refresh_classes()
            self._load_classes()
            if err:
                self.set_notice(f"Refresh gagal: {err}", "bold_red")
            else:
                self.set_notice(f"Daftar kelas diperbarui dari API ({len(lay['classes'])} kelas).", "green")
            return
        if low == "d":
            if not lay["classes"]:
                self.set_notice("Tidak ada kelas untuk diunduh.")
                return
            jobs, err = self.app.collect_jobs_for_classes(lay["classes"])
            if err:
                self.set_notice(f"Gagal menyiapkan unduhan: {err}", "bold_red")
                return
            if not jobs:
                self.set_notice("Tidak ada file pada kelas-kelas ini.")
                return
            self.clear_notice()
            self.app.push(SyncScreen(self.app, jobs))
            return
        nums = parse_number_list(text)
        if nums:
            if len(nums) == 1 and 1 <= nums[0] <= len(lay["page_items"]):
                cls = lay["page_items"][nums[0] - 1]
                self.clear_notice()
                self.app.push(ClassDetailScreen(self.app, cls))
            else:
                self.set_notice("Pilih satu nomor item yang tampil di halaman ini.")
            return
        self.set_notice("Aksi tidak dikenal. Lihat OPSI NAVIGASI.")


# --------------------------------------------------------------------------- #
# 5. Proses Unduh & Sync (didefinisikan sebelum ClassDetail agar mudah dipanggil)
# --------------------------------------------------------------------------- #


class SyncScreen(Screen):
    title = "EDLINK TUI | PROSES UNDUH"
    crumb_index = 3

    def __init__(self, app: Any, jobs: list[dict[str, Any]]) -> None:
        super().__init__(app)
        dedup: dict[int, dict[str, Any]] = {}
        for job in jobs:
            dedup.setdefault(int(job["media_id"]), job)
        self.jobs = list(dedup.values())
        self.results: dict[str, Any] | None = None
        self.running = False
        self.finished = False
        self.started = False
        self.phase_text = "Menyiapkan antrian unduhan..."
        self.current_job: dict[str, Any] | None = None
        self.current_bytes = 0
        self.current_total = 0
        self.current_index = 0
        self.total_pending = sum(
            1 for j in self.jobs if not app.sync.is_downloaded(j["media_id"])
        )
        self.completed_units = 0
        self.ok_count = 0
        self.failed_count = 0
        self.skipped_count = len(self.jobs) - self.total_pending
        self.log_lines: list[str] = []
        self._last_draw = 0.0

    def on_enter(self) -> None:
        if self.started:
            return
        self.started = True
        if not self.jobs:
            self.finished = True
            self.results = {"ok": [], "skipped": [], "failed": [], "total": 0}
            self.phase_text = "Tidak ada file untuk diproses."
            return
        self.running = True
        self.phase_text = "Menyiapkan antrian unduhan..."

        def cb(event: dict[str, Any]) -> None:
            self._on_event(event)

        try:
            self.results = self.app.sync.download_jobs(self.jobs, progress_cb=cb)
        except Exception as exc:  # noqa: BLE001
            self.results = {
                "ok": [],
                "skipped": [],
                "failed": [{"job": j, "error": str(exc)} for j in self.jobs],
                "total": len(self.jobs),
            }
            self.set_notice(f"Error: {type(exc).__name__}: {str(exc)[:120]}", "bold_red")
        finally:
            self.running = False
            self.finished = True
            if self.phase_text.startswith(("Menyiapkan", "Mengunduh", "Meminta", "Jeda")):
                self.phase_text = "Selesai."
        self.app.online = True

    def _on_event(self, event: dict[str, Any]) -> None:
        phase = event.get("phase")
        if phase == "job_start":
            self.current_job = event.get("job")
            self.current_index = int(event.get("index") or 0)
            self.total_pending = max(self.total_pending, int(event.get("total") or 0))
            self.current_bytes = 0
            self.current_total = int((self.current_job or {}).get("size") or 0)
            self.phase_text = "Meminta URL unduhan... (POST /media/download/{id}/group)"
            self._draw(force=True)
        elif phase == "waiting":
            secs = float(event.get("seconds") or 0.0)
            self.phase_text = f"Jeda {secs:.1f} detik sebelum request berikutnya..."
            self._draw(force=True)
        elif phase == "downloading":
            self.current_bytes = int(event.get("bytes") or 0)
            self.current_total = int(event.get("total_bytes") or 0)
            self.phase_text = "Mengunduh file (streaming ke .part)..."
            self._draw(force=False)
        elif phase == "skipped":
            job = event.get("job") or {}
            self.log_lines.append(f"Dilewati (sudah ada): {job.get('filename', '-')}")
            self._draw(force=False)
        elif phase == "ok":
            job = event.get("job") or {}
            self.ok_count += 1
            self.completed_units += 1
            self.current_bytes = int(event.get("entry", {}).get("bytes") or (job.get("size") or 0))
            self.current_total = max(self.current_total, self.current_bytes)
            self.log_lines.append(f"[OK] {job.get('filename', '-')}")
            self.phase_text = "File selesai diunduh."
            self._draw(force=True)
        elif phase == "failed":
            job = event.get("job") or {}
            self.failed_count += 1
            self.completed_units += 1
            err = str(event.get("error") or "unknown")
            self.log_lines.append(f"[X] {job.get('filename', '-')} - {err}")
            self.phase_text = "Ada file gagal diunduh."
            self._draw(force=True)
        elif phase == "done":
            self.results = event.get("results")

    def _overall_pct(self) -> float:
        if self.finished:
            return 100.0
        if self.total_pending <= 0:
            return 0.0
        frac = 0.0
        if self.current_total > 0:
            frac = max(0.0, min(1.0, self.current_bytes / self.current_total))
        elif self.current_job is not None and self.running:
            frac = 0.05
        units = self.completed_units + frac
        return max(0.0, min(100.0, units / self.total_pending * 100.0))

    def _draw(self, force: bool = False) -> None:
        if not self.app.interactive:
            return
        now = time.monotonic()
        if not force and now - self._last_draw < 0.12:
            return
        self._last_draw = now
        clear_screen()
        sys.stdout.write(self.render() + "\n")
        try:
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass

    def _footer_opts(self) -> list[str]:
        if self.finished:
            return ["[B] Kembali"]
        return ["(Sedang memproses...)"]

    def render(self) -> str:
        r = self.renderer
        results = self.results or {}
        ok = len(results.get("ok") or [])
        failed = len(results.get("failed") or [])
        skipped = len(results.get("skipped") or [])
        if not self.finished:
            ok = self.ok_count
            failed = self.failed_count
            skipped = self.skipped_count
        total_jobs = len(self.jobs)
        status_style = "green" if self.finished and failed == 0 else ("yellow" if not self.finished else "bold_red")
        summary_rows = [
            ("Target Folder", str(self.app.sync.base_dir)),
            ("Antrian", f"{total_jobs} file | {self.completed_units}/{max(1, self.total_pending)} selesai"),
            ("Hasil", f"[OK] {ok} | [x] {skipped} dilewati | [!] {failed} gagal", status_style),
            ("Status", self.phase_text),
        ]
        summary_lines, kv_count = self.summary_block("RINGKASAN PROSES UNDUH", summary_rows)

        pct = self._overall_pct()
        job = self.current_job or {}
        active_name = job.get("filename") or "-"
        active_dir = job.get("dest_dir") or "-"
        if self.finished and results:
            if results.get("ok"):
                last_ok = results["ok"][-1]
                active_name = f"{len(results['ok'])} file berhasil diunduh"
                active_dir = last_ok.get("dest_dir") or active_dir
            elif results.get("skipped") and not results.get("failed"):
                active_name = "Semua file sudah tersedia di folder lokal"
                active_dir = (results["skipped"][-1].get("dest_dir") or active_dir)
        bar_width = 18 if r.width < 64 else 24
        prog_lines = [r.panel_top("PROGRESS UNDUH")]
        prog_lines.append(
            r.panel_line_segments(
                [("Progres : ", "cyan"), *r.progress_bar_segments(pct, bar_width=bar_width)]
            )
        )
        prog_lines.append(r.panel_line_segments([("File    : ", "cyan"), (active_name, "bold_white")]))
        prog_lines.append(r.panel_line_segments([("Tujuan  : ", "cyan"), (active_dir, "")]))
        size_total = self.current_total or int(job.get("size") or 0)
        prog_lines.append(
            r.panel_line_segments(
                [
                    ("Ukuran  : ", "cyan"),
                    (f"{human_size(self.current_bytes)} / {human_size(size_total)}", ""),
                    ("  |  ", "dim"),
                    (f"File {self.current_index}/{max(1, self.total_pending)}", "cyan"),
                ]
            )
        )
        prog_lines.append(r.panel_bottom())

        log_lines = [r.panel_top("RINGKASAN / LOG")]
        if self.finished and results:
            log_lines.append(
                r.panel_line_segments(
                    [
                        ("Selesai: ", "cyan"),
                        (f"{ok} berhasil, {skipped} dilewati, {failed} gagal.", status_style),
                    ]
                )
            )
        elif not self.log_lines:
            log_lines.append(r.panel_line("(belum ada file selesai)", "dim"))
        if self.log_lines:
            for line in self.log_lines[-2:]:
                st = "bold_red" if line.startswith("[X]") else ("green" if line.startswith("[OK]") else "")
                log_lines.append(r.panel_line_segments([(line, st)]))
        elif self.finished:
            log_lines.append(r.panel_line("(log akan muncul di sini)", "dim"))
        log_lines.append(r.panel_bottom())

        blocks = [summary_lines, prog_lines, log_lines]
        opts = self._footer_opts()
        text = r.assemble(
            title=self.title,
            right=self.header_info(),
            crumb=self.crumb(),
            blocks=blocks,
            footer_options=opts,
        )
        if self.notice:
            notice = r.outer_text_line([("! ", self.notice_style), (self.notice, self.notice_style)])
            marker = "\n" + r.outer_sep("double")
            idx = text.rfind(marker)
            text = text[:idx] + "\n" + notice + text[idx:] if idx >= 0 else text
        return text

    def handle(self, raw: str) -> None:
        text = raw.strip().lower()
        if not self.finished:
            return
        if text == "b":
            self.app.pop()


# --------------------------------------------------------------------------- #
# 3. Ruang Kelas multi-tab
# --------------------------------------------------------------------------- #


class ClassDetailScreen(Screen):
    title = "EDLINK TUI | RUANG KELAS"
    crumb_index = 2

    TABS = [("M", "Pertemuan & Materi"), ("T", "Tugas/Assessment"), ("F", "Semua File Kelas")]

    def __init__(self, app: Any, cls: dict[str, Any]) -> None:
        super().__init__(app)
        self.cls = cls
        self.tab = "M"
        self.pages = {"M": 0, "T": 0, "F": 0}
        self.selected: set[int] = set()
        self.data = self.app.ensure_class_data(cls)
        self.class_error = self.app.last_sync_error if self.data is None else None

    # ------------------------------------------------------------------ #
    # data turunan
    # ------------------------------------------------------------------ #

    def _sections(self) -> list[dict[str, Any]]:
        return list((self.data or {}).get("sections") or [])

    def _assessments(self) -> list[dict[str, Any]]:
        return list((self.data or {}).get("assessments") or [])

    def _files(self) -> list[dict[str, Any]]:
        return list((self.data or {}).get("files") or [])

    def _teachers_text(self) -> str:
        names: list[str] = []
        for sec in self._sections():
            for t in sec.get("teachers") or []:
                if t and t not in names:
                    names.append(t)
        if not names:
            return "-"
        masked = [mask_person_name(n) for n in names]
        if len(masked) <= 2:
            return ", ".join(masked)
        return ", ".join(masked[:2]) + f" +{len(masked) - 2}"

    def _tab_items(self) -> list[Any]:
        if self.tab == "M":
            return self._sections()
        if self.tab == "T":
            return self._assessments()
        return self._files()

    def _base_options(self) -> list[str]:
        if self.tab == "F":
            return [
                "[1-9] Toggle Pilih",
                "[A] Pilih Semua",
                "[D] Unduh",
                "[M/T/F] Pindah Tab",
                "[B] Kembali",
            ]
        return [
            "[1-9] Buka Detail",
            "[D] Download Semua",
            "[M/T/F] Pindah Tab",
            "[B] Kembali",
        ]

    def _layout(self) -> dict[str, Any]:
        r = self.renderer
        items = self._tab_items()
        prog = self.app.sync.class_progress(self.cls["id"])
        total_files = int(prog["total"])
        done_files = int(prog["done"])
        rel_dir = self.app.sync.course_rel_dir(self.cls)
        summary_rows = [
            ("Mata Kuliah", self.cls.get("name") or "-"),
            ("Kode / File", f"{self.cls.get('shortName') or self.cls.get('id')} | {done_files}/{total_files} file"),
            ("Dosen", self._teachers_text()),
            ("Folder Tujuan", rel_dir),
        ]
        summary_lines, kv_count = self.summary_block("RINGKASAN RUANG KELAS", summary_rows)
        tab_lines = r.tab_segment_lines(self.TABS, self.tab)
        tab_panel = [r.panel_top(f"RUANG KELAS: {self.cls.get('name') or '-'}")]
        for segs in tab_lines:
            tab_panel.append(r.panel_line_segments(segs))
        tab_panel.append(r.panel_divider())
        # panel_divider belum menutup; tab_panel akan disambung dengan list_lines (tanpa top baru)
        base_opts = self._base_options()
        reserved_base = (
            5
            + (2 + kv_count)
            + len(tab_lines)
            + 1  # divider
            + 2  # top+bottom list panel
            + (1 if self.notice else 0)
        )
        page_size, pages = self.compute_page(len(items), reserved_base, len(base_opts))
        page = max(0, min(self.pages.get(self.tab, 0), pages - 1))
        self.pages[self.tab] = page
        page_items = items[page * page_size : (page + 1) * page_size]
        opts = list(base_opts)
        if pages > 1:
            opts += ["[N] Next Page", "[P] Prev Page"]
        return {
            "summary_lines": summary_lines,
            "tab_panel": tab_panel,
            "items": items,
            "page_items": page_items,
            "page": page,
            "pages": pages,
            "page_size": page_size,
            "opts": opts,
            "files": total_files,
            "done": done_files,
        }

    def _render_section_row(self, sec: dict[str, Any], local_idx: int, tw: int) -> list[tuple[str, str]]:
        mid = int(sec.get("meet") or 1)
        total_m = int(sec.get("material_count") or 0)
        total_media, done = self.app.sync.section_progress(sec)
        token, tstyle = media_status_token(done, total_media)
        counts = f"{total_m}m/{total_media}f"
        topic_w = max(6, tw - (8 + 1 + 7 + 1 + 4))
        segs = [
            (f"[{local_idx}] ", "bold_cyan"),
            (f"P{mid:02d} ", "cyan"),
            (pad_text(sec.get("topic") or "-", topic_w), ""),
            (" ", ""),
            (counts, "dim"),
            (" ", ""),
            (token, tstyle),
        ]
        return segs

    def _render_assessment_row(self, ass: dict[str, Any], local_idx: int, tw: int) -> list[tuple[str, str]]:
        total_media, done = self.app.sync.assessment_progress(ass)
        token, tstyle = media_status_token(done, total_media)
        tag = pad_text(short_type_tag(ass), 9)
        due = pad_text(str(ass.get("deadline_short") or "-"), 5)
        title_w = max(6, tw - (4 + 9 + 1 + 1 + 5 + 1 + 4))
        segs = [
            (f"[{local_idx}] ", "bold_cyan"),
            (tag, "cyan"),
            (" ", ""),
            (pad_text(ass.get("title") or "-", title_w), ""),
            (" ", ""),
            (due, "yellow"),
            (" ", ""),
            (token, tstyle),
        ]
        return segs

    def _render_file_row(self, media: dict[str, Any], local_idx: int, tw: int) -> list[tuple[str, str]]:
        mid = int(media["id"])
        if self.app.sync.is_downloaded(mid):
            token, tstyle = "[OK]", "green"
        elif mid in self.selected:
            token, tstyle = "[x]", "green"
        else:
            token, tstyle = "[ ]", ""
        name_w = max(6, tw - (4 + 4 + 1 + 1 + 8))
        segs = [
            (f"[{local_idx}] ", "bold_cyan"),
            (token, tstyle),
            (" ", ""),
            (pad_text(media.get("name") or "-", name_w), ""),
            (" ", ""),
            (pad_text(human_size(media.get("size")), 8, "right"), "dim"),
        ]
        return segs

    def render(self) -> str:
        r = self.renderer
        lay = self._layout()
        tw = r.text_width
        panel = list(lay["tab_panel"])
        if self.class_error:
            panel.append(r.panel_line_segments([("Gagal memuat data kelas: ", "bold_red"), (self.class_error, "bold_red")]))
        elif not lay["page_items"]:
            msg = {
                "M": "(Belum ada pertemuan/materi pada kelas ini.)",
                "T": "(Belum ada tugas/assessment pada kelas ini.)",
                "F": "(Belum ada file kelas pada kelas ini.)",
            }.get(self.tab, "(Kosong.)")
            panel.append(r.panel_line(msg, "dim"))
        else:
            for offset, item in enumerate(lay["page_items"]):
                local = offset + 1
                if self.tab == "M":
                    segs = self._render_section_row(item, local, tw)
                elif self.tab == "T":
                    segs = self._render_assessment_row(item, local, tw)
                else:
                    segs = self._render_file_row(item, local, tw)
                panel.append(r.panel_line_segments(segs))
        panel.append(r.panel_bottom())
        blocks = [lay["summary_lines"], panel]
        text = r.assemble(
            title=self.title,
            right=self.header_info(),
            crumb=self.crumb(),
            blocks=blocks,
            footer_options=lay["opts"],
        )
        if self.notice:
            notice = r.outer_text_line([("! ", self.notice_style), (self.notice, self.notice_style)])
            marker = "\n" + r.outer_sep("double")
            idx = text.rfind(marker)
            text = text[:idx] + "\n" + notice + text[idx:] if idx >= 0 else text + "\n" + notice
        return text

    def _all_jobs(self) -> list[dict[str, Any]]:
        if not self.data:
            return []
        sync = self.app.sync
        jobs: dict[int, dict[str, Any]] = {}
        for sec in self._sections():
            for job in sync.jobs_for_section(self.cls, sec):
                jobs.setdefault(job["media_id"], job)
        for ass in self._assessments():
            for job in sync.jobs_for_assessment(self.cls, ass):
                jobs.setdefault(job["media_id"], job)
        for job in sync.jobs_for_class_files(self.cls, self.data):
            jobs.setdefault(job["media_id"], job)
        return list(jobs.values())

    def handle(self, raw: str) -> None:
        text = raw.strip()
        if not text:
            return
        low = text.lower()
        lay = self._layout()
        if low == "b":
            self.app.pop()
            return
        if low in ("m", "t", "f"):
            self.tab = low.upper()
            self.clear_notice()
            return
        if low == "n":
            if lay["page"] + 1 < lay["pages"]:
                self.pages[self.tab] = lay["page"] + 1
                self.clear_notice()
            else:
                self.set_notice("Sudah di halaman terakhir.")
            return
        if low == "p":
            if lay["page"] > 0:
                self.pages[self.tab] = lay["page"] - 1
                self.clear_notice()
            else:
                self.set_notice("Sudah di halaman pertama.")
            return
        if low == "r":
            self.data = self.app.ensure_class_data(self.cls, refresh=True)
            self.class_error = self.app.last_sync_error if self.data is None else None
            if self.class_error:
                self.set_notice(f"Refresh gagal: {self.class_error}", "bold_red")
            else:
                self.set_notice("Data kelas diperbarui dari API.", "green")
            return
        if low == "a":
            if self.tab != "F":
                self.set_notice("Pilih Semua hanya berlaku di tab F (Semua File Kelas).")
                return
            added = 0
            for media in self._files():
                mid = int(media["id"])
                if not self.app.sync.is_downloaded(mid) and mid not in self.selected:
                    self.selected.add(mid)
                    added += 1
            if added:
                self.set_notice(f"{added} file dipilih untuk diunduh.", "green")
            else:
                self.set_notice("Semua file sudah terunduh atau sudah dipilih.")
            return
        if low == "d":
            if self.class_error or not self.data:
                self.set_notice("Data kelas belum tersedia; coba [R] Refresh.")
                return
            if self.tab == "F" and self.selected:
                jobs = [
                    j
                    for j in self.app.sync.jobs_for_class_files(self.cls, self.data)
                    if j["media_id"] in self.selected and not self.app.sync.is_downloaded(j["media_id"])
                ]
            else:
                jobs = [j for j in self._all_jobs() if not self.app.sync.is_downloaded(j["media_id"])]
            if not jobs:
                self.set_notice("Tidak ada file yang perlu diunduh.")
                return
            self.clear_notice()
            self.app.push(SyncScreen(self.app, jobs))
            return
        nums = parse_number_list(text)
        if nums:
            if self.tab == "F":
                changed = 0
                for n in nums:
                    if 1 <= n <= len(lay["page_items"]):
                        media = lay["page_items"][n - 1]
                        mid = int(media["id"])
                        if self.app.sync.is_downloaded(mid):
                            continue
                        if mid in self.selected:
                            self.selected.discard(mid)
                        else:
                            self.selected.add(mid)
                        changed += 1
                if changed:
                    self.clear_notice()
                return
            if len(nums) == 1 and 1 <= nums[0] <= len(lay["page_items"]):
                item = lay["page_items"][nums[0] - 1]
                self.clear_notice()
                kind = "section" if self.tab == "M" else "assessment"
                self.app.push(DetailScreen(self.app, self.cls, kind, item))
            else:
                self.set_notice("Pilih satu nomor item yang tampil di halaman ini.")
            return
        self.set_notice("Aksi tidak dikenal. Lihat OPSI NAVIGASI.")


# --------------------------------------------------------------------------- #
# 4. Detail Pertemuan / Tugas & Picker Download
# --------------------------------------------------------------------------- #


class DetailScreen(Screen):
    title = "EDLINK TUI | DETAIL & UNDUH"
    crumb_index = 2

    def __init__(self, app: Any, cls: dict[str, Any], kind: str, item: dict[str, Any]) -> None:
        super().__init__(app)
        self.cls = cls
        self.kind = kind
        self.item = item
        self.page = 0
        self.selected: set[int] = set()
        if kind == "section":
            meet = int(item.get("meet") or 1)
            self.display_title = f"P{meet:02d} - {item.get('topic') or 'Pertemuan'}"
            self.info_label = "Dosen"
            self.info_value = ", ".join(mask_person_name(t) for t in (item.get("teachers") or [])) or "-"
            self.description = item.get("description") or ""
            self.attachments: list[dict[str, Any]] = []
            seen: set[int] = set()
            for mat in item.get("materials") or []:
                for med in mat.get("medias") or []:
                    if int(med["id"]) not in seen:
                        seen.add(int(med["id"]))
                        self.attachments.append(med)
            jobs = app.sync.jobs_for_section(cls, item)
            self.folder_rel = app.sync.material_rel_dir(cls, item) if self.attachments else "-"
        else:
            self.display_title = item.get("title") or "Assessment"
            self.info_label = "Deadline"
            self.info_value = str(item.get("deadline") or "-")
            self.description = item.get("description") or ""
            self.attachments = list(item.get("attachments") or [])
            jobs = app.sync.jobs_for_assessment(cls, item)
            self.folder_rel = app.sync.assessment_rel_dir(cls, item) if self.attachments else "-"
        self.job_map: dict[int, dict[str, Any]] = {int(j["media_id"]): j for j in jobs}
        self.kind_label = "Pertemuan & Materi" if kind == "section" else "Tugas / Assessment"

    def _base_options(self) -> list[str]:
        return [
            "[1-9] Toggle Pilih",
            "[A] Pilih Semua",
            "[D] Mulai Download",
            "[B] Kembali",
        ]

    def _attachments_progress(self) -> tuple[int, int]:
        total = len(self.attachments)
        done = sum(1 for m in self.attachments if self.app.sync.is_downloaded(m["id"]))
        return done, total

    def _desc_max_lines(self) -> int:
        return 2 if self.renderer.width < 76 else 3

    def _layout(self) -> dict[str, Any]:
        r = self.renderer
        done, total = self._attachments_progress()
        rows = [
            ("Mata Kuliah", self.cls.get("name") or "-"),
            ("Judul", self.display_title),
            (self.info_label, self.info_value),
            ("Jumlah File", f"{total} lampiran | {done}/{total} terunduh"),
            ("Folder Tujuan", self.folder_rel),
        ]
        summary_lines, kv_count = self.summary_block("RINGKASAN DETAIL", rows)
        desc_max = self._desc_max_lines()
        desc_lines = r.panel_wrap(self.description or "(Tidak ada deskripsi.)", max_lines=desc_max)
        desc_panel = [r.panel_top(f"DESKRIPSI ({self.kind_label})"), *desc_lines, r.panel_bottom()]
        base_opts = self._base_options()
        reserved_base = (
            5
            + (2 + kv_count)
            + (2 + len(desc_lines))
            + 2
            + (1 if self.notice else 0)
        )
        page_size, pages = self.compute_page(total, reserved_base, len(base_opts))
        page = max(0, min(self.page, pages - 1))
        self.page = page
        page_items = self.attachments[page * page_size : (page + 1) * page_size]
        opts = list(base_opts)
        if pages > 1:
            opts += ["[N] Next Page", "[P] Prev Page"]
        return {
            "summary_lines": summary_lines,
            "desc_panel": desc_panel,
            "desc_lines": desc_lines,
            "page_items": page_items,
            "page": page,
            "pages": pages,
            "page_size": page_size,
            "opts": opts,
            "total": total,
            "done": done,
        }

    def _dl_available(self, mid: int) -> bool:
        return mid in self.job_map and not self.app.sync.is_downloaded(mid)

    def render(self) -> str:
        r = self.renderer
        lay = self._layout()
        tw = r.text_width
        title = f"LAMPIRAN FILE ({lay['total']})"
        if lay["pages"] > 1:
            title += f" - hal {lay['page'] + 1}/{lay['pages']}"
        list_lines = [r.panel_top(title)]
        if not lay["page_items"]:
            list_lines.append(r.panel_line("(Tidak ada lampiran file pada item ini.)", "dim"))
        else:
            for offset, media in enumerate(lay["page_items"]):
                local = offset + 1
                mid = int(media["id"])
                if self.app.sync.is_downloaded(mid):
                    token, tstyle = "[OK]", "green"
                elif mid in self.selected:
                    token, tstyle = "[x]", "green"
                else:
                    token, tstyle = "[ ]", ""
                name_w = max(6, tw - (4 + 4 + 1 + 1 + 8))
                segs = [
                    (f"[{local}] ", "bold_cyan"),
                    (token, tstyle),
                    (" ", ""),
                    (pad_text(media.get("name") or "-", name_w), ""),
                    (" ", ""),
                    (pad_text(human_size(media.get("size")), 8, "right"), "dim"),
                ]
                list_lines.append(r.panel_line_segments(segs))
        list_lines.append(r.panel_bottom())
        blocks = [lay["summary_lines"], lay["desc_panel"], list_lines]
        text = r.assemble(
            title=self.title,
            right=self.header_info(),
            crumb=self.crumb(),
            blocks=blocks,
            footer_options=lay["opts"],
        )
        if self.notice:
            notice = r.outer_text_line([("! ", self.notice_style), (self.notice, self.notice_style)])
            marker = "\n" + r.outer_sep("double")
            idx = text.rfind(marker)
            text = text[:idx] + "\n" + notice + text[idx:] if idx >= 0 else text + "\n" + notice
        return text

    def handle(self, raw: str) -> None:
        text = raw.strip()
        if not text:
            return
        low = text.lower()
        lay = self._layout()
        if low == "b":
            self.app.pop()
            return
        if low == "n":
            if lay["page"] + 1 < lay["pages"]:
                self.page = lay["page"] + 1
                self.clear_notice()
            else:
                self.set_notice("Sudah di halaman terakhir.")
            return
        if low == "p":
            if lay["page"] > 0:
                self.page = lay["page"] - 1
                self.clear_notice()
            else:
                self.set_notice("Sudah di halaman pertama.")
            return
        if low == "a":
            added = 0
            for media in self.attachments:
                mid = int(media["id"])
                if self._dl_available(mid) and mid not in self.selected:
                    self.selected.add(mid)
                    added += 1
            if added:
                self.set_notice(f"{added} file dipilih untuk diunduh.", "green")
            else:
                self.set_notice("Tidak ada file baru untuk dipilih.")
            return
        if low == "d":
            chosen = [mid for mid in self.selected if self._dl_available(mid)]
            if not chosen:
                chosen = [
                    int(m["id"])
                    for m in self.attachments
                    if self._dl_available(int(m["id"]))
                ]
            jobs = [self.job_map[mid] for mid in chosen if mid in self.job_map]
            if not jobs:
                self.set_notice("Tidak ada file yang perlu diunduh.")
                return
            self.clear_notice()
            self.app.push(SyncScreen(self.app, jobs))
            return
        nums = parse_number_list(text)
        if nums:
            changed = 0
            for n in nums:
                if 1 <= n <= len(lay["page_items"]):
                    media = lay["page_items"][n - 1]
                    mid = int(media["id"])
                    if not self._dl_available(mid):
                        continue
                    if mid in self.selected:
                        self.selected.discard(mid)
                    else:
                        self.selected.add(mid)
                    changed += 1
            if changed:
                self.clear_notice()
            elif self.attachments:
                self.set_notice("File sudah terunduh [OK] atau nomor tidak valid.")
            return
        self.set_notice("Aksi tidak dikenal. Lihat OPSI NAVIGASI.")


# --------------------------------------------------------------------------- #
# 6. AI Organizer (Fase 4 placeholder)
# --------------------------------------------------------------------------- #


class OrganizerScreen(Screen):
    title = "EDLINK TUI | AI ORGANIZER"
    crumb_index = 0

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.organizer = AIOrganizer(app.sync.base_dir)
        self.last_action = ""

    def crumb(self) -> list[tuple[str, str]]:
        return [
            ("[v] 1. Beranda", "green"),
            (" --> ", "cyan"),
            ("[6] 6. AI Organizer", "bold_yellow"),
        ]

    def _base_options(self, active: bool) -> list[str]:
        if active:
            return ["[Y] Apply", "[U] Undo", "[R] Refresh", "[B] Kembali"]
        return ["[R] Refresh", "[B] Kembali"]

    def render(self) -> str:
        r = self.renderer
        st = self.organizer.status()
        active = bool(st["active"])
        inbox_count = int(st["count_inbox"])
        rows = [
            ("Status Modul", "AKTIF" if active else "BELUM AKTIF - Fase 4", "green" if active else "yellow"),
            ("Modul", st["module"]),
            ("Folder 00_INBOX", st["inbox_dir"]),
            ("Jumlah File", f"{inbox_count} file"),
        ]
        summary_lines, kv_count = self.summary_block("RINGKASAN AI ORGANIZER", rows)
        panel_title = "RENCANA PEMINDAHAN (DRY-RUN)" if active else "STATUS INTEGRASI FASE 4"
        content: list[tuple[str, str]] = []
        if active:
            dry = self.organizer.dry_run()
            plan = dry.get("plan") or []
            if not plan:
                content.append(("(Tidak ada rencana pemindahan.)", "dim"))
            for idx, item in enumerate(plan, start=1):
                conf = item.get("confidence", 0)
                try:
                    conf_pct = int(round(float(conf) * 100))
                except (TypeError, ValueError):
                    conf_pct = 0
                content.append(
                    (f"[{idx}] {item.get('file', '-')} --> {item.get('target', '-')} | {conf_pct}%", "")
                )
        else:
            content.append(("Modul DeepSeek Fase 4 belum aktif.", "yellow"))
            content.append(("Placeholder core/ai_organizer.py siap diintegrasikan.", ""))
            content.append(("Tidak ada file yang dipindahkan otomatis.", ""))
            if inbox_count > 0:
                content.append((f"{inbox_count} file menunggu di 00_INBOX.", ""))
            else:
                content.append(("00_INBOX kosong.", "dim"))
        if self.last_action:
            content.append((f"Aksi terakhir: {self.last_action}", "cyan"))
        opts = self._base_options(active)
        reserved = 5 + (2 + kv_count) + 2 + (1 if self.notice else 0) + 3 + r.footer_rows(len(opts))
        max_content = max(4, r.height - reserved)
        content = content[:max_content]
        panel_lines = [r.panel_top(panel_title)]
        for line, style in content:
            panel_lines.append(r.panel_line_segments([(line, style)]))
        panel_lines.append(r.panel_bottom())
        text = r.assemble(
            title=self.title,
            right=self.header_info(),
            crumb=self.crumb(),
            blocks=[summary_lines, panel_lines],
            footer_options=opts,
        )
        if self.notice:
            notice = r.outer_text_line([("! ", self.notice_style), (self.notice, self.notice_style)])
            marker = "\n" + r.outer_sep("double")
            idx = text.rfind(marker)
            text = text[:idx] + "\n" + notice + text[idx:] if idx >= 0 else text + "\n" + notice
        return text

    def handle(self, raw: str) -> None:
        text = raw.strip()
        if not text:
            return
        low = text.lower()
        active = self.organizer.is_active()
        opts = self._base_options(active)
        if low == "b":
            self.app.pop()
            return
        if low == "r":
            self.last_action = "Refresh status 00_INBOX."
            self.set_notice("Status AI Organizer diperbarui.", "green")
            return
        if low == "y":
            if not active:
                self.set_notice("AI Organizer Fase 4 belum aktif; Apply belum tersedia.")
                return
            try:
                res = self.organizer.apply(self.organizer.dry_run().get("plan"))
                self.last_action = f"Apply selesai: {res}"
                self.set_notice("Apply selesai.", "green")
            except (AIOrganizerNotReady, Exception) as exc:  # noqa: BLE001
                self.set_notice(str(exc), "bold_red")
            return
        if low == "u":
            if not active:
                self.set_notice("AI Organizer Fase 4 belum aktif; Undo belum tersedia.")
                return
            try:
                res = self.organizer.undo()
                self.last_action = f"Undo selesai: {res}"
                self.set_notice("Undo selesai.", "green")
            except (AIOrganizerNotReady, Exception) as exc:  # noqa: BLE001
                self.set_notice(str(exc), "bold_red")
            return
        self.set_notice("Aksi tidak dikenal. Lihat OPSI NAVIGASI.")
