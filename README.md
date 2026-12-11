# zPlayer

[![GTK4 & Libadwaita](https://img.shields.io/badge/GTK4-Libadwaita-4A86CF)](https://gtk.org/)
[![libmpv Embedded](https://img.shields.io/badge/Player-libmpv%20OpenGL-7C3AED)](https://mpv.io/)
[![AMD FSR 1.0](https://img.shields.io/badge/Upscaling-AMD%20FSR%201.0-ED1C24)](#amd-fsr-10-upscaling)
[![100% Offline](https://img.shields.io/badge/Network-100%25%20Offline-2EA043)](#why-zplayer)
[![Portable AppImage](https://img.shields.io/badge/Format-Portable%20%2F%20AppImage-E95420)](#quick-start)
[![License GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue)](LICENSE)

A **self-contained, 100% offline, portable** GTK4 / Libadwaita video library browser and embedded `libmpv` player for Linux with built-in offline **AMD FSR 1.0** spatial upscaling. Browse local folders or external drives in a fast, YouTube/Plex-style grid with animated hover previews and play everything inside the same window—without ever touching your home directory or the internet.

![zPlayer Library Grid](docs/images/library-grid.png)

## Why zPlayer

- **Self-Contained & Truly Portable:** Lives entirely in the directory (or single `zPlayer-x86_64.AppImage`) where you drop it—**zero writes** to `~/.config`, `~/.cache`, `~/.local`, `dconf`, or `/tmp`, and no `__pycache__` clutter (`python3 -B`). Move it onto an external drive or encrypted volume and run it anywhere. When the app and library live in the same folder or on the same removable mount, `config.json` automatically stores a relative library path.
- **100% Offline — No Internet Required:** Zero metadata scrapers, zero cloud accounts, zero telemetry, zero network requests. Your filenames, thumbnails, and folder structure stay completely private on your disk.
- **Local Database & Previews per Library:** Creates a hidden `.zplayer/` folder directly inside each configured media library (`library.db` SQLite index, `16:9` thumbnails, and `6`-scene animated YouTube-style hover previews), so each library carries its own instant index wherever the drive goes.
- **Perfect for your *"documentaries"*:** Whether you are organizing home videos, anime archives, offline film collections, or your very private *"documentaries"* on an encrypted drive, zPlayer indexes them locally in seconds and plays anything via embedded `libmpv` without leaving a single trace on the host system.

![zPlayer Embedded Player](docs/images/embedded-player.png)
*Embedded `libmpv` OpenGL/GLES playback (`Gtk.GLArea`) with auto-hiding GTK4 controls, GSK-rendered seek bar, live illuminated **`FSR`** upscaling selector, audio/subtitle track selectors, and playlist badge.*

## Features

| Area | Capabilities |
| :--- | :--- |
| **Virtualized Grid** | `Gtk.GridView` displaying `280x158` (`16:9`) cards with resolution badges (`4K`, `1440p`, `1080p`, `720p`), duration overlays, file size, and video codec metadata. |
| **Animated Hover Previews** | Hovering any card cycles through `6` extracted scene frames (`12%`–`82%` of duration) every `480 ms` with a subtle progress bar along the bottom edge. |
| **Fast Incremental Indexer** | Scans recursive video files (`.mkv`, `.mp4`, `.m4v`, `.avi`, `.mov`, `.webm`, `.wmv`, `.flv`, `.mpg`, `.mpeg`, `.ts`, `.m2ts`), running `ffprobe` and `ffmpeg` only on new or modified files and pruning deleted ones. |
| **Instant Filter & Sort** | Real-time filename/path search (`Ctrl+F`), automatic top-level subfolder dropdown, and natural sorting by **Title (A–Z)**, **Recently Added**, **Duration**, or **File Size**. |
| **Playback Modes** | Click any card for single playback, **Play All** for an ordered queue of the currently filtered view (`1 / N` badge), or **Play Random** for an infinite shuffle deck with a `100`-entry back history. |
| **Embedded `libmpv` Player** | Hardware-accelerated OpenGL/GLES rendering in `Gtk.GLArea` with auto-hiding top/bottom overlays (`2.5 s`), window dragging directly from the video surface, GSK-rendered `PlayerSeekBar` (zero `python3-gi-cairo` dependency), live **AMD FSR 1.0** upscaling selector (`Off` / `Balanced` / `Sharp` / `Soft`), audio & subtitle track popovers, volume up to `130%`, and idle inhibition. |
| **Essential Preferences** | Configure library folder, hover previews, scan-on-startup, GTK color scheme (`System` / `Dark` / `Light`), index rebuild, and `libmpv` options (`hwdec`, initial volume, `alang`, `slang`, `sub-auto`, **AMD FSR 1.0** preset, `fullscreen`, and custom `mpv` flags). |

## AMD FSR 1.0 Upscaling

zPlayer bundles the **AMD FidelityFX Super Resolution 1.0** GLSL shaders (**EASU** — Edge-Adaptive Spatial Upsampling, and **RCAS** — Robust Contrast-Adaptive Sharpening; MIT-licensed `mpv` port by `agyild`) offline inside `zplayer_app/shaders/` and directly inside the portable AppImage — **zero downloads and zero network activity**.

- **Automatic Native Bypass:** FSR activates automatically only when the source video resolution is smaller than the player viewport or fullscreen output (for example, `480p`, `720p`, or `1080p` scaled onto a `1440p` or `4K` display). Videos already at native resolution or higher bypass the shader at zero extra GPU cost.
- **Live On-the-Fly Switching:** Toggle or switch presets anytime from the **`FSR`** button in the player control bar (even while paused to compare frame quality immediately) or set your default preset in **Settings**.

| Preset | RCAS Sharpness | Intended Use |
| :--- | :--- | :--- |
| **Off** | — | Standard `libmpv` scaling |
| **AMD FSR — Balanced** | `SHARPNESS 0.2` | Default AMD preset for `720p` / `1080p` upscaling |
| **AMD FSR — Sharp** | `SHARPNESS 0.0` | Maximum RCAS edge sharpness (great for clean animation & crisp HD sources) |
| **AMD FSR — Soft** | `SHARPNESS 0.8` | Gentler RCAS sharpening to avoid emphasizing compression artifacts or film grain on SD / `480p` video |

## Keyboard Shortcuts

### Library View

| Shortcut | Action |
| :--- | :--- |
| `Ctrl+F` | Focus the filename filter box |
| `Esc` | Clear active filter or return focus to the grid |

### Embedded Player

| Shortcut / Gesture | Action |
| :--- | :--- |
| `Space` / `K` / Single-click | Play / Pause |
| `F` / `F11` / Double-click | Toggle fullscreen |
| `Esc` | Stop playback and return to library (or close open FSR/track popover) |
| `Left` / `Right` | Seek `-5s` / `+5s` (hold `Shift` for `-30s` / `+30s`) |
| `Up` / `Down` | Volume `+5` / `-5` |
| `M` | Mute / Unmute |
| `N` / `Page Down` / `>` | Next video (**Play All** / **Play Random**) |
| `P` / `Page Up` / `<` | Previous video (**Play All** / **Play Random**) |

## Quick Start

### Option 1 — Portable AppImage (Recommended)

Download `zPlayer-x86_64.AppImage` from **[GitHub Releases](https://github.com/myusernameisze/zplayer/releases/latest)**. It bundles `libmpv.so.2`, `ffmpeg`, `ffprobe`, their multimedia shared libraries, and the offline `AMD FSR 1.0` shaders while using the host desktop's GTK4 / Libadwaita stack. Your `config.json` is written right next to the `.AppImage` file.

```bash
chmod +x zPlayer-x86_64.AppImage
./zPlayer-x86_64.AppImage
```

### Option 2 — Run Directly from Source

Requires Python 3 with PyGObject (`Gtk 4.0`, `Adw 1`, `Gsk 4.0`), `libmpv` (`libmpv.so.2`), `ffmpeg`, and `ffprobe` installed on the host (no `python3-gi-cairo` required):

```bash
./zplayer
```

### Build the AppImage Yourself

Requires `wget`, `mksquashfs` (`squashfs-tools`), `libmpv2`, and `ffmpeg` on the build host:

```bash
./packaging/build-appimage.sh
```

This produces `zPlayer-x86_64.AppImage` in the project root and cleans up `.appimage-build/` automatically.

## Portable Storage Layout

```text
<app-directory>/
├── zPlayer-x86_64.AppImage   # (or ./zplayer + zplayer_app/ including zplayer_app/shaders/)
└── config.json               # Created beside the executable / AppImage

<configured-library>/
├── ...your video files...
└── .zplayer/                 # Self-contained per-library index
    ├── library.db            # SQLite metadata catalog
    ├── thumbs/               # 16:9 JPEG card thumbnails
    └── previews/             # 6-frame animated hover sequences
```

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
