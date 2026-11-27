"""Il 3D in cuffia dei suoni di Cove.

Un suono messo in un punto intorno a chi ascolta passa per filtri che imitano
come lo riceverebbero le due orecchie:
- ogni canale dell'originale diventa una o più sorgenti virtuali, filtrate
  con le misure della testa KU100 di SADIE II (data/hrtf_sadie_ku100.npz)
  per la loro direzione; più il suono è largo, più sorgenti, ognuna con un
  suo decorrelatore;
- la distanza abbassa il volume e un poco le frequenze alte (l'aria);
- l'ambiente aggiunge le riflessioni di pareti, pavimento e soffitto
  (sorgenti immagine fino al secondo ordine, ognuna dalla sua direzione) e
  una coda di riverbero che si spegne prima sugli acuti;
- dietro una finestra passano soprattutto le frequenze basse.

Il calcolo è in diretta (LiveMix): Cove gli passa l'audio che i suoi player
stanno suonando e ne riceve, a blocchi da 43 ms, lo stereo da mandare in
cuffia. I filtri di un suono si rifanno in pochi millisecondi, quindi lo si
può spostare mentre suona; la coda dell'ambiente è una sola per tutti.
Questo modulo non usa Qt.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

APP_DIR = Path(__file__).resolve().parent
HRTF_PATH = APP_DIR / "data" / "hrtf_sadie_ku100.npz"

SR = 48000
SPEED_OF_SOUND = 343.0    # m/s
EAR_HEIGHT = 1.2          # m, seduti
MIN_DIST, MAX_DIST = 0.5, 5.0
TAIL_SEED = 20261127      # stessa stanza, stessa coda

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


def design(scene: Scene, hrtf: Hrtf, with_tail: bool = True) -> np.ndarray:
    """I filtri della scena: (canale dell'originale, orecchio, campioni). In
    diretta la coda dell'ambiente è a parte (room_tail), una per tutti."""
    s = scene.normalized()
    room = ROOMS[s.room]
    g = 1.0 / max(s.dist, 1.0)
    # voce: (pesi dei canali, direzione, elevazione, ritardo, guadagno, percorso,
    # taglio degli acuti, seme del decorrelatore)
    taps = [(w, th, s.elev, 0.0, g, s.dist, None, seed) for w, th, seed in _virtual_sources(s)]
    taps += [(*r, None) for r in _reflections(s, room)]
    tail = _tail(room, np.random.default_rng(TAIL_SEED)) if with_tail else None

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


def room_tail(room_id: str) -> np.ndarray | None:
    """La coda di un ambiente (2, campioni), energia 1 per orecchio. Farla
    richiede fino a 0,2 s: Cove la prepara a parte, una volta per ambiente."""
    return _tail(ROOMS.get(room_id, ROOMS["nessuno"]), np.random.default_rng(TAIL_SEED))


def tail_send(scene: Scene) -> float:
    """Quanto di ogni canale di un suono entra nella coda dell'ambiente."""
    s = scene.normalized()
    return ROOMS[s.room].tail / math.sqrt(2.0) * (0.6 if s.behind else 1.0)


def _soft_clip(y: np.ndarray) -> np.ndarray:
    """Oltre 0,9 arrotonda invece di tagliare."""
    a = np.abs(y)
    over = a > 0.9
    if over.any():
        y = y.copy()
        y[over] = np.sign(y[over]) * (0.9 + 0.1 * np.tanh((a[over] - 0.9) / 0.1))
    return y


# ---------------------------------------------------------------- in diretta

class LiveConvolver:
    """Convoluzione in diretta a blocchi uguali (overlap-save partizionato):
    il ritardo è di un blocco, per quanto lungo sia il filtro. Un filtro nuovo
    entra con una dissolvenza lunga un blocco, così spostare un suono non fa
    clic."""

    def __init__(self, inputs: int, outputs: int, block: int):
        self.inputs, self.outputs, self.block = inputs, outputs, block
        self._prev = np.zeros((inputs, block), np.float32)
        # spettri degli ultimi blocchi d'ingresso, dal più recente
        self._fdl = np.zeros((1, inputs, block + 1), np.complex64)
        self._H: np.ndarray | None = None
        self._H_old: np.ndarray | None = None
        self._fading = False
        self._ramp = (np.arange(block, dtype=np.float32) / block)[np.newaxis, :]

    def set_filter(self, h: np.ndarray | None) -> None:
        """h: (ingressi, uscite, campioni); None è il silenzio."""
        H = None
        if h is not None:
            b = self.block
            parts = max(1, -(-h.shape[2] // b))
            hp = np.zeros((self.inputs, self.outputs, parts * b), np.float32)
            hp[:, :, : h.shape[2]] = h
            hp = hp.reshape(self.inputs, self.outputs, parts, b).transpose(2, 0, 1, 3)
            H = np.fft.rfft(hp, 2 * b, axis=3).astype(np.complex64)
            if parts > len(self._fdl):
                more = np.zeros((parts - len(self._fdl), self.inputs, b + 1), np.complex64)
                self._fdl = np.concatenate((self._fdl, more))
        if not self._fading:   # sfuma da quello che si sentiva davvero
            self._H_old, self._fading = self._H, True
        self._H = H

    def _out(self, H: np.ndarray | None) -> np.ndarray | None:
        if H is None:
            return None
        Y = np.einsum("pif,piof->of", self._fdl[: H.shape[0]], H)
        return np.fft.irfft(Y, 2 * self.block, axis=1)[:, self.block:]

    def process(self, x: np.ndarray) -> np.ndarray:
        """x: (blocco, ingressi) → (blocco, uscite)."""
        xt = np.ascontiguousarray(x.T, dtype=np.float32)
        X = np.fft.rfft(np.concatenate((self._prev, xt), axis=1), axis=1)
        self._prev = xt
        self._fdl = np.roll(self._fdl, 1, axis=0)
        self._fdl[0] = X
        y = self._out(self._H)
        if self._fading:
            old = self._out(self._H_old)
            self._fading, self._H_old = False, None
            if old is not None and y is not None:
                y = old + (y - old) * self._ramp
            elif old is not None:
                y = old * (1.0 - self._ramp)
            elif y is not None:
                y = y * self._ramp
        if y is None:
            return np.zeros((self.block, self.outputs), np.float32)
        return y.T.astype(np.float32, copy=False)


class _Source:
    """Un suono in 3D: l'audio in attesa, il suo filtro, il suo volume."""

    def __init__(self, block: int):
        self.conv = LiveConvolver(2, 2, block)
        self.parts: list[np.ndarray] = []
        self.n = 0
        self.ready = False    # abbastanza audio in attesa per partire senza buchi
        self.gain = 0.0
        self.target = 0.0
        self.send = 0.0
        self.scene: Scene | None = None


class LiveMix:
    """I suoni in 3D sommati in diretta, un blocco alla volta. L'audio di ogni
    suono entra con push() mentre il suo player suona; next_block() restituisce
    lo stereo da mandare in cuffia."""

    MAX_WAIT = SR // 2   # audio in attesa oltre mezzo secondo: si butta il più vecchio

    def __init__(self, block: int = 2048, hrtf: Hrtf | None = None):
        self.block = block
        self.hrtf = hrtf or Hrtf()
        self.room = "nessuno"
        self.sources: dict[str, _Source] = {}
        self.tail = LiveConvolver(1, 2, block)

    def add(self, key: str, scene: Scene) -> None:
        if key not in self.sources:
            self.sources[key] = _Source(self.block)
        self.set_scene(key, scene)

    def remove(self, key: str) -> None:
        self.sources.pop(key, None)

    def set_scene(self, key: str, scene: Scene) -> None:
        """Rifà i filtri del suono (pochi millisecondi); si sentono dal blocco dopo."""
        src = self.sources.get(key)
        if src is None:
            return
        s = Scene(**{**asdict(scene.normalized()), "room": self.room})
        src.scene = s
        src.conv.set_filter(design(s, self.hrtf, with_tail=False))
        src.send = tail_send(s)

    def set_room(self, room: str, tail: np.ndarray | None) -> None:
        """Cambia ambiente per tutti; tail è room_tail(room), fatta prima."""
        self.room = room if room in ROOMS else "nessuno"
        self.tail.set_filter(None if tail is None else tail[np.newaxis].astype(np.float32))
        for key, src in self.sources.items():
            if src.scene is not None:
                self.set_scene(key, src.scene)

    def set_gain(self, key: str, gain: float) -> None:
        src = self.sources.get(key)
        if src is not None:
            src.target = float(gain)

    def push(self, key: str, audio: np.ndarray) -> None:
        """audio: (campioni, 2) float32 a 48 kHz."""
        src = self.sources.get(key)
        if src is None:
            return
        src.parts.append(audio)
        src.n += len(audio)
        if src.n > self.MAX_WAIT:   # il calcolo era rimasto indietro: si riparte vicini
            x = np.concatenate(src.parts)[-2 * self.block:]
            src.parts, src.n = [x], len(x)

    def _pull(self, src: _Source) -> np.ndarray | None:
        b = self.block
        if not src.ready:
            if src.n < 2 * b:
                return None
            src.ready = True
        if src.n < b:   # rimasto senza: aspetta di nuovo un po' di margine
            src.ready = False
            return None
        x = src.parts[0] if len(src.parts) == 1 else np.concatenate(src.parts)
        src.parts = [x[b:]] if len(x) > b else []
        src.n = len(x) - b
        return x[:b]

    def next_block(self) -> np.ndarray:
        """Il prossimo blocco (blocco, 2) float32."""
        b = self.block
        out = np.zeros((b, 2), np.float32)
        send = np.zeros((b, 1), np.float32)
        for src in self.sources.values():
            x = self._pull(src)
            if x is None:
                x = np.zeros((b, 2), np.float32)
            if src.gain != src.target:   # volume nuovo senza scalini
                x = x * np.linspace(src.gain, src.target, b, endpoint=False,
                                    dtype=np.float32)[:, np.newaxis]
                src.gain = src.target
            elif src.gain != 1.0:
                x = x * np.float32(src.gain)
            out += src.conv.process(x)
            if src.send:
                send[:, 0] += (x[:, 0] + x[:, 1]) * np.float32(src.send)
        out += self.tail.process(send)
        return _soft_clip(out)
