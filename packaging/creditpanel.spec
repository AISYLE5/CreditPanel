# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the CreditPanel dashboard.

Build with ``python packaging/build.py`` or
``python -m PyInstaller --noconfirm packaging/creditpanel.spec``.
The output lands in ``dist/``. One-file mode: the app and the ``web/`` assets
are unpacked to a temp dir at runtime, which is exactly what the ``sys._MEIPASS``
branches in ``src/creditpanel/cli.py`` and ``creditpanel/core/paths.py`` expect.
"""
from pathlib import Path

ROOT = Path(SPECPATH).parent

# 版本资源：从 src/creditpanel/__init__.py 的 __version__ 生成，spec 里不写死版本号。
# 它只影响 exe 的属性页（右键 -> 属性 -> 详细信息），不影响程序行为。
import sys

sys.path.insert(0, str(ROOT / "packaging"))
import version_info

VERSION = version_info.build()

a = Analysis(
    [str(ROOT / "src" / "creditpanel" / "cli.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    # web/ is data, not Python: PyInstaller cannot discover it from imports,
    # so it must be collected explicitly into _MEIPASS/web.
    datas=[(str(ROOT / "web"), "web")],
    hiddenimports=[
        # uvicorn.run() resolves its loop / protocol / lifespan implementations
        # at runtime through "auto" modules, which static analysis cannot see.
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
        # cryptography's primitives are imported lazily inside functions, so
        # static analysis cannot see them either.
        "cryptography.hazmat.primitives.ciphers.aead",
        "cryptography.hazmat.primitives.ciphers",
        "cryptography.hazmat.primitives.asymmetric",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # This machine happens to have the whole scientific stack installed, but
    # the panel uses none of it. Excluding keeps the one-file build small.
    excludes=[
        "pandas", "numpy", "scipy", "matplotlib", "PIL",
        "pytest", "jupyter", "IPython", "jinja2", "sqlalchemy",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="CreditPanel",
    version=VERSION,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
