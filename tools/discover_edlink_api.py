#!/usr/bin/env python3
"""Auto-discovery endpoint REST API EdLink — pure requests, tanpa browser.

Alur:
  Langkah 1  : ambil HTML https://edlink.id, /login, /classes + konfigurasi runtime inline
  Langkah 2  : unduh bundle JS ke .cache_js/, unpack string-array obfuscator, ekstrak
               base URL, mekanisme auth, dan seluruh tabel route API  ->  _SYSTEM_AGENT/js_extracted_routes.json
  Langkah 3  : (read-only) probe maksimal 10 endpoint GET memakai cookie token dari
               edlink_cookies.json  ->  _SYSTEM_AGENT/discovered_endpoints.json
  Langkah 4  : ringkasan tabel ke terminal

Aturan keamanan yang ditegakkan di kode:
  * Hanya method GET dan OPTIONS yang diizinkan keluar (safe_request menolak method lain).
  * Endpoint login (POST /site/login) TIDAK pernah dipanggil — hanya diekstrak dari JS.
  * Nilai cookie/token tidak pernah dicetak ke terminal dan disensor dari file output.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
CACHE = ROOT / ".cache_js"
OUT_DIR = ROOT / "_SYSTEM_AGENT"
COOKIES_FILE = ROOT / "edlink_cookies.json"
TMP = Path("/data/data/com.termux/files/usr/tmp/opencode")
TMP.mkdir(parents=True, exist_ok=True)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HTML_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
}

PAGES = ["https://edlink.id/", "https://edlink.id/login", "https://edlink.id/classes"]

# --------------------------------------------------------------------------- #
# util
# --------------------------------------------------------------------------- #


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    print(msg, flush=True)


def wait(delay: float) -> None:
    time.sleep(delay)


# --------------------------------------------------------------------------- #
# Langkah 1 — HTML & runtime config
# --------------------------------------------------------------------------- #


def step1_fetch_pages(session: requests.Session, delay: float) -> dict[str, Any]:
    CACHE.mkdir(parents=True, exist_ok=True)
    pages: dict[str, Any] = {}
    script_urls: list[str] = []
    inline_configs: list[dict[str, str]] = []
    json_scripts: list[dict[str, Any]] = []

    for i, url in enumerate(PAGES):
        try:
            r = session.get(url, headers=HTML_HEADERS, timeout=30, allow_redirects=True)
        except Exception as e:  # noqa: BLE001
            pages[url] = {"error": repr(e)}
            continue
        html = r.text
        fname = re.sub(r"[^a-zA-Z0-9]+", "_", url.replace("https://", "")).strip("_") or "page"
        (CACHE / f"html_{fname}.html").write_text(html, encoding="utf-8")

        srcs = re.findall(r'<script[^>]*\bsrc=["\']([^"\']+)["\']', html, re.I)
        inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I)
        json_blocks = re.findall(
            r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>', html, re.S | re.I
        )

        # konfigurasi inline
        page_cfg: dict[str, Any] = {}
        for m in re.finditer(r"window\.__NUXT__\s*=\s*(\{.*?\})\s*;?\s*</script>", html, re.S):
            page_cfg["window.__NUXT__"] = m.group(1)[:3000]
        for kw in ("runtimeConfig", "apiURL", "baseURL", "apiUrl", "API_BASE_URL", "API_PATH"):
            hit = re.search(re.escape(kw) + r"\s*[:=]\s*[\"']([^\"']+)[\"']", html)
            if hit:
                page_cfg[kw] = hit.group(1)
        for idx, blk in enumerate(inline_scripts):
            blk_s = blk.strip()
            if not blk_s:
                continue
            if any(k in blk_s for k in ("__NUXT__", "runtimeConfig", "apiURL", "baseURL", "API_BASE")):
                inline_configs.append({"page": url, "index": idx, "snippet": blk_s[:600]})
        for idx, blk in enumerate(json_blocks):
            try:
                parsed = json.loads(blk)
                json_scripts.append({"page": url, "index": idx, "keys": sorted(parsed.keys()) if isinstance(parsed, dict) else type(parsed).__name__})
            except Exception:  # noqa: BLE001
                json_scripts.append({"page": url, "index": idx, "parse_error": True})

        same_origin_js = []
        for s in srcs:
            full = requests.compat.urljoin(url, s)
            host = requests.utils.urlparse(full).netloc.lower()
            if host.endswith("edlink.id"):
                same_origin_js.append(full)
                if full not in script_urls:
                    script_urls.append(full)

        pages[url] = {
            "status": r.status_code,
            "final_url": r.url,
            "html_bytes": len(html),
            "inline_config": page_cfg,
            "script_count": len(srcs),
            "same_origin_scripts": same_origin_js,
        }
        wait(delay)

    return {
        "pages": pages,
        "script_urls": script_urls,
        "inline_configs": inline_configs,
        "json_scripts": json_scripts,
    }


# --------------------------------------------------------------------------- #
# Langkah 2 — unduh & bedah JS
# --------------------------------------------------------------------------- #


def js_cache_name(url: str) -> str:
    path = requests.utils.urlparse(url).path
    base = os.path.basename(path) or "index.js"
    if path.startswith("/assets/js/"):
        return "root_" + base
    if path.startswith("/app/"):
        return base
    return re.sub(r"[^A-Za-z0-9._-]", "_", path.strip("/")) or base


def step2_download_js(session: requests.Session, script_urls: list[str], delay: float) -> dict[str, Any]:
    downloaded = []
    for url in script_urls:
        name = js_cache_name(url)
        dest = CACHE / name
        if dest.exists() and dest.stat().st_size > 0:
            downloaded.append({"url": url, "file": name, "bytes": dest.stat().st_size, "cached": True})
            continue
        try:
            r = session.get(url, headers={"User-Agent": UA, "Accept": "*/*"}, timeout=60)
            if r.status_code == 200 and len(r.content) > 0:
                dest.write_bytes(r.content)
                downloaded.append({"url": url, "file": name, "bytes": len(r.content), "cached": False})
            else:
                downloaded.append({"url": url, "file": name, "status": r.status_code, "error": "not saved"})
        except Exception as e:  # noqa: BLE001
            downloaded.append({"url": url, "file": name, "error": repr(e)})
        wait(delay)
    return {"files": downloaded}


def step2_unpack() -> list[str]:
    sys.path.insert(0, str(TOOLS_DIR))
    from decode_obfuscated import unpack_file  # noqa: PLC0415

    unpacked = []
    for path in sorted(CACHE.glob("*.js")):
        if path.name.endswith(".unpacked.js"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:  # noqa: BLE001
            continue
        if "=function" not in text and "function" not in text:
            continue
        # hanya file dengan string-array obfuscator
        if not re.search(r"function\s+[A-Za-z0-9_$]+\(\)\s*\{\s*var\s+[A-Za-z0-9_$]+\s*=\s*\[", text):
            continue
        log(f"  unpack {path.name} ...")
        try:
            dest = unpack_file(path)
            if dest:
                unpacked.append(dest.name)
        except Exception as e:  # noqa: BLE001
            log(f"  ! gagal unpack {path.name}: {e!r}")
    return unpacked


ROUTE_EXTRACT_NODE = r"""
const vm = require('vm');
const fs = require('fs');
const code = fs.readFileSync(process.argv[2], 'utf8');
const ctx = vm.createContext({});
vm.runInContext("function _0x392830(){return {a:function(){return {}}};} var _0x1c80f2=function(x){return x;};", ctx);
vm.runInContext(code, ctx);
const groups = {};
for (const name of Object.getOwnPropertyNames(ctx)) {
  if (!name.startsWith('_0x')) continue;
  const v = ctx[name];
  if (v && typeof v === 'object' && !Array.isArray(v)) {
    const g = {};
    for (const k of Object.keys(v)) {
      const val = v[k];
      if (typeof val === 'string') g[k] = val;
      else if (typeof val === 'function') {
        try {
          const args = []; for (let i = 0; i < val.length; i++) args.push('{' + i + '}');
          g[k] = val(...args);
        } catch (e) { g[k] = '<fn error ' + val.length + ': ' + e.message + '>'; }
      }
    }
    if (Object.keys(g).length) groups[name] = g;
  } else if (typeof v === 'string') {
    groups[name] = {'(str)': v};
  }
}
fs.writeFileSync(process.argv[3], JSON.stringify(groups, null, 1));
console.log(JSON.stringify({groups: Object.keys(groups).length, entries: Object.values(groups).reduce((a, g) => a + Object.keys(g).length, 0)}));
"""


def step2_extract_routes() -> dict[str, Any]:
    target = CACHE / "70660e6.unpacked.js"
    if not target.exists():
        candidates = [p for p in CACHE.glob("*.unpacked.js") if "var _0x3d0099=" in p.read_text(encoding="utf-8", errors="ignore")]
        target = candidates[0] if candidates else None
    if not target:
        return {}
    text = target.read_text(encoding="utf-8", errors="ignore")
    start_marker = 'var _0x3d0099="/site/login"'
    start = text.find(start_marker)
    if start == -1:
        start = text.find('"/site/login"')
    if start == -1:
        return {}
    m = re.search(r";\},(?:,)*function\(", text[start:])
    if not m:
        return {}
    slice_ = text[start:start + m.start() + 1]

    slice_path = TMP / "edlink_route_slice.js"
    script_path = TMP / "edlink_extract_routes.js"
    out_path = TMP / "edlink_routes_raw.json"
    slice_path.write_text(slice_, encoding="utf-8")
    script_path.write_text(ROUTE_EXTRACT_NODE, encoding="utf-8")
    r = subprocess.run(
        ["node", str(script_path), str(slice_path), str(out_path)],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0:
        log(f"  ! route extractor error: {r.stderr[:300]}")
        return {}
    return json.loads(out_path.read_text(encoding="utf-8"))


def step2_scan_config(unpacked_files: list[str], fetched: dict[str, Any]) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "api_base_url": None,
        "api_path": None,
        "full_api_base": None,
        "pwa_base_url": None,
        "app_env": None,
        "app_id": None,
        "sso_issuer": None,
        "sso_client_id": None,
        "sso_authorize_path": None,
        "sso_redirect_uri": "https://api.edlink.id/sso/auth",
        "sso_auth_url_path": None,
        "sso_logout_url_format": None,
        "cookie_name": "token",
        "cookie_expires_hours": 2,
        "auth_header": "Authorization: Bearer <token>",
        "common_headers": {
            "Content-type": "application/json",
            "X-App-Locale": "id",
            "X-Referer": "https://edlink.id/classes",
        },
        "optional_headers": ["x-gmid", "x-gid"],
        "hmac_signing": {
            "trigger": "request header xsn === '1'",
            "algorithm": "HMAC-SHA256",
            "message_format": "body + X-Timestamp + X-Nonce",
            "key": "<token cookie value>",
            "headers": ["X-Signature", "X-Timestamp", "X-Nonce"],
        },
        "evidence": {},
    }
    app_secret = None
    for fname in unpacked_files + ["707f87f.unpacked.js", "70660e6.unpacked.js"]:
        p = CACHE / fname
        if not p.exists():
            continue
        t = p.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"'API_BASE_URL'\s*:\s*\"([^\"]+)\"", t)
        if m and not cfg["api_base_url"]:
            cfg["api_base_url"] = m.group(1)
            cfg["evidence"]["api_base_url"] = fname
        m = re.search(r"'API_PATH'\s*:\s*\"([^\"]+)\"", t)
        if m and not cfg["api_path"]:
            cfg["api_path"] = m.group(1)
            cfg["evidence"]["api_path"] = fname
        m = re.search(r"'PWA_BASE_URL'\s*:\s*\"([^\"]+)\"", t)
        if m and not cfg["pwa_base_url"]:
            cfg["pwa_base_url"] = m.group(1)
        m = re.search(r"'APP_ENV'\s*:\s*\"([^\"]+)\"", t)
        if m and not cfg["app_env"]:
            cfg["app_env"] = m.group(1)
        m = re.search(r"'APP_ID'\s*:\s*\"([^\"]+)\"", t)
        if m and not cfg["app_id"]:
            cfg["app_id"] = m.group(1)
            cfg["evidence"]["app_id"] = fname
        m = re.search(r"'APP_SECRET_KEY'\s*:\s*\"([^\"]+)\"", t)
        if m and not app_secret:
            app_secret = m.group(1)  # tidak pernah ditulis/di-print
        if "get_api_path" in t and not cfg["api_base_url"]:
            m = re.search(r"'get_api_path':function\(\)\{return'([^']+)'\}", t)
            if m:
                cfg["api_path"] = m.group(1)
            m = re.search(r"'get_api_base_url':function\(\)\{return'([^']+)'\}", t)
            if m:
                cfg["api_base_url"] = m.group(1)
        if "Bearer" in t and "Authorization" in t and "auth_header" not in cfg["evidence"]:
            cfg["evidence"]["auth_header"] = fname
        if "https://sso.sevima.com" in t:
            cfg["sso_issuer"] = "https://sso.sevima.com"
            m = re.search(r"'clientId'\s*:\s*\"([0-9a-f-]{20,})\"", t)
            if m:
                cfg["sso_client_id"] = m.group(1)
            m = re.search(r"new URL\(\"sessions/authorize\"", t)
            if m:
                cfg["sso_authorize_path"] = "/sessions/authorize"
            m = re.search(r"'GET_AUTH_URL'\s*:\s*'([^']+)'", t)
            if m:
                cfg["sso_auth_url_path"] = m.group(1)
            m = re.search(r"'LOGOUT':function\([^)]*\)\{[^}]*?return''\[\"concat\"\]\(\"https://sso\.sevima\.com\",'([^']+)'", t)
            if m:
                cfg["sso_logout_url_format"] = "https://sso.sevima.com" + m.group(1) + "<redirect_uri>"
    if cfg["api_base_url"] and cfg["api_path"]:
        cfg["full_api_base"] = cfg["api_base_url"].rstrip("/") + cfg["api_path"]
    # getUid statik untuk token non-JWT (encodeToken)
    if app_secret and cfg["app_id"]:
        cfg["_token_uid_static"] = hashlib.md5((cfg["app_id"] + app_secret).encode()).hexdigest()
    cfg["runtime_inline"] = {
        "inline_configs": fetched.get("inline_configs", [])[:5],
        "json_scripts": fetched.get("json_scripts", [])[:5],
        "per_page": {
            u: p.get("inline_config", {}) for u, p in fetched.get("pages", {}).items() if isinstance(p, dict)
        },
    }
    return cfg


# --------------------------------------------------------------------------- #
# grouping / klasifikasi route
# --------------------------------------------------------------------------- #


def classify_path(path: str) -> str:
    p = path.lower()
    if any(k in p for k in ("/site/login", "/logout", "/sso", "/password", "/register", "verify_email", "forgot")):
        return "auth"
    if any(k in p for k in ("/learningmaterials", "/material")):
        return "materials"
    if any(k in p for k in ("/sections", "/attendance", "/presensi")):
        return "sections_meetings"
    if any(k in p for k in ("/media", "/drive", "/download", "/generate-temp-url", "/hls", "/preview")):
        return "media_files"
    if any(k in p for k in ("/group", "/classes", "/course", "/period", "/semester", "/academic-class")):
        return "classes_groups"
    if any(k in p for k in ("/post", "/comment", "/feed", "/timeline", "/interaction", "/survey")):
        return "posts_feed"
    if any(k in p for k in ("/assessments", "/quiz", "/exam", "/lecturer-question", "/grading", "/submission")):
        return "assessments_tasks"
    if any(k in p for k in ("/university", "/accounts", "/account/")):
        return "university_account"
    if any(k in p for k in ("/user", "/profile", "/onboard")):
        return "user_profile"
    if any(k in p for k in ("/notification", "/message", "/conversation")):
        return "notifications_messages"
    if any(k in p for k in ("/admin", "/reports", "/ratings", "/lps", "/packages", "/edlorders", "/client/", "/ai-")):
        return "admin_misc"
    return "other"


GROUP_LABELS = {
    "_0x3d0099": "site_auth_strings",
    "_0x4e292b": "user",
    "_0x2fd4a9": "university",
    "_0x27ff33": "groups_classes",
    "_0x57381a": "posts_feed",
    "_0x5adb51": "media_files",
    "_0x122c97": "postnews",
    "_0xe571ed": "sections_meetings",
    "_0x2c4c31": "learning_materials",
    "_0x3837cc": "accounts_university",
    "_0x552b69": "reports",
    "_0x5348b7": "admin_reports",
    "_0x4f5b8c": "lecturer_questions",
    "_0xde8ad2": "exports",
    "_0x5e1aed": "packages",
    "_0x458c9f": "university_news",
    "_0x421c19": "group_teams",
    "_0x175165": "university_stats",
    "_0x4dfc49": "integrations",
    "_0x30cbac": "onboarding",
    "_0x52bba3": "admin_report_settings",
    "_0x29a6a6": "sso_auth",
    "_0x286203": "circuit",
    "_0x443967": "exam",
    "_0x10f506": "config",
    "_0x173bd3": "templates",
    "_0x7c52b5": "banners",
    "_0x7d313b": "quest",
    "_0x1e4ef5": "password_reset",
    "_0x58d990": "organizations",
    "_0x447172": "home_assignments",
    "_0x27e7c4": "lps",
    "_0x73431f": "group_invitations",
    "_0x4d6361": "ratings",
    "_0x50692e": "graduation_predictions",
    "_0x2c61c7": "siakad_auto_sync",
    "_0x1c49b0": "assessments_tasks",
    "_0x4c5aae": "group_ses",
    "_0x5d52f1": "section_comments",
    "_0x1d09a5": "ai_playground",
    "_0x4a399d": "ai_generation_jobs",
    "_0x7d313b_": "quest",
}


def build_endpoint_catalog(raw_groups: dict[str, dict[str, str]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    named_groups: dict[str, Any] = {}
    endpoints: list[dict[str, Any]] = []
    for gvar, entries in raw_groups.items():
        label = GROUP_LABELS.get(gvar, gvar)
        if all(k == "(str)" for k in entries):
            named_groups[label] = {"_value": entries.get("(str)", "")}
            endpoints.append({
                "category": classify_path(entries.get("(str)", "")),
                "group": label, "name": "(str)", "path": entries.get("(str)", ""),
            })
            continue
        named_groups[label] = dict(entries)
        for k, v in entries.items():
            if not isinstance(v, str) or v.startswith("<fn error"):
                continue
            endpoints.append({
                "category": classify_path(v),
                "group": label,
                "group_var": gvar,
                "name": k,
                "path": v,
            })
    # dedup by group+name
    seen = set()
    uniq = []
    for e in endpoints:
        key = (e["group"], e["name"], e["path"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    return named_groups, uniq


# --------------------------------------------------------------------------- #
# Langkah 3 — baca cookie & probe GET read-only
# --------------------------------------------------------------------------- #


def load_token_from_cookies() -> tuple[str | None, str]:
    """Kembalikan (token, sumber). Mendukung beberapa format edlink_cookies.json."""
    if not COOKIES_FILE.exists():
        return None, "file edlink_cookies.json tidak ditemukan"
    try:
        raw = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return None, f"gagal parse JSON: {type(e).__name__}"

    def extract(obj: Any) -> str | None:
        if isinstance(obj, str):
            return obj.strip() or None
        if isinstance(obj, dict):
            # format {"token": "..."} atau {"cookies": {"token": "..."}}
            for k in ("token", "value"):
                v = obj.get(k)
                if isinstance(v, str) and v.strip() and (k == "token" or obj.get("name") == "token"):
                    return v.strip()
            for k, v in obj.items():
                if k.lower() == "token" and isinstance(v, str) and v.strip():
                    return v.strip()
            for k in ("cookies", "Cookie", "data"):
                if k in obj:
                    got = extract(obj[k])
                    if got:
                        return got
            # list of {name, value}
            if isinstance(obj.get("cookies"), list):
                for item in obj["cookies"]:
                    if isinstance(item, dict) and item.get("name") == "token":
                        return str(item.get("value", "")).strip() or None
            return None
        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict) and item.get("name") == "token":
                    v = item.get("value")
                    if isinstance(v, str) and v.strip():
                        return v.strip()
                if isinstance(item, str) and item.strip():
                    # cookie header string "a=b; token=..."
                    m = re.search(r"(?:^|;\s*)token=([^;]+)", item)
                    if m:
                        return m.group(1).strip()
            return None
        return None

    tok = extract(raw)
    if not tok:
        return None, "key 'token' tidak ditemukan di edlink_cookies.json"
    return tok, "edlink_cookies.json"


def is_jwt_with_claims(token: str) -> bool:
    parts = token.split(".")
    if len(parts) < 2:
        return False
    try:
        payload_b64 = parts[1].replace("-", "+").replace("_", "/")
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.b64decode(payload_b64).decode("utf-8", "ignore"))
        return isinstance(payload, dict) and "username" in payload and "appid" in payload
    except Exception:  # noqa: BLE001
        return False


def prepare_bearer_token(raw_token: str, uid_static: str | None) -> tuple[str, str]:
    """Tiru helpers.getToken(): JWT dipakai apa adanya; token lain di-encodeToken."""
    if is_jwt_with_claims(raw_token):
        return raw_token, "jwt_raw"
    if uid_static and len(raw_token) >= 13:
        return raw_token[:13] + uid_static + raw_token[12:], "encoded_token_getUid"
    return raw_token, "raw"


SENSITIVE_KEY_RE = re.compile(
    r"(token|email|password|passwd|secret|authorization|cookie|phone|telepon|"
    r"name|nama|username|nim|npm|nik|address|alamat|birth|lahir|signature|"
    r"refresh|session|ip_address|user_agent|device|otp|code_verifier)",
    re.I,
)
SAFE_URL_KEYS = re.compile(r"(url|download|file|path|media|source|link|avatar|cover|thumbnail|thumb)", re.I)


def mask_value(key: str, value: Any) -> Any:
    if isinstance(value, str):
        if SAFE_URL_KEYS.search(key) and value.startswith(("http://", "https://", "/")):
            # buang query token bila ada
            return re.sub(r"([?&](?:token|signature|sig|key|expires|X-Amz-[^=]+)=)[^&]+", r"\1<REDACTED>", value)
        if SENSITIVE_KEY_RE.search(key):
            return "<REDACTED>"
        if len(value) > 160:
            return value[:80] + f"...<truncated {len(value)} chars>"
        return value
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [mask_value(key, v) for v in value[:3]]
    if isinstance(value, dict):
        return {k: mask_value(k, v) for k, v in value.items()}
    return str(value)


def schema_of(value: Any, depth: int = 0, max_depth: int = 4) -> Any:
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


def safe_request(session: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
    """Gerbang keamanan: hanya GET/OPTIONS yang boleh keluar."""
    if method.upper() not in ("GET", "OPTIONS"):
        raise PermissionError(f"method {method!r} diblokir — hanya GET/OPTIONS (read-only)")
    return session.request(method.upper(), url, **kwargs)


def find_group_id(obj: Any) -> str | None:
    """Cari 1 ID kelas/grup dari response list (key id/groupId/uuid...)."""
    id_keys = ("groupId", "group_id", "groupId", "classId", "class_id", "uuid", "id")

    def walk(o: Any, depth: int = 0) -> str | None:
        if depth > 5:
            return None
        if isinstance(o, dict):
            # prefer explicit group keys
            for k in ("groupId", "group_id", "classId", "class_id", "id", "uuid"):
                v = o.get(k)
                if isinstance(v, (str, int)) and str(v).strip() and len(str(v)) <= 64:
                    return str(v)
            for v in o.values():
                got = walk(v, depth + 1)
                if got:
                    return got
        elif isinstance(o, list):
            for v in o[:5]:
                got = walk(v, depth + 1)
                if got:
                    return got
        return None

    return walk(obj)


def find_section_id(obj: Any) -> str | None:
    def walk(o: Any, depth: int = 0) -> str | None:
        if depth > 5:
            return None
        if isinstance(o, dict):
            for k in ("sectionId", "section_id", "id", "uuid"):
                v = o.get(k)
                if isinstance(v, (str, int)) and str(v).strip() and len(str(v)) <= 64:
                    # hindari id milik group
                    if k in ("id", "uuid") and any(x in o for x in ("groupId", "group_id")):
                        pass
                    return str(v)
            for v in o.values():
                got = walk(v, depth + 1)
                if got:
                    return got
        elif isinstance(o, list):
            for v in o[:5]:
                got = walk(v, depth + 1)
                if got:
                    return got
        return None

    return walk(obj)


def step3_probe(token_raw: str, cfg: dict[str, Any], delay: float, max_probes: int) -> dict[str, Any]:
    api_base = cfg.get("full_api_base") or "https://api.edlink.id/api/v1.4"
    bearer, token_mode = prepare_bearer_token(token_raw, cfg.get("_token_uid_static"))
    session = requests.Session()
    base_headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "X-App-Locale": "id",
        "X-Referer": "https://edlink.id/classes",
        "Origin": "https://edlink.id",
        "Referer": "https://edlink.id/classes",
    }
    auth_variants = [
        ("bearer", {"Authorization": "Bearer " + bearer, **base_headers}),
        ("cookie_token", {**base_headers, "Cookie": f"token={token_raw}"}),
    ]

    probes: list[dict[str, Any]] = []
    verified: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        "generated_at": now_iso(),
        "status": "pending",
        "token_mode": token_mode,
        "cookie_source": "edlink_cookies.json",
        "api_base": api_base,
        "max_probes": max_probes,
        "auth_variant_used": None,
        "probes": probes,
        "verified": verified,
        "sample_group_id": None,
        "sample_section_id": None,
        "notes": [],
    }
    budget = max_probes
    active_variant = None
    last_status = None
    auth_failed = False

    def do_probe(path: str, label: str, category: str, params: dict[str, Any] | None = None) -> tuple[int | None, Any, bool]:
        nonlocal budget, active_variant, last_status, auth_failed
        if budget <= 0 or auth_failed:
            return None, None, False
        url = api_base + path
        # pilih varian auth
        variants_to_try = auth_variants if active_variant is None else [v for v in auth_variants if v[0] == active_variant]
        for vname, hdrs in variants_to_try:
            wait(delay)
            try:
                r = safe_request(session, "GET", url, headers=hdrs, params=params, timeout=25, allow_redirects=False)
            except Exception as e:  # noqa: BLE001
                probes.append({"label": label, "category": category, "method": "GET", "url": url, "error": repr(e)})
                budget -= 1
                return None, None, False
            budget -= 1
            last_status = r.status_code
            try:
                body = r.json()
                json_ok = True
            except Exception:  # noqa: BLE001
                body = None
                json_ok = False
            entry = {
                "label": label,
                "category": category,
                "method": "GET",
                "url": url,
                "query_params": params or {},
                "status_code": r.status_code,
                "content_type": r.headers.get("content-type"),
                "json_valid": json_ok,
                "bytes": len(r.content),
                "auth_variant": vname,
            }
            if isinstance(body, dict):
                app_sys = body.get("applicationSystem")
                if isinstance(app_sys, dict):
                    entry["application_system_code"] = app_sys.get("code")
                    entry["application_system_message"] = app_sys.get("message")
                entry["top_level_keys"] = list(body.keys())[:25]
                entry["schema"] = schema_of(body)
                entry["example_masked"] = mask_value("root", body)
            probes.append(entry)
            if r.status_code == 401 and active_variant is None:
                # coba varian auth lain untuk request yang sama
                if budget <= 0:
                    auth_failed = True
                    return r.status_code, body, json_ok
                continue
            if r.status_code in (401, 403) and active_variant is None and vname == variants_to_try[-1][0]:
                auth_failed = True
            if r.status_code == 200 and json_ok:
                active_variant = vname
                result["auth_variant_used"] = vname
                app_sys = body.get("applicationSystem") if isinstance(body, dict) else None
                if isinstance(app_sys, dict) and app_sys.get("code") not in (0, None):
                    entry["note"] = "HTTP 200 tapi applicationSystem.code != 0"
                else:
                    verified.append({
                        "label": label,
                        "category": category,
                        "method": "GET",
                        "url": url,
                        "query_params": params or {},
                        "status_code": 200,
                        "required_headers": ["Authorization: Bearer <token>", "X-App-Locale: id", "Accept: application/json"],
                        "schema": schema_of(body),
                    })
                return r.status_code, body, json_ok
            return r.status_code, body, json_ok
        return last_status, None, False

    # --- urutan probe: profil -> daftar kelas -> detail -> pertemuan/materi
    profile_path = "/user/profile"
    st, body, ok = do_probe(profile_path, "user_profile", "user_profile")
    if st in (401, 403) or auth_failed:
        result["status"] = "unauthorized"
        result["notes"].append(
            "Token ditolak (401/403) pada Authorization: Bearer maupun Cookie token=... "
            "Perbarui edlink_cookies.json dengan token sesi yang masih aktif."
        )
        return result

    class_candidates = [
        ("/group/academic-lists", "classes_academic_lists"),
        ("/group/all-lists", "classes_all_lists"),
        ("/group/me", "classes_owned"),
        ("/group/academic", "classes_academic"),
    ]
    class_items: list[Any] = []
    for path, label in class_candidates:
        if budget <= 0 or auth_failed:
            break
        st, body, ok = do_probe(path, label, "classes_list")
        if st == 200 and isinstance(body, (dict, list)):
            gid = find_group_id(body)
            if gid:
                result["sample_group_id"] = gid
                class_items.append((path, gid))
                break

    gid = result["sample_group_id"]
    if gid:
        detail_paths = [
            (f"/group/detail/{gid}", "class_detail"),
            (f"/sections/lists/{gid}", "meeting_sections_list"),
            (f"/sections/all/{gid}", "meeting_sections_all"),
            (f"/learningmaterials/all/{gid}", "materials_by_group_try"),
            (f"/post/group/{gid}", "class_feed_posts"),
            (f"/group/files/{gid}", "class_files"),
            (f"/assessments/all-by-group-id?groupId={gid}", "assessments_by_group"),
        ]
        for path, label in detail_paths:
            if budget <= 0 or auth_failed:
                break
            params = None
            if "?" in path:
                path_only, qs = path.split("?", 1)
                path, params = path_only, dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            st, body, ok = do_probe(path, label, "class_detail")
            if label == "meeting_sections_list" and st == 200 and isinstance(body, (dict, list)):
                sid = find_section_id(body)
                if sid:
                    result["sample_section_id"] = sid
            if label == "meeting_sections_list" and result.get("sample_section_id") and budget > 0:
                sid = result["sample_section_id"]
                st2, body2, ok2 = do_probe(f"/learningmaterials/all/{sid}", "materials_by_section", "materials")
                # tidak ada budget tambahan untuk sub-detail; cukup list materi

    if not verified and not probes:
        result["status"] = "no_probe_run"
    elif not verified:
        result["status"] = "probed_no_200_json"
        result["notes"].append(f"Tidak ada endpoint GET yang mengembalikan 200 JSON valid. Status terakhir: {last_status}")
    else:
        result["status"] = "verified_partial"
        result["notes"].append(
            "Hanya endpoint GET yang diuji. Endpoint POST (login, download POST /media/download/{id}/group) "
            "TIDAK disentuh sesuai aturan read-only."
        )
    return result


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def main() -> int:
    ap = argparse.ArgumentParser(description="Auto-discovery REST API EdLink (pure requests, read-only)")
    ap.add_argument("--delay", type=float, default=1.5, help="jeda antar request detik (default 1.5)")
    ap.add_argument("--max-probes", type=int, default=10, help="maksimum request GET saat probing (default 10)")
    ap.add_argument("--no-probe", action="store_true", help="hanya Langkah 1 & 2 (skip probing)")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    session = requests.Session()

    log("[1/4] Ambil HTML edlink.id + konfigurasi runtime ...")
    fetched = step1_fetch_pages(session, args.delay)
    log(f"      halaman: {list(fetched['pages'].keys())}, script same-origin: {len(fetched['script_urls'])}")

    log("[2/4] Unduh bundle JS ke .cache_js/ ...")
    js_info = step2_download_js(session, fetched["script_urls"], args.delay)
    log(f"      file JS tersimpan: {len(js_info['files'])}")

    log("[2b/4] Unpack string-array obfuscator & ekstrak route ...")
    unpacked = step2_unpack()
    routes_raw = step2_extract_routes()
    cfg = step2_scan_config(unpacked, fetched)
    named_groups, endpoints = build_endpoint_catalog(routes_raw)

    # kandidat endpoint GET paling relevan (dari tabel route)
    candidates = {
        "auth_login_sso": {
            "login": {"method": "POST", "path": "/site/login", "full_url": (cfg.get("full_api_base") or "https://api.edlink.id/api/v1.4") + "/site/login"},
            "logout": {"path": "/logout", "full_url": (cfg.get("full_api_base") or "https://api.edlink.id/api/v1.4") + "/logout"},
            "sso_auth_url": {"path": "/sso/login", "note": "route API untuk membangun URL SSO"},
            "sso_authorize": {
                "issuer": "https://sso.sevima.com/sessions/authorize",
                "client_id": cfg.get("sso_client_id"),
                "response_type": "code",
                "redirect_uri": "https://api.edlink.id/sso/auth?redirect=<url>&sso_state=<csrf>",
                "extra_params": {"check": "1"},
            },
            "password": named_groups.get("password_reset", {}),
            "verify_email": "/site/verify_email",
            "register": "/site/register",
            "forgot_password": "/site/forgot-password",
        },
        "user_profile": {
            "GET_PROFILE": "/user/profile",
            "GET_ALL": "/user/all",
            "GET_META": "/user/{id}/meta",
            "GET_USER_PROFILE": "/user/{id}",
            "SETUP_DONE": "/user/setup-done",
        },
        "classes": {
            k: v for k, v in named_groups.get("groups_classes", {}).items()
            if k in ("GET_ALL_LISTS", "GET_ACADEMIC_LISTS", "GET_GENERAL_LISTS", "GET_OWNED", "GET_ALL", "GET_ACADEMIC", "GET_DETAIL", "GET_DETAIL_BY_IDS", "GET_DETAIL_BY_CLASS_ID", "GET_MEDIAS", "GET_TOTAL_CLASSES")
        },
        "sections_meetings": named_groups.get("sections_meetings", {}),
        "learning_materials": named_groups.get("learning_materials", {}),
        "posts_feed": named_groups.get("posts_feed", {}),
        "assessments_tasks": named_groups.get("assessments_tasks", {}),
        "media_download": named_groups.get("media_files", {}),
        "university_period": {
            k: v for k, v in named_groups.get("university", {}).items()
            if k in ("GET_UNIVERSITY", "GET_ACTIVE", "GET_PERIODS", "GET_CURRENT_SCHEDULE", "GET_WEEK_SCHEDULES", "GET_MEETING_SCHEDULES", "GET_APPLICATION_SETTINGS")
        },
    }

    js_payload = {
        "generated_at": now_iso(),
        "source": {
            "pages": {u: {k: v for k, v in p.items() if k in ("status", "final_url", "html_bytes", "script_count")} if isinstance(p, dict) else p for u, p in fetched["pages"].items()},
            "js_files": js_info["files"],
            "unpacked_files": unpacked,
        },
        "runtime_config": cfg,
        "auth_mechanism": {
            "cookie_name": "token",
            "cookie_path": "/",
            "cookie_expires_hours": 2,
            "token_storage": "cookie 'token' (dibaca $cookies.get('token') / store.state.token)",
            "request_header": "Authorization: Bearer <token>",
            "header_builder": {
                "Content-type": "application/json",
                "X-App-Locale": "<i18n.locale, default 'id'>",
                "X-Referer": "<window.location.href tanpa query>",
                "Authorization": "Bearer <token>",
            },
            "optional_headers": {"x-gmid": "diisi dari headers request pemanggil", "x-gid": "id grup/kelas untuk konteks tertentu"},
            "hmac_signing": cfg["hmac_signing"],
            "siakad_token_quirk": "helpers.getToken(): jika cookie bukan JWT dengan claim username & appid, nilai di-encodeToken = token[0:13] + getUid() + token[12:]; getUid = MD5(APP_ID + APP_SECRET_KEY)",
        },
        "login_endpoint": {
            "method": "POST",
            "url": (cfg.get("full_api_base") or "https://api.edlink.id/api/v1.4") + "/site/login",
            "path": "/site/login",
            "payload_keys": ["username", "app_id", "email", "password", "web_reg_id", "device"],
            "device_field": {
                "type": "JSON string (JSON.stringify)",
                "keys": ["secureId", "name", "manufacture", "model", "product", "hardware", "version", "regId"],
                "secureId_source": "localStorage.getItem('_eid')",
            },
            "validation": "jika memakai SIAKAD: app_id (kode universitas) & username wajib; jika tidak: email wajib; password selalu wajib",
            "success_response_shape": {
                "applicationSystem": {"code": 0, "message": "..."},
                "status": "ACTIVE",
                "data": {"userToken": {"token": "<JWT>"}, "email": "<...>"},
            },
            "after_login": "commit setToken, $cookies.set('token', token, {path:'/', expires: now+2h}), redirect ke /classes",
            "sso_note": "Jika akun terintegrasi SSO, login langsung ditolak dengan pesan 'Akun Anda telah terintegrasi dengan SSO'; arahkan ke GET https://api.edlink.id/api/v1.4/sso/login atau authorize sso.sevima.com",
            "tested": False,
            "test_note": "TIDAK diuji — read-only (aturan keamanan). Struktur diekstrak dari bundle store auth.",
        },
        "download_format": {
            "direct_open_with_download_token": "GET https://api.edlink.id/api/v1.4/media/download/<download_token> (window.open, token dari detail media/post)",
            "download_my_own": "POST /api/v1.4/media/download/<mediaId>/owned -> {applicationSystem.code, data.downloadUrl}",
            "download_shared_in_class": "POST /api/v1.4/media/download/<mediaId>/group dengan header x-gid: <groupId> -> {applicationSystem.code, data.downloadUrl}",
            "preview": "GET /api/v1.4/media/preview/<mediaId> ; token: GET /api/v1.4/media/preview/<mediaId>/token",
            "hls": "GET /api/v1.4/media/hls/<hlsBase>",
            "generate_temp_url": "GET/POST? /api/v1.4/generate-temp-url",
            "note": "Endpoint download POST TIDAK dipanggil (read-only). URL final didapat di field data.downloadUrl.",
        },
        "route_groups": named_groups,
        "endpoints": endpoints,
        "candidates": candidates,
        "endpoint_counts": {
            "route_groups": len(named_groups),
            "endpoints": len(endpoints),
            "by_category": {},
        },
    }
    cat_count: dict[str, int] = {}
    for e in endpoints:
        cat_count[e["category"]] = cat_count.get(e["category"], 0) + 1
    js_payload["endpoint_counts"]["by_category"] = cat_count

    js_out = OUT_DIR / "js_extracted_routes.json"
    js_out.write_text(json.dumps(js_payload, indent=1, ensure_ascii=False), encoding="utf-8")
    log(f"      tulis {js_out.relative_to(ROOT)} ({len(endpoints)} endpoint, {len(named_groups)} grup)")

    log("[3/4] Cek edlink_cookies.json & probing read-only ...")
    token, token_src = load_token_from_cookies()
    if args.no_probe or not token:
        status = "skipped_no_probe" if args.no_probe else "pending_no_cookies"
        msg = (
            "Probing dilewati karena --no-probe."
            if args.no_probe
            else f"Probing TIDAK dijalankan: {token_src}. Letakkan cookie 'token' EdLink yang aktif di edlink_cookies.json lalu jalankan ulang skrip."
        )
        disc = {
            "generated_at": now_iso(),
            "status": status,
            "message": msg,
            "cookie_file": str(COOKIES_FILE.relative_to(ROOT)),
            "api_base": cfg.get("full_api_base"),
            "verified": [],
            "probes": [],
            "notes": ["Token tidak pernah dicetak ke log."],
        }
        log(f"      {msg}")
    else:
        log(f"      token ditemukan ({token_src}); menjalankan maks {args.max_probes} probe GET ...")
        disc = step3_probe(token, cfg, args.delay, args.max_probes)
        disc["message"] = "Probing read-only selesai."
        log(f"      status: {disc['status']} (verified: {len(disc.get('verified', []))}, probes: {len(disc.get('probes', []))})")

    disc_out = OUT_DIR / "discovered_endpoints.json"
    disc_out.write_text(json.dumps(disc, indent=1, ensure_ascii=False), encoding="utf-8")
    log(f"      tulis {disc_out.relative_to(ROOT)}")

    # ------------------------------------------------------------------ #
    # Langkah 4 — ringkasan tabel
    # ------------------------------------------------------------------ #
    api_base = cfg.get("full_api_base") or "https://api.edlink.id/api/v1.4"
    print("\n" + "=" * 78)
    print("RINGKASAN AUTO-DISCOVERY ENDPOINT EDLINK")
    print("=" * 78)
    print("\n1) Base URL API & Autentikasi")
    print("   - API base      :", api_base)
    print("   - Auth header   : Authorization: Bearer <token cookie>")
    print("   - Header umum   : Content-type: application/json, X-App-Locale: id, X-Referer: <url halaman>")
    print("   - Header ops.   : x-gmid, x-gid")
    print("   - Cookie        : token (path=/, expires 2 jam setelah login)")
    print("   - HMAC (xsn=1)  : X-Signature = HMAC-SHA256(body + X-Timestamp + X-Nonce, token)")
    print("   - SSO issuer    : https://sso.sevima.com  (client_id:", cfg.get("sso_client_id"), ")")

    print("\n2) Endpoint Login / SSO (dari JS, TIDAK diuji)")
    print(f"   - POST {api_base}/site/login")
    print("       payload keys: username, app_id, email, password, web_reg_id, device(JSON string)")
    print("   - GET  /sso/login  |  SSO authorize: https://sso.sevima.com/sessions/authorize?client_id=...&response_type=code&redirect_uri=...&check=1")
    print("   - POST /logout | /site/forgot-password | /site/reset-password | /password/otp | /password/update")
    print("   - Catatan: login langsung via requests bisa (email+password -> data.userToken.token), tetapi akun yang terintegrasi SSO akan ditolak dan harus lewat sso.sevima.com (OAuth2 authorization code).")

    print("\n3) Endpoint Daftar Kelas (kandidat GET — status verifikasi)")
    class_probe = {p.get("url", ""): p for p in disc.get("probes", [])}
    for path, label in [
        ("/group/academic-lists", "GET_ACADEMIC_LISTS"),
        ("/group/all-lists", "GET_ALL_LISTS"),
        ("/group/me", "GET_OWNED"),
        ("/group/academic", "GET_ACADEMIC"),
    ]:
        full = api_base + path
        p = class_probe.get(full)
        st = p.get("status_code") if p else "BELUM DIUJI"
        print(f"   - GET {path:28s} [{label:16s}] -> {st}")
    print("     (daftar route lengkap grup classes ada di _SYSTEM_AGENT/js_extracted_routes.json)")

    print("\n4) Detail Pertemuan/Materi & Format URL Download File (dari JS)")
    for label, path in [
        ("detail kelas", "/group/detail/{groupId}"),
        ("detail by class", "/group/classdetail/{classId}"),
        ("file kelas", "/group/files/{groupId}"),
        ("daftar pertemuan", "/sections/lists/{groupId}"),
        ("semua section", "/sections/all/{groupId}"),
        ("detail section", "/sections/detail/{sectionId}"),
        ("materi per section", "/learningmaterials/all/{sectionId}"),
        ("detail materi", "/learningmaterials/detail/{materialId}"),
        ("post/feed kelas", "/post/group/{groupId}"),
        ("tugas per kelas", "/assessments/all-by-group-id?groupId={groupId}"),
        ("detail tugas", "/assessments/{assessmentId}"),
    ]:
        print(f"   - GET  {path:52s} ({label})")
    print("   - Download file (butuh POST, TIDAK diuji):")
    print("       POST /media/download/{mediaId}/group   header x-gid: {groupId}  -> data.downloadUrl")
    print("       POST /media/download/{mediaId}/owned   -> data.downloadUrl")
    print("       GET  /media/download/{downloadToken}   (window.open dengan token media)")
    print("       GET  /media/preview/{mediaId}  |  GET /media/preview/{mediaId}/token  |  GET /media/hls/{hlsBase}")
    print(f"   - Format URL absolut: {api_base}<path>")

    print("\n5) Status Langkah 3")
    print("   - status :", disc.get("status"))
    print("   - pesan  :", disc.get("message"))
    print("   - output : _SYSTEM_AGENT/js_extracted_routes.json, _SYSTEM_AGENT/discovered_endpoints.json")
    print("=" * 78)
    return 0 if disc.get("status") != "unauthorized" else 3


if __name__ == "__main__":
    sys.exit(main())
