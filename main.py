#!/usr/bin/env python3
"""Entry point EdLink TUI + CLI.

Pemakaian:
    python3 main.py                 # buka TUI interaktif
    python3 main.py tui [--no-color]
    python3 main.py init            # buat struktur folder kuliah
    python3 main.py sync --dry-run  # rencana unduhan (tidak mengunduh)
    python3 main.py sync            # tarik metadata + unduh file baru
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

# Pastikan import modul lokal bekerja walau dipanggil dari direktori lain.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import load_config  # noqa: E402
from core.edlink_sync import (  # noqa: E402
    EdLinkError,
    EdLinkSync,
    SyncError,
    human_size,
    parse_size,
)
from core.folder_init import init_all  # noqa: E402


def _print_banner(title: str) -> None:
    width = 64
    print("+" + "-" * (width - 2) + "+")
    print("| " + title.ljust(width - 4) + " |")
    print("+" + "-" * (width - 2) + "+")


def cmd_init(args: argparse.Namespace) -> int:
    cfg = load_config()
    sync = EdLinkSync(base_dir=cfg.base_dir, map_file=cfg.map_file, state_file=cfg.state_file)
    plans = sync.list_course_plans()
    result = init_all(cfg.base_dir, plans)
    sync.save_map()
    _print_banner("EDLINK TUI - INIT FOLDER KULIAH")
    print(f"Base dir        : {result['base_dir']}")
    print(f"00_INBOX        : {'siap' if result['inbox'].is_dir() else 'gagal'}")
    print(f"Semester_01..08 : {len(result['semesters'])} folder")
    print(f"Kelas dari peta : {len(result['courses'])} kelas")
    print(f"Item baru dibuat: {result['total_created']}")
    for course in result["courses"]:
        rel = f"Semester_{int(course['semester']):02d}/{course['folder']}"
        print(f"  - {rel}")
    if not result["courses"]:
        print("  (Belum ada kelas di peta; jalankan sync metadata dulu.)")
    return 0


def _cmd_sync_impl(dry_run: bool) -> int:
    cfg = load_config()
    sync = EdLinkSync(base_dir=cfg.base_dir, map_file=cfg.map_file, state_file=cfg.state_file)
    _print_banner("EDLINK TUI - SINKRONISASI" + (" (DRY-RUN)" if dry_run else ""))
    try:
        summary = sync.fetch_all_metadata(refresh=True)
    except EdLinkError as exc:
        print(f"Gagal sinkronisasi metadata: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"Gagal sinkronisasi metadata: {type(exc).__name__}: {str(exc)[:160]}")
        return 1

    classes = sync.classes
    print(f"Profil          : {((sync.profile or {}).get('name_masked') or '-')}")
    print(f"Kelas           : {summary.get('classes', len(classes))}")
    print(f"Sections        : {summary.get('sections', 0)}")
    print(f"Media unik      : {summary.get('media', 0)}")
    print(f"Base dir        : {cfg.base_dir}")

    jobs = sync.build_jobs_for_classes(classes)
    plan = sync.plan_summary(jobs)
    print()
    print("Rencana unduhan:")
    print(f"  Total media   : {plan['total']}")
    print(f"  Sudah ada     : {plan['downloaded']}")
    print(f"  Perlu unduh   : {plan['pending']} ({human_size(plan['pending_bytes'])})")
    for kind, count in sorted(plan["by_kind"].items()):
        print(f"    - {kind}: {count}")

    if dry_run:
        print()
        print("Contoh 10 tujuan file (dry-run, tidak ada yang diunduh):")
        pending = [j for j in jobs if not sync.is_downloaded(j["media_id"])]
        for job in pending[:10]:
            print(f"  {job['relative_path']}  ({human_size(job['size'])})")
        if not pending:
            print("  (tidak ada file baru)")
        return 0

    # Siapkan folder kelas dulu lalu unduh.
    result = init_all(cfg.base_dir, sync.list_course_plans())
    print()
    print(f"Folder disiapkan: {result['total_created']} item baru.")
    if not jobs:
        print("Tidak ada file untuk diunduh.")
        return 0

    def on_event(event: dict[str, Any]) -> None:
        phase = event.get("phase")
        if phase == "job_start":
            job = event.get("job") or {}
            print(f"[{event.get('index')}/{event.get('total')}] {job.get('relative_path')}")
        elif phase == "ok":
            job = event.get("job") or {}
            print(f"  OK  {human_size(event.get('entry', {}).get('bytes'))}  {job.get('filename')}")
        elif phase == "failed":
            job = event.get("job") or {}
            print(f"  GAGAL  {job.get('filename')}: {event.get('error')}")
        elif phase == "skipped":
            job = event.get("job") or {}
            print(f"  LEWATI (sudah ada)  {job.get('filename')}")

    results = sync.download_jobs(jobs, progress_cb=on_event)
    print()
    print("Selesai:")
    print(f"  Berhasil : {len(results['ok'])}")
    print(f"  Dilewati : {len(results['skipped'])}")
    print(f"  Gagal    : {len(results['failed'])}")
    return 0 if not results["failed"] else 2


def cmd_sync(args: argparse.Namespace) -> int:
    return _cmd_sync_impl(dry_run=bool(args.dry_run))


def cmd_tui(args: argparse.Namespace) -> int:
    from tui.app import run_tui

    return run_tui(color=not bool(getattr(args, "no_color", False)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="edlink",
        description="EdLink TUI - scraper & organizer materi kuliah (pure Python stdlib UI).",
    )
    parser.add_argument("--no-color", action="store_true", help="Matikan warna ANSI.")
    sub = parser.add_subparsers(dest="command")

    p_tui = sub.add_parser("tui", help="Buka TUI interaktif (default bila tanpa argumen).")
    p_tui.add_argument("--no-color", action="store_true", help="Matikan warna ANSI.")
    p_tui.set_defaults(func=cmd_tui)

    p_init = sub.add_parser("init", help="Buat struktur folder kuliah di KULIAH_BASE_DIR.")
    p_init.set_defaults(func=cmd_init)

    p_sync = sub.add_parser("sync", help="Tarik metadata + unduh materi (atau --dry-run).")
    p_sync.add_argument("--dry-run", action="store_true", help="Tampilkan rencana tanpa mengunduh.")
    p_sync.set_defaults(func=cmd_sync)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        # Tanpa subcommand -> TUI; --no-color di root tetap dipakai.
        no_color = bool(getattr(args, "no_color", False))
        from tui.app import run_tui

        return run_tui(color=not no_color)
    if getattr(args, "command", None) == "tui":
        args.no_color = bool(getattr(args, "no_color", False))
    return int(func(args))


if __name__ == "__main__":
    raise SystemExit(main())
