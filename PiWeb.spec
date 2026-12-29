# -*- mode: python ; coding: utf-8 -*-

import sys
from importlib.metadata import distribution
from pathlib import Path

root = Path(SPECPATH)

a = Analysis(
    [str(root / "launcher.py")],
    pathex=[str(root / "src")],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "unittest",
        "pydoc",
        "doctest",
        "html",
        "xmlrpc",
        "concurrent.futures.process",
        "multiprocessing",
    ],
    noarchive=False,
    optimize=2,
)
pyz = PYZ(a.pure)

# Keep the source license untouched. Give the extracted copy a real extension
# and keep dependency notices separate in the single-file archive.
notices = [("LICENSE.txt", str(root / "LICENSE"), "DATA")]
for filename in ("LICENSE.txt", "LICENSE"):
    python_license = Path(sys.base_prefix) / filename
    if python_license.is_file():
        notices.append(("licenses/Python.txt", str(python_license), "DATA"))
        break
builder = distribution("pyinstaller")
for item in builder.files or ():
    if item.name == "COPYING.txt":
        notices.append(("licenses/PyInstaller.txt", str(builder.locate_file(item)), "DATA"))
        break

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    notices,
    [],
    name="PiWeb",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(root / "assets" / "PiWeb.ico"),
    version=str(root / "version_info.txt"),
    manifest=str(root / "app.manifest"),
    uac_admin=False,
    uac_uiaccess=False,
)
