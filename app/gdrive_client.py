"""Pure-Python Google OAuth 2.0 (PKCE) & Google Drive REST API v3 client (stdlib only)."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import mimetypes
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

FOLDER_MIME = "application/vnd.google-apps.folder"
OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
OAUTH_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
OAUTH_SCOPES = (
    "https://www.googleapis.com/auth/drive "
    "https://www.googleapis.com/auth/userinfo.email"
)


class GDriveAuthExpiredError(RuntimeError):
    """Raised when Google OAuth refresh token or access token is expired/revoked."""


def _is_network_transport_error(exc: BaseException) -> bool:
    if isinstance(exc, (urllib.error.HTTPError, GDriveAuthExpiredError)):
        return False
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


def parse_client_secret_json(raw: dict[str, Any]) -> tuple[str, str]:
    """Parse Google Cloud OAuth JSON ('installed', 'web', or flat dict) into (client_id, client_secret)."""
    if not isinstance(raw, dict):
        raise ValueError("올바른 JSON 형식이 아닙니다.")
    section = raw.get("installed") or raw.get("web") or raw
    if not isinstance(section, dict):
        raise ValueError("OAuth 클라이언트 정보를 찾을 수 없습니다.")
    client_id = str(section.get("client_id") or "").strip()
    client_secret = str(section.get("client_secret") or "").strip()
    if not client_id:
        raise ValueError("client_id 값이 비어 있습니다.")
    return client_id, client_secret


def build_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE (code_verifier, S256 code_challenge)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _q_escape(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace("'", "\\'")


def _fallback_client_secret_paths() -> list[Path]:
    paths: list[Path] = []
    if getattr(sys, "frozen", False):
        paths.append(Path(sys.executable).resolve().parent / "client_secret.json")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            paths.append(Path(meipass).resolve() / "client_secret.json")
    paths.append(Path(__file__).resolve().parent.parent / "client_secret.json")
    return paths


class GDriveAuthStore:
    """Stores OAuth client credentials and user tokens (disk or ephemeral memory for public PC)."""

    def __init__(self, global_dir: Path, *, ephemeral: bool = False) -> None:
        self.global_dir = Path(global_dir).resolve()
        self.client_path = self.global_dir / "gdrive_oauth_client.json"
        self.token_path = self.global_dir / "gdrive_token.json"
        self.pending_oauth_path = self.global_dir / "gdrive_pending_oauth.json"
        self.ephemeral = bool(ephemeral)
        self._public_pc_mode = bool(ephemeral)
        self._memory_token: dict[str, Any] | None = None
        self._lock = threading.RLock()

    def _read_client_dict(self) -> dict[str, Any] | None:
        if self.client_path.is_file():
            try:
                data = json.loads(self.client_path.read_text(encoding="utf-8"))
                cid, csec = parse_client_secret_json(data)
                return {"client_id": cid, "client_secret": csec}
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        for fb in _fallback_client_secret_paths():
            if fb.is_file():
                try:
                    data = json.loads(fb.read_text(encoding="utf-8"))
                    cid, csec = parse_client_secret_json(data)
                    return {"client_id": cid, "client_secret": csec}
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
        return None

    def has_client(self) -> bool:
        with self._lock:
            return self._read_client_dict() is not None

    def get_client(self) -> tuple[str, str]:
        with self._lock:
            info = self._read_client_dict()
            if info is None:
                raise RuntimeError(
                    "Google OAuth 클라이언트 ID가 등록되지 않았습니다. "
                    "Google Cloud에서 발급한 client_secret.json을 불러오거나 Client ID를 저장하세요."
                )
            return str(info["client_id"]), str(info["client_secret"])

    def save_client(self, client_id: str, client_secret: str = "") -> dict[str, Any]:
        clean_id = str(client_id or "").strip()
        clean_secret = str(client_secret or "").strip()
        if not clean_id:
            raise ValueError("Google OAuth Client ID를 입력하세요.")
        with self._lock:
            self.global_dir.mkdir(parents=True, exist_ok=True)
            payload = {"client_id": clean_id, "client_secret": clean_secret}
            self.client_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            try:
                os.chmod(self.client_path, 0o600)
            except OSError:
                pass
            return payload

    def import_client_json(self, json_path: Path) -> dict[str, Any]:
        src = Path(json_path).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"파일을 찾을 수 없습니다: {src}")
        raw = json.loads(src.read_text(encoding="utf-8"))
        cid, csec = parse_client_secret_json(raw)
        return self.save_client(cid, csec)

    def get_token(self) -> dict[str, Any] | None:
        with self._lock:
            if self._memory_token is not None:
                return dict(self._memory_token)
            if self.ephemeral or self._public_pc_mode:
                return None
            if not self.token_path.is_file():
                return None
            try:
                data = json.loads(self.token_path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else None
            except (OSError, json.JSONDecodeError):
                return None

    def save_token(self, token_dict: dict[str, Any], *, public_pc_mode: bool = False) -> dict[str, Any]:
        with self._lock:
            copy_tok = dict(token_dict)
            self._public_pc_mode = bool(self.ephemeral or public_pc_mode)
            copy_tok["public_pc_mode"] = self._public_pc_mode
            self._memory_token = copy_tok
            if self.ephemeral or self._public_pc_mode:
                try:
                    self.token_path.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                self.global_dir.mkdir(parents=True, exist_ok=True)
                self.token_path.write_text(json.dumps(copy_tok, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                try:
                    os.chmod(self.token_path, 0o600)
                except OSError:
                    pass
            self.clear_pending_oauth()
            return dict(copy_tok)

    def clear_token(self) -> None:
        with self._lock:
            self._memory_token = None
            self._public_pc_mode = bool(self.ephemeral)
            try:
                self.token_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.clear_pending_oauth()

    def save_pending_oauth(self, pending: dict[str, Any]) -> None:
        with self._lock:
            if self.ephemeral:
                return
            self.global_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.pending_oauth_path.with_name(f"{self.pending_oauth_path.name}.tmp_{os.getpid()}")
            try:
                tmp_path.write_text(json.dumps(dict(pending), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp_path, self.pending_oauth_path)
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def load_pending_oauth(self, *, max_age_sec: float = 180.0) -> dict[str, Any] | None:
        with self._lock:
            if self.ephemeral or not self.pending_oauth_path.is_file():
                return None
            try:
                data = json.loads(self.pending_oauth_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self.clear_pending_oauth()
                return None
            if not isinstance(data, dict):
                self.clear_pending_oauth()
                return None
            if not (data.get("code") and data.get("verifier") and data.get("redirect_uri")):
                self.clear_pending_oauth()
                return None
            created_at = float(data.get("created_at") or 0.0)
            if (time.time() - created_at) >= float(max_age_sec):
                self.clear_pending_oauth()
                return None
            return dict(data)

    def clear_pending_oauth(self) -> None:
        with self._lock:
            try:
                self.pending_oauth_path.unlink(missing_ok=True)
            except OSError:
                pass

    def is_signed_in(self) -> bool:
        tok = self.get_token()
        return bool(tok and (tok.get("refresh_token") or tok.get("access_token")))

    def is_public_pc_mode(self) -> bool:
        with self._lock:
            return bool(self._public_pc_mode or self.ephemeral)


class GDriveClient:
    """Stdlib-only Google Drive REST API v3 client backed by GDriveAuthStore."""

    def __init__(
        self,
        auth_store: GDriveAuthStore,
        *,
        http_opener: Callable[..., Any] | None = None,
        browser_opener: Callable[[str], Any] | None = None,
        return_deep_link: str = "",
    ) -> None:
        self.auth_store = auth_store
        self._http_opener = http_opener or urllib.request.urlopen
        self._browser_opener = browser_opener or webbrowser.open
        self._return_deep_link = str(return_deep_link or "").strip()
        self._token_lock = threading.RLock()
        self._folder_cache: dict[tuple[str, ...], str] = {}
        self._pending_oauth: dict[str, Any] | None = None
        self._manual_oauth: dict[str, Any] | None = None
        self._pending_exchange_in_progress: bool = False
        self._last_login_error: str = ""
        self._active_login_cancel: threading.Event | None = None

    def _has_fresh_pending_oauth(self) -> bool:
        with self._token_lock:
            pending = self._pending_oauth
            if not pending:
                pending = self.auth_store.load_pending_oauth(max_age_sec=180.0)
                self._pending_oauth = pending
            if not pending:
                return False
            created_at = float(pending.get("created_at") or 0.0)
            if (time.time() - created_at) < 180.0:
                return True
            self._pending_oauth = None
            self.auth_store.clear_pending_oauth()
            return False

    def status_info(self) -> dict[str, Any]:
        tok = self.auth_store.get_token() or {}
        oauth_ok = self.auth_store.has_client()
        signed_in = self.auth_store.is_signed_in()
        return {
            "oauth_configured": oauth_ok,
            "signed_in": signed_in,
            "available": oauth_ok and signed_in,
            "email": str(tok.get("email") or ""),
            "public_pc_mode": self.auth_store.is_public_pc_mode(),
            "pending_login": self._has_fresh_pending_oauth(),
            "last_login_error": str(self._last_login_error or ""),
        }

    def _http_call(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> bytes:
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with self._http_opener(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            lower = body.lower()
            if exc.code == 401 or "invalid_grant" in lower or "invalid credentials" in lower:
                raise GDriveAuthExpiredError(f"Google Drive 인증이 만료되었습니다 (HTTP {exc.code}).") from exc
            raise RuntimeError(f"Google API 오류 (HTTP {exc.code}): {body[:280]}") from exc

    def _form_post(self, url: str, params: dict[str, str], timeout: float = 30.0) -> dict[str, Any]:
        encoded = urllib.parse.urlencode(params).encode("utf-8")
        try:
            raw = self._http_call(
                url,
                method="POST",
                data=encoded,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=timeout,
            )
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if "invalid_grant" in body.lower() or exc.code in (400, 401):
                raise GDriveAuthExpiredError(f"Google 토큰 갱신 실패: {body[:200]}") from exc
            raise RuntimeError(f"OAuth 요청 실패 (HTTP {exc.code}): {body[:200]}") from exc

    def _refresh_access_token(self) -> str:
        with self._token_lock:
            tok = self.auth_store.get_token()
            if not tok:
                raise GDriveAuthExpiredError("Google 계정 로그인이 필요합니다.")
            refresh_tok = str(tok.get("refresh_token") or "").strip()
            if not refresh_tok:
                raise GDriveAuthExpiredError("재로그인이 필요합니다 (refresh_token 없음).")
            client_id, client_secret = self.auth_store.get_client()
            params = {
                "client_id": client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
            }
            if client_secret:
                params["client_secret"] = client_secret
            res = self._form_post(OAUTH_TOKEN_URL, params, timeout=30.0)
            access = str(res.get("access_token") or "").strip()
            if not access:
                raise GDriveAuthExpiredError("Google 액세스 토큰을 갱신하지 못했습니다.")
            expires_in = int(res.get("expires_in") or 3500)
            tok["access_token"] = access
            tok["expires_at"] = time.time() + expires_in
            if res.get("refresh_token"):
                tok["refresh_token"] = str(res["refresh_token"])
            self.auth_store.save_token(tok, public_pc_mode=self.auth_store.is_public_pc_mode())
            return access

    def _get_valid_access_token(self, *, force_refresh: bool = False) -> str:
        with self._token_lock:
            tok = self.auth_store.get_token()
            if not tok:
                raise GDriveAuthExpiredError("Google 계정 로그인이 필요합니다.")
            if not force_refresh:
                access = str(tok.get("access_token") or "").strip()
                expires_at = float(tok.get("expires_at") or 0.0)
                if access and expires_at > (time.time() + 60.0):
                    return access
            return self._refresh_access_token()

    def _api_request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> bytes:
        token = self._get_valid_access_token(force_refresh=False)
        req_headers = dict(headers or {})
        req_headers["Authorization"] = f"Bearer {token}"
        try:
            return self._http_call(url, method=method, data=data, headers=req_headers, timeout=timeout)
        except GDriveAuthExpiredError:
            token = self._get_valid_access_token(force_refresh=True)
            req_headers["Authorization"] = f"Bearer {token}"
            return self._http_call(url, method=method, data=data, headers=req_headers, timeout=timeout)

    def _exchange_authorization_code(
        self,
        code: str,
        verifier: str,
        redirect_uri: str,
        *,
        public_pc_mode: bool = False,
        retry_count: int = 2,
        retry_delay: float = 0.5,
    ) -> dict[str, Any]:
        client_id, client_secret = self.auth_store.get_client()
        token_params = {
            "client_id": client_id,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
        if client_secret:
            token_params["client_secret"] = client_secret

        attempts = max(1, int(retry_count))
        tok_res: dict[str, Any] = {}
        last_exc: Exception | None = None
        for idx in range(attempts):
            try:
                tok_res = self._form_post(OAUTH_TOKEN_URL, token_params, timeout=25.0)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if _is_network_transport_error(exc) and idx + 1 < attempts:
                    time.sleep(retry_delay)
                    continue
                raise
        if last_exc is not None:
            raise last_exc

        access = str(tok_res.get("access_token") or "").strip()
        if not access:
            raise RuntimeError("Google 액세스 토큰을 받지 못했습니다.")
        email = ""
        try:
            u_raw = self._http_call(USERINFO_URL, headers={"Authorization": f"Bearer {access}"}, timeout=15.0)
            email = str(json.loads(u_raw.decode("utf-8", errors="replace")).get("email") or "")
        except Exception:
            pass
        saved = self.auth_store.save_token(
            {
                "access_token": access,
                "refresh_token": str(tok_res.get("refresh_token") or ""),
                "expires_at": time.time() + int(tok_res.get("expires_in") or 3500),
                "email": email,
            },
            public_pc_mode=public_pc_mode,
        )
        with self._token_lock:
            self._folder_cache.clear()
            self._pending_oauth = None
            self.auth_store.clear_pending_oauth()
            self._last_login_error = ""
        return {"ok": True, "email": saved.get("email", ""), "public_pc_mode": bool(saved.get("public_pc_mode"))}

    def complete_pending_login(self, *, retry_delay: float = 0.5) -> dict[str, Any]:
        """Finish a deferred OAuth code exchange once the app returns to the foreground."""
        with self._token_lock:
            if self.auth_store.is_signed_in():
                self._pending_oauth = None
                self.auth_store.clear_pending_oauth()
                self._last_login_error = ""
                return {
                    "ok": True,
                    "already_signed_in": True,
                    "completed": False,
                    "pending": False,
                    "email": str((self.auth_store.get_token() or {}).get("email") or ""),
                }
            if self._pending_exchange_in_progress:
                return {
                    "ok": True,
                    "completed": False,
                    "pending": True,
                }
            if not self._has_fresh_pending_oauth() or not self._pending_oauth:
                return {
                    "ok": True,
                    "completed": False,
                    "pending": False,
                    "last_login_error": str(self._last_login_error or ""),
                }
            pending = dict(self._pending_oauth)
            self._pending_exchange_in_progress = True

        try:
            res = self._exchange_authorization_code(
                str(pending["code"]),
                str(pending["verifier"]),
                str(pending["redirect_uri"]),
                public_pc_mode=bool(pending.get("public_pc_mode")),
                retry_count=2,
                retry_delay=retry_delay,
            )
            return {**res, "completed": True, "pending": False}
        except Exception as exc:
            if _is_network_transport_error(exc):
                with self._token_lock:
                    still_fresh = self._has_fresh_pending_oauth()
                    self._last_login_error = f"네트워크 연결 대기 중: {exc}"
                    err_msg = self._last_login_error
                return {
                    "ok": False,
                    "completed": False,
                    "pending": still_fresh,
                    "error": err_msg,
                }
            with self._token_lock:
                self._pending_oauth = None
                self.auth_store.clear_pending_oauth()
                self._last_login_error = str(exc)
                err_msg = self._last_login_error
            return {
                "ok": False,
                "completed": False,
                "pending": False,
                "error": err_msg,
            }
        finally:
            with self._token_lock:
                self._pending_exchange_in_progress = False

    def interactive_login(
        self,
        *,
        public_pc_mode: bool = False,
        timeout: float = 180.0,
        retry_delay: float = 0.5,
    ) -> dict[str, Any]:
        """Run OAuth 2.0 PKCE login via system browser and threaded loopback HTTP callback."""
        self.auth_store.get_client()
        verifier, challenge = build_pkce_pair()
        expected_state = secrets.token_urlsafe(24)
        client_id, _ = self.auth_store.get_client()
        outcome: dict[str, Any] = {}
        done_event = threading.Event()
        cancel_event = threading.Event()
        cb_lock = threading.Lock()
        handled = [False]

        with self._token_lock:
            prev_cancel = self._active_login_cancel
            if prev_cancel is not None:
                prev_cancel.set()
            self._active_login_cancel = cancel_event
            self._pending_oauth = None
            self.auth_store.clear_pending_oauth()
            self._last_login_error = ""

        class _CallbackServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        redirect_uri_holder = [""]
        client_ref = self

        def _return_markup(status_tag: str, *, auto_redirect: bool) -> str:
            if not client_ref._return_deep_link:
                return ""
            deep_url = f"{client_ref._return_deep_link}?status={urllib.parse.quote(status_tag)}"
            redirect_script = (
                f"<script>setTimeout(function(){{ window.location.href = {json.dumps(deep_url)}; }}, 150);</script>"
                "<p style='font-size:13px;color:#666;'>자동으로 이동하지 않으면 위 버튼을 눌러 주세요.</p>"
                if auto_redirect
                else ""
            )
            return (
                "<p style='margin:24px 0;'>"
                f"<a href='{html.escape(deep_url, quote=True)}' "
                "style='display:inline-block;padding:14px 26px;background:#e06c88;color:#ffffff;"
                "text-decoration:none;border-radius:12px;font-size:16px;font-weight:700;'>"
                "BookWorkshop으로 돌아가기</a></p>"
                f"{redirect_script}"
            )

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_html(self, status_code: int, inner_html: str) -> None:
                body = (
                    "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
                    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                    "<title>BookWorkshop Google 로그인</title></head>"
                    "<body style='font-family:sans-serif;padding:36px 20px;text-align:center;line-height:1.6;'>"
                    f"{inner_html}</body></html>"
                ).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                with cb_lock:
                    if handled[0]:
                        already_msg = (
                            "<h2>처리 중이거나 완료되었습니다</h2>"
                            "<p>이 브라우저 창을 닫고 BookWorkshop으로 돌아가세요.</p>"
                            + _return_markup("ok", auto_redirect=True)
                        )
                        self._send_html(200, already_msg)
                        return
                    handled[0] = True

                raw_error = str(params["error"][0]) if params.get("error") else ""
                got_state = params.get("state", [""])[0]
                code = str(params["code"][0]) if params.get("code") else ""

                if raw_error:
                    err_msg = f"Google 로그인 거부 또는 오류: {raw_error}"
                    with client_ref._token_lock:
                        client_ref._last_login_error = err_msg
                    outcome["error"] = err_msg
                    inner = (
                        "<h2>Google 로그인 실패</h2>"
                        f"<pre style='white-space:pre-wrap;word-break:break-word;background:#f5f5f5;padding:12px;border-radius:8px;text-align:left;'>{html.escape(err_msg)}</pre>"
                        "<p>이 브라우저 창을 닫고 BookWorkshop에서 다시 시도해 주세요.</p>"
                        + _return_markup("error", auto_redirect=False)
                    )
                    self._send_html(200, inner)
                    done_event.set()
                    return

                if got_state != expected_state:
                    err_msg = "Google 로그인 거부 또는 오류: state_mismatch"
                    with client_ref._token_lock:
                        client_ref._last_login_error = err_msg
                    outcome["error"] = err_msg
                    inner = (
                        "<h2>Google 로그인 실패</h2>"
                        f"<pre style='white-space:pre-wrap;word-break:break-word;background:#f5f5f5;padding:12px;border-radius:8px;text-align:left;'>{html.escape(err_msg)}</pre>"
                        "<p>이 브라우저 창을 닫고 BookWorkshop에서 다시 시도해 주세요.</p>"
                        + _return_markup("error", auto_redirect=False)
                    )
                    self._send_html(200, inner)
                    done_event.set()
                    return

                if not code:
                    err_msg = "Google 로그인 거부 또는 오류: missing_code"
                    with client_ref._token_lock:
                        client_ref._last_login_error = err_msg
                    outcome["error"] = err_msg
                    inner = (
                        "<h2>Google 로그인 실패</h2>"
                        f"<pre style='white-space:pre-wrap;word-break:break-word;background:#f5f5f5;padding:12px;border-radius:8px;text-align:left;'>{html.escape(err_msg)}</pre>"
                        "<p>이 브라우저 창을 닫고 BookWorkshop에서 다시 시도해 주세요.</p>"
                        + _return_markup("error", auto_redirect=False)
                    )
                    self._send_html(200, inner)
                    done_event.set()
                    return

                try:
                    res = client_ref._exchange_authorization_code(
                        code,
                        verifier,
                        redirect_uri_holder[0],
                        public_pc_mode=public_pc_mode,
                        retry_count=2,
                        retry_delay=retry_delay,
                    )
                    outcome["result"] = res
                    email_txt = f"<p>연결된 계정: <strong>{html.escape(str(res.get('email')))}</strong></p>" if res.get("email") else ""
                    inner = (
                        "<h2>✓ Google 로그인이 완료되었습니다</h2>"
                        f"{email_txt}"
                        "<p>이 브라우저 창을 닫고 BookWorkshop으로 돌아가세요.</p>"
                        + _return_markup("ok", auto_redirect=True)
                    )
                except Exception as exc:
                    if _is_network_transport_error(exc):
                        pending_payload = {
                            "code": code,
                            "verifier": verifier,
                            "redirect_uri": redirect_uri_holder[0],
                            "public_pc_mode": bool(public_pc_mode),
                            "created_at": time.time(),
                        }
                        with client_ref._token_lock:
                            client_ref._pending_oauth = pending_payload
                            client_ref.auth_store.save_pending_oauth(pending_payload)
                        outcome["pending_foreground"] = True
                        outcome["network_hint"] = str(exc)
                        inner = (
                            "<h2>인증 코드를 받았습니다</h2>"
                            "<p>이 브라우저 창을 닫고 BookWorkshop 앱으로 돌아가면 Google Drive 연결이 자동으로 마무리됩니다.</p>"
                            + _return_markup("pending", auto_redirect=True)
                        )
                    else:
                        err_msg = str(exc)
                        with client_ref._token_lock:
                            client_ref._last_login_error = err_msg
                        outcome["error"] = err_msg
                        inner = (
                            "<h2>Google 로그인 실패</h2>"
                            f"<pre style='white-space:pre-wrap;word-break:break-word;background:#f5f5f5;padding:12px;border-radius:8px;text-align:left;'>{html.escape(err_msg)}</pre>"
                            "<p>이 브라우저 창을 닫고 BookWorkshop에서 오류 내용을 확인한 뒤 다시 시도해 주세요.</p>"
                            + _return_markup("error", auto_redirect=False)
                        )

                self._send_html(200, inner)
                done_event.set()

        server = _CallbackServer(("127.0.0.1", 0), _CallbackHandler)
        server.timeout = 0.5
        redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback"
        redirect_uri_holder[0] = redirect_uri

        def _serve() -> None:
            while not done_event.is_set() and not cancel_event.is_set():
                try:
                    server.handle_request()
                except OSError:
                    break

        srv_thread = threading.Thread(target=_serve, daemon=True)
        srv_thread.start()
        try:
            query = urllib.parse.urlencode(
                {
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "scope": OAUTH_SCOPES,
                    "access_type": "offline",
                    "prompt": "consent select_account",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": expected_state,
                }
            )
            self._browser_opener(f"{OAUTH_AUTH_URL}?{query}")
            deadline = time.monotonic() + timeout
            while not done_event.is_set() and not cancel_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                done_event.wait(timeout=min(0.2, remaining))

            if cancel_event.is_set():
                raise RuntimeError("새 Google 로그인 요청으로 이전 대기가 취소되었습니다.")
            if not done_event.is_set():
                err_msg = "브라우저 Google 로그인 대기 시간이 초과되었습니다."
                with self._token_lock:
                    self._last_login_error = err_msg
                raise TimeoutError(err_msg)
            if outcome.get("result"):
                return outcome["result"]
            if outcome.get("pending_foreground"):
                return {
                    "ok": True,
                    "pending_foreground": True,
                    "email": "",
                    "public_pc_mode": bool(public_pc_mode),
                    "network_hint": str(outcome.get("network_hint") or ""),
                }
            err_msg = str(outcome.get("error") or "Google 로그인에 실패했습니다.")
            with self._token_lock:
                self._last_login_error = err_msg
            raise RuntimeError(err_msg)
        finally:
            done_event.set()
            with self._token_lock:
                if self._active_login_cancel is cancel_event:
                    self._active_login_cancel = None
            try:
                server.server_close()
            except Exception:
                pass

    def sign_out(self) -> dict[str, Any]:
        tok = self.auth_store.get_token() or {}
        revoke_target = str(tok.get("refresh_token") or tok.get("access_token") or "").strip()
        if revoke_target:
            try:
                self._form_post(OAUTH_REVOKE_URL, {"token": revoke_target}, timeout=8.0)
            except Exception:
                pass
        self.auth_store.clear_token()
        with self._token_lock:
            self._folder_cache.clear()
            self._pending_oauth = None
            self.auth_store.clear_pending_oauth()
            self._last_login_error = ""
        return {"ok": True}

    def _find_child_folder(self, parent_id: str, name: str) -> str | None:
        q = (
            f"name = '{_q_escape(name)}' and '{_q_escape(parent_id)}' in parents "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        qs = urllib.parse.urlencode({"q": q, "fields": "files(id, name)", "spaces": "drive", "pageSize": "5"})
        raw = self._api_request(f"{DRIVE_FILES_URL}?{qs}")
        files = json.loads(raw.decode("utf-8")).get("files") or []
        return str(files[0]["id"]) if files else None

    def _create_folder(self, parent_id: str, name: str) -> str:
        meta = json.dumps({"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]}).encode("utf-8")
        raw = self._api_request(
            f"{DRIVE_FILES_URL}?fields=id,name",
            method="POST",
            data=meta,
            headers={"Content-Type": "application/json; charset=UTF-8"},
        )
        return str(json.loads(raw.decode("utf-8"))["id"])

    def find_folder_path(self, parts: list[str]) -> str | None:
        clean = [str(p).strip() for p in parts if str(p).strip()]
        if not clean:
            return "root"
        key = tuple(clean)
        if key in self._folder_cache:
            return self._folder_cache[key]
        cur = "root"
        acc: list[str] = []
        for seg in clean:
            acc.append(seg)
            sub_key = tuple(acc)
            if sub_key in self._folder_cache:
                cur = self._folder_cache[sub_key]
                continue
            found = self._find_child_folder(cur, seg)
            if not found:
                return None
            self._folder_cache[sub_key] = found
            cur = found
        return cur

    def ensure_folder_path(self, parts: list[str]) -> str:
        clean = [str(p).strip() for p in parts if str(p).strip()]
        if not clean:
            return "root"
        cur = "root"
        acc: list[str] = []
        for seg in clean:
            acc.append(seg)
            sub_key = tuple(acc)
            if sub_key in self._folder_cache:
                cur = self._folder_cache[sub_key]
                continue
            found = self._find_child_folder(cur, seg) or self._create_folder(cur, seg)
            self._folder_cache[sub_key] = found
            cur = found
        return cur

    def list_children(self, folder_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page_token = ""
        while True:
            params: dict[str, str] = {
                "q": f"'{_q_escape(folder_id)}' in parents and trashed = false",
                "fields": "nextPageToken, files(id, name, mimeType, size, modifiedTime)",
                "spaces": "drive",
                "pageSize": "200",
            }
            if page_token:
                params["pageToken"] = page_token
            raw = self._api_request(f"{DRIVE_FILES_URL}?{urllib.parse.urlencode(params)}")
            parsed = json.loads(raw.decode("utf-8"))
            for f in parsed.get("files") or []:
                out.append(
                    {
                        "id": str(f.get("id") or ""),
                        "name": str(f.get("name") or ""),
                        "is_dir": f.get("mimeType") == FOLDER_MIME,
                        "size": int(f.get("size") or 0) if f.get("mimeType") != FOLDER_MIME else -1,
                        "mod_time": str(f.get("modifiedTime") or ""),
                    }
                )
            page_token = str(parsed.get("nextPageToken") or "")
            if not page_token:
                break
        out.sort(key=lambda item: item["name"])
        return out

    def list_path(self, parts: list[str]) -> list[dict[str, Any]]:
        fid = self.find_folder_path(parts)
        if not fid:
            return []
        return self.list_children(fid)

    def _find_child_file(self, parent_id: str, filename: str) -> str | None:
        q = (
            f"name = '{_q_escape(filename)}' and '{_q_escape(parent_id)}' in parents "
            f"and mimeType != '{FOLDER_MIME}' and trashed = false"
        )
        qs = urllib.parse.urlencode({"q": q, "fields": "files(id)", "spaces": "drive", "pageSize": "5"})
        raw = self._api_request(f"{DRIVE_FILES_URL}?{qs}")
        files = json.loads(raw.decode("utf-8")).get("files") or []
        return str(files[0]["id"]) if files else None

    def upload_file(
        self,
        parent_id: str,
        filename: str,
        local_path: Path,
        mime_type: str | None = None,
    ) -> dict[str, Any]:
        src = Path(local_path).resolve()
        ctype = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        existing_id = self._find_child_file(parent_id, filename)
        boundary = f"bw_{uuid.uuid4().hex}"
        metadata: dict[str, Any] = {"name": filename}
        if not existing_id:
            metadata["parents"] = [parent_id]

        body = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(metadata, ensure_ascii=False)}\r\n"
            f"--{boundary}\r\n"
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode("utf-8") + src.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")

        if existing_id:
            url = f"{DRIVE_UPLOAD_URL}/{urllib.parse.quote(existing_id)}?uploadType=multipart&fields=id,name,size,modifiedTime"
            method = "PATCH"
        else:
            url = f"{DRIVE_UPLOAD_URL}?uploadType=multipart&fields=id,name,size,modifiedTime"
            method = "POST"

        raw = self._api_request(
            url,
            method=method,
            data=body,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            timeout=120.0,
        )
        res = json.loads(raw.decode("utf-8"))
        return {
            "id": str(res.get("id") or ""),
            "name": str(res.get("name") or filename),
            "size": int(res.get("size") or src.stat().st_size),
            "mod_time": str(res.get("modifiedTime") or ""),
        }

    def upload_file_to_path(self, parts: list[str], filename: str, local_path: Path) -> dict[str, Any]:
        fid = self.ensure_folder_path(parts)
        return self.upload_file(fid, filename, local_path)

    def download_file(self, file_id: str, dest_path: Path) -> None:
        dest = Path(dest_path).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"{DRIVE_FILES_URL}/{urllib.parse.quote(file_id)}?alt=media"
        raw = self._api_request(url, timeout=120.0)
        tmp = dest.with_name(f"{dest.name}.tmp_{os.getpid()}")
        try:
            tmp.write_bytes(raw)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

    def download_file_from_path(self, parts: list[str], filename: str, dest_path: Path) -> bool:
        fid = self.find_folder_path(parts)
        if not fid:
            return False
        file_id = self._find_child_file(fid, filename)
        if not file_id:
            return False
        self.download_file(file_id, dest_path)
        return True

    def delete_file(self, file_id: str) -> None:
        url = f"{DRIVE_FILES_URL}/{urllib.parse.quote(file_id)}"
        self._api_request(url, method="DELETE", timeout=30.0)

    def delete_file_at_path(self, parts: list[str], filename: str) -> bool:
        fid = self.find_folder_path(parts)
        if not fid:
            return False
        file_id = self._find_child_file(fid, filename)
        if not file_id:
            return False
        self.delete_file(file_id)
        return True

    def upload_dir(self, parts: list[str], local_dir: Path) -> list[dict[str, Any]]:
        src_root = Path(local_dir).resolve()
        parent_id = self.ensure_folder_path(parts)
        uploaded: list[dict[str, Any]] = []
        if not src_root.is_dir():
            return uploaded
        for item in sorted(src_root.iterdir()):
            if item.is_dir():
                uploaded.extend(self.upload_dir([*parts, item.name], item))
            elif item.is_file():
                uploaded.append(self.upload_file(parent_id, item.name, item))
        return uploaded

    def download_dir(self, parts: list[str], local_dir: Path) -> int:
        fid = self.find_folder_path(parts)
        if not fid:
            return 0
        dest_root = Path(local_dir).resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
        count = 0
        for child in self.list_children(fid):
            if child["is_dir"]:
                count += self.download_dir([*parts, child["name"]], dest_root / child["name"])
            else:
                self.download_file(child["id"], dest_root / child["name"])
                count += 1
        return count

    def start_manual_login(self, *, redirect_uri: str = "http://127.0.0.1:49152/callback") -> dict[str, Any]:
        """Generate a PKCE Google OAuth URL for headless server login (user pastes callback URL/code)."""
        client_id, _ = self.auth_store.get_client()
        verifier, challenge = build_pkce_pair()
        state = secrets.token_urlsafe(24)
        clean_redirect = str(redirect_uri or "http://127.0.0.1:49152/callback").strip()
        params = {
            "client_id": client_id,
            "redirect_uri": clean_redirect,
            "response_type": "code",
            "scope": OAUTH_SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
        }
        auth_url = f"{OAUTH_AUTH_URL}?{urllib.parse.urlencode(params)}"
        with self._token_lock:
            self._manual_oauth = {
                "state": state,
                "verifier": verifier,
                "redirect_uri": clean_redirect,
                "created_at": time.time(),
            }
            self._last_login_error = ""
        return {
            "ok": True,
            "auth_url": auth_url,
            "redirect_uri": clean_redirect,
            "expires_in": 600,
        }

    def complete_manual_login(self, callback_input: str) -> dict[str, Any]:
        """Complete a headless PKCE login from a pasted callback URL or authorization code."""
        with self._token_lock:
            pending = dict(self._manual_oauth) if self._manual_oauth else None
        if not pending:
            raise RuntimeError("진행 중인 로그인 세션이 없습니다. 'Google 로그인 페이지 열기'를 다시 진행해 주세요.")
        if (time.time() - float(pending.get("created_at") or 0.0)) > 600.0:
            with self._token_lock:
                self._manual_oauth = None
            raise RuntimeError("로그인 대기 시간(10분)이 만료되었습니다. 로그인 링크를 다시 열어 시도해 주세요.")

        raw = str(callback_input or "").strip()
        if not raw:
            raise ValueError("콜백 URL 또는 인증 코드를 붙여넣어 주세요.")
        if "?" in raw or raw.startswith(("http://", "https://")):
            parsed = urllib.parse.urlparse(raw)
            qs = urllib.parse.parse_qs(parsed.query)
            err = (qs.get("error") or [""])[0].strip()
            if err:
                with self._token_lock:
                    self._manual_oauth = None
                raise RuntimeError(f"Google 로그인이 취소 또는 거부되었습니다: {err}")
            state_vals = qs.get("state") or []
            if state_vals and state_vals[0].strip() != str(pending.get("state") or ""):
                raise RuntimeError("OAuth 상태값(state)이 일치하지 않습니다. 로그인 링크를 다시 열어 시도해 주세요.")
            code = (qs.get("code") or [""])[0].strip()
        else:
            code = raw

        if not code:
            raise ValueError("인증 코드(code)를 찾을 수 없습니다. 브라우저 주소창의 전체 URL을 붙여넣어 주세요.")

        res = self._exchange_authorization_code(
            code,
            str(pending["verifier"]),
            str(pending["redirect_uri"]),
            public_pc_mode=False,
        )
        with self._token_lock:
            self._manual_oauth = None
        return res
