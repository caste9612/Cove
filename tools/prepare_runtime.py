"""Prepara la cartella runtime/ con Python + PySide6 + yt-dlp e i pacchetti
per i tasti multimediali del sistema.

- Windows: Python embedded ufficiale + winrt (controlli SMTC).
- Linux: Python di python-build-standalone + dbus-fast (MPRIS), per l'AppImage.

runtime/ non è versionato: si crea con questo script prima della prima build
e ogni volta che si aggiornano le dipendenze. Python ha versione e hash fissi,
i pacchetti versioni esatte, così due build danno lo stesso runtime.
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import os
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"
IS_WIN = sys.platform == "win32"

# Python embeddable ufficiale. La 3.14 riceve correzioni fino a ottobre 2027;
# PySide6 6.10 e winrt 3.2 la supportano. Per aggiornarla cambiare entrambe le
# righe: l'hash è quello dello zip scaricato da python.org.
PY_VER = "3.14.8"
EMBED_SHA256 = "a93abe456ab01bd96d7a085b3cdb6566b3063f4241360d114142fbdb07f0a310"
EMBED_URL = f"https://www.python.org/ftp/python/{PY_VER}/python-{PY_VER}-embed-amd64.zip"

# Versione 3D dei suoni (spatial.py): calcolo con la FFT e scrittura in Opus.
# soundfile porta con sé libsndfile; cffi e pycparser sono sue dipendenze.
SPATIAL_REQS = [
    "numpy==2.5.4",
    "soundfile==0.14.0",
    "cffi==2.1.1",
    "pycparser==3.12",
]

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
    *SPATIAL_REQS,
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

# numpy: a Cove serve il calcolo, non test, f2py e intestazioni C
PRUNE_NUMPY = ["tests", "*/tests", "*/*/tests", "f2py", "_core/include", "_core/lib",
               "random/_examples", "_pyinstaller"]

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

# ---- Linux ----

# Python di python-build-standalone (lo stesso che usano uv e rye): un
# interprete completo e rilocabile, compilato per glibc 2.17. Per aggiornarlo
# cambiare le tre righe: l'hash è quello pubblicato nella release.
LINUX_PY_VER = "3.14.10"
LINUX_PBS_TAG = "20261026"
LINUX_PBS_SHA256 = "4d3c16c59ed0802a3d1d34d8bce504b15ceeaff39d62dadecc6a9fa803412aed"
LINUX_PBS_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
    f"{LINUX_PBS_TAG}/cpython-{LINUX_PY_VER}%2B{LINUX_PBS_TAG}"
    "-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
)

LINUX_RUNTIME_REQS = [
    "PySide6==6.10.3",   # le wheel chiedono glibc 2.34: la base minima dell'AppImage
    "yt-dlp",
    # Controlli multimediali (MPRIS su D-Bus) per i tasti Play/Pausa
    "dbus-fast==5.2.0",
    *SPATIAL_REQS,
]

# Moduli Python di PySide6 che Cove importa: gli altri si tolgono, e con loro
# le librerie Qt che solo loro usavano
LINUX_KEEP_MODULES = {"QtCore", "QtGui", "QtWidgets", "QtMultimedia", "QtNetwork", "QtDBus"}

# Plugin Qt tenuti (cartella, o cartella/file). Wayland resta come ripiego
# se manca XWayland; platforminputcontexts serve a compose e ibus.
LINUX_KEEP_PLUGINS = [
    "platforms/libqxcb.so", "platforms/libqwayland.so", "platforms/libqwayland-generic.so",
    "platforms/libqwayland-egl.so", "platforms/libqoffscreen.so",
    "xcbglintegrations", "wayland-shell-integration", "wayland-decoration-client",
    "wayland-graphics-integration-client", "platformthemes", "platforminputcontexts",
    "multimedia", "imageformats", "iconengines",
]

# Librerie che Qt carica con dlopen (nessun NEEDED le nomina): sempre tenute.
# Le altre si tengono solo con il nome esatto che un NEEDED chiede: le wheel
# non hanno symlink, quindi libX.so, libX.so.6 e libX.so.6.10.3 sono copie.
LINUX_KEEP_LIBS = ["libQt6FFmpegStub-*"]

# Parti della libreria standard che Cove non usa
LINUX_PRUNE_STDLIB = ["test", "idlelib", "tkinter", "turtledemo", "ensurepip",
                      "lib-dynload/_tkinter*", "lib-dynload/_test*", "lib-dynload/xx*"]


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
    for pat in PRUNE_NUMPY:
        for p in (site_pkgs / "numpy").glob(pat):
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


# ============================ Linux ============================

def _site_packages_linux() -> Path:
    return next((RUNTIME / "lib").glob("python3.*/site-packages"))


def download_pbs() -> Path:
    dst = ROOT / "build" / f"cpython-{LINUX_PY_VER}-{LINUX_PBS_TAG}.tar.gz"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        print(f"Scarico {LINUX_PBS_URL} ...")
        with urllib.request.urlopen(LINUX_PBS_URL) as r:
            dst.write_bytes(r.read())
    digest = hashlib.sha256(dst.read_bytes()).hexdigest()
    if digest != LINUX_PBS_SHA256:
        dst.unlink()
        sys.exit(f"SHA-256 inatteso per {dst.name}: {digest}\n(atteso {LINUX_PBS_SHA256})")
    return dst


def extract_pbs(tar_path: Path) -> None:
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    tmp = ROOT / "build" / "pbs"
    shutil.rmtree(tmp, ignore_errors=True)
    with tarfile.open(tar_path) as t:
        t.extractall(tmp, filter="tar")
    (tmp / "python").rename(RUNTIME)  # l'archivio ha tutto sotto python/
    shutil.rmtree(tmp, ignore_errors=True)


def install_packages_linux() -> None:
    subprocess.run([str(RUNTIME / "bin" / "python3"), "-m", "pip", "install",
                    "--no-warn-script-location", "--no-cache-dir", "--no-compile",
                    *LINUX_RUNTIME_REQS], check=True)


def _needed(path: Path) -> list[str]:
    """Librerie NEEDED di un ELF (readelf, da binutils)."""
    out = subprocess.run(["readelf", "-d", str(path)], capture_output=True, text=True,
                         env={**os.environ, "LC_ALL": "C"}).stdout
    return [line.split("[", 1)[1].rstrip("]") for line in out.splitlines()
            if "(NEEDED)" in line and "[" in line]


def prune_linux() -> None:
    if not shutil.which("readelf"):
        sys.exit("Serve readelf (pacchetto binutils) per sfoltire il runtime.")
    for name in ("include", "share"):
        _remove(RUNTIME / name)
    for p in (RUNTIME / "bin").iterdir():  # solo l'interprete
        if not p.name.startswith("python3"):
            _remove(p)
    for p in list((RUNTIME / "lib").glob("lib*tcl*")) + list((RUNTIME / "lib").glob("lib*tk*")) \
            + list((RUNTIME / "lib").glob("tcl*")) + list((RUNTIME / "lib").glob("tk*")) \
            + list((RUNTIME / "lib").glob("itcl*")) + list((RUNTIME / "lib").glob("thread*")):
        _remove(p)
    stdlib = next((RUNTIME / "lib").glob("python3.*"))
    for pat in LINUX_PRUNE_STDLIB:
        for p in stdlib.glob(pat):
            _remove(p)
    for p in list(RUNTIME.rglob("__pycache__")):  # build.py li rigenera tutti
        _remove(p)

    site_pkgs = _site_packages_linux()
    for pat in PRUNE_DIRS:
        for p in site_pkgs.glob(pat):
            _remove(p)
    for pat in PRUNE_NUMPY:
        for p in (site_pkgs / "numpy").glob(pat):
            _remove(p)

    # PySide6: solo i moduli usati, poi le librerie Qt che servono a loro e
    # ai plugin tenuti (chiusura dei NEEDED)
    pyside = site_pkgs / "PySide6"
    qt = pyside / "Qt"
    for p in pyside.glob("Qt*.abi3.so"):
        if p.name.split(".")[0] not in LINUX_KEEP_MODULES:
            p.unlink()
    for name in ("include", "typesystems", "glue", "scripts", "doc", "QtAsyncio",
                 "assistant", "designer", "linguist", "lrelease", "lupdate", "qmlformat",
                 "qmllint", "qmlls", "qmlcachegen", "qmlimportscanner", "qmltyperegistrar",
                 "rcc", "uic", "balsam", "balsamui", "svgtoqml", "metaobjectdump.py",
                 "project.py", "lib", "qsb"):
        _remove(pyside / name)
    for p in pyside.glob("*.pyi"):
        p.unlink()
    for name in ("qml", "translations", "libexec", "resources", "metatypes", "modules",
                 "mkspecs", "include", "bin", "lib/cmake", "lib/pkgconfig", "lib/metatypes",
                 "lib/objects-RelWithDebInfo"):
        _remove(qt / name)

    plugins = qt / "plugins"
    keep_plugins = {plugins / k for k in LINUX_KEEP_PLUGINS}
    for d in [d for d in plugins.iterdir() if d.is_dir()]:
        if d in keep_plugins:
            continue
        if any(k.parent == d for k in keep_plugins):  # tiene solo alcuni file
            for f in d.iterdir():
                if f not in keep_plugins:
                    _remove(f)
        else:
            _remove(d)

    libdir = qt / "lib"
    roots = [p for p in pyside.glob("*.so*")] + [p for p in plugins.rglob("*.so")]
    roots += list((site_pkgs / "shiboken6").glob("*.so*"))
    keep = {p.name for pat in LINUX_KEEP_LIBS for p in libdir.glob(pat)}
    todo = list(roots) + [libdir / n for n in keep]
    while todo:
        for dep in _needed(todo.pop()):
            if dep not in keep and (libdir / dep).exists():
                keep.add(dep)
                todo.append(libdir / dep)
    for p in list(libdir.iterdir()):
        if p.name not in keep:
            _remove(p)
    for name in ("include", "lib"):
        _remove(site_pkgs / "shiboken6" / name)
    for p in site_pkgs.rglob("*.pyi"):
        p.unlink()


def smoke_test_linux() -> None:
    """Il runtime sfoltito deve ancora importare tutto e decodificare Opus."""
    code = (
        "import sys\n"
        "from PySide6.QtCore import QUrl, QTimer\n"
        "from PySide6.QtWidgets import QApplication\n"
        "from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput\n"
        "from PySide6 import QtNetwork, QtDBus\n"
        "import yt_dlp, dbus_fast\n"
        "app = QApplication([])\n"
        "p = QMediaPlayer(); a = QAudioOutput(); p.setAudioOutput(a)\n"
        "p.setSource(QUrl.fromLocalFile(sys.argv[1]))\n"
        "QTimer.singleShot(5000, lambda: app.exit(1))\n"
        "def on(s):\n"
        "    if s == QMediaPlayer.LoadedMedia: app.exit(0)\n"
        "    if s == QMediaPlayer.InvalidMedia: app.exit(2)\n"
        "p.mediaStatusChanged.connect(on)\n"
        "sys.exit(app.exec())\n"
    )
    # stesse impostazioni di app.py (il backend audio PipeWire di Qt 6.10 si blocca)
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_MEDIA_BACKEND": "ffmpeg",
           "QT_AUDIO_BACKEND": "pulseaudio"}
    try:
        r = subprocess.run([str(RUNTIME / "bin" / "python3"), "-I", "-c", code,
                            str(ROOT / "audio" / "drone.opus")], env=env, timeout=60)
    except subprocess.TimeoutExpired:
        sys.exit("Prova del runtime bloccata: Qt non risponde.")
    if r.returncode != 0:
        sys.exit(f"Prova del runtime fallita (codice {r.returncode}): sfoltito troppo?")
    print("Prova del runtime: import e decodifica Opus ok")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prune-only", action="store_true",
                        help="applica solo la pulizia al runtime/ esistente")
    args = parser.parse_args()
    if IS_WIN:
        if not args.prune_only:
            zip_path = download_embed()
            extract_embed(zip_path)
            install_pip()
            install_packages()
        prune()
    elif sys.platform.startswith("linux"):
        if not args.prune_only:
            extract_pbs(download_pbs())
            install_packages_linux()
        prune_linux()
        smoke_test_linux()
    else:
        sys.exit("Cove si costruisce su Windows o su Linux.")
    sz = sum(p.stat().st_size for p in RUNTIME.rglob("*") if p.is_file())
    print(f"\nruntime/ pronto, totale {sz / (1024**2):.1f} MB")


if __name__ == "__main__":
    main()
