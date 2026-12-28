"""Zero-dependency HTTP/1.1 Keep-Alive API client and local disk offline cache for BookWorkshop."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

from app.book_manager import atomic_write_json

SESSION_COOKIE_NAME = "bw_session"
_ALLOWED_CACHE_STORES = frozenset({"outbox", "snapshots"})
_IDEMPOTENT_PREFIXES = ("get_", "list_", "check_", "verify_", "export_offline_cache_bundle")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\uAC00-\uD7A3]+")


def normalize_server_url(raw_url: str) -> str:
    clean = str(raw_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("올바른 서버 주소(http:// 또는 https://)를 입력하세요.")
    return clean


def _is_idempotent_method(method: str) -> bool:
    name = str(method or "").strip()
    return name.startswith(_IDEMPOTENT_PREFIXES)


def _decode_response_bytes(raw: bytes, content_encoding: str) -> bytes:
    if "gzip" in str(content_encoding or "").lower() and raw:
        return gzip.decompress(raw)
    return raw


class RemoteServerClient:
    """Thread-safe persistent HTTP/1.1 Keep-Alive client for BookWorkshop API-only server."""

    def __init__(self, server_url: str, global_dir: Path) -> None:
        self.server_url = normalize_server_url(server_url)
        self.global_dir = Path(global_dir).resolve()
        self.session_path = self.global_dir / "server_session.json"
        parsed = urllib.parse.urlparse(self.server_url)
        self._scheme = parsed.scheme.lower()
        self._host = parsed.hostname or ""
        self._port = int(parsed.port or (443 if self._scheme == "https" else 80))
        self._base_path = parsed.path.rstrip("/")
        self._lock = threading.RLock()
        self._conn: http.client.HTTPConnection | None = None
        self._conn_used = False
        self._cookie_value = self._load_cookie()

    def _load_cookie(self) -> str:
        if not self.session_path.is_file():
            return ""
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ""
        if not isinstance(data, dict):
            return ""
        entry = data.get(self.server_url)
        if isinstance(entry, str):
            return entry.strip()
        if isinstance(entry, dict):
            return str(entry.get("cookie") or "").strip()
        return ""

    def _save_cookie(self, cookie_pair: str) -> None:
        clean = str(cookie_pair or "").strip()
        self._cookie_value = clean
        data: dict[str, Any] = {}
        if self.session_path.is_file():
            try:
                loaded = json.loads(self.session_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}
        if clean:
            data[self.server_url] = {"cookie": clean, "updated_at": int(time.time())}
        else:
            data.pop(self.server_url, None)
        try:
            self.global_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.session_path, data)
            try:
                os.chmod(self.session_path, 0o600)
            except OSError:
                pass
        except OSError:
            pass

    def _close_conn_locked(self) -> None:
        conn = self._conn
        self._conn = None
        self._conn_used = False
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_conn_locked(self, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        if self._conn is not None and self._conn.sock is not None:
            try:
                self._conn.timeout = float(timeout)
                self._conn.sock.settimeout(float(timeout))
                return self._conn, self._conn_used
            except OSError:
                self._close_conn_locked()
        if self._scheme == "https":
            ctx = ssl.create_default_context()
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=float(timeout),
                context=ctx,
            )
        else:
            conn = http.client.HTTPConnection(self._host, self._port, timeout=float(timeout))
        self._conn = conn
        self._conn_used = False
        return conn, False

    def _apply_nodelay_locked(self) -> None:
        sock = self._conn.sock if self._conn is not None else None
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

    def _request_raw(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
        allow_retry_fresh: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        full_path = f"{self._base_path}{path}" if self._base_path else path
        req_headers = {
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
        }
        if self._cookie_value:
            req_headers["Cookie"] = self._cookie_value
        if headers:
            req_headers.update(headers)

        with self._lock:
            for attempt in range(2):
                conn, was_reused = self._ensure_conn_locked(timeout)
                sent = False
                try:
                    conn.request(method, full_path, body=body, headers=req_headers)
                    sent = True
                    self._apply_nodelay_locked()
                    resp = conn.getresponse()
                    raw = resp.read()
                    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                    should_close = resp_headers.get("connection", "").lower() == "close" or resp.will_close
                    if should_close:
                        self._close_conn_locked()
                    else:
                        self._conn_used = True
                    decoded = _decode_response_bytes(raw, resp_headers.get("content-encoding", ""))
                    return int(resp.status), resp_headers, decoded
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    ConnectionResetError,
                    BrokenPipeError,
                    OSError,
                ):
                    self._close_conn_locked()
                    can_retry = attempt == 0 and (was_reused or not sent or allow_retry_fresh)
                    if not can_retry:
                        raise
            raise OSError("서버 연결에 실패했습니다.")

    def _extract_session_cookie(self, set_cookie_header: str) -> str:
        if not set_cookie_header:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(set_cookie_header)
        except Exception:
            return ""
        morsel = jar.get(SESSION_COOKIE_NAME)
        if morsel is None:
            return ""
        val = str(morsel.value or "").strip()
        if not val:
            return ""
        return f"{SESSION_COOKIE_NAME}={val}"

    def probe_health(self, timeout: float = 1.5) -> dict[str, Any]:
        """Fast single-attempt, lock-free health probe that never blocks switch/close calls."""
        t0 = time.monotonic()
        conn: http.client.HTTPConnection | None = None
        full_path = f"{self._base_path}/api/health" if self._base_path else "/api/health"
        try:
            to = max(0.3, min(15.0, float(timeout)))
        except (TypeError, ValueError):
            to = 1.5
        try:
            if self._scheme == "https":
                conn = http.client.HTTPSConnection(
                    self._host,
                    self._port,
                    timeout=to,
                    context=ssl.create_default_context(),
                )
            else:
                conn = http.client.HTTPConnection(self._host, self._port, timeout=to)
            conn.request(
                "GET",
                full_path,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip",
                    "Connection": "close",
                },
            )
            sock = conn.sock
            if sock is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
            resp = conn.getresponse()
            raw = resp.read()
            encoding = str(resp.headers.get("Content-Encoding") or "")
            status = int(resp.status)
            latency_ms = int(round((time.monotonic() - t0) * 1000))
            if status != 200:
                return {"ok": False, "network_error": True, "error": f"HTTP {status}"}
            decoded = _decode_response_bytes(raw, encoding)
            parsed = json.loads(decoded.decode("utf-8"))
            if not isinstance(parsed, dict) or not parsed.get("ok") or parsed.get("mode") != "server":
                return {"ok": False, "network_error": True, "error": "BookWorkshop 서버 응답(/api/health)이 올바르지 않습니다."}
            return {
                "ok": True,
                "version": str(parsed.get("version") or ""),
                "api_only": bool(parsed.get("api_only")),
                "auth_required": bool(parsed.get("auth_required")),
                "latency_ms": latency_ms,
            }
        except Exception as exc:
            return {"ok": False, "network_error": True, "error": str(exc)}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def auth_status(self, timeout: float = 5.0) -> dict[str, Any]:
        try:
            status, _hdrs, raw = self._request_raw("GET", "/api/auth/status", timeout=timeout)
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            if status == 200 and isinstance(parsed, dict):
                return parsed
            return {"ok": False, "error": f"HTTP {status}"}
        except Exception as exc:
            return {"ok": False, "network_error": True, "error": str(exc)}

    def login(self, password: str, timeout: float = 10.0) -> dict[str, Any]:
        payload = json.dumps({"password": str(password or "")}, ensure_ascii=False).encode("utf-8")
        try:
            status, hdrs, raw = self._request_raw(
                "POST",
                "/api/auth/login",
                body=payload,
                headers={"Content-Type": "application/json"},
                timeout=timeout,
                allow_retry_fresh=False,
            )
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            if status != 200 or not isinstance(parsed, dict) or not parsed.get("ok"):
                err = str(parsed.get("error") or f"로그인 실패 (HTTP {status})") if isinstance(parsed, dict) else f"로그인 실패 (HTTP {status})"
                return {"ok": False, "error": err}
            cookie_pair = self._extract_session_cookie(hdrs.get("set-cookie", ""))
            if cookie_pair:
                self._save_cookie(cookie_pair)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "network_error": True, "error": str(exc)}

    def logout(self, timeout: float = 5.0) -> dict[str, Any]:
        try:
            self._request_raw("POST", "/api/auth/logout", body=b"{}", headers={"Content-Type": "application/json"}, timeout=timeout)
        except Exception:
            pass
        self._save_cookie("")
        return {"ok": True}

    def call(self, method: str, args: list[Any] | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
        clean_method = str(method or "").strip()
        payload = json.dumps(
            {"method": clean_method, "args": list(args or [])},
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            status, _hdrs, raw = self._request_raw(
                "POST",
                "/api/call",
                body=payload,
                headers={"Content-Type": "application/json"},
                timeout=timeout,
                allow_retry_fresh=_is_idempotent_method(clean_method),
            )
        except Exception:
            return {
                "ok": False,
                "network_error": True,
                "error": "서버에 연결할 수 없습니다 (오프라인 상태).",
            }

        if status == 401:
            self._save_cookie("")
            return {
                "ok": False,
                "auth_required": True,
                "error": "서버 비밀번호 로그인이 필요합니다.",
            }
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            parsed = None
        if not isinstance(parsed, dict):
            return {"ok": False, "error": f"서버 응답 오류 (HTTP {status})"}
        return parsed

    def release_lock(self, client_id: str, timeout: float = 1.5) -> dict[str, Any]:
        cid = str(client_id or "").strip()
        if not cid:
            return {"ok": True}
        payload = json.dumps({"client_id": cid}, ensure_ascii=False).encode("utf-8")
        try:
            status, _hdrs, raw = self._request_raw(
                "POST",
                "/api/lock/release",
                body=payload,
                headers={"Content-Type": "application/json"},
                timeout=timeout,
                allow_retry_fresh=False,
            )
            if status == 200 and raw:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    return parsed
            return {"ok": status == 200}
        except Exception:
            return {"ok": False, "network_error": True}

    def download_file(
        self,
        download_url: str,
        dest_dir: Path,
        filename: str = "",
        *,
        timeout: float = 30.0,
    ) -> Path:
        raw_url = str(download_url or "").strip()
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme and parsed.scheme not in ("http", "https"):
            raise ValueError("허용되지 않은 다운로드 URL입니다.")
        path = parsed.path if parsed.path else "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        if not path.startswith("/"):
            path = "/" + path
        status, _hdrs, data = self._request_raw("GET", path, timeout=timeout, allow_retry_fresh=True)
        if status != 200:
            raise RuntimeError(f"서버 파일 다운로드 실패 (HTTP {status})")
        clean_name = Path(str(filename or "download.bin")).name
        clean_name = _SAFE_FILENAME_RE.sub("_", clean_name).strip("._") or "download.bin"
        target_dir = Path(dest_dir).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / clean_name
        tmp = target_dir / f".{clean_name}.tmp_{os.getpid()}"
        try:
            tmp.write_bytes(data)
            os.replace(tmp, dest)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return dest

    def close(self) -> None:
        with self._lock:
            self._close_conn_locked()


class RemoteCacheStore:
    """Thread-safe local disk JSON cache replacing browser IndexedDB for offline outbox/snapshots."""

    def __init__(self, global_dir: Path) -> None:
        self.cache_dir = (Path(global_dir).resolve() / "remote_cache")
        self._lock = threading.RLock()
        self._mem: dict[str, dict[str, Any]] = {}

    def _validate_store(self, store: str) -> str:
        clean = str(store or "").strip().lower()
        if clean not in _ALLOWED_CACHE_STORES:
            raise ValueError(f"허용되지 않은 캐시 저장소입니다: {store}")
        return clean

    def _store_path(self, store: str) -> Path:
        return self.cache_dir / f"{store}.json"

    def _snapshot_dir(self) -> Path:
        return self.cache_dir / "snapshots"

    def _snapshot_key_path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self._snapshot_dir() / f"{digest}.json"

    @staticmethod
    def _write_compact_atomic(path: Path, payload: Any) -> bool:
        tmp = path.with_name(f"{path.name}.tmp_{os.getpid()}_{threading.get_ident()}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError:
            return False
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _load_locked(self, store: str) -> dict[str, Any]:
        if store in self._mem:
            return self._mem[store]
        data: dict[str, Any] = {}
        path = self._store_path(store)
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}
        if store == "snapshots":
            snap_dir = self._snapshot_dir()
            if snap_dir.is_dir():
                for fpath in sorted(snap_dir.glob("*.json")):
                    try:
                        entry = json.loads(fpath.read_text(encoding="utf-8"))
                        if isinstance(entry, dict) and "k" in entry and "v" in entry:
                            data[str(entry["k"])] = entry["v"]
                    except (OSError, json.JSONDecodeError):
                        continue
        self._mem[store] = data
        return data

    def _persist_locked(self, store: str, data: dict[str, Any]) -> bool:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self._store_path(store), data)
            return True
        except OSError:
            return False

    def put(self, store: str, key: str, value: Any) -> bool:
        s = self._validate_store(store)
        k = str(key or "")
        if not k:
            return False
        with self._lock:
            data = self._load_locked(s)
            if k in data and data[k] == value:
                return True
            data[k] = value
            if s == "snapshots":
                return self._write_compact_atomic(self._snapshot_key_path(k), {"k": k, "v": value})
            return self._persist_locked(s, data)

    def get(self, store: str, key: str) -> Any:
        s = self._validate_store(store)
        k = str(key or "")
        if not k:
            return None
        with self._lock:
            data = self._load_locked(s)
            return data.get(k)

    def delete(self, store: str, key: str) -> bool:
        s = self._validate_store(store)
        k = str(key or "")
        if not k:
            return True
        with self._lock:
            data = self._load_locked(s)
            if k not in data:
                return True
            data.pop(k, None)
            if s == "snapshots":
                try:
                    self._snapshot_key_path(k).unlink(missing_ok=True)
                except OSError:
                    pass
                legacy_path = self._store_path("snapshots")
                if legacy_path.is_file():
                    for rem_k, rem_v in data.items():
                        self._write_compact_atomic(self._snapshot_key_path(rem_k), {"k": rem_k, "v": rem_v})
                    try:
                        legacy_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return True
            return self._persist_locked(s, data)

    def list_all(self, store: str) -> list[Any]:
        s = self._validate_store(store)
        with self._lock:
            data = self._load_locked(s)
            return list(data.values())

    def clear_store(self, store: str) -> bool:
        s = self._validate_store(store)
        with self._lock:
            self._mem[s] = {}
            if s == "snapshots":
                snap_dir = self._snapshot_dir()
                if snap_dir.is_dir():
                    for fpath in snap_dir.glob("*"):
                        try:
                            if fpath.is_file():
                                fpath.unlink(missing_ok=True)
                        except OSError:
                            pass
                try:
                    self._store_path("snapshots").unlink(missing_ok=True)
                except OSError:
                    pass
                return True
            return self._persist_locked(s, {})
