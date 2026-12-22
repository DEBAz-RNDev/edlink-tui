#!/usr/bin/env python3
"""Tes login EdLink + probing read-only (POST retrieval tanpa mutasi) + simpan skema.

Aturan:
* EdLink v1.4 memakai POST untuk retrieval (GET dibalas 405). Semua probe di sini
  adalah POST baca-saja ke endpoint list/detail; tidak ada create/update/delete.
* Login hanya 1 kali via POST /site/login; gagal = stop tanpa retry.
* Tidak pernah mencetak / menuliskan kredensial, token, atau nilai data sensitif.
* Jeda antar request (default 1.2 detik).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.edlink_client import (  # noqa: E402
    API_BASE,
    EdLinkAuthError,
    EdLinkClient,
    EdLinkError,
    EdLinkLoginError,
)

OUT_FILE = ROOT / "_SYSTEM_AGENT" / "discovered_endpoints.json"

# --------------------------------------------------------------------------- #
# masking / schema
# --------------------------------------------------------------------------- #

SENSITIVE_KEY_RE = re.compile(
    r"(token|email|password|passwd|secret|authorization|cookie|phone|telepon|"
    r"name|nama|username|nim|npm|nik|address|alamat|birth|lahir|signature|"
    r"refresh|session|ip_address|user_agent|device|otp|code_verifier|"
    r"secureid|regid|avatar|foto|photo|face)",
    re.I,
)
URL_KEY_RE = re.compile(r"(url|link|download|file|path|media|source|cover|thumbnail|thumb)", re.I)
ID_KEY_RE = re.compile(r"^(id|uuid|guid)$|(?:^|_)(?:id|uuid)$|(?:Id|ID|Uuid|UUID)$", re.I)


def _is_id_key(key: str) -> bool:
    if key.lower() in ("valid", "paid", "grid", "period", "android", "uuidv4"):
        return False
    return bool(ID_KEY_RE.search(key))


def _sanitize_url(value: str) -> str:
    return re.sub(
        r"([?&](?:token|signature|sig|key|expires|X-Amz-[^=]+|access_token|download_token)=)[^&]+",
        r"\1<REDACTED>",
        value,
    )


def mask_value(key: str, value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "..."
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:35]:
            if _is_id_key(str(k)):
                out[k] = "<ID>" if v not in (None, "") else v
            elif SENSITIVE_KEY_RE.search(str(k)) and not (
                URL_KEY_RE.search(str(k)) and isinstance(v, str) and v.startswith(("http://", "https://", "/"))
            ):
                out[k] = "<REDACTED>" if v not in (None, "") else v
            else:
                out[k] = mask_value(str(k), v, depth + 1)
        return out
    if isinstance(value, list):
        return [mask_value(key, v, depth + 1) for v in value[:2]]
    if isinstance(value, str):
        if URL_KEY_RE.search(key) and value.startswith(("http://", "https://", "/")):
            return "<URL>" if value else ""
        # Semua string disensor; tipe & struktur tetap terbaca di `schema`.
        return "<REDACTED>" if value else ""
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


def schema_of(value: Any, depth: int = 0, max_depth: int = 5) -> Any:
    if depth > max_depth:
        return "..."
    if isinstance(value, dict):
        return {k: schema_of(v, depth + 1, max_depth) for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        if not value:
            return "array<unknown>"
        return [schema_of(value[0], depth + 1, max_depth)]
    if value is None:
        return "null"
    return type(value).__name__


# --------------------------------------------------------------------------- #
# ekstraksi ID dari response (hanya internal, tidak ditulis ke output)
# --------------------------------------------------------------------------- #


def _valid_id(v: Any) -> str | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, str)):
        s = str(v).strip()
        if 0 < len(s) <= 80:
            return s
    return None


def _extract_id(payload: Any, preferred_keys: tuple[str, ...]) -> str | None:
    """Cari 1 ID dari list item (prioritas key spesifik, lalu id/uuid)."""
    keys = preferred_keys + tuple(k for k in ("id", "uuid") if k not in preferred_keys)

    def scan_list(arr: list[Any]) -> str | None:
        for item in arr[:25]:
            if isinstance(item, dict):
                for k in keys:
                    got = _valid_id(item.get(k))
                    if got:
                        return got
                # nested object mis. {"group": {"id": ...}}
                for k2 in ("group", "class", "section", "material", "data"):
                    nested = item.get(k2)
                    if isinstance(nested, dict):
                        for k in keys:
                            got = _valid_id(nested.get(k))
                            if got:
                                return got
        return None

    queue: list[tuple[Any, int]] = [(payload, 0)]
    visited = 0
    while queue and visited < 250:
        obj, depth = queue.pop(0)
        visited += 1
        if depth > 6:
            continue
        if isinstance(obj, list):
            got = scan_list(obj)
            if got:
                return got
            for item in obj[:8]:
                if isinstance(item, (dict, list)):
                    queue.append((item, depth + 1))
        elif isinstance(obj, dict):
            # prioritas key list umum dulu
            prio = ("data", "list", "items", "groups", "classes", "sections", "materials", "records", "rows", "results", "content")
            for k in prio:
                if k in obj:
                    v = obj[k]
                    if isinstance(v, list):
                        got = scan_list(v)
                        if got:
                            return got
                    if isinstance(v, (dict, list)):
                        queue.insert(0, (v, depth + 1))
            for k, v in obj.items():
                if k not in prio and isinstance(v, (dict, list)):
                    queue.append((v, depth + 1))
    return None


def find_group_id(payload: Any) -> str | None:
    return _extract_id(payload, ("groupId", "group_id", "classId", "class_id", "id", "uuid"))


def find_section_id(payload: Any) -> str | None:
    return _extract_id(payload, ("sectionId", "section_id", "id", "uuid"))


def find_material_id(payload: Any) -> str | None:
    return _extract_id(payload, ("materialId", "material_id", "learningMaterialId", "id", "uuid"))


def find_section_with_materials(payload: Any) -> str | None:
    """Pilih section ID yang punya materi (materialCountByType > 0 / totalVisibleMaterials > 0)."""
    found: list[tuple[int, str]] = []

    def scan(arr: list[Any]) -> None:
        for item in arr[:100]:
            if not isinstance(item, dict):
                continue
            sid = _valid_id(item.get("id"))
            if not sid:
                continue
            score = 0
            counts = item.get("materialCountByType")
            if isinstance(counts, dict):
                for key in ("material", "interactivePost", "quiz", "teacherQuestion", "videoConference", "exam"):
                    try:
                        score += int(counts.get(key) or 0)
                    except Exception:  # noqa: BLE001
                        pass
            for k in ("totalVisibleMaterials", "totalReadMaterials"):
                try:
                    score += int(item.get(k) or 0)
                except Exception:  # noqa: BLE001
                    pass
            if score > 0:
                found.append((score, sid))

    queue: list[tuple[Any, int]] = [(payload, 0)]
    visited = 0
    while queue and visited < 200:
        obj, depth = queue.pop(0)
        visited += 1
        if depth > 6:
            continue
        if isinstance(obj, list):
            scan(obj)
            for item in obj[:5]:
                if isinstance(item, (dict, list)):
                    queue.append((item, depth + 1))
        elif isinstance(obj, dict):
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    queue.append((v, depth + 1))
    if not found:
        return None
    found.sort(key=lambda pair: pair[0], reverse=True)
    return found[0][1]


# --------------------------------------------------------------------------- #
# probing
# --------------------------------------------------------------------------- #


def main() -> int:
    ap = argparse.ArgumentParser(description="Verifikasi endpoint EdLink (login 1x + POST read-only retrieval)")
    ap.add_argument("--delay", type=float, default=1.2, help="jeda antar request (default 1.2 detik)")
    ap.add_argument("--max-probes", type=int, default=12, help="maksimum probe retrieval (default 12)")
    args = ap.parse_args()

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    client = EdLinkClient()

    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    probes: list[dict[str, Any]] = []
    verified: list[dict[str, Any]] = []
    notes: list[str] = []
    auth_info: dict[str, Any] = {
        "mechanism": "Authorization: Bearer <hasil helpers.getToken(cookie token)>",
        "login_endpoint": {"method": "POST", "url": API_BASE + "/site/login"},
        "token_source": None,
        "token_length": 0,
        "login": None,
    }
    ids_found = {"group_id": False, "section_id": False, "material_id": False}
    status = "running"

    def write_output() -> None:
        cats: dict[str, int] = {}
        for p in probes:
            cats[p["status_code"] if p.get("status_code") is not None else "ERROR"] = (
                cats.get(p["status_code"] if p.get("status_code") is not None else "ERROR", 0) + 1
            )
        payload = {
            "generated_at": started,
            "finished_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": status,
            "api_base": client.api_base,
            "auth": auth_info,
            "login_spec_from_js": {
                "endpoint": "POST " + client.api_base + "/site/login",
                "payload_keys": ["username", "app_id", "email", "password", "web_reg_id", "device"],
                "email_login_default": {
                    "use_siakad": False,
                    "username": "",
                    "app_id": "",
                    "web_reg_id": None,
                    "identifier_dikirim_di": "email",
                },
                "siakad_login": {
                    "use_siakad": True,
                    "app_id": "kode universitas aktif (organizationType == 'university')",
                    "username": "diisi (NIM/username SIAKAD)",
                    "email": "boleh kosong",
                },
                "device_field": {
                    "type": "JSON string",
                    "keys": ["secureId", "name", "manufacture", "model", "product", "hardware", "version", "regId"],
                    "secureId": "localStorage '_eid' (UUID perangkat)",
                    "regId": "sama dengan web_reg_id (null pada login email default)",
                },
                "hmac": {
                    "required_for_login": False,
                    "trigger": "header xsn === '1' AND data != null (POST/PUT/PATCH ber-body)",
                    "message": "bodyStr + X-Timestamp + X-Nonce",
                    "timestamp_unit": "milidetik (Date.now())",
                    "nonce_format": "UUID v4 lowercase (crypto.randomUUID())",
                    "key": "token mentah dari cookie token (bukan hasil encodeToken)",
                    "algorithm": "HMAC-SHA256",
                    "output": "hex lowercase",
                    "headers": ["X-Signature", "X-Timestamp", "X-Nonce"],
                    "get_without_body": "tidak ditandatangani (data == null)",
                },
                "success_shape": {
                    "applicationSystem.code": 0,
                    "data.status": "ACTIVE",
                    "token_path": "data.userToken.token",
                },
                "failure_rule": "HTTP 400/401/403/4xx/5xx atau status != ACTIVE -> stop, tanpa retry",
            },
            "ids_found": ids_found,
            "probes": probes,
            "verified": verified,
            "summary": {
                "total_probes": len(probes),
                "by_status_code": cats,
                "verified_count": len(verified),
                "note": "Endpoint retrieval EdLink v1.4 umumnya POST (GET dibalas 405); /assessments/all-by-group-id memakai GET. Semua probe baca-saja, tanpa mutasi data; seluruh nilai string non-URL disensor.",
            },
            "notes": notes,
        }
        OUT_FILE.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")

    def add_probe(
        label: str,
        category: str,
        path_template: str,
        actual_path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: Any = None,
        method: str = "POST",
    ) -> tuple[Any, Any]:
        if len(probes) >= args.max_probes:
            return None, None
        time.sleep(args.delay)
        method_u = method.upper()
        try:
            if method_u == "GET":
                resp = client.get(actual_path, params=params, headers=headers)
            else:
                resp = client.post(actual_path, data=data, params=params, headers=headers)
        except EdLinkError:
            raise
        except Exception as exc:  # noqa: BLE001
            rec = {
                "label": label,
                "category": category,
                "method": method_u,
                "path_template": path_template,
                "query_params": list((params or {}).keys()),
                "request_body_keys": list(data.keys()) if isinstance(data, dict) else None,
                "status_code": None,
                "json_valid": False,
                "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                "verified": False,
            }
            probes.append(rec)
            notes.append(f"{label}: koneksi error ({type(exc).__name__})")
            return None, None

        try:
            body = resp.json()
            json_ok = True
        except Exception:  # noqa: BLE001
            body = None
            json_ok = False

        app_sys = body.get("applicationSystem") if isinstance(body, dict) else None
        app_code = app_sys.get("code") if isinstance(app_sys, dict) else None
        app_msg = app_sys.get("message") if isinstance(app_sys, dict) else None
        app_ok = (app_code == 0) or (app_code is None)
        is_verified = bool(resp.status_code == 200 and json_ok and app_ok)

        rec: dict[str, Any] = {
            "label": label,
            "category": category,
            "method": method_u,
            "path_template": path_template,
            "query_params": list((params or {}).keys()),
            "request_body_keys": list(data.keys()) if isinstance(data, dict) else None,
            "status_code": resp.status_code,
            "content_type": resp.headers.get("content-type"),
            "json_valid": json_ok,
            "bytes": len(resp.content),
            "application_system": {"code": app_code, "message": app_msg} if isinstance(app_sys, dict) else None,
            "verified": is_verified,
        }
        if json_ok and isinstance(body, (dict, list)):
            rec["top_level_keys"] = list(body.keys())[:30] if isinstance(body, dict) else ["<list>"]
            rec["schema"] = schema_of(body)
            rec["example_masked"] = mask_value("root", body)
        elif not json_ok:
            rec["body_preview"] = mask_value("body", resp.text[:160])
        probes.append(rec)
        if is_verified:
            verified.append(
                {
                    "label": label,
                    "category": category,
                    "method": method_u,
                    "path_template": path_template,
                    "query_params": list((params or {}).keys()),
                    "status_code": 200,
                    "required_headers": [
                        "Authorization: Bearer <token>",
                        "X-App-Locale: id",
                        "X-Referer: https://edlink.id/classes",
                        "Accept: application/json",
                    ],
                    "schema": rec.get("schema"),
                }
            )
        return resp, body

    # ------------------------------------------------------------------ #
    # 1) Auth: token cache dulu; jika kosong / 401 -> login 1x (di dalam client)
    # ------------------------------------------------------------------ #
    try:
        if not client.has_token:
            login_meta = client.login()
            auth_info["login"] = login_meta
            auth_info["token_source"] = "login"
        else:
            auth_info["login"] = {
                "tested": False,
                "result": "skipped_token_cache_available",
                "note": "Token cache dipakai lebih dulu; login hanya jalan bila server balas 401.",
            }
            auth_info["token_source"] = "cache"

        resp, body = add_probe("user_profile", "user_profile", "/user/profile", "/user/profile")
        if client.auth_source == "login" and (auth_info["login"] or {}).get("tested") is False:
            # kasus token cache 401 -> client menjalankan login 1x lalu retry GET
            auth_info["login"] = {
                "tested": True,
                "result": "success_after_cache_401",
                "token_saved": True,
            }
            auth_info["token_source"] = "login"
        auth_info["token_length"] = client.token_length
        if resp is None:
            status = "profile_request_failed"
            write_output()
            print(f"Probe /user/profile gagal: {probes[-1].get('error') if probes else 'unknown'}")
            return 1
    except EdLinkLoginError as exc:
        status = "login_failed"
        auth_info["login"] = {
            "tested": True,
            "result": "failed_no_retry",
            "error": str(exc),
        }
        notes.append("Login gagal; probing GET tidak dijalankan.")
        write_output()
        print("LOGIN GAGAL (tidak di-retry):")
        print(f"  {exc}")
        print(f"Output: {OUT_FILE.relative_to(ROOT)}")
        return 2
    except EdLinkAuthError as exc:
        status = "unauthorized"
        auth_info["login"] = auth_info.get("login") or {}
        auth_info["login"]["result"] = "unauthorized_no_retry"
        auth_info["login"]["error"] = str(exc)
        auth_info["token_length"] = client.token_length
        notes.append("Token ditolak (401) setelah alur auth; probing dihentikan.")
        write_output()
        print("AUTH GAGAL:", exc)
        print(f"Output: {OUT_FILE.relative_to(ROOT)}")
        return 3
    except EdLinkError as exc:
        status = "auth_error"
        notes.append(str(exc))
        write_output()
        print("ERROR:", exc)
        return 1

    # ------------------------------------------------------------------ #
    # 2) Daftar kelas (3 endpoint list) + 3) detail kelas
    # ------------------------------------------------------------------ #
    group_id: str | None = None
    section_id: str | None = None
    material_id: str | None = None
    sections_lists_ok = False
    try:
        list_dp = {
            "criterion": [],
            "page": {"count": 0, "current": 1, "limit": 15, "next": 0, "previous": 0, "total": 0},
            "sort": [],
        }
        list_body = {"dataProvider": json.dumps(list_dp, separators=(",", ":"))}
        for actual_path, label, body_data in (
            ("/group/academic-lists", "classes_academic_lists", list_body),
            ("/group/me", "classes_owned_me", {**list_body, "role": ["M", "O", "A"]}),
            ("/group/all-lists", "classes_all_lists", list_body),
        ):
            if len(probes) >= args.max_probes:
                break
            resp, body = add_probe(label, "classes_list", actual_path, actual_path, data=body_data)
            if resp is not None and resp.status_code == 429:
                notes.append("HTTP 429 saat daftar kelas; probing dihentikan.")
                break
            if resp is not None and resp.status_code == 200 and isinstance(body, (dict, list)):
                got = find_group_id(body)
                if got and not group_id:
                    group_id = got
                    ids_found["group_id"] = True

        if group_id and len(probes) < args.max_probes:
            class_steps: list[tuple[str, str, str, str]] = [
                ("class_detail", "class_detail", "/group/detail/{group_id}", f"/group/detail/{group_id}"),
                ("sections_lists", "sections", "/sections/lists/{group_id}", f"/sections/lists/{group_id}"),
                ("sections_all", "sections", "/sections/all/{group_id}", f"/sections/all/{group_id}"),
                ("class_files", "class_files", "/group/files/{group_id}", f"/group/files/{group_id}"),
            ]
            for label, category, tmpl, actual in class_steps:
                if len(probes) >= args.max_probes:
                    break
                resp, body = add_probe(label, category, tmpl, actual, data={})
                if resp is not None and resp.status_code == 429:
                    notes.append(f"HTTP 429 pada {label}; probing dihentikan.")
                    break
                if (
                    label == "sections_lists"
                    and resp is not None
                    and resp.status_code == 200
                    and isinstance(body, (dict, list))
                ):
                    sections_lists_ok = True
                    got = find_section_with_materials(body) or find_section_id(body)
                    if got:
                        section_id = got
                        ids_found["section_id"] = True

            # assessments per kelas (query parameter)
            if len(probes) < args.max_probes:
                resp, body = add_probe(
                    "assessments_by_group",
                    "assessments",
                    "/assessments/all-by-group-id?groupId={group_id}",
                    "/assessments/all-by-group-id",
                    params={"groupId": group_id},
                    method="GET",
                )
                if resp is not None and resp.status_code == 429:
                    notes.append("HTTP 429 pada assessments; probing dihentikan.")

            # learning materials: pakai section_id bila ada; jika tidak, coba group_id
            if len(probes) < args.max_probes:
                if section_id:
                    mat_tmpl = "/learningmaterials/all/{section_id}"
                    mat_actual = f"/learningmaterials/all/{section_id}"
                else:
                    mat_tmpl = "/learningmaterials/all/{group_id}"
                    mat_actual = f"/learningmaterials/all/{group_id}"
                resp, body = add_probe("learning_materials_all", "materials", mat_tmpl, mat_actual, data={})
                if resp is not None and resp.status_code == 429:
                    notes.append("HTTP 429 pada learningmaterials; probing dihentikan.")
                if resp is not None and resp.status_code == 200 and isinstance(body, (dict, list)):
                    got = find_material_id(body)
                    if got:
                        material_id = got
                        ids_found["material_id"] = True

            # sisa 1 probe: detail materi / detail section / fallback sections all / feed kelas
            if len(probes) < args.max_probes:
                if material_id:
                    add_probe(
                        "learning_material_detail",
                        "materials",
                        "/learningmaterials/detail/{material_id}",
                        f"/learningmaterials/detail/{material_id}",
                        data={},
                    )
                elif section_id:
                    add_probe(
                        "section_detail",
                        "sections",
                        "/sections/detail/{section_id}",
                        f"/sections/detail/{section_id}",
                        data={},
                    )
                elif not sections_lists_ok:
                    add_probe(
                        "sections_all_fallback",
                        "sections",
                        "/sections/all/{group_id}",
                        f"/sections/all/{group_id}",
                        data={},
                    )
                else:
                    add_probe(
                        "class_feed_posts",
                        "posts_feed",
                        "/post/group/{group_id}",
                        f"/post/group/{group_id}",
                        data={**list_body, "accept_assessment_team": True},
                    )
        elif not group_id:
            notes.append(
                "Tidak ada group/class ID yang bisa diekstrak dari endpoint daftar kelas; detail kelas tidak diprobe."
            )
    except EdLinkAuthError as exc:
        status = "unauthorized"
        notes.append(f"Token ditolak (401) saat probing: {exc}. Probing dihentikan tanpa retry.")
    except EdLinkError as exc:
        status = "probe_error"
        notes.append(f"Error saat probing: {exc}")

    # ------------------------------------------------------------------ #
    # final
    # ------------------------------------------------------------------ #
    if auth_info.get("login", {}).get("result") == "failed_no_retry":
        status = "login_failed"
    elif any(p.get("status_code") == 200 for p in probes):
        status = "verified" if verified else "probed_no_app_ok"
    else:
        status = "probed_no_200"

    auth_info["token_length"] = client.token_length
    write_output()

    # ---------------------------- ringkasan terminal -------------------- #
    print("=" * 78)
    print("HASIL TES LOGIN + VERIFIKASI ENDPOINT READ-ONLY EDLINK")
    print("=" * 78)
    login_meta = auth_info.get("login") or {}
    print("\n[1] Autentikasi")
    print(f"    login endpoint : POST {API_BASE}/site/login")
    print(f"    hasil          : {login_meta.get('result')}")
    if login_meta.get("http_status"):
        print(f"    HTTP status    : {login_meta.get('http_status')}  |  account_status={login_meta.get('account_status')}")
    if login_meta.get("error"):
        print(f"    error          : {login_meta.get('error')}")
    print(f"    token source   : {auth_info.get('token_source')}  (token_len={auth_info.get('token_length')}, nilai tidak dicetak)")
    print(f"    device_id      : tersimpan di _SYSTEM_AGENT/token_cache.json (UUID permanen)")

    print("\n[2] Tabel Probing Read-Only")
    print(f"    {'#':<3} {'Endpoint':<52} {'HTTP':<5} {'JSON':<5} {'appCode':<8} {'Status'}")
    for i, p in enumerate(probes, 1):
        code = (p.get("application_system") or {}).get("code")
        st = "VERIFIED 200" if p.get("verified") else ("-" if p.get("status_code") is not None else "ERROR")
        print(
            f"    {i:<3} {p.get('path_template',''):<52} {str(p.get('status_code','')):<5} "
            f"{'yes' if p.get('json_valid') else 'no':<5} {str(code if code is not None else ''):<8} {st}"
        )

    print("\n[3] Ringkasan")
    print(f"    status         : {status}")
    print(f"    probe total    : {len(probes)}  |  verified (200 JSON appCode 0): {len(verified)}")
    print(f"    ID ditemukan   : group={ids_found['group_id']} section={ids_found['section_id']} material={ids_found['material_id']}")
    print(f"    output schema  : {OUT_FILE.relative_to(ROOT)}")
    print("    catatan        : skema & contoh tersensor tersimpan; token/kredensial tidak pernah ditulis.")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
