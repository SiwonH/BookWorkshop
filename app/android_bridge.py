"""Chaquopy Android runtime bridge exposing WorkshopAPI public methods as JSON IPC."""

from __future__ import annotations

import inspect
import json
import threading
from pathlib import Path
from typing import Any

from app import APP_VERSION
from app.export_store import HAS_DOCX
from app.gdrive_client import parse_client_secret_json
from app.main import JsApiProxy, WorkshopAPI

_STATE_LOCK = threading.RLock()
_API_INSTANCE: WorkshopAPI | None = None
_PROXY_INSTANCE: JsApiProxy | None = None
_EXPOSED_METHODS: dict[str, Any] = {}


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def get_android_platform_info() -> dict[str, Any]:
    """Return metadata describing the embedded Android Python runtime."""
    return {
        "platform": "android",
        "app_version": APP_VERSION,
        "has_docx": HAS_DOCX,
        "initialized": _API_INSTANCE is not None,
    }


def init_android_backend(
    files_dir: str,
    browser_opener: Any = None,
    bundled_client_secret_json: str | None = None,
    app_updater: Any = None,
    android_version_code: int = 0,
) -> str:
    """Initialize WorkshopAPI singleton rooted at Android app-private filesDir."""
    global _API_INSTANCE, _PROXY_INSTANCE, _EXPOSED_METHODS
    with _STATE_LOCK:
        if _API_INSTANCE is not None and _PROXY_INSTANCE is not None:
            return _dumps({
                "ok": True,
                "already_initialized": True,
                **get_android_platform_info(),
                "oauth_configured": _API_INSTANCE.gdrive_auth.has_client(),
                "android_version_code": _API_INSTANCE.android_version_code,
                "method_count": len(_EXPOSED_METHODS),
            })

        root = Path(str(files_dir or "")).resolve()
        global_dir = root / "global"
        books_dir = root / "books"
        global_dir.mkdir(parents=True, exist_ok=True)
        books_dir.mkdir(parents=True, exist_ok=True)

        # Chaquopy exposes __call__ on every Java/Kotlin object proxy even when
        # it implements no functional interface, so prefer an explicit .open() method
        # over checking callable(browser_opener) first.
        opener_fn = None
        if browser_opener is not None:
            open_method = getattr(browser_opener, "open", None)
            if callable(open_method):
                def _open_url(url: str, _m: Any = open_method) -> bool:
                    return bool(_m(str(url)))
                opener_fn = _open_url
            elif callable(browser_opener):
                opener_fn = browser_opener

        restart_cb = None
        install_apk_cb = None
        if app_updater is not None:
            restart_method = getattr(app_updater, "restartApp", None) or getattr(app_updater, "restart_app", None)
            if callable(restart_method):
                def _restart_app(_m: Any = restart_method) -> bool:
                    return bool(_m())
                restart_cb = _restart_app
            install_method = getattr(app_updater, "installApk", None) or getattr(app_updater, "install_apk", None)
            if callable(install_method):
                def _install_apk(apk_path: str, _m: Any = install_method) -> str:
                    return str(_m(str(apk_path)) or "")
                install_apk_cb = _install_apk

        api = WorkshopAPI(
            global_dir=global_dir,
            books_dir=books_dir,
            app_mode="android",
            browser_opener=opener_fn,
            android_version_code=int(android_version_code or 0),
            android_restart_cb=restart_cb,
            android_install_apk_cb=install_apk_cb,
        )
        if bundled_client_secret_json and str(bundled_client_secret_json).strip() and not api.gdrive_auth.has_client():
            try:
                parsed = json.loads(str(bundled_client_secret_json))
                cid, csec = parse_client_secret_json(parsed)
                api.gdrive_auth.save_client(cid, csec)
            except (ValueError, json.JSONDecodeError, OSError):
                pass
        proxy = JsApiProxy(api)
        exposed = {
            name: getattr(proxy, name)
            for name, val in inspect.getmembers(proxy)
            if not name.startswith("_") and callable(val)
        }

        _API_INSTANCE = api
        _PROXY_INSTANCE = proxy
        _EXPOSED_METHODS = exposed
        return _dumps({
            "ok": True,
            **get_android_platform_info(),
            "oauth_configured": api.gdrive_auth.has_client(),
            "android_version_code": api.android_version_code,
            "global_dir": str(global_dir),
            "books_dir": str(books_dir),
            "method_count": len(exposed),
        })


def dispatch_api(method_name: str, args_json: str = "[]") -> str:
    """Invoke a single public WorkshopAPI method via JsApiProxy and return JSON string."""
    clean_name = str(method_name or "").strip()
    if not clean_name or clean_name.startswith("_"):
        return _dumps({"ok": False, "error": f"허용되지 않은 메서드입니다: {clean_name}"})

    with _STATE_LOCK:
        fn = _EXPOSED_METHODS.get(clean_name)

    if fn is None:
        return _dumps({"ok": False, "error": f"백엔드 메서드를 찾을 수 없습니다: {clean_name}"})

    try:
        parsed_args = json.loads(args_json) if args_json else []
    except json.JSONDecodeError as exc:
        return _dumps({"ok": False, "error": f"잘못된 인자 JSON 형식입니다: {exc}"})

    if not isinstance(parsed_args, list):
        return _dumps({"ok": False, "error": "API 인자는 JSON 배열이어야 합니다."})

    try:
        result = fn(*parsed_args)
    except Exception as exc:
        return _dumps({"ok": False, "error": str(exc)})

    if isinstance(result, dict):
        return _dumps(result)
    return _dumps({"ok": True, "value": result})


def flush_android_backend() -> str:
    """Flush active SQLite journal and markdown snapshots when Android pauses."""
    with _STATE_LOCK:
        api = _API_INSTANCE
    if api is None:
        return _dumps({"ok": True, "flushed": 0})
    try:
        flushed = api.editor_store.flush_all() if api.editor_store is not None else 0
        return _dumps({"ok": True, "flushed": flushed})
    except Exception as exc:
        return _dumps({"ok": False, "error": str(exc)})


def shutdown_android_backend() -> str:
    """Flush and cleanly shut down the singleton backend when Android destroys the Activity."""
    global _API_INSTANCE, _PROXY_INSTANCE, _EXPOSED_METHODS
    with _STATE_LOCK:
        api = _API_INSTANCE
        _API_INSTANCE = None
        _PROXY_INSTANCE = None
        _EXPOSED_METHODS = {}
    if api is None:
        return _dumps({"ok": True, "flushed": 0})
    try:
        res = api.shutdown(run_close_backup=False)
        return _dumps(res if isinstance(res, dict) else {"ok": True})
    except Exception as exc:
        return _dumps({"ok": False, "error": str(exc)})
