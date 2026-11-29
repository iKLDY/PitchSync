<div align="center">

<img src="docs/banner.jpg" alt="PitchSync" width="100%">

# PitchSync
### Pitch-perfect audio sync for 4K football

Put the **Arabic commentary** (or any audio) from a 1080p recording onto the **4K picture** of the same match, synced to a fraction of a millisecond.

### [⬇️ Download PitchSync_Installer.exe](../../releases/latest)
Windows 10 / 11 · free · nothing else to install

</div>

---

## What it does

<img src="docs/what-it-does.jpg" alt="4K picture + Arabic audio" width="100%">

You have the same match twice: a **4K** recording with commentary you don't want, and a **1080p** recording with the commentary you *do* want.
PitchSync listens to the stadium sound, which is the same in both broadcasts, and works out exactly how far apart they are. It then saves a new file that keeps the **untouched 4K picture** and adds the **Arabic audio** in perfect sync.

## How to use it

### 1 · Drop both videos and pick the 4K one
<img src="docs/step1-load.jpg" alt="Load videos" width="100%">

Drag both files onto the window, or click **Choose file…**. PitchSync guesses which one is 4K from the resolution, and you can change it with one click.

### 2 · Click ⚡ Analyze & Sync
<img src="docs/step2-analyze.jpg" alt="Analyzing" width="100%">

PitchSync listens to the crowd, whistles and ball kicks in both recordings and lines them up. A progress bar shows the time left; a full match usually takes under a minute.

### 3 · See the result
<img src="docs/step3-result.jpg" alt="Sync result" width="100%">

You see the exact offset and the precision, plus a sync map of the whole match. **Half-time and ad breaks** are found automatically, and each section is synced separately.

### 4 · Preview and export
<img src="docs/step4-export.jpg" alt="Preview and export" width="100%">

Press ▶ to hear the Arabic audio on the 4K picture. To check precisely, choose *Both mixed* and click **Render 20 s clip**. If you hear one clean sound with no echo, the sync is perfect. Then click **💾 Export**.

## Features

<img src="docs/features.jpg" alt="Features" width="100%">

| | |
|---|---|
| 🎯 **Sub-millisecond sync** | Works even when the commentary is different, because it matches the stadium sound |
| ⏱️ **Half-time & ad-break detection** | Every section is synced separately |
| 📉 **Drift correction** | Fixes a recording that runs slightly fast or slow |
| 🎧 **Playback preview** | Listen to the Arabic audio, the original, or both together |
| 🎚️ **Fine-tune** | Nudge the audio by ±1, 10 or 100 ms |
| 💎 **Lossless 4K** | The video is copied bit-for-bit; only the audio is rebuilt |
| 📦 **Flexible export** | MKV or MP4 · AAC, AC-3 or FLAC · 5.1 surround kept · option to keep the original audio as a 2nd track |
| 📺 **Broadcaster badge** | Recognises beIN, SSC, Stan, Sky, DAZN, TNT and more from the file name and metadata |
| ⚡ **Fast export** | The audio track is built first, then merged into the 4K video with MKVToolNix |
| 🎵 **Audio-only export** | Saves just the synced track (.mka) in seconds; players load it next to the video |
| 🏟️ **Arabic Stadium 5.1 (beta)** | The real 4K stadium sound in 5.1 with the Arabic commentator in the centre speaker |
| 🎙️ **Voice isolation (optional)** | AI keeps only the commentator's voice from the Arabic track: no doubled crowd, no echo |
| 🔄 **Auto-update** | Tells you when a new version is out and installs it in one click |
| 💽 **Disk space check** | Warns before an export that wouldn't fit |
| 🖼️ **HDR / Dolby badges** | The preview shows HDR10 / HLG / Dolby Vision / SDR and whether the audio is Dolby |
| 📑 **Chapters** | Kick-off and half-time found from the picture (optional), added to the file automatically |
| 🏷️ **Track label** | e.g. "Arabic – beIN SPORTS", tagged with the right language |
| 🔊 **Loudness match** | Makes the new track as loud as the original 4K audio |
| 💾 **Remembers your settings** | Plus smart file names and a sound when the job is done |
| 🧩 **All-in-one** | FFmpeg and MKVToolNix are built in, so there's nothing else to install |

## FAQ

**Windows says "Windows protected your PC".**  
The installer isn't code-signed, so Windows doesn't recognise it yet. Click **More info → Run anyway**.

**Which audio track is used?**  
If a file has several audio tracks, choose the one you want in the **Audio to use** box.

**The recordings started far apart. Is that a problem?**  
No. PitchSync looks up to 30 minutes apart by default (adjustable).

**Studio shows or ads appear in only one recording.**  
They're detected automatically. By default the original 4K audio plays there, and you can choose silence or the 1080p audio instead.

**Which formats are supported?**  
MKV, MP4, TS, M2TS, MOV, AVI, WEBM and anything else FFmpeg can read.

## Credits

Voice isolation uses the [DeepFilterNet3](https://github.com/Rikorose/DeepFilterNet) model by Hendrik Schröter et al., licensed under MIT / Apache-2.0 (licenses included in `models/deepfilternet3`).

## Build from source (developers)

```
pip install -r requirements.txt pyinstaller
python build_exe.py           # PitchSync_Installer.exe + portable PitchSync.exe
```
You need [Inno Setup 6](https://jrsoftware.org/isinfo.php), [MKVToolNix](https://mkvtoolnix.download) and `ffmpeg.exe` / `ffprobe.exe`. Run `python selftest.py` to check that exports line up. GitHub Actions can also build and publish a release for you: run **Actions → Build & publish PitchSync**.

---
<div align="center"><img src="docs/logo.png" width="48"><br>Powered by FFmpeg, Qt and NumPy</div>
