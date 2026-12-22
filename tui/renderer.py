#!/usr/bin/env python3
"""Engine box-drawing responsif untuk EdLink TUI.

100% pure Python standard library (os, sys, shutil, textwrap, unicodedata).
Tidak memakai curses. Lebar bingkai dibatasi 52..94 kolom mengikuti lebar
terminal; semua baris dijaga tepat selebar bingkai agar karakter kanan tidak
pernah melipat ke baris baru.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import textwrap
import unicodedata

MIN_WIDTH = 52
MAX_WIDTH = 94

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

STYLE_CODES: dict[str, str] = {
    "": "",
    "reset": "\x1b[0m",
    "cyan": "\x1b[36m",
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "red": "\x1b[31m",
    "magenta": "\x1b[35m",
    "blue": "\x1b[34m",
    "dim": "\x1b[2m",
    "bold": "\x1b[1;37m",
    "bold_white": "\x1b[1;97m",
    "bold_cyan": "\x1b[1;36m",
    "bold_green": "\x1b[1;32m",
    "bold_yellow": "\x1b[1;33m",
    "bold_red": "\x1b[1;31m",
}

# Rentang emoji yang disaring dari teks dinamis/UI (box-drawing & block tidak disentuh).
_EMOJI_RANGES = (
    (0x1F000, 0x1FAFF),
    (0x1F1E6, 0x1F1FF),
    (0x2600, 0x27BF),
    (0x2B00, 0x2BFF),
    (0xFE0E, 0xFE0F),
    (0x200D, 0x200D),
)


def enable_console() -> None:
    """Aktifkan VT100 ANSI (Windows) + UTF-8 stdout/stderr otomatis."""
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            for std_id in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
                handle = kernel32.GetStdHandle(std_id)
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:  # noqa: BLE001
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def strip_emoji(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if any(lo <= code <= hi for lo, hi in _EMOJI_RANGES):
            continue
        out.append(ch)
    return "".join(out)


def clean_text(value: object) -> str:
    """Teks aman 1 baris: tanpa ANSI, kontrol, emoji; whitespace dirapikan."""
    if value is None:
        return ""
    text = ANSI_RE.sub("", str(value))
    text = strip_emoji(text)
    chars: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in ("\n", "\r", "\t"):
            chars.append(" ")
        elif cat.startswith("C"):
            continue
        else:
            chars.append(ch)
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def clean_segment(value: object) -> str:
    """Bersihkan segmen tanpa meruntuhkan spasi (untuk teks yang sudah di-pad)."""
    if value is None:
        return ""
    text = ANSI_RE.sub("", str(value))
    text = strip_emoji(text)
    out: list[str] = []
    for ch in text:
        if ch in ("\n", "\r", "\t"):
            out.append(" ")
            continue
        if unicodedata.category(ch).startswith("C"):
            continue
        out.append(ch)
    return "".join(out)


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def disp_width(text: str) -> int:
    plain = ANSI_RE.sub("", str(text))
    return sum(char_width(ch) for ch in plain)


def truncate_text(text: str, width: int, ellipsis: str = "...") -> str:
    """Potong teks polos sesuai lebar tampilan; tambahkan ellipsis bila perlu."""
    clean = clean_text(text)
    if width <= 0:
        return ""
    if disp_width(clean) <= width:
        return clean
    ell = ellipsis if disp_width(ellipsis) <= width else ""
    limit = width - disp_width(ell)
    out: list[str] = []
    used = 0
    for ch in clean:
        cw = char_width(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return "".join(out) + ell


def pad_text(text: str, width: int, align: str = "left") -> str:
    fitted = truncate_text(text, width)
    pad = max(0, width - disp_width(fitted))
    if align == "right":
        return " " * pad + fitted
    if align == "center":
        left = pad // 2
        return " " * left + fitted + " " * (pad - left)
    return fitted + " " * pad


def fit_segments(segments: list[tuple[str, str]], width: int, align: str = "left") -> list[tuple[str, str]]:
    """Fitur: gabung segmen bergaya, potong ke `width`, lalu padding."""
    cleaned: list[tuple[str, str]] = []
    for text, style in segments:
        cleaned.append((clean_segment(text), style or ""))
    if width <= 0:
        return []
    total = sum(disp_width(t) for t, _ in cleaned)
    if total > width:
        ell = "..." if width > 3 else ""
        limit = width - len(ell)
        trimmed: list[tuple[str, str]] = []
        used = 0
        last_style = cleaned[-1][1] if cleaned else ""
        for text, style in cleaned:
            if used >= limit:
                break
            last_style = style
            buf: list[str] = []
            for ch in text:
                cw = char_width(ch)
                if used + cw > limit:
                    break
                buf.append(ch)
                used += cw
            if buf:
                trimmed.append(("".join(buf), style))
        if ell:
            trimmed.append((ell, last_style))
        cleaned = trimmed
        total = sum(disp_width(t) for t, _ in cleaned)
    pad = max(0, width - total)
    if pad:
        if align == "right":
            cleaned.insert(0, (" " * pad, ""))
        elif align == "center":
            left = pad // 2
            cleaned.insert(0, (" " * left, ""))
            cleaned.append((" " * (pad - left), ""))
        else:
            cleaned.append((" " * pad, ""))
    return cleaned


def clear_screen() -> None:
    sys.stdout.write("\x1b[2J\x1b[H")
    try:
        sys.stdout.flush()
    except Exception:  # noqa: BLE001
        pass


class Renderer:
    """Renderer kotak ganda + panel garis tunggal yang responsif."""

    def __init__(
        self,
        color: bool = True,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        ts = shutil.get_terminal_size((80, 24))
        cols = int(width) if width is not None else int(ts.columns)
        rows = int(height) if height is not None else int(ts.lines)
        self.width = max(MIN_WIDTH, min(MAX_WIDTH, cols))
        self.height = max(16, rows or 24)
        self.color = bool(color) and not os.environ.get("NO_COLOR")
        self.panel_width = self.width - 4
        self.text_width = self.panel_width - 4

    # ------------------------------------------------------------------ #
    # styling
    # ------------------------------------------------------------------ #

    def style(self, text: str, style: str = "") -> str:
        if not self.color or not style or style not in STYLE_CODES:
            return text
        return STYLE_CODES[style] + text + STYLE_CODES["reset"]

    def paint_segments(
        self,
        segments: list[tuple[str, str]],
        width: int | None = None,
        align: str = "left",
    ) -> str:
        fitted = fit_segments(segments, width, align) if width is not None else segments
        parts: list[str] = []
        for text, style in fitted:
            if not text:
                continue
            parts.append(self.style(text, style))
        return "".join(parts)

    # ------------------------------------------------------------------ #
    # bingkai luar ganda
    # ------------------------------------------------------------------ #

    def outer_top(self) -> str:
        return self.style("╔" + "═" * (self.width - 2) + "╗", "cyan")

    def outer_sep(self, kind: str = "thin") -> str:
        if kind == "double":
            return self.style("╠" + "═" * (self.width - 2) + "╣", "cyan")
        return self.style("╟" + "─" * (self.width - 2) + "╢", "cyan")

    def outer_bottom(self) -> str:
        return self.style("╚" + "═" * (self.width - 2) + "╝", "cyan")

    def outer_line_segments(self, segments: list[tuple[str, str]]) -> str:
        content = self.paint_segments(segments, self.width - 2)
        return self.style("║", "cyan") + content + self.style("║", "cyan")

    def outer_text_line(self, segments: list[tuple[str, str]], margin: bool = True) -> str:
        """Baris isi dengan margin 1 spasi kiri/kanan (lebar teks W-4)."""
        usable = self.width - 4 if margin else self.width - 2
        content = self.paint_segments(segments, usable)
        if margin:
            content = " " + content + " "
        return self.outer_line_segments_raw(content)

    def outer_line_segments_raw(self, content: str) -> str:
        """Bungkus konten yang sudah exact/terwarnai; padding bila kurang."""
        visible = disp_width(content)
        target = self.width - 2
        if visible > target:
            content = truncate_text(content, target)
            visible = disp_width(content)
        pad = max(0, target - visible)
        return self.style("║", "cyan") + content + " " * pad + self.style("║", "cyan")

    def outer_panel_line(self, panel_line: str) -> str:
        """Bungkus satu baris panel (lebar panel_width) ke bingkai luar."""
        visible = disp_width(panel_line)
        if visible > self.panel_width:
            panel_line = truncate_text(panel_line, self.panel_width)
            visible = disp_width(panel_line)
        pad = max(0, self.panel_width - visible)
        return self.style("║", "cyan") + " " + panel_line + " " * pad + " " + self.style("║", "cyan")

    # ------------------------------------------------------------------ #
    # header
    # ------------------------------------------------------------------ #

    def header_line(self, title: str, right: str = "", right_compact: str = "") -> str:
        usable = self.width - 4  # margin 1 kiri/kanan + ruang 1 pemisah
        title_t = clean_text(title)
        right_t = clean_text(right)
        compact_t = clean_text(right_compact)

        def total_w(t: str, r: str) -> int:
            return disp_width(t) + disp_width(r) + 1

        if compact_t and total_w(title_t, right_t) > usable and total_w(title_t, compact_t) <= usable:
            right_t = compact_t
        if total_w(title_t, right_t) > usable:
            if compact_t:
                right_t = compact_t
            if total_w(title_t, right_t) > usable:
                right_t = truncate_text(right_t, max(3, usable - disp_width(title_t) - 1))
            if total_w(title_t, right_t) > usable:
                title_t = truncate_text(title_t, max(3, usable - disp_width(right_t) - 1))
        gap = max(1, usable - disp_width(title_t) - disp_width(right_t))
        if "OFFLINE" in right_t:
            rstyle = "bold_yellow"
        elif "ONLINE" in right_t:
            rstyle = "bold_green"
        else:
            rstyle = "cyan"
        segs = [
            (" ", ""),
            (title_t, "bold_white"),
            (" " * gap, ""),
            (right_t, rstyle),
            (" ", ""),
        ]
        return self.outer_line_segments(segs)

    # ------------------------------------------------------------------ #
    # breadcrumb / stepper
    # ------------------------------------------------------------------ #

    def stepper_segments(
        self,
        current: int,
        labels: tuple[str, ...] = ("Beranda", "Kelas", "Pertemuan", "Unduh"),
        custom: list[tuple[str, str]] | None = None,
    ) -> list[tuple[str, str]]:
        usable = self.width - 4
        if custom is not None:
            return custom

        short_labels = ("Home", "Kelas", "Detail", "Unduh")

        def build(names: tuple[str, ...], numbered: bool) -> list[tuple[str, str]]:
            segs: list[tuple[str, str]] = []
            for i, name in enumerate(names):
                if i > 0:
                    segs.append((" --> ", "cyan"))
                if i < current:
                    text = f"[v] {i + 1}. {name}" if numbered else f"[v] {name}"
                    segs.append((text, "green"))
                elif i == current:
                    segs.append((f"[{i + 1}] {name}", "bold_yellow"))
                else:
                    text = f"{i + 1}. {name}" if numbered else name
                    segs.append((text, ""))
            return segs

        def width_of(segs: list[tuple[str, str]]) -> int:
            return sum(disp_width(t) for t, _ in segs)

        candidates = [
            build(tuple(labels), True),
            build(tuple(labels), False),
            build(short_labels[: len(labels)], False),
        ]
        for segs in candidates:
            if width_of(segs) <= usable:
                return segs
        return candidates[0]

    # ------------------------------------------------------------------ #
    # panel garis tunggal
    # ------------------------------------------------------------------ #

    def panel_top(self, title: str = "") -> str:
        pw = self.panel_width
        title_t = clean_text(title)
        if not title_t:
            return self.style("┌" + "─" * (pw - 2) + "┐", "cyan")
        title_t = truncate_text(title_t, max(1, pw - 6))
        fill = max(0, pw - 5 - disp_width(title_t))
        return (
            self.style("┌─ ", "cyan")
            + self.style(title_t, "bold_white")
            + self.style(" " + "─" * fill + "┐", "cyan")
        )

    def panel_divider(self, label: str = "") -> str:
        pw = self.panel_width
        if not label:
            return self.style("├" + "─" * (pw - 2) + "┤", "cyan")
        label_t = truncate_text(label, max(1, pw - 6))
        fill = max(0, pw - 5 - disp_width(label_t))
        return (
            self.style("├─ ", "cyan")
            + self.style(label_t, "cyan")
            + self.style(" " + "─" * fill + "┤", "cyan")
        )

    def panel_bottom(self) -> str:
        pw = self.panel_width
        return self.style("└" + "─" * (pw - 2) + "┘", "cyan")

    def panel_line_segments(self, segments: list[tuple[str, str]]) -> str:
        content = self.paint_segments(segments, self.text_width)
        return self.style("│ ", "cyan") + content + self.style(" │", "cyan")

    def panel_line(self, text: str = "", style: str = "") -> str:
        return self.panel_line_segments([(text, style)])

    def panel_wrap(
        self,
        text: str,
        max_lines: int | None = None,
        style: str = "",
    ) -> list[str]:
        clean = clean_text(text)
        width = self.text_width
        if not clean:
            return [self.panel_line_segments([("(kosong)", "dim")])]
        wrapped = textwrap.wrap(
            clean,
            width=max(8, width),
            break_long_words=True,
            break_on_hyphens=False,
        ) or [clean]
        if max_lines is not None and len(wrapped) > max_lines:
            wrapped = wrapped[:max_lines]
            wrapped[-1] = truncate_text(wrapped[-1] + "...", width)
        return [self.panel_line_segments([(line, style)]) for line in wrapped]

    def kv_segment_lines(
        self,
        rows: list[tuple],
        width: int | None = None,
        columns: int | None = None,
    ) -> list[list[tuple[str, str]]]:
        """Baris key-value; otomatis 2 kolom di layar lebar, 1 kolom di sempit."""
        width = width if width is not None else self.text_width
        if columns is None:
            columns = 2 if self.width >= 76 else 1

        norm: list[tuple[str, str, str]] = []
        for row in rows:
            if len(row) >= 3:
                label, value, style = row[0], row[1], row[2]
            else:
                label, value = row[0], row[1]
                style = ""
            norm.append((clean_text(label), clean_text(value), style or ""))

        if columns == 1:
            return [fit_segments([(f"{label}: ", "cyan"), (value, style)], width) for label, value, style in norm]

        gap = 2
        col_w = max(8, (width - gap) // 2)
        out: list[list[tuple[str, str]]] = []
        for i in range(0, len(norm), 2):
            cells: list[list[tuple[str, str]]] = []
            for label, value, style in norm[i : i + 2]:
                cells.append(
                    fit_segments([(f"{label}: ", "cyan"), (value, style)], col_w)
                )
            segs: list[tuple[str, str]] = list(cells[0]) + [(" " * gap, "")]
            if len(cells) > 1:
                segs += cells[1]
            out.append(segs)
        return out

    def tab_segment_lines(
        self,
        tabs: list[tuple[str, str]],
        active_key: str,
        width: int | None = None,
    ) -> list[list[tuple[str, str]]]:
        width = width if width is not None else self.text_width
        sep = "  |  "
        lines: list[list[tuple[str, str]]] = []
        current: list[tuple[str, str]] = []
        current_w = 0

        def token_for(key: str, label: str) -> tuple[str, str]:
            if key == active_key:
                return (f"[ * {key}: {label} * ]", "bold_yellow")
            return (f"[{key}] {label}", "cyan")

        for key, label in tabs:
            token = token_for(key, label)
            token_w = disp_width(token[0])
            sep_w = disp_width(sep) if current else 0
            if current and current_w + sep_w + token_w > width:
                lines.append(current)
                current = []
                current_w = 0
            if current:
                current.append((sep, "cyan"))
                current_w += sep_w
            current.append(token)
            current_w += token_w
        if current:
            lines.append(current)
        return lines

    # ------------------------------------------------------------------ #
    # footer
    # ------------------------------------------------------------------ #

    def footer(self, options: list[str]) -> list[str]:
        lines: list[str] = [self.outer_sep("double")]
        lines.append(self.outer_text_line([("OPSI NAVIGASI", "bold_cyan")]))
        usable = self.width - 4
        gap = 2
        col_w = max(8, (usable - gap) // 2)
        opts = [clean_text(o) for o in options if o is not None]
        if len(opts) % 2 == 1:
            opts.append("")
        for i in range(0, len(opts), 2):
            pair = opts[i : i + 2]
            cells: list[list[tuple[str, str]]] = []
            for opt in pair:
                if not opt:
                    cells.append([(" " * col_w, "")])
                    continue
                if " " in opt and opt.startswith("["):
                    shortcut, rest = opt.split(" ", 1)
                    segs = [(shortcut, "bold_green"), (" " + rest, "")]
                else:
                    segs = [(opt, "")]
                cells.append(fit_segments(segs, col_w))
            combined: list[tuple[str, str]] = list(cells[0]) + [(" " * gap, "")]
            if len(cells) > 1:
                combined += cells[1]
            used = sum(disp_width(t) for t, _ in combined)
            if used < usable:
                combined.append((" " * (usable - used), ""))
            lines.append(self.outer_text_line(combined))
        lines.append(self.outer_bottom())
        return lines

    # ------------------------------------------------------------------ #
    # progress bar
    # ------------------------------------------------------------------ #

    def progress_bar_segments(
        self,
        pct: float,
        bar_width: int = 20,
        style: str | None = None,
    ) -> list[tuple[str, str]]:
        try:
            value = float(pct)
        except (TypeError, ValueError):
            value = 0.0
        value = max(0.0, min(100.0, value))
        filled = int(round(value / 100.0 * bar_width))
        bar = "█" * filled + "░" * max(0, bar_width - filled)
        text = f"[{bar}] {int(round(value)):3d}%"
        st = style or ("green" if value >= 100.0 else "cyan")
        return [(text, st)]

    def progress_bar(self, pct: float, bar_width: int = 20, style: str | None = None) -> str:
        return self.paint_segments(self.progress_bar_segments(pct, bar_width, style))

    # ------------------------------------------------------------------ #
    # perakitan layar
    # ------------------------------------------------------------------ #

    def page_size(self, reserved_lines: int, max_size: int = 8, min_size: int = 4) -> int:
        avail = self.height - reserved_lines
        return max(min_size, min(max_size, avail))

    @staticmethod
    def footer_rows(option_count: int) -> int:
        return (option_count + 1) // 2

    def assemble(
        self,
        title: str,
        right: str | tuple[str, str] = "",
        right_compact: str = "",
        crumb: list[tuple[str, str]] | None = None,
        blocks: list[list[str]] | None = None,
        footer_options: list[str] | None = None,
    ) -> str:
        if isinstance(right, (tuple, list)):
            right_full = right[0] if len(right) > 0 else ""
            right_alt = right[1] if len(right) > 1 else right_compact
        else:
            right_full = right
            right_alt = right_compact
        crumb = crumb if crumb is not None else [("", "")]
        lines: list[str] = [
            self.outer_top(),
            self.header_line(title, right_full, right_alt),
            self.outer_sep("thin"),
            self.outer_text_line(crumb),
            self.outer_sep("thin"),
        ]
        for block in blocks or []:
            for panel_line in block:
                lines.append(self.outer_panel_line(panel_line))
        lines.extend(self.footer(footer_options or []))
        return "\n".join(lines)
