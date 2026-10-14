"""Genera i preset audio versionati nel repo.

Sono tutti procedurali (white/pink/brown noise + filtri) → zero copyright,
file piccoli (~5 MB ognuno per 10 minuti in Opus a 96 kbps) e loop senza
stacchi: ogni preset è generato con XFADE secondi in più e la coda viene
dissolta sulla testa, così la fine del file prosegue nell'inizio e il player
può ripeterlo senza salti di volume né click.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "audio"
OUT.mkdir(exist_ok=True)


def find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    # winget install location for yt-dlp.FFmpeg
    candidates = list(
        Path(os.environ.get("LOCALAPPDATA", "")).glob(
            "Microsoft/WinGet/Packages/yt-dlp.FFmpeg_*/ffmpeg-*/bin/ffmpeg.exe"
        )
    )
    if candidates:
        return str(candidates[0])
    raise RuntimeError("ffmpeg non trovato. Installa con `winget install yt-dlp.FFmpeg`.")


FFMPEG = find_ffmpeg()


def run(args: list[str]) -> None:
    print(">", " ".join(args))
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


DURATION = 600  # 10 minuti
XFADE = 5       # secondi di dissolvenza coda → testa
BITRATE = "96k"   # opus 96 kbps è già trasparente per il noise

# (nome_file, sorgente + filtri). {d} = durata generata, {seed} = seme del
# PRNG: con lo stesso seme anoisesrc produce sempre gli stessi campioni.
PRESETS = [
    # Phon (white noise) — suono asciugacapelli classico
    ("phon.opus",
     "anoisesrc=color=white:duration={d}:amplitude=0.4:seed={seed},"
     "highpass=f=200,lowpass=f=8000"),

    # Phon dolce (pink noise) — più rilassante
    ("phon2.opus",
     "anoisesrc=color=pink:duration={d}:amplitude=0.5:seed={seed}"),

    # Drone (brown noise) — basso e ronzio caldo, tipo refrigeratore
    ("drone.opus",
     "anoisesrc=color=brown:duration={d}:amplitude=0.7:seed={seed}"),

    # Pioggia simulata: white noise filtrato per imitare le gocce
    ("pioggia.opus",
     "anoisesrc=color=white:duration={d}:amplitude=0.5:seed={seed},"
     "highpass=f=1500,lowpass=f=12000,"
     "tremolo=f=8:d=0.3"),
]


def loop_graph(source: str, seed: int) -> str:
    """Filtergraph che produce DURATION secondi ripetibili senza stacchi.

    La sorgente è istanziata due volte con lo stesso seme, quindi i due rami
    sono identici: 'tail' sono i secondi [DURATION, DURATION + XFADE), 'body'
    i primi DURATION. acrossfade sovrappone tail all'inizio di body (curve a
    potenza costante, il rumore dei due rami non è correlato): il file inizia
    con la naturale continuazione del suo ultimo campione.
    """
    src = source.format(d=DURATION + XFADE, seed=seed)
    return (
        f"{src},atrim=start={DURATION},asetpts=PTS-STARTPTS[tail];"
        f"{src},atrim=end={DURATION},asetpts=PTS-STARTPTS[body];"
        f"[tail][body]acrossfade=d={XFADE}:c1=qsin:c2=qsin[out]"
    )


def main() -> None:
    for seed, (name, source) in enumerate(PRESETS, start=1):
        out = OUT / name
        run([
            FFMPEG, "-y", "-filter_complex", loop_graph(source, seed),
            "-map", "[out]",
            "-ac", "2", "-ar", "48000",
            "-c:a", "libopus", "-b:a", BITRATE,
            "-application", "audio",
            str(out),
        ])
        kb = out.stat().st_size / 1024
        print(f"  -> {out.name} ({kb:.0f} KB)")


if __name__ == "__main__":
    sys.exit(main())
