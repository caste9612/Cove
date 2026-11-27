"""Estrae dalle misure SADIE II le risposte all'impulso della testa (HRIR) che
spatial.py usa per far arrivare un suono, in cuffia, da un punto preciso.

SADIE II (University of York, licenza Apache 2.0) ha misurato la testa
artificiale Neumann KU100 da 8802 direzioni, a 48 kHz, con filtri già
equalizzati per l'ascolto in cuffia. Cove ne tiene una ogni 5° in orizzontale
e ogni 15° in verticale, da 45° sotto a 75° sopra le orecchie:
data/hrtf_sadie_ku100.npz, versionato insieme a data/LICENSE-SADIE.txt.
Questo script serve solo a rifarlo.

Serve Python con numpy e h5py (il file SOFA è un HDF5):
    py -m pip install numpy h5py
    py tools\\make_hrtf.py
"""
from __future__ import annotations

import hashlib
import io
import sys
import urllib.request
import zipfile
from pathlib import Path

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "hrtf_sadie_ku100.npz"
LICENSE_OUT = ROOT / "data" / "LICENSE-SADIE.txt"
CACHE = ROOT / "build" / "sadie"

# SADIE II versione 2-2 su Zenodo; l'hash è del file scaricato
RECORD = "https://zenodo.org/api/records/12092466/files"
ZIP_NAME = "D1_HRIR_SOFA.zip"
ZIP_SHA256 = "366321fa78f211bacc0ec6bea96701625b196a5db54ec16748b0eab0b9705f75"
SOFA_NAME = "D1_HRIR_SOFA/D1_48K_24bit_256tap_FIR_SOFA.sofa"
LICENSE_NAME = "LICENSE.txt"

AZ_STEP = 5                                       # gradi
ELEVATIONS = (-45, -30, -15, 0, 15, 30, 45, 60, 75)

NOTICE = """\
data/hrtf_sadie_ku100.npz is derived from the SADIE II database, subject D1
(Neumann KU100 dummy head), 48 kHz HRIRs:
  Copyright 2018, University of York. Licensed under the Apache License,
  Version 2.0 (below). https://doi.org/10.3390/app8112029
Changes made for Cove by tools/make_hrtf.py: kept one direction every 5 degrees
of azimuth at elevations -45 to 75 degrees in steps of 15, reordered azimuth
clockwise (positive to the right), scaled to unit diffuse-field energy and
stored as float16.

"""


def fetch(name: str) -> bytes:
    path = CACHE / name
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        url = f"{RECORD}/{name}/content"
        print(f"Scarico {url} ...")
        with urllib.request.urlopen(url) as r:
            path.write_bytes(r.read())
    return path.read_bytes()


def main() -> None:
    data = fetch(ZIP_NAME)
    digest = hashlib.sha256(data).hexdigest()
    if digest != ZIP_SHA256:
        (CACHE / ZIP_NAME).unlink()
        sys.exit(f"SHA-256 inatteso per {ZIP_NAME}: {digest}\n(atteso {ZIP_SHA256})")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        sofa = z.read(SOFA_NAME)

    with h5py.File(io.BytesIO(sofa), "r") as f:
        sr = int(f["Data.SamplingRate"][0])
        pos = f["SourcePosition"][:]      # azimut (antiorario), elevazione, distanza
        ir = f["Data.IR"][:]              # direzioni × orecchie (0 = sinistro) × campioni
        lic = f.attrs["License"]
    if sr != 48000:
        sys.exit(f"Frequenza inattesa: {sr}")
    print(lic.decode() if isinstance(lic, bytes) else lic)

    # Energia media su tutta la sfera (le elevazioni pesate col coseno: la
    # griglia ha lo stesso numero di punti a ogni latitudine). Divisa per
    # questa, un suono che arriva da ogni direzione esce col suo volume.
    energy = (ir ** 2).sum(axis=2).mean(axis=1)
    weight = np.cos(np.radians(pos[:, 1]))
    scale = 1.0 / np.sqrt((energy * weight).sum() / weight.sum())

    n_az = 360 // AZ_STEP
    out = np.zeros((len(ELEVATIONS), n_az, 2, ir.shape[2]), dtype=np.float32)
    for e, elev in enumerate(ELEVATIONS):
        for a in range(n_az):
            # Cove misura gli angoli in senso orario (positivi a destra)
            sadie_az = (-a * AZ_STEP) % 360
            d = np.abs((pos[:, 0] - sadie_az + 180) % 360 - 180) + np.abs(pos[:, 1] - elev)
            i = int(np.argmin(d))
            if d[i] > 0.05:
                sys.exit(f"Nessuna misura per azimut {sadie_az}, elevazione {elev}")
            out[e, a] = ir[i] * scale

    OUT.parent.mkdir(exist_ok=True)
    np.savez_compressed(
        OUT, hrir=out.astype(np.float16), elevations=np.array(ELEVATIONS, dtype=np.int16),
        az_step=np.int16(AZ_STEP), samplerate=np.int32(sr))
    LICENSE_OUT.write_text(NOTICE + fetch(LICENSE_NAME).decode("utf-8"), encoding="utf-8", newline="\n")
    print(f"-> {OUT.relative_to(ROOT)} ({OUT.stat().st_size / 1024:.0f} KB), "
          f"{len(ELEVATIONS)} elevazioni x {n_az} azimut, scala {scale:.3f}")


if __name__ == "__main__":
    main()
