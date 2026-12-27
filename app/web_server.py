"""Zero-dependency HTTP/PWA server mode for BookWorkshop (gzip, cache-busting, auth, downloads)."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import html
import inspect
import json
import mimetypes
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from app import APP_VERSION
from app.book_manager import default_books_dir, default_global_dir
from app.main import JsApiProxy, WorkshopAPI

SESSION_COOKIE_NAME = "bw_session"
SESSION_MAX_AGE_SEC = 30 * 24 * 3600
MAX_JSON_BODY_BYTES = 32 * 1024 * 1024
PBKDF2_ITERATIONS = 200_000
LOGIN_RATE_LIMIT_MAX = 10
LOGIN_RATE_LIMIT_WINDOW_SEC = 300.0

_ALLOWED_DOWNLOAD_EXTS = frozenset({
    ".zip", ".docx", ".epub", ".txt", ".md", ".html", ".htm", ".tsr", ".tsq", ".json", ".pdf",
})
_ASSET_HREF_RE = re.compile(r'(href=")(styles/[^"?]+)(")')
_ASSET_SRC_RE = re.compile(r'(src=")(js/[^"?]+)(")')
_BUNDLE_CSS_TAG_RE = re.compile(r'<link\s+rel="stylesheet"\s+href="(styles/[^"?]+\.css)">')
_BUNDLE_JS_TAG_RE = re.compile(r'<script[^>]+src="(js/[^"?]+\.js)"></script>')


def compute_web_asset_version(web_dir: Path) -> str:
    """Compute a deterministic 10-char SHA-256 tag covering all static web assets."""
    root = Path(web_dir).resolve()
    h = hashlib.sha256()
    if root.is_dir():
        files = sorted(p for p in root.rglob("*") if p.is_file())
        for fpath in files:
            rel = fpath.relative_to(root).as_posix()
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            h.update(fpath.read_bytes())
            h.update(b"\x00")
    return h.hexdigest()[:10]


def _hash_password(password: str, salt_hex: str) -> str:
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        PBKDF2_ITERATIONS,
    )
    return derived.hex()


class ServerAuthManager:
    """Optional password authentication backed by PBKDF2-HMAC-SHA256 and signed HttpOnly cookies."""

    def __init__(self, global_dir: Path, *, password: str | None = None) -> None:
        self.global_dir = Path(global_dir).resolve()
        self.auth_file = self.global_dir / "server_auth.json"
        self.secret_file = self.global_dir / "server_session_secret.txt"
        self._lock = threading.RLock()
        self._failed_attempts: dict[str, list[float]] = {}

        self.enabled: bool = False
        self._salt_hex: str = ""
        self._pw_hash_hex: str = ""
        self._cookie_secret: bytes = b""

        env_pw = os.environ.get("BOOKWORKSHOP_SERVER_PASSWORD", "")
        chosen_pw = password if (password is not None and password != "") else (env_pw if env_pw != "" else "")

        if chosen_pw:
            self.enabled = True
            self._salt_hex = secrets.token_hex(16)
            self._pw_hash_hex = _hash_password(chosen_pw, self._salt_hex)
            self._cookie_secret = self._load_or_create_secret()
        elif self.auth_file.is_file():
            try:
                raw = json.loads(self.auth_file.read_text(encoding="utf-8"))
                salt = str(raw.get("salt") or "").strip()
                pw_hash = str(raw.get("hash") or "").strip()
                sec = str(raw.get("secret") or "").strip()
                if salt and pw_hash:
                    self.enabled = True
                    self._salt_hex = salt
                    self._pw_hash_hex = pw_hash
                    self._cookie_secret = sec.encode("utf-8") if sec else self._load_or_create_secret()
            except (OSError, ValueError, json.JSONDecodeError):
                self.enabled = False

    def _load_or_create_secret(self) -> bytes:
        try:
            if self.secret_file.is_file():
                existing = self.secret_file.read_text(encoding="utf-8").strip()
                if len(existing) >= 32:
                    return existing.encode("utf-8")
        except OSError:
            pass
        new_sec = secrets.token_urlsafe(32)
        try:
            self.global_dir.mkdir(parents=True, exist_ok=True)
            self.secret_file.write_text(new_sec + "\n", encoding="utf-8")
            try:
                os.chmod(self.secret_file, 0o600)
            except OSError:
                pass
        except OSError:
            pass
        return new_sec.encode("utf-8")

    def is_rate_limited(self, client_ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._failed_attempts.get(client_ip, []) if (now - t) < LOGIN_RATE_LIMIT_WINDOW_SEC]
            self._failed_attempts[client_ip] = hits
            return len(hits) >= LOGIN_RATE_LIMIT_MAX

    def record_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._failed_attempts.get(client_ip, []) if (now - t) < LOGIN_RATE_LIMIT_WINDOW_SEC]
            hits.append(now)
            self._failed_attempts[client_ip] = hits

    def clear_failures(self, client_ip: str) -> None:
        with self._lock:
            self._failed_attempts.pop(client_ip, None)

    def verify_password(self, candidate: str) -> bool:
        if not self.enabled:
            return True
        actual = _hash_password(str(candidate or ""), self._salt_hex)
        return hmac.compare_digest(actual, self._pw_hash_hex)

    def issue_cookie(self, *, secure: bool) -> str:
        exp = int(time.time()) + SESSION_MAX_AGE_SEC
        nonce = secrets.token_urlsafe(12)
        payload = f"{exp}.{nonce}"
        sig = hmac.new(self._cookie_secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
        token = f"{payload}.{sig}"
        parts = [
            f"{SESSION_COOKIE_NAME}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={SESSION_MAX_AGE_SEC}",
        ]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    def clear_cookie(self, *, secure: bool) -> str:
        parts = [
            f"{SESSION_COOKIE_NAME}=",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            "Max-Age=0",
        ]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    def verify_cookie_header(self, cookie_header: str | None) -> bool:
        if not self.enabled:
            return True
        if not cookie_header:
            return False
        jar = SimpleCookie()
        try:
            jar.load(cookie_header)
        except Exception:
            return False
        morsel = jar.get(SESSION_COOKIE_NAME)
        if morsel is None:
            return False
        parts = str(morsel.value or "").split(".")
        if len(parts) != 3:
            return False
        exp_str, nonce, sig = parts
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        payload = f"{exp_str}.{nonce}"
        expected = hmac.new(self._cookie_secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)


def _render_login_html(error_msg: str = "") -> bytes:
    err_html = (
        f'<div class="err">{html.escape(error_msg)}</div>'
        if error_msg
        else '<div class="err hidden" id="loginErr"></div>'
    )
    page = f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="theme-color" content="#FAF6F7">
  <link rel="icon" href="/icon.svg" type="image/svg+xml">
  <title>BookWorkshop 로그인</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
      background: #FAF6F7;
      color: #2c2225;
      font-family: -apple-system, BlinkMacSystemFont, "Pretendard", "Noto Sans KR", sans-serif;
    }}
    .card {{
      width: 100%;
      max-width: 380px;
      background: #ffffff;
      border: 1px solid #e7d8dd;
      border-radius: 18px;
      padding: 28px 24px;
      box-shadow: 0 12px 32px rgba(44, 34, 37, 0.08);
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 10px;
      margin-bottom: 18px;
    }}
    .logo {{
      width: 36px;
      height: 36px;
      border-radius: 10px;
      background: #e06c88;
      color: #fff;
      font-family: Georgia, serif;
      font-weight: 700;
      font-size: 20px;
      display: flex;
      align-items: center;
      justify-content: center;
    }}
    h1 {{ margin: 0; font-size: 19px; }}
    p {{ margin: 6px 0 18px; font-size: 13.5px; color: #6c5960; line-height: 1.5; }}
    input {{
      width: 100%;
      padding: 12px 14px;
      border-radius: 10px;
      border: 1px solid #d9c5cb;
      font-size: 15px;
      outline: none;
    }}
    input:focus {{ border-color: #e06c88; box-shadow: 0 0 0 3px rgba(224,108,136,0.16); }}
    button {{
      width: 100%;
      margin-top: 12px;
      padding: 12px 16px;
      border: none;
      border-radius: 10px;
      background: #e06c88;
      color: #fff;
      font-size: 15px;
      font-weight: 700;
      cursor: pointer;
    }}
    button:disabled {{ opacity: 0.65; cursor: default; }}
    .err {{
      margin-top: 12px;
      padding: 10px 12px;
      border-radius: 9px;
      background: rgba(220,38,38,0.08);
      border: 1px solid rgba(220,38,38,0.35);
      color: #b91c1c;
      font-size: 13px;
    }}
    .hidden {{ display: none; }}
  </style>
</head>
<body>
  <form class="card" id="loginForm">
    <div class="brand">
      <div class="logo">B</div>
      <h1>BookWorkshop</h1>
    </div>
    <p>원고 보호를 위해 서버 비밀번호를 입력해 주세요.</p>
    <input id="pwInput" type="password" autocomplete="current-password" placeholder="비밀번호" required autofocus>
    <button id="submitBtn" type="submit">집필실 열기</button>
    {err_html}
  </form>
  <script>
    (function () {{
      var form = document.getElementById("loginForm");
      var input = document.getElementById("pwInput");
      var btn = document.getElementById("submitBtn");
      var errBox = document.getElementById("loginErr");
      function showErr(msg) {{
        if (!errBox) return;
        errBox.textContent = msg;
        errBox.classList.remove("hidden");
      }}
      form.addEventListener("submit", async function (e) {{
        e.preventDefault();
        btn.disabled = true;
        if (errBox) errBox.classList.add("hidden");
        try {{
          var resp = await fetch("/api/auth/login", {{
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ password: input.value }}),
          }});
          var data = await resp.json().catch(function () {{ return {{}}; }});
          if (!resp.ok || !data.ok) {{
            showErr(data.error || "비밀번호가 올바르지 않습니다.");
            btn.disabled = false;
            input.select();
            return;
          }}
          window.location.replace("/");
        }} catch (_err) {{
          showErr("서버와 통신하지 못했습니다.");
          btn.disabled = false;
        }}
      }});
    }})();
  </script>
</body>
</html>
"""
    return page.encode("utf-8")


class _BookWorkshopHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def shutdown_request(self, request: Any) -> None:
        try:
            request.shutdown(socket.SHUT_WR)
            request.settimeout(0.05)
            while request.recv(1024):
                pass
        except OSError:
            pass
        self.close_request(request)


class BookWorkshopWebServer:
    """Embedded stdlib ThreadingHTTPServer wrapping WorkshopAPI + PWA static assets."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8090,
        global_dir: Path | None = None,
        books_dir: Path | None = None,
        password: str | None = None,
        secure_cookie: bool = False,
        web_dir: Path | None = None,
    ) -> None:
        self.host = str(host or "127.0.0.1")
        self.port = int(port)
        self.global_dir = (global_dir or default_global_dir()).resolve()
        self.books_dir = (books_dir or default_books_dir()).resolve()
        self.web_dir = (web_dir or (Path(__file__).resolve().parent / "web")).resolve()
        self.secure_cookie = bool(secure_cookie)
        self.asset_version = compute_web_asset_version(self.web_dir)
        self._bundled_css, self._bundled_js = self._build_asset_bundles()

        self.auth = ServerAuthManager(self.global_dir, password=password)
        self.api = WorkshopAPI(
            global_dir=self.global_dir,
            books_dir=self.books_dir,
            app_mode="server",
        )
        self.proxy = JsApiProxy(self.api)
        self.exposed: dict[str, Callable[..., Any]] = {
            name: getattr(self.proxy, name)
            for name, val in inspect.getmembers(self.proxy)
            if not name.startswith("_") and callable(val)
        }
        self._httpd: _BookWorkshopHTTPServer | None = None
        self._stopped = False
        self._stop_lock = threading.Lock()
        self._server_thread: threading.Thread | None = None

    def _build_asset_bundles(self) -> tuple[bytes, bytes]:
        index_file = self.web_dir / "index.html"
        if not index_file.is_file():
            return b"", b""
        html_text = index_file.read_text(encoding="utf-8")
        css_chunks: list[str] = []
        for rel in _BUNDLE_CSS_TAG_RE.findall(html_text):
            target = (self.web_dir / rel).resolve()
            try:
                target.relative_to(self.web_dir)
            except ValueError:
                continue
            if target.is_file():
                css_chunks.append(target.read_text(encoding="utf-8"))
        js_chunks: list[str] = []
        for rel in _BUNDLE_JS_TAG_RE.findall(html_text):
            target = (self.web_dir / rel).resolve()
            try:
                target.relative_to(self.web_dir)
            except ValueError:
                continue
            if target.is_file():
                js_chunks.append(target.read_text(encoding="utf-8"))
        css_bytes = "\n\n".join(css_chunks).encode("utf-8") if css_chunks else b""
        js_bytes = ";\n\n".join(js_chunks).encode("utf-8") if js_chunks else b""
        return css_bytes, js_bytes

    @property
    def server_address(self) -> tuple[str, int]:
        if self._httpd is None:
            return (self.host, self.port)
        addr = self._httpd.server_address
        return (str(addr[0]), int(addr[1]))

    def _build_handler_cls(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _RequestHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                try:
                    self.request.settimeout(15.0)
                    self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _is_https(self) -> bool:
                if owner.secure_cookie:
                    return True
                proto = str(self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
                return proto == "https"

            def _client_ip(self) -> str:
                cf_ip = str(self.headers.get("CF-Connecting-IP") or "").strip()
                if cf_ip:
                    return cf_ip
                xff = str(self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                if xff:
                    return xff
                return str(self.client_address[0] if self.client_address else "")

            def _wants_gzip(self) -> bool:
                return "gzip" in str(self.headers.get("Accept-Encoding") or "").lower()

            def _send_bytes(
                self,
                status: int,
                body: bytes,
                content_type: str,
                *,
                cache_control: str = "no-store",
                extra_headers: dict[str, str] | None = None,
                compressible: bool = True,
                omit_content_length: bool = False,
            ) -> None:
                payload = body
                use_gzip = compressible and len(body) >= 256 and self._wants_gzip()
                if use_gzip:
                    payload = gzip.compress(body, compresslevel=6)
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", cache_control)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "same-origin")
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                if omit_content_length:
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header("Content-Length", str(len(payload)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                keep_alive = not self.close_connection
                if keep_alive:
                    self.send_header("Connection", "keep-alive")
                    self.send_header("Keep-Alive", "timeout=15, max=200")
                else:
                    self.close_connection = True
                    self.send_header("Connection", "close")
                self.end_headers()
                if omit_content_length:
                    for offset in range(0, len(payload), 8192):
                        chunk = payload[offset : offset + 8192]
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                elif payload:
                    self.wfile.write(payload)
                    self.wfile.flush()

            def _send_json(
                self,
                status: int,
                data: dict[str, Any],
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
                self._send_bytes(
                    status,
                    raw,
                    "application/json; charset=utf-8",
                    cache_control="no-store, no-cache, must-revalidate",
                    extra_headers=extra_headers,
                    compressible=True,
                )

            def _is_authenticated(self) -> bool:
                if not owner.auth.enabled:
                    return True
                return owner.auth.verify_cookie_header(self.headers.get("Cookie"))

            def _drain_request_body(self) -> None:
                length_raw = self.headers.get("Content-Length")
                if not length_raw:
                    return
                try:
                    length = int(length_raw)
                except ValueError:
                    return
                if 0 < length <= MAX_JSON_BODY_BYTES:
                    try:
                        self.rfile.read(length)
                    except OSError:
                        pass

            def _read_json_body(self) -> dict[str, Any]:
                length_raw = self.headers.get("Content-Length")
                if not length_raw:
                    return {}
                try:
                    length = int(length_raw)
                except ValueError as exc:
                    raise ValueError("잘못된 Content-Length 헤더입니다.") from exc
                if length < 0 or length > MAX_JSON_BODY_BYTES:
                    raise ValueError("요청 본문 크기가 허용 범위를 초과했습니다.")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("JSON 객체 형식이 필요합니다.")
                return parsed

            def _serve_index_html(self) -> None:
                index_file = owner.web_dir / "index.html"
                if not index_file.is_file():
                    self._send_bytes(404, b"index.html not found", "text/plain; charset=utf-8")
                    return
                text = index_file.read_text(encoding="utf-8")
                ver = owner.asset_version
                if owner._bundled_css:
                    css_placed = False

                    def _replace_css(_m: re.Match[str]) -> str:
                        nonlocal css_placed
                        if css_placed:
                            return ""
                        css_placed = True
                        return f'<link rel="stylesheet" href="styles/app.bundle.css?v={ver}">'

                    text = _BUNDLE_CSS_TAG_RE.sub(_replace_css, text)
                if owner._bundled_js:
                    js_placed = False

                    def _replace_js(_m: re.Match[str]) -> str:
                        nonlocal js_placed
                        if js_placed:
                            return ""
                        js_placed = True
                        return f'<script defer src="js/app.bundle.js?v={ver}"></script>'

                    text = _BUNDLE_JS_TAG_RE.sub(_replace_js, text)
                text = _ASSET_HREF_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}?v={ver}{m.group(3)}", text)
                text = _ASSET_SRC_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}?v={ver}{m.group(3)}", text)
                raw = text.encode("utf-8")
                use_gz = self._wants_gzip()
                self._send_bytes(
                    200,
                    raw,
                    "text/html; charset=utf-8",
                    cache_control="no-cache, must-revalidate",
                    compressible=True,
                    omit_content_length=not use_gz,
                )

            def _serve_static(self, rel_path: str, query_params: dict[str, list[str]]) -> None:
                clean_rel = rel_path.lstrip("/")
                if not clean_rel or "\x00" in clean_rel or ".." in clean_rel.split("/"):
                    self._send_bytes(403, b"Forbidden", "text/plain; charset=utf-8")
                    return
                qver = (query_params.get("v") or [""])[0]
                if clean_rel == "styles/app.bundle.css" and owner._bundled_css:
                    cc = "public, max-age=31536000, immutable" if (qver and qver == owner.asset_version) else "no-cache, must-revalidate"
                    self._send_bytes(200, owner._bundled_css, "text/css; charset=utf-8", cache_control=cc, compressible=True)
                    return
                if clean_rel == "js/app.bundle.js" and owner._bundled_js:
                    cc = "public, max-age=31536000, immutable" if (qver and qver == owner.asset_version) else "no-cache, must-revalidate"
                    self._send_bytes(200, owner._bundled_js, "application/javascript; charset=utf-8", cache_control=cc, compressible=True)
                    return
                target = (owner.web_dir / clean_rel).resolve()
                try:
                    target.relative_to(owner.web_dir)
                except ValueError:
                    self._send_bytes(403, b"Forbidden", "text/plain; charset=utf-8")
                    return
                if not target.is_file():
                    self._send_bytes(404, b"Not Found", "text/plain; charset=utf-8")
                    return

                suffix = target.suffix.lower()
                if suffix == ".js":
                    ctype = "application/javascript; charset=utf-8"
                elif suffix == ".css":
                    ctype = "text/css; charset=utf-8"
                elif suffix == ".svg":
                    ctype = "image/svg+xml"
                elif suffix == ".webmanifest":
                    ctype = "application/manifest+json; charset=utf-8"
                elif suffix == ".html":
                    ctype = "text/html; charset=utf-8"
                else:
                    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"

                if clean_rel == "sw.js":
                    sw_text = target.read_text(encoding="utf-8").replace("__ASSET_VER__", owner.asset_version)
                    self._send_bytes(
                        200,
                        sw_text.encode("utf-8"),
                        "application/javascript; charset=utf-8",
                        cache_control="no-cache, must-revalidate",
                        compressible=True,
                    )
                    return

                if qver and qver == owner.asset_version:
                    cc = "public, max-age=31536000, immutable"
                else:
                    cc = "no-cache, must-revalidate"
                self._send_bytes(
                    200,
                    target.read_bytes(),
                    ctype,
                    cache_control=cc,
                    compressible=suffix in (".js", ".css", ".svg", ".webmanifest", ".html", ".json"),
                )

            def _serve_download(self, query_params: dict[str, list[str]]) -> None:
                rel_raw = (query_params.get("rel") or [""])[0]
                if not rel_raw or "\x00" in rel_raw:
                    self._send_json(400, {"ok": False, "error": "다운로드 경로가 비어 있습니다."})
                    return
                book_dir = owner.api.book_manager.book_dir
                if book_dir is None:
                    self._send_json(404, {"ok": False, "error": "열려 있는 책이 없습니다."})
                    return
                book_root = book_dir.resolve()
                norm_rel = rel_raw.replace("\\", "/").lstrip("/")
                if ".." in norm_rel.split("/"):
                    self._send_json(403, {"ok": False, "error": "허용되지 않은 경로입니다."})
                    return
                target = (book_root / norm_rel).resolve()
                try:
                    rel_checked = target.relative_to(book_root)
                except ValueError:
                    self._send_json(403, {"ok": False, "error": "허용되지 않은 경로입니다."})
                    return
                lower_name = target.name.lower()
                if lower_name.startswith("journal.db") or lower_name in ("gdrive_token.json", "gdrive_oauth_client.json"):
                    self._send_json(403, {"ok": False, "error": "내부 보안 파일은 내려받을 수 없습니다."})
                    return
                top_part = rel_checked.parts[0].lower() if rel_checked.parts else ""
                if top_part not in ("exports", "proofs") and target.suffix.lower() not in _ALLOWED_DOWNLOAD_EXTS:
                    self._send_json(403, {"ok": False, "error": "허용되지 않은 파일 형식입니다."})
                    return
                if not target.is_file():
                    self._send_json(404, {"ok": False, "error": "파일을 찾을 수 없습니다."})
                    return

                ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                encoded_name = urllib.parse.quote(target.name)
                ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", target.name) or "download"
                self._send_bytes(
                    200,
                    target.read_bytes(),
                    ctype,
                    cache_control="no-store",
                    extra_headers={
                        "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_name}",
                    },
                    compressible=target.suffix.lower() in (".txt", ".md", ".html", ".htm", ".json"),
                )

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path or "/"
                query = urllib.parse.parse_qs(parsed.query)

                if path == "/api/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "version": APP_VERSION,
                            "mode": "server",
                            "asset_version": owner.asset_version,
                            "auth_required": owner.auth.enabled,
                        },
                    )
                    return

                if path == "/api/auth/status":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "auth_required": owner.auth.enabled,
                            "authenticated": self._is_authenticated(),
                        },
                    )
                    return

                if path == "/login":
                    if self._is_authenticated() and not owner.auth.enabled:
                        self.send_response(302)
                        self.send_header("Location", "/")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", "0")
                        if not self.close_connection:
                            self.send_header("Connection", "keep-alive")
                            self.send_header("Keep-Alive", "timeout=15, max=200")
                        else:
                            self.send_header("Connection", "close")
                        self.end_headers()
                        return
                    raw_login = _render_login_html()
                    use_gz = self._wants_gzip()
                    self._send_bytes(
                        200,
                        raw_login,
                        "text/html; charset=utf-8",
                        cache_control="no-store",
                        compressible=True,
                        omit_content_length=not use_gz,
                    )
                    return

                if path in ("/manifest.webmanifest", "/icon.svg", "/sw.js"):
                    self._serve_static(path, query)
                    return

                if not self._is_authenticated():
                    if path.startswith("/api/"):
                        self._send_json(401, {"ok": False, "auth_required": True, "error": "로그인이 필요합니다."})
                    else:
                        self.send_response(302)
                        self.send_header("Location", "/login")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", "0")
                        if not self.close_connection:
                            self.send_header("Connection", "keep-alive")
                            self.send_header("Keep-Alive", "timeout=15, max=200")
                        else:
                            self.send_header("Connection", "close")
                        self.end_headers()
                    return

                if path == "/api/download":
                    self._serve_download(query)
                    return

                if path in ("/", "/index.html"):
                    self._serve_index_html()
                    return

                self._serve_static(path, query)

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path or "/"

                if path == "/api/auth/login":
                    ip = self._client_ip()
                    if owner.auth.is_rate_limited(ip):
                        self._drain_request_body()
                        self._send_json(429, {"ok": False, "error": "로그인 시도가 너무 많습니다. 잠시 후 다시 시도하세요."})
                        return
                    try:
                        body = self._read_json_body()
                    except Exception as exc:
                        self.close_connection = True
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    pw = str(body.get("password") or "")
                    if not owner.auth.verify_password(pw):
                        owner.auth.record_failure(ip)
                        self._send_json(401, {"ok": False, "error": "비밀번호가 올바르지 않습니다."})
                        return
                    owner.auth.clear_failures(ip)
                    headers = {"Set-Cookie": owner.auth.issue_cookie(secure=self._is_https())} if owner.auth.enabled else None
                    self._send_json(200, {"ok": True}, extra_headers=headers)
                    return

                if path == "/api/auth/logout":
                    self._drain_request_body()
                    self._send_json(
                        200,
                        {"ok": True},
                        extra_headers={"Set-Cookie": owner.auth.clear_cookie(secure=self._is_https())},
                    )
                    return

                if path == "/api/lock/release":
                    if not self._is_authenticated():
                        self._drain_request_body()
                        self._send_json(401, {"ok": False, "auth_required": True, "error": "로그인이 필요합니다."})
                        return
                    try:
                        body = self._read_json_body()
                    except Exception:
                        self.close_connection = True
                        body = {}
                    client_id = str(body.get("client_id") or "").strip()
                    if client_id:
                        owner.api.release_edit_lock(client_id)
                    self._send_json(200, {"ok": True})
                    return

                if path == "/api/call":
                    if not self._is_authenticated():
                        self._drain_request_body()
                        self._send_json(401, {"ok": False, "auth_required": True, "error": "로그인이 필요합니다."})
                        return
                    try:
                        body = self._read_json_body()
                    except Exception as exc:
                        self.close_connection = True
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    method = str(body.get("method") or "").strip()
                    args = body.get("args", [])
                    if not method or method.startswith("_") or method not in owner.exposed:
                        self._send_json(403, {"ok": False, "error": f"허용되지 않거나 없는 메서드입니다: {method}"})
                        return
                    if not isinstance(args, list):
                        self._send_json(400, {"ok": False, "error": "args는 배열이어야 합니다."})
                        return
                    try:
                        result = owner.exposed[method](*args)
                        if isinstance(result, dict):
                            self._send_json(200, result)
                        else:
                            self._send_json(200, {"ok": True, "value": result})
                    except Exception as exc:
                        self._send_json(200, {"ok": False, "error": str(exc)})
                    return

                self._drain_request_body()
                self._send_json(404, {"ok": False, "error": f"알 수 없는 경로입니다: {path}"})

        return _RequestHandler

    def start(self, *, background: bool = False) -> tuple[str, int]:
        if self._httpd is None:
            self._httpd = _BookWorkshopHTTPServer((self.host, self.port), self._build_handler_cls())
        if background and self._server_thread is None:
            self._server_thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="bookworkshop-web-server",
                daemon=True,
            )
            self._server_thread.start()
        return self.server_address

    def serve_forever(self) -> None:
        self.start(background=False)
        assert self._httpd is not None
        self._httpd.serve_forever(poll_interval=0.1)

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            try:
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._server_thread is not None:
            self._server_thread.join(timeout=2.0)
            self._server_thread = None
        try:
            self.api.shutdown(run_close_backup=False)
        except Exception:
            pass


def _parse_server_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BookWorkshop HTTP/PWA server mode")
    parser.add_argument("--server", action="store_true", help="Accepted when forwarded from app.main")
    parser.add_argument("--host", default=os.environ.get("BOOKWORKSHOP_SERVER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("BOOKWORKSHOP_SERVER_PORT", "8090")))
    parser.add_argument("--data-dir", default=os.environ.get("BOOKWORKSHOP_DATA_DIR", ""))
    parser.add_argument("--books-dir", default=os.environ.get("BOOKWORKSHOP_BOOKS_DIR", ""))
    parser.add_argument("--password", default=None)
    parser.add_argument("--secure-cookie", action="store_true")
    return parser.parse_args(argv)


def run_server(argv: list[str] | None = None) -> int:
    ns = _parse_server_args(list(sys.argv[1:] if argv is None else argv))
    global_dir = (Path(ns.data_dir).expanduser().resolve() / "BookWorkshop") if ns.data_dir else None
    books_dir = Path(ns.books_dir).expanduser().resolve() if ns.books_dir else (
        (Path(ns.data_dir).expanduser().resolve() / "books") if ns.data_dir else None
    )
    srv = BookWorkshopWebServer(
        host=ns.host,
        port=ns.port,
        global_dir=global_dir,
        books_dir=books_dir,
        password=ns.password,
        secure_cookie=bool(ns.secure_cookie),
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        threading.Thread(target=srv.stop, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_sig)
            except Exception:
                pass

    host, port = srv.start(background=False)
    print(
        f"BookWorkshop v{APP_VERSION} server listening on http://{host}:{port} "
        f"(assets={srv.asset_version}, auth={'on' if srv.auth.enabled else 'off'})",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_server())
