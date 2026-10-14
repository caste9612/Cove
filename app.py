"""
Cove — Tray app per scaricare audio YouTube alla massima qualità (Opus nativo)
e riprodurlo direttamente nel pannello. Pensato per audio di concentrazione
(rumore bianco, pioggia, drone ambient).
"""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

# Forziamo il backend FFmpeg di QtMultimedia per supportare Opus/WebM
# su Windows senza dipendere dai codec installati nel sistema.
os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")

# ---- Logging a file fin dal boot: pythonw non ha console, quindi stdout e
# stderr andrebbero persi. Cattura anche le eccezioni non gestite.
def _early_log_setup() -> None:
    log_path = Path(__file__).resolve().parent / "cove.log"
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
from ctypes import wintypes
from dataclasses import dataclass

from PySide6.QtCore import (
    Qt, QEasingCurve, QEvent, QObject, QPointF, QProcess, QProcessEnvironment,
    QPropertyAnimation, QRect, QRectF, QSize, QUrl, QTimer, QVariantAnimation,
    Signal, Slot,
)
from PySide6.QtGui import (
    QAction, QColor, QGuiApplication, QIcon, QPainter, QPainterPath, QPen, QPixmap,
    QPolygonF,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QSlider, QSystemTrayIcon, QVBoxLayout, QWidget,
)


# ============================ Config persistente ============================

# Cartella dell'app: quella di app.py (Cove.exe avvia runtime\pythonw.exe app.py)
APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
BUILTIN_DIR = APP_DIR / "audio"
DEFAULT_DOWNLOAD_DIR = BUILTIN_DIR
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


@dataclass
class Config:
    download_dir: Path = DEFAULT_DOWNLOAD_DIR
    loop: bool = True
    volume: int = 70        # 0–100
    last_track: str = ""    # ricaricato in pausa all'avvio
    welcomed: bool = False  # notifica "Cove attivo" già mostrata (solo al primo avvio)

    @classmethod
    def load(cls) -> "Config":
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                return cls(
                    download_dir=Path(data.get("download_dir", str(DEFAULT_DOWNLOAD_DIR))),
                    loop=bool(data.get("loop", True)),
                    volume=max(0, min(100, int(data.get("volume", 70)))),
                    last_track=str(data.get("last_track", "")),
                    welcomed=bool(data.get("welcomed", False)),
                )
            except Exception:
                pass
        return cls()

    def save(self) -> None:
        data = {"download_dir": str(self.download_dir), "loop": self.loop,
                "volume": self.volume, "last_track": self.last_track, "welcomed": self.welcomed}
        try:
            CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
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
    """Icona dell'app: carica icon.ico se presente, altrimenti la disegna."""
    ico_path = APP_DIR / "icon.ico"
    if ico_path.exists():
        return QIcon(str(ico_path))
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

YTDLP_DIR = APP_DIR / "ytdlp"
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
    """pythonw accanto all'interprete corrente: nessuna finestra console."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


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


# ============================ UI: riga singolo download ============================

class DownloadRow(QFrame):
    open_folder_requested = Signal(str)
    play_requested = Signal(str)
    delete_requested = Signal(str)
    cancel_requested = Signal(int)
    dismiss_requested = Signal(int)

    def __init__(self, row_id: int, url: str = "", existing_file: str = "",
                 parent: QWidget | None = None):
        super().__init__(parent)
        self.row_id = row_id
        self.url = url
        self.file_path = existing_file
        self.is_library = bool(existing_file)
        self.setObjectName("DownloadRow")
        self.setStyleSheet("""
            #DownloadRow { background: #2b2018; border-radius: 8px; }
            QLabel { color: #fff4e8; }
            QLabel#status { color: #c9a98c; font-size: 11px; }
            QProgressBar { background: #1a1410; border: none; border-radius: 4px; height: 6px; text-align: center; color: transparent; }
            QProgressBar::chunk { background: #ff8a3d; border-radius: 4px; }
            QPushButton { background: transparent; color: #ff8a3d; border: 1px solid #6e4d34; border-radius: 4px; padding: 2px 8px; font-size: 11px; }
            QPushButton:hover { background: #5a3e2a; }
        """)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(4)

        initial_title = Path(existing_file).name if existing_file else self._short_url(url)
        self.title_lbl = QLabel(initial_title)
        self.title_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        self.title_lbl.setWordWrap(False)
        self.title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._title_full = initial_title

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(100 if self.is_library else 0)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        self.status_lbl = QLabel("Pronto" if self.is_library else "In coda…")
        self.status_lbl.setObjectName("status")
        self.status_lbl.setWordWrap(True)  # gli errori di yt-dlp possono essere lunghi
        self.status_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        if self.is_library:
            self.status_lbl.setStyleSheet("color: #c9a98c; font-size: 11px;")
        bottom.addWidget(self.status_lbl, 1)

        self.open_btn = QPushButton("Cartella")
        self.play_btn = QPushButton("Riproduci")
        self.cancel_btn = QPushButton("Annulla")
        self.del_btn = QPushButton("✕")
        self.del_btn.setToolTip("Elimina file")
        self.open_btn.clicked.connect(lambda: self.open_folder_requested.emit(self.file_path))
        self.play_btn.clicked.connect(lambda: self.play_requested.emit(self.file_path))
        self.cancel_btn.clicked.connect(lambda: self.cancel_requested.emit(self.row_id))
        self.del_btn.clicked.connect(self._on_del_clicked)
        if self.is_library:
            self.open_btn.show()
            self.play_btn.show()
            self.del_btn.show()
            self.cancel_btn.hide()
            self.progress.hide()
        else:
            self.open_btn.hide()
            self.play_btn.hide()
            self.del_btn.hide()
        bottom.addWidget(self.open_btn)
        bottom.addWidget(self.play_btn)
        bottom.addWidget(self.cancel_btn)
        bottom.addWidget(self.del_btn)

        lay.addWidget(self.title_lbl)
        lay.addWidget(self.progress)
        lay.addLayout(bottom)

    @staticmethod
    def _short_url(url: str) -> str:
        m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url)
        return f"YouTube • {m.group(1)}" if m else url[:60]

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

    def _show_dismiss(self) -> None:
        self.progress.hide()
        self.cancel_btn.hide()
        self.del_btn.setToolTip("Rimuovi dalla lista")
        self.del_btn.show()

    @Slot(float, str)
    def on_progress(self, pct: float, status: str) -> None:
        self.progress.setValue(int(pct))
        self.status_lbl.setText(status)

    @Slot(str, bool, str)
    def on_finished(self, file_path: str, ok: bool, error: str) -> None:
        if ok:
            self.file_path = file_path
            self._title_full = Path(file_path).name
            self.title_lbl.setToolTip(self._title_full)
            self._apply_elided_title()
            self.progress.setValue(100)
            self.progress.hide()
            self.cancel_btn.hide()
            self.status_lbl.setText("Pronto")
            self.status_lbl.setStyleSheet("color: #6ee7b7; font-size: 11px;")
            self.is_library = True
            self.open_btn.show()
            self.play_btn.show()
            self.del_btn.show()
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


# ============================ Player integrato ============================

def _fmt_time(ms: int) -> str:
    if ms <= 0:
        return "0:00"
    s = ms // 1000
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


class PlayerWidget(QFrame):
    """Mini player audio integrato. Usa QMediaPlayer con backend FFmpeg."""

    loop_changed = Signal(bool)
    volume_changed = Signal(int)                         # 0–100, dallo slider
    track_changed = Signal(str)                          # titolo del brano caricato
    state_changed = Signal(QMediaPlayer.PlaybackState)

    FADE_IN_MS = 400

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("Player")
        self.setStyleSheet("""
            #Player { background: #2a1f17; border-radius: 10px; border: 1px solid #5a3e2a; }
            QLabel { color: #fff4e8; }
            QLabel#track { font-weight: 600; font-size: 12px; }
            QLabel#time  { color: #c9a98c; font-size: 10px; }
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
            QSlider::groove:horizontal {
                height: 4px; background: #1a1410; border-radius: 2px;
            }
            QSlider::sub-page:horizontal { background: #ff8a3d; border-radius: 2px; }
            QSlider::add-page:horizontal { background: #1a1410; border-radius: 2px; }
            QSlider::handle:horizontal {
                background: #fff4e8; width: 10px; height: 10px;
                margin: -4px 0; border-radius: 5px;
            }
            QSlider::handle:horizontal:hover { background: #ffffff; }
        """)

        self._player = QMediaPlayer(self)
        self._audio = QAudioOutput(self)
        self._player.setAudioOutput(self._audio)
        self._audio.setVolume(0.7)
        self._user_seeking = False
        self._title_full = ""

        # L'uscita segue il dispositivo predefinito di Windows: QAudioOutput
        # resta su quello che c'era alla sua creazione, quindi cuffie o casse
        # scelte con Cove aperto non sarebbero usate fino al riavvio.
        # audioOutputsChanged arriva anche quando cambia il predefinito.
        self._devices = QMediaDevices(self)
        self._devices.audioOutputsChanged.connect(self._follow_default_output)

        # Dissolvenza in entrata a ogni avvio/ripresa: i preset sono loop senza
        # fade nel file, quindi senza questa partirebbero di colpo.
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(self.FADE_IN_MS)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.valueChanged.connect(self._on_fade_step)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        # Riga 1: titolo
        self.track_lbl = QLabel("Nessun brano in riproduzione")
        self.track_lbl.setObjectName("track")
        self.track_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.track_lbl.setMinimumWidth(0)
        lay.addWidget(self.track_lbl)

        # Riga 2: seek slider + tempo
        seek_row = QHBoxLayout()
        seek_row.setSpacing(8)
        self.pos_slider = QSlider(Qt.Horizontal)
        self.pos_slider.setRange(0, 0)
        self.pos_slider.sliderPressed.connect(self._on_seek_pressed)
        self.pos_slider.sliderReleased.connect(self._on_seek_released)
        self.pos_slider.sliderMoved.connect(self._on_seek_moved)
        self.time_lbl = QLabel("0:00 / 0:00")
        self.time_lbl.setObjectName("time")
        seek_row.addWidget(self.pos_slider, 1)
        seek_row.addWidget(self.time_lbl)
        lay.addLayout(seek_row)

        # Riga 3: controlli (play/pause + volume)
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(8)
        self.play_btn = QPushButton()
        self.play_btn.setObjectName("playbtn")
        self.play_btn.setIcon(_filled_play_icon(18))
        self.play_btn.setIconSize(QSize(18, 18))
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setEnabled(False)
        self.play_btn.clicked.connect(self.toggle_play)
        ctrl_row.addWidget(self.play_btn)

        self.loop_btn = QPushButton()
        self.loop_btn.setObjectName("flat")
        self.loop_btn.setCheckable(True)
        self.loop_btn.setIconSize(QSize(16, 16))
        self.loop_btn.setCursor(Qt.PointingHandCursor)
        self.loop_btn.toggled.connect(self._on_loop_toggled)
        ctrl_row.addWidget(self.loop_btn)
        self.set_loop(True)

        ctrl_row.addStretch(1)

        self.vol_icon_btn = QPushButton()
        self.vol_icon_btn.setObjectName("flat")
        self.vol_icon_btn.setIcon(_volume_icon(16))
        self.vol_icon_btn.setIconSize(QSize(16, 16))
        self.vol_icon_btn.setCursor(Qt.PointingHandCursor)
        self.vol_icon_btn.clicked.connect(self._toggle_mute)
        ctrl_row.addWidget(self.vol_icon_btn)

        self.vol_slider = QSlider(Qt.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(70)
        self.vol_slider.setFixedWidth(80)
        self.vol_slider.valueChanged.connect(self._on_volume_changed)
        ctrl_row.addWidget(self.vol_slider)
        lay.addLayout(ctrl_row)

        # Segnali del player
        self._player.positionChanged.connect(self._on_position)
        self._player.durationChanged.connect(self._on_duration)
        self._player.playbackStateChanged.connect(self._on_state)
        self._player.errorOccurred.connect(self._on_error)

    # ---- API pubblica ----

    def load(self, file_path: str) -> bool:
        """Carica il brano senza farlo partire."""
        if not file_path or not Path(file_path).exists():
            return False
        self._title_full = Path(file_path).name
        self._apply_elided_title()
        self.track_lbl.setToolTip(self._title_full)
        self._player.setSource(QUrl.fromLocalFile(str(Path(file_path).resolve())))
        self.play_btn.setEnabled(True)
        self.track_changed.emit(Path(file_path).stem)
        # anche se lo stato non cambia (già fermo): i controlli di Windows
        # devono sapere che c'è un brano pronto
        self.state_changed.emit(self._player.playbackState())
        return True

    def load_and_play(self, file_path: str) -> None:
        if self.load(file_path):
            self._play()

    def set_volume(self, value: int) -> None:
        self.vol_slider.setValue(value)

    def toggle_play(self) -> None:
        if self._player.playbackState() == QMediaPlayer.PlayingState:
            self._player.pause()
        else:
            self._play()

    def play(self) -> None:
        if not self._player.source().isEmpty():
            self._play()

    def pause(self) -> None:
        self._player.pause()

    def stop(self) -> None:
        self._player.stop()

    def seek_relative(self, ms: int) -> None:
        dur = self._player.duration()
        if dur > 0:
            self._player.setPosition(max(0, min(self._player.position() + ms, dur)))

    def release(self, file_path: str) -> None:
        """Scarica il brano se è file_path: finché il player lo tiene aperto,
        Windows non lo lascia eliminare."""
        src = self._player.source()
        if not src.isLocalFile() or Path(src.toLocalFile()).resolve() != Path(file_path).resolve():
            return
        self._player.stop()
        self._player.setSource(QUrl())
        self._title_full = ""
        self._apply_elided_title()
        self.track_lbl.setToolTip("")
        self.play_btn.setEnabled(False)
        self.track_changed.emit("")

    def set_loop(self, on: bool) -> None:
        """Imposta la ripetizione senza emettere loop_changed."""
        self.loop_btn.blockSignals(True)
        self.loop_btn.setChecked(on)
        self.loop_btn.blockSignals(False)
        self._apply_loop(on)

    # ---- internals ----

    def _play(self) -> None:
        # Volume a zero finché il player non entra in PlayingState: lì
        # _on_state avvia la dissolvenza fino al valore dello slider.
        if self._player.playbackState() != QMediaPlayer.PlayingState:
            self._fade.stop()
            self._audio.setVolume(0.0)
        self._player.play()

    def _on_fade_step(self, k: float) -> None:
        self._audio.setVolume(self.vol_slider.value() / 100.0 * k)

    def _on_loop_toggled(self, on: bool) -> None:
        self._apply_loop(on)
        self.loop_changed.emit(on)

    def _apply_loop(self, on: bool) -> None:
        self._player.setLoops(QMediaPlayer.Loops.Infinite if on else QMediaPlayer.Loops.Once)
        self.loop_btn.setIcon(_repeat_icon(16, "#ff8a3d" if on else "#6e4d34"))
        self.loop_btn.setToolTip("Ripetizione attiva" if on else "Ripetizione disattivata")

    def _apply_elided_title(self) -> None:
        fm = self.track_lbl.fontMetrics()
        avail = max(60, self.track_lbl.width() - 6)
        self.track_lbl.setText(fm.elidedText(self._title_full or "Nessun brano in riproduzione",
                                             Qt.ElideMiddle, avail))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._apply_elided_title()

    @Slot(int)
    def _on_position(self, pos: int) -> None:
        if not self._user_seeking:
            self.pos_slider.setValue(pos)
        self._update_time_label(pos, self._player.duration())

    @Slot(int)
    def _on_duration(self, dur: int) -> None:
        self.pos_slider.setRange(0, max(0, dur))
        self._update_time_label(self._player.position(), dur)

    def _update_time_label(self, pos: int, dur: int) -> None:
        self.time_lbl.setText(f"{_fmt_time(pos)} / {_fmt_time(dur)}")

    @Slot(QMediaPlayer.PlaybackState)
    def _on_state(self, state) -> None:
        if state == QMediaPlayer.PlayingState:
            self.play_btn.setIcon(_filled_pause_icon(18))
            self._fade.start()
        else:
            self.play_btn.setIcon(_filled_play_icon(18))
        self.state_changed.emit(state)

    @Slot(QMediaPlayer.Error, str)
    def _on_error(self, err, msg: str) -> None:
        if err == QMediaPlayer.NoError:
            return
        self.track_lbl.setText(f"Errore player: {msg or err}")
        self.track_lbl.setToolTip(msg or "")

    def _on_seek_pressed(self) -> None:
        self._user_seeking = True

    def _on_seek_released(self) -> None:
        self._player.setPosition(self.pos_slider.value())
        self._user_seeking = False

    def _on_seek_moved(self, value: int) -> None:
        self._update_time_label(value, self._player.duration())

    def _on_volume_changed(self, value: int) -> None:
        self._fade.stop()
        self._audio.setVolume(value / 100.0)
        self._audio.setMuted(False)
        self.vol_icon_btn.setIcon(_volume_icon(16, muted=(value == 0)))
        self.volume_changed.emit(value)

    def _toggle_mute(self) -> None:
        self._audio.setMuted(not self._audio.isMuted())
        self.vol_icon_btn.setIcon(_volume_icon(16, muted=self._audio.isMuted()))

    def _follow_default_output(self) -> None:
        default = QMediaDevices.defaultAudioOutput()
        if not default.isNull() and default != self._audio.device():
            print(f"[audio] uscita: {default.description()}", file=sys.stderr)
            self._audio.setDevice(default)


# ============================ Popup principale ============================

POPUP_W = 420
POPUP_H_MIN = 260
POPUP_MARGIN = 12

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

        # Player integrato
        self.player = PlayerWidget()
        self.player.set_loop(self.config.loop)
        self.player.loop_changed.connect(self._on_loop_changed)
        self.player.set_volume(self.config.volume)
        self.player.volume_changed.connect(self._on_volume_changed)
        inner.addWidget(self.player)

        # Il volume si salva a slider fermo, non a ogni passo
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(1000)
        self._save_timer.timeout.connect(self.config.save)

        # Animazione
        self._anim = QPropertyAnimation(self, b"geometry")
        self._anim.setDuration(180)
        self._anim.setEasingCurve(QEasingCurve(QEasingCurve.OutCubic))
        self._anim.finished.connect(self._on_anim_finished)
        self._closing = False
        # Chiusura automatica quando il pannello perde il focus (click fuori)
        self._dialog_open = False   # dialoghi del pannello: non lo chiudono
        self._auto_hidden_at = 0.0  # time.monotonic() dell'ultima chiusura automatica

        # Popola la libreria all'avvio
        self._refresh_library()

    # ----- helpers -----

    def _folder_label(self) -> str:
        s = str(self.config.download_dir)
        return s if len(s) <= 44 else "…" + s[-42:]

    def _target_geometry(self) -> QRect:
        screen = QGuiApplication.screenAt(self.cursor().pos()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        # Altezza: base 360 (header + url + player) + 56 per riga (max 6 visibili,
        # le altre via scroll). Al massimo l'85% dell'altezza schermo.
        h = max(POPUP_H_MIN, 360 + 56 * min(len(self._rows), 6))
        h = min(h, int(avail.height() * 0.85))
        x = avail.right() - POPUP_W - POPUP_MARGIN + 1
        y = avail.bottom() - h - POPUP_MARGIN + 1
        return QRect(x, y, POPUP_W, h)

    def _offscreen_geometry(self, target: QRect) -> QRect:
        # parte fuori schermo in basso, slide-up
        screen = QGuiApplication.screenAt(self.cursor().pos()) or QGuiApplication.primaryScreen()
        return QRect(target.x(), screen.geometry().bottom() + 4, target.width(), target.height())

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

    def _on_loop_changed(self, on: bool) -> None:
        self.config.loop = on
        self.config.save()

    def _on_volume_changed(self, value: int) -> None:
        self.config.volume = value
        self._save_timer.start()

    def restore_last_track(self) -> None:
        """All'avvio ricarica l'ultimo brano in pausa: Play o il tasto
        multimediale lo fanno ripartire."""
        self.player.load(self.config.last_track)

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
        """All'uscita: termina i download ancora in corso e salva il volume
        se il salvataggio era in attesa."""
        for dl in list(self._downloads.values()):
            dl.shutdown()
        if self._save_timer.isActive():
            self._save_timer.stop()
            self.config.save()

    def _connect_row(self, row: DownloadRow) -> None:
        row.open_folder_requested.connect(self._open_folder)
        row.play_requested.connect(self._play_file)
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
        if not file_path:
            return
        # apre Esplora risorse selezionando il file
        subprocess.Popen(["explorer", "/select,", str(Path(file_path))])

    @Slot(str)
    def _play_file(self, file_path: str) -> None:
        if not file_path:
            return
        if not Path(file_path).exists():  # cancellato fuori da Cove
            self._refresh_library()
            self._resize_animated()
            return
        self.player.load_and_play(file_path)
        self.config.last_track = file_path
        self.config.save()

    @Slot(str)
    def _delete_file(self, file_path: str) -> None:
        if not file_path:
            return
        path = Path(file_path)
        box = QMessageBox(QMessageBox.Warning, "Elimina file",
                          f"Eliminare definitivamente «{path.name}»?", parent=self)
        box.setWindowFlag(Qt.WindowStaysOnTopHint)  # come il pannello
        delete_btn = box.addButton("Elimina", QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton("Annulla", QMessageBox.RejectRole))
        with self._dialog():
            box.exec()
        if box.clickedButton() is not delete_btn:
            return
        key = str(path.resolve())
        rows = [row for row in self._rows.values()
                if row.file_path and str(Path(row.file_path).resolve()) == key]
        self.player.release(file_path)
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            for row in rows:
                row.show_error(f"Impossibile eliminare: {e.strerror or e}")
            return
        for row in rows:  # rimuovi anche la riga
            self._remove_row(row)
        if self.config.last_track and str(Path(self.config.last_track).resolve()) == key:
            self.config.last_track = ""
            self.config.save()
        self._resize_animated()

    def _library_files(self) -> list[Path]:
        """File della libreria nell'ordine del pannello: quelli della cartella
        di download dal più recente, poi i suoni inclusi."""
        builtin = [BUILTIN_DIR / name for name in BUILTIN_SOUNDS if (BUILTIN_DIR / name).is_file()]
        skip = {p.resolve() for p in builtin}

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
            key = str(Path(row.file_path).resolve())
            if key in current:  # stesso file scaricato di nuovo: basta una riga
                self._remove_row(row)
            else:
                current[key] = row
        ordered = []
        for p in self._library_files():
            row = current.pop(str(p.resolve()), None)
            if row is None:
                row = DownloadRow(self._next_row_id, existing_file=str(p))
                self._next_row_id += 1
                self._connect_row(row)
                self._rows[row.row_id] = row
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

# I tasti multimediali di tastiere e cuffie passano dai controlli multimediali
# di Windows (SMTC): Windows li manda alla sessione che sta suonando, quindi
# Cove non li toglie alle altre app, e compare nel riquadro multimediale di
# Windows con il titolo del brano. Il MediaPlayer WinRT non riproduce nulla:
# serve solo a ottenere un SMTC per un'app desktop.

class MediaControls(QObject):
    """SMTC di Windows. I pulsanti arrivano su un thread WinRT: i segnali Qt
    li portano nel thread principale."""

    play = Signal()
    pause = Signal()
    stop = Signal()
    next = Signal()
    previous = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        from winrt.windows.media import MediaPlaybackType
        from winrt.windows.media import SystemMediaTransportControlsButton as Button
        from winrt.windows.media.playback import MediaPlayer

        self._mp = MediaPlayer()
        self._mp.command_manager.is_enabled = False
        smtc = self._mp.system_media_transport_controls
        smtc.is_play_enabled = smtc.is_pause_enabled = smtc.is_stop_enabled = True
        smtc.is_next_enabled = smtc.is_previous_enabled = True
        smtc.display_updater.type = MediaPlaybackType.MUSIC
        self._buttons = {Button.PLAY: self.play, Button.PAUSE: self.pause, Button.STOP: self.stop,
                         Button.NEXT: self.next, Button.PREVIOUS: self.previous}
        self._token = smtc.add_button_pressed(self._on_button)
        self._smtc = smtc

    def _on_button(self, _sender, args) -> None:
        sig = self._buttons.get(args.button)
        if sig:
            sig.emit()

    @Slot(str)
    def set_track(self, title: str) -> None:
        # attivo solo con un brano caricato: senza, Windows mostrerebbe una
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


# ============================ Istanza singola ============================

class InstanceGuard(QObject):
    """Una sola Cove per sessione. Il mutex con nome dice se ce n'è già una
    (lo controlla anche Setup: AppMutex in cove.iss); la pipe locale serve
    alla seconda istanza per chiedere alla prima di aprire il pannello."""

    MUTEX = "CoveAppMutex"
    ERROR_ALREADY_EXISTS = 183

    show_requested = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._pipe = f"Cove-{os.environ.get('USERNAME', 'user')}"
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        # handle mai chiuso: il mutex vive quanto il processo
        self._mutex = kernel32.CreateMutexW(None, False, self.MUTEX)
        self.is_primary = not (self._mutex and ctypes.get_last_error() == self.ERROR_ALREADY_EXISTS)
        self._server: QLocalServer | None = None

    def listen(self) -> None:
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.UserAccessOption)
        self._server.newConnection.connect(self._on_connection)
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


# ============================ Identità di Windows ============================

APP_ID = "Cove"  # AppUserModelID: lo stesso è sui collegamenti creati da cove.iss


def set_app_id() -> None:
    """Senza un AppUserModelID Windows attribuisce Cove a Python (il processo è
    pythonw.exe). Con l'ID, e il collegamento del menu Start che ha lo stesso,
    riquadro multimediale e notifiche mostrano "Cove" con la sua icona. Va
    chiamata prima di mostrare qualsiasi finestra."""
    shell32 = ctypes.WinDLL("shell32")
    shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
    shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)


# ============================ Main ============================

def main() -> int:
    set_app_id()
    QApplication.setQuitOnLastWindowClosed(False)
    app = QApplication(sys.argv)
    app.setApplicationName("Cove")
    app.setOrganizationName("Cove")

    if not QSystemTrayIcon.isSystemTrayAvailable():
        print("System tray non disponibile su questo sistema.", file=sys.stderr)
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

    tray = QSystemTrayIcon(icon)
    tray.setToolTip("Cove — click per aprire")
    app.tray_ref = tray  # type: ignore[attr-defined]

    menu = QMenu()
    act_open = QAction("Apri pannello", menu)
    act_open.triggered.connect(popup.reveal)
    menu.addAction(act_open)

    act_folder = QAction("Apri cartella download", menu)
    def open_dl_folder():
        config.download_dir.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["explorer", str(config.download_dir)])
    act_folder.triggered.connect(open_dl_folder)
    menu.addAction(act_folder)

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

    # Tasti multimediali di tastiere e cuffie, tramite i controlli di Windows
    player = popup.player
    try:
        controls = MediaControls(app)
    except Exception as e:  # pacchetti winrt assenti o SMTC non disponibile
        print(f"[smtc] tasti multimediali non disponibili: {type(e).__name__}: {e}", file=sys.stderr)
    else:
        controls.play.connect(player.play)
        controls.pause.connect(player.pause)
        controls.stop.connect(player.stop)
        # Niente coda al momento: avanti/indietro = ±10 s
        controls.next.connect(lambda: player.seek_relative(10000))
        controls.previous.connect(lambda: player.seek_relative(-10000))
        player.track_changed.connect(controls.set_track)
        player.state_changed.connect(controls.set_state)
        app.aboutToQuit.connect(controls.close)
    # dopo i controlli di Windows, così il brano ripreso arriva anche a loro
    popup.restore_last_track()

    tray.show()
    if not config.welcomed:  # solo al primo avvio, non a ogni accesso a Windows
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
