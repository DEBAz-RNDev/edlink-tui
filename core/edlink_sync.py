#!/usr/bin/env python3
"""Sinkronisasi metadata EdLink + manajer unduhan file kuliah.

Tanggung jawab:
* Fetch kelas, sections (+ materials + medias), assessments, dan group files.
* Cache metadata ke `_SYSTEM_AGENT/edlink_map.json` (cache-first; Refresh eksplisit).
* State unduhan ke `_SYSTEM_AGENT/sync_state.json` (anti-duplikat via mediaId).
* Mapping path lokal: Semester_XX/<folder matkul>/02_Materi/P03_Topik/<file>.
* Unduh 2 langkah (POST /media/download/{id}/group -> GET downloadUrl) streaming
  ke `.part` lalu rename final, dengan jeda 1.5-3 detik antar request.

Modul ini tidak pernah mencetak token/kredensial.
"""
from __future__ import annotations

import html
import json
import os
import random
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

import requests

from config import (
    INBOX_DIR,
    load_config,
    sanitize_filename,
)
from core.edlink_client import (
    EdLinkAuthError,
    EdLinkClient,
    EdLinkDownloadError,
    EdLinkError,
    extract_server_message,
)

ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = ROOT / "_SYSTEM_AGENT"
MAP_FILE = AGENT_DIR / "edlink_map.json"
STATE_FILE = AGENT_DIR / "sync_state.json"

FETCH_DELAY_RANGE = (0.8, 1.2)
DOWNLOAD_DELAY_RANGE = (1.5, 3.0)


class SyncError(EdLinkError):
    """Kegagalan sinkronisasi metadata / operasi lokal."""


# --------------------------------------------------------------------------- #
# util teks & ukuran
# --------------------------------------------------------------------------- #


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("br", "p", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append(" ")


def strip_html(value: Any) -> str:
    """Bersihkan HTML jadi teks polos satu spasi rapi."""
    if value is None:
        return ""
    text = str(value)
    if not text.strip():
        return ""
    try:
        parser = _TextExtractor()
        parser.feed(text)
        parser.close()
        plain = "".join(parser.parts)
    except Exception:  # noqa: BLE001
        plain = re.sub(r"<[^>]+>", " ", text)
    plain = html.unescape(plain)
    plain = plain.replace("\xa0", " ")
    return re.sub(r"\s+", " ", plain).strip()


def parse_size(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        try:
            return max(0, int(value))
        except (TypeError, ValueError, OverflowError):
            return 0
    text = str(value).strip().lower()
    if not text:
        return 0
    if re.fullmatch(r"\d+", text):
        try:
            return int(text)
        except ValueError:
            return 0
    match = re.search(r"([\d.,]+)\s*(b|kb|mb|gb|tb)?", text)
    if not match:
        return 0
    try:
        num = float(match.group(1).replace(",", "."))
    except ValueError:
        return 0
    unit = match.group(2) or "b"
    mult = {"b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3, "tb": 1024**4}.get(unit, 1)
    return int(num * mult)


def human_size(num: Any) -> str:
    n = parse_size(num)
    if n <= 0:
        return "-"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(n)
    idx = 0
    while val >= 1024 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(val)} B"
    return f"{val:.1f} {units[idx]}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mask_person_name(name: Any) -> str:
    """Sensor nama untuk tampilan: 'Budi Santoso' -> 'B*** S***'."""
    text = strip_html(name)
    if not text:
        return "-"
    parts = [p for p in re.split(r"\s+", text) if p]
    masked = []
    for part in parts[:3]:
        masked.append(part[0].upper() + "***")
    return " ".join(masked)


def mask_email(email: Any) -> str:
    text = str(email or "").strip()
    if not text or "@" not in text:
        return "-"
    local, _, domain = text.partition("@")
    dom_parts = domain.split(".")
    dom_head = dom_parts[0]
    dom_rest = "." + ".".join(dom_parts[1:]) if len(dom_parts) > 1 else ""
    return (local[:1] or "*") + "***@" + (dom_head[:1] or "*") + "***" + dom_rest


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        text = str(value).strip()
        if re.fullmatch(r"-?\d+", text):
            return int(text)
    except Exception:  # noqa: BLE001
        pass
    return None


def _short_date(value: Any) -> str:
    """Ambil DD/MM dari string tanggal 'YYYY-MM-DD HH:MM:SS'."""
    text = str(value or "").strip()
    if not text:
        return "-"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return f"{m.group(3)}/{m.group(2)}"
    return text[:10]


# --------------------------------------------------------------------------- #
# normalisasi data API
# --------------------------------------------------------------------------- #


def normalize_media(raw: dict[str, Any], group_id: Any = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    mid = _to_int(raw.get("id"))
    if mid is None:
        return None
    name = strip_html(raw.get("name") or raw.get("fileName") or raw.get("title") or "")
    if not name:
        name = f"media_{mid}"
    extension = str(raw.get("extension") or "").strip().lstrip(".")
    if not extension:
        ext_from_name = os.path.splitext(name)[1].lstrip(".")
        extension = ext_from_name[:12]
    size_int = parse_size(raw.get("size"))
    return {
        "id": mid,
        "name": name,
        "mime": str(raw.get("mime") or "").strip(),
        "extension": extension,
        "size": size_int,
        "storage_type": str(raw.get("storageType") or raw.get("storage_type") or "").strip(),
        "type": str(raw.get("type") or "").strip(),
        "group_id": _to_int(group_id) if group_id is not None else _to_int(raw.get("groupId")),
    }


def normalize_material(raw: dict[str, Any], group_id: Any, section_id: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    mid = _to_int(raw.get("id"))
    if mid is None:
        return None
    medias: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for m in raw.get("medias") or []:
        nm = normalize_media(m, group_id)
        if nm and nm["id"] not in seen_ids:
            seen_ids.add(nm["id"])
            medias.append(nm)
    return {
        "id": mid,
        "group_id": _to_int(group_id),
        "section_id": _to_int(section_id),
        "title": strip_html(raw.get("title") or f"Materi {mid}"),
        "description": strip_html(raw.get("description") or ""),
        "type": str(raw.get("type") or "").strip(),
        "has_document": bool(raw.get("hasDocument")),
        "has_video": bool(raw.get("hasVideo")),
        "medias": medias,
    }


def normalize_section(raw: dict[str, Any], index: int, group_id: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    sid = _to_int(raw.get("id"))
    if sid is None:
        return None
    meet = _to_int(raw.get("meet"))
    if not meet or meet < 1:
        meet = index + 1
    topic = strip_html(raw.get("topic") or raw.get("topicRaw") or "")
    if not topic:
        topic = f"Pertemuan {meet}"
    description = strip_html(raw.get("outcomes") or raw.get("plans") or raw.get("outcomesRaw") or "")
    teachers: list[str] = []
    for t in raw.get("teachers") or []:
        if isinstance(t, dict):
            tname = strip_html(t.get("name") or "")
            if tname and tname not in teachers:
                teachers.append(tname)
    materials: list[dict[str, Any]] = []
    seen_materials: set[int] = set()
    for m in raw.get("materials") or []:
        nm = normalize_material(m, group_id, sid)
        if nm and nm["id"] not in seen_materials:
            seen_materials.add(nm["id"])
            materials.append(nm)
    return {
        "id": sid,
        "group_id": _to_int(group_id),
        "meet": meet,
        "topic": topic,
        "description": description,
        "started_at": str(raw.get("startedAt") or "").strip(),
        "ended_at": str(raw.get("endedAt") or "").strip(),
        "room": str(raw.get("room") or "").strip(),
        "teachers": teachers,
        "materials": materials,
        "material_count": len(materials),
        "media_count": sum(len(m["medias"]) for m in materials),
    }


ASSESSMENT_TYPE_LABELS = {
    "Q": "Tugas",
    "2": "Ujian",
    "Z": "Aktivitas",
}


def _collect_assessment_attachments(raw: dict[str, Any], group_id: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add_from_list(items: Any, depth: int) -> None:
        if not isinstance(items, list) or depth > 3:
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            # Item mirip media? (punya id + name / mime / extension)
            if "id" in item and ("name" in item or "mime" in item or "extension" in item):
                nm = normalize_media(item, group_id)
                if nm and nm["id"] not in seen:
                    seen.add(nm["id"])
                    found.append(nm)
            else:
                for key in ("medias", "files", "attachments"):
                    if isinstance(item.get(key), list):
                        add_from_list(item[key], depth + 1)

    add_from_list(raw.get("medias"), 0)
    for key in ("teacherQuestion", "exam", "quiz"):
        sub = raw.get(key)
        if isinstance(sub, dict):
            for list_key in ("medias", "files", "attachments"):
                add_from_list(sub.get(list_key), 0)
    return found


def normalize_attachments_list(items: Any, group_id: Any) -> list[dict[str, Any]]:
    """Normalisasi daftar lampiran (dipakai detail assessment: key `attachments`)."""
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    if not isinstance(items, list):
        return out
    for raw in items:
        if not isinstance(raw, dict):
            continue
        media = normalize_media(raw, group_id)
        if not media:
            continue
        # Attachment assessment dapat memakai field `link`/`file.link`; simpan
        # penanda ringan agar tidak error saat dibaca (unduh tetap lewat mediaId).
        if media["id"] in seen:
            continue
        seen.add(media["id"])
        out.append(media)
    return out


def normalize_assessment(raw: dict[str, Any], group_id: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    aid = _to_int(raw.get("id"))
    if aid is None:
        return None
    atype = str(raw.get("type") or "").strip()
    tq = raw.get("teacherQuestion") if isinstance(raw.get("teacherQuestion"), dict) else {}
    ex = raw.get("exam") if isinstance(raw.get("exam"), dict) else {}
    assignment = raw.get("assignment") if isinstance(raw.get("assignment"), dict) else {}
    deadline = ""
    start_at = ""
    if tq:
        deadline = str(tq.get("dueDate") or "").strip()
    if ex:
        start_at = str(ex.get("startedAt") or "").strip()
        if not deadline:
            deadline = str(ex.get("endedAt") or "").strip()
    if not deadline:
        deadline = str(raw.get("due_date") or assignment.get("due_date") or "").strip()
    attachments = _collect_assessment_attachments(raw, group_id)
    direct_attachments = normalize_attachments_list(raw.get("attachments"), group_id)
    if direct_attachments:
        attachments = direct_attachments
    return {
        "id": aid,
        "group_id": _to_int(group_id),
        "type": atype,
        "type_label": ASSESSMENT_TYPE_LABELS.get(atype, f"Tipe {atype}" if atype else "Tugas"),
        "title": strip_html(raw.get("title") or f"Assessment {aid}"),
        "description": strip_html(raw.get("description") or ""),
        "status": str(raw.get("status") or "").strip(),
        "created_at": str(raw.get("createdAt") or raw.get("created_at") or "").strip(),
        "deadline": deadline,
        "deadline_short": _short_date(deadline) if deadline else "-",
        "start_at": start_at,
        "attachments": attachments,
        "media_count": len(attachments),
        "detail_fetched": bool(direct_attachments) or bool(raw.get("_detail_fetched")),
    }


def apply_assessment_detail(ass: dict[str, Any], detail: dict[str, Any], group_id: Any) -> dict[str, Any]:
    """Gabungkan detail GET /assessments/{id} (memuat `attachments`) ke assessment."""
    if not isinstance(detail, dict):
        return ass
    out = dict(ass)
    atype = str(detail.get("type") or out.get("type") or "").strip()
    if atype:
        out["type"] = atype
        out["type_label"] = ASSESSMENT_TYPE_LABELS.get(atype, f"Tipe {atype}" if atype else "Tugas")
    if detail.get("title"):
        out["title"] = strip_html(detail.get("title"))
    if detail.get("description") is not None and str(detail.get("description")).strip():
        out["description"] = strip_html(detail.get("description"))
    deadline = str(detail.get("due_date") or "").strip()
    assignment = detail.get("assignment") if isinstance(detail.get("assignment"), dict) else {}
    if not deadline and assignment:
        deadline = str(assignment.get("due_date") or "").strip()
    if deadline:
        out["deadline"] = deadline
        out["deadline_short"] = _short_date(deadline)
    if "attachments" in detail:
        out["attachments"] = normalize_attachments_list(detail.get("attachments"), group_id)
    out["media_count"] = len(out.get("attachments") or [])
    out["detail_fetched"] = True
    return out


def normalize_class(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    gid = _to_int(raw.get("id"))
    if gid is None:
        return None
    univ = raw.get("university") if isinstance(raw.get("university"), dict) else {}
    dept = raw.get("department") if isinstance(raw.get("department"), dict) else {}
    return {
        "id": gid,
        "name": strip_html(raw.get("name") or f"Kelas {gid}"),
        "className": strip_html(raw.get("className") or ""),
        "shortName": strip_html(raw.get("shortName") or ""),
        "periode": str(raw.get("periode") or "").strip(),
        "type": str(raw.get("type") or "").strip(),
        "sectionsCount": _to_int(raw.get("sectionsCount")) or 0,
        "memberRole": str(raw.get("memberRole") or "").strip(),
        "department_name": strip_html(dept.get("name") or ""),
        "university_name": strip_html(univ.get("name") or ""),
        "university_code": str(univ.get("code") or "").strip(),
    }


def normalize_profile(raw: dict[str, Any]) -> dict[str, Any]:
    data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else (raw if isinstance(raw, dict) else {})
    return {
        "name_masked": mask_person_name(data.get("name") or ""),
        "email_masked": mask_email(data.get("email") or ""),
        "status": str(data.get("status") or "").strip(),
        "role": str(data.get("role") or "").strip(),
        "lang": str(data.get("lang") or "").strip(),
        "fetched_at": _now_iso(),
    }


def course_folder_name(cls: dict[str, Any]) -> str:
    short = str(cls.get("shortName") or "").strip()
    name = str(cls.get("name") or "").strip()
    gid = cls.get("id")
    if short:
        raw = f"{short}_{name}_{gid}"
    else:
        raw = f"{name}_{gid}"
    return sanitize_filename(raw, max_length=70, fallback=f"MATKUL_{gid}")


def decorate_class(raw_class: dict[str, Any], semester: int, folder: str) -> dict[str, Any]:
    cls = dict(raw_class)
    cls["semester"] = max(1, min(8, int(semester or 1)))
    cls["folder"] = folder
    return cls


# --------------------------------------------------------------------------- #
# sinkronisasi
# --------------------------------------------------------------------------- #


class EdLinkSync:
    """Engine fetch metadata + cache + unduhan file EdLink."""

    def __init__(
        self,
        client: EdLinkClient | None = None,
        base_dir: Path | str | None = None,
        map_file: Path | str | None = None,
        state_file: Path | str | None = None,
        fetch_delay: tuple[float, float] = FETCH_DELAY_RANGE,
        download_delay: tuple[float, float] = DOWNLOAD_DELAY_RANGE,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir else load_config().base_dir
        self.map_file = Path(map_file) if map_file else MAP_FILE
        self.state_file = Path(state_file) if state_file else STATE_FILE
        self.fetch_delay = fetch_delay
        self.download_delay = download_delay
        self._client_obj = client
        self._last_fetch_monotonic: float | None = None
        self.last_error: str | None = None
        self.map: dict[str, Any] = self._load_json(self.map_file, self._default_map())
        self.state: dict[str, Any] = self._load_json(self.state_file, self._default_state())
        self._normalize_loaded_map()

    # ------------------------------------------------------------------ #
    # persistensi
    # ------------------------------------------------------------------ #

    @staticmethod
    def _default_map() -> dict[str, Any]:
        return {
            "version": 1,
            "updated_at": None,
            "profile": None,
            "classes": [],
            "semester_map": {},
            "folders": {},
            "class_data": {},
        }

    @staticmethod
    def _default_state() -> dict[str, Any]:
        return {"version": 1, "updated_at": None, "files": {}}

    @staticmethod
    def _load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.exists():
            return default
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                merged = dict(default)
                merged.update(loaded)
                return merged
        except Exception:  # noqa: BLE001
            pass
        return default

    def _normalize_loaded_map(self) -> None:
        for key, default in (
            ("profile", None),
            ("classes", []),
            ("semester_map", {}),
            ("folders", {}),
            ("class_data", {}),
        ):
            if key not in self.map or (default is not None and not isinstance(self.map.get(key), type(default))):
                self.map[key] = default
        if not isinstance(self.state.get("files"), dict):
            self.state["files"] = {}

    @staticmethod
    def _atomic_write_json(path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        text = json.dumps(payload, indent=1, ensure_ascii=False)
        tmp.write_text(text, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def save_map(self) -> None:
        self.map["updated_at"] = _now_iso()
        self._atomic_write_json(self.map_file, self.map)

    def save_state(self) -> None:
        self.state["updated_at"] = _now_iso()
        self._atomic_write_json(self.state_file, self.state)

    # ------------------------------------------------------------------ #
    # client & HTTP metadata
    # ------------------------------------------------------------------ #

    @property
    def client(self) -> EdLinkClient:
        if self._client_obj is None:
            self._client_obj = EdLinkClient()
        return self._client_obj

    @property
    def is_online_hint(self) -> bool:
        try:
            return bool(self.client.has_token)
        except Exception:  # noqa: BLE001
            return False

    def _pace_fetch(self) -> None:
        if self._last_fetch_monotonic is not None and self.fetch_delay and self.fetch_delay[1] > 0:
            lo, hi = self.fetch_delay
            target = random.uniform(max(0.0, lo), max(0.0, hi))
            elapsed = time.monotonic() - self._last_fetch_monotonic
            if elapsed < target:
                time.sleep(target - elapsed)
        self._last_fetch_monotonic = time.monotonic()

    def _redact(self, text: str) -> str:
        token = None
        if self._client_obj is not None:
            token = getattr(self._client_obj, "_token", None)
        if token:
            text = text.replace(str(token), "<REDACTED>")
        return re.sub(r"Bearer\s+[A-Za-z0-9._\-+/=]+", "Bearer <REDACTED>", text)[:400]

    def _parse_json(self, resp: requests.Response, path: str) -> dict[str, Any]:
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            body = None
        if resp.status_code == 401:
            raise EdLinkAuthError(f"HTTP 401 saat mengakses {path}; login tidak diulang.")
        if resp.status_code == 429:
            msg = extract_server_message(resp.status_code, body, resp.text, ())
            raise SyncError(f"HTTP 429 saat mengakses {path}: {msg}")
        if resp.status_code != 200:
            msg = extract_server_message(resp.status_code, body, resp.text, ())
            raise SyncError(f"HTTP {resp.status_code} saat mengakses {path}: {self._redact(msg)}")
        if not isinstance(body, dict):
            raise SyncError(f"Respons {path} bukan JSON object.")
        app = body.get("applicationSystem")
        if isinstance(app, dict):
            code = app.get("code")
            if code not in (None, 0):
                msg = app.get("message") or f"applicationSystem.code={code}"
                raise SyncError(f"Gagal {path}: {self._redact(str(msg))}")
        return body

    def _post_json(
        self,
        path: str,
        data: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._pace_fetch()
        try:
            resp = self.client.post(
                path,
                data=data if data is not None else {},
                headers=headers,
                params=params,
            )
        except EdLinkError:
            raise
        except requests.RequestException as exc:
            raise SyncError(f"Koneksi error saat mengakses {path}: {type(exc).__name__}") from None
        return self._parse_json(resp, path)

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._pace_fetch()
        try:
            resp = self.client.get(path, params=params)
        except EdLinkError:
            raise
        except requests.RequestException as exc:
            raise SyncError(f"Koneksi error saat mengakses {path}: {type(exc).__name__}") from None
        return self._parse_json(resp, path)

    @staticmethod
    def _data_provider(page: int = 1, limit: int = 200) -> str:
        return json.dumps(
            {
                "criterion": [],
                "page": {"count": 0, "current": page, "limit": limit, "next": 0, "previous": 0, "total": 0},
                "sort": [],
            },
            separators=(",", ":"),
        )

    @staticmethod
    def _page_next(body: dict[str, Any], current: int) -> int | None:
        data = body.get("data")
        dp = None
        if isinstance(data, dict):
            dp = data.get("dataProvider")
        elif isinstance(body.get("dataProvider"), dict):
            dp = body.get("dataProvider")
        if not isinstance(dp, dict):
            return None
        page = dp.get("page") if isinstance(dp.get("page"), dict) else {}
        nxt = _to_int(page.get("next"))
        if nxt is not None and nxt > current and nxt > 0:
            return nxt
        return None

    # ------------------------------------------------------------------ #
    # fetch: profile, kelas, semester, folder
    # ------------------------------------------------------------------ #

    def fetch_profile(self, refresh: bool = True) -> dict[str, Any] | None:
        if not refresh and isinstance(self.map.get("profile"), dict):
            return self.map["profile"]
        body = self._post_json("/user/profile", data={})
        profile = normalize_profile(body)
        self.map["profile"] = profile
        self.save_map()
        return profile

    def _extract_class_list(self, body: dict[str, Any]) -> list[Any]:
        data = body.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            return data["data"]
        return []

    def _assign_semesters(self, classes: list[dict[str, Any]]) -> None:
        smap = self.map.setdefault("semester_map", {})
        if not isinstance(smap, dict):
            smap = {}
            self.map["semester_map"] = smap
        periods = sorted({str(c.get("periode") or "") for c in classes})
        existing_nums = [int(v) for v in smap.values() if isinstance(v, (int, float)) or str(v).isdigit()]
        next_sem = max([int(v) for v in existing_nums] or [0]) + 1
        for period in periods:
            if period not in smap:
                smap[period] = min(8, next_sem)
                next_sem += 1
        folders = self.map.setdefault("folders", {})
        if not isinstance(folders, dict):
            folders = {}
            self.map["folders"] = folders
        for cls in classes:
            period = str(cls.get("periode") or "")
            try:
                sem = int(smap.get(period, 1))
            except (TypeError, ValueError):
                sem = 1
            cls["semester"] = max(1, min(8, sem))
            gid = str(cls.get("id"))
            if not folders.get(gid):
                folders[gid] = course_folder_name(cls)
            cls["folder"] = sanitize_filename(folders[gid], max_length=70, fallback=f"MATKUL_{gid}")
            folders[gid] = cls["folder"]

    def fetch_classes(self, refresh: bool = True) -> list[dict[str, Any]]:
        if not refresh and self.map.get("classes"):
            return list(self.map["classes"])
        raw_items: list[Any] = []
        page = 1
        for _ in range(20):
            body = self._post_json(
                "/group/academic-lists",
                data={"dataProvider": self._data_provider(page=page, limit=100)},
            )
            raw_items.extend(self._extract_class_list(body))
            nxt = self._page_next(body, page)
            if not nxt:
                break
            page = nxt
        classes: list[dict[str, Any]] = []
        seen: set[int] = set()
        for raw in raw_items:
            cls = normalize_class(raw)
            if cls and cls["id"] not in seen:
                seen.add(cls["id"])
                classes.append(cls)
        self._assign_semesters(classes)
        # Gabungkan universitas supaya fallback bila profile tidak memuat university.
        self.map["classes"] = classes
        self.save_map()
        return classes

    @property
    def classes(self) -> list[dict[str, Any]]:
        return list(self.map.get("classes") or [])

    @property
    def profile(self) -> dict[str, Any] | None:
        prof = self.map.get("profile")
        return prof if isinstance(prof, dict) else None

    def university_name(self) -> str:
        for cls in self.classes:
            univ = cls.get("university_name")
            if univ:
                return str(univ)
        return ""

    def semester_number(self, cls_or_periode: Any) -> int:
        if isinstance(cls_or_periode, dict):
            return max(1, min(8, int(cls_or_periode.get("semester") or 1)))
        smap = self.map.get("semester_map") or {}
        try:
            return max(1, min(8, int(smap.get(str(cls_or_periode), 1))))
        except (TypeError, ValueError):
            return 1

    @staticmethod
    def semester_dir(semester: int) -> str:
        return f"Semester_{max(1, min(8, int(semester or 1))):02d}"

    def course_rel_dir(self, cls: dict[str, Any]) -> str:
        folder = cls.get("folder") or course_folder_name(cls)
        return f"{self.semester_dir(int(cls.get('semester') or 1))}/{folder}"

    def course_abs_dir(self, cls: dict[str, Any]) -> Path:
        return self.base_dir.joinpath(*self.course_rel_dir(cls).split("/"))

    def absolute_path(self, relative_path: str) -> Path:
        return self.base_dir.joinpath(*str(relative_path).replace("\\", "/").split("/"))

    def list_course_plans(self) -> list[dict[str, Any]]:
        classes = self.classes
        if classes and any(not c.get("semester") or not c.get("folder") for c in classes):
            self._assign_semesters(classes)
            self.map["classes"] = classes
            self.save_map()
        return [
            {
                "id": c.get("id"),
                "name": c.get("name"),
                "semester": self.semester_number(c),
                "folder": c.get("folder") or course_folder_name(c),
            }
            for c in classes
        ]

    # ------------------------------------------------------------------ #
    # fetch: data kelas (sections+materials, assessments, files)
    # ------------------------------------------------------------------ #

    def hydrate_assessment_details(
        self,
        group_id: int | str,
        assessments: list[dict[str, Any]],
        refresh: bool = False,
    ) -> bool:
        """Lengkapi assessment dengan GET /assessments/{id}.

        Endpoint daftar `/assessments/all-by-group-id` TIDAK memuat lampiran;
        field `attachments` hanya ada di detail `/assessments/{id}`.
        """
        changed = False
        for idx, ass in enumerate(assessments):
            if not isinstance(ass, dict):
                continue
            if not refresh and ass.get("detail_fetched"):
                continue
            aid = ass.get("id")
            if aid is None:
                continue
            try:
                body = self._get_json(f"/assessments/{aid}")
            except EdLinkAuthError:
                raise
            except Exception:  # noqa: BLE001
                # Satu detail gagal tidak boleh menggagalkan seluruh kelas.
                continue
            detail = body.get("data") if isinstance(body.get("data"), dict) else {}
            if not detail:
                continue
            assessments[idx] = apply_assessment_detail(ass, detail, group_id)
            changed = True
        return changed

    def fetch_class_data(self, group_id: int | str, refresh: bool = False) -> dict[str, Any]:
        gid = str(group_id)
        cache = self.map.setdefault("class_data", {})
        if not refresh and isinstance(cache.get(gid), dict):
            entry = cache[gid]
            cached_assessments = entry.get("assessments")
            if isinstance(cached_assessments, list) and any(
                isinstance(a, dict) and not a.get("detail_fetched") for a in cached_assessments
            ):
                if self.hydrate_assessment_details(gid, cached_assessments, refresh=False):
                    entry["fetched_at"] = _now_iso()
                    self.save_map()
            return entry

        # 1) sections + materials + medias (embedded di respons sections/all)
        body_sections = self._post_json(f"/sections/all/{gid}", data={})
        raw_sections = body_sections.get("data") if isinstance(body_sections.get("data"), list) else []
        sections: list[dict[str, Any]] = []
        for idx, raw in enumerate(raw_sections):
            sec = normalize_section(raw, idx, gid)
            if sec:
                sections.append(sec)
        sections.sort(key=lambda s: (int(s.get("meet") or 0), int(s.get("id") or 0)))

        # 2) assessments (GET + query groupId; pagination mengikuti page.next)
        assessments: list[dict[str, Any]] = []
        page = 1
        seen_assess: set[int] = set()
        for _ in range(20):
            body_ass = self._get_json(
                "/assessments/all-by-group-id",
                params={"groupId": gid, "page": page},
            )
            data_ass = body_ass.get("data") if isinstance(body_ass.get("data"), dict) else {}
            raw_ass = data_ass.get("data") if isinstance(data_ass.get("data"), list) else []
            for raw in raw_ass:
                ass = normalize_assessment(raw, gid)
                if ass and ass["id"] not in seen_assess:
                    seen_assess.add(ass["id"])
                    assessments.append(ass)
            nxt = self._page_next(body_ass, page)
            if not nxt:
                break
            page = nxt

        # 3) group files (POST dataProvider limit 200 + pagination)
        files: list[dict[str, Any]] = []
        seen_files: set[int] = set()
        page = 1
        for _ in range(20):
            body_files = self._post_json(
                f"/group/files/{gid}",
                data={"dataProvider": self._data_provider(page=page, limit=200)},
            )
            data_files = body_files.get("data") if isinstance(body_files.get("data"), dict) else {}
            raw_files = data_files.get("data") if isinstance(data_files.get("data"), list) else []
            for raw in raw_files:
                media = normalize_media(raw, gid)
                if media and media["id"] not in seen_files:
                    seen_files.add(media["id"])
                    files.append(media)
            nxt = self._page_next(body_files, page)
            if not nxt:
                break
            page = nxt

        # 2b) detail tiap assessment untuk mengambil lampiran (`attachments`).
        self.hydrate_assessment_details(gid, assessments, refresh=True)

        entry = {
            "fetched_at": _now_iso(),
            "sections": sections,
            "assessments": assessments,
            "files": files,
        }
        cache[gid] = entry
        self.save_map()
        return entry

    def cached_class_data(self, group_id: int | str) -> dict[str, Any] | None:
        data = (self.map.get("class_data") or {}).get(str(group_id))
        return data if isinstance(data, dict) else None

    def fetch_all_metadata(
        self,
        refresh: bool = True,
        progress_cb: Callable[[str, int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Tarik profil + daftar kelas + sections/assessments/files semua kelas."""
        if progress_cb:
            progress_cb("profile", 0, 1, "Profil pengguna")
        self.fetch_profile(refresh=refresh)
        if progress_cb:
            progress_cb("classes", 0, 1, "Daftar kelas")
        classes = self.fetch_classes(refresh=refresh)
        total = len(classes)
        media_total = 0
        for idx, cls in enumerate(classes, start=1):
            if progress_cb:
                progress_cb("class", idx - 1, total, f"{cls.get('name')} [{cls.get('shortName') or cls.get('id')}]")
            data = self.fetch_class_data(cls["id"], refresh=refresh)
            media_total += self._count_class_media(data)
            if progress_cb:
                progress_cb("class", idx, total, f"{cls.get('name')} [{cls.get('shortName') or cls.get('id')}]")
        summary = {
            "classes": total,
            "sections": sum(len((d.get("sections") or [])) for d in (self.map.get("class_data") or {}).values()),
            "media": media_total,
        }
        self.save_map()
        return summary

    @staticmethod
    def _count_class_media(data: dict[str, Any]) -> int:
        ids: set[int] = set()
        for sec in data.get("sections") or []:
            for mat in sec.get("materials") or []:
                for med in mat.get("medias") or []:
                    if med.get("id") is not None:
                        ids.add(int(med["id"]))
        for ass in data.get("assessments") or []:
            for med in ass.get("attachments") or []:
                if med.get("id") is not None:
                    ids.add(int(med["id"]))
        for med in data.get("files") or []:
            if med.get("id") is not None:
                ids.add(int(med["id"]))
        return len(ids)

    # ------------------------------------------------------------------ #
    # state lokal & progress
    # ------------------------------------------------------------------ #

    def state_entry(self, media_id: Any) -> dict[str, Any] | None:
        entry = (self.state.get("files") or {}).get(str(media_id))
        return entry if isinstance(entry, dict) else None

    def is_downloaded(self, media_id: Any) -> bool:
        entry = self.state_entry(media_id)
        if not entry:
            return False
        rel = entry.get("path")
        if not isinstance(rel, str) or not rel:
            return False
        try:
            return self.absolute_path(rel).is_file()
        except OSError:
            return False

    def _class_media_ids(self, data: dict[str, Any]) -> list[int]:
        ids: list[int] = []
        seen: set[int] = set()

        def add(media: dict[str, Any]) -> None:
            mid = _to_int(media.get("id"))
            if mid is not None and mid not in seen:
                seen.add(mid)
                ids.append(mid)

        for sec in data.get("sections") or []:
            for mat in sec.get("materials") or []:
                for med in mat.get("medias") or []:
                    add(med)
        for ass in data.get("assessments") or []:
            for med in ass.get("attachments") or []:
                add(med)
        for med in data.get("files") or []:
            add(med)
        return ids

    def class_progress(self, cls_or_gid: Any, fresh_check: bool = True) -> dict[str, Any]:
        gid = str(cls_or_gid.get("id") if isinstance(cls_or_gid, dict) else cls_or_gid)
        data = self.cached_class_data(gid)
        if not data:
            return {"checked": False, "total": 0, "done": 0, "ids": []}
        ids = self._class_media_ids(data)
        done = sum(1 for mid in ids if (self.is_downloaded(mid) if fresh_check else self.state_entry(mid) is not None))
        return {"checked": True, "total": len(ids), "done": done, "ids": ids}

    def section_progress(self, section: dict[str, Any]) -> tuple[int, int]:
        ids = [med["id"] for mat in section.get("materials") or [] for med in mat.get("medias") or []]
        return len(ids), sum(1 for mid in ids if self.is_downloaded(mid))

    def assessment_progress(self, assessment: dict[str, Any]) -> tuple[int, int]:
        ids = [med["id"] for med in assessment.get("attachments") or []]
        return len(ids), sum(1 for mid in ids if self.is_downloaded(mid))

    # ------------------------------------------------------------------ #
    # path & jobs unduhan
    # ------------------------------------------------------------------ #

    def material_rel_dir(self, cls: dict[str, Any], section: dict[str, Any]) -> str:
        meet = int(section.get("meet") or 1)
        topic = sanitize_filename(section.get("topic") or f"Pertemuan_{meet}", max_length=60, fallback=f"Pertemuan_{meet}")
        folder = sanitize_filename(f"P{meet:02d}_{topic}", max_length=70, fallback=f"P{meet:02d}")
        return f"{self.course_rel_dir(cls)}/02_Materi/{folder}"

    def assessment_rel_dir(self, cls: dict[str, Any], assessment: dict[str, Any]) -> str:
        label = assessment.get("type_label") or "Tugas"
        title = sanitize_filename(assessment.get("title") or f"Tugas_{assessment.get('id')}", max_length=55, fallback=f"Tugas_{assessment.get('id')}")
        folder = sanitize_filename(f"T_{label}_{title}", max_length=70, fallback=f"T_{assessment.get('id')}")
        return f"{self.course_rel_dir(cls)}/03_Tugas/{folder}"

    def class_files_rel_dir(self, cls: dict[str, Any]) -> str:
        return f"{self.course_rel_dir(cls)}/06_Lainnya"

    @staticmethod
    def _media_filename(media: dict[str, Any]) -> str:
        raw_name = str(media.get("name") or f"media_{media.get('id')}")
        filename = sanitize_filename(raw_name, max_length=120, fallback=f"media_{media.get('id')}")
        ext = str(media.get("extension") or "").lstrip(".")
        if ext and "." not in filename:
            filename = sanitize_filename(f"{filename}.{ext}", max_length=120, fallback=f"media_{media.get('id')}")
        return filename

    def _resolve_relative_path(self, relative_dir: str, filename: str, media_id: int) -> tuple[str, str]:
        rel = f"{relative_dir}/{filename}"
        entry = self.state_entry(media_id)
        if entry and entry.get("path") == rel:
            return rel, filename
        taken_by_other = any(
            str(mid) != str(media_id) and isinstance(e, dict) and e.get("path") == rel
            for mid, e in (self.state.get("files") or {}).items()
        )
        on_disk_untracked = not entry and self.absolute_path(rel).exists()
        if taken_by_other or on_disk_untracked:
            stem, ext = os.path.splitext(filename)
            suffix = f"_{media_id}"
            keep = max(1, 120 - len(suffix) - len(ext))
            new_name = stem[:keep].rstrip(" ._") + suffix + ext
            rel = f"{relative_dir}/{new_name}"
            filename = new_name
        return rel, filename

    def _make_job(
        self,
        cls: dict[str, Any],
        group_id: Any,
        media: dict[str, Any],
        kind: str,
        relative_dir: str,
        source_title: str,
        section_id: int | None = None,
        material_id: int | None = None,
        assessment_id: int | None = None,
    ) -> dict[str, Any] | None:
        mid = _to_int(media.get("id"))
        if mid is None:
            return None
        filename = self._media_filename(media)
        rel_path, final_name = self._resolve_relative_path(relative_dir, filename, mid)
        return {
            "media": media,
            "media_id": mid,
            "group_id": str(group_id),
            "class_id": cls.get("id"),
            "class_name": cls.get("name") or "",
            "kind": kind,
            "source_title": source_title,
            "section_id": section_id,
            "material_id": material_id,
            "assessment_id": assessment_id,
            "dest_dir": relative_dir,
            "filename": final_name,
            "relative_path": rel_path,
            "size": media.get("size") or 0,
            "mime": media.get("mime") or "",
        }

    def jobs_for_section(self, cls: dict[str, Any], section: dict[str, Any]) -> list[dict[str, Any]]:
        rel_dir = self.material_rel_dir(cls, section)
        jobs: list[dict[str, Any]] = []
        for mat in section.get("materials") or []:
            for med in mat.get("medias") or []:
                job = self._make_job(
                    cls,
                    cls.get("id"),
                    med,
                    kind="material",
                    relative_dir=rel_dir,
                    source_title=mat.get("title") or "",
                    section_id=_to_int(section.get("id")),
                    material_id=_to_int(mat.get("id")),
                )
                if job:
                    jobs.append(job)
        return jobs

    def jobs_for_assessment(self, cls: dict[str, Any], assessment: dict[str, Any]) -> list[dict[str, Any]]:
        if not assessment.get("attachments"):
            return []
        rel_dir = self.assessment_rel_dir(cls, assessment)
        jobs: list[dict[str, Any]] = []
        for med in assessment.get("attachments") or []:
            job = self._make_job(
                cls,
                cls.get("id"),
                med,
                kind="assessment",
                relative_dir=rel_dir,
                source_title=assessment.get("title") or "",
                assessment_id=_to_int(assessment.get("id")),
            )
            if job:
                jobs.append(job)
        return jobs

    def jobs_for_class_files(self, cls: dict[str, Any], data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        data = data if data is not None else (self.cached_class_data(cls.get("id")) or {})
        rel_dir = self.class_files_rel_dir(cls)
        jobs: list[dict[str, Any]] = []
        for med in data.get("files") or []:
            job = self._make_job(
                cls,
                cls.get("id"),
                med,
                kind="class_file",
                relative_dir=rel_dir,
                source_title="File Kelas",
            )
            if job:
                jobs.append(job)
        return jobs

    def jobs_for_class(self, cls: dict[str, Any], refresh: bool = False) -> list[dict[str, Any]]:
        data = self.fetch_class_data(cls.get("id"), refresh=refresh)
        jobs: dict[int, dict[str, Any]] = {}
        for sec in data.get("sections") or []:
            for job in self.jobs_for_section(cls, sec):
                jobs.setdefault(job["media_id"], job)
        for ass in data.get("assessments") or []:
            for job in self.jobs_for_assessment(cls, ass):
                jobs.setdefault(job["media_id"], job)
        for job in self.jobs_for_class_files(cls, data):
            jobs.setdefault(job["media_id"], job)
        return list(jobs.values())

    def build_jobs_for_classes(
        self,
        classes: list[dict[str, Any]],
        progress_cb: Callable[[int, int, str], None] | None = None,
    ) -> list[dict[str, Any]]:
        all_jobs: dict[int, dict[str, Any]] = {}
        total = len(classes)
        for idx, cls in enumerate(classes, start=1):
            if progress_cb:
                progress_cb(idx - 1, total, cls.get("name") or str(cls.get("id")))
            data = self.cached_class_data(cls.get("id"))
            if data is None:
                data = self.fetch_class_data(cls.get("id"), refresh=False)
            for sec in data.get("sections") or []:
                for job in self.jobs_for_section(cls, sec):
                    all_jobs.setdefault(job["media_id"], job)
            for ass in data.get("assessments") or []:
                for job in self.jobs_for_assessment(cls, ass):
                    all_jobs.setdefault(job["media_id"], job)
            for job in self.jobs_for_class_files(cls, data):
                all_jobs.setdefault(job["media_id"], job)
            if progress_cb:
                progress_cb(idx, total, cls.get("name") or str(cls.get("id")))
        return list(all_jobs.values())

    # ------------------------------------------------------------------ #
    # unduhan
    # ------------------------------------------------------------------ #

    def _download_pause(self) -> float:
        lo, hi = self.download_delay
        return random.uniform(max(0.0, lo), max(0.0, hi))

    @staticmethod
    def _emit(progress_cb: Callable[[dict[str, Any]], None] | None, event: dict[str, Any]) -> None:
        if not progress_cb:
            return
        try:
            progress_cb(event)
        except Exception:  # noqa: BLE001
            pass

    def download_jobs(
        self,
        jobs: list[dict[str, Any]],
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
        skip_existing: bool = True,
    ) -> dict[str, Any]:
        """Unduh daftar job berurutan dengan jeda antar request dan anti-duplikat."""
        results: dict[str, Any] = {"ok": [], "skipped": [], "failed": [], "total": len(jobs)}
        pending: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for job in jobs:
            mid = int(job["media_id"])
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            if skip_existing and self.is_downloaded(mid):
                results["skipped"].append(job)
                self._emit(progress_cb, {"phase": "skipped", "job": job, "results": results})
            else:
                pending.append(job)

        results["pending_total"] = len(pending)
        for idx, job in enumerate(pending):
            mid = int(job["media_id"])
            if idx > 0:
                wait = self._download_pause()
                self._emit(
                    progress_cb,
                    {"phase": "waiting", "seconds": wait, "job": job, "index": idx, "total": len(pending)},
                )
                if wait > 0:
                    time.sleep(wait)

            self._emit(
                progress_cb,
                {"phase": "job_start", "job": job, "index": idx + 1, "total": len(pending)},
            )
            dest = self.absolute_path(job["relative_path"])
            last_emit = [0.0]

            def on_bytes(written: int, total: int) -> None:
                now = time.monotonic()
                if now - last_emit[0] >= 0.12 or (total and written >= total):
                    last_emit[0] = now
                    pct = (written / total * 100.0) if total else 0.0
                    self._emit(
                        progress_cb,
                        {
                            "phase": "downloading",
                            "job": job,
                            "index": idx + 1,
                            "total": len(pending),
                            "bytes": written,
                            "total_bytes": total,
                            "pct": pct,
                        },
                    )

            try:
                outcome = self.client.download_media_file(
                    mid,
                    job.get("group_id"),
                    dest,
                    media_size=job.get("size"),
                    progress_cb=on_bytes,
                    between_delay=None,
                )
            except Exception as exc:  # noqa: BLE001
                msg = self._redact(str(exc) or type(exc).__name__)
                failed = {"job": job, "error": msg}
                results["failed"].append(failed)
                self._emit(progress_cb, {"phase": "failed", **failed, "results": results})
                continue

            entry = {
                "media_id": mid,
                "name": job.get("filename"),
                "path": job.get("relative_path"),
                "bytes": outcome.get("bytes", 0),
                "mime": job.get("mime") or "",
                "group_id": job.get("group_id"),
                "class_id": job.get("class_id"),
                "kind": job.get("kind"),
                "source_title": job.get("source_title") or "",
                "downloaded_at": _now_iso(),
            }
            self.state.setdefault("files", {})[str(mid)] = entry
            self.save_state()
            results["ok"].append({**job, "entry": entry, "bytes": outcome.get("bytes", 0)})
            self._emit(progress_cb, {"phase": "ok", "job": job, "entry": entry, "index": idx + 1, "total": len(pending), "results": results})

        self._emit(progress_cb, {"phase": "done", "results": results})
        return results

    # ------------------------------------------------------------------ #
    # ringkasan rencana (untuk CLI sync --dry-run)
    # ------------------------------------------------------------------ #

    def plan_summary(self, jobs: list[dict[str, Any]]) -> dict[str, Any]:
        downloaded = [j for j in jobs if self.is_downloaded(j["media_id"])]
        pending = [j for j in jobs if not self.is_downloaded(j["media_id"])]
        by_kind: dict[str, int] = {}
        for j in pending:
            by_kind[j["kind"]] = by_kind.get(j["kind"], 0) + 1
        return {
            "total": len(jobs),
            "downloaded": len(downloaded),
            "pending": len(pending),
            "pending_bytes": sum(parse_size(j.get("size")) for j in pending),
            "by_kind": by_kind,
        }

    def inbox_count(self) -> int:
        inbox = self.base_dir / INBOX_DIR
        if not inbox.exists():
            return 0
        count = 0
        for path in inbox.rglob("*"):
            if path.is_file() and not path.name.startswith("."):
                count += 1
        return count
