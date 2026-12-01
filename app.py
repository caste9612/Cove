"""
Cove — Tray app per scaricare audio YouTube alla massima qualità (Opus nativo)
e riprodurlo direttamente nel pannello, anche più file insieme (mixer).
Pensato per audio di concentrazione (rumore bianco, pioggia, drone ambient).
Gira su Windows e su Linux.
"""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

IS_WIN = sys.platform == "win32"

# Cartella dell'app: quella di app.py (su Windows Cove.exe avvia
# runtime\pythonw.exe app.py, su Linux l'AppRun dell'AppImage fa lo stesso)
APP_DIR = Path(__file__).resolve().parent
# Il Python incluso (runtime\python3xx._pth) non mette la cartella dello
# script in sys.path: senza questa riga spatial.py non si trova.
if str(APP_DIR) not in sys.path:
    sys.path.append(str(APP_DIR))


def _data_dir() -> Path:
    """Dove Cove scrive config, log, download e yt-dlp aggiornato. Su Windows
    è la cartella dell'app (installata per l'utente, quindi scrivibile); su
    Linux l'AppImage è in sola lettura, quindi ~/.local/share/Cove."""
    if IS_WIN:
        return APP_DIR
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "Cove"


DATA_DIR = _data_dir()
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass

# Forziamo il backend FFmpeg di QtMultimedia per supportare Opus/WebM
# senza dipendere dai codec installati nel sistema.
os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")
# Linux: uscita audio via PulseAudio (che PipeWire offre con pipewire-pulse).
# Il backend PipeWire nativo di Qt 6.10 a volte si blocca nel creare
# l'uscita audio, e con lui tutta l'app.
if not IS_WIN:
    os.environ.setdefault("QT_AUDIO_BACKEND", "pulseaudio")

# Su Wayland un'app non può scegliere dove mettere le sue finestre: il
# pannello finirebbe affiancato alle altre (nei compositor a tiling) o al
# centro. Con XWayland (xcb) resta una finestra flottante nell'angolo scelto;
# se XWayland manca si usa Wayland. Vale anche se QT_QPA_PLATFORM chiede
# Wayland per tutte le app Qt (lo fanno molte configurazioni); per forzare
# un'altra piattaforma solo per Cove c'è COVE_QT_PLATFORM.
if not IS_WIN:
    if os.environ.get("COVE_QT_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = os.environ["COVE_QT_PLATFORM"]
    elif os.environ.get("WAYLAND_DISPLAY") and os.environ.get("DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "xcb;wayland"

# ---- Logging a file fin dal boot: pythonw non ha console, quindi stdout e
# stderr andrebbero persi. Cattura anche le eccezioni non gestite.
def _early_log_setup() -> None:
    log_path = DATA_DIR / "cove.log"
    try:
        log_file = open(log_path, "a", encoding="utf-8", buffering=1)
    except OSError:
        return
    import datetime
    log_file.write(f"\n=== {datetime.datetime.now().isoformat()} avvio Cove ===\n")
    sys.stdout = log_file
    sys.stderr = log_file
    def _hook(et, ev, tb):
        log_file.write("FATAL:\n")
        traceback.print_exception(et, ev, tb, file=log_file)
        log_file.flush()
        sys.__excepthook__(et, ev, tb)
    sys.excepthook = _hook

_early_log_setup()

import ctypes
import hashlib
import importlib.metadata
import io
import json
import math
import operator
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field

from PySide6.QtCore import (
    Qt, QEasingCurve, QEvent, QLockFile, QObject, QPointF, QProcess,
    QProcessEnvironment, QPropertyAnimation, QRect, QRectF, QSize, QUrl, QTimer,
    QVariantAnimation, Signal, Slot,
)
from PySide6.QtGui import (
    QAction, QColor, QDesktopServices, QFont, QFontMetrics, QGuiApplication, QIcon,
    QPainter, QPainterPath, QPen, QPixmap, QPolygonF,
)
from PySide6.QtMultimedia import (
    QAudioBufferOutput, QAudioFormat, QAudioOutput, QAudioSink, QMediaDevices, QMediaPlayer,
    QtAudio,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QSlider, QStyle, QSystemTrayIcon, QVBoxLayout, QWidget,
)


# ============================ Config persistente ============================

CONFIG_PATH = DATA_DIR / "config.json"
BUILTIN_DIR = APP_DIR / "audio"
# Windows: i download stanno accanto ai suoni inclusi, nella cartella
# dell'app. Linux: l'AppImage è in sola lettura, quindi in DATA_DIR.
DEFAULT_DOWNLOAD_DIR = BUILTIN_DIR if IS_WIN else DATA_DIR / "audio"
# Suoni inclusi (tools/make_presets.py): sempre in libreria, in fondo, anche
# se la cartella di download è un'altra
BUILTIN_SOUNDS = ("phon.opus", "phon2.opus", "drone.opus", "pioggia.opus")

YT_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/\S+",
    re.IGNORECASE,
)
# Solo link a un singolo video (watch?v=, youtu.be/, shorts/, live/, embed/):
# playlist e canali scaricherebbero tutto. Un eventuale &list= lo ignora
# --no-playlist.
YT_VIDEO_RE = re.compile(
    r"https?://(?:(?:www\.|m\.|music\.)?youtube\.com/(?:watch\?(?:[^\s#]*&)?v=|shorts/|live/|embed/)"
    r"|youtu\.be/)[\w-]{11}\S*",
    re.IGNORECASE,
)


TRACK_VOLUME_DEFAULT = 70
PANEL_CORNERS = ("auto", "bottom-right", "top-right", "bottom-left", "top-left")


def _clamp_vol(v, default: int = TRACK_VOLUME_DEFAULT) -> int:
    """Un volume 0–100; un valore che non è un numero (config.json scritto
    a mano) vale default invece di far perdere tutte le impostazioni."""
    try:
        return max(0, min(100, int(v)))
    except (TypeError, ValueError, OverflowError):
        return default


def _as_dict(v) -> dict:
    return v if isinstance(v, dict) else {}


BUILTIN_PREFIX = "builtin:"


def path_key(p: str | Path) -> str:
    """Chiave unica e stabile di un file, usata anche in config.json. Lo
    stesso file può arrivare con percorsi scritti in modo diverso (relativo,
    maiuscole su Windows); quelli nella cartella audio dell'app valgono per
    nome, perché l'AppImage è montata ogni volta in un percorso diverso."""
    rp = Path(p).resolve()
    if os.path.normcase(str(rp.parent)) == os.path.normcase(str(BUILTIN_DIR.resolve())):
        return BUILTIN_PREFIX + rp.name
    return os.path.normcase(str(rp))


def path_from_key(key: str) -> Path:
    if key.startswith(BUILTIN_PREFIX):
        return BUILTIN_DIR / key[len(BUILTIN_PREFIX):]
    return Path(key)


@dataclass
class Config:
    download_dir: Path = DEFAULT_DOWNLOAD_DIR
    loop: bool = True
    volume: int = 70        # volume generale (master), 0–100
    # file del mix (path_key): all'avvio tornano nel mix in pausa
    mix: list[str] = field(default_factory=list)
    track_volumes: dict[str, int] = field(default_factory=dict)  # path_key → 0–100
    # angolo del pannello: "auto" lo mette dalla parte della barra di sistema
    panel_corner: str = "auto"
    welcomed: bool = False  # notifica "Cove attivo" già mostrata (solo al primo avvio)
    # suoni inclusi tolti dalla libreria (nomi file): non si cancellano, si
    # nascondono, e «Ripristina suoni inclusi» li rimette
    hidden_builtins: list[str] = field(default_factory=list)
    # 3D in cuffia: path_key → scena del suono (theta, dist, width, elev,
    # behind, motion); l'ambiente è uno per tutta la scena
    spatial: dict[str, dict] = field(default_factory=dict)
    spatial_room: str = "nessuno"
    spatial_on: bool = True   # False: tutto il mix senza 3D, per confrontare
    # scene salvate: {"name", "room", "sounds": [{"key", "volume", "scene"}]},
    # e il nome dell'ultima richiamata o salvata
    scenes: list[dict] = field(default_factory=list)
    scene_name: str = ""

    @classmethod
    def load(cls) -> "Config":
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                mix = [str(p) for p in data.get("mix", []) if p]
                if "mix" not in data and data.get("last_track"):  # config ≤ 0.2
                    mix = [path_key(data["last_track"])]
                corner = str(data.get("panel_corner", "auto"))
                return cls(
                    download_dir=Path(data.get("download_dir", str(DEFAULT_DOWNLOAD_DIR))),
                    loop=bool(data.get("loop", True)),
                    volume=_clamp_vol(data.get("volume", 70)),
                    mix=mix,
                    track_volumes={str(k): _clamp_vol(v)
                                   for k, v in _as_dict(data.get("track_volumes")).items()},
                    panel_corner=corner if corner in PANEL_CORNERS else "auto",
                    welcomed=bool(data.get("welcomed", False)),
                    hidden_builtins=[str(n) for n in data.get("hidden_builtins", [])
                                     if n in BUILTIN_SOUNDS],
                    spatial={str(k): v for k, v in _as_dict(data.get("spatial")).items()
                             if isinstance(v, dict)},
                    spatial_room=str(data.get("spatial_room", "nessuno")),
                    spatial_on=bool(data.get("spatial_on", True)),
                    scenes=clean_scenes(data.get("scenes")),
                    scene_name=str(data.get("scene_name", "")),
                )
            except Exception:
                pass
        return cls()

    def save(self) -> None:
        data = {"download_dir": str(self.download_dir), "loop": self.loop,
                "volume": self.volume, "mix": self.mix, "track_volumes": self.track_volumes,
                "panel_corner": self.panel_corner, "welcomed": self.welcomed,
                "hidden_builtins": self.hidden_builtins,
                "spatial": self.spatial, "spatial_room": self.spatial_room,
                "spatial_on": self.spatial_on, "scenes": self.scenes,
                "scene_name": self.scene_name}
        try:
            CONFIG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                   encoding="utf-8")
        except OSError as e:
            print(f"[config] salvataggio fallito: {e}", file=sys.stderr)


# ============================ Icona generata ============================

def _draw_play_icon(size: int, fg: str, bg: str) -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(bg))
    p.setPen(Qt.NoPen)
    inset = max(1, size // 32)
    radius = max(2, size // 5)
    p.drawRoundedRect(inset, inset, size - 2 * inset, size - 2 * inset, radius, radius)
    p.setBrush(QColor(fg))
    tri = QPolygonF([
        QPointF(size * 0.38, size * 0.28),
        QPointF(size * 0.74, size * 0.50),
        QPointF(size * 0.38, size * 0.72),
    ])
    p.drawPolygon(tri)
    p.end()
    return pix


def make_icon(fg: str = "#ff8a3d", bg: str = "#1a1410") -> QIcon:
    """Icona dell'app: icon.ico (Windows) o icon.png (Linux) se presenti,
    altrimenti la disegna."""
    for name in (("icon.ico", "icon.png") if IS_WIN else ("icon.png", "icon.ico")):
        if (APP_DIR / name).exists():
            return QIcon(str(APP_DIR / name))
    icon = QIcon()
    for s in (16, 20, 24, 32, 40, 48, 64, 128, 256):
        icon.addPixmap(_draw_play_icon(s, fg, bg))
    return icon


def _icon(size: int, paint) -> QIcon:
    """Icona disegnata da paint(painter, size) a 1x, 2x e 3x: Qt sceglie quella
    adatta allo schermo, così resta nitida anche con lo zoom al 125–200%."""
    icon = QIcon()
    for scale in (1, 2, 3):
        pix = QPixmap(size * scale, size * scale)
        pix.setDevicePixelRatio(scale)  # il disegno resta in coordinate logiche
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing)
        paint(p, size)
        p.end()
        icon.addPixmap(pix)
    return icon


def _pen(fg: str, width: float, cap=Qt.SquareCap) -> QPen:
    pen = QPen(QColor(fg))
    pen.setWidthF(width)
    pen.setCapStyle(cap)
    return pen


def _filled_play_icon(size: int = 18, fg: str = "#1a1410") -> QIcon:
    def paint(p: QPainter, s: int) -> None:
        p.setBrush(QColor(fg)); p.setPen(Qt.NoPen)
        p.drawPolygon(QPolygonF([QPointF(s * 0.30, s * 0.22), QPointF(s * 0.78, s * 0.50),
                                 QPointF(s * 0.30, s * 0.78)]))
    return _icon(size, paint)


def _filled_pause_icon(size: int = 18, fg: str = "#1a1410") -> QIcon:
    def paint(p: QPainter, s: int) -> None:
        p.setBrush(QColor(fg)); p.setPen(Qt.NoPen)
        bar_w, gap, h = s * 0.18, s * 0.12, s * 0.56
        y, cx = (s - h) / 2, s / 2
        p.drawRoundedRect(QRectF(cx - gap / 2 - bar_w, y, bar_w, h), 2, 2)
        p.drawRoundedRect(QRectF(cx + gap / 2, y, bar_w, h), 2, 2)
    return _icon(size, paint)


def _volume_icon(size: int = 16, fg: str = "#ff8a3d", muted: bool = False) -> QIcon:
    def paint(p: QPainter, s: int) -> None:
        p.setPen(_pen(fg, max(1.2, s / 12)))
        p.setBrush(QColor(fg))
        # speaker body (triangolo + base)
        p.drawPolygon(QPolygonF([
            QPointF(s * 0.15, s * 0.40), QPointF(s * 0.35, s * 0.40), QPointF(s * 0.55, s * 0.22),
            QPointF(s * 0.55, s * 0.78), QPointF(s * 0.35, s * 0.60), QPointF(s * 0.15, s * 0.60),
        ]))
        p.setBrush(Qt.NoBrush)
        if not muted:
            p.setPen(_pen(fg, max(1.0, s / 14)))
            p.drawArc(QRectF(s * 0.55, s * 0.30, s * 0.25, s * 0.40), -60 * 16, 120 * 16)
        else:  # X
            p.drawLine(QPointF(s * 0.65, s * 0.35), QPointF(s * 0.85, s * 0.65))
            p.drawLine(QPointF(s * 0.85, s * 0.35), QPointF(s * 0.65, s * 0.65))
    return _icon(size, paint)


def _repeat_icon(size: int = 16, fg: str = "#ff8a3d") -> QIcon:
    def paint(p: QPainter, size: int) -> None:
        p.setPen(_pen(fg, max(1.2, size / 11), Qt.RoundCap))
        s = size / 16
        # due frecce che chiudono un anello: in alto verso destra, in basso verso sinistra
        path = QPainterPath()
        path.moveTo(3 * s, 9 * s)
        path.lineTo(3 * s, 7 * s)
        path.quadTo(3 * s, 4.5 * s, 5.5 * s, 4.5 * s)
        path.lineTo(11 * s, 4.5 * s)
        path.moveTo(13 * s, 7 * s)
        path.lineTo(13 * s, 9 * s)
        path.quadTo(13 * s, 11.5 * s, 10.5 * s, 11.5 * s)
        path.lineTo(5 * s, 11.5 * s)
        p.drawPath(path)
        p.setPen(Qt.NoPen); p.setBrush(QColor(fg))
        p.drawPolygon(QPolygonF([QPointF(10.5 * s, 2.2 * s), QPointF(14 * s, 4.5 * s),
                                 QPointF(10.5 * s, 6.8 * s)]))
        p.drawPolygon(QPolygonF([QPointF(5.5 * s, 9.2 * s), QPointF(2 * s, 11.5 * s),
                                 QPointF(5.5 * s, 13.8 * s)]))
    return _icon(size, paint)


def make_folder_icon(size: int = 18, fg: str = "#ff8a3d") -> QIcon:
    def paint(p: QPainter, s: int) -> None:
        p.setPen(_pen(fg, max(1.2, s / 14)))
        p.setBrush(Qt.NoBrush)
        # corpo cartella
        p.drawRoundedRect(QRectF(s * 0.12, s * 0.30, s * 0.76, s * 0.52), 2, 2)
        # linguetta
        p.drawPolyline(QPolygonF([QPointF(s * 0.40, s * 0.30), QPointF(s * 0.18, s * 0.30),
                                  QPointF(s * 0.22, s * 0.20), QPointF(s * 0.44, s * 0.20),
                                  QPointF(s * 0.48, s * 0.30)]))
    return _icon(size, paint)


# ============================ yt-dlp ============================

# yt-dlp gira in un processo figlio, uno per download: così usa sempre la
# versione più recente disponibile, un download si annulla uccidendo il
# processo e l'interfaccia non condivide thread con yt-dlp. Le versioni nuove
# arrivano da PyPI in YTDLP_DIR, accanto all'app; finché non ce n'è una si usa
# quella inclusa in runtime/.

YTDLP_DIR = DATA_DIR / "ytdlp"
YTDLP_CHECK_EVERY = 24 * 3600   # secondi tra due controlli periodici su PyPI
YTDLP_RETRY_AFTER = 3600        # dopo un download fallito basta un'ora dall'ultimo

# Eseguito con "pythonw -c": il primo argomento è la cartella da mettere in
# testa a sys.path (vuota = yt-dlp del runtime), il resto va a yt-dlp.
_YTDLP_RUNNER = (
    "import sys\n"
    "lib = sys.argv.pop(1)\n"
    "if lib:\n"
    "    sys.path.insert(0, lib)\n"
    "import yt_dlp\n"
    "yt_dlp.main()\n"
)
_PROGRESS_TAG = "COVE-PROGRESS|"
_FILE_TAG = "COVE-FILE|"


def _ver_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def _installed_ytdlp() -> tuple[str, Path] | None:
    """Versione più recente scaricata in YTDLP_DIR (solo installazioni complete)."""
    best = None
    if YTDLP_DIR.is_dir():
        for d in YTDLP_DIR.iterdir():
            if (d / ".complete").exists() and (best is None or _ver_tuple(d.name) > _ver_tuple(best[0])):
                best = (d.name, d)
    return best


def current_ytdlp() -> tuple[str, Path | None]:
    """(versione, cartella) di yt-dlp da usare; cartella None = quello del runtime."""
    try:
        bundled = importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        bundled = "0"
    inst = _installed_ytdlp()
    if inst and _ver_tuple(inst[0]) >= _ver_tuple(bundled):
        return inst
    return bundled, None


def cleanup_ytdlp_dir() -> None:
    """All'avvio, quando nessun download è in corso: tiene solo la versione in
    uso e la cache, toglie le versioni vecchie e le installazioni interrotte."""
    if not YTDLP_DIR.is_dir():
        return
    keep = current_ytdlp()[1]
    for d in YTDLP_DIR.iterdir():
        if d.is_dir() and d.name != "cache" and d != keep:
            shutil.rmtree(d, ignore_errors=True)


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Cove (+https://github.com/caste9612/Cove)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def _pypi(name: str, version: str = "") -> dict:
    path = f"{name}/{version}" if version else name
    return json.loads(_fetch(f"https://pypi.org/pypi/{path}/json"))


def _wheel(meta: dict) -> tuple[str, str]:
    """(url, sha256) della wheel pura di un rilascio PyPI."""
    for f in meta["urls"]:
        if f["filename"].endswith("-py3-none-any.whl"):
            return f["url"], f["digests"]["sha256"]
    raise ValueError(f"nessuna wheel py3-none-any per {meta['info']['name']}")


def _python_ok(spec: str) -> bool:
    """Valuta requires_python (vincoli >=, >, <=, <). Un vincolo diverso blocca
    l'aggiornamento: meglio restare sulla versione che funziona."""
    ops = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}
    for part in filter(None, (s.strip() for s in spec.split(","))):
        m = re.fullmatch(r"(>=|>|<=|<)\s*([\d.]+)", part)
        if not m:
            return False
        want = _ver_tuple(m.group(2))
        if not ops[m.group(1)](sys.version_info[:len(want)], want):
            return False
    return True


class YtDlpUpdater(QObject):
    """Installa in YTDLP_DIR l'ultima yt-dlp di PyPI con la yt-dlp-ejs che
    richiede (gli script per le sfide JavaScript di YouTube, usati se c'è
    deno). La rete gira in un thread; la nuova versione vale dal download
    successivo."""

    updated = Signal(str, bool)   # versione, True se va notificata all'utente

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._busy = False

    def check(self, min_age: float = YTDLP_CHECK_EVERY, notify: bool = False) -> None:
        """Interroga PyPI se l'ultimo controllo riuscito ha più di min_age secondi."""
        try:
            age = time.time() - (YTDLP_DIR / "last_check").stat().st_mtime
        except OSError:
            age = float("inf")
        if self._busy or age < min_age:
            return
        self._busy = True
        threading.Thread(target=self._run, args=(notify,), daemon=True).start()

    def _run(self, notify: bool) -> None:
        try:
            version = self._install_latest()
            if version:
                print(f"[yt-dlp] installata la versione {version}", file=sys.stderr)
                self.updated.emit(version, notify)
        except Exception as e:  # rete assente, PyPI irraggiungibile, disco pieno…
            print(f"[yt-dlp] aggiornamento non riuscito: {type(e).__name__}: {e}", file=sys.stderr)
        finally:
            self._busy = False

    def _install_latest(self) -> str | None:
        meta = _pypi("yt-dlp")
        version = meta["info"]["version"]
        YTDLP_DIR.mkdir(parents=True, exist_ok=True)
        inst = _installed_ytdlp()
        requires = meta["info"].get("requires_python") or ""
        if inst and _ver_tuple(inst[0]) >= _ver_tuple(version):
            version = None
        elif not _python_ok(requires):
            print(f"[yt-dlp] la {version} richiede Python {requires}: serve un Cove aggiornato",
                  file=sys.stderr)
            version = None
        else:
            wheels = [_wheel(meta)]
            for req in meta["info"].get("requires_dist") or []:
                m = re.match(r"yt-dlp-ejs\s*==\s*([\w.]+)", req)
                if m:
                    wheels.append(_wheel(_pypi("yt-dlp-ejs", m.group(1))))
                    break
            tmp = YTDLP_DIR / f"{version}.tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            for url, sha256 in wheels:
                data = _fetch(url)
                if hashlib.sha256(data).hexdigest() != sha256:
                    raise ValueError(f"hash SHA-256 non valido: {url}")
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    z.extractall(tmp)
            (tmp / ".complete").touch()
            final = YTDLP_DIR / version
            shutil.rmtree(final, ignore_errors=True)
            tmp.rename(final)
        (YTDLP_DIR / "last_check").touch()
        return version


def _pythonw() -> str:
    """pythonw accanto all'interprete corrente: nessuna finestra console (su
    Linux non esiste e non serve, si usa l'interprete stesso)."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if IS_WIN and w.exists() else exe)


def reveal_in_file_manager(path: Path) -> None:
    """Apre il file manager sulla cartella di path, con path selezionato se
    è un file e il sistema lo permette."""
    if IS_WIN:
        if path.is_file():
            subprocess.Popen(["explorer", "/select,", str(path)])
        else:
            subprocess.Popen(["explorer", str(path)])
        return
    if path.is_file():
        # org.freedesktop.FileManager1 (Dolphin, Nautilus, Thunar, Nemo…)
        # apre la cartella con il file selezionato
        try:
            from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage
            fm = QDBusInterface("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1",
                                "org.freedesktop.FileManager1", QDBusConnection.sessionBus())
            if fm.isValid():
                reply = fm.call("ShowItems", [QUrl.fromLocalFile(str(path)).toString()], "")
                if reply.type() != QDBusMessage.ErrorMessage:
                    return
        except Exception as e:
            print(f"[file manager] {type(e).__name__}: {e}", file=sys.stderr)
        path = path.parent
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def _num(s: str) -> float:
    try:
        return float(s)
    except ValueError:  # yt-dlp scrive "NA" per i valori che non conosce
        return 0.0


def _progress_text(pct: float, speed: float, eta: float) -> str:
    speed_txt = f"{speed / 1048576:.1f} MB/s" if speed >= 1048576 else f"{speed / 1024:.0f} KB/s"
    m, s = divmod(int(eta), 60)
    return f"{pct:5.1f}%  •  {speed_txt}  •  ETA {m}:{s:02d}"


class Download(QObject):
    """Un download in un processo yt-dlp. Format bestaudio: lo stream audio
    nativo migliore (su YouTube Opus in webm), senza riconversione → qualità
    originale, file piccolo."""

    progress = Signal(int, float, str)       # row_id, percent, status_text
    finished = Signal(int, str, bool, str)   # row_id, file_path, ok, error
    cancelled = Signal(int)                  # row_id

    def __init__(self, row_id: int, url: str, out_dir: Path, parent: QObject | None = None):
        super().__init__(parent)
        self.row_id = row_id
        self.url = url
        self.out_dir = out_dir
        self._file = ""    # percorso finale, stampato da yt-dlp dopo lo spostamento
        self._part = ""    # file .part in scrittura, da togliere se si annulla
        self._error = ""
        self._cancelled = False
        self._buf = {"out": "", "err": ""}
        self._proc = QProcess(self)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONUTF8", "1")  # i titoli possono contenere qualsiasi carattere
        self._proc.setProcessEnvironment(env)
        self._proc.readyReadStandardOutput.connect(lambda: self._read("out"))
        self._proc.readyReadStandardError.connect(lambda: self._read("err"))
        self._proc.finished.connect(self._on_finished)
        self._proc.errorOccurred.connect(self._on_error)

    def start(self) -> None:
        version, lib = current_ytdlp()
        fields = ("downloaded_bytes", "total_bytes", "total_bytes_estimate", "speed", "eta",
                  "tmpfilename")
        progress = "|".join(f"%(progress.{f})s" for f in fields)
        args = [
            "-c", _YTDLP_RUNNER, str(lib or ""),
            "--format", "bestaudio/best",
            "--output", str(self.out_dir / "%(title)s.%(ext)s"),
            "--no-playlist", "--windows-filenames",
            "--no-mtime",  # data del file = data del download, non del video
            "--cache-dir", str(YTDLP_DIR / "cache"),
            "--color", "never", "--newline", "--progress",
            "--progress-template", f"download:{_PROGRESS_TAG}{progress}",
            "--print", f"after_move:{_FILE_TAG}%(filepath)s",
            "--", self.url,
        ]
        print(f"[yt-dlp {version}] {self.url}", file=sys.stderr)
        self._proc.start(_pythonw(), args)

    def cancel(self) -> None:
        self._cancelled = True
        self._proc.kill()

    def shutdown(self) -> None:
        """All'uscita dell'app: nessun processo orfano."""
        if self._proc.state() != QProcess.NotRunning:
            self.cancel()
            self._proc.waitForFinished(3000)

    def _read(self, channel: str, final: bool = False) -> None:
        data = (self._proc.readAllStandardOutput() if channel == "out"
                else self._proc.readAllStandardError())
        text = self._buf[channel] + bytes(data).decode("utf-8", "replace")
        if final:
            text += "\n"
        *lines, self._buf[channel] = text.split("\n")
        progress = None
        for line in lines:
            line = line.rstrip("\r")
            if line.startswith(_PROGRESS_TAG):
                progress = line[len(_PROGRESS_TAG):]  # conta solo l'ultimo del blocco
            elif line.startswith(_FILE_TAG):
                self._file = line[len(_FILE_TAG):]
            elif line:
                print(f"[yt-dlp] {line}", file=sys.stderr)
                if line.startswith("ERROR:"):
                    self._error = line[len("ERROR:"):].strip()
        if progress is not None:
            done, total, estimate, speed, eta, part = (progress.split("|") + [""] * 6)[:6]
            size = _num(total) or _num(estimate)
            pct = _num(done) / size * 100 if size else 0.0
            if part not in ("", "NA"):
                self._part = part
            self.progress.emit(self.row_id, pct, _progress_text(pct, _num(speed), _num(eta)))

    def _on_finished(self, code: int, _status) -> None:
        self._read("out", final=True)
        self._read("err", final=True)
        if self._cancelled:
            if self._part:
                try:
                    Path(self._part).unlink(missing_ok=True)
                except OSError:
                    pass
            self.cancelled.emit(self.row_id)
        elif code == 0 and self._file and Path(self._file).exists():
            self.finished.emit(self.row_id, self._file, True, "")
        else:
            self.finished.emit(self.row_id, "", False,
                               self._error or f"yt-dlp è terminato con codice {code}")

    def _on_error(self, err) -> None:
        if err == QProcess.FailedToStart:  # negli altri casi arriva anche finished
            self.finished.emit(self.row_id, "", False, "impossibile avviare yt-dlp")


# ============================ 3D in cuffia ============================

# Un suono in 3D non esce dalla sua uscita audio: il suo player passa l'audio
# decodificato (QAudioBufferOutput) a LiveEngine, che con spatial.py lo mette
# nel punto scelto intorno a chi ascolta e manda la somma di tutti i suoni in
# 3D a un'unica uscita. Il player resta quello di sempre: avanzamento,
# spostamenti e ripetizione funzionano come prima. spatial.py usa numpy e si
# carica solo al primo suono in 3D.

SPATIAL_ROOMS = (   # id per spatial.py, nome, cosa si sente
    ("nessuno", "Nessuno", "Solo i suoni, senza echi."),
    ("stanza", "Stanza", "Una stanza piccola: riflessioni corte e vicine."),
    ("baita", "Baita", "Pareti di legno: un'eco calda e breve."),
    ("sala", "Sala", "Uno spazio grande e alto: l'eco dura quasi tre secondi."),
    ("aperto", "Aperto", "All'aperto: solo un riflesso dal terreno."),
)
SPATIAL_HEIGHTS = ((-30, "Sotto"), (0, "Alla pari"), (30, "Sopra"))
SCENE_COLORS = ("#ff8a3d", "#72b4ff", "#f0cf6a", "#b8a0ff", "#8ad3c7", "#a3d67e", "#ff92b9")

LIVE_RATE = 48000
LIVE_BLOCK = 2048         # campioni: un blocco di calcolo ogni 43 ms
LIVE_BUFFER_S = 0.15      # audio pronto nell'uscita: margine contro i ritardi del pannello
LIVE_IDLE_S = 5           # tanto tempo senza suoni in 3D che si sentono: uscita e calcolo si fermano
ORBIT_DEG_S = 8.0         # «Gira intorno»: un giro intorno alla testa in 45 s
SWING_DEG = 60.0          # «Avanti e indietro»: tanto per lato da dove lo metti,
SWING_S = 16.0            # andata e ritorno in tanto
MOTIONS = (   # id, nome, cosa fa
    ("fermo", "Fermo", "Resta dove l'hai messo"),
    ("giro", "Gira intorno", "Gira piano intorno a te: un giro in 45 s"),
    ("pendolo", "Avanti e indietro",
     "Scorre avanti e indietro intorno a dove l'hai messo, fino a 60° per lato: "
     "andata e ritorno in 16 s"),
)
MOTION_IDS = tuple(m for m, _n, _t in MOTIONS)


def live_format() -> QAudioFormat:
    fmt = QAudioFormat()
    fmt.setSampleRate(LIVE_RATE)
    fmt.setChannelCount(2)
    fmt.setSampleFormat(QAudioFormat.Float)
    return fmt


def scene_of(d: dict) -> dict:
    """Solo i campi della scena di un suono, con i tipi giusti e nei limiti di
    spatial.py, arrotondati: due scene uguali a occhio sono uguali anche qui."""
    def num(name: str, default: float, lo: float, hi: float) -> float:
        try:
            v = float(d.get(name, default))
        except (TypeError, ValueError):
            v = default
        return min(hi, max(lo, v))
    theta = (num("theta", 0, -720, 720) + 180) % 360 - 180
    motion = d.get("motion")
    if motion not in MOTION_IDS:   # le scene di prima avevano solo il giro
        motion = "giro" if d.get("moving") else "fermo"
    return {"theta": int(round(theta)), "dist": round(num("dist", 2, 0.5, 5), 1),
            "width": round(num("width", 0.25, 0, 1), 2), "elev": int(num("elev", 0, -45, 75)),
            "behind": bool(d.get("behind", False)), "motion": motion}


SCENE_NAME_MAX = 40


def clean_scene_name(name: str) -> str:
    return " ".join(str(name).split())[:SCENE_NAME_MAX]


def clean_scenes(raw) -> list[dict]:
    """Le scene salvate lette da config.json, con i campi giusti e senza
    nomi doppi (contano anche maiuscole diverse)."""
    rooms = {r for r, _n, _t in SPATIAL_ROOMS}
    out, seen = [], set()
    for s in raw if isinstance(raw, list) else []:
        if not isinstance(s, dict):
            continue
        name = clean_scene_name(s.get("name", ""))
        if not name or name.casefold() in seen:
            continue
        sounds = []
        raw_sounds = s.get("sounds")
        for snd in raw_sounds if isinstance(raw_sounds, list) else []:
            if isinstance(snd, dict) and snd.get("key"):
                sc = snd.get("scene")
                sounds.append({"key": str(snd["key"]),
                               "volume": _clamp_vol(snd.get("volume", TRACK_VOLUME_DEFAULT)),
                               "scene": scene_of(sc) if isinstance(sc, dict) else None})
        room = str(s.get("room", "nessuno"))
        seen.add(name.casefold())
        out.append({"name": name, "room": room if room in rooms else "nessuno", "sounds": sounds})
    return out


def motion_theta(sc: dict, t: float) -> float:
    """La direzione, dopo t secondi, di un suono che si muove partendo da sc."""
    theta = float(sc["theta"])
    if sc["motion"] == "giro":
        theta += ORBIT_DEG_S * t
    elif sc["motion"] == "pendolo":
        theta += SWING_DEG * math.sin(2 * math.pi * t / SWING_S)
    return (theta + 180.0) % 360.0 - 180.0


def default_scene(theta: int = -35) -> dict:
    return scene_of({"theta": theta, "dist": 2.0, "width": 0.25})


def direction_text(theta: float) -> str:
    a = round(abs(theta))
    if a <= 10:
        return "davanti"
    if a >= 170:
        return "dietro"
    return f"{a}° a {'destra' if theta > 0 else 'sinistra'}"


def width_text(width: float) -> str:
    if width < 0.1:
        return "un punto"
    if width < 0.45:
        return "largo"
    if width < 0.85:
        return "molto largo"
    return "tutto intorno"


def scene_text(sc: dict) -> str:
    where = "tutto intorno" if sc["width"] >= 0.85 else direction_text(sc["theta"])
    return f"{where} · {sc['dist']:.1f} m".replace(".", ",")


class LiveEngine(QObject):
    """Il 3D in diretta: riceve l'audio dei suoni in 3D, lo filtra con
    spatial.LiveMix e lo suona su un'unica uscita, a blocchi da 43 ms nel
    thread principale. L'uscita tiene 0,15 s di margine, che è
    anche il ritardo con cui si sente uno spostamento."""

    _tail_ready = Signal(str, object)   # ambiente, coda (fatta in un thread)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._sp = None            # modulo spatial, caricato al primo suono in 3D
        self._np = None
        self._mix = None           # spatial.LiveMix
        self.error = ""            # perché il 3D non è disponibile
        self._room = "nessuno"
        self._tails: dict[str, object] = {}   # ambiente → coda pronta
        self._tail_busy: set[str] = set()
        self._sink: QAudioSink | None = None
        self._io = None
        self._device_id = b""
        self._retry_at = 0.0       # l'uscita non si è aperta: quando riprovare
        self._failed = False
        self._idle = 0             # campioni scritti senza suoni in 3D
        self._timer = QTimer(self)
        self._timer.setInterval(10)
        self._timer.timeout.connect(self._tick)
        self._tail_ready.connect(self._on_tail_ready)
        # come i player: l'uscita segue il dispositivo predefinito del sistema
        self._devices = QMediaDevices(self)
        self._devices.audioOutputsChanged.connect(self._follow_default_output)

    # ---- suoni ----

    def attach(self, key: str, scene: dict) -> bool:
        """Porta il suono key nel 3D; False se il 3D non è disponibile.
        L'uscita si apre quando un suono si sente (set_gain): un mix in
        pausa non la tiene aperta."""
        if not self._load():
            return False
        self._mix.add(key, self._scene(scene))
        return True

    def detach(self, key: str) -> None:
        if self._mix is not None:
            self._mix.remove(key)

    def set_scene(self, key: str, scene: dict) -> None:
        if self._mix is not None:
            self._mix.set_scene(key, self._scene(scene))

    def set_gain(self, key: str, gain: float) -> None:
        if self._mix is not None:
            self._mix.set_gain(key, gain)
            if gain > 0.0:
                self._start()

    def push(self, key: str, buf) -> None:
        """L'audio che il player di key ha appena suonato (QAudioBuffer)."""
        if self._mix is None or key not in self._mix.sources:
            return
        fmt = buf.format()
        if (fmt.sampleRate() != LIVE_RATE or fmt.channelCount() != 2
                or fmt.sampleFormat() != QAudioFormat.Float):
            return
        np = self._np
        self._mix.push(key, np.frombuffer(buf.constData(), dtype=np.float32).reshape(-1, 2).copy())

    def set_room(self, room: str) -> None:
        """L'ambiente di tutta la scena. La coda di una stanza nuova si prepara
        in un thread (fino a 0,2 s) e si sente appena pronta."""
        self._room = room
        if self._mix is None:
            return
        if room in self._tails or room == "nessuno":
            self._mix.set_room(room, self._tails.get(room))
        else:
            self._prepare_tail(room)

    def shutdown(self) -> None:
        self._timer.stop()
        self._close_sink()

    # ---- internals ----

    def _scene(self, d: dict):
        return self._sp.Scene(theta=d["theta"], dist=d["dist"], width=d["width"],
                              elev=d["elev"], room=self._room, behind=d["behind"])

    def _load(self) -> bool:
        if self._mix is not None:
            return True
        if self.error:
            return False
        try:
            import numpy
            import spatial
            self._np, self._sp = numpy, spatial
            self._mix = spatial.LiveMix(LIVE_BLOCK)
        except Exception as e:   # numpy o le misure della testa mancanti
            self.error = f"{type(e).__name__}: {e}"
            print(f"[3d] non disponibile: {self.error}", file=sys.stderr)
            return False
        self.set_room(self._room)
        return True

    def _prepare_tail(self, room: str) -> None:
        if room in self._tail_busy:
            return
        self._tail_busy.add(room)
        sp = self._sp

        def work() -> None:   # numpy lascia il GIL durante le FFT: l'audio non si ferma
            try:
                tail = sp.room_tail(room)
            except Exception as e:
                print(f"[3d] coda di {room}: {type(e).__name__}: {e}", file=sys.stderr)
                tail = None
            self._tail_ready.emit(room, tail)
        threading.Thread(target=work, daemon=True).start()

    def _on_tail_ready(self, room: str, tail) -> None:
        self._tail_busy.discard(room)
        self._tails[room] = tail
        if room == self._room and self._mix is not None:
            self._mix.set_room(room, tail)

    def _start(self) -> None:
        self._idle = 0
        if self._sink is None:
            self._open_sink()
        if not self._timer.isActive():
            self._timer.start()

    def _open_sink(self) -> None:
        """Apre l'uscita sul dispositivo predefinito. Se non si apre (cuffie
        spente, nessun dispositivo) _tick riprova una volta al secondo."""
        now = time.monotonic()
        if now < self._retry_at:
            return
        device = QMediaDevices.defaultAudioOutput()
        sink = io = None
        if not device.isNull():
            sink = QAudioSink(device, live_format(), self)
            sink.setBufferSize(int(LIVE_RATE * LIVE_BUFFER_S) * 8)
            io = sink.start()
        if io is None:
            if not self._failed:   # nel log una volta, non a ogni tentativo
                print(f"[3d] uscita non disponibile: {device.description() or 'nessuna'}; "
                      "riprovo", file=sys.stderr)
            self._failed = True
            self._retry_at = now + 1.0
            if sink is not None:
                sink.deleteLater()
            return
        self._failed = False
        self._sink, self._io, self._device_id = sink, io, bytes(device.id())
        print(f"[3d] uscita: {device.description()}", file=sys.stderr)

    def _close_sink(self) -> None:
        if self._sink is not None:
            self._sink.stop()
            self._sink.deleteLater()
        self._sink = self._io = None

    def _tick(self) -> None:
        if self._mix is None:
            return
        if self._sink is not None and self._sink.state() == QtAudio.State.StoppedState:
            # dispositivo staccato o errore: si riapre sul predefinito
            print(f"[3d] uscita interrotta: {self._sink.error()}", file=sys.stderr)
            self._close_sink()
        # il volume voluto: quello del momento (gain) cambia solo mentre si calcola
        audible = any(s.target for s in self._mix.sources.values())
        if self._sink is None:
            if not audible:   # niente da far sentire: si riprova quando servirà
                self._timer.stop()
                return
            self._open_sink()
            if self._sink is None:
                return
        block_bytes = LIVE_BLOCK * 8
        written = 0
        while self._sink.bytesFree() >= block_bytes and written < 8:
            self._io.write(self._mix.next_block().tobytes())
            written += 1
        if audible:
            self._idle = 0
        else:   # niente si sente (mix in pausa, muto o vuoto): le code dei
                # riverberi finiscono, poi tutto si ferma
            self._idle += written * LIVE_BLOCK
            if self._idle > LIVE_IDLE_S * LIVE_RATE:
                self._timer.stop()
                self._close_sink()

    def _follow_default_output(self) -> None:
        if self._sink is None:
            return
        default = QMediaDevices.defaultAudioOutput()
        if not default.isNull() and bytes(default.id()) != self._device_id:
            self._close_sink()
            self._open_sink()


# ============================ UI: riga della libreria ============================

_SLIDER_QSS = """
    QSlider::groove:horizontal { height: 4px; background: #1a1410; border-radius: 2px; }
    QSlider::sub-page:horizontal { background: #ff8a3d; border-radius: 2px; }
    QSlider::add-page:horizontal { background: #1a1410; border-radius: 2px; }
    QSlider::handle:horizontal {
        background: #fff4e8; width: 10px; height: 10px; margin: -4px 0; border-radius: 5px;
    }
    QSlider::handle:horizontal:hover { background: #ffffff; }
"""

# Barra di avanzamento di un suono del mix: più sottile e più chiara del volume
_SEEK_QSS = """
    QSlider#seek::groove:horizontal { height: 3px; background: #1a1410; border-radius: 1px; }
    QSlider#seek::sub-page:horizontal { background: #c9a98c; border-radius: 1px; }
    QSlider#seek::add-page:horizontal { background: #1a1410; border-radius: 1px; }
    QSlider#seek::handle:horizontal {
        background: #fff4e8; width: 8px; height: 8px; margin: -3px 0; border-radius: 4px;
    }
"""


class JumpSlider(QSlider):
    """Slider orizzontale che va dove lo clicchi (QSlider avanza a passi)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(Qt.Horizontal, parent)
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.maximum() > self.minimum():
            handle = self.style().pixelMetric(QStyle.PM_SliderLength, None, self)
            x = int(event.position().x()) - handle // 2
            value = QStyle.sliderValueFromPosition(
                self.minimum(), self.maximum(), x, max(1, self.width() - handle))
            self.setValue(value)
            self.sliderMoved.emit(value)
        super().mousePressEvent(event)


def _fmt_time(ms: int) -> str:
    s = max(0, ms) // 1000
    h, m, s = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _volume_box(size: int = 14) -> tuple[QWidget, QSlider, QLabel]:
    """Icona altoparlante + slider del volume + percentuale."""
    box = QWidget()
    lay = QHBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(6)
    icon = QLabel()
    icon.setPixmap(_volume_icon(size, "#c9a98c").pixmap(size, size))
    icon.setToolTip("Volume di questo suono")
    slider = JumpSlider()
    slider.setRange(0, 100)
    pct = QLabel()
    pct.setObjectName("pct")
    pct.setStyleSheet("color: #c9a98c; font-size: 10px;")
    pct.setFixedWidth(30)
    pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    lay.addWidget(icon)
    lay.addWidget(slider, 1)
    lay.addWidget(pct)
    return box, slider, pct


# Aspetto del pulsante play di una riga: fuori dal mix, nel mix in pausa, in riproduzione
_TOGGLE_QSS = {
    "off": "background: transparent; border: 1px solid #6e4d34;",
    "paused": "background: #6e4d34; border: 1px solid #6e4d34;",
    "playing": "background: #ff8a3d; border: 1px solid #ff8a3d;",
}
_TOGGLE_BASE_QSS = ("QPushButton {{ {bg} border-radius: 11px; padding: 0;"
                    " min-width: 22px; max-width: 22px; min-height: 22px; max-height: 22px; }}"
                    " QPushButton:hover {{ border: 1px solid #ffa66b; }}")


class DownloadRow(QFrame):
    """Riga del pannello. Un file in libreria ha il suo play/pausa e il suo
    volume nel mixer, più cartella ed elimina; un download mostra progresso,
    stato e Annulla e, finito, diventa una riga di libreria."""

    open_folder_requested = Signal(str)
    spatial_requested = Signal(str)       # file_path: apri la scena 3D su questo suono
    toggle_requested = Signal(str)        # file_path: entra/esce dal mix
    volume_requested = Signal(str, int)   # file_path, 0–100
    delete_requested = Signal(str)
    cancel_requested = Signal(int)
    dismiss_requested = Signal(int)

    def __init__(self, row_id: int, url: str = "", existing_file: str = "",
                 parent: QWidget | None = None):
        super().__init__(parent)
        self.row_id = row_id
        self.url = url
        self.file_path = existing_file
        self.key = path_key(existing_file) if existing_file else ""
        self.is_library = bool(existing_file)
        self._play_state = ""
        self.setObjectName("DownloadRow")
        self.setStyleSheet("""
            #DownloadRow { background: #2b2018; border-radius: 8px; }
            QLabel { color: #fff4e8; }
            QLabel#status { color: #c9a98c; font-size: 11px; }
            QProgressBar { background: #1a1410; border: none; border-radius: 4px; height: 6px; text-align: center; color: transparent; }
            QProgressBar::chunk { background: #ff8a3d; border-radius: 4px; }
            QPushButton { background: transparent; color: #ff8a3d; border: 1px solid #6e4d34; border-radius: 4px; padding: 2px 8px; font-size: 11px; }
            QPushButton:hover { background: #5a3e2a; }
            QPushButton#icon {
                border: none; padding: 0; color: #c9a98c;
                min-width: 22px; max-width: 22px; min-height: 22px; max-height: 22px;
            }
            QPushButton#icon:hover { color: #fff4e8; }
        """ + _SLIDER_QSS)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(4)

        # Riga 1: titolo, cartella, elimina
        top = QHBoxLayout()
        top.setSpacing(2)
        initial_title = Path(existing_file).name if existing_file else self._short_url(url)
        self.title_lbl = QLabel(initial_title)
        self.title_lbl.setWordWrap(False)
        self.title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._title_full = initial_title
        top.addWidget(self.title_lbl, 1)

        self.spatial_btn = QPushButton("3D")
        self.spatial_btn.setCursor(Qt.PointingHandCursor)
        self.spatial_btn.clicked.connect(lambda: self.spatial_requested.emit(self.file_path))
        self._spatial_state = ""
        self.set_spatial_state("none")
        top.addWidget(self.spatial_btn)
        top.addSpacing(4)

        self.open_btn = QPushButton()
        self.open_btn.setObjectName("icon")
        self.open_btn.setIcon(make_folder_icon(16, "#c9a98c"))
        self.open_btn.setIconSize(QSize(16, 16))
        self.open_btn.setToolTip("Mostra nella cartella")
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.del_btn = QPushButton("✕")
        self.del_btn.setObjectName("icon")
        self.del_btn.setToolTip("Elimina file")
        self.del_btn.setCursor(Qt.PointingHandCursor)
        top.addWidget(self.open_btn)
        top.addWidget(self.del_btn)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(100 if self.is_library else 0)

        # Riga 2: play/pausa e volume (libreria) oppure stato e Annulla (download)
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.toggle_btn = QPushButton()
        self.toggle_btn.setIconSize(QSize(12, 12))
        self.toggle_btn.setCursor(Qt.PointingHandCursor)
        self.vol_box, self.vol_slider, self.vol_pct = _volume_box()
        self.vol_slider.setValue(TRACK_VOLUME_DEFAULT)
        self._show_volume(TRACK_VOLUME_DEFAULT)
        self.status_lbl = QLabel("In coda…")
        self.status_lbl.setObjectName("status")
        self.status_lbl.setWordWrap(True)  # gli errori di yt-dlp possono essere lunghi
        self.status_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.cancel_btn = QPushButton("Annulla")
        bottom.addWidget(self.toggle_btn)
        bottom.addWidget(self.vol_box, 1)
        bottom.addWidget(self.status_lbl, 1)
        bottom.addWidget(self.cancel_btn)

        self.open_btn.clicked.connect(lambda: self.open_folder_requested.emit(self.file_path))
        self.toggle_btn.clicked.connect(lambda: self.toggle_requested.emit(self.file_path))
        self.vol_slider.valueChanged.connect(self._on_volume)
        self.cancel_btn.clicked.connect(lambda: self.cancel_requested.emit(self.row_id))
        self.del_btn.clicked.connect(self._on_del_clicked)

        lay.addLayout(top)
        lay.addWidget(self.progress)
        lay.addLayout(bottom)

        self.set_play_state("off")
        if self.is_library:
            self._show_library()
        else:
            for w in (self.spatial_btn, self.open_btn, self.del_btn, self.toggle_btn, self.vol_box):
                w.hide()

    @staticmethod
    def _short_url(url: str) -> str:
        m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url)
        return f"YouTube • {m.group(1)}" if m else url[:60]

    def _show_library(self) -> None:
        for w in (self.progress, self.cancel_btn, self.status_lbl):
            w.hide()
        for w in (self.spatial_btn, self.open_btn, self.del_btn, self.toggle_btn, self.vol_box):
            w.show()
        self.del_btn.setToolTip("Elimina file")

    def _apply_elided_title(self) -> None:
        fm = self.title_lbl.fontMetrics()
        avail = max(40, self.title_lbl.width() - 6)
        self.title_lbl.setText(fm.elidedText(self._title_full, Qt.ElideMiddle, avail))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply_elided_title()

    def _on_del_clicked(self) -> None:
        if self.is_library:
            self.delete_requested.emit(self.file_path)
        else:  # download fallito o annullato: toglie solo la riga
            self.dismiss_requested.emit(self.row_id)

    def _show_volume(self, value: int) -> None:
        self.vol_slider.setToolTip(f"Volume di questo suono: {value}%")
        self.vol_pct.setText(f"{value}%")

    def _on_volume(self, value: int) -> None:
        self._show_volume(value)
        self.volume_requested.emit(self.file_path, value)

    def _show_dismiss(self) -> None:
        self.progress.hide()
        self.cancel_btn.hide()
        self.del_btn.setToolTip("Rimuovi dalla lista")
        self.del_btn.show()

    # ---- stato nel mixer ----

    def set_play_state(self, state: str) -> None:
        """"off" fuori dal mix, "paused" nel mix in pausa, "playing" in riproduzione."""
        if state == self._play_state:
            return
        self._play_state = state
        self.toggle_btn.setStyleSheet(_TOGGLE_BASE_QSS.format(bg=_TOGGLE_QSS[state]))
        if state == "playing":
            self.toggle_btn.setIcon(_filled_pause_icon(12, "#1a1410"))
            self.toggle_btn.setToolTip("Togli dal mix")
        else:
            self.toggle_btn.setIcon(_filled_play_icon(12, "#fff4e8" if state == "paused" else "#ff8a3d"))
            self.toggle_btn.setToolTip("Riprendi il mix" if state == "paused" else "Aggiungi al mix")
        weight = "700" if state != "off" else "600"
        color = "#ffb27a" if state != "off" else "#fff4e8"
        self.title_lbl.setStyleSheet(f"font-weight: {weight}; font-size: 12px; color: {color};")
        if state != "off" and self.is_library:  # una nuova prova toglie l'errore
            self.status_lbl.hide()
            self.vol_box.show()

    def set_volume(self, value: int) -> None:
        self.vol_slider.blockSignals(True)
        self.vol_slider.setValue(value)
        self.vol_slider.blockSignals(False)
        self._show_volume(value)

    # ---- 3D ----

    _SPATIAL_LOOK = {   # aspetto, suggerimento
        "none": ("color: #c9a98c; background: transparent; border: 1px solid #6e4d34;",
                 "Metti questo suono in un punto intorno a te (3D in cuffia)"),
        "on": ("color: #1a1410; background: #ff8a3d; border: 1px solid #ff8a3d;",
               "In 3D: clicca per spostarlo"),
        "off": ("color: #ff8a3d; background: transparent; border: 1px solid #ff8a3d;",
                "Ha una posizione 3D, ma ora il 3D è spento"),
    }

    def set_spatial_state(self, state: str) -> None:
        """"none" senza 3D, "on" in 3D, "off" con una scena ma 3D spento."""
        if state == self._spatial_state:
            return
        self._spatial_state = state
        look, tip = self._SPATIAL_LOOK[state]
        self.spatial_btn.setStyleSheet(
            f"QPushButton {{ {look} border-radius: 9px; padding: 0 6px; font-size: 10px;"
            " font-weight: 700; min-height: 18px; max-height: 18px; min-width: 24px; }"
            " QPushButton:hover { border: 1px solid #ffa66b; }")
        self.spatial_btn.setToolTip(tip)

    # ---- download ----

    @Slot(float, str)
    def on_progress(self, pct: float, status: str) -> None:
        self.progress.setValue(int(pct))
        self.status_lbl.setText(status)

    @Slot(str, bool, str)
    def on_finished(self, file_path: str, ok: bool, error: str) -> None:
        if ok:
            self.file_path = file_path
            self.key = path_key(file_path)
            self._title_full = Path(file_path).name
            self.title_lbl.setToolTip(self._title_full)
            self._apply_elided_title()
            self.progress.setValue(100)
            self.is_library = True
            self._show_library()
        else:
            self.status_lbl.setText(f"Errore: {error}")
            self.status_lbl.setStyleSheet("color: #fca5a5; font-size: 11px;")
            self._show_dismiss()

    def on_cancelled(self) -> None:
        self.status_lbl.setText("Annullato")
        self.status_lbl.setStyleSheet("color: #c9a98c; font-size: 11px;")
        self._show_dismiss()

    def show_error(self, text: str) -> None:
        self.status_lbl.setText(text)
        self.status_lbl.setStyleSheet("color: #fca5a5; font-size: 11px;")
        self.status_lbl.show()
        if self.is_library:
            self.vol_box.hide()


# ============================ Mixer ============================

# Ogni file del mix ha il suo QMediaPlayer (backend FFmpeg) con la sua uscita
# audio: i flussi li somma il sistema audio. Volume effettivo di una traccia =
# volume della traccia × volume generale × dissolvenza.

class Track(QObject):
    """Un file del mix. Suona dalla sua uscita audio oppure, in 3D, passa il
    suo audio a LiveEngine: tra le due strade c'è una dissolvenza."""

    ended = Signal(str)          # key: finito (ripetizione spenta)
    failed = Signal(str, str)    # key, messaggio

    FADE_IN_MS = 400   # i preset sono loop senza fade nel file: partirebbero di colpo
    FADE_OUT_MS = 250
    ROUTE_MS = 400     # dall'uscita normale al 3D e ritorno
    _serial = 0

    def __init__(self, key: str, path: str, engine: LiveEngine, parent: QObject | None = None):
        super().__init__(parent)
        self.key = key
        self.path = path
        self.engine = engine
        # Nel 3D ogni Track ha un nome tutto suo: lo stesso file tolto e
        # rimesso subito ha due Track (una sta ancora sfumando) che non
        # devono scambiarsi l'audio né togliersi il posto a vicenda.
        Track._serial += 1
        self._ekey = f"{key}#{Track._serial}"
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        # L'audio decodificato arriva anche qui, al ritmo dell'uscita: serve
        # al 3D. Finché il suono non è in 3D non se ne fa niente.
        self._buffers = QAudioBufferOutput(live_format(), self)
        self._buffers.audioBufferReceived.connect(self._on_buffer)
        self.player.setAudioBufferOutput(self._buffers)
        self._gain = 0.0   # volume voluto, senza dissolvenza
        self._k = 0.0      # fattore della dissolvenza, 0–1
        self._x = 0.0      # quanto passa dal 3D, 0–1 (in mezzo: dissolvenza)
        self._x_target = 0.0
        self._after_fade = None   # "pause" o "dispose" a dissolvenza finita
        self.audio.setVolume(0.0)

        self._fade = QVariantAnimation(self)
        self._fade.valueChanged.connect(self._on_fade_step)
        self._fade.finished.connect(self._on_fade_done)
        self._route = QVariantAnimation(self)
        self._route.valueChanged.connect(self._on_route_step)
        self._route.finished.connect(self._on_route_done)

        self.player.playbackStateChanged.connect(self._on_state)
        self.player.mediaStatusChanged.connect(self._on_status)
        self.player.errorOccurred.connect(self._on_error)
        self.player.setSource(QUrl.fromLocalFile(str(Path(path).resolve())))

    def set_loop(self, on: bool) -> None:
        self.player.setLoops(QMediaPlayer.Loops.Infinite if on else QMediaPlayer.Loops.Once)

    def set_gain(self, gain: float) -> None:
        self._gain = gain
        self._apply()

    def set_muted(self, muted: bool) -> None:
        self.audio.setMuted(muted)
        self._apply()

    # ---- 3D ----

    def is_spatial(self) -> bool:
        return self._x_target > 0.0

    def set_spatial(self, scene: dict | None, instant: bool = False) -> bool:
        """In 3D con questa scena, o None per l'uscita normale. False se il 3D
        non è disponibile (il suono resta normale)."""
        if scene is not None:
            if self._x == 0.0 and self._x_target == 0.0:
                if not self.engine.attach(self._ekey, scene):
                    return False
            else:
                self.engine.set_scene(self._ekey, scene)
        target = 1.0 if scene is not None else 0.0
        if target == self._x_target:
            return True
        self._x_target = target
        self._route.stop()
        if instant:
            self._x = target
            self._apply()
            self._on_route_done()
        else:
            self._route.setStartValue(self._x)
            self._route.setEndValue(target)
            self._route.setDuration(max(1, int(self.ROUTE_MS * abs(target - self._x))))
            self._route.start()
        return True

    def _on_route_step(self, x: float) -> None:
        self._x = x
        self._apply()

    def _on_route_done(self) -> None:
        if self._x_target == 0.0:
            self.engine.detach(self._ekey)

    def _on_buffer(self, buf) -> None:
        if self._x > 0.0 or self._x_target > 0.0:
            self.engine.push(self._ekey, buf)

    # ---- riproduzione ----

    def play(self) -> None:
        self._after_fade = None
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            if self._k < 1.0:  # interrompe una dissolvenza in uscita
                self._start_fade(1.0, self.FADE_IN_MS)
        else:
            # a zero finché non suona davvero: lì _on_state avvia la dissolvenza
            self._fade.stop()
            self._k = 0.0
            self._apply()
            self.player.play()

    def pause(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlayingState:
            self._after_fade = "pause"
            self._start_fade(0.0, self.FADE_OUT_MS)
        else:
            self.player.pause()

    def remove(self, fade: bool = True) -> None:
        """Ferma la traccia e libera il file (finché il player lo tiene aperto
        Windows non lo lascia eliminare)."""
        if fade and self.player.playbackState() == QMediaPlayer.PlayingState:
            self._after_fade = "dispose"
            self._start_fade(0.0, self.FADE_OUT_MS)
        else:
            self._dispose()

    def _dispose(self) -> None:
        self._fade.stop()
        self._route.stop()
        if self._x > 0.0 or self._x_target > 0.0:
            self.engine.detach(self._ekey)
        self._x = self._x_target = 0.0
        for sig in (self.player.playbackStateChanged, self.player.mediaStatusChanged,
                    self.player.errorOccurred, self._buffers.audioBufferReceived):
            sig.disconnect()
        self.player.stop()
        self.player.setSource(QUrl())
        self.deleteLater()

    def _apply(self) -> None:
        # dissolvenza a potenza costante: le due strade non sono in fase
        g = self._gain * self._k
        a = self._x * math.pi / 2
        self.audio.setVolume(g * math.cos(a))
        if self._x > 0.0 or self._x_target > 0.0:
            self.engine.set_gain(self._ekey, 0.0 if self.audio.isMuted() else g * math.sin(a))

    def _start_fade(self, end: float, ms: int) -> None:
        self._fade.stop()
        self._fade.setStartValue(self._k)
        self._fade.setEndValue(end)
        self._fade.setDuration(max(1, int(ms * abs(end - self._k))))
        self._fade.start()

    def _on_fade_step(self, k: float) -> None:
        self._k = k
        self._apply()

    def _on_fade_done(self) -> None:
        action, self._after_fade = self._after_fade, None
        if action == "pause":
            self.player.pause()
        elif action == "dispose":
            self._dispose()

    def _on_state(self, state) -> None:
        if state == QMediaPlayer.PlayingState and self._after_fade is None and self._k < 1.0:
            self._start_fade(1.0, self.FADE_IN_MS)

    def _on_status(self, status) -> None:
        if status == QMediaPlayer.EndOfMedia:
            self.ended.emit(self.key)

    def _on_error(self, err, msg: str) -> None:
        if err != QMediaPlayer.NoError:
            self.failed.emit(self.key, msg or str(err))


class Mixer(QObject):
    """Il mix: i file attivi, ognuno con il suo volume, più volume generale,
    muto e ripetizione. Play/pausa generale ferma e riprende tutto il mix;
    togliere un file dal mix lo ferma e basta."""

    track_state_changed = Signal(str)    # key: lo stato della sua riga è cambiato
    changed = Signal()                   # riepilogo cambiato (titoli, play/pausa)
    track_failed = Signal(str, str)      # key, messaggio
    volume_changed = Signal(str, int)    # key, volume della traccia 0–100
    spatial_changed = Signal(str)        # key ("" = tutti): scena 3D o confronto cambiati
    orbit_moved = Signal()               # i suoni che si muovono si sono spostati
    scenes_changed = Signal()            # scene salvate: elenco o scena attuale cambiati
    scene_recalled = Signal()            # una scena salvata è tornata nel mix

    def __init__(self, config: Config, parent: QObject | None = None):
        super().__init__(parent)
        self.config = config
        self._tracks: dict[str, Track] = {}   # in ordine di ingresso nel mix
        self._paused = True
        self._muted = False

        # Volumi salvati a slider fermo, non a ogni passo
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(1000)
        self._save_timer.timeout.connect(self.config.save)

        # L'uscita segue il dispositivo predefinito del sistema: QAudioOutput
        # resta su quello che c'era alla sua creazione, quindi cuffie o casse
        # scelte con Cove aperto non sarebbero usate fino al riavvio.
        # audioOutputsChanged arriva anche quando cambia il predefinito.
        self._devices = QMediaDevices(self)
        self._devices.audioOutputsChanged.connect(self._follow_default_output)

        # 3D in cuffia: i suoni con una scena passano da qui
        self.engine = LiveEngine(self)
        self.engine.set_room(self.config.spatial_room)
        # i suoni che si muovono: da quanti secondi e la direzione del
        # momento; non si salvano
        self._motion_t: dict[str, float] = {}
        self._live_theta: dict[str, float] = {}
        self._orbit = QTimer(self)
        self._orbit.setInterval(100)
        self._orbit.timeout.connect(self._move_orbits)

    # ---- 3D ----

    def is_spatial(self, key: str) -> bool:
        """Il suono suona in 3D."""
        t = self._tracks.get(key)
        return bool(t and t.is_spatial())

    def scene(self, key: str) -> dict | None:
        """La scena 3D salvata di key (anche se ora il confronto la spegne)."""
        sc = self.config.spatial.get(key)
        return scene_of(sc) if sc else None

    def live_theta(self, key: str) -> float | None:
        """Dove si trova adesso un suono che si muove."""
        return self._live_theta.get(key)

    def set_scene(self, key: str, scene: dict | None) -> None:
        """La scena 3D di key; None lo fa tornare normale. Si sente subito."""
        old = self.scene(key)
        if scene is None:
            self.config.spatial.pop(key, None)
        else:
            self.config.spatial[key] = scene_of(scene)
        new = self.scene(key)
        if not (old and new and old["theta"] == new["theta"] and old["motion"] == new["motion"]):
            self._stop_motion(key)   # spostato o cambiato movimento: riparte da qui
        if scene is not None and not self.config.spatial_on:
            # chi sposta un suono vuole sentirlo: si esce dal confronto «Senza 3D»
            self.set_spatial_on(True)
        else:
            self._save_timer.start()
            self._route(key)
        self.spatial_changed.emit(key)

    def set_spatial_on(self, on: bool) -> None:
        """Tutto il mix in 3D, o tutto senza (per confrontare)."""
        print(f"[3d] {'acceso' if on else 'spento'}", file=sys.stderr)
        self.config.spatial_on = on
        self.config.save()
        for key in list(self._tracks):
            self._route(key)
        self.spatial_changed.emit("")

    def set_room(self, room: str) -> None:
        """L'ambiente di tutta la scena."""
        self.config.spatial_room = room
        self._save_timer.start()
        self.engine.set_room(room)
        self.spatial_changed.emit("")

    def _active_scene(self, key: str) -> dict | None:
        return self.scene(key) if self.config.spatial_on else None

    def _route(self, key: str, instant: bool = False) -> None:
        t = self._tracks.get(key)
        if t is not None:
            sc = self._active_scene(key)
            if sc is not None and key in self._live_theta:   # si muove: resta dov'è arrivato
                sc = {**sc, "theta": self._live_theta[key]}
            t.set_spatial(sc, instant)   # se il 3D manca, l'errore è già nel log
        self._update_orbit_timer()
        self.changed.emit()   # le strisce dicono «3D»

    def _update_orbit_timer(self) -> None:
        moving = not self._paused and any(
            self.is_spatial(k) and (self._active_scene(k) or {}).get("motion", "fermo") != "fermo"
            for k in self._tracks)
        if moving and not self._orbit.isActive():
            self._orbit.start()
        elif not moving:
            self._orbit.stop()

    def _move_orbits(self) -> None:
        if self._paused:
            return
        for key in self._tracks:
            sc = self._active_scene(key)
            if sc and sc["motion"] != "fermo" and self.is_spatial(key):
                t = self._motion_t.get(key, 0.0) + self._orbit.interval() / 1000
                self._motion_t[key] = t
                theta = motion_theta(sc, t)
                self._live_theta[key] = theta
                self._tracks[key].set_spatial({**sc, "theta": theta})
        self.orbit_moved.emit()

    def _stop_motion(self, key: str) -> None:
        self._motion_t.pop(key, None)
        self._live_theta.pop(key, None)

    # ---- scene salvate ----
    # Una scena è il mix com'è: quali suoni, i loro volumi, dove sono e come
    # si muovono, e l'ambiente. Volume generale e ripetizione restano fuori.

    def saved_scenes(self) -> list[str]:
        return [s["name"] for s in self.config.scenes]

    def _find_scene(self, name: str) -> dict | None:
        k = clean_scene_name(name).casefold()
        return next((s for s in self.config.scenes if s["name"].casefold() == k), None) if k else None

    def has_scene(self, name: str) -> bool:
        return self._find_scene(name) is not None

    def current_scene(self) -> str:
        """L'ultima scena richiamata o salvata, se esiste ancora."""
        s = self._find_scene(self.config.scene_name)
        return s["name"] if s else ""

    def scene_modified(self) -> bool:
        """Il mix non è più com'era nella scena attuale."""
        s = self._find_scene(self.config.scene_name)
        if s is None:
            return False
        def norm(room: str, sounds: list[dict]):
            return room, sorted((x["key"], x["volume"], json.dumps(x["scene"], sort_keys=True))
                                for x in sounds)
        saved = [x for x in s["sounds"] if path_from_key(x["key"]).is_file()]  # i file spariti non contano
        now = self._snapshot()
        return norm(s["room"], saved) != norm(now["room"], now["sounds"])

    def _snapshot(self) -> dict:
        return {"room": self.config.spatial_room,
                "sounds": [{"key": k,
                            "volume": self.config.track_volumes.get(k, TRACK_VOLUME_DEFAULT),
                            "scene": self.scene(k)} for k in self._tracks]}

    def save_scene(self, name: str) -> str:
        """Salva il mix come scena; con il nome di una che c'è già la
        sostituisce. Ritorna il nome usato ("" se non c'è niente da salvare)."""
        name = clean_scene_name(name)
        if not name or not self._tracks:
            return ""
        scene = {"name": name, **self._snapshot()}
        old = self._find_scene(name)
        if old is None:
            self.config.scenes.append(scene)
        else:
            self.config.scenes[self.config.scenes.index(old)] = scene
        self.config.scene_name = name
        self.config.save()
        self.scenes_changed.emit()
        return name

    def delete_scene(self, name: str) -> None:
        s = self._find_scene(name)
        if s is None:
            return
        self.config.scenes.remove(s)
        if self._find_scene(self.config.scene_name) is None:
            self.config.scene_name = ""
        self.config.save()
        self.scenes_changed.emit()

    def recall_scene(self, name: str) -> tuple[int, int]:
        """Rimette nel mix una scena salvata e lo fa suonare: i suoni che non
        ne fanno parte escono, gli altri tornano con volume, posizione e
        movimento della scena; l'ambiente è il suo e il 3D si accende.
        Ritorna (suoni tornati, suoni che non ci sono più). Se non ne torna
        nessuno il mix resta com'era."""
        s = self._find_scene(name)
        if s is None:
            return 0, 0
        wanted, missing = [], 0
        for snd in s["sounds"]:
            p = path_from_key(snd["key"])
            if p.is_file():
                wanted.append((path_key(p), str(p), snd))
            else:
                missing += 1
        if not wanted:
            return 0, missing
        keys = {k for k, _p, _s in wanted}
        for key in [k for k in self._tracks if k not in keys]:
            self._remove(key, fade=True)
        self.config.spatial_room = s["room"]
        self.engine.set_room(s["room"])
        self.config.spatial_on = True
        for key, path, snd in wanted:
            self.config.track_volumes[key] = snd["volume"]
            if snd["scene"]:
                self.config.spatial[key] = scene_of(snd["scene"])
            else:
                self.config.spatial.pop(key, None)
            self._stop_motion(key)
            if key in self._tracks:
                self._tracks[key].set_gain(self._gain(key))
                self._route(key)
            else:
                self._add(path)
            self.volume_changed.emit(key, snd["volume"])
        self.config.scene_name = s["name"]
        self._save_mix()   # salva anche il resto della configurazione
        self.play_all()
        self.spatial_changed.emit("")
        self.scenes_changed.emit()
        self.scene_recalled.emit()
        print(f"[scene] richiamata «{s['name']}»: {len(wanted)} suoni"
              + (f", {missing} spariti" if missing else ""), file=sys.stderr)
        return len(wanted), missing

    # ---- stato ----

    def state(self, key: str) -> str:
        """Stato della riga di key: "off", "paused" o "playing"."""
        if key not in self._tracks:
            return "off"
        return "paused" if self._paused else "playing"

    def is_playing(self) -> bool:
        return bool(self._tracks) and not self._paused

    def titles(self) -> list[str]:
        return [Path(t.path).stem for t in self._tracks.values()]

    def playback_state(self) -> QMediaPlayer.PlaybackState:
        if self.is_playing():
            return QMediaPlayer.PlayingState
        return QMediaPlayer.PausedState if self._tracks else QMediaPlayer.StoppedState

    def volume(self, path: str) -> int:
        return self.config.track_volumes.get(path_key(path), TRACK_VOLUME_DEFAULT)

    def muted(self) -> bool:
        return self._muted

    def keys(self) -> list[str]:
        return list(self._tracks)

    def track_path(self, key: str) -> str:
        t = self._tracks.get(key)
        return t.path if t else ""

    def position(self, key: str) -> tuple[int, int]:
        """(posizione, durata) in ms; durata 0 se non ancora nota."""
        t = self._tracks.get(key)
        if not t:
            return 0, 0
        return t.player.position(), max(0, t.player.duration())

    def seek(self, key: str, ms: int) -> None:
        t = self._tracks.get(key)
        if t and t.player.isSeekable():
            t.player.setPosition(max(0, ms))

    def remove_track(self, key: str) -> None:
        """Toglie un suono dal mix (con dissolvenza), anche se il mix è in pausa."""
        self._remove(key, fade=True)

    # ---- comandi ----

    def toggle_track(self, path: str) -> None:
        """Il pulsante di una riga: una traccia che suona esce dal mix; una
        fuori dal mix, o nel mix in pausa, fa (ri)partire tutto il mix."""
        key = path_key(path)
        if key in self._tracks and not self._paused:
            self._remove(key, fade=True)
            return
        if key not in self._tracks:
            self._add(path)
            self._save_mix()
        self.play_all()

    def play_all(self) -> None:
        if not self._tracks:
            return
        self._paused = False
        for t in self._tracks.values():
            t.play()
        self._update_orbit_timer()
        self._emit_all()

    def pause_all(self) -> None:
        if not self._tracks or self._paused:
            return
        self._paused = True
        for t in self._tracks.values():
            t.pause()
        self._update_orbit_timer()
        self._emit_all()

    def toggle_all(self) -> None:
        if self.is_playing():
            self.pause_all()
        else:
            self.play_all()

    def restore(self, keys: list[str]) -> None:
        """All'avvio: il mix salvato torna caricato e in pausa."""
        for key in keys:
            p = path_from_key(key)
            if p.is_file() and path_key(p) not in self._tracks:
                self._add(str(p))
        self._paused = True
        self._update_orbit_timer()
        self._save_mix()
        self._emit_all()

    def release(self, path: str) -> None:
        """Toglie subito il file dal mix e lo chiude (prima di eliminarlo)."""
        key = path_key(path)
        if key in self._tracks:
            self._remove(key, fade=False)

    def forget(self, path: str) -> None:
        """File eliminato: via anche il suo volume e la sua scena 3D."""
        key = path_key(path)
        vol = self.config.track_volumes.pop(key, None)
        scene = self.config.spatial.pop(key, None)
        if vol is not None or scene is not None:
            self.config.save()

    def set_volume(self, path: str, value: int) -> None:
        key = path_key(path)
        self.config.track_volumes[key] = _clamp_vol(value)
        t = self._tracks.get(key)
        if t:
            t.set_gain(self._gain(key))
        self._save_timer.start()
        self.volume_changed.emit(key, self.config.track_volumes[key])

    def set_master(self, value: int) -> None:
        self.config.volume = _clamp_vol(value)
        for key, t in self._tracks.items():
            t.set_gain(self._gain(key))
        self._save_timer.start()

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        for t in self._tracks.values():
            t.set_muted(muted)

    def set_loop(self, on: bool) -> None:
        self.config.loop = on
        self.config.save()
        for t in self._tracks.values():
            t.set_loop(on)

    def shutdown(self) -> None:
        self._orbit.stop()
        self.engine.shutdown()
        if self._save_timer.isActive():
            self._save_timer.stop()
            self.config.save()

    # ---- internals ----

    def _gain(self, key: str) -> float:
        vol = self.config.track_volumes.get(key, TRACK_VOLUME_DEFAULT)
        return vol / 100.0 * self.config.volume / 100.0

    def _add(self, path: str) -> None:
        key = path_key(path)
        t = Track(key, path, self.engine, self)
        t.set_loop(self.config.loop)
        t.set_gain(self._gain(key))
        t.set_muted(self._muted)
        t.ended.connect(self._on_ended)
        t.failed.connect(self._on_failed)
        self._tracks[key] = t
        self._route(key, instant=True)   # in 3D da subito, se ha una scena

    def _remove(self, key: str, fade: bool) -> None:
        t = self._tracks.pop(key, None)
        if t is None:
            return
        t.remove(fade)
        self._stop_motion(key)
        self._update_orbit_timer()
        if not self._tracks:
            self._paused = True
        self._save_mix()
        self.track_state_changed.emit(key)
        self.changed.emit()

    def _save_mix(self) -> None:
        self.config.mix = list(self._tracks)
        self.config.save()

    def _emit_all(self) -> None:
        for key in list(self._tracks):
            self.track_state_changed.emit(key)
        self.changed.emit()

    def _on_ended(self, key: str) -> None:
        self._remove(key, fade=False)

    def _on_failed(self, key: str, msg: str) -> None:
        print(f"[mixer] {key}: {msg}", file=sys.stderr)
        self._remove(key, fade=False)
        self.track_failed.emit(key, msg)

    def _follow_default_output(self) -> None:
        default = QMediaDevices.defaultAudioOutput()
        if default.isNull():
            return
        for t in self._tracks.values():
            if default != t.audio.device():
                print(f"[audio] uscita: {default.description()}", file=sys.stderr)
                t.audio.setDevice(default)


class MixStrip(QWidget):
    """Un suono del mix nel riquadro in fondo: nome, avanzamento con i tempi
    (si trascina o si clicca per spostarsi), volume e ✕ per toglierlo."""

    HEIGHT = 46

    def __init__(self, mixer: "Mixer", key: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.mixer = mixer
        self.key = key
        self.path = mixer.track_path(key)
        self.setFixedHeight(self.HEIGHT)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(2)

        top = QHBoxLayout()
        top.setSpacing(6)
        self._title_full = Path(self.path).stem
        self.title_lbl = QLabel(self._title_full)
        self.title_lbl.setObjectName("strip")
        self.title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.installEventFilter(self)  # vedi eventFilter
        top.addWidget(self.title_lbl, 1)
        self.time_lbl = QLabel()
        self.time_lbl.setObjectName("info")
        top.addWidget(self.time_lbl)
        self.remove_btn = QPushButton("✕")
        self.remove_btn.setObjectName("strip_x")
        self.remove_btn.setToolTip("Togli dal mix")
        self.remove_btn.setCursor(Qt.PointingHandCursor)
        self.remove_btn.clicked.connect(lambda: self.mixer.remove_track(self.key))
        top.addWidget(self.remove_btn)
        lay.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.seek = JumpSlider()
        self.seek.setObjectName("seek")
        self.seek.setToolTip("Avanzamento: clicca o trascina per spostarti")
        self.seek.sliderMoved.connect(self._on_seek_moved)
        self.seek.sliderReleased.connect(lambda: self.mixer.seek(self.key, self.seek.value()))
        bottom.addWidget(self.seek, 3)
        vol_box, self.vol_slider, self.vol_pct = _volume_box(12)
        self.vol_slider.setValue(self.mixer.volume(self.path))
        self.vol_pct.setText(f"{self.vol_slider.value()}%")
        self.vol_slider.valueChanged.connect(self._on_volume)
        bottom.addWidget(vol_box, 2)
        lay.addLayout(bottom)

        self.refresh_title()
        self.update_position()

    def refresh_title(self) -> None:
        """Il titolo dice anche se il suono suona nella sua versione 3D."""
        spatial = self.mixer.is_spatial(self.key)
        self._title_full = Path(self.path).stem + ("  ·  3D" if spatial else "")
        self.title_lbl.setToolTip(Path(self.path).name + ("\nVersione 3D" if spatial else ""))
        self._elide_title()

    def _elide_title(self) -> None:
        fm = self.title_lbl.fontMetrics()
        self.title_lbl.setText(fm.elidedText(self._title_full, Qt.ElideRight,
                                             max(40, self.title_lbl.width() - 4)))

    def _on_seek_moved(self, value: int) -> None:
        _pos, dur = self.mixer.position(self.key)
        self.time_lbl.setText(f"{_fmt_time(value)} / {_fmt_time(dur)}")
        if not self.seek.isSliderDown():  # click sulla barra: sposta subito
            self.mixer.seek(self.key, value)

    def _on_volume(self, value: int) -> None:
        self.vol_pct.setText(f"{value}%")
        self.vol_slider.setToolTip(f"Volume di questo suono: {value}%")
        self.mixer.set_volume(self.path, value)

    def set_volume(self, value: int) -> None:
        self.vol_slider.blockSignals(True)
        self.vol_slider.setValue(value)
        self.vol_slider.blockSignals(False)
        self.vol_pct.setText(f"{value}%")

    def update_position(self) -> None:
        if self.seek.isSliderDown():
            return
        pos, dur = self.mixer.position(self.key)
        self.seek.setEnabled(dur > 0)
        self.seek.blockSignals(True)
        self.seek.setRange(0, max(1, dur))
        self.seek.setValue(min(pos, dur) if dur else 0)
        self.seek.blockSignals(False)
        self.time_lbl.setText(f"{_fmt_time(pos)} / {_fmt_time(dur)}" if dur else "")

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        # Il titolo si accorcia sulla larghezza della sua etichetta, che cambia
        # anche senza che cambi la striscia: quando compaiono i tempi, a file
        # caricato, e quando cambiano di lunghezza
        if obj is self.title_lbl and event.type() == QEvent.Resize:
            self._elide_title()
        return super().eventFilter(obj, event)


class MixerWidget(QFrame):
    """Il mix in fondo al pannello: play/pausa di tutto il mix, una striscia
    per ogni suono (avanzamento, volume, togli), ripetizione, muto e volume
    generale."""

    MAX_STRIPS_VISIBLE = 4   # oltre, le strisce scorrono

    scene_requested = Signal()   # apri la scena 3D del mix

    def __init__(self, mixer: Mixer, parent: QWidget | None = None):
        super().__init__(parent)
        self.mixer = mixer
        self.setObjectName("Player")
        self.setStyleSheet("""
            #Player { background: #2a1f17; border-radius: 10px; border: 1px solid #5a3e2a; }
            QLabel { color: #fff4e8; }
            QLabel#track { font-weight: 600; font-size: 12px; }
            QLabel#info  { color: #c9a98c; font-size: 10px; }
            QPushButton#playbtn {
                background: #ff8a3d; border: none; border-radius: 16px;
                min-width: 32px; max-width: 32px; min-height: 32px; max-height: 32px;
            }
            QPushButton#playbtn:hover { background: #ffa66b; }
            QPushButton#playbtn:disabled { background: #6e4d34; }
            QPushButton#flat {
                background: transparent; border: none; padding: 2px;
                min-width: 22px; max-width: 22px; min-height: 22px; max-height: 22px;
            }
            QLabel#strip { color: #ffb27a; font-weight: 600; font-size: 11px; }
            QPushButton#strip_x {
                background: transparent; border: none; color: #c9a98c; padding: 0;
                min-width: 18px; max-width: 18px; min-height: 18px; max-height: 18px;
            }
            QPushButton#strip_x:hover { color: #fff4e8; }
            QFrame#sep { background: #5a3e2a; max-height: 1px; min-height: 1px; border: none; }
            QScrollArea { background: transparent; border: none; }
            QScrollBar:vertical { background: transparent; width: 6px; }
            QScrollBar::handle:vertical { background: #6e4d34; border-radius: 3px; }
            QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
            QPushButton#scene {
                background: transparent; color: #ff8a3d; border: 1px solid #6e4d34;
                border-radius: 9px; padding: 0 8px; font-size: 10px; font-weight: 700;
                min-height: 18px; max-height: 18px;
            }
            QPushButton#scene:hover { border: 1px solid #ff8a3d; }
            QPushButton#scene:disabled { color: #6e4d34; }
        """ + _SLIDER_QSS + _SEEK_QSS)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        # Riga 1: play/pausa generale + cosa suona
        top = QHBoxLayout()
        top.setSpacing(10)
        self.play_btn = QPushButton()
        self.play_btn.setObjectName("playbtn")
        self.play_btn.setIconSize(QSize(18, 18))
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.clicked.connect(self.mixer.toggle_all)
        top.addWidget(self.play_btn)
        names = QVBoxLayout()
        names.setSpacing(0)
        self.track_lbl = QLabel()
        self.track_lbl.setObjectName("track")
        self.track_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.track_lbl.setMinimumWidth(0)
        self.info_lbl = QLabel()
        self.info_lbl.setObjectName("info")
        names.addWidget(self.track_lbl)
        names.addWidget(self.info_lbl)
        top.addLayout(names, 1)
        lay.addLayout(top)

        # Strisce: una per suono del mix
        self._strips: dict[str, MixStrip] = {}
        self.strips_box = QWidget()
        self.strips_lay = QVBoxLayout(self.strips_box)
        self.strips_lay.setContentsMargins(0, 0, 0, 0)
        self.strips_lay.setSpacing(4)
        self.strips_scroll = QScrollArea()
        self.strips_scroll.setWidgetResizable(True)
        self.strips_scroll.setWidget(self.strips_box)
        self.strips_box.setAutoFillBackground(False)
        self.strips_scroll.viewport().setAutoFillBackground(False)
        self.strips_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.strips_scroll.setFrameShape(QFrame.NoFrame)
        self.sep_top = QFrame()
        self.sep_top.setObjectName("sep")
        self.sep_bottom = QFrame()
        self.sep_bottom.setObjectName("sep")
        lay.addWidget(self.sep_top)
        lay.addWidget(self.strips_scroll)
        lay.addWidget(self.sep_bottom)

        # Avanzamento aggiornato due volte al secondo, solo a pannello aperto
        self._pos_timer = QTimer(self)
        self._pos_timer.setInterval(500)
        self._pos_timer.timeout.connect(self._update_positions)

        # Riga 2: ripetizione, muto, volume generale
        ctrl = QHBoxLayout()
        ctrl.setSpacing(8)
        self.loop_btn = QPushButton()
        self.loop_btn.setObjectName("flat")
        self.loop_btn.setCheckable(True)
        self.loop_btn.setIconSize(QSize(16, 16))
        self.loop_btn.setCursor(Qt.PointingHandCursor)
        self.loop_btn.setChecked(self.mixer.config.loop)
        self._apply_loop_icon(self.mixer.config.loop)
        self.loop_btn.toggled.connect(self._on_loop_toggled)
        ctrl.addWidget(self.loop_btn)
        self.scene_btn = QPushButton("Scena 3D")
        self.scene_btn.setObjectName("scene")
        self.scene_btn.setCursor(Qt.PointingHandCursor)
        self.scene_btn.setToolTip("Metti i suoni del mix intorno a te, per l'ascolto in cuffia")
        self.scene_btn.clicked.connect(self.scene_requested)
        ctrl.addWidget(self.scene_btn)
        ctrl.addStretch(1)
        master = QLabel("Generale")
        master.setObjectName("info")
        ctrl.addWidget(master)
        self.vol_icon_btn = QPushButton()
        self.vol_icon_btn.setObjectName("flat")
        self.vol_icon_btn.setIcon(_volume_icon(16))
        self.vol_icon_btn.setIconSize(QSize(16, 16))
        self.vol_icon_btn.setCursor(Qt.PointingHandCursor)
        self.vol_icon_btn.setToolTip("Muto")
        self.vol_icon_btn.clicked.connect(self._toggle_mute)
        ctrl.addWidget(self.vol_icon_btn)
        self.vol_slider = QSlider(Qt.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(self.mixer.config.volume)
        self.vol_slider.setFixedWidth(110)
        self.vol_slider.setToolTip(f"Volume generale: {self.mixer.config.volume}%")
        self.vol_slider.valueChanged.connect(self._on_volume_changed)
        ctrl.addWidget(self.vol_slider)
        lay.addLayout(ctrl)

        self.mixer.changed.connect(self._refresh)
        self.mixer.volume_changed.connect(self._on_volume_synced)
        self._refresh()

    def _refresh(self) -> None:
        titles = self.mixer.titles()
        playing = self.mixer.is_playing()
        self.play_btn.setEnabled(bool(titles))
        self.scene_btn.setEnabled(bool(titles))
        self.play_btn.setIcon(_filled_pause_icon(18) if playing else _filled_play_icon(18))
        self.play_btn.setToolTip("Metti in pausa il mix" if playing else "Riproduci il mix")
        if not titles:
            self._title_full = "Nessun suono nel mix"
            self.info_lbl.setText("Premi ▶ su un suono per aggiungerlo")
        else:
            n = len(titles)
            self._title_full = "Il tuo mix · " + ("1 suono" if n == 1 else f"{n} suoni")
            self.info_lbl.setText("in riproduzione" if playing else "in pausa")
        self.track_lbl.setToolTip(" + ".join(titles))
        self._apply_elided_title()
        self._sync_strips()

    def _sync_strips(self) -> None:
        keys = self.mixer.keys()
        for key in [k for k in self._strips if k not in keys]:
            strip = self._strips.pop(key)
            strip.setParent(None)
            strip.deleteLater()
        for key in keys:
            if key not in self._strips:
                strip = MixStrip(self.mixer, key)
                self._strips[key] = strip
                self.strips_lay.addWidget(strip)
            else:   # può essere passato alla versione 3D o tornato all'originale
                self._strips[key].refresh_title()
        n = len(keys)
        visible = min(n, self.MAX_STRIPS_VISIBLE)
        self.strips_scroll.setFixedHeight(
            visible * MixStrip.HEIGHT + max(0, visible - 1) * self.strips_lay.spacing())
        for w in (self.strips_scroll, self.sep_top, self.sep_bottom):
            w.setVisible(n > 0)

    def _on_volume_synced(self, key: str, value: int) -> None:
        strip = self._strips.get(key)
        if strip:
            strip.set_volume(value)

    def _update_positions(self) -> None:
        for strip in self._strips.values():
            strip.update_position()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._update_positions()
        self._pos_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._pos_timer.stop()

    def _apply_elided_title(self) -> None:
        fm = self.track_lbl.fontMetrics()
        avail = max(60, self.track_lbl.width() - 6)
        self.track_lbl.setText(fm.elidedText(self._title_full, Qt.ElideRight, avail))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply_elided_title()

    def _apply_loop_icon(self, on: bool) -> None:
        self.loop_btn.setIcon(_repeat_icon(16, "#ff8a3d" if on else "#6e4d34"))
        self.loop_btn.setToolTip("Ripetizione attiva" if on else "Ripetizione disattivata")

    def _on_loop_toggled(self, on: bool) -> None:
        self._apply_loop_icon(on)
        self.mixer.set_loop(on)

    def _on_volume_changed(self, value: int) -> None:
        self.vol_slider.setToolTip(f"Volume generale: {value}%")
        if self.mixer.muted():
            self.mixer.set_muted(False)
        self.vol_icon_btn.setIcon(_volume_icon(16, muted=(value == 0)))
        self.mixer.set_master(value)

    def _toggle_mute(self) -> None:
        self.mixer.set_muted(not self.mixer.muted())
        self.vol_icon_btn.setIcon(_volume_icon(16, muted=self.mixer.muted()))


# ============================ Scena 3D ============================

class SegButton(QPushButton):
    """Pulsante a scelta: quando è scelto il testo va in grassetto, quindi
    è largo già da prima quanto il grassetto (altrimenti si taglia)."""

    def sizeHint(self) -> QSize:  # noqa: N802
        s = super().sizeHint()
        bold = QFont(self.font())
        bold.setBold(True)
        extra = QFontMetrics(bold).horizontalAdvance(self.text()) \
            - self.fontMetrics().horizontalAdvance(self.text())
        return QSize(s.width() + max(0, extra), s.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()


class SceneMap(QWidget):
    """La scena vista dall'alto: tu al centro, con il naso verso «davanti», e
    i suoni intorno fino a 5 m. Un suono si trascina per cambiarne direzione e
    distanza; un click in un punto vuoto ci porta quello scelto. Pallino
    pieno: il suono è in 3D; vuoto: suona com'era."""

    picked = Signal(str)   # key del suono scelto
    moved = Signal(str)    # key del suono spostato
    MAX_DIST = 5.0
    SIZE = 264
    PAD = 22

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setCursor(Qt.CrossCursor)
        self.setToolTip("Trascina un suono intorno alla testa. Frecce: gira e allontana "
                        "quello scelto.")
        self.items: list[dict] = []
        self.current = ""
        self._drag: dict | None = None

    def set_items(self, items: list[dict], current: str) -> None:
        self.items, self.current = items, current
        self.update()

    def _scale(self) -> tuple[float, float, float]:
        c = self.width() / 2
        r = c - self.PAD
        return c, r, r / self.MAX_DIST

    def _point(self, theta: float, dist: float) -> QPointF:
        c, _r, k = self._scale()
        a = math.radians(theta)
        return QPointF(c + math.sin(a) * dist * k, c - math.cos(a) * dist * k)

    def _item(self, key: str) -> dict | None:
        return next((it for it in self.items if it["key"] == key), None)

    @staticmethod
    def _theta(it: dict) -> float:
        """Dove si vede: dove si trova adesso, se si muove."""
        live = it.get("live")
        return it["scene"]["theta"] if live is None else live

    def _hit(self, pos: QPointF) -> dict | None:
        for it in sorted(self.items, key=lambda i: i["key"] != self.current):
            p = self._point(self._theta(it), it["scene"]["dist"])
            if math.hypot(p.x() - pos.x(), p.y() - pos.y()) < 12:
                return it
        return None

    def _move_to(self, it: dict, pos: QPointF) -> None:
        c, _r, k = self._scale()
        dx, dy = (pos.x() - c) / k, (c - pos.y()) / k
        it["scene"]["dist"] = round(min(self.MAX_DIST, max(0.5, math.hypot(dx, dy))), 1)
        it["scene"]["theta"] = int(round(math.degrees(math.atan2(dx, dy))))
        it["live"] = None   # se si muove, riparte da qui
        self.update()
        self.moved.emit(it["key"])

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        pos = event.position()
        it = self._hit(pos)
        if it:
            if it["key"] != self.current:
                self.current = it["key"]
                self.picked.emit(it["key"])
            self._drag = it
        else:
            self._drag = self._item(self.current)
            if self._drag:
                self._move_to(self._drag, pos)
        self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag:
            self._move_to(self._drag, event.position())
        else:
            self.setCursor(Qt.OpenHandCursor if self._hit(event.position()) else Qt.CrossCursor)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag = None

    def keyPressEvent(self, event) -> None:  # noqa: N802
        it = self._item(self.current)
        sc = it["scene"] if it else None
        key = event.key()
        if sc is None or key not in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
            super().keyPressEvent(event)
            return
        if key in (Qt.Key_Left, Qt.Key_Right):
            # chi gira riparte da dove si vede; chi va avanti e indietro sposta il centro
            base = self._theta(it) if sc.get("motion") == "giro" else sc["theta"]
            sc["theta"] = int(round(base + (5 if key == Qt.Key_Right else -5) + 180) % 360 - 180)
            it["live"] = None
        else:
            step = 0.2 if key == Qt.Key_Up else -0.2
            sc["dist"] = round(min(self.MAX_DIST, max(0.5, sc["dist"] + step)), 1)
        self.update()
        self.moved.emit(it["key"])

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        c, r, k = self._scale()
        w = self.width()
        center = QPointF(c, c)

        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#2b2018"))
        p.drawEllipse(center, r, r)

        font = QFont(self.font())
        font.setPixelSize(9)
        p.setFont(font)
        p.setBrush(Qt.NoBrush)
        for m in range(1, int(self.MAX_DIST) + 1):
            p.setPen(QPen(QColor("#4a3626"), 1))
            p.drawEllipse(center, m * k, m * k)
            p.setPen(QColor("#8a6a52"))
            p.drawText(QPointF(c + m * k * 0.707 + 2, c - m * k * 0.707 - 2), f"{m} m")
        dash = QPen(QColor("#4a3626"), 1)
        dash.setStyle(Qt.DashLine)
        p.setPen(dash)
        p.drawLine(QPointF(c, c - r), QPointF(c, c + r))
        p.drawLine(QPointF(c - r, c), QPointF(c + r, c))

        font.setPixelSize(9)
        font.setBold(True)
        font.setLetterSpacing(QFont.AbsoluteSpacing, 1.2)
        p.setFont(font)
        p.setPen(QColor("#c9a98c"))
        pad = self.PAD
        p.drawText(QRectF(0, 0, w, pad), Qt.AlignCenter, "DAVANTI")
        p.drawText(QRectF(0, w - pad, w, pad), Qt.AlignCenter, "DIETRO")
        for x, angle, text in ((pad / 2, -90, "SINISTRA"), (w - pad / 2, 90, "DESTRA")):
            p.save()
            p.translate(x, c)
            p.rotate(angle)
            p.drawText(QRectF(-60, -pad / 2, 120, pad), Qt.AlignCenter, text)
            p.restore()

        # la testa: orecchie, naso verso «davanti»
        hr = max(11.0, 0.3 * k)
        p.setPen(QPen(QColor("#fff4e8"), 1.4))
        p.setBrush(QColor("#1a1410"))
        for sx in (-1, 1):
            p.drawEllipse(QPointF(c + sx * hr * 0.98, c), hr * 0.22, hr * 0.38)
        p.drawPolygon(QPolygonF([QPointF(c - hr * 0.26, c - hr * 0.9), QPointF(c, c - hr * 1.35),
                                 QPointF(c + hr * 0.26, c - hr * 0.9)]))
        p.drawEllipse(center, hr, hr)

        font.setBold(False)
        font.setLetterSpacing(QFont.AbsoluteSpacing, 0)
        for it in sorted(self.items, key=lambda i: i["key"] == self.current):
            sc, col = it["scene"], QColor(it["color"])
            is_current = it["key"] == self.current
            theta = self._theta(it)
            rr = sc["dist"] * k
            rect = QRectF(c - rr, c - rr, 2 * rr, 2 * rr)
            p.setBrush(Qt.NoBrush)
            motion = sc.get("motion", "fermo")
            if motion != "fermo":   # il percorso, tratteggiato
                trail = QColor(col)
                trail.setAlpha(150 if is_current else 80)
                p.setPen(QPen(trail, 1.3, Qt.DashLine))
                if motion == "giro":
                    p.drawEllipse(rect)
                else:   # Qt conta gli angoli da destra in senso antiorario
                    p.drawArc(rect, int((90 - sc["theta"] - SWING_DEG) * 16), int(2 * SWING_DEG * 16))
            if sc["width"] > 0.02:   # quanto è largo: un arco intorno a te
                arc = min(360.0, sc["width"] * 360.0)
                band = QColor(col)
                band.setAlpha(80 if is_current else 40)
                p.setPen(QPen(band, 9, Qt.SolidLine, Qt.RoundCap))
                if arc >= 359:
                    p.drawEllipse(rect)
                else:
                    p.drawArc(rect, int((90 - theta - arc / 2) * 16), int(arc * 16))
            pt = self._point(theta, sc["dist"])
            if is_current:
                p.setPen(QPen(QColor("#fff4e8"), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(pt, 11, 11)
            p.setPen(QPen(col, 2))
            p.setBrush(col if it.get("filled") else QColor("#1a1410"))
            p.drawEllipse(pt, 6.5, 6.5)
            font.setPixelSize(11 if is_current else 10)
            font.setBold(is_current)
            p.setFont(font)
            fm = p.fontMetrics()
            name = fm.elidedText(it["name"], Qt.ElideRight, 110)
            p.setPen(QColor("#fff4e8") if is_current else QColor("#c9a98c"))
            left = pt.x() < c - 1   # nome verso l'esterno: due suoni davanti non si coprono
            tw = fm.horizontalAdvance(name)
            x = pt.x() - 15 - tw if left else pt.x() + 15
            p.drawText(QPointF(min(max(2.0, x), w - tw - 2), pt.y() + fm.ascent() / 2 - 1), name)
        p.end()


class SceneView(QWidget):
    """La scena 3D nel pannello: la mappa con i suoni del mix e, per quello
    scelto, larghezza, altezza, finestra e movimento; l'ambiente vale per
    tutti. Ogni cambiamento si sente subito."""

    back_requested = Signal()
    size_changed = Signal()   # le righe delle scene salvate sono cambiate
    FLUSH_MS = 40   # trascinando, i filtri si rifanno al massimo 25 volte al secondo
    CHIP_MAX_W = 150   # nomi di scena più lunghi finiscono con i puntini

    def __init__(self, mixer: Mixer, parent: QWidget | None = None):
        super().__init__(parent)
        self.mixer = mixer
        self._items: list[dict] = []
        self._current = ""
        self._loading = False
        self._pending: set[str] = set()   # suoni spostati, da mandare al mix
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(self.FLUSH_MS)
        self._flush_timer.timeout.connect(self._flush)
        self.setStyleSheet("""
            QLabel#name { font-weight: 700; font-size: 12px; }
            QLabel#where { color: #ffb27a; font-size: 11px; }
            QLabel#field { color: #c9a98c; font-size: 11px; }
            QLabel#val { color: #c9a98c; font-size: 10px; }
            QPushButton#seg {
                background: #2b2018; color: #c9a98c; border: 1px solid #5a3e2a;
                border-radius: 6px; padding: 3px 6px; font-size: 11px;
            }
            QPushButton#seg:hover { color: #fff4e8; }
            QPushButton#seg:checked {
                background: #ff8a3d; color: #1a1410; border: 1px solid #ff8a3d; font-weight: 700;
            }
            QPushButton#seg:disabled { color: #6e4d34; border: 1px solid #3a2a1f; }
            QPushButton#back {
                background: transparent; border: none; color: #c9a98c; font-size: 12px; padding: 2px 0;
            }
            QPushButton#back:hover { color: #fff4e8; }
            QPushButton#add {
                background: transparent; color: #ff8a3d; border: 1px dashed #6e4d34;
                border-radius: 6px; padding: 3px 8px; font-size: 11px;
            }
            QPushButton#add:hover { color: #fff4e8; border: 1px dashed #ff8a3d; }
            QPushButton#link {
                background: transparent; border: none; color: #c9a98c; font-size: 11px; padding: 0 2px;
            }
            QPushButton#link:hover { color: #fff4e8; }
            QPushButton#ok {
                background: #ff8a3d; color: #1a1410; border: none; border-radius: 6px;
                padding: 4px 10px; font-size: 11px; font-weight: 700;
            }
            QPushButton#ok:disabled { background: #5a3e2a; color: #1a1410; }
            QLineEdit#scene_name { padding: 3px 8px; border-radius: 6px; font-size: 11px; }
        """ + _SLIDER_QSS)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        # Riga 1: indietro e confronto senza 3D / 3D di tutto il mix
        head = QHBoxLayout()
        self.back_btn = QPushButton("‹  Libreria")
        self.back_btn.setObjectName("back")
        self.back_btn.setCursor(Qt.PointingHandCursor)
        self.back_btn.clicked.connect(self.back_requested)
        head.addWidget(self.back_btn)
        head.addStretch(1)
        self.ab_off = self._seg("Senza 3D", "Tutto il mix com'era, per confrontare")
        self.ab_on = self._seg("3D", "Tutto il mix nella scena 3D")
        self.ab_off.clicked.connect(lambda: self.mixer.set_spatial_on(False))
        self.ab_on.clicked.connect(lambda: self.mixer.set_spatial_on(True))
        head.addWidget(self.ab_off)
        head.addWidget(self.ab_on)
        outer.addLayout(head)

        hint = QLabel("Ascolta in cuffia. Se le cuffie hanno un loro 3D (come 360 Spatial "
                      "Sound), spegnilo: lo fa già Cove.")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        outer.addWidget(hint)

        # Scene salvate: un pulsante per scena (un clic la richiama), poi «+ Salva»
        scenes = QHBoxLayout()
        scenes.setSpacing(4)
        lbl = QLabel("Scene")
        lbl.setObjectName("field")
        lbl.setFixedWidth(62)
        lbl.setContentsMargins(0, 4, 0, 0)
        scenes.addWidget(lbl, 0, Qt.AlignTop)
        self._scenes_row = scenes
        self._chips_box: QWidget | None = None
        self._chips: dict[str, QPushButton] = {}
        self._chip_names: tuple[str, ...] | None = None
        outer.addLayout(scenes)

        # sotto: cosa succede ed «Elimina»; mentre si salva, il nome
        self.scene_info = QWidget()
        info = QHBoxLayout(self.scene_info)
        info.setContentsMargins(66, 0, 0, 0)
        info.setSpacing(6)
        self.scene_hint = QLabel()
        self.scene_hint.setObjectName("hint")
        self.scene_hint.setWordWrap(True)
        info.addWidget(self.scene_hint, 1)
        self.scene_del_btn = QPushButton("Elimina")
        self.scene_del_btn.setObjectName("link")
        self.scene_del_btn.setCursor(Qt.PointingHandCursor)
        self.scene_del_btn.clicked.connect(self._delete_scene)
        info.addWidget(self.scene_del_btn, 0, Qt.AlignTop)
        outer.addWidget(self.scene_info)
        self._del_armed = QTimer(self)   # «Elimina» chiede conferma per qualche secondo
        self._del_name = ""              # ...e solo per la scena su cui si è cliccato
        self._del_armed.setSingleShot(True)
        self._del_armed.setInterval(3000)
        self._del_armed.timeout.connect(self._refresh_scenes)
        self._scene_note = ""            # avviso dopo un richiamo, per qualche secondo
        self._note_timer = QTimer(self)
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(6000)
        self._note_timer.timeout.connect(lambda: self._set_note(""))

        self.scene_editor = QWidget()
        ed = QHBoxLayout(self.scene_editor)
        ed.setContentsMargins(66, 0, 0, 0)
        ed.setSpacing(4)
        self.scene_name_edit = QLineEdit()
        self.scene_name_edit.setObjectName("scene_name")
        self.scene_name_edit.setPlaceholderText("Nome della scena")
        self.scene_name_edit.setMaxLength(SCENE_NAME_MAX)
        self.scene_name_edit.returnPressed.connect(self._save_scene)
        self.scene_name_edit.textChanged.connect(self._on_scene_name)
        self.scene_name_edit.installEventFilter(self)   # Esc annulla, non chiude la scena
        self.scene_ok_btn = QPushButton("Salva")
        self.scene_ok_btn.setObjectName("ok")
        self.scene_ok_btn.setCursor(Qt.PointingHandCursor)
        self.scene_ok_btn.clicked.connect(self._save_scene)
        cancel = QPushButton("Annulla")
        cancel.setObjectName("link")
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.clicked.connect(self._end_save)
        ed.addWidget(self.scene_name_edit, 1)
        ed.addWidget(self.scene_ok_btn)
        ed.addWidget(cancel)
        self.scene_editor.hide()
        outer.addWidget(self.scene_editor)

        self.body = QWidget()
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)
        self.map = SceneMap()
        self.map.picked.connect(self._on_picked)
        self.map.moved.connect(self._on_moved)
        body.addWidget(self.map, 0, Qt.AlignHCenter)

        who = QHBoxLayout()
        self.name_lbl = QLabel()
        self.name_lbl.setObjectName("name")
        self.name_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.where_lbl = QLabel()
        self.where_lbl.setObjectName("where")
        who.addWidget(self.name_lbl, 1)
        who.addWidget(self.where_lbl)
        body.addLayout(who)
        self.status_lbl = QLabel()
        self.status_lbl.setObjectName("hint")
        self.status_lbl.setWordWrap(True)
        body.addWidget(self.status_lbl)

        row = self._field_row(body, "Larghezza")
        self.width_slider = JumpSlider()
        self.width_slider.setRange(0, 100)
        self.width_slider.setToolTip("Da un punto preciso a tutto intorno a te")
        self.width_slider.valueChanged.connect(lambda v: self._edit(width=v / 100))
        self.width_val = QLabel()
        self.width_val.setObjectName("val")
        self.width_val.setFixedWidth(72)
        self.width_val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.width_slider, 1)
        row.addWidget(self.width_val)

        row = self._field_row(body, "Altezza")
        self.height_btns: list[tuple[int, QPushButton]] = []
        for elev, text in SPATIAL_HEIGHTS:
            b = self._seg(text, "Rispetto alle tue orecchie")
            b.clicked.connect(lambda _c=False, e=elev: self._edit(elev=e))
            self.height_btns.append((elev, b))
            row.addWidget(b)
        row.addStretch(1)

        row = self._field_row(body, "Movimento")
        self.motion_btns: list[tuple[str, QPushButton]] = []
        for motion, text, tip in MOTIONS:
            b = self._seg(text, tip)
            b.clicked.connect(lambda _c=False, m=motion: self._set_motion(m))
            self.motion_btns.append((motion, b))
            row.addWidget(b)
        row.addStretch(1)

        row = self._field_row(body, "")
        self.behind_btn = self._seg("Dietro una finestra", "Arrivano soprattutto i suoni bassi, "
                                    "come da fuori")
        self.behind_btn.clicked.connect(lambda on: self._edit(behind=on))
        row.addWidget(self.behind_btn)
        row.addStretch(1)

        row = self._field_row(body, "Ambiente")
        self.room_btns: list[tuple[str, QPushButton]] = []
        for room, text, tip in SPATIAL_ROOMS:
            b = self._seg(text, tip + " Vale per tutti i suoni.")
            b.clicked.connect(lambda _c=False, r=room: self._set_room(r))
            self.room_btns.append((room, b))
            row.addWidget(b)
        row.addStretch(1)
        self.room_hint = QLabel()
        self.room_hint.setObjectName("hint")
        self.room_hint.setContentsMargins(66, 0, 0, 0)
        body.addWidget(self.room_hint)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.body)
        self.body.setAutoFillBackground(False)
        self.scroll.viewport().setAutoFillBackground(False)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(self.scroll, 1)

        bottom = QHBoxLayout()
        self.remove_btn = QPushButton("Togli dal 3D")
        self.remove_btn.setObjectName("secondary")
        self.remove_btn.setCursor(Qt.PointingHandCursor)
        self.remove_btn.setToolTip("Questo suono torna a suonare com'era")
        self.remove_btn.clicked.connect(self._remove)
        bottom.addWidget(self.remove_btn)
        bottom.addStretch(1)
        outer.addLayout(bottom)

        mixer.orbit_moved.connect(self._on_orbit)
        mixer.spatial_changed.connect(lambda _key: self._refresh())
        # «hai cambiato la scena»: posizioni, volumi, suoni del mix, elenco
        mixer.spatial_changed.connect(lambda _key: self._refresh_scenes())
        mixer.volume_changed.connect(lambda _key, _v: self._refresh_scenes())
        mixer.changed.connect(self._refresh_scenes)
        mixer.scenes_changed.connect(self._refresh_scenes)
        self._refresh_scenes()

    @staticmethod
    def _seg(text: str, tip: str) -> QPushButton:
        b = SegButton(text)
        b.setObjectName("seg")
        b.setCheckable(True)
        b.setCursor(Qt.PointingHandCursor)
        b.setToolTip(tip)
        return b

    @staticmethod
    def _field_row(parent: QVBoxLayout, text: str) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(4)
        lbl = QLabel(text)
        lbl.setObjectName("field")
        lbl.setFixedWidth(62)
        row.addWidget(lbl)
        parent.addLayout(row)
        return row

    def preferred_height(self) -> int:
        """Altezza per mostrare tutto senza scorrere."""
        return (self.sizeHint().height() - self.scroll.sizeHint().height()
                + self.body.sizeHint().height() + 4)

    # ---- suoni ----

    def open(self, entries: list[tuple[str, str]], current: str) -> None:
        """entries: (key, file) dei suoni da mostrare."""
        self._flush()
        self._items = []
        for i, (key, path) in enumerate(entries):
            self._items.append({"key": key, "path": path, "name": Path(path).stem,
                                "color": SCENE_COLORS[i % len(SCENE_COLORS)],
                                "scene": self.mixer.scene(key)})
        # i suoni ancora senza 3D si propongono dove non c'è già nessuno
        taken = [it["scene"]["theta"] for it in self._items if it["scene"]]
        for it in self._items:
            if it["scene"] is None:
                it["scene"] = default_scene(self._free_direction(taken))
                taken.append(it["scene"]["theta"])
        keys = [it["key"] for it in self._items]
        self._current = current if current in keys else (keys[0] if keys else "")
        self.map.set_items(self._items, self._current)
        self._on_orbit()
        self._load_controls()
        self._refresh()
        self._refresh_scenes()
        self.map.setFocus()

    def keys(self) -> list[str]:
        """I suoni sulla mappa."""
        return [it["key"] for it in self._items]

    def current_key(self) -> str:
        return self._current

    @staticmethod
    def _free_direction(taken: list[int]) -> int:
        """La prima direzione comoda (prima davanti, poi ai lati e dietro) ad
        almeno 60° dalle altre; se non c'è, la più lontana."""
        candidates = (-35, 35, 0, -110, 110, 180, -70, 70, -145, 145)
        if not taken:
            return candidates[0]
        def gap(theta: int) -> float:
            return min(abs((theta - t + 180) % 360 - 180) for t in taken)
        for theta in candidates:
            if gap(theta) >= 60:
                return theta
        return max(candidates, key=gap)

    def _cur(self) -> dict | None:
        return next((it for it in self._items if it["key"] == self._current), None)

    def _on_picked(self, key: str) -> None:
        self._current = key
        self._load_controls()
        self._refresh()

    def _on_moved(self, key: str) -> None:
        """Trascinando: al mix con un poco di calma (_flush)."""
        self._pending.add(key)
        if not self._flush_timer.isActive():
            self._flush_timer.start()
        it = self._cur()
        if it and it["key"] == key:
            self.where_lbl.setText(scene_text(it["scene"]))

    def _flush(self) -> None:
        self._flush_timer.stop()
        pending, self._pending = self._pending, set()
        for it in self._items:
            if it["key"] in pending:
                self.mixer.set_scene(it["key"], it["scene"])

    def _edit(self, **changes) -> None:
        it = self._cur()
        if not it or self._loading:
            return
        it["scene"].update(changes)
        self._pending.add(it["key"])
        self._flush()
        self._load_controls()

    def _set_motion(self, motion: str) -> None:
        it = self._cur()
        if not it or self._loading:
            return
        changes = {"motion": motion}
        if it.get("live") is not None:   # si ferma, o cambia movimento, da dove si trova
            changes["theta"] = int(round(it["live"]))
        it["live"] = None
        self._edit(**changes)

    def _on_orbit(self) -> None:
        """I suoni che si muovono si spostano anche sulla mappa."""
        moved = False
        for it in self._items:
            live = None
            if it["scene"].get("motion", "fermo") != "fermo" and it["key"] not in self._pending:
                live = self.mixer.live_theta(it["key"])
            if live != it.get("live"):
                it["live"] = live
                moved = True
        if moved and self.isVisible():
            self.map.update()
            self._show_where()

    def _show_where(self) -> None:
        it = self._cur()
        if it:
            self.where_lbl.setText(scene_text({**it["scene"], "theta": SceneMap._theta(it)}))

    def _set_room(self, room: str) -> None:
        self.mixer.set_room(room)
        self._load_controls()

    def _load_controls(self) -> None:
        it = self._cur()
        self.map.current = self._current   # anche quando la scelta non viene dalla mappa
        self.map.update()
        for w in (self.width_slider, self.behind_btn, *(b for _m, b in self.motion_btns),
                  *(b for _e, b in self.height_btns)):
            w.setEnabled(it is not None)
        room = self.mixer.config.spatial_room
        for r, b in self.room_btns:
            b.setChecked(r == room)
        self.room_hint.setText(next((t for r, _n, t in SPATIAL_ROOMS if r == room), ""))
        if not it:
            return
        sc = it["scene"]
        self._loading = True
        self.width_slider.setValue(round(sc["width"] * 100))
        self._loading = False
        self.width_val.setText(width_text(sc["width"]))
        near = min(SPATIAL_HEIGHTS, key=lambda h: abs(h[0] - sc["elev"]))[0]
        for elev, b in self.height_btns:
            b.setChecked(elev == near)
        self.behind_btn.setChecked(bool(sc["behind"]))
        for m, b in self.motion_btns:
            b.setChecked(m == sc.get("motion", "fermo"))
        fm = self.name_lbl.fontMetrics()
        self.name_lbl.setText(fm.elidedText(it["name"], Qt.ElideRight, 220))
        self.name_lbl.setToolTip(it["name"])
        self.name_lbl.setStyleSheet(f"color: {it['color']};")
        self._show_where()

    def _refresh(self) -> None:
        if not self._items:
            return
        on = self.mixer.config.spatial_on
        self.ab_off.setChecked(not on)
        self.ab_on.setChecked(on)
        for it in self._items:
            it["filled"] = self.mixer.is_spatial(it["key"])
        self.map.update()
        it = self._cur()
        if not it:
            return
        key = it["key"]
        has_scene = self.mixer.scene(key) is not None
        if self.mixer.engine.error:
            status = f"Il 3D non è disponibile: {self.mixer.engine.error}"
        elif has_scene and not on:
            status = "3D spento: premi «3D» in alto per sentire la scena."
        elif has_scene:
            status = "In 3D: trascinalo per spostarlo, si sente subito."
        else:
            status = "Suona com'era: trascinalo per metterlo intorno a te."
        self.status_lbl.setText(status)
        self.remove_btn.setVisible(has_scene)

    # ---- scene salvate ----

    def _rebuild_chips(self) -> None:
        """Un pulsante per scena e «+ Salva», su più righe se non ci stanno."""
        if self._chips_box is not None:
            self._chips_box.hide()
            self._chips_box.deleteLater()
        box = QWidget(self)
        rows = QVBoxLayout(box)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(4)
        self._chips = {}
        buttons = []
        for name in self._chip_names or ():
            b = self._seg(name, f"Rimetti «{name}»: suoni, volumi, posizioni e ambiente")
            b.setParent(box)
            b.ensurePolished()
            b.setText(b.fontMetrics().elidedText(name.replace("&", "&&"), Qt.ElideRight,
                                                 self.CHIP_MAX_W))
            b.clicked.connect(lambda _c=False, n=name: self._recall(n))
            self._chips[name] = b
            buttons.append(b)
        add = QPushButton("+ Salva", box)
        add.setObjectName("add")
        add.setCursor(Qt.PointingHandCursor)
        add.setToolTip("Salva questa combinazione: suoni, volumi, posizioni, movimenti e ambiente")
        add.clicked.connect(self._start_save)
        add.ensurePolished()
        buttons.append(add)
        avail = POPUP_W - 32 - 66 - 6   # pannello meno margini ed etichetta
        row, used = None, 0
        for b in buttons:
            w = b.sizeHint().width()
            if row is None or used + w > avail:
                if row is not None:
                    row.addStretch(1)
                row = QHBoxLayout()
                row.setSpacing(4)
                rows.addLayout(row)
                used = 0
            row.addWidget(b)
            used += w + 4
        row.addStretch(1)
        self._scenes_row.addWidget(box, 1)
        self._chips_box = box

    def _refresh_scenes(self) -> None:
        names = tuple(self.mixer.saved_scenes())
        if names != self._chip_names:
            self._chip_names = names
            self._rebuild_chips()
            self.size_changed.emit()
        current = self.mixer.current_scene()
        for name, b in self._chips.items():
            b.setChecked(name == current)
        if self._scene_note:
            text = self._scene_note
        elif current and self.mixer.scene_modified():
            text = f"Hai cambiato «{current}»: con «+ Salva» la aggiorni."
        elif current:
            text = f"Stai ascoltando «{current}»."
        elif names:
            text = "Un clic su una scena la rimette com'era."
        else:
            text = "Salva questa combinazione per ritrovarla con un clic."
        self.scene_hint.setText(text)
        armed = self._del_armed.isActive() and self._del_name == current
        self.scene_del_btn.setText("Sicuro? Elimina" if armed else "Elimina")
        self.scene_del_btn.setToolTip(f"Elimina la scena «{current}»" if current else "")
        self.scene_del_btn.setVisible(bool(current))

    def _set_note(self, text: str) -> None:
        self._scene_note = text
        if text:
            self._note_timer.start()
        self._refresh_scenes()

    def _recall(self, name: str) -> None:
        self._flush()   # uno spostamento in corso non finisce nella scena richiamata
        self._end_save()
        loaded, missing = self.mixer.recall_scene(name)
        if not loaded:
            note = "I suoni di questa scena non ci sono più."
        elif missing == 1:
            note = "Un suono della scena non c'è più: il resto è com'era."
        elif missing:
            note = f"{missing} suoni della scena non ci sono più: il resto è com'era."
        else:
            note = ""
        self._set_note(note)

    def _new_scene_name(self) -> str:
        taken = {n.casefold() for n in self.mixer.saved_scenes()}
        i = 1
        while f"scena {i}" in taken:
            i += 1
        return f"Scena {i}"

    def _start_save(self) -> None:
        self._flush()
        self._del_armed.stop()
        name = self.mixer.current_scene() or self._new_scene_name()
        self.scene_info.hide()
        self.scene_editor.show()
        self.scene_name_edit.setText(name)
        self._on_scene_name(name)
        self.scene_name_edit.selectAll()
        self.scene_name_edit.setFocus()
        self.size_changed.emit()

    def _on_scene_name(self, text: str) -> None:
        name = clean_scene_name(text)
        current = self.mixer.current_scene()
        if not name or not self.mixer.has_scene(name):
            label = "Salva"
        elif name.casefold() == current.casefold():
            label = "Aggiorna"
        else:
            label = "Sostituisci"
        self.scene_ok_btn.setText(label)
        self.scene_ok_btn.setEnabled(bool(name))

    def _save_scene(self) -> None:
        self._flush()
        if self.mixer.save_scene(self.scene_name_edit.text()):
            self._set_note("")
            self._end_save()

    def _end_save(self) -> None:
        if self.scene_editor.isHidden():
            return
        self.scene_editor.hide()
        self.scene_info.show()
        self._refresh_scenes()
        self.map.setFocus()
        self.size_changed.emit()

    def _delete_scene(self) -> None:
        current = self.mixer.current_scene()
        if not current:
            return
        if not (self._del_armed.isActive() and self._del_name == current):
            self._del_name = current     # primo clic: chiede conferma
            self._del_armed.start()
            self._refresh_scenes()
            return
        self._del_armed.stop()
        self.mixer.delete_scene(current)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if (obj is self.scene_name_edit and event.type() == QEvent.KeyPress
                and event.key() == Qt.Key_Escape):
            self._end_save()
            return True
        return super().eventFilter(obj, event)

    def _remove(self) -> None:
        it = self._cur()
        if not it:
            return
        self._pending.discard(it["key"])
        if it.get("live") is not None:   # resta sulla mappa dove si trova, ma suona com'era
            it["scene"]["theta"] = int(round(it["live"]))
        self.mixer.set_scene(it["key"], None)
        it["scene"]["motion"] = "fermo"
        it["live"] = None
        self._load_controls()
        self._refresh()


# ============================ Popup principale ============================

POPUP_W = 420
POPUP_H_MIN = 330
POPUP_MARGIN = 12


def _hyprland_reserved(screen) -> tuple[int, int, int, int] | None:
    """Spazio riservato alle barre (sinistra, alto, destra, basso) secondo
    Hyprland: con XWayland Qt vede tutto lo schermo come libero."""
    if IS_WIN or not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return None
    try:
        out = subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True,
                             text=True, timeout=1).stdout
        monitors = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    match = [m for m in monitors if m.get("name") == screen.name()]
    if not match and len(monitors) == 1:
        match = monitors
    reserved = match[0].get("reserved") if match else None
    if isinstance(reserved, list) and len(reserved) == 4:
        return tuple(int(v) for v in reserved)
    return None

class PopupWindow(QWidget):
    closed = Signal()
    download_failed = Signal()

    AUDIO_EXTS = {".webm", ".opus", ".m4a", ".mp3", ".aac", ".ogg", ".oga", ".wav", ".flac"}

    def __init__(self, config: Config):
        super().__init__()
        self.config = config
        self._next_row_id = 0
        self._downloads: dict[int, Download] = {}
        self._rows: dict[int, DownloadRow] = {}

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedWidth(POPUP_W)

        # Card container per avere bordi arrotondati
        self.card = QFrame(self)
        self.card.setObjectName("Card")
        self.card.setStyleSheet("""
            #Card { background: #1a1410; border-radius: 14px; border: 1px solid #5a3e2a; }
            QLabel { color: #fff4e8; }
            QLabel#title { font-size: 14px; font-weight: 700; }
            QLabel#hint  { color: #c9a98c; font-size: 11px; }
            QLabel#error { color: #fca5a5; font-size: 11px; }
            QLineEdit {
                background: #2b2018; color: #fff4e8; border: 1px solid #6e4d34;
                border-radius: 8px; padding: 8px 10px; font-size: 12px;
            }
            QLineEdit:focus { border: 1px solid #ff8a3d; }
            QPushButton#primary {
                background: #ff8a3d; color: #1a1410; border: none;
                border-radius: 8px; padding: 8px 14px; font-weight: 700;
            }
            QPushButton#primary:hover { background: #ffa66b; }
            QPushButton#primary:disabled { background: #6e4d34; color: #c9a98c; }
            QPushButton#secondary {
                background: transparent; color: #c9a98c; border: none; font-size: 11px;
            }
            QPushButton#secondary:hover { color: #fff4e8; }
            QScrollArea { background: transparent; border: none; }
            QScrollBar:vertical { background: transparent; width: 6px; }
            QScrollBar::handle:vertical { background: #6e4d34; border-radius: 3px; }
            QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
        """)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.card)

        inner = QVBoxLayout(self.card)
        inner.setContentsMargins(16, 14, 16, 14)
        inner.setSpacing(10)

        # Header
        header = QHBoxLayout()
        title = QLabel("Cove")
        title.setObjectName("title")
        header.addWidget(title)
        header.addStretch(1)
        self.folder_btn = QPushButton("  Cartella")
        self.folder_btn.setIcon(make_folder_icon(16))
        self.folder_btn.setIconSize(QSize(16, 16))
        self.folder_btn.setObjectName("secondary")
        self.folder_btn.setToolTip("Cambia cartella di destinazione")
        self.folder_btn.setCursor(Qt.PointingHandCursor)
        self.folder_btn.clicked.connect(self.choose_folder)
        header.addWidget(self.folder_btn)
        inner.addLayout(header)

        # Libreria (cartella, link, lista) oppure scena 3D: una alla volta
        self.library_page = QWidget()
        library = QVBoxLayout(self.library_page)
        library.setContentsMargins(0, 0, 0, 0)
        library.setSpacing(10)
        inner.addWidget(self.library_page, 1)

        self.folder_lbl = QLabel(self._folder_label())
        self.folder_lbl.setObjectName("hint")
        self.folder_lbl.setToolTip(str(self.config.download_dir))
        library.addWidget(self.folder_lbl)

        # URL row
        url_row = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("Incolla qui un link YouTube…")
        self.url_edit.returnPressed.connect(self.start_download)
        self.url_edit.textEdited.connect(self._clear_url_error)
        self.dl_btn = QPushButton("Scarica")
        self.dl_btn.setObjectName("primary")
        self.dl_btn.setCursor(Qt.PointingHandCursor)
        self.dl_btn.clicked.connect(self.start_download)
        url_row.addWidget(self.url_edit, 1)
        url_row.addWidget(self.dl_btn)
        library.addLayout(url_row)

        self.url_error = QLabel()
        self.url_error.setObjectName("error")
        self.url_error.setWordWrap(True)
        self.url_error.hide()
        library.addWidget(self.url_error)
        self._url_error_timer = QTimer(self)
        self._url_error_timer.setSingleShot(True)
        self._url_error_timer.setInterval(4000)
        self._url_error_timer.timeout.connect(self._clear_url_error)

        # Lista download (scroll)
        self.list_container = QWidget()
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(6)
        self.list_layout.addStretch(1)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.list_container)
        # setWidget accende autoFillBackground: senza questo la lista avrebbe i
        # colori di sistema (grigio, o grigio chiaro col tema chiaro di Windows)
        self.list_container.setAutoFillBackground(False)
        self.scroll.viewport().setAutoFillBackground(False)
        self.scroll.setMinimumHeight(80)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        library.addWidget(self.scroll, 1)

        # Mixer: più file insieme, anche in 3D; in fondo i controlli generali
        self.mixer = Mixer(self.config, self)
        self.mixer.track_state_changed.connect(self._sync_rows)
        self.mixer.track_failed.connect(self._on_track_failed)
        self.mixer.spatial_changed.connect(self._sync_spatial_rows)

        self._scene_open = False
        self.scene_view = SceneView(self.mixer)
        self.scene_view.back_requested.connect(self.close_scene)
        self.scene_view.size_changed.connect(
            lambda: self._resize_animated() if self._scene_open else None)
        # una scena richiamata (anche dal menu dell'icona) cambia i suoni sulla mappa
        self.mixer.scene_recalled.connect(
            lambda: self.open_scene("") if self._scene_open else None)
        # un suono uscito dal mix (✕, finito, errore) esce anche dalla mappa;
        # a fine giro, così i cambi di una scena richiamata arrivano insieme
        self._scene_sync = QTimer(self)
        self._scene_sync.setSingleShot(True)
        self._scene_sync.setInterval(0)
        self._scene_sync.timeout.connect(self._sync_scene)
        self.mixer.changed.connect(
            lambda: self._scene_sync.start() if self._scene_open else None)
        self.scene_view.hide()
        inner.addWidget(self.scene_view, 1)

        self.mixer_widget = MixerWidget(self.mixer)
        self.mixer_widget.scene_requested.connect(lambda: self.open_scene(""))
        inner.addWidget(self.mixer_widget)
        self.mixer.volume_changed.connect(self._sync_volume)
        # il riquadro del mix cresce con i suoni: il pannello si adatta
        self.mixer.changed.connect(self._resize_animated)

        # Animazione
        self._anim = QPropertyAnimation(self, b"geometry")
        self._anim.setDuration(180)
        self._anim.setEasingCurve(QEasingCurve(QEasingCurve.OutCubic))
        self._anim.finished.connect(self._on_anim_finished)
        self._closing = False
        self._at_top = False  # pannello in alto (barra in alto): scivola dall'alto
        # Chiusura automatica quando il pannello perde il focus (click fuori)
        self._dialog_open = False   # dialoghi del pannello: non lo chiudono
        self._auto_hidden_at = 0.0  # time.monotonic() dell'ultima chiusura automatica

        # Popola la libreria all'avvio
        self._refresh_library()

    # ----- helpers -----

    def _folder_label(self) -> str:
        s = str(self.config.download_dir)
        return s if len(s) <= 44 else "…" + s[-42:]

    def _screen(self):
        return QGuiApplication.screenAt(self.cursor().pos()) or QGuiApplication.primaryScreen()

    def _panel_area(self, screen) -> tuple[QRect, bool, bool]:
        """(area libera dello schermo, pannello in alto?, pannello a sinistra?).
        Con "auto" il pannello va dalla parte della barra di sistema, cioè
        dove lo schermo ha più spazio riservato."""
        geo = screen.geometry()
        avail = screen.availableGeometry()
        reserved = _hyprland_reserved(screen)
        if reserved:  # su Hyprland Qt non vede le barre: le chiediamo a lui
            left, top, right, bottom = reserved
            avail = geo.adjusted(left, top, -right, -bottom)
        corner = self.config.panel_corner
        if corner == "auto":
            top_space = avail.top() - geo.top()
            bottom_space = geo.bottom() - avail.bottom()
            corner = "top-right" if top_space > bottom_space else "bottom-right"
        return avail, corner.startswith("top"), corner.endswith("left")

    def _target_geometry(self) -> QRect:
        avail, at_top, at_left = self._panel_area(self._screen())
        self._at_top = at_top
        if self._scene_open:
            # scena 3D: intestazione + scena + mix
            h = (28 + self.folder_btn.sizeHint().height() + 20
                 + self.scene_view.preferred_height() + self.mixer_widget.sizeHint().height())
        else:
            # Altezza: base 250 (header + url + mixer) + 72 per riga (max 6
            # visibili, le altre via scroll)
            h = max(POPUP_H_MIN, 250 + 72 * min(len(self._rows), 6) + self._strips_height())
        h = min(h, int(avail.height() * 0.85))   # al massimo l'85% dello schermo
        x = avail.left() + POPUP_MARGIN if at_left else avail.right() - POPUP_W - POPUP_MARGIN + 1
        y = avail.top() + POPUP_MARGIN if at_top else avail.bottom() - h - POPUP_MARGIN + 1
        return QRect(x, y, POPUP_W, h)

    def _strips_height(self) -> int:
        """Altezza in più del riquadro del mix per le strisce dei suoni."""
        mw = self.mixer_widget
        if not mw.strips_scroll.isVisibleTo(mw):
            return 0
        return mw.strips_scroll.maximumHeight() + 2 * (1 + mw.layout().spacing())

    def _offscreen_geometry(self, target: QRect) -> QRect:
        # parte fuori schermo dal lato della barra e scivola dentro
        geo = self._screen().geometry()
        y = geo.top() - target.height() - 4 if self._at_top else geo.bottom() + 4
        return QRect(target.x(), y, target.width(), target.height())

    def _resize_animated(self) -> None:
        """Adatta l'altezza del pannello aperto al numero di righe."""
        if not self.isVisible() or self._closing:
            return
        self._anim.stop()
        self._anim.setStartValue(self.geometry())
        self._anim.setEndValue(self._target_geometry())
        self._anim.start()

    # ----- show/hide animati -----

    def show_animated(self) -> None:
        self._closing = False
        self._refresh_library()
        target = self._target_geometry()
        start = self._offscreen_geometry(target)
        self.setGeometry(start)
        self.prefill_from_clipboard()
        self.show()
        self.raise_()
        self.activateWindow()
        if not self._scene_open:
            self.url_edit.setFocus()
        self._anim.stop()
        self._anim.setStartValue(self.geometry())
        self._anim.setEndValue(target)
        self._anim.start()

    def hide_animated(self) -> None:
        if not self.isVisible():
            return
        self._closing = True
        target = self._offscreen_geometry(self.geometry())
        self._anim.stop()
        self._anim.setStartValue(self.geometry())
        self._anim.setEndValue(target)
        self._anim.start()

    def _on_anim_finished(self) -> None:
        if self._closing:
            self.hide()
            self._closing = False
            self.closed.emit()

    def toggle(self) -> None:
        # Il click sull'icona del tray toglie prima il focus al pannello, che
        # si chiude da solo: lo stesso click non deve riaprirlo.
        if time.monotonic() - self._auto_hidden_at < 0.5:
            return
        if self.isVisible() and not self._closing:
            self.hide_animated()
        else:
            self.show_animated()

    def event(self, e) -> bool:
        if e.type() == QEvent.WindowDeactivate and self.isVisible() and not self._closing:
            # click fuori dal pannello: il controllo vero avviene a eventi
            # consegnati, quando si sa chi ha preso il focus
            QTimer.singleShot(0, self._hide_if_inactive)
        return super().event(e)

    def _hide_if_inactive(self) -> None:
        if self._dialog_open or self.isActiveWindow() or QApplication.activeModalWidget():
            return
        if self.isVisible() and not self._closing:
            self._auto_hidden_at = time.monotonic()
            self.hide_animated()

    @contextmanager
    def _dialog(self):
        """Mentre è aperto un dialogo del pannello (scelta cartella, conferma)
        il focus passa a lui: il pannello non si chiude e poi lo riprende."""
        self._dialog_open = True
        try:
            yield
        finally:
            self._dialog_open = False
            self.raise_()
            self.activateWindow()

    def reveal(self) -> None:
        """Mostra il pannello, o lo porta in primo piano se è già aperto."""
        if self.isVisible() and not self._closing:
            self.raise_()
            self.activateWindow()
        else:
            self.show_animated()

    # ----- clipboard prefill -----

    def prefill_from_clipboard(self) -> None:
        m = YT_VIDEO_RE.search(QGuiApplication.clipboard().text() or "")
        if m:  # solo il link, non il testo intorno
            self.url_edit.setText(m.group(0))
            self.url_edit.selectAll()

    def _show_url_error(self, text: str) -> None:
        self.url_edit.setStyleSheet("border: 1px solid #fca5a5;")
        self.url_error.setText(text)
        self.url_error.show()
        self._url_error_timer.start()

    def _clear_url_error(self) -> None:
        self._url_error_timer.stop()
        self.url_edit.setStyleSheet("")
        self.url_error.hide()

    # ----- azioni -----

    def restore_mix(self) -> None:
        """All'avvio ricarica il mix in pausa: Play o il tasto multimediale lo
        fanno ripartire."""
        self.mixer.restore(self.config.mix)

    def _sync_row(self, row: DownloadRow) -> None:
        if row.is_library:
            row.set_play_state(self.mixer.state(row.key))
            row.set_volume(self.mixer.volume(row.file_path))
            row.set_spatial_state(self._spatial_row_state(row.key))

    @Slot(str)
    def _sync_rows(self, key: str) -> None:
        for row in self._rows.values():
            if row.is_library and row.key == key:
                row.set_play_state(self.mixer.state(key))

    @Slot(str, int)
    def _sync_volume(self, key: str, value: int) -> None:
        for row in self._rows.values():
            if row.is_library and row.key == key:
                row.set_volume(value)

    @Slot(str, str)
    def _on_track_failed(self, key: str, msg: str) -> None:
        for row in self._rows.values():
            if row.is_library and row.key == key:
                row.show_error(f"Non riesco a riprodurlo: {msg}")

    @Slot(str)
    def _toggle_track(self, file_path: str) -> None:
        if not file_path:
            return
        if not Path(file_path).exists():  # cancellato fuori da Cove
            self.mixer.release(file_path)
            self._refresh_library()
            self._resize_animated()
            return
        self.mixer.toggle_track(file_path)

    @Slot(str, int)
    def _set_track_volume(self, file_path: str, value: int) -> None:
        if file_path:
            self.mixer.set_volume(file_path, value)

    def choose_folder(self) -> None:
        with self._dialog():
            d = QFileDialog.getExistingDirectory(self, "Cartella di destinazione",
                                                 str(self.config.download_dir))
        if d:
            self.config.download_dir = Path(d)
            self.config.save()
            self.folder_lbl.setText(self._folder_label())
            self.folder_lbl.setToolTip(str(self.config.download_dir))
            self._refresh_library()
            self._resize_animated()

    def start_download(self) -> None:
        text = self.url_edit.text().strip()
        m = YT_VIDEO_RE.search(text)
        if not m:
            self._show_url_error(
                "Playlist e canali non sono supportati: incolla il link di un singolo video."
                if YT_URL_RE.search(text) else "Incolla il link di un video YouTube.")
            return
        self._clear_url_error()
        url = m.group(0)
        row_id = self._next_row_id
        self._next_row_id += 1

        row = DownloadRow(row_id, url=url)
        self._rows[row_id] = row
        self.list_layout.insertWidget(0, row)
        self._connect_row(row)

        try:
            self.config.download_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            row.on_finished("", False, f"cartella non disponibile ({e.strerror or e})")
        else:
            dl = Download(row_id, url, self.config.download_dir, self)
            dl.progress.connect(self._on_progress)
            dl.finished.connect(self._on_finished)
            dl.cancelled.connect(self._on_cancelled)
            self._downloads[row_id] = dl
            dl.start()

        self.url_edit.clear()
        self._resize_animated()

    @Slot(int, float, str)
    def _on_progress(self, row_id: int, pct: float, status: str) -> None:
        row = self._rows.get(row_id)
        if row:
            row.on_progress(pct, status)

    @Slot(int, str, bool, str)
    def _on_finished(self, row_id: int, file_path: str, ok: bool, error: str) -> None:
        row = self._rows.get(row_id)
        if row:
            row.on_finished(file_path, ok, error)
        dl = self._downloads.pop(row_id, None)
        if dl:
            dl.deleteLater()
        if ok and file_path:
            # la riga ora è in libreria: al suo posto, e una sola volta se il
            # file c'era già
            self._refresh_library()
            self._resize_animated()
        else:
            self.download_failed.emit()
        # segnale all'app principale per la notifica di sistema
        self._notify(file_path if ok else "", ok, error)

    @Slot(int)
    def _on_cancelled(self, row_id: int) -> None:
        row = self._rows.get(row_id)
        if row:
            row.on_cancelled()
        dl = self._downloads.pop(row_id, None)
        if dl:
            dl.deleteLater()

    @Slot(int)
    def _cancel_download(self, row_id: int) -> None:
        dl = self._downloads.get(row_id)
        if dl:
            dl.cancel()

    @Slot(int)
    def _dismiss_row(self, row_id: int) -> None:
        row = self._rows.get(row_id)
        if row:
            self._remove_row(row)
            self._resize_animated()

    def _remove_row(self, row: DownloadRow) -> None:
        self._rows.pop(row.row_id, None)
        row.setParent(None)
        row.deleteLater()

    def shutdown(self) -> None:
        """All'uscita: termina i download ancora in corso e salva i volumi
        se il salvataggio era in attesa."""
        for dl in list(self._downloads.values()):
            dl.shutdown()
        self.mixer.shutdown()

    def _connect_row(self, row: DownloadRow) -> None:
        row.open_folder_requested.connect(self._open_folder)
        row.spatial_requested.connect(self.open_scene)
        row.toggle_requested.connect(self._toggle_track)
        row.volume_requested.connect(self._set_track_volume)
        row.delete_requested.connect(self._delete_file)
        row.cancel_requested.connect(self._cancel_download)
        row.dismiss_requested.connect(self._dismiss_row)

    def _notify(self, file_path: str, ok: bool, error: str) -> None:
        app = QApplication.instance()
        tray = getattr(app, "tray_ref", None)
        if not tray:
            return
        if ok:
            tray.showMessage(
                "Download completato",
                Path(file_path).name,
                QSystemTrayIcon.Information,
                4000,
            )
        else:
            tray.showMessage("Download fallito", error, QSystemTrayIcon.Warning, 5000)

    @Slot(str)
    def _open_folder(self, file_path: str) -> None:
        if file_path:  # il file manager, con il file selezionato
            reveal_in_file_manager(Path(file_path))

    @Slot(str)
    def _delete_file(self, file_path: str) -> None:
        if not file_path:
            return
        path = Path(file_path)
        # un suono incluso non si cancella: si nasconde, e «Ripristina suoni
        # inclusi» lo rimette (su Linux sta nell'AppImage, in sola lettura; su
        # Windows nella cartella dell'app, che è anche quella dei download)
        hide = self._is_builtin_sound(path)
        if hide:
            text = (f"Togliere «{path.name}» dalla libreria?\n"
                    "È un suono incluso in Cove: puoi riaverlo dal menu dell'icona, "
                    "«Ripristina suoni inclusi».")
        else:
            text = f"Eliminare definitivamente «{path.name}»?"
        box = QMessageBox(QMessageBox.Warning, "Elimina file", text, parent=self)
        box.setWindowFlag(Qt.WindowStaysOnTopHint)  # come il pannello
        delete_btn = box.addButton("Elimina", QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton("Annulla", QMessageBox.RejectRole))
        with self._dialog():
            box.exec()
        if box.clickedButton() is not delete_btn:
            return
        key = path_key(path)
        rows = [row for row in self._rows.values() if row.is_library and row.key == key]
        self.mixer.release(file_path)
        try:
            if hide:
                self.config.hidden_builtins.append(path.name)
                self.config.save()
            else:
                path.unlink(missing_ok=True)
        except OSError as e:
            for row in rows:
                row.show_error(f"Impossibile eliminare: {e.strerror or e}")
            return
        for row in rows:  # rimuovi anche la riga
            self._remove_row(row)
        self.mixer.forget(file_path)
        self._resize_animated()

    @staticmethod
    def _is_builtin_sound(path: Path) -> bool:
        # su Windows nella cartella audio dell'app ci sono anche i download:
        # conta il nome, non solo la cartella
        return path.name in BUILTIN_SOUNDS and path_key(path) == BUILTIN_PREFIX + path.name

    def restore_builtins(self) -> None:
        """Rimette in libreria i suoni inclusi nascosti."""
        if self.config.hidden_builtins:
            self.config.hidden_builtins.clear()
            self.config.save()
            self._refresh_library()
            self._resize_animated()

    def _library_files(self) -> list[Path]:
        """File della libreria nell'ordine del pannello: quelli della cartella
        di download dal più recente, poi i suoni inclusi."""
        builtin = [BUILTIN_DIR / name for name in BUILTIN_SOUNDS if (BUILTIN_DIR / name).is_file()]
        skip = {p.resolve() for p in builtin}
        builtin = [p for p in builtin if p.name not in self.config.hidden_builtins]

        def mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        try:
            files = [p for p in self.config.download_dir.iterdir()
                     if p.is_file() and p.suffix.lower() in self.AUDIO_EXTS and p.resolve() not in skip]
        except OSError:  # cartella sparita o non raggiungibile
            files = []
        files.sort(key=mtime, reverse=True)
        return files + builtin

    def _refresh_library(self) -> None:
        """Allinea le righe della libreria ai file su disco: aggiunge i nuovi,
        toglie quelli spariti (anche se cancellati fuori da Cove, o di una
        cartella precedente) e riordina. Le righe dei download in corso o
        falliti restano in cima."""
        current: dict[str, DownloadRow] = {}
        for row in [r for r in self._rows.values() if r.is_library]:
            key = row.key
            if key in current:  # stesso file scaricato di nuovo: basta una riga
                self._remove_row(row)
            else:
                current[key] = row
        ordered = []
        for p in self._library_files():
            row = current.pop(path_key(p), None)
            if row is None:
                row = DownloadRow(self._next_row_id, existing_file=str(p))
                self._next_row_id += 1
                self._connect_row(row)
                self._rows[row.row_id] = row
            self._sync_row(row)
            ordered.append(row)
        for row in current.values():
            self._remove_row(row)
        # fuori tutte le righe di libreria, poi dentro in ordine sotto le altre
        for row in ordered:
            self.list_layout.removeWidget(row)
        top = sum(1 for r in self._rows.values() if not r.is_library)
        for i, row in enumerate(ordered):
            self.list_layout.insertWidget(top + i, row)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            if self._scene_open:
                self.close_scene()
            else:
                self.hide_animated()
        else:
            super().keyPressEvent(event)

    # ----- scena 3D -----

    @Slot(str)
    def open_scene(self, file_path: str = "") -> None:
        """La scena 3D con i suoni del mix. file_path entra nel mix (per
        sentirlo mentre lo si sposta) ed è quello scelto."""
        key = path_key(file_path) if file_path else ""
        if key and key not in self.mixer.keys():
            self._toggle_track(file_path)
        elif key and not self.mixer.is_playing():
            self.mixer.play_all()
        entries = [(k, self.mixer.track_path(k)) for k in self.mixer.keys()]
        if key and key not in {k for k, _p in entries}:   # non si è potuto aggiungere
            entries.insert(0, (key, file_path))
        if not entries:
            return
        self.scene_view.open(entries, key or entries[0][0])
        self._scene_open = True
        self.library_page.hide()
        self.folder_btn.hide()
        self.scene_view.show()
        self._resize_animated()

    def _sync_scene(self) -> None:
        if not self._scene_open:
            return
        keys = self.mixer.keys()
        if not keys:
            self.close_scene()
        elif set(keys) != set(self.scene_view.keys()):
            self.scene_view.open([(k, self.mixer.track_path(k)) for k in keys],
                                 self.scene_view.current_key())

    def close_scene(self) -> None:
        self._scene_open = False
        self.scene_view.hide()
        self.library_page.show()
        self.folder_btn.show()
        self._resize_animated()

    def _spatial_row_state(self, key: str) -> str:
        if self.mixer.scene(key) is None:
            return "none"
        return "on" if self.config.spatial_on else "off"

    @Slot(str)
    def _sync_spatial_rows(self, key: str = "") -> None:
        for row in self._rows.values():
            if row.is_library and (not key or row.key == key):
                row.set_spatial_state(self._spatial_row_state(row.key))


# ============================ Tasti multimediali ============================

# Windows: i tasti multimediali di tastiere e cuffie passano dai controlli
# multimediali di Windows (SMTC). Windows li manda alla sessione che sta
# suonando, quindi Cove non li toglie alle altre app, e compare nel riquadro
# multimediale con il titolo del mix. Il MediaPlayer WinRT non riproduce nulla:
# serve solo a ottenere un SMTC per un'app desktop.
# Linux: lo stesso con MPRIS su D-Bus (mpris.py), che usano i tasti
# multimediali, playerctl e i widget media di GNOME, KDE e delle barre.
#
# Tutti e due espongono gli stessi segnali (play, pause, stop, toggle,
# raise_) e gli stessi slot (set_track, set_state, close).

class WindowsMediaControls(QObject):
    """SMTC di Windows. I pulsanti arrivano su un thread WinRT: i segnali Qt
    li portano nel thread principale."""

    play = Signal()
    pause = Signal()
    stop = Signal()
    toggle = Signal()   # non usato da SMTC, che manda Play o Pause
    raise_ = Signal()   # idem

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        from winrt.windows.media import MediaPlaybackType
        from winrt.windows.media import SystemMediaTransportControlsButton as Button
        from winrt.windows.media.playback import MediaPlayer

        self._mp = MediaPlayer()
        self._mp.command_manager.is_enabled = False
        smtc = self._mp.system_media_transport_controls
        smtc.is_play_enabled = smtc.is_pause_enabled = smtc.is_stop_enabled = True
        # un mix non ha brano successivo o precedente
        smtc.is_next_enabled = smtc.is_previous_enabled = False
        smtc.display_updater.type = MediaPlaybackType.MUSIC
        self._buttons = {Button.PLAY: self.play, Button.PAUSE: self.pause, Button.STOP: self.stop}
        self._token = smtc.add_button_pressed(self._on_button)
        self._smtc = smtc

    def _on_button(self, _sender, args) -> None:
        sig = self._buttons.get(args.button)
        if sig:
            sig.emit()

    @Slot(str)
    def set_track(self, title: str) -> None:
        # attivo solo con qualcosa nel mix: senza, Windows mostrerebbe una
        # sessione vuota
        self._smtc.is_enabled = bool(title)
        if not title:
            return
        props = self._smtc.display_updater.music_properties
        props.title = title
        props.artist = "Cove"
        self._smtc.display_updater.update()

    @Slot(QMediaPlayer.PlaybackState)
    def set_state(self, state: QMediaPlayer.PlaybackState) -> None:
        from winrt.windows.media import MediaPlaybackStatus as Status
        self._smtc.playback_status = {
            QMediaPlayer.PlayingState: Status.PLAYING,
            QMediaPlayer.PausedState: Status.PAUSED,
        }.get(state, Status.STOPPED)

    def close(self) -> None:
        self._smtc.remove_button_pressed(self._token)
        self._smtc.is_enabled = False


def make_media_controls(parent: QObject):
    if IS_WIN:
        return WindowsMediaControls(parent)
    from mpris import MprisControls  # accanto ad app.py
    return MprisControls(parent)


# ============================ Istanza singola ============================

class InstanceGuard(QObject):
    """Una sola Cove per sessione. Su Windows lo dice un mutex con nome (lo
    controlla anche Setup: AppMutex in cove.iss), su Linux un file di lock; la
    pipe locale serve alla seconda istanza per chiedere alla prima di aprire il
    pannello."""

    MUTEX = "CoveAppMutex"
    ERROR_ALREADY_EXISTS = 183

    show_requested = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        user = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
        self._pipe = f"Cove-{user}"
        self._server: QLocalServer | None = None
        if IS_WIN:
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            # handle mai chiuso: il mutex vive quanto il processo
            self._mutex = kernel32.CreateMutexW(None, False, self.MUTEX)
            self.is_primary = not (self._mutex and ctypes.get_last_error() == self.ERROR_ALREADY_EXISTS)
        else:
            # QLockFile riconosce da sé un lock rimasto da un processo morto
            self._lock = QLockFile(str(DATA_DIR / "cove.lock"))
            self.is_primary = self._lock.tryLock(0)

    def listen(self) -> None:
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.UserAccessOption)
        self._server.newConnection.connect(self._on_connection)
        # su Linux il socket di una Cove terminata male resterebbe in /tmp
        QLocalServer.removeServer(self._pipe)
        if not self._server.listen(self._pipe):
            print(f"[istanza] pipe non disponibile: {self._server.errorString()}", file=sys.stderr)

    def _on_connection(self) -> None:
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            sock.disconnected.connect(sock.deleteLater)
        self.show_requested.emit()

    def notify_primary(self) -> None:
        sock = QLocalSocket()
        sock.connectToServer(self._pipe)
        if sock.waitForConnected(2000):
            sock.write(b"show\n")
            sock.waitForBytesWritten(1000)
            sock.disconnectFromServer()


# ============================ Identità nel sistema ============================

APP_ID = "Cove"  # AppUserModelID: lo stesso è sui collegamenti creati da cove.iss
DESKTOP_ID = "cove"  # nome del file .desktop su Linux (app_id per Wayland, MPRIS)


def set_app_id() -> None:
    """Windows: senza un AppUserModelID Windows attribuisce Cove a Python (il
    processo è pythonw.exe). Con l'ID, e il collegamento del menu Start che ha
    lo stesso, riquadro multimediale e notifiche mostrano "Cove" con la sua
    icona. Linux: il nome del file .desktop. Va chiamata prima di mostrare
    qualsiasi finestra."""
    if IS_WIN:
        from ctypes import wintypes
        shell32 = ctypes.WinDLL("shell32")
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
        shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    else:
        QGuiApplication.setDesktopFileName(DESKTOP_ID)


# ============================ Avvio all'accesso (Linux) ============================

# Su Windows se ne occupa l'installer (collegamento in Esecuzione automatica).
# Su Linux una voce in ~/.config/autostart, lo standard XDG che GNOME, KDE,
# XFCE e uwsm seguono; i compositor senza sessione completa (Hyprland, Sway…)
# vogliono invece un exec-once nella loro configurazione.

AUTOSTART_FILE = (Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
                  / "autostart" / f"{DESKTOP_ID}.desktop")


def _desktop_quote(arg: str) -> str:
    """Argomento per la riga Exec di un file .desktop (tra virgolette doppie)."""
    for ch in ("\\", '"', "`", "$"):
        arg = arg.replace(ch, "\\" + ch)
    return f'"{arg}"'


def launch_command() -> list[str]:
    """Il comando che avvia questa Cove: l'AppImage se gira da lì (APPIMAGE la
    imposta il runtime dell'AppImage), altrimenti python app.py."""
    appimage = os.environ.get("APPIMAGE")
    if appimage:
        return [appimage]
    return [sys.executable, str(APP_DIR / "app.py")]


def autostart_enabled() -> bool:
    return AUTOSTART_FILE.exists()


def set_autostart(on: bool) -> None:
    if not on:
        AUTOSTART_FILE.unlink(missing_ok=True)
        return
    AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUTOSTART_FILE.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Cove\n"
        "Comment=Audio di sottofondo nel system tray\n"
        f"Exec={' '.join(_desktop_quote(a) for a in launch_command())}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n",
        encoding="utf-8",
    )


# ============================ Main ============================

def main() -> int:
    set_app_id()
    QApplication.setQuitOnLastWindowClosed(False)
    app = QApplication(sys.argv)
    app.setApplicationName("Cove")
    app.setOrganizationName("Cove")
    print(f"[qt] piattaforma {app.platformName()}", file=sys.stderr)

    if not QSystemTrayIcon.isSystemTrayAvailable():
        print("System tray non disponibile su questo sistema.", file=sys.stderr)
        QMessageBox.critical(
            None, "Cove",
            "Non trovo un'area di notifica (system tray): Cove vive lì.\n\n"
            "Su GNOME serve l'estensione «AppIndicator and KStatusNotifierItem Support»; "
            "con Hyprland, Sway e simili una barra con il tray (Waybar, Noctalia…).")
        return 1

    guard = InstanceGuard(app)
    if not guard.is_primary:
        guard.notify_primary()  # la prima istanza apre il pannello
        return 0
    guard.listen()

    config = Config.load()
    icon = make_icon()
    app.setWindowIcon(icon)

    popup = PopupWindow(config)
    guard.show_requested.connect(popup.reveal)
    mixer = popup.mixer

    tray = QSystemTrayIcon(icon)
    tray.setToolTip("Cove — click per aprire")
    app.tray_ref = tray  # type: ignore[attr-defined]

    menu = QMenu()
    act_open = QAction("Apri pannello", menu)
    act_open.triggered.connect(popup.reveal)
    menu.addAction(act_open)

    act_play = QAction("Riproduci il mix", menu)
    act_play.triggered.connect(mixer.toggle_all)
    menu.addAction(act_play)

    # Scene salvate: si richiamano anche da qui, senza aprire il pannello
    scenes_menu = QMenu("Scene", menu)
    menu.addMenu(scenes_menu)

    def recall_from_tray(name: str) -> None:
        loaded, missing = mixer.recall_scene(name)
        if not loaded:
            tray.showMessage(name, "I suoni di questa scena non ci sono più.",
                             QSystemTrayIcon.Warning, 5000)
        elif missing:
            text = ("Un suono della scena non c'è più" if missing == 1
                    else f"{missing} suoni della scena non ci sono più")
            tray.showMessage(name, text + ": il resto è com'era.",
                             QSystemTrayIcon.Information, 5000)

    def fill_scenes_menu() -> None:
        scenes_menu.clear()
        current = mixer.current_scene()
        names = mixer.saved_scenes()
        for name in names:
            act = scenes_menu.addAction(name.replace("&", "&&"))
            act.setCheckable(True)
            act.setChecked(name == current)
            act.triggered.connect(lambda _c=False, n=name: recall_from_tray(n))
        scenes_menu.menuAction().setVisible(bool(names))
    mixer.scenes_changed.connect(fill_scenes_menu)
    menu.aboutToShow.connect(fill_scenes_menu)
    fill_scenes_menu()

    act_folder = QAction("Apri cartella download", menu)
    def open_dl_folder():
        config.download_dir.mkdir(parents=True, exist_ok=True)
        reveal_in_file_manager(config.download_dir)
    act_folder.triggered.connect(open_dl_folder)
    menu.addAction(act_folder)

    act_builtins = QAction("Ripristina suoni inclusi", menu)
    act_builtins.triggered.connect(popup.restore_builtins)
    menu.addAction(act_builtins)
    menu.aboutToShow.connect(lambda: act_builtins.setVisible(bool(config.hidden_builtins)))

    if not IS_WIN:
        act_autostart = QAction("Avvia all'accesso", menu)
        act_autostart.setCheckable(True)
        act_autostart.setChecked(autostart_enabled())
        if autostart_enabled():
            set_autostart(True)  # l'AppImage può essere stata spostata
        def on_autostart(on: bool) -> None:
            try:
                set_autostart(on)
            except OSError as e:
                tray.showMessage("Avvio all'accesso", f"Non riesco a cambiarlo: {e}",
                                 QSystemTrayIcon.Warning, 5000)
            act_autostart.setChecked(autostart_enabled())
        act_autostart.toggled.connect(on_autostart)
        menu.addAction(act_autostart)

    menu.addSeparator()
    act_quit = QAction("Esci", menu)
    act_quit.triggered.connect(app.quit)
    menu.addAction(act_quit)
    tray.setContextMenu(menu)

    def on_activated(reason):
        # Solo il click singolo: un doppio click arriva come Trigger seguito da
        # DoubleClick, e gestirli entrambi apriva e richiudeva il pannello.
        if reason == QSystemTrayIcon.Trigger:
            popup.toggle()
    tray.activated.connect(on_activated)

    def on_mix_changed() -> None:
        titles = mixer.titles()
        act_play.setEnabled(bool(titles))
        act_play.setText("Metti in pausa il mix" if mixer.is_playing() else "Riproduci il mix")
        tray.setToolTip("Cove — " + " + ".join(titles) if titles else "Cove — click per aprire")
    mixer.changed.connect(on_mix_changed)
    on_mix_changed()

    # yt-dlp aggiornato da PyPI: all'avvio, ogni 6 ore (il controllo vero parte
    # solo se l'ultimo ha più di un giorno) e subito dopo un download fallito.
    cleanup_ytdlp_dir()
    updater = YtDlpUpdater(app)

    def on_ytdlp_updated(version: str, notify: bool) -> None:
        if notify:
            tray.showMessage("yt-dlp aggiornato",
                             f"Installata la versione {version}: riprova il download.",
                             QSystemTrayIcon.Information, 5000)
    updater.updated.connect(on_ytdlp_updated)
    popup.download_failed.connect(lambda: updater.check(YTDLP_RETRY_AFTER, notify=True))
    updater.check()
    update_timer = QTimer(app)
    update_timer.timeout.connect(updater.check)
    update_timer.start(6 * 3600 * 1000)
    app.aboutToQuit.connect(popup.shutdown)

    # Tasti multimediali di tastiere e cuffie, tramite i controlli del sistema
    try:
        controls = make_media_controls(app)
    except Exception as e:  # pacchetti assenti, SMTC o D-Bus non disponibili
        print(f"[media] tasti multimediali non disponibili: {type(e).__name__}: {e}",
              file=sys.stderr)
    else:
        controls.play.connect(mixer.play_all)
        controls.pause.connect(mixer.pause_all)
        controls.stop.connect(mixer.pause_all)  # Stop ferma il mix ma lo tiene
        controls.toggle.connect(mixer.toggle_all)
        controls.raise_.connect(popup.reveal)

        def update_controls() -> None:
            controls.set_track(" + ".join(mixer.titles()))
            controls.set_state(mixer.playback_state())
        mixer.changed.connect(update_controls)
        app.aboutToQuit.connect(controls.close)
    # dopo i controlli del sistema, così il mix ripreso arriva anche a loro
    popup.restore_mix()

    tray.show()
    if not config.welcomed:  # solo al primo avvio, non a ogni accesso
        tray.showMessage(
            "Cove attivo",
            "Click sull'icona per aprire il pannello.",
            QSystemTrayIcon.Information,
            2500,
        )
        config.welcomed = True
        config.save()

    def excepthook(exctype, value, tb):
        traceback.print_exception(exctype, value, tb)
        tray.showMessage("Errore", f"{exctype.__name__}: {value}", QSystemTrayIcon.Critical, 5000)
    sys.excepthook = excepthook

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
