<p align="center"><img src="icon.png" width="120" alt="" /></p>

<h1 align="center">Cove</h1>

<p align="center"><strong>A system-tray player for background audio, for Windows and Linux.</strong></p>

<p align="center">
  <a href="https://github.com/caste9612/Cove/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/caste9612/Cove?style=flat-square&color=ff8a3d" /></a>
  <img alt="Platform: Windows 10/11 and Linux" src="https://img.shields.io/badge/platform-Windows%2010%2F11%20%7C%20Linux-4c8dff?style=flat-square" />
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-7c5cff?style=flat-square" /></a>
</p>

To have white noise or rain while working, I had to keep the video open in a browser tab, with ads and
interruptions. Cove downloads the audio of a YouTube link once, at its original quality, and plays it from a
small panel in the system tray, also with the media keys. Several sounds can play together, each with its own
volume: rain over a drone, white noise under music. With headphones, each sound of the mix can also be placed
around you in 3D: rain behind, the drone in front, a fire on the left.

<p align="center">
  <img src="docs/screenshots/panel.webp" width="380" align="top" alt="Cove's panel: the library with the four built-in sounds and, at the bottom, a mix of rain, drone and white noise playing in 3D, each with its progress and volume" />
  <img src="docs/screenshots/scene.webp" width="380" align="top" alt="The 3D scene: a map seen from above with the listener at the center, the rain behind, the drone in front and the white noise moving on the left, with the saved scenes above and the controls for width, height, movement and room below" />
</p>

## Download

The interface is in Italian. Both packages include everything Cove needs, Python and its libraries too,
which is why they are larger than a small app usually is.

### Windows

Download `Cove-Setup-X.Y.Z.exe` from the [latest release](https://github.com/caste9612/Cove/releases/latest)
and run it. It installs in `%LOCALAPPDATA%\Programs\Cove` without administrator rights and can start Cove at
login.

- **Windows 10 or 11**, 64-bit.
- If you installed Cove 0.1.0 for all users, in `C:\Program Files\Cove`, uninstall it first: Cove can't
  save its settings or downloads there.

### Linux

Version 0.4.0 has no AppImage yet: for now, on Linux Cove is at version
[0.3.1](https://github.com/caste9612/Cove/releases/tag/v0.3.1), without the 3D and the saved scenes. Download
`Cove-0.3.1-x86_64.AppImage` from there, make it executable and run it:

```sh
chmod +x Cove-*-x86_64.AppImage
./Cove-*-x86_64.AppImage
```

- **x86_64 with glibc 2.34 or newer**: Ubuntu 22.04, Debian 12, Fedora 35 or later, Arch and derivatives.
- **A system tray** (StatusNotifierItem): KDE Plasma, Cinnamon, XFCE and most bars (Waybar, Noctalia…)
  have one; GNOME needs the *AppIndicator and KStatusNotifierItem Support* extension.
- Settings, log and downloads live in `~/.local/share/Cove`.
- *Avvia all'accesso* in the tray menu adds Cove to `~/.config/autostart`, which GNOME, KDE, XFCE and uwsm
  follow. With Hyprland or Sway without uwsm, add the AppImage to `exec-once` / `exec` instead.
- On Wayland the panel runs through XWayland, the only way for an app to place its own window in a corner.
  It opens on the side of the bar (top or bottom, read from Hyprland or from the screen's free area); to
  force a corner, set `"panel_corner"` in `config.json` to `top-right`, `bottom-right`, `top-left` or
  `bottom-left`. `COVE_QT_PLATFORM=wayland` makes Cove use Wayland directly.

## What it does

- **Tray panel**: a click on the tray icon opens a panel in the bottom-right corner; there is nothing else to
  open.
- **Original quality**: the audio is kept in its original format (Opus, about 160 kbps), without being
  converted again. A link copied to the clipboard is offered when the panel opens.
- **Mixer**: every sound in the library has its own play button and volume, and several can play at
  once. At the bottom of the panel, each sound in the mix gets a strip with its progress (click or drag
  to move through it), its volume and ✕ to take it out of the mix, plus play/pause for the whole mix,
  general volume, mute and repeat. The mix comes back, paused, the next time Cove starts.
- **3D in headphones**: *Scena 3D* shows the sounds of the mix as dots around your head. Drag one to put
  it in front, to the side, behind, nearer or farther, and you hear it move straight away. Each sound can
  also be wider or narrower, higher or lower, stay still, circle slowly around you or swing back and forth,
  and the whole mix can sit in a room (small room, wooden cabin, hall, outdoors). *Senza 3D* switches back
  to the plain mix to compare. Cove computes the 3D itself, from measurements of a dummy head, so it works
  with any headphones: if they have their own virtual surround (such as 360 Spatial Sound), turn it off.
- **Saved scenes**: a combination of sounds, volumes, positions and room can be saved with a name and
  brought back with a click, from the 3D panel or from the tray menu.
- **Media keys**: the play and pause keys of keyboards and headphones pause and resume the mix from
  anywhere, and still reach other players when Cove isn't the one playing. Cove also shows up in the
  Windows media controls, or in the media widgets of Linux desktops (MPRIS), with what is playing.
- **Library**: every downloaded file stays available in the panel. On Windows everything lives in the
  installation folder, nothing in `Music` or `AppData`; on Linux in `~/.local/share/Cove`.
- **Keeps working**: yt-dlp, the downloader, updates itself from PyPI, so a change on YouTube's side
  doesn't need a new Cove release.
- **Built-in sounds**: two kinds of white noise, a drone and rain, generated with FFmpeg.

## Build from source

### Windows

You need Windows 10 or 11, the official Python 3.11 or newer (not Anaconda, see below),
[Inno Setup 6](https://jrsoftware.org/isdl.php) for the installer and FFmpeg to regenerate the built-in
sounds. The embedded runtime that Cove ships with is Python 3.14.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
python app.py                        # run from source

python tools\prepare_runtime.py      # embedded runtime in runtime\ (before the first build)
python tools\build.py --installer    # installer in dist\Cove-Setup-X.Y.Z.exe
python tools\make_presets.py         # regenerate the built-in sounds
python tools\make_icon.py            # regenerate the icon
```

### Linux

You need Python 3.11 or newer, `readelf` (binutils) and an x86_64 machine. The AppImage carries its own
Python 3.14 from [python-build-standalone](https://github.com/astral-sh/python-build-standalone), so the
build machine's distribution doesn't matter.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py                      # run from source

python3 tools/prepare_runtime.py             # runtime in runtime/ (before the first build)
python3 tools/build.py --appimage            # dist/Cove-X.Y.Z-x86_64.AppImage
```

### Release

To publish a release, set the version in `VERSION`, build the installer on Windows and the AppImage on
Linux, and attach both to a GitHub release with the same tag:

```sh
gh release create vX.Y.Z dist/Cove-Setup-X.Y.Z.exe --title "Cove X.Y.Z"   # Windows
gh release upload vX.Y.Z dist/Cove-X.Y.Z-x86_64.AppImage                  # Linux
```

How it is put together:

- `Cove.exe` is a small launcher (PyInstaller, without Qt) that starts `runtime\pythonw.exe app.py`. This
  avoids DLL clashes on PCs with Anaconda in the PATH, whose old `msvcp140`/`concrt140` collide with PySide6.
- `runtime/` is the official embedded Python with PySide6, yt-dlp, numpy and the WinRT media packages,
  without the Qt modules and the development files Cove doesn't use (about 140 MB instead of 700). It isn't versioned:
  `tools/prepare_runtime.py` builds it with pinned versions and checks the hash of the Python zip.
- On Linux the AppImage's `AppRun` starts `runtime/bin/python3 app.py`. `runtime/` there is
  python-build-standalone with PySide6, yt-dlp, numpy and dbus-fast, keeping only the Qt modules, plugins and
  libraries Cove loads; `prepare_runtime.py` checks that it still decodes Opus after pruning. Settings,
  downloads and yt-dlp updates go to `~/.local/share/Cove`, since the AppImage is read-only.
- `app.py` plays Opus and WebM through QtMultimedia's FFmpeg backend, so it doesn't depend on the codecs
  installed in the system. Each sound of the mix is a separate player; the system's audio server mixes
  them.
- In 3D a sound doesn't go to its own audio output: its player hands the decoded audio to `spatial.py`,
  which filters it with the head measurements (HRTF) of its direction, by partitioned convolution in numpy,
  and adds the room's echoes; Cove plays the result through a single `QAudioSink`. When a sound moves, the
  old and new filters crossfade; when it enters or leaves 3D, the two paths crossfade, so it never stops.
- Each download runs yt-dlp in a separate process. Once a day Cove checks PyPI and installs a newer
  yt-dlp, with `yt-dlp-ejs`, in `ytdlp\` next to the app; the next download uses it. If
  [Deno](https://deno.com) is installed, yt-dlp uses it for YouTube's JavaScript challenges.
- The media keys go through the System Media Transport Controls of Windows (WinRT, `winrt-*` packages):
  Windows sends them to the app that is playing. On Linux `mpris.py` publishes Cove on D-Bus as an MPRIS
  player (dbus-fast), which media keys, `playerctl` and desktop widgets use.

```
Cove/
├── app.py            # the app (PySide6)
├── mpris.py          # media keys on Linux (MPRIS)
├── spatial.py        # 3D in headphones (HRTF, rooms)
├── launcher.py       # the wrapper compiled into Cove.exe
├── audio/            # the built-in sounds
├── data/             # head measurements for the 3D (SADIE II, KU100)
├── runtime/          # Python 3.14 + PySide6 + yt-dlp + numpy + winrt/dbus-fast (not versioned)
├── tools/            # build, runtime, presets, icon and HRTF scripts
├── cove.iss          # Inno Setup script
└── VERSION
```

## License

[MIT](LICENSE)

The head measurements in `data/hrtf_sadie_ku100.npz` come from the
[SADIE II database](https://doi.org/10.3390/app8112029) (subject D1, Neumann KU100 dummy head),
© 2018 University of York, under the Apache License 2.0: see [data/LICENSE-SADIE.txt](data/LICENSE-SADIE.txt)
for the license and the changes made for Cove.
