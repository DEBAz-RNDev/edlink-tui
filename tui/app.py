#!/usr/bin/env python3
"""Router + loop input TUI EdLink.

Navigasi memakai stack `push()` / `pop()` sehingga tombol `[B]` selalu kembali
ke layar sebelumnya. Semua input berarti lewat satu prompt `Pilih aksi > `
(tanpa raw keystrokes, tanpa curses).
"""
from __future__ import annotations

from typing import Any

from config import load_config
from core.ai_organizer import AIOrganizer
from core.edlink_sync import EdLinkError, EdLinkSync
from core.folder_init import init_all
from tui.renderer import Renderer, clear_screen
from tui.screens import (
    ClassDetailScreen,
    ClassListScreen,
    HomeScreen,
    OrganizerScreen,
    QuitTUI,
    Screen,
    SyncScreen,
)

PROMPT = "Pilih aksi > "


class EdLinkApp:
    """Aplikasi TUI: state global, stack layar, dan loop baca aksi."""

    def __init__(
        self,
        *,
        color: bool = True,
        width: int | None = None,
        height: int | None = None,
        interactive: bool | None = None,
        sync: EdLinkSync | None = None,
    ) -> None:
        cfg = load_config()
        self.cfg = cfg
        self.sync = sync or EdLinkSync(base_dir=cfg.base_dir, map_file=cfg.map_file, state_file=cfg.state_file)
        self.organizer = AIOrganizer(cfg.base_dir)
        self.renderer = Renderer(color=color, width=width, height=height)
        self.stack: list[Screen] = []
        self.online: bool = self.sync.is_online_hint
        self.interactive = bool(interactive) if interactive is not None else True
        self.last_sync_error: str | None = None
        self.running = True
        self.push(HomeScreen(self))

    # ------------------------------------------------------------------ #
    # stack
    # ------------------------------------------------------------------ #

    @property
    def screen(self) -> Screen:
        if not self.stack:
            self.stack.append(HomeScreen(self))
        return self.stack[-1]

    def push(self, screen: Screen) -> None:
        self.stack.append(screen)
        if self.interactive:
            screen.on_enter()

    def pop(self) -> None:
        if len(self.stack) > 1:
            self.stack.pop()
        else:
            raise QuitTUI()

    # ------------------------------------------------------------------ #
    # header
    # ------------------------------------------------------------------ #

    def header_info(self) -> tuple[str, str]:
        univ = self.sync.university_name()
        tag = self._online_tag()
        if univ:
            upper = univ.upper()
            return (f"{upper} {tag}", tag)
        return (tag, "")

    def _online_tag(self) -> str:
        return "[ONLINE]" if self.online else "[OFFLINE]"

    # ------------------------------------------------------------------ #
    # aksi global
    # ------------------------------------------------------------------ #

    def refresh_classes(self) -> tuple[list[dict[str, Any]], str | None]:
        try:
            classes = self.sync.fetch_classes(refresh=True)
            self.online = True
            if not self.sync.profile:
                try:
                    self.sync.fetch_profile(refresh=False)
                except EdLinkError:
                    pass
            self.last_sync_error = None
            return classes, None
        except Exception as exc:  # noqa: BLE001
            self.online = False
            msg = self._safe_error(exc)
            self.last_sync_error = msg
            return [], msg

    def ensure_class_data(self, cls: dict[str, Any], refresh: bool = False) -> dict[str, Any] | None:
        try:
            data = self.sync.fetch_class_data(cls["id"], refresh=refresh)
            self.online = True
            self.last_sync_error = None
            return data
        except Exception as exc:  # noqa: BLE001
            self.last_sync_error = self._safe_error(exc)
            return self.sync.cached_class_data(cls["id"])

    def sync_metadata_interactive(self) -> str:
        try:
            self.sync.fetch_all_metadata(refresh=True)
            self.online = True
            self.last_sync_error = None
            self._safe_redraw_after("")
            return "Sync metadata selesai dari API."
        except Exception as exc:  # noqa: BLE001
            msg = self._safe_error(exc)
            self.last_sync_error = msg
            return f"Sync gagal: {msg}"

    def init_folders_interactive(self) -> str:
        try:
            plans = self.sync.list_course_plans()
            result = init_all(self.sync.base_dir, plans)
            self.sync.save_map()
            return f"Folder kuliah siap di {self.sync.base_dir} ({result['total_created']} baru)."
        except Exception as exc:  # noqa: BLE001
            return f"Init folder gagal: {type(exc).__name__}"

    def collect_jobs_for_classes(self, classes: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
        try:
            jobs = self.sync.build_jobs_for_classes(classes)
            self.online = True
            self.last_sync_error = None
            return jobs, None
        except Exception as exc:  # noqa: BLE001
            msg = self._safe_error(exc)
            self.last_sync_error = msg
            return [], msg

    def _safe_error(self, exc: Exception) -> str:
        text = str(exc) or type(exc).__name__
        token = None
        try:
            token = getattr(self.sync.client, "_token", None)
        except Exception:  # noqa: BLE001
            token = None
        if token:
            text = text.replace(str(token), "<REDACTED>")
        return text[:160]

    def _safe_redraw_after(self, notice: str) -> None:
        if not self.interactive:
            return
        self.redraw()
        self.screen.set_notice(notice, "green") if notice else None

    # ------------------------------------------------------------------ #
    # render & loop
    # ------------------------------------------------------------------ #

    def redraw(self) -> None:
        clear_screen()
        print(self.screen.render(), flush=True)

    def _readline(self) -> str | None:
        import sys

        sys.stdout.write(PROMPT)
        sys.stdout.flush()
        try:
            line = sys.stdin.readline()
        except (KeyboardInterrupt, EOFError):
            return None
        if line == "":
            return None
        return line.rstrip("\r\n")

    def run(self) -> int:
        if not self.interactive:
            print(self.screen.render())
            return 0
        self.redraw()
        while self.running:
            try:
                raw = self._readline()
            except KeyboardInterrupt:
                break
            if raw is None:
                break
            try:
                self.screen.handle(raw)
            except QuitTUI:
                self.running = False
                break
            except Exception as exc:  # noqa: BLE001
                self.screen.set_notice(f"Error: {self._safe_error(exc)}", "bold_red")
            if self.running:
                self.redraw()
        clear_screen()
        print("Sampai jumpa. (EdLink TUI ditutup)")
        return 0


def run_tui(*, color: bool = True) -> int:
    from tui.renderer import enable_console

    enable_console()
    app = EdLinkApp(color=color)
    return app.run()
