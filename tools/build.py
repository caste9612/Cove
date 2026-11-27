"""Orchestra il build di Cove.

Windows:
- Cove.exe è un wrapper leggero (PyInstaller --onefile, no Qt) che lancia
  runtime/pythonw.exe app.py. Nessun bug DLL conflitti.
- runtime/  contiene il Python embedded ufficiale + PySide6 + yt-dlp
  (preparato in cartella runtime/ del repo).
- app.py, spatial.py, data/, icon.ico, audio/ stanno accanto a Cove.exe.

Linux (AppImage):
- dist/Cove.AppDir con AppRun (script che lancia runtime/bin/python3 app.py),
  cove.desktop, l'icona, app.py, mpris.py, spatial.py, data/, audio/ e runtime/ (Python di
  python-build-standalone + PySide6 + yt-dlp + dbus-fast).
- appimagetool (versione e hash fissati) lo impacchetta in un solo file.

Uso:
    python tools\\build.py              # Windows: build in dist/Cove/
    python tools\\build.py --installer  # ...e crea l'installer Inno
    python tools/build.py --appimage    # Linux: dist/Cove-X.Y.Z-x86_64.AppImage
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist" / "Cove"
BUILD = ROOT / "build"
VERSION_FILE = ROOT / "VERSION"
IS_WIN = sys.platform == "win32"

# Linux: AppDir e strumenti per l'AppImage (versioni e hash fissati)
APPDIR = ROOT / "dist" / "Cove.AppDir"
APPIMAGETOOL_URL = ("https://github.com/AppImage/appimagetool/releases/download/"
                    "1.9.1/appimagetool-x86_64.AppImage")
APPIMAGETOOL_SHA256 = "ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0"
# runtime dell'AppImage (type2, FUSE 3 linkato statico): la parte che monta il file
APPIMAGE_RUNTIME_URL = ("https://github.com/AppImage/type2-runtime/releases/download/"
                        "20251108/runtime-x86_64")
APPIMAGE_RUNTIME_SHA256 = "2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d"

APPRUN = """#!/bin/sh
# Avvia Cove con il Python dell'AppImage, isolato da quello del sistema
HERE="$(dirname "$(readlink -f "$0")")"
unset PYTHONHOME PYTHONPATH
export PYTHONNOUSERSITE=1
exec "$HERE/runtime/bin/python3" "$HERE/app.py" "$@"
"""

DESKTOP = """[Desktop Entry]
Type=Application
Name=Cove
GenericName=Audio di sottofondo
Comment=Audio di sottofondo nel system tray, anche più suoni insieme
Exec=Cove
Icon=cove
Categories=AudioVideo;Audio;Player;
Keywords=rumore bianco;pioggia;white noise;rain;ambient;youtube;
Terminal=false
StartupWMClass=Cove
X-AppImage-Version={version}
"""


def read_version() -> str:
    if VERSION_FILE.exists():
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    return "0.0.0"


def run(args, **kw) -> None:
    print(">", " ".join(str(a) for a in args))
    subprocess.run(args, check=True, **kw)


def clean() -> None:
    # build/ tiene anche i download fissati (Python, appimagetool): restano
    for d in (DIST.parent, BUILD / "launcher"):
        if d.exists():
            print(f"  rimuovo {d}")
            shutil.rmtree(d, ignore_errors=True)


def check_runtime() -> None:
    rt = ROOT / "runtime"
    if IS_WIN:
        ok = (rt / "pythonw.exe").exists() and (rt / "Lib" / "site-packages" / "PySide6").exists()
    else:
        ok = (rt / "bin" / "python3").exists() and any((rt / "lib").glob("python3.*/site-packages/PySide6"))
    if not ok:
        sys.exit(
            "Manca runtime/ con Python + PySide6.\n"
            "Esegui prima:  python tools/prepare_runtime.py"
        )


def build_launcher() -> None:
    """Compila launcher.py → dist/Cove/Cove.exe (onefile, no console)."""
    DIST.mkdir(parents=True, exist_ok=True)
    run([
        sys.executable, "-m", "PyInstaller",
        "--onefile", "--noconsole", "--noconfirm", "--clean",
        "--name", "Cove",
        "--icon", str(ROOT / "icon.ico"),
        "--distpath", str(DIST),
        "--workpath", str(BUILD / "launcher"),
        "--specpath", str(BUILD / "launcher"),
        str(ROOT / "launcher.py"),
    ])


def copy_payload() -> None:
    items = [
        ("app.py", DIST / "app.py"),
        ("spatial.py", DIST / "spatial.py"),
        ("data", DIST / "data"),
        ("icon.ico", DIST / "icon.ico"),
        ("audio", DIST / "audio"),
        ("runtime", DIST / "runtime"),
    ]
    for src_rel, dst in items:
        src = ROOT / src_rel
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        print(f"  -> {dst.relative_to(ROOT)}")


def inno_setup() -> None:
    import os
    iscc_candidates = [
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6" / "ISCC.exe",
    ]
    iscc = next((p for p in iscc_candidates if p.exists()), None)
    if not iscc:
        sys.exit("Inno Setup non trovato. Installa con: winget install JRSoftware.InnoSetup")
    run([str(iscc), f"/DAppVersion={read_version()}", "cove.iss"], cwd=ROOT)


# ============================ Linux: AppImage ============================

def _download_pinned(url: str, sha256: str, name: str) -> Path:
    dst = BUILD / name
    BUILD.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        print(f"  scarico {url}")
        with urllib.request.urlopen(url) as r:
            dst.write_bytes(r.read())
    digest = hashlib.sha256(dst.read_bytes()).hexdigest()
    if digest != sha256:
        dst.unlink()
        sys.exit(f"SHA-256 inatteso per {name}: {digest}\n(atteso {sha256})")
    dst.chmod(0o755)
    return dst


def build_appdir() -> None:
    APPDIR.mkdir(parents=True, exist_ok=True)
    for src_rel in ("app.py", "mpris.py", "spatial.py", "data", "icon.png", "audio", "runtime"):
        src, dst = ROOT / src_rel, APPDIR / src_rel
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        print(f"  -> {dst.relative_to(ROOT)}")
    apprun = APPDIR / "AppRun"
    apprun.write_text(APPRUN, encoding="utf-8")
    apprun.chmod(0o755)
    (APPDIR / "cove.desktop").write_text(DESKTOP.format(version=read_version()), encoding="utf-8")
    shutil.copy2(ROOT / "icon.png", APPDIR / "cove.png")
    (APPDIR / ".DirIcon").symlink_to("cove.png")
    # L'AppImage è in sola lettura: Python non potrebbe salvare i .pyc, e
    # ricompilerebbe tutto a ogni avvio. Li prepariamo qui.
    py = APPDIR / "runtime" / "bin" / "python3"
    run([str(py), "-I", "-m", "compileall", "-q", "-j", "0",
         str(APPDIR / "runtime" / "lib"), str(APPDIR / "mpris.py"), str(APPDIR / "spatial.py")])


def appimage() -> Path:
    tool = _download_pinned(APPIMAGETOOL_URL, APPIMAGETOOL_SHA256, "appimagetool-x86_64.AppImage")
    rt = _download_pinned(APPIMAGE_RUNTIME_URL, APPIMAGE_RUNTIME_SHA256, "appimage-runtime-x86_64")
    out = DIST.parent / f"Cove-{read_version()}-x86_64.AppImage"
    # estrai-ed-esegui: appimagetool funziona anche senza FUSE
    env = {**os.environ, "ARCH": "x86_64", "VERSION": read_version(),
           "APPIMAGE_EXTRACT_AND_RUN": "1"}
    run([str(tool), "--no-appstream", "--runtime-file", str(rt), str(APPDIR), str(out)], env=env)
    return out


def main_linux(args) -> None:
    print(f"== Build Cove v{read_version()} (Linux) ==")
    check_runtime()
    if not args.no_clean:
        clean()
    print("\n[1] AppDir...")
    build_appdir()
    sz = sum(p.stat().st_size for p in APPDIR.rglob("*") if p.is_file() and not p.is_symlink())
    print(f"  dist/Cove.AppDir totale: {sz / (1024**2):.1f} MB")
    if args.appimage:
        print("\n[2] AppImage...")
        out = appimage()
        print(f"\nFatto: {out.relative_to(ROOT)} ({out.stat().st_size / (1024**2):.1f} MB)")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--installer", action="store_true", help="Windows: installer Inno Setup")
    parser.add_argument("--appimage", action="store_true", help="Linux: AppImage")
    parser.add_argument("--no-clean", action="store_true")
    args = parser.parse_args()
    if not IS_WIN:
        main_linux(args)
        return

    print(f"== Build Cove v{read_version()} ==")
    check_runtime()
    if not args.no_clean:
        clean()
    print("\n[1] Launcher Cove.exe...")
    build_launcher()
    print("\n[2] Copia payload (runtime, app.py, spatial.py, data, audio, icon)...")
    copy_payload()
    if args.installer:
        print("\n[3] Inno Setup installer...")
        inno_setup()
    # report dimensione
    sz = sum(p.stat().st_size for p in DIST.rglob("*") if p.is_file())
    print(f"\nFatto. dist/Cove totale: {sz / (1024**2):.1f} MB")


if __name__ == "__main__":
    main()
