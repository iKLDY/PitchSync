<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/logo-white.png">
  <img src="docs/logo-dark.png" alt="PitchSync" width="640">
</picture>

### Pitch-perfect audio sync for 4K football

Put the **Arabic commentary** (or any audio) from a 1080p recording onto the **4K picture** of the same match, synced to a fraction of a millisecond.

### [⬇️ Download PitchSync_Installer.exe](../../releases/latest)
Windows 10 / 11 · free · nothing else to install · updates itself

</div>

---

## What it does

<img src="docs/what-it-does.jpg" alt="4K picture + Arabic audio" width="100%">

You have the same match twice: a **4K** recording with commentary you don't want, and a **1080p** recording with the commentary you *do* want.
PitchSync listens to the stadium sound, which is the same in both broadcasts, and works out exactly how far apart they are. It then saves a new file that keeps the **untouched 4K picture** and adds the **Arabic audio** in perfect sync.

## How to use it

### 1 · Drop both videos
<img src="docs/step1-load.jpg" alt="Load videos" width="100%">

Drag both files onto the window, or click **Choose file…**. PitchSync detects which one is 4K and shows the broadcaster (beIN, Sky, SSC, Stan, TNT and more) as a badge.

### 2 · Click ⚡ Analyze & Sync
<img src="docs/step2-analyze.jpg" alt="Analyzing" width="100%">

PitchSync listens to the crowd, whistles and ball kicks in both recordings and lines them up. It searches the **whole match**, so the two recordings can start any amount of time apart, and the time-left estimate follows the real speed.

### 3 · See the result
<img src="docs/step3-result.jpg" alt="Sync result" width="100%">

Every half is synced on its own, because broadcasters rarely have the same half-time length. You see the exact offset of each part, the precision, and a map of the whole match. Replays shown at other times are ignored, and a result is never built from a single match point.

### 4 · Preview it
<img src="docs/step4-preview.jpg" alt="Preview with HDR and Dolby badges" width="100%">

Press ▶ to hear the Arabic audio on the 4K picture, the original audio, or both together. Badges show whether the picture is **HDR10 / HLG / Dolby Vision / SDR** and whether the audio is **Dolby**.

### 5 · Export
<img src="docs/step5-export.jpg" alt="Export" width="100%">

The 4K video is copied bit-for-bit and merged with MKVToolNix, so the export is fast and there's no quality loss. You can also save just the synced audio track (.mka) in seconds. A **disk space check** warns you before an export that wouldn't fit.

## 🏟️ Arabic Stadium 5.1 (beta)

<img src="docs/stadium51.jpg" alt="Arabic Stadium 5.1" width="100%">

For 4K files with 5.1 or 7.1 sound: you get the **real 4K stadium sound** all around you, with the **Arabic commentator in the centre speaker**, where the original commentator was. A built-in check tells you first whether your 4K file is suitable.

### 🎙️ AI voice isolation

<img src="docs/voice-isolation.jpg" alt="AI voice isolation" width="100%">

The Arabic track also has its own crowd. Played on top of the 4K crowd, that doubled crowd sounds like an echo or an empty room. With **Keep only the commentator's voice** ticked (on by default), AI removes the crowd, chants and whistles from the Arabic track, so the stadium comes only from the 4K broadcast. The voice timing is kept to the sample.

<img src="docs/speed.jpg" alt="Minutes, not hours" width="100%">

It runs on all CPU cores in parallel and skips the parts where no Arabic audio is used, so it takes minutes, not hours.

## Always up to date

<img src="docs/update.jpg" alt="Auto-update and disk space check" width="100%">

PitchSync tells you when a new version is out. Click **Update now** and it installs itself and restarts. **What's new** shows the list of changes.

## Features

<img src="docs/features.jpg" alt="Features" width="100%">

| | |
|---|---|
| 🎯 **Sub-millisecond sync** | Works even when the commentary is different, because it matches the stadium sound |
| 🔍 **Whole-match search** | The recordings can start any amount of time apart |
| ⏱️ **Half-time detection** | Every half is synced separately; replays shown at other times are ignored |
| 📉 **Drift correction** | Fixes a recording that runs slightly fast or slow |
| 🏟️ **Arabic Stadium 5.1 (beta)** | The real 4K stadium sound in 5.1 with the Arabic commentator in the centre speaker |
| 🎙️ **AI voice isolation** | Keeps only the commentator's voice from the Arabic track: no doubled crowd, no echo (optional) |
| 🎧 **Playback preview** | Listen to the Arabic audio, the original, or both together |
| 🖼️ **HDR / Dolby badges** | HDR10 / HLG / Dolby Vision / SDR, and whether the audio is Dolby |
| 🎚️ **Fine-tune** | Nudge the audio by ±1, 10 or 100 ms |
| 💎 **Lossless 4K** | The video is copied bit-for-bit; only the audio is rebuilt |
| ⚡ **Fast export** | The audio is built first, then merged into the 4K video with MKVToolNix |
| 🎵 **Audio-only export** | Saves just the synced track (.mka) in seconds; players load it next to the video |
| 📦 **Flexible formats** | MKV or MP4 · AAC, AC-3 or FLAC · 5.1 surround kept · original audio as a 2nd track |
| 📑 **Chapters** | Kick-off and half-time found from the picture (optional) |
| 🏷️ **Track labels** | e.g. "Arabic – beIN SPORTS", tagged with the right language |
| 🔊 **Loudness match** | Makes the new track as loud as the original 4K audio |
| 📺 **Broadcaster badge** | Recognises beIN, SSC, Stan, Sky, DAZN, TNT and more |
| 🔄 **Auto-update** | One click to install the latest version |
| 💽 **Disk space check** | Warns before an export that wouldn't fit |
| 💾 **Remembers your settings** | Plus smart file names and a sound when the job is done |
| 🧩 **All-in-one** | FFmpeg and MKVToolNix are built in, so there's nothing else to install |

## FAQ

**Windows says "Windows protected your PC".**  
The installer isn't code-signed, so Windows doesn't recognise it yet. Click **More info → Run anyway**.

**Which audio track is used?**  
If a file has several audio tracks, choose the one you want in the **Audio to use** box.

**The recordings started far apart. Is that a problem?**  
No. With **Max time difference** set to **Auto** (the default), PitchSync searches the whole files. Even with a limit set, it searches the whole files when nothing matches inside the limit.

**Studio shows appear in only one recording.**  
They're detected automatically. By default the original 4K audio plays there, and you can choose silence or the 1080p audio instead.

**Arabic Stadium 5.1 sounds hollow or has an echo.**  
Make sure **Keep only the commentator's voice** is ticked. It removes the second crowd that causes the echo.

**Which formats are supported?**  
MKV, MP4, TS, M2TS, MOV, AVI, WEBM and anything else FFmpeg can read.

## Credits

Voice isolation uses the [DeepFilterNet3](https://github.com/Rikorose/DeepFilterNet) model by Hendrik Schröter et al., licensed under MIT / Apache-2.0 (licence files are included with the app).

---
<div align="center"><img src="docs/logo.png" width="48"><br>Powered by FFmpeg, MKVToolNix, Qt, NumPy and ONNX Runtime</div>
