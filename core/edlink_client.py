#!/usr/bin/env python3
"""EdLink REST API client (100% pure `requests`).

Spesifikasi yang ditiru dari bundle frontend EdLink (lihat `.cache_js/`):

* Base URL            : https://api.edlink.id/api/v1.4
* Login               : POST /site/login (JSON, tanpa HMAC)
* Device              : field `device` berupa JSON *string*:
                        {"secureId": <uuid permanen>, "name", "manufacture",
                         "model", "product", "hardware", "version", "regId"}
* Cookie browser      : `token` (path=/, expires 2 jam setelah login)
* Authorization       : `Bearer <helpers.getToken(cookie_token).token>`
                        helpers.getToken():
                          - JWT dengan claim `username` DAN `appid` -> dipakai apa adanya
                          - selain itu -> encodeToken:
                            token[0:13] + MD5("<APP_ID>" + "<APP_SECRET_KEY>") + token[12:]
* Header umum         : Content-type: application/json, X-App-Locale: id,
                        X-Referer: <URL halaman tanpa query>
* Header opsional     : x-gmid, x-gid (diteruskan bila diberikan pemanggil)
* HMAC (`xsn: 1`)     : hanya bila header request `xsn === "1"` DAN `data != null`
                        (praktis hanya POST/PUT/PATCH ber-body; GET tanpa body tidak ditandatangani):
                          bodyStr   = typeof data === "string" ? data : JSON.stringify(data)
                          timestamp = Date.now()                       (milidetik)
                          nonce     = crypto.randomUUID()              (UUID v4 lowercase)
                          key       = token mentah (cookie `token`, bukan hasil encodeToken)
                          signature = HMAC-SHA256(bodyStr + timestamp + nonce, key) -> hex lowercase
                        Header: X-Signature, X-Timestamp, X-Nonce; header `xsn` dihapus
                        sebelum dikirim.

Keamanan:
* Kredensial hanya dibaca dari `.env` (`EDLINK_IDENTIFIER`, `EDLINK_PASSWORD`) dan
  tidak pernah dicetak / dikembalikan ke pemanggil.
* Token hanya disimpan di `_SYSTEM_AGENT/token_cache.json` (mode 0600) dan tidak
  pernah dicetak ke terminal/log.
* Anti-blokir: `login()` hanya boleh dicoba MAKSIMAL 1 kali per instance client.
  Bila gagal (HTTP 400/401/403/4xx/5xx, `applicationSystem.code != 0`, atau
  `data.status != "ACTIVE"`), langsung raise `EdLinkLoginError` tanpa retry.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
AGENT_DIR = ROOT / "_SYSTEM_AGENT"
TOKEN_CACHE_FILE = AGENT_DIR / "token_cache.json"
JS_ROUTES_FILE = AGENT_DIR / "js_extracted_routes.json"

API_BASE = "https://api.edlink.id/api/v1.4"
APP_ID = "THE-FLASH-EDLINK"
WEB_ORIGIN = "https://edlink.id"
DEFAULT_REFERER = WEB_ORIGIN + "/classes"
LOGIN_REFERER = WEB_ORIGIN + "/login"
DEFAULT_LOCALE = "id"
DEFAULT_TIMEOUT = 30

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Profil perangkat yang dikirim di field `device` (ditiru dari $ua._parsed browser).
DEVICE_PROFILE = {
    "name": "Chrome",
    "manufacture": "Google",
    "model": "Chrome",
    "product": "Chrome",
    "hardware": "Windows",
    "version": "131.0.0.0",
}


class EdLinkError(Exception):
    """Base error EdLink."""


class EdLinkLoginError(EdLinkError):
    """Login gagal — tidak boleh di-retry otomatis."""


class EdLinkAuthError(EdLinkError):
    """Token tidak ada / ditolak server setelah alur login sekali."""


class EdLinkDownloadError(EdLinkError):
    """Gagal mendapatkan URL unduhan atau gagal streaming file media."""


# --------------------------------------------------------------------------- #
# util
# --------------------------------------------------------------------------- #


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_uuid_like(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
        return True
    except Exception:  # noqa: BLE001
        return False


def load_env_credentials() -> tuple[str, str]:
    """Baca EDLINK_IDENTIFIER & EDLINK_PASSWORD dari `.env` tanpa mencetaknya."""
    if not ENV_FILE.exists():
        raise EdLinkError(f"File .env tidak ditemukan di {ENV_FILE}")
    values: dict[str, str] = {}
    for raw_line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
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
    identifier = values.get("EDLINK_IDENTIFIER", "").strip()
    password = values.get("EDLINK_PASSWORD", "")
    if not identifier:
        raise EdLinkError("EDLINK_IDENTIFIER kosong/tidak ditemukan di .env")
    if not password:
        raise EdLinkError("EDLINK_PASSWORD kosong/tidak ditemukan di .env")
    return identifier, password


def load_token_uid_static() -> str | None:
    """MD5(APP_ID + APP_SECRET_KEY) untuk helpers.getToken().encodeToken.

    Diambil dari `_SYSTEM_AGENT/js_extracted_routes.json` (hasil ekstraksi bundle).
    Tidak pernah mencetak nilai secret.
    """
    try:
        data = json.loads(JS_ROUTES_FILE.read_text(encoding="utf-8"))
        cfg = data.get("runtime_config") or {}
        uid = cfg.get("_token_uid_static")
        if isinstance(uid, str) and re.fullmatch(r"[0-9a-fA-F]{32}", uid):
            return uid.lower()
    except Exception:  # noqa: BLE001
        pass
    return None


def _parse_jwt_payload(token: str) -> dict[str, Any] | None:
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload_b64 = parts[1].replace("-", "+").replace("_", "/")
    payload_b64 += "=" * (-len(payload_b64) % 4)
    try:
        parsed = json.loads(base64.b64decode(payload_b64).decode("utf-8", errors="ignore"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001
        return None


def encode_bearer_token(raw_token: str, uid_static: str | None = None) -> str:
    """Tiru helpers.getToken() dari bundle frontend."""
    payload = _parse_jwt_payload(raw_token)
    if (
        isinstance(payload, dict)
        and payload.get("username") is not None
        and payload.get("appid") is not None
    ):
        return raw_token
    if uid_static and len(raw_token) >= 13:
        # encodeToken: token.substring(0, 13) + uid + token.substring(12)
        return raw_token[:13] + uid_static + raw_token[12:]
    return raw_token


def sign_xsn_headers(
    data: Any,
    token_raw: str,
    *,
    timestamp_ms: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Hitung X-Signature/X-Timestamp/X-Nonce persis seperti axios interceptor.

    * `data` boleh string (dipakai apa adanya) atau dict/list (di-JSON.stringify).
    * Timestamp = milidetik epoch (Date.now()).
    * Nonce = UUID v4 lowercase (crypto.randomUUID()).
    * Key = token mentah (cookie token), BUKAN token hasil encodeToken.
    * Output signature = hex lowercase.
    """
    if data is None:
        raise ValueError("X-Signature hanya dibuat bila data != null")
    if isinstance(data, str):
        body_str = data
    else:
        body_str = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    ts = str(int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms))
    nonce = nonce or str(uuid.uuid4())
    message = (body_str + ts + nonce).encode("utf-8")
    sig = hmac.new(token_raw.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return {
        "X-Signature": sig,
        "X-Timestamp": ts,
        "X-Nonce": nonce,
    }


def _dig(obj: Any, *path: str) -> Any:
    cur = obj
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def _sanitize_message(message: str, redact_values: tuple[str, ...] = ()) -> str:
    text = re.sub(r"Bearer\s+[A-Za-z0-9._\-+/=]+", "Bearer <REDACTED>", str(message))
    for val in redact_values:
        if isinstance(val, str) and len(val) >= 3:
            text = text.replace(val, "<REDACTED>")
    return text[:500]


def extract_server_message(
    status_code: int,
    body: Any,
    raw_text: str = "",
    redact_values: tuple[str, ...] = (),
) -> str:
    parts: list[str] = []
    if isinstance(body, dict):
        app = body.get("applicationSystem")
        if isinstance(app, dict):
            if app.get("message"):
                parts.append(str(app["message"]))
            if app.get("code") not in (None, 0):
                parts.append(f"applicationSystem.code={app.get('code')}")
        for path in (
            ("data", "error", "message"),
            ("data", "error", "code"),
            ("data", "message"),
            ("error", "message"),
            ("message",),
        ):
            val = _dig(body, *path)
            if val not in (None, ""):
                sval = str(val)
                if sval not in parts and not any(sval in p for p in parts):
                    parts.append(sval)
    if not parts and raw_text:
        parts.append(re.sub(r"\s+", " ", raw_text).strip()[:300])
    if not parts:
        parts.append("(server tidak mengembalikan pesan error)")
    msg = " | ".join(parts)
    if status_code == 429:
        msg = "Terkena rate limit (HTTP 429). " + msg
    return _sanitize_message(msg, redact_values)


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #


class EdLinkClient:
    """Client REST API EdLink dengan token cache, auto-login 1x, dan HMAC xsn."""

    def __init__(
        self,
        api_base: str = API_BASE,
        locale: str = DEFAULT_LOCALE,
        timeout: int = DEFAULT_TIMEOUT,
        user_agent: str = USER_AGENT,
        token_cache_file: Path | None = None,
        env_file: Path | None = None,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.locale = locale
        self.timeout = timeout
        self.user_agent = user_agent
        self.token_cache_file = Path(token_cache_file) if token_cache_file else TOKEN_CACHE_FILE
        self.env_file = Path(env_file) if env_file else ENV_FILE

        self.session = requests.Session()
        self._uid_static = load_token_uid_static()
        self._cache = self._load_or_init_cache()
        self._token: str | None = self._cache.get("token") or None
        self.auth_source: str | None = "cache" if self._token else None
        self._login_attempted = False
        self._token_from_cache = bool(self._token)
        self.last_login_meta: dict[str, Any] | None = None

    # ------------------------------------------------------------------ #
    # token cache
    # ------------------------------------------------------------------ #

    def _load_or_init_cache(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.token_cache_file.exists():
            try:
                loaded = json.loads(self.token_cache_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:  # noqa: BLE001
                data = {}
        changed = False
        if not _is_uuid_like(data.get("device_id")):
            data["device_id"] = str(uuid.uuid4())
            changed = True
        if "token" not in data:
            data["token"] = None
            changed = True
        if not isinstance(data.get("token"), (str, type(None))):
            data["token"] = None
            changed = True
        if changed:
            data["updated_at"] = _now_iso()
            self._write_cache(data)
        return data

    def _write_cache(self, data: dict[str, Any] | None = None) -> None:
        target = data if data is not None else self._cache
        self.token_cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_cache_file.with_name(self.token_cache_file.name + ".tmp")
        payload = json.dumps(target, indent=1, ensure_ascii=False)
        tmp.write_text(payload, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.token_cache_file)
        try:
            os.chmod(self.token_cache_file, 0o600)
        except OSError:
            pass

    @property
    def device_id(self) -> str:
        return str(self._cache["device_id"])

    @property
    def has_token(self) -> bool:
        return bool(self._token)

    @property
    def token_length(self) -> int:
        return len(self._token) if self._token else 0

    def _save_token(self, token: str, source: str) -> None:
        self._token = token
        self.auth_source = source
        self._cache["token"] = token
        self._cache["updated_at"] = _now_iso()
        self._cache["device_id"] = self.device_id
        self._write_cache()

    def _invalidate_token(self) -> None:
        self._token = None
        self.auth_source = None
        self._token_from_cache = False
        self._cache["token"] = None
        self._cache["updated_at"] = _now_iso()
        self._write_cache()

    # ------------------------------------------------------------------ #
    # headers
    # ------------------------------------------------------------------ #

    def _bearer(self, token_raw: str) -> str:
        return encode_bearer_token(token_raw, self._uid_static)

    def _base_headers(self, referer: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "X-App-Locale": self.locale,
            "X-Referer": referer,
            "User-Agent": self.user_agent,
            "Origin": WEB_ORIGIN,
            "Referer": referer,
        }

    # ------------------------------------------------------------------ #
    # login (maksimal 1x, tanpa retry)
    # ------------------------------------------------------------------ #

    def login(self) -> dict[str, Any]:
        """POST /site/login sekali. Gagal = raise tanpa retry.

        Mengembalikan metadata aman (tanpa token/kredensial).
        """
        if self._login_attempted:
            raise EdLinkLoginError(
                "login() sudah dicoba sekali pada client ini — retry diblokir (anti-blokir)."
            )
        self._login_attempted = True

        try:
            identifier, password = self._load_env_from(self.env_file)
        except EdLinkError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise EdLinkLoginError(
                f"Gagal membaca kredensial dari .env: {type(exc).__name__}"
            ) from None

        redact = (identifier, password)
        is_email = "@" in identifier

        device_json = json.dumps(
            {
                "secureId": self.device_id,
                "name": DEVICE_PROFILE["name"],
                "manufacture": DEVICE_PROFILE["manufacture"],
                "model": DEVICE_PROFILE["model"],
                "product": DEVICE_PROFILE["product"],
                "hardware": DEVICE_PROFILE["hardware"],
                "version": DEVICE_PROFILE["version"],
                "regId": None,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
        payload = {
            "username": "",
            "app_id": "",
            "email": identifier if is_email else "",
            "password": password,
            "web_reg_id": None,
            "device": device_json,
        }
        if not is_email:
            # Jalur default edlink.id adalah login email; identifier tanpa '@'
            # tetap dikirim di email agar tetap 1 request (tidak ada percobaan kedua).
            payload["email"] = identifier
            payload["username"] = identifier

        body_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        url = self.api_base + "/site/login"
        headers = self._base_headers(LOGIN_REFERER)
        # Pastikan tidak ada Authorization tersisa dari cache (login tidak memakai token).
        self.session.cookies.clear()

        try:
            resp = self.session.post(
                url,
                data=body_bytes,
                headers=headers,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise EdLinkLoginError(
                f"Login gagal: koneksi error ({type(exc).__name__}); tidak di-retry."
            ) from None

        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            body = None

        status_code = resp.status_code
        app_sys = body.get("applicationSystem") if isinstance(body, dict) else None
        app_code = app_sys.get("code") if isinstance(app_sys, dict) else None
        data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}

        if status_code != 200:
            msg = extract_server_message(status_code, body, resp.text, redact)
            raise EdLinkLoginError(f"Login gagal (HTTP {status_code}, tidak di-retry): {msg}")

        if not isinstance(body, dict):
            raise EdLinkLoginError(
                "Login gagal: respons bukan JSON valid; tidak di-retry."
            )

        if app_code != 0:
            msg = extract_server_message(status_code, body, resp.text, redact)
            if "SSO" in msg.upper():
                msg += " (akun wajib SSO; auto-login tidak dicoba ulang)"
            raise EdLinkLoginError(
                f"Login gagal (applicationSystem.code={app_code}, tidak di-retry): {msg}"
            )

        status_val = data.get("status") or body.get("status")
        if status_val != "ACTIVE":
            msg = extract_server_message(status_code, body, resp.text, redact)
            raise EdLinkLoginError(
                f"Login tidak aktif (status={status_val!r}, tidak di-retry): {msg}"
            )

        user_token = data.get("userToken")
        token = None
        if isinstance(user_token, dict) and isinstance(user_token.get("token"), str):
            token = user_token["token"].strip() or None
        if not token:
            raise EdLinkLoginError(
                "Login gagal: respons sukses tetapi data.userToken.token tidak ada; tidak di-retry."
            )

        self._save_token(token, "login")
        self._token_from_cache = False
        meta = {
            "tested": True,
            "result": "success",
            "http_status": status_code,
            "application_system": {
                "code": app_code,
                "message": (app_sys or {}).get("message") if isinstance(app_sys, dict) else None,
            },
            "account_status": status_val,
            "token_saved": True,
            "token_length": len(token),
            "request": {
                "method": "POST",
                "path": "/site/login",
                "payload_keys": list(payload.keys()),
                "email_field_used": bool(payload.get("email")),
                "username_field_used": bool(payload.get("username")),
                "app_id": payload.get("app_id"),
                "web_reg_id": payload.get("web_reg_id"),
                "device_json_keys": list(json.loads(device_json).keys()),
                "hmac_required": False,
            },
        }
        self.last_login_meta = meta
        return meta

    @staticmethod
    def _load_env_from(path: Path) -> tuple[str, str]:
        if not path.exists():
            raise EdLinkError(f"File .env tidak ditemukan di {path}")
        values: dict[str, str] = {}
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
        ident = values.get("EDLINK_IDENTIFIER", "").strip()
        pwd = values.get("EDLINK_PASSWORD", "")
        if not ident or not pwd:
            raise EdLinkError("EDLINK_IDENTIFIER / EDLINK_PASSWORD kosong di .env")
        return ident, pwd

    # ------------------------------------------------------------------ #
    # HTTP inti
    # ------------------------------------------------------------------ #

    def _send(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        use_auth: bool = True,
        xsn: bool = False,
        referer: str = DEFAULT_REFERER,
        timeout: int | None = None,
    ) -> requests.Response:
        url = (
            path_or_url
            if path_or_url.startswith(("http://", "https://"))
            else self.api_base + path_or_url
        )
        req_headers = self._base_headers(referer)
        token_raw = self._token if use_auth else None

        if token_raw:
            req_headers["Authorization"] = "Bearer " + self._bearer(token_raw)
            if xsn and data is not None:
                # Persis interceptor: hanya bila xsn == "1" DAN data != null
                req_headers.update(sign_xsn_headers(data, token_raw))

        if headers:
            for k, v in headers.items():
                if v is None:
                    continue
                if k.lower() == "xsn":
                    # xsn tidak dikirim ke server; hanya penanda hitung HMAC
                    if str(v) == "1" and token_raw and data is not None and "X-Signature" not in req_headers:
                        req_headers.update(sign_xsn_headers(data, token_raw))
                    continue
                req_headers[k] = str(v)

        body: bytes | None = None
        if data is not None:
            if isinstance(data, bytes):
                body = data
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        clean_params = None
        if params:
            clean_params = {k: v for k, v in params.items() if v is not None}

        return self.session.request(
            method.upper(),
            url,
            params=clean_params,
            data=body,
            headers=req_headers,
            timeout=timeout or self.timeout,
            allow_redirects=False,
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        xsn: bool = False,
        referer: str = DEFAULT_REFERER,
        timeout: int | None = None,
    ) -> requests.Response:
        """Request ber-autentikasi; token cache dipakai dulu, login 1x bila kosong/401."""
        method_u = method.upper()
        if not self._token:
            self.login()
        resp = self._send(
            method_u,
            path,
            params=params,
            data=data,
            headers=headers,
            use_auth=True,
            xsn=xsn,
            referer=referer,
            timeout=timeout,
        )
        if resp.status_code == 401 and self._token_from_cache and not self._login_attempted:
            # Token cache kedaluwarsa/ditolak -> buang lalu login tepat 1 kali.
            self._invalidate_token()
            self.login()
            resp = self._send(
                method_u,
                path,
                params=params,
                data=data,
                headers=headers,
                use_auth=True,
                xsn=xsn,
                referer=referer,
                timeout=timeout,
            )
            if resp.status_code == 401:
                raise EdLinkAuthError(
                    "HTTP 401 setelah login ulang sekali; dihentikan tanpa retry."
                )
            return resp
        if resp.status_code == 401:
            raise EdLinkAuthError(
                "HTTP 401: token ditolak server; login tidak diulang (sudah 1x)."
            )
        return resp

    def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        xsn: bool = False,
        referer: str = DEFAULT_REFERER,
        timeout: int | None = None,
    ) -> requests.Response:
        """GET ber-autentikasi. (xsn tanpa data tidak menghasilkan X-Signature.)"""
        return self.request(
            "GET",
            path,
            params=params,
            headers=headers,
            xsn=xsn,
            referer=referer,
            timeout=timeout,
        )

    def post(
        self,
        path: str,
        *,
        data: Any = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        xsn: bool = False,
        referer: str = DEFAULT_REFERER,
        timeout: int | None = None,
    ) -> requests.Response:
        """POST ber-autentikasi (tidak dipakai untuk login; login punya metode sendiri)."""
        return self.request(
            "POST",
            path,
            params=params,
            data=data,
            headers=headers,
            xsn=xsn,
            referer=referer,
            timeout=timeout,
        )

    # ------------------------------------------------------------------ #
    # download media 2 langkah
    # ------------------------------------------------------------------ #
    # Detail endpoint (dari bundle `.cache_js/70660e6.unpacked.js`):
    #   Langkah 1: POST /media/download/{mediaId}/group
    #              header `x-gid: <groupId>`, TANPA body (data undefined),
    #              TANPA `xsn: 1` / X-Signature. Respons: data.downloadUrl.
    #   Langkah 2: GET <downloadUrl> (browser memakai window.open), streaming.
    #   (Jalur file milik sendiri: POST /media/download/{mediaId}/owned.)
    # ------------------------------------------------------------------ #

    def _absolute_download_url(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https"):
            return url
        base = urlsplit(self.api_base)
        if url.startswith("/"):
            return f"{base.scheme}://{base.netloc}{url}"
        return self.api_base.rstrip("/") + "/" + url.lstrip("/")

    @staticmethod
    def _is_edlink_host(url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return host == "edlink.id" or host.endswith(".edlink.id")

    def get_group_download_url(self, media_id: int | str, group_id: int | str) -> str:
        """Langkah 1: minta URL unduhan media kelas (POST + header x-gid)."""
        if not self._token:
            self.login()
        resp = self.post(
            f"/media/download/{media_id}/group",
            data=None,
            headers={"x-gid": str(group_id)},
        )
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            body = None
        redact = (self._token or "",)
        app_sys = body.get("applicationSystem") if isinstance(body, dict) else None
        app_code = app_sys.get("code") if isinstance(app_sys, dict) else None
        if resp.status_code != 200:
            msg = extract_server_message(resp.status_code, body, resp.text, redact)
            raise EdLinkDownloadError(
                f"Gagal meminta URL unduh media {media_id} (HTTP {resp.status_code}): {msg}"
            )
        if not isinstance(body, dict) or app_code != 0:
            msg = extract_server_message(resp.status_code, body, resp.text, redact)
            raise EdLinkDownloadError(
                f"Gagal meminta URL unduh media {media_id} (applicationSystem.code={app_code}): {msg}"
            )
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        download_url = data.get("downloadUrl")
        if not isinstance(download_url, str) or not download_url.strip():
            raise EdLinkDownloadError(
                f"Respons unduh media {media_id} tidak memuat field data.downloadUrl."
            )
        return download_url.strip()

    def open_download_stream(self, download_url: str) -> requests.Response:
        """Langkah 2: GET URL unduhan dengan streaming.

        URL API EdLink butuh auth; URL host lain (mis. CDN presigned) dikirim
        tanpa Authorization/Cookie.
        """
        abs_url = self._absolute_download_url(download_url)
        headers = {
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "User-Agent": self.user_agent,
            "Referer": WEB_ORIGIN + "/classes",
        }
        cookies = None
        if self._is_edlink_host(abs_url):
            if not self._token:
                self.login()
            token_raw = self._token or ""
            headers["Authorization"] = "Bearer " + self._bearer(token_raw)
            cookies = {"token": token_raw}
        return self.session.get(
            abs_url,
            headers=headers,
            cookies=cookies,
            stream=True,
            timeout=self.timeout,
            allow_redirects=True,
        )

    def download_media_file(
        self,
        media_id: int | str,
        group_id: int | str,
        dest_path: Path | str,
        *,
        media_size: int | str | None = None,
        progress_cb: Callable[[int, int], None] | None = None,
        chunk_size: int = 64 * 1024,
        between_delay: float | Callable[[], float] | None = None,
    ) -> dict[str, Any]:
        """Unduh media 2 langkah ke `dest_path` lewat file sementara `.part`.

        Mengembalikan dict {"path", "bytes", "total"} tanpa pernah mencetak token.
        File `.part` dihapus bila gagal; rename atomik hanya setelah sukses.
        """
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass

        download_url = self.get_group_download_url(media_id, group_id)
        if between_delay is not None:
            delay = between_delay() if callable(between_delay) else between_delay
            if delay and float(delay) > 0:
                time.sleep(float(delay))

        try:
            try:
                expected_size = int(media_size) if media_size not in (None, "") else 0
            except (TypeError, ValueError):
                expected_size = 0

            resp = self.open_download_stream(download_url)
            try:
                if resp.status_code != 200:
                    try:
                        raw = resp.raw.read(1500, decode_content=True)
                    except Exception:  # noqa: BLE001
                        raw = b""
                    raw_text = (raw or b"").decode("utf-8", errors="replace")
                    try:
                        body = resp.json() if not raw_text else json.loads(raw_text)
                    except Exception:  # noqa: BLE001
                        body = None
                    msg = extract_server_message(
                        resp.status_code, body, raw_text, (self._token or "",)
                    )
                    raise EdLinkDownloadError(
                        f"Gagal mengunduh media {media_id} (HTTP {resp.status_code}): {msg}"
                    )

                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    raw = resp.raw.read(4000, decode_content=True) or b""
                    raw_text = raw.decode("utf-8", errors="replace")
                    try:
                        body = json.loads(raw_text)
                    except Exception:  # noqa: BLE001
                        body = None
                    msg = extract_server_message(200, body, raw_text, (self._token or "",))
                    raise EdLinkDownloadError(
                        f"Server membalas JSON saat mengunduh media {media_id}: {msg}"
                    )

                total = 0
                try:
                    total = int(resp.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    total = 0
                if total <= 0:
                    total = expected_size

                written = 0
                with part.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=chunk_size):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        written += len(chunk)
                        if progress_cb:
                            progress_cb(written, total)
                    try:
                        fh.flush()
                        os.fsync(fh.fileno())
                    except OSError:
                        pass

                if written == 0:
                    raise EdLinkDownloadError(
                        f"Unduhan media {media_id} kosong (0 byte); file tidak disimpan."
                    )
                os.replace(part, dest)
                try:
                    os.chmod(dest, 0o644)
                except OSError:
                    pass
                return {"path": str(dest), "bytes": written, "total": total}
            except EdLinkError:
                raise
            except requests.RequestException as exc:
                raise EdLinkDownloadError(
                    f"Koneksi terputus saat mengunduh media {media_id}: {type(exc).__name__}"
                ) from None
            except OSError as exc:
                raise EdLinkDownloadError(
                    f"Gagal menulis file media {media_id}: {type(exc).__name__}"
                ) from None
            finally:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception:
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            raise
