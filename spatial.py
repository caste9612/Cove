"""Versione 3D di un suono, per l'ascolto in cuffia.

Cove non mescola l'audio da sé: ogni suono del mix è un QMediaPlayer. Per
mettere un suono in un punto intorno a chi ascolta se ne prepara una volta una
versione nuova, stereo binaurale: in cuffia arriva da quella direzione, da
quella distanza e dentro quell'ambiente. L'originale non si tocca.

Come si costruisce:
- ogni canale dell'originale diventa una o più sorgenti virtuali, filtrate
  con le misure della testa KU100 di SADIE II (data/hrtf_sadie_ku100.npz)
  per la loro direzione; più è largo il suono, più sorgenti, sfasate tra loro;
- la distanza abbassa il volume e un poco le frequenze alte (l'aria);
- l'ambiente aggiunge le riflessioni di pareti, pavimento e soffitto
  (sorgenti immagine fino al secondo ordine, ognuna dalla sua direzione) e
  una coda di riverbero che si spegne prima sugli acuti;
- dietro una finestra passano soprattutto le frequenze basse;
- tutto si riduce a quattro filtri, da ogni canale dell'originale a ogni
  orecchio, applicati al file intero a blocchi con la FFT.

La convoluzione è circolare: la coda del riverbero alla fine del file ricade
all'inizio, così il suono ripetuto non ha stacchi. Per scrivere il file in un
solo passaggio l'uscita è ruotata della lunghezza dei filtri (al massimo
qualche secondo): per un suono d'ambiente in ripetizione non cambia nulla.

Cove lo lancia in un processo a parte, uno alla volta; a mano:
    python spatial.py ORIGINALE DESTINAZIONE.opus --theta -30 --dist 1.5 --room baita
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

APP_DIR = Path(__file__).resolve().parent
HRTF_PATH = APP_DIR / "data" / "hrtf_sadie_ku100.npz"

SR = 48000
SPEED_OF_SOUND = 343.0    # m/s
EAR_HEIGHT = 1.2          # m, seduti
MIN_DIST, MAX_DIST = 0.5, 5.0
OPUS_LEVEL = 0.7          # compression_level di libsndfile: circa 160 kbps in stereo
PROGRESS_TAG = "COVE-3D|"
DONE_TAG = "COVE-3D-DONE|"

# Copie dello stesso suono in un suono largo: ognuna passa per un suo filtro
# a impulsi sparsi (rumore "velvet") lungo questi millisecondi. Così non si
# fondono in un punto solo, anche quando l'originale è mono.
DECORRELATE_MS = 20.0


def _wrap(deg: float) -> float:
    """Angolo in (−180, 180]."""
    return -((-deg + 180.0) % 360.0 - 180.0)


@dataclass
class Scene:
    """Dove sta un suono rispetto a chi ascolta."""
    theta: float = 0.0     # direzione in gradi: 0 davanti, positivi a destra, 180 dietro
    dist: float = 2.0      # metri
    width: float = 0.0     # 0 un punto, 1 tutto intorno
    elev: float = 0.0      # gradi sopra (+) o sotto (−) l'altezza delle orecchie
    room: str = "nessuno"
    behind: bool = False   # dietro una finestra

    def normalized(self) -> Scene:
        return Scene(
            theta=_wrap(float(self.theta)),
            dist=min(MAX_DIST, max(MIN_DIST, float(self.dist))),
            width=min(1.0, max(0.0, float(self.width))),
            elev=min(75.0, max(-45.0, float(self.elev))),
            room=self.room if self.room in ROOMS else "nessuno",
            behind=bool(self.behind),
        )


@dataclass(frozen=True)
class Room:
    label: str
    size: tuple[float, float, float] | None  # larghezza, profondità, altezza (m); None all'aperto
    walls: float      # quanto riflettono pareti, pavimento e soffitto (0–1)
    floor: float
    ceiling: float
    bright: float     # Hz: sopra questa frequenza le riflessioni si attenuano
    t60: float        # s: quanto ci mette la coda a calare di 60 dB
    tail: float       # livello della coda rispetto al suono diretto a 1 m


ROOMS: dict[str, Room] = {
    "nessuno": Room("Nessuno", None, 0.0, 0.0, 0.0, 20000.0, 0.0, 0.0),
    "stanza": Room("Stanza", (4.0, 5.0, 2.7), 0.5, 0.35, 0.5, 7000.0, 0.45, 0.22),
    "baita": Room("Baita di legno", (6.0, 8.0, 3.2), 0.6, 0.5, 0.55, 3500.0, 0.8, 0.24),
    "sala": Room("Grande sala", (18.0, 28.0, 9.0), 0.85, 0.7, 0.8, 9000.0, 2.8, 0.30),
    "aperto": Room("All'aperto", None, 0.0, 0.35, 0.0, 2500.0, 0.3, 0.04),
}


class Hrtf:
    """Le misure della testa: per ogni direzione, la risposta dei due orecchi."""

    def __init__(self, path: Path = HRTF_PATH):
        with np.load(path) as d:
            self.ir = d["hrir"].astype(np.float32)   # elevazioni × azimut × orecchie × campioni
            self.elevations = d["elevations"].astype(np.float64)
            self.az_step = int(d["az_step"])
            if int(d["samplerate"]) != SR:
                raise ValueError(f"{path.name}: frequenza {int(d['samplerate'])}, attesa {SR}")

    @property
    def taps(self) -> int:
        return self.ir.shape[3]

    def get(self, theta: float, elev: float) -> np.ndarray:
        """(2, campioni): la direzione misurata più vicina."""
        e = int(np.argmin(np.abs(self.elevations - elev)))
        a = int(round(_wrap(theta) / self.az_step)) % self.ir.shape[1]
        return self.ir[e, a]


# ---------------------------------------------------------------- filtri

def _virtual_sources(s: Scene) -> list[tuple[tuple[float, float], float, int | None]]:
    """((peso sinistro, peso destro), direzione, seme del decorrelatore o None)
    per il suono diretto."""
    if s.width < 0.02:
        k = 1.0 / math.sqrt(2.0)   # i due canali in un punto, stessa potenza
        return [((k, k), s.theta, None)]
    arc = s.width * 360.0
    n = min(8, max(2, 2 * math.ceil(arc / 90.0)))   # pari: metà per canale
    if arc >= 359.0:
        angles = [s.theta - 180.0 + (i + 0.5) * 360.0 / n for i in range(n)]
    else:
        angles = [s.theta + (i / (n - 1) - 0.5) * arc for i in range(n)]
    half = n // 2
    g = 1.0 / math.sqrt(half)
    # Con due sole sorgenti ognuna ha il suo canale: niente da decorrelare.
    # A destra lo stesso filtro della copia speculare a sinistra, rovesciato
    # (seme negativo): stesso timbro sui due lati, quindi nessuno sbilanciamento.
    return [((g, 0.0) if i < half else (0.0, g), th,
             None if n == 2 else (i if i < half else -(n - i)))
            for i, th in enumerate(angles)]


def _velvet(seed: int) -> np.ndarray:
    """Decorrelatore: impulsi ±1 sparsi (circa 1500 al secondo) che calano in
    DECORRELATE_MS. Timbro quasi piatto, fase diversa per ogni seme; un seme
    negativo dà il filtro del seme −seme−1 rovesciato nel tempo."""
    if seed < 0:
        return _velvet(-seed - 1)[::-1].copy()
    rng = np.random.default_rng(1000 + seed)
    n = int(DECORRELATE_MS / 1000.0 * SR)
    step = SR / 1500.0
    k = np.arange(int(n / step))
    pos = (k * step + rng.uniform(0.0, step - 1.0, len(k))).astype(int)
    v = np.zeros(n)
    v[pos] = rng.choice((-1.0, 1.0), len(k)) * np.exp(-3.0 * pos / n)
    return v / np.sqrt((v ** 2).sum())


def _direction(dx: float, dy: float, dz: float) -> tuple[float, float, float]:
    """Direzione (theta, elevazione) e distanza di un punto rispetto a chi ascolta,
    con x a destra, y davanti, z in alto."""
    r = math.sqrt(dx * dx + dy * dy + dz * dz)
    return math.degrees(math.atan2(dx, dy)), math.degrees(math.atan2(dz, math.hypot(dx, dy))), r


def _image(n: int, size: float, src: float) -> float:
    return n * size + (src if n % 2 == 0 else size - src)


def _hits(n: int) -> tuple[int, int]:
    """Riflessioni sulla parete a 0 e su quella opposta per l'immagine n."""
    k = abs(n)
    first, second = (k + 1) // 2, k // 2
    return (first, second) if n < 0 else (second, first)


def _reflections(s: Scene, room: Room) -> list[tuple]:
    """Sorgenti immagine: come le voci di _virtual_sources, più guadagno,
    percorso e taglio degli acuti."""
    k = 1.0 / math.sqrt(2.0)
    th, el = math.radians(s.theta), math.radians(s.elev)
    ox, oy, oz = (s.dist * math.cos(el) * math.sin(th), s.dist * math.cos(el) * math.cos(th),
                  s.dist * math.sin(el))
    out = []
    if room.size is None:
        if room.floor <= 0:
            return out
        # all'aperto c'è solo il terreno
        sz = max(0.1, EAR_HEIGHT + oz)
        r0 = math.sqrt(ox * ox + oy * oy + (sz - EAR_HEIGHT) ** 2)
        t, e, r = _direction(ox, oy, -sz - EAR_HEIGHT)
        out.append(((k, k), t, e, (r - r0) / SPEED_OF_SOUND, room.floor / max(r, 1.0), r, room.bright))
        return out

    w, d, h = room.size
    lx, ly, lz = 0.42 * w, 0.38 * d, EAR_HEIGHT   # non al centro: le pareti non arrivano insieme
    m = 0.25
    sx = min(w - m, max(m, lx + ox))
    sy = min(d - m, max(m, ly + oy))
    sz = min(h - m, max(m, lz + oz))
    r0 = math.dist((sx, sy, sz), (lx, ly, lz))
    for nx in range(-2, 3):
        for ny in range(-2, 3):
            for nz in range(-2, 3):
                order = abs(nx) + abs(ny) + abs(nz)
                if order == 0 or order > 2:
                    continue
                ix, iy, iz = _image(nx, w, sx), _image(ny, d, sy), _image(nz, h, sz)
                hx, hy, (hf, hc) = sum(_hits(nx)), sum(_hits(ny)), _hits(nz)
                coef = room.walls ** (hx + hy) * room.floor ** hf * room.ceiling ** hc
                t, e, r = _direction(ix - lx, iy - ly, iz - lz)
                out.append(((k, k), t, e, (r - r0) / SPEED_OF_SOUND, coef / max(r, 1.0), r,
                            room.bright))
    return out


def _tail(room: Room, rng: np.random.Generator) -> np.ndarray | None:
    """Coda di riverbero (2, campioni): rumore diverso per ogni orecchio che si
    spegne in t60, più in fretta sugli acuti. Energia 1 per orecchio."""
    if room.tail <= 0 or room.t60 <= 0:
        return None
    pre = 2.0 * min(room.size) / SPEED_OF_SOUND if room.size else 0.01
    n = int((pre + room.t60 * 1.1) * SR)
    t = (np.arange(n) - pre * SR) / SR
    fade = np.clip(t / 0.015, 0.0, 1.0)              # entra in 15 ms, dopo le prime riflessioni
    noise = np.fft.rfft(rng.standard_normal((2, n)), axis=1)
    f = np.fft.rfftfreq(n, 1.0 / SR)
    out = np.zeros((2, n))
    # tre bande, ognuna col suo tempo di decadimento
    for lo, hi, k in ((0.0, 500.0, 1.2), (500.0, 4000.0, 1.0), (4000.0, SR / 2 + 1, 0.5)):
        band = np.fft.irfft(noise * ((f >= lo) & (f < hi)), n, axis=1)
        out += band * np.exp(-6.9 * np.maximum(t, 0.0) / (room.t60 * k))
    out *= fade
    if room.bright < 19000:
        out = _onepole(out, room.bright)
    out /= np.sqrt((out ** 2).sum(axis=1, keepdims=True))
    return out


def _onepole(x: np.ndarray, fc: float) -> np.ndarray:
    """Passa-basso del primo ordine lungo l'ultimo asse (risposta esatta via FFT)."""
    n = x.shape[-1]
    nfft = 1 << (n + 1024).bit_length()
    a = math.exp(-2.0 * math.pi * fc / SR)
    z1 = np.exp(-1j * 2.0 * np.pi * np.arange(nfft // 2 + 1) / nfft)
    resp = (1.0 - a) / (1.0 - a * z1)
    return np.fft.irfft(np.fft.rfft(x, nfft, axis=-1) * resp, nfft, axis=-1)[..., : n + 1024]


def _air_fc(r: float) -> float:
    """Taglio degli acuti dovuto all'aria lungo un percorso di r metri."""
    return 20000.0 / (1.0 + 0.08 * max(0.0, r - 1.0) ** 1.3)


def _behind_window(h: np.ndarray) -> np.ndarray:
    """Dietro una finestra: passa-basso a 900 Hz di quarto ordine e −4,4 dB."""
    n = h.shape[-1]
    extra = 4096
    nfft = 1 << (n + extra).bit_length()
    w0 = 2.0 * math.pi * 900.0 / SR
    alpha = math.sin(w0) / (2.0 * 0.7071)
    cw = math.cos(w0)
    b0, b1, b2 = (1 - cw) / 2, 1 - cw, (1 - cw) / 2
    a0, a1, a2 = 1 + alpha, -2 * cw, 1 - alpha
    z1 = np.exp(-1j * 2.0 * np.pi * np.arange(nfft // 2 + 1) / nfft)
    resp = ((b0 + b1 * z1 + b2 * z1 * z1) / (a0 + a1 * z1 + a2 * z1 * z1)) ** 2 * 0.6
    return np.fft.irfft(np.fft.rfft(h, nfft, axis=-1) * resp, nfft, axis=-1)[..., : n + extra]


def design(scene: Scene, hrtf: Hrtf) -> np.ndarray:
    """I filtri della scena: (canale dell'originale, orecchio, campioni)."""
    s = scene.normalized()
    room = ROOMS[s.room]
    g = 1.0 / max(s.dist, 1.0)
    # voce: (pesi dei canali, direzione, elevazione, ritardo, guadagno, percorso,
    # taglio degli acuti, seme del decorrelatore)
    taps = [(w, th, s.elev, 0.0, g, s.dist, None, seed) for w, th, seed in _virtual_sources(s)]
    taps += [(*r, None) for r in _reflections(s, room)]
    # stessa scena, stesso file: il rumore della coda è sempre lo stesso
    tail = _tail(room, np.random.default_rng(20261127))

    pad = 1024   # coda dei passa-basso
    decor = int(DECORRELATE_MS / 1000.0 * SR)
    length = max(int(round(t[3] * SR)) for t in taps) + hrtf.taps + decor + pad
    if tail is not None:
        length = max(length, tail.shape[1])
    h = np.zeros((2, 2, length))
    for (wl, wr), th, el, dly, gain, path, cut, seed in taps:
        ir = hrtf.get(th, el).astype(np.float64) * gain
        if seed is not None:
            v = _velvet(seed)
            ir = np.stack([np.convolve(ir[0], v), np.convolve(ir[1], v)])
        fc = min(_air_fc(path), cut or 20000.0)
        ir = _onepole(ir, fc) if fc < 19000.0 else np.pad(ir, ((0, 0), (0, pad)))
        start = int(round(dly * SR))
        for ch, wgt in ((0, wl), (1, wr)):
            if wgt:
                h[ch, :, start:start + ir.shape[1]] += wgt * ir
    if tail is not None:
        k = room.tail / math.sqrt(2.0)   # la coda prende i due canali insieme
        h[:, :, : tail.shape[1]] += k * tail[np.newaxis, :, :]
    if s.behind:
        h = _behind_window(h)
    # via gli zeri in fondo
    nz = np.nonzero(np.abs(h).max(axis=(0, 1)) > 1e-7)[0]
    return h[:, :, : (nz[-1] + 1 if len(nz) else 1)].astype(np.float32)


# ---------------------------------------------------------------- convoluzione

class Convolver:
    """Convoluzione a blocchi (overlap-add) di uno stereo con i quattro filtri."""

    def __init__(self, h: np.ndarray):
        self.taps = h.shape[2]
        self.nfft = 1 << max(15, (2 * self.taps - 1).bit_length())
        self.block = self.nfft - self.taps + 1
        self.H = np.fft.rfft(h, self.nfft, axis=2).astype(np.complex64)
        self.tail = np.zeros((self.taps - 1, 2), np.float32)

    def process(self, x: np.ndarray) -> np.ndarray:
        """x: (n ≤ block, 2) → (n, 2); il resto va in self.tail."""
        n = len(x)
        X = np.fft.rfft(x.T, self.nfft, axis=1)
        H = self.H
        Y = np.stack((X[0] * H[0, 0] + X[1] * H[1, 0], X[0] * H[0, 1] + X[1] * H[1, 1]))
        y = np.fft.irfft(Y, self.nfft, axis=1)[:, : n + self.taps - 1].T
        y[: self.taps - 1] += self.tail
        self.tail = y[n:].copy()
        return y[:n]


def _soft_clip(y: np.ndarray) -> np.ndarray:
    """Oltre 0,9 arrotonda invece di tagliare."""
    a = np.abs(y)
    over = a > 0.9
    if over.any():
        y = y.copy()
        y[over] = np.sign(y[over]) * (0.9 + 0.1 * np.tanh((a[over] - 0.9) / 0.1))
    return y


# ---------------------------------------------------------------- file

class _Stop(Exception):
    pass


_APP = None


def _qt_app():
    """L'applicazione Qt che serve a decoder e player (quella di Cove, se c'è)."""
    global _APP
    from PySide6.QtCore import QCoreApplication
    _APP = QCoreApplication.instance() or QCoreApplication([sys.argv[0]])
    return _APP


def duration_ms(src: Path) -> int:
    """Durata del file (0 se non si sa), letta da QMediaPlayer."""
    from PySide6.QtCore import QEventLoop, QTimer, QUrl
    from PySide6.QtMultimedia import QMediaPlayer
    _qt_app()
    player = QMediaPlayer()
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def status(st) -> None:
        if st in (QMediaPlayer.LoadedMedia, QMediaPlayer.InvalidMedia):
            loop.quit()
    player.mediaStatusChanged.connect(status)
    player.setSource(QUrl.fromLocalFile(str(src)))
    if player.mediaStatus() not in (QMediaPlayer.LoadedMedia, QMediaPlayer.InvalidMedia):
        timer.start(10000)
        loop.exec()
        timer.stop()
    ms = max(0, player.duration())
    player.setSource(QUrl())
    return ms


def decode(src: Path, on_chunk) -> None:
    """Decodifica src a 48 kHz stereo float, un pezzo alla volta: on_chunk riceve
    array (n, 2) suoi e può sollevare _Stop per fermarsi prima della fine."""
    from PySide6.QtCore import QEventLoop, QUrl
    from PySide6.QtMultimedia import QAudioDecoder, QAudioFormat
    _qt_app()
    dec = QAudioDecoder()
    fmt = QAudioFormat()
    fmt.setSampleRate(SR)
    fmt.setChannelCount(2)
    fmt.setSampleFormat(QAudioFormat.Float)
    dec.setAudioFormat(fmt)
    loop = QEventLoop()
    problems: list[BaseException] = []

    def ready() -> None:
        try:
            while dec.bufferAvailable():
                b = dec.read()
                if not b.isValid():
                    break
                on_chunk(np.frombuffer(b.constData(), dtype=np.float32).reshape(-1, 2).copy())
        except _Stop:
            dec.stop()
            loop.quit()
        except BaseException as e:   # un errore nello slot non deve perdersi
            problems.append(e)
            dec.stop()
            loop.quit()

    def failed(*_) -> None:
        problems.append(RuntimeError(dec.errorString() or "il file non si decodifica"))
        loop.quit()

    dec.bufferReady.connect(ready)
    dec.finished.connect(loop.quit)
    dec.error.connect(failed)
    dec.setSource(QUrl.fromLocalFile(str(src)))
    dec.start()
    loop.exec()
    if not problems:
        ready()   # gli ultimi pezzi arrivati con finished
    if problems:
        raise problems[0]


class _Render:
    """Stato di render(): ingresso a blocchi, uscita con l'inizio tenuto da parte."""

    def __init__(self, conv: Convolver, out, limit: int, total: int, progress):
        self.conv, self.out = conv, out
        self.limit, self.total, self.progress = limit, total, progress
        self.pending: list[np.ndarray] = []
        self.pending_n = 0
        self.frames = 0
        self.held: list[np.ndarray] = []
        self.held_n = 0
        self.last_pct = -1.0

    def feed(self, a: np.ndarray) -> None:
        if self.limit and self.frames + len(a) >= self.limit:
            a = a[: self.limit - self.frames]
        self.pending.append(a)
        self.pending_n += len(a)
        self.frames += len(a)
        while self.pending_n >= self.conv.block:
            x = np.concatenate(self.pending)
            self.pending = [x[self.conv.block:]] if len(x) > self.conv.block else []
            self.pending_n = len(x) - self.conv.block
            self.emit(self.conv.process(x[: self.conv.block]))
        if self.progress and self.total:
            pct = min(99.9, 100.0 * self.frames / self.total)
            if pct - self.last_pct >= 0.5:
                self.last_pct = pct
                self.progress(pct)
        if self.limit and self.frames >= self.limit:
            raise _Stop

    def emit(self, y: np.ndarray) -> None:
        hold = self.conv.taps   # l'inizio aspetta la coda della fine
        if self.held_n < hold:
            k = min(hold - self.held_n, len(y))
            self.held.append(y[:k])
            self.held_n += k
            y = y[k:]
        if len(y):
            self.out.write(_soft_clip(y))

    def finish(self) -> None:
        if self.pending_n:
            self.emit(self.conv.process(np.concatenate(self.pending)))
            self.pending, self.pending_n = [], 0
        if not self.frames:
            raise RuntimeError("Il file non contiene audio")
        head = np.concatenate(self.held)
        tail = self.conv.tail
        for k in range(0, len(tail), len(head)):   # più giri solo se il file è più corto dei filtri
            seg = tail[k: k + len(head)]
            head[: len(seg)] += seg
        self.out.write(_soft_clip(head))


def render(src: Path, dst: Path, scene: Scene, progress=None, seconds: float = 0.0,
           hrtf: Hrtf | None = None) -> dict:
    """Scrive in dst (Ogg Opus) la versione 3D di src. seconds > 0: solo l'inizio,
    per provare. Ritorna qualche numero sul lavoro fatto."""
    import soundfile as sf

    t0 = time.perf_counter()
    h = design(scene, hrtf or Hrtf())
    conv = Convolver(h)
    limit = int(seconds * SR) if seconds > 0 else 0
    total = limit or duration_ms(src) * SR // 1000
    tmp = dst.with_name(dst.name + ".part")
    try:
        with sf.SoundFile(tmp, "w", SR, 2, format="OGG", subtype="OPUS",
                          compression_level=OPUS_LEVEL) as out:
            r = _Render(conv, out, limit, total, progress)
            decode(src, r.feed)
            r.finish()
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink()
    elapsed = time.perf_counter() - t0
    # offset_ms: il punto t del file 3D corrisponde a t + offset_ms dell'originale
    return {"seconds": r.frames / SR, "elapsed": elapsed, "filter_s": conv.taps / SR,
            "offset_ms": round(conv.taps * 1000 / SR),
            "speed": r.frames / SR / max(elapsed, 1e-6), "bytes": dst.stat().st_size}


# ---------------------------------------------------------------- riga di comando

def _lower_priority() -> None:
    """Preparare un file lungo occupa un processore per minuti: con priorità
    bassa non toglie tempo all'audio che sta suonando."""
    try:
        if sys.platform == "win32":
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000)   # BELOW_NORMAL
        else:
            os.nice(10)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Versione 3D di un suono per l'ascolto in cuffia.")
    p.add_argument("src", type=Path)
    p.add_argument("dst", type=Path)
    p.add_argument("--theta", type=float, default=0.0, help="gradi: 0 davanti, positivi a destra")
    p.add_argument("--dist", type=float, default=2.0, help="metri (0,5–5)")
    p.add_argument("--width", type=float, default=0.0, help="0 un punto, 1 tutto intorno")
    p.add_argument("--elev", type=float, default=0.0, help="gradi sopra le orecchie")
    p.add_argument("--room", choices=sorted(ROOMS), default="nessuno")
    p.add_argument("--behind", action="store_true", help="dietro una finestra")
    p.add_argument("--seconds", type=float, default=0.0, help="solo i primi N secondi")
    p.add_argument("--progress", action="store_true", help=f"righe {PROGRESS_TAG}percentuale")
    a = p.parse_args(argv)
    # Qt descrive ogni file che apre con FFmpeg: qui non serve. Il backend
    # FFmpeg è quello di Cove: legge Opus e WebM senza i codec del sistema.
    os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.ffmpeg*=false")
    os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")
    _lower_priority()

    scene = Scene(a.theta, a.dist, a.width, a.elev, a.room, a.behind)

    def progress(pct: float) -> None:
        print(f"{PROGRESS_TAG}{pct:.1f}", flush=True)

    try:
        st = render(a.src, a.dst, scene, progress if a.progress else None, a.seconds)
    except Exception as e:
        print(f"Errore: {e}", file=sys.stderr)
        return 1
    if a.progress:   # per Cove: com'è andata, in una riga
        print(f"{DONE_TAG}{json.dumps(st)}", flush=True)
    print(f"{a.dst.name}: {st['seconds'] / 60:.1f} min di audio in {st['elapsed']:.1f} s "
          f"({st['speed']:.0f}x), filtri {st['filter_s']:.2f} s, {st['bytes'] / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
