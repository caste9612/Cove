"""Prepara la cartella runtime/ con Python embedded + PySide6 + yt-dlp + winrt.

runtime/ non è versionato: si crea con questo script prima della prima build
e ogni volta che si aggiornano le dipendenze. Python ha versione e hash fissi,
i pacchetti versioni esatte, così due build danno lo stesso runtime.
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"

# Python embeddable ufficiale. La 3.14 riceve correzioni fino a ottobre 2027;
# PySide6 6.10 e winrt 3.2 la supportano. Per aggiornarla cambiare entrambe le
# righe: l'hash è quello dello zip scaricato da python.org.
PY_VER = "3.14.8"
EMBED_SHA256 = "a93abe456ab01bd96d7a085b3cdb6566b3063f4241360d114142fbdb07f0a310"
EMBED_URL = f"https://www.python.org/ftp/python/{PY_VER}/python-{PY_VER}-embed-amd64.zip"

# Pacchetti runtime a versione esatta, dipendenze comprese: cambiarle è un
# aggiornamento voluto. yt-dlp no: conviene l'ultimo al momento della build,
# e comunque Cove lo aggiorna da sé da PyPI (ytdlp/ accanto all'app).
RUNTIME_REQS = [
    "PySide6==6.10.3",
    "yt-dlp",
    # Controlli multimediali di Windows (SMTC) per i tasti Play/Pausa
    "winrt-Windows.Media.Playback==3.2.1",
    "winrt-Windows.Media==3.2.1",
    "winrt-Windows.Foundation==3.2.1",
    "winrt-runtime==3.2.1",
    "typing_extensions==4.16.0",
]

# Pacchetti / cartelle da rimuovere dopo l'install per ridurre dimensione
PRUNE_DIRS = [
    # PyInstaller e le sue dipendenze, se finiscono nel runtime
    "PyInstaller", "PyInstaller-*.dist-info", "_pyinstaller_hooks_contrib",
    "pyinstaller_hooks_contrib-*.dist-info", "altgraph", "altgraph-*.dist-info",
    "pefile.py", "peutils.py", "ordlookup", "pefile-*.dist-info",
    "win32ctypes", "pywin32_ctypes-*.dist-info", "packaging", "packaging-*.dist-info",
    "PIL", "pillow-*.dist-info",
    "pip", "pip-*.dist-info",
    "setuptools", "setuptools-*.dist-info", "pkg_resources", "_distutils_hack",
    # importa _distutils_hack: senza setuptools darebbe un errore a ogni avvio
    "distutils-precedence.pth",
]

PRUNE_QT_MODULES = [
    "Qt63D*", "Qt6Bluetooth*", "Qt6Charts*", "Qt6Concurrent*", "Qt6Data*",
    "Qt6DBus*", "Qt6Designer*", "Qt6Graphs*", "Qt6Help*", "Qt6HttpServer*",
    "Qt6Labs*", "Qt6Location*", "Qt6NetworkAuth*", "Qt6Nfc*", "Qt6OpenGL*",
    "Qt6Pdf*", "Qt6Positioning*", "Qt6PrintSupport*", "Qt6Qml*", "Qt6Quick*",
    "Qt6RemoteObjects*", "Qt6Scxml*", "Qt6Sensors*", "Qt6Serial*",
    "Qt6ShaderTools*", "Qt6SpatialAudio*", "Qt6Sql*", "Qt6StateMachine*",
    "Qt6Test*", "Qt6TextToSpeech*", "Qt6UiTools*", "Qt6VirtualKeyboard*",
    "Qt6Web*",
    "QtBluetooth*", "QtCharts*", "QtConcurrent*", "QtData*", "QtDBus*",
    "QtDesigner*", "QtGraphs*", "QtHelp*", "QtHttpServer*", "QtLabs*",
    "QtLocation*", "QtNetworkAuth*", "QtNfc*", "QtOpenGL*", "QtPdf*",
    "QtPositioning*", "QtPrintSupport*", "QtQml*", "QtQuick*",
    "QtRemoteObjects*", "QtScxml*", "QtSensors*", "QtSerial*",
    "QtSpatial*", "QtSql*", "QtStateMachine*", "QtTest*",
    "QtTextToSpeech*", "QtUiTools*", "QtVirtualKeyboard*", "QtWeb*", "Qt3D*",
    # moduli rimasti che Cove non usa (nessuna DLL tenuta li importa)
    "Qt6MultimediaQuick*", "Qt6MultimediaWidgets*", "QtMultimediaWidgets*",
    "Qt6SvgWidgets*", "QtSvgWidgets*", "Qt6Xml*", "QtXml*", "QtAxContainer*",
    "pyside6qml*",
]

# File di sviluppo di PySide6 e shiboken6 (strumenti, header, cmake, stub,
# traduzioni e risorse di moduli già tolti): a run-time non servono
PRUNE_PYSIDE_DEV = [
    "*.exe", "*.lib", "opengl32sw.dll", "translations", "resources", "qml",
    "metatypes", "include", "typesystems", "glue", "scripts", "doc", "lib",
    "QtAsyncio",
]
PRUNE_SHIBOKEN_DEV = ["*.lib", "include", "lib"]

PRUNE_PLUGINS = [
    "webview", "virtualkeyboard", "sqldrivers", "sceneparsers",
    "renderplugins", "printsupport", "position", "playlistformats",
    "assetimporters", "3dinputdevices", "designer", "geometryloaders",
    "qmltooling", "geoservices",
    "canbus", "qmllint", "renderers", "scxmldatamodel", "sensors",
    "texttospeech", "generic", "platforminputcontexts",
    "imageformats/qpdf.dll",
]


def download_embed() -> Path:
    dst = ROOT / "build" / f"python-{PY_VER}-embed.zip"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        print(f"Scarico {EMBED_URL} ...")
        with urllib.request.urlopen(EMBED_URL) as r:
            dst.write_bytes(r.read())
    digest = hashlib.sha256(dst.read_bytes()).hexdigest()
    if digest != EMBED_SHA256:
        dst.unlink()
        sys.exit(f"SHA-256 inatteso per {dst.name}: {digest}\n(atteso {EMBED_SHA256})")
    return dst


def extract_embed(zip_path: Path) -> None:
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    RUNTIME.mkdir()
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(RUNTIME)
    # Abilita site-packages (il file ._pth si chiama come la versione, es. python314._pth)
    pth = next(RUNTIME.glob("python3*._pth"))
    pth.write_text(f"{pth.stem}.zip\n.\nLib\\site-packages\n\nimport site\n", encoding="ascii")


def install_pip() -> None:
    """Installa pip nel runtime embedded scaricando get-pip.py."""
    get_pip = ROOT / "build" / "get-pip.py"
    if not get_pip.exists():
        with urllib.request.urlopen("https://bootstrap.pypa.io/get-pip.py") as r:
            get_pip.write_bytes(r.read())
    subprocess.run([str(RUNTIME / "python.exe"), str(get_pip), "--no-warn-script-location"], check=True)


def install_packages() -> None:
    site_pkgs = RUNTIME / "Lib" / "site-packages"
    site_pkgs.mkdir(parents=True, exist_ok=True)
    # --no-compile: niente __pycache__, che git ignora ma build.py copierebbe
    args = [str(RUNTIME / "python.exe"), "-m", "pip", "install",
            "--no-warn-script-location", "--no-cache-dir", "--no-compile"]
    subprocess.run(args + RUNTIME_REQS, check=True)


def _remove(p: Path) -> None:
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
    else:
        p.unlink(missing_ok=True)


def prune() -> None:
    # lanciatori .exe dei comandi installati da pip, man page e completamenti
    for name in ("Scripts", "share"):
        _remove(RUNTIME / name)
    for p in list(RUNTIME.rglob("__pycache__")):  # anche quelle dentro le wheel
        _remove(p)
    site_pkgs = RUNTIME / "Lib" / "site-packages"
    pyside = site_pkgs / "PySide6"
    for pat in PRUNE_DIRS:
        for p in site_pkgs.glob(pat):
            _remove(p)
    for pat in PRUNE_QT_MODULES + PRUNE_PYSIDE_DEV:
        for p in pyside.glob(pat):
            _remove(p)
    for pat in PRUNE_SHIBOKEN_DEV:
        for p in (site_pkgs / "shiboken6").glob(pat):
            _remove(p)
    for name in PRUNE_PLUGINS:
        _remove(pyside / "plugins" / name)
    for p in site_pkgs.rglob("*.pyi"):  # solo type hint per gli editor
        p.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prune-only", action="store_true",
                        help="applica solo la pulizia al runtime/ esistente")
    args = parser.parse_args()
    if not args.prune_only:
        zip_path = download_embed()
        extract_embed(zip_path)
        install_pip()
        install_packages()
    prune()
    sz = sum(p.stat().st_size for p in RUNTIME.rglob("*") if p.is_file())
    print(f"\nruntime/ pronto, totale {sz / (1024**2):.1f} MB")


if __name__ == "__main__":
    main()
