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
from http.server import BaseHTTPRequestHandler, HTTPServer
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
            return dict(copy_tok)

    def clear_token(self) -> None:
        with self._lock:
            self._memory_token = None
            self._public_pc_mode = bool(self.ephemeral)
            try:
                self.token_path.unlink(missing_ok=True)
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
    ) -> None:
        self.auth_store = auth_store
        self._http_opener = http_opener or urllib.request.urlopen
        self._browser_opener = browser_opener or webbrowser.open
        self._token_lock = threading.RLock()
        self._folder_cache: dict[tuple[str, ...], str] = {}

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

    def interactive_login(self, *, public_pc_mode: bool = False, timeout: float = 180.0) -> dict[str, Any]:
        """Run OAuth 2.0 PKCE login via system browser and loopback HTTP callback."""
        client_id, client_secret = self.auth_store.get_client()
        verifier, challenge = build_pkce_pair()
        expected_state = secrets.token_urlsafe(24)
        auth_result: dict[str, str] = {}
        done_event = threading.Event()

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                if params.get("error"):
                    auth_result["error"] = str(params["error"][0])
                elif params.get("state", [""])[0] != expected_state:
                    auth_result["error"] = "state_mismatch"
                elif params.get("code"):
                    auth_result["code"] = str(params["code"][0])
                else:
                    auth_result["error"] = "missing_code"

                ok_msg = (
                    "<h2>Google 로그인이 완료되었습니다</h2><p>이 브라우저 창을 닫고 BookWorkshop으로 돌아가세요.</p>"
                    if "code" in auth_result
                    else f"<h2>로그인 실패</h2><p>{html.escape(auth_result.get('error', '알 수 없는 오류'))}</p>"
                )
                body = (
                    "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
                    "<title>BookWorkshop Google 로그인</title></head>"
                    "<body style='font-family:sans-serif;padding:40px;text-align:center;'>"
                    f"{ok_msg}</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                done_event.set()

        server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback"

        def _serve() -> None:
            while not done_event.is_set():
                server.handle_request()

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
            if not done_event.wait(timeout=timeout):
                raise TimeoutError("브라우저 Google 로그인 대기 시간이 초과되었습니다.")
            if auth_result.get("error"):
                raise RuntimeError(f"Google 로그인 거부 또는 오류: {auth_result['error']}")
            code = auth_result.get("code") or ""
            token_params = {
                "client_id": client_id,
                "code": code,
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            }
            if client_secret:
                token_params["client_secret"] = client_secret
            tok_res = self._form_post(OAUTH_TOKEN_URL, token_params, timeout=30.0)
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
            self._folder_cache.clear()
            return {"ok": True, "email": saved.get("email", ""), "public_pc_mode": bool(saved.get("public_pc_mode"))}
        finally:
            done_event.set()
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
        self._folder_cache.clear()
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
