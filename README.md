<p align="center"><img src="icon.png" width="120" alt="" /></p>

<h1 align="center">Cove</h1>

<p align="center"><strong>A system-tray player for background audio, for Windows.</strong></p>

<p align="center">
  <a href="https://github.com/caste9612/Cove/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/caste9612/Cove?style=flat-square&color=ff8a3d" /></a>
  <img alt="Platform: Windows 10/11" src="https://img.shields.io/badge/platform-Windows%2010%2F11-4c8dff?style=flat-square" />
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-7c5cff?style=flat-square" /></a>
</p>

To have white noise or rain while working, I had to keep the video open in a browser tab, with ads and
interruptions. Cove downloads the audio of a YouTube link once, at its original quality, and plays it from a
small panel in the system tray, also with the media keys.

<p align="center"><img src="docs/screenshots/panel.webp" width="420" alt="Cove's panel with four sounds in the library and the mini player playing one of them" /></p>

## Download

Download `Cove-Setup-X.Y.Z.exe` from the [latest release](https://github.com/caste9612/Cove/releases/latest)
and run it. It installs in `%LOCALAPPDATA%\Programs\Cove` without administrator rights and can start Cove at
login.

- **Windows 10 or 11**, 64-bit.
- The installer includes everything Cove needs, Python and its libraries too, which is why it is larger than
  a small app usually is.
- The interface is in Italian.
- If you installed Cove 0.1.0 for all users, in `C:\Program Files\Cove`, uninstall it first: Cove can't
  save its settings or downloads there.

## What it does

- **Tray panel**: a click on the tray icon opens a panel in the bottom-right corner; there is nothing else to
  open.
- **Original quality**: the audio is kept in its original format (Opus, about 160 kbps), without being
  converted again. A link copied to the clipboard is offered when the panel opens.
- **Mini player**: play, pause, seek and volume inside the panel.
- **Media keys**: the play and pause keys of keyboards and headphones control Cove from anywhere, and
  still reach other players when Cove isn't the one playing. Cove also shows up in the Windows media
  controls with the title of the track.
- **Library**: every downloaded file stays available in the panel. Everything lives in the installation
  folder, nothing in `Music` or `AppData`.
- **Keeps working**: yt-dlp, the downloader, updates itself from PyPI, so a change on YouTube's side
  doesn't need a new Cove release.
- **Built-in sounds**: two kinds of white noise, a drone and rain, generated with FFmpeg.

## Build from source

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

To publish a release, set the version in `VERSION`, build the installer and attach it to a GitHub release
with the same tag:

```powershell
python tools\build.py --installer
gh release create vX.Y.Z dist\Cove-Setup-X.Y.Z.exe --title "Cove X.Y.Z"
```

How it is put together:

- `Cove.exe` is a small launcher (PyInstaller, without Qt) that starts `runtime\pythonw.exe app.py`. This
  avoids DLL clashes on PCs with Anaconda in the PATH, whose old `msvcp140`/`concrt140` collide with PySide6.
- `runtime/` is the official embedded Python with PySide6, yt-dlp and the WinRT media packages, without the
  Qt modules and the development files Cove doesn't use (about 105 MB instead of 700). It isn't versioned:
  `tools/prepare_runtime.py` builds it with pinned versions and checks the hash of the Python zip.
- `app.py` plays Opus and WebM through QtMultimedia's FFmpeg backend, so it doesn't depend on the codecs
  installed in Windows.
- Each download runs yt-dlp in a separate process. Once a day Cove checks PyPI and installs a newer
  yt-dlp, with `yt-dlp-ejs`, in `ytdlp\` next to the app; the next download uses it. If
  [Deno](https://deno.com) is installed, yt-dlp uses it for YouTube's JavaScript challenges.
- The media keys go through the System Media Transport Controls of Windows (WinRT, `winrt-*` packages):
  Windows sends them to the app that is playing.

```
Cove/
├── app.py            # the app (PySide6)
├── launcher.py       # the wrapper compiled into Cove.exe
├── audio/            # the built-in sounds
├── runtime/          # embedded Python 3.14 + PySide6 + yt-dlp + winrt (not versioned)
├── tools/            # build, runtime, presets and icon scripts
├── cove.iss          # Inno Setup script
└── VERSION
```

## License

[MIT](LICENSE)
