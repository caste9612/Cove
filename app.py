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
    QAction, QColor, QDesktopServices, QGuiApplication, QIcon, QPainter,
    QPainterPath, QPen, QPixmap, QPolygonF,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer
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


def _clamp_vol(v) -> int:
    return max(0, min(100, int(v)))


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
                                   for k, v in (data.get("track_volumes") or {}).items()},
                    panel_corner=corner if corner in PANEL_CORNERS else "auto",
                    welcomed=bool(data.get("welcomed", False)),
                    hidden_builtins=[str(n) for n in data.get("hidden_builtins", [])
                                     if n in BUILTIN_SOUNDS],
                )
            except Exception:
                pass
        return cls()

    def save(self) -> None:
        data = {"download_dir": str(self.download_dir), "loop": self.loop,
                "volume": self.volume, "mix": self.mix, "track_volumes": self.track_volumes,
                "panel_corner": self.panel_corner, "welcomed": self.welcomed,
                "hidden_builtins": self.hidden_builtins}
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
            for w in (self.open_btn, self.del_btn, self.toggle_btn, self.vol_box):
                w.hide()

    @staticmethod
    def _short_url(url: str) -> str:
        m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url)
        return f"YouTube • {m.group(1)}" if m else url[:60]

    def _show_library(self) -> None:
        for w in (self.progress, self.cancel_btn, self.status_lbl):
            w.hide()
        for w in (self.open_btn, self.del_btn, self.toggle_btn, self.vol_box):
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
    """Un file del mix."""

    ended = Signal(str)          # key: finito (ripetizione spenta)
    failed = Signal(str, str)    # key, messaggio

    FADE_IN_MS = 400   # i preset sono loop senza fade nel file: partirebbero di colpo
    FADE_OUT_MS = 250

    def __init__(self, key: str, path: str, parent: QObject | None = None):
        super().__init__(parent)
        self.key = key
        self.path = path
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self._gain = 0.0   # volume voluto, senza dissolvenza
        self._k = 0.0      # fattore della dissolvenza, 0–1
        self._after_fade = None   # "pause" o "dispose" a dissolvenza finita
        self.audio.setVolume(0.0)

        self._fade = QVariantAnimation(self)
        self._fade.valueChanged.connect(self._on_fade_step)
        self._fade.finished.connect(self._on_fade_done)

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
        for sig in (self.player.playbackStateChanged, self.player.mediaStatusChanged,
                    self.player.errorOccurred):
            sig.disconnect()
        self.player.stop()
        self.player.setSource(QUrl())
        self.deleteLater()

    def _apply(self) -> None:
        self.audio.setVolume(self._gain * self._k)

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
        self._emit_all()

    def pause_all(self) -> None:
        if not self._tracks or self._paused:
            return
        self._paused = True
        for t in self._tracks.values():
            t.pause()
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
        self._save_mix()
        self._emit_all()

    def release(self, path: str) -> None:
        """Toglie subito il file dal mix e lo chiude (prima di eliminarlo)."""
        key = path_key(path)
        if key in self._tracks:
            self._remove(key, fade=False)

    def forget(self, path: str) -> None:
        """File eliminato: via anche il suo volume salvato."""
        if self.config.track_volumes.pop(path_key(path), None) is not None:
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
        if self._save_timer.isActive():
            self._save_timer.stop()
            self.config.save()

    # ---- internals ----

    def _gain(self, key: str) -> float:
        vol = self.config.track_volumes.get(key, TRACK_VOLUME_DEFAULT)
        return vol / 100.0 * self.config.volume / 100.0

    def _add(self, path: str) -> None:
        key = path_key(path)
        t = Track(key, path, self)
        t.set_loop(self.config.loop)
        t.set_gain(self._gain(key))
        t.set_muted(self._muted)
        t.ended.connect(self._on_ended)
        t.failed.connect(self._on_failed)
        self._tracks[key] = t

    def _remove(self, key: str, fade: bool) -> None:
        t = self._tracks.pop(key, None)
        if t is None:
            return
        t.remove(fade)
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
        self.title_lbl.setToolTip(Path(self.path).name)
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

        self.update_position()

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
            fm = self.title_lbl.fontMetrics()
            self.title_lbl.setText(fm.elidedText(self._title_full, Qt.ElideRight,
                                                 max(40, self.title_lbl.width() - 4)))
        return super().eventFilter(obj, event)


class MixerWidget(QFrame):
    """Il mix in fondo al pannello: play/pausa di tutto il mix, una striscia
    per ogni suono (avanzamento, volume, togli), ripetizione, muto e volume
    generale."""

    MAX_STRIPS_VISIBLE = 4   # oltre, le strisce scorrono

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

        self.folder_lbl = QLabel(self._folder_label())
        self.folder_lbl.setObjectName("hint")
        self.folder_lbl.setToolTip(str(self.config.download_dir))
        inner.addWidget(self.folder_lbl)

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
        inner.addLayout(url_row)

        self.url_error = QLabel()
        self.url_error.setObjectName("error")
        self.url_error.setWordWrap(True)
        self.url_error.hide()
        inner.addWidget(self.url_error)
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
        inner.addWidget(self.scroll, 1)

        # Mixer: più file insieme; in fondo i controlli generali
        self.mixer = Mixer(self.config, self)
        self.mixer.track_state_changed.connect(self._sync_rows)
        self.mixer.track_failed.connect(self._on_track_failed)
        self.mixer_widget = MixerWidget(self.mixer)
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
        # Altezza: base 250 (header + url + mixer) + 72 per riga (max 6 visibili,
        # le altre via scroll). Al massimo l'85% dell'altezza schermo.
        h = max(POPUP_H_MIN, 250 + 72 * min(len(self._rows), 6) + self._strips_height())
        h = min(h, int(avail.height() * 0.85))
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
            self.hide_animated()
        else:
            super().keyPressEvent(event)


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
