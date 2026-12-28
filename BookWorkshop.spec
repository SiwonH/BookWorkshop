# -*- mode: python ; coding: utf-8 -*-

import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

webview_submodules = collect_submodules("webview")
pythonnet_submodules = collect_submodules("pythonnet")
clr_loader_submodules = collect_submodules("clr_loader")
docx_submodules = collect_submodules("docx")

webview_datas = collect_data_files("webview")
docx_datas = collect_data_files("docx")

hidden_imports = list(set([
    "webview",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "clr",
    "pythonnet",
    "clr_loader",
    "sqlite3",
    "ctypes",
    "ctypes.wintypes",
    "lxml",
    "lxml.etree",
    "lxml._elementpath",
    "docx",
    "docx.enum.style",
    "docx.enum.text",
    "docx.oxml",
    "docx.oxml.ns",
    "docx.shared",
    "http.server",
    "http.client",
    "urllib.request",
    "urllib.parse",
    "urllib.error",
    "ssl",
    "webbrowser",
    "zipfile",
    "difflib",
    "html",
    "mimetypes",
    "secrets",
    "unicodedata",
    "base64",
    "uuid",
    "tempfile",
    "shutil",
    "subprocess",
    "threading",
    "inspect",
    "json",
    "hashlib",
    "copy",
    "contextlib",
    "datetime",
    "re",
    "pathlib",
    "logging",
    "email",
    "xml.etree.ElementTree",
    "dataclasses",
    "enum",
    "argparse",
    "csv",
    "glob",
    "fnmatch",
    "queue",
    "traceback",
    "weakref",
    "platform",
] + webview_submodules + pythonnet_submodules + clr_loader_submodules + docx_submodules))

bundled_app_datas = []
src_app_dir = Path("app")
for root, dirs, files in os.walk(src_app_dir):
    dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
    root_path = Path(root)
    rel_dir = root_path.relative_to(src_app_dir).as_posix()
    dest_dir = "bundled_app/app" if rel_dir == "." else f"bundled_app/app/{rel_dir}"
    for fname in sorted(files):
        lower = fname.lower()
        if lower.endswith((".pyc", ".pyo")) or fname == ".DS_Store" or lower == "client_secret.json":
            continue
        bundled_app_datas.append((str(root_path / fname), dest_dir))

added_datas = bundled_app_datas + webview_datas + docx_datas
if Path("client_secret.json").is_file():
    added_datas.append(("client_secret.json", "."))

a = Analysis(
    ["launcher.py"],
    pathex=["."],
    binaries=[],
    datas=added_datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["app", "tkinter", "matplotlib", "numpy", "scipy", "pandas", "pytest"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="Leonor",
    icon="app/web/icon.ico",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
