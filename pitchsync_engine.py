"""
PitchSync engine  -  pitch-perfect audio sync for match footage.
by KLDY

Takes a 4K video and a 1080p video of the same match, finds exactly where the
1080p audio lines up with the 4K picture (down to a fraction of a millisecond),
handles different half-time / ad-break lengths, and muxes the synced audio
onto the untouched 4K video stream.

Pipeline
  1. Decode both audio tracks to 8 kHz mono (fast, low memory).
  2. Build a 16-band log-energy "fingerprint" at 100 frames/s.  Crowd noise,
     whistles and ball kicks are shared between broadcasts even when the
     commentary is different, so they correlate strongly.
  3. Slide a 30 s window along the 4K timeline and find where each window sits
     in the 1080p audio (normalised cross-correlation via FFT).  This reveals
     every place where the offset jumps (half-time, ads, cuts).
  4. Find the exact switch points between sections.
  5. Refine every section to sub-millisecond precision with GCC-PHAT on the raw
     waveform and measure clock drift.
  6. Render: the 4K video stream is copied bit-for-bit, the new audio is built
     sample-accurately with an FFmpeg filter graph.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

import numpy as np

APP_NAME = "PitchSync"
APP_VERSION = "2.1.2"
AUTHOR = "KLDY"

ADS_ENABLED = False  # ad-break detection is switched off for now
SR = 8000            # analysis sample rate
HOP = 80             # 10 ms feature hop
FPS = SR / HOP       # 100 feature frames / second
NFFT = 256
NB = 16              # frequency bands in the fingerprint
OUT_SR = 48000       # output audio sample rate

WIN_S = 30.0         # matching window
STEP_S = 15.0        # checkpoint spacing

ProgressFn = Callable[[float, str], None]


class SyncError(Exception):
    pass


class Cancelled(Exception):
    pass


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def fmt_time(s: float, ms: bool = False) -> str:
    neg = s < 0
    s = abs(s)
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    sec = s % 60
    if ms:
        body = f"{m:02d}:{sec:06.3f}"
    else:
        body = f"{m:02d}:{int(sec):02d}"
    if h:
        body = f"{h}:{body}"
    return ("-" if neg else "") + body


def fmt_offset(s: float) -> str:
    sign = "+" if s >= 0 else "-"
    a = abs(s)
    if a >= 60:
        return f"{sign}{fmt_time(a, ms=True)}"
    return f"{sign}{a:.3f} s"


def _np2(n: int) -> int:
    return 1 << max(1, int(n - 1).bit_length())


def _popen_kwargs():
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    return kw


def _base_dirs():
    dirs = []
    if getattr(sys, "frozen", False):
        dirs.append(os.path.dirname(sys.executable))
        mp = getattr(sys, "_MEIPASS", None)
        if mp:
            dirs.append(mp)
    dirs.append(os.path.dirname(os.path.abspath(__file__)))
    dirs.append(os.getcwd())
    return dirs


def find_tool(name: str) -> Optional[str]:
    exe = name + (".exe" if os.name == "nt" else "")
    for d in _base_dirs():
        for c in (os.path.join(d, exe), os.path.join(d, "ffmpeg", exe),
                  os.path.join(d, "ffmpeg", "bin", exe), os.path.join(d, "bin", exe)):
            if os.path.isfile(c):
                return c
    p = shutil.which(name)
    if p:
        return p
    if os.name == "nt":
        la = os.environ.get("LOCALAPPDATA", "")
        if la:
            link = os.path.join(la, "Microsoft", "WinGet", "Links", exe)
            if os.path.isfile(link):
                return link
            pk = os.path.join(la, "Microsoft", "WinGet", "Packages")
            if os.path.isdir(pk):
                for d in os.listdir(pk):
                    if "ffmpeg" in d.lower():
                        for root, _dirs, files in os.walk(os.path.join(pk, d)):
                            if exe in files:
                                return os.path.join(root, exe)
        for d in (r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin",
                  os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "chocolatey", "bin")):
            c = os.path.join(d, exe)
            if os.path.isfile(c):
                return c
    return None


class Tools:
    def __init__(self):
        self.ffmpeg = find_tool("ffmpeg")
        self.ffprobe = find_tool("ffprobe")
        if not self.ffmpeg or not self.ffprobe:
            raise SyncError(
                "FFmpeg was not found.\n\nInstall it with:  winget install Gyan.FFmpeg\n"
                "or put ffmpeg.exe and ffprobe.exe next to PitchSync.")
        self.major = self._version()
        self._encoders = None

    def _version(self) -> int:
        try:
            out = subprocess.run([self.ffmpeg, "-hide_banner", "-version"], capture_output=True,
                                 text=True, timeout=20, **_popen_kwargs()).stdout
            m = re.search(r"ffmpeg version n?(\d+)\.", out)
            return int(m.group(1)) if m else 99
        except Exception:
            return 99

    def has_encoder(self, name: str) -> bool:
        if self._encoders is None:
            try:
                self._encoders = subprocess.run([self.ffmpeg, "-hide_banner", "-encoders"],
                                                capture_output=True, text=True, timeout=20,
                                                **_popen_kwargs()).stdout
            except Exception:
                self._encoders = ""
        return re.search(r"\s" + re.escape(name) + r"\s", self._encoders) is not None

    def filter_args(self, graph: str, workdir: str) -> List[str]:
        if len(graph) < 3500:
            return ["-filter_complex", graph]
        path = os.path.join(workdir, f"pitchsync_graph_{os.getpid()}_{int(time.time()*1000)}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(graph)
        if self.major >= 7:
            return ["-/filter_complex", path]
        return ["-filter_complex_script", path]


# --------------------------------------------------------------------------
# probing
# --------------------------------------------------------------------------
def _f(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


@dataclass
class AudioTrack:
    index: int            # relative index (0:a:N)
    codec: str
    channels: int
    layout: str
    sample_rate: int
    start: float
    language: str = ""
    title: str = ""
    profile: str = ""

    def dolby(self) -> str:
        """Dolby format name from the metadata, or "" when the track isn't Dolby."""
        c, prof = self.codec.lower(), self.profile.lower()
        atmos = "atmos" in prof or "joc" in prof
        name = {"ac3": "Dolby Digital", "eac3": "Dolby Digital Plus", "truehd": "Dolby TrueHD",
                "ac4": "Dolby AC-4"}.get(c, "")
        if not name:
            return ""
        return name + (" Atmos" if atmos else "")

    def channel_label(self) -> str:
        return {1: "1.0", 2: "2.0", 3: "2.1", 6: "5.1", 7: "6.1", 8: "7.1"}.get(self.channels, f"{self.channels}ch")

    def label(self) -> str:
        bits = [f"#{self.index + 1}", self.codec.upper()]
        lay = self.layout if self.layout and self.layout != "unknown" else f"{self.channels}ch"
        bits.append(lay)
        if self.sample_rate:
            bits.append(f"{self.sample_rate / 1000:g} kHz")
        if self.language and self.language != "und":
            bits.append(self.language)
        if self.title:
            bits.append(f"“{self.title}”")
        return "  ".join(bits)

    def ffmpeg_layout(self) -> str:
        if self.layout and self.layout != "unknown":
            return self.layout
        return {1: "mono", 2: "stereo", 3: "2.1", 4: "quad", 5: "5.0", 6: "5.1", 8: "7.1"}.get(
            self.channels, "stereo")


@dataclass
class MediaInfo:
    path: str
    width: int = 0
    height: int = 0
    fps: float = 0.0
    vcodec: str = ""
    duration: float = 0.0
    fmt_start: float = 0.0
    v_start: float = 0.0
    size: int = 0
    audio: List[AudioTrack] = field(default_factory=list)
    tags: dict = field(default_factory=dict)
    broadcaster: Optional["Broadcaster"] = None
    hdr: str = ""          # "HDR10", "HLG", "Dolby Vision", "SDR" (from the metadata)

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def looks_4k(self) -> bool:
        return max(self.width, self.height) >= 3200 or min(self.width, self.height) >= 2000

    def res_label(self) -> str:
        if not self.width:
            return "no video"
        tag = "4K UHD" if self.looks_4k else ("1080p" if min(self.width, self.height) >= 1000 else
                                                f"{min(self.width, self.height)}p")
        return f"{self.width}×{self.height} ({tag})"

    def summary(self) -> str:
        parts = [self.res_label()]
        if self.fps:
            parts.append(f"{self.fps:.3g} fps")
        if self.vcodec:
            parts.append(self.vcodec.upper())
        parts.append(fmt_time(self.duration))
        parts.append(f"{len(self.audio)} audio track" + ("" if len(self.audio) == 1 else "s"))
        if self.size:
            parts.append(f"{self.size / 1e9:.2f} GB")
        return "  ·  ".join(parts)

    def audio_offset(self, track: int) -> float:
        """Seconds from the file's start to the first sample of this audio track."""
        if not self.audio:
            return 0.0
        t = self.audio[min(track, len(self.audio) - 1)]
        return max(0.0, t.start - self.fmt_start)


def probe(tools: Tools, path: str) -> MediaInfo:
    try:
        r = subprocess.run([tools.ffprobe, "-v", "error", "-show_streams", "-show_format", "-show_programs",
                            "-of", "json", path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120, **_popen_kwargs())
    except subprocess.TimeoutExpired:
        raise SyncError(f"ffprobe timed out reading {path}")
    if r.returncode != 0:
        raise SyncError(f"Can't read {os.path.basename(path)}:\n{r.stderr.strip()[-600:]}")
    data = json.loads(r.stdout or "{}")
    fmt = data.get("format", {})
    info = MediaInfo(path=path)
    info.duration = _f(fmt.get("duration"), 0.0) or 0.0
    info.fmt_start = _f(fmt.get("start_time"), 0.0) or 0.0
    try:
        info.size = os.path.getsize(path)
    except OSError:
        pass
    for src in [fmt] + list(data.get("programs", []) or []) + list(data.get("streams", []) or []):
        for k, v in (src.get("tags") or {}).items():
            if isinstance(v, str) and k.lower() in ("title", "comment", "service_name", "service_provider",
                                                     "network", "publisher", "copyright", "description",
                                                     "handler_name", "encoded_by", "album_artist"):
                info.tags.setdefault(k.lower(), v)
    ai = 0
    for s in data.get("streams", []):
        ct = s.get("codec_type")
        if ct == "video" and not info.width:
            if s.get("disposition", {}).get("attached_pic"):
                continue
            info.width = int(s.get("width") or 0)
            info.height = int(s.get("height") or 0)
            info.vcodec = s.get("codec_name", "")
            trc = (s.get("color_transfer") or "").lower()
            side = " ".join(str(d.get("side_data_type", "")) for d in (s.get("side_data_list") or [])).lower()
            tag = (s.get("codec_tag_string") or "").lower()
            if "dovi" in side or "dolby vision" in side or tag in ("dvh1", "dvhe", "dva1", "dvav"):
                info.hdr = "Dolby Vision"
            elif trc == "smpte2084":
                info.hdr = "HDR10"
            elif trc == "arib-std-b67":
                info.hdr = "HLG"
            else:
                info.hdr = "SDR"
            info.v_start = _f(s.get("start_time"), info.fmt_start)
            fr = s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/1"
            try:
                n, d = fr.split("/")
                info.fps = float(n) / float(d) if float(d) else 0.0
            except Exception:
                info.fps = 0.0
            if not info.duration:
                info.duration = _f(s.get("duration"), 0.0) or 0.0
        elif ct == "audio":
            tags = s.get("tags", {}) or {}
            info.audio.append(AudioTrack(
                index=ai, codec=s.get("codec_name", "?"), channels=int(s.get("channels") or 2),
                layout=s.get("channel_layout", "") or "", sample_rate=int(_f(s.get("sample_rate"), 0) or 0),
                start=_f(s.get("start_time"), info.fmt_start),
                language=tags.get("language", "") or "", title=tags.get("title", "") or "",
                profile=s.get("profile", "") or ""))
            ai += 1
            if not info.duration:
                info.duration = _f(s.get("duration"), 0.0) or 0.0
    info.broadcaster = detect_broadcaster(info)
    return info


# --------------------------------------------------------------------------
# broadcaster detection (file name + container metadata)
# --------------------------------------------------------------------------
@dataclass
class Broadcaster:
    name: str
    short: str
    color: str
    text: str = "#ffffff"


_BROADCASTERS = [
    (r"bein|be[ ._-]in[ ._-]?sports?", Broadcaster("beIN SPORTS", "beIN", "#5c2d91")),
    (r"\bssc\b|ssc[ ._-]?sports?", Broadcaster("SSC", "SSC", "#00a3e0")),
    (r"thmanyah|thmanya", Broadcaster("Thmanyah", "Thmanyah", "#111111")),
    (r"shahid", Broadcaster("Shahid", "Shahid", "#13b26b")),
    (r"\bad[ ._-]?sports?\b|abu[ ._-]?dhabi[ ._-]?sports?", Broadcaster("AD Sports", "AD", "#c8102e")),
    (r"alkass|al[ ._-]kass", Broadcaster("Alkass", "Alkass", "#8a1538")),
    (r"\bksa[ ._-]?sports?\b", Broadcaster("KSA Sports", "KSA", "#006c35")),
    (r"\bosn\b", Broadcaster("OSN", "OSN", "#000000")),
    (r"\bstan\b|stan[ ._-]?sport", Broadcaster("Stan Sport", "Stan", "#0072ce")),
    (r"\boptus\b", Broadcaster("Optus Sport", "Optus", "#00a8a8")),
    (r"sky[ ._-]?sports?|\bsky\b|\bskyg\b", Broadcaster("Sky Sports", "Sky", "#e10600")),
    (r"\btnt\b|tnt[ ._-]?sports?|\bbt[ ._-]?sport", Broadcaster("TNT Sports", "TNT", "#d6001c")),
    (r"\bdazn\b", Broadcaster("DAZN", "DAZN", "#f2f2f0", "#0c161c")),
    (r"\bpcok\b|peacock", Broadcaster("Peacock", "Peacock", "#000000")),
    (r"\bpmtp\b|paramount", Broadcaster("Paramount+", "Paramount+", "#0064ff")),
    (r"\bespn\b", Broadcaster("ESPN", "ESPN", "#cc0000")),
    (r"\bcbs\b", Broadcaster("CBS Sports", "CBS", "#0033a0")),
    (r"\bfox\b|fox[ ._-]?sports?", Broadcaster("FOX Sports", "FOX", "#003087")),
    (r"\bnbc\b|nbcsn", Broadcaster("NBC Sports", "NBC", "#6460aa")),
    (r"canal\+|canal[ ._-]?plus|\bcnlp\b|\bcanal\b", Broadcaster("Canal+", "Canal+", "#000000")),
    (r"movistar", Broadcaster("Movistar+", "Movistar", "#019df4")),
    (r"viaplay|\bvplay\b", Broadcaster("Viaplay", "Viaplay", "#e31e24")),
    (r"\bamzn\b|prime[ ._-]?video", Broadcaster("Prime Video", "Prime", "#00a8e1")),
    (r"\batvp\b|apple[ ._-]?tv", Broadcaster("Apple TV", "Apple TV", "#333333")),
    (r"\bmax\b|\bhmax\b", Broadcaster("Max", "Max", "#002be7")),
    (r"\bsupersport\b|super[ ._-]sport", Broadcaster("SuperSport", "SuperSport", "#0b2f6b")),
    (r"\bbbc\b", Broadcaster("BBC", "BBC", "#000000")),
    (r"\bitv(x)?\b", Broadcaster("ITV", "ITV", "#0f3c73")),
    (r"\btsn\b", Broadcaster("TSN", "TSN", "#c8102e")),
    (r"\bfubo\b", Broadcaster("Fubo", "Fubo", "#fa4616")),
]


def detect_broadcaster(info: "MediaInfo") -> Optional[Broadcaster]:
    """Look for a channel / service name in the file name, its folder and its metadata."""
    hay = [os.path.basename(info.path), os.path.basename(os.path.dirname(info.path))]
    hay += [v for v in info.tags.values() if isinstance(v, str)]
    text = "  ".join(hay).lower()
    for pat, b in _BROADCASTERS:
        if re.search(pat, text):
            return b
    return None


LANGUAGES = [("Arabic", "ara"), ("English", "eng"), ("Spanish", "spa"), ("French", "fre"), ("Portuguese", "por"),
             ("Turkish", "tur"), ("German", "ger"), ("Italian", "ita"), ("Persian", "per"), ("Urdu", "urd"),
             ("Other / unknown", "und")]
_LANG_ALIASES = {"ar": "ara", "ara": "ara", "arabic": "ara", "en": "eng", "eng": "eng", "es": "spa", "spa": "spa",
                 "fr": "fre", "fra": "fre", "fre": "fre", "pt": "por", "por": "por", "tr": "tur", "tur": "tur",
                 "de": "ger", "deu": "ger", "ger": "ger", "it": "ita", "ita": "ita", "fa": "per", "fas": "per",
                 "per": "per", "ur": "urd", "urd": "urd"}


def guess_language(info: "MediaInfo", track: int) -> str:
    if info.audio:
        lang = (info.audio[min(track, len(info.audio) - 1)].language or "").lower()
        if lang in _LANG_ALIASES:
            return _LANG_ALIASES[lang]
    name = info.name.lower()
    if re.search(r"\barabic\b|\bara\b|\bar\b", name) or (info.broadcaster and info.broadcaster.short in
                                                            ("beIN", "SSC", "Thmanyah", "Shahid", "AD", "Alkass",
                                                             "KSA", "OSN")):
        return "ara"
    return "ara"


def language_name(code: str) -> str:
    return next((n for n, c in LANGUAGES if c == code), "Audio")


def suggest_output_name(video: "MediaInfo", src: "MediaInfo", lang: str, ext: str) -> str:
    """'English Premier League 2026 11 29 Manchester United vs Aston Villa - Arabic (beIN SPORTS).mkv'"""
    stem = os.path.splitext(video.name)[0]
    m = re.search(r"[ ._-](2160p|4k|uhd|1080p|720p|hdr|sdr|web|webrip|web-dl|hdtv|x26[45]|h\.?26[45]|hevc)\b",
                  stem, re.I)
    if m and m.start() > 5:
        stem = stem[:m.start()]
    stem = re.sub(r"[._]+", " ", stem).strip(" -")
    stem = re.sub(r"\s{2,}", " ", stem)
    tag = language_name(lang) if lang != "und" else "Synced audio"
    if src.broadcaster:
        tag += f" ({src.broadcaster.name})"
    name = f"{stem} - {tag}{ext}"
    return re.sub(r'[<>:"/\\|?*]', "", name)


# --------------------------------------------------------------------------
# audio decode + fingerprint
# --------------------------------------------------------------------------
def cache_root() -> str:
    root = os.path.join(tempfile.gettempdir(), "PitchSync", "cache")
    os.makedirs(root, exist_ok=True)
    return root


def clean_old_caches(max_age_h: float = 12.0, keep: Optional[str] = None):
    """Remove audio caches left over from earlier sessions."""
    root = cache_root()
    now = time.time()
    for d in os.listdir(root):
        p = os.path.join(root, d)
        if keep and os.path.abspath(p) == os.path.abspath(keep):
            continue
        try:
            if now - os.path.getmtime(p) > max_age_h * 3600:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _drain(stream, sink: list, limit=80):
    for line in iter(stream.readline, b""):
        sink.append(line.decode("utf-8", "replace").rstrip())
        if len(sink) > limit:
            del sink[0]


def decode_analysis_audio(tools: Tools, info: MediaInfo, track: int,
                          on_progress: Callable[[float], None], cancel: threading.Event,
                          cache_path: Optional[str] = None) -> np.ndarray:
    """Decode for analysis (8 kHz mono to a pipe).  With cache_path, the same pass also stores the
    full-quality track as lossless FLAC, so the export never has to read the big video files again."""
    if not info.audio:
        raise SyncError(f"{info.name} has no audio track.")
    cmd = [tools.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", info.path,
           "-map", f"0:a:{track}", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SR),
           "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"]
    if cache_path:
        cmd += ["-map", f"0:a:{track}", "-vn", "-sn", "-dn", "-c:a", "flac", "-compression_level", "1",
                "-f", "flac", "-y", cache_path]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_popen_kwargs())
    err: list = []
    t = threading.Thread(target=_drain, args=(p.stderr, err), daemon=True)
    t.start()
    expected = max(1.0, info.duration * SR)
    cap = int(expected * 1.02) + SR * 30
    out = np.empty(cap, np.int16)
    n = 0
    chunk = SR * 8
    try:
        while True:
            if cancel.is_set():
                raise Cancelled()
            if n + chunk > len(out):
                out = np.concatenate([out, np.empty(max(chunk, len(out) // 4), np.int16)])
            mv = memoryview(out[n:n + chunk]).cast("B")
            got = p.stdout.readinto(mv)
            if not got:
                break
            n += got // 2     # buffered readinto fills completely except at EOF
            on_progress(min(1.0, n / expected))
    except BaseException:
        p.kill()
        raise
    p.wait()
    t.join(timeout=2)
    if n < SR * 3:
        raise SyncError(f"Couldn't decode audio from {info.name}.\n" + "\n".join(err[-8:]))
    on_progress(1.0)
    return out[:n].copy() if n < len(out) * 0.7 else out[:n]


def _band_matrix() -> np.ndarray:
    freqs = np.fft.rfftfreq(NFFT, 1.0 / SR)

    def mel(f):
        return 2595.0 * np.log10(1.0 + f / 700.0)

    def imel(m):
        return 700.0 * (10 ** (m / 2595.0) - 1.0)

    edges_hz = imel(np.linspace(mel(90.0), mel(3900.0), NB + 1))
    edges = np.searchsorted(freqs, edges_hz).astype(int)
    for i in range(1, NB + 1):
        edges[i] = max(edges[i], edges[i - 1] + 1)
    M = np.zeros((len(freqs), NB), np.float32)
    for b in range(NB):
        M[edges[b]:min(edges[b + 1], len(freqs)), b] = 1.0
    return M


def compute_features(x: np.ndarray, on_progress: Optional[Callable[[float], None]] = None) -> np.ndarray:
    n = len(x)
    if n < NFFT:
        return np.zeros((0, NB), np.float32)
    T = 1 + (n - NFFT) // HOP
    M = _band_matrix()
    win = np.hanning(NFFT).astype(np.float32)
    F = np.empty((T, NB), np.float32)
    block = 20000
    for s in range(0, T, block):
        e = min(T, s + block)
        seg = x[s * HOP:(e - 1) * HOP + NFFT].astype(np.float32) * (1.0 / 32768.0)
        frames = np.lib.stride_tricks.sliding_window_view(seg, NFFT)[::HOP]
        spec = np.fft.rfft(frames * win, axis=1)
        pw = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
        F[s:e] = np.log(pw @ M + 1e-9)
        if on_progress:
            on_progress(e / T)
    # keep only fast detail (kicks, whistles, crowd bursts): subtract a 50 ms moving
    # average.  This removes level/EQ differences and the slow speech envelope of the
    # (usually different) commentary, which would otherwise create false matches.
    k = 5
    half = k // 2
    cs = np.concatenate([np.zeros((1, NB)), np.cumsum(F, axis=0, dtype=np.float64)], axis=0)
    idx = np.arange(T)
    lo = np.clip(idx - half, 0, T)
    hi = np.clip(idx + half + 1, 0, T)
    ma = (cs[hi] - cs[lo]) / (hi - lo)[:, None]
    H = F - ma.astype(np.float32)
    sd = H.std(axis=0) + 1e-6
    return np.clip(H / sd, -4.0, 4.0).astype(np.float32)


# --------------------------------------------------------------------------
# picture analysis: match phases (pitch detection) and ad breaks (channel logo)
# --------------------------------------------------------------------------
PW, PH = 256, 144          # analysis frame size
CW, CH = 64, 36            # corner patch size (logo search)


@dataclass
class PictureData:
    t: np.ndarray            # seconds, file timeline
    green: np.ndarray        # share of pitch-green pixels in the lower 3/4 of the frame
    luma: np.ndarray
    corners: np.ndarray      # (N, 4, CH, CW) float16 grey corner patches


def scan_picture(tools: Tools, info: MediaInfo, on_progress: Callable[[float], None],
                 cancel: threading.Event) -> Optional[PictureData]:
    """Decode only the keyframes of the video, tiny, and keep a few numbers per frame."""
    if not info.width:
        return None
    cmd = [tools.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", "-skip_frame", "nokey",
           "-threads", "0", "-i", info.path, "-map", "0:v:0", "-an", "-sn", "-dn",
           "-vf", f"scale={PW}:{PH}:flags=area,showinfo", "-fps_mode", "passthrough",
           "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_popen_kwargs())
    times: list = []

    def read_err():
        for line in iter(p.stderr.readline, b""):
            m = re.search(rb"pts_time:\s*(-?[\d.]+)", line)
            if m and b"showinfo" in line.lower():
                try:
                    times.append(float(m.group(1)))
                except ValueError:
                    pass

    th = threading.Thread(target=read_err, daemon=True)
    th.start()
    fsize = PW * PH * 3
    green, luma, corners = [], [], []
    lower = slice(PH // 4, PH)
    try:
        while True:
            if cancel.is_set():
                raise Cancelled()
            buf = p.stdout.read(fsize)
            if not buf or len(buf) < fsize:
                break
            f = np.frombuffer(buf, np.uint8).reshape(PH, PW, 3).astype(np.float32)
            r, g, b = f[..., 0], f[..., 1], f[..., 2]
            tot = r + g + b + 1.0
            gr = (g / tot > 0.38) & (g > 18) & (g > r) & (g > b)
            green.append(float(gr[lower].mean()))
            y = 0.299 * r + 0.587 * g + 0.114 * b
            luma.append(float(y.mean()))
            corners.append(np.stack([y[:CH, :CW], y[:CH, -CW:], y[-CH:, :CW], y[-CH:, -CW:]]).astype(np.float16))
            if len(green) % 25 == 0 and info.duration:
                done = (times[-1] if times else 0.0) / max(info.duration, 1.0)
                on_progress(min(1.0, done))
    except BaseException:
        p.kill()
        raise
    p.wait()
    th.join(timeout=3)
    n = min(len(green), len(times))
    if n < 20:
        return None
    on_progress(1.0)
    t = np.array(times[:n]) - (info.fmt_start or 0.0)
    if t[0] < -1 or t[-1] > info.duration + 60:     # showinfo shows raw pts on some files
        t = t - t[0]
    return PictureData(t=t, green=np.array(green[:n]), luma=np.array(luma[:n]),
                       corners=np.stack(corners[:n]))


def _runs(mask: np.ndarray):
    """[(i0, i1)] runs of True, i1 exclusive."""
    out, i = [], 0
    n = len(mask)
    while i < n:
        if mask[i]:
            j = i
            while j < n and mask[j]:
                j += 1
            out.append((i, j))
            i = j
        else:
            i += 1
    return out


def _resample_time(t: np.ndarray, v: np.ndarray, step: float = 2.0):
    grid = np.arange(0.0, float(t[-1]) + step, step)
    return grid, np.interp(grid, t, v)


def find_phases(pic: PictureData) -> List[tuple]:
    """Live play shows the pitch.  Returns [(start, end, label)] on the file timeline."""
    grid, g = _resample_time(pic.t, pic.green)
    wide = (g > 0.30).astype(float)
    k = 45                                   # +-90 s window
    cs = np.concatenate([[0.0], np.cumsum(wide)])
    idx = np.arange(len(g))
    lo, hi = np.clip(idx - k, 0, len(g)), np.clip(idx + k + 1, 0, len(g))
    share = (cs[hi] - cs[lo]) / (hi - lo)
    play = share > 0.30
    runs = _runs(play)
    merged = []                              # join short interruptions (injuries, VAR, replays)
    for a, b in runs:
        if merged and (a - merged[-1][1]) * 2.0 < 150:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    blocks = [(grid[a], grid[min(b, len(grid) - 1)]) for a, b in merged if (b - a) * 2.0 >= 15 * 60]

    def refine_start(t0):                    # first sustained wide shot near the coarse edge
        m = (grid >= t0 - 120) & (grid <= t0 + 120)
        ii = np.where(m)[0]
        for i in ii:
            if wide[i:i + 6].sum() >= 4:
                return float(grid[i])
        return float(t0)

    def refine_end(t1):
        m = (grid >= t1 - 120) & (grid <= t1 + 120)
        ii = np.where(m)[0][::-1]
        for i in ii:
            if wide[max(0, i - 5):i + 1].sum() >= 4:
                return float(grid[i])
        return float(t1)

    blocks = [(refine_start(a), refine_end(b)) for a, b in blocks]
    return _label_blocks(blocks, float(pic.t[-1]))


PLAY_LABELS = ("1st half", "2nd half", "Match")


def _is_play(label: str) -> bool:
    return label in PLAY_LABELS or label.startswith(("Extra", "Part"))


def _label_blocks(blocks: List[tuple], end: float) -> List[tuple]:
    blocks = [(a, b) for a, b in blocks if b - a > 60]
    if not blocks:
        return []
    if len(blocks) == 1 and blocks[0][1] - blocks[0][0] > 80 * 60:
        names = ["Match"]
    else:
        names = ["1st half", "2nd half", "Extra time 1st half", "Extra time 2nd half"]
        names += [f"Part {i}" for i in range(5, len(blocks) + 1)]
    out = []
    t = 0.0
    for i, (a, b) in enumerate(blocks):
        if a - t > 20:
            gap = "Pre-match" if i == 0 else ("Half-time" if i == 1 else "Break")
            out.append((t, a, gap))
        out.append((a, b, names[i]))
        t = b
    if end - t > 20:
        out.append((t, end, "Post-match"))
    return out


def analyze_picture(pic: PictureData):
    """phases from the pitch, then the channel logo: a half never starts or ends with the logo missing
    (that is an ad), so the edges are tightened, then ad breaks are found.  -> (phases, ads, note)"""
    phases = find_phases(pic)
    if not phases:
        return [], [], "Couldn't recognise the match phases from the picture."
    pres, note = _logo_presence(pic, phases)
    if pres is None:
        return phases, [], note
    grid, pr = _resample_time(pic.t, pres.astype(float))
    blocks = []
    for a, b, lab in phases:
        if not _is_play(lab):
            continue
        i0, i1 = int(np.searchsorted(grid, a)), int(np.searchsorted(grid, b))
        while i0 < i1 - 4 and pr[i0:i0 + 4].mean() < 0.75:
            i0 += 1
        while i1 > i0 + 4 and pr[i1 - 4:i1].mean() < 0.75:
            i1 -= 1
        blocks.append((float(grid[i0]), float(grid[min(i1, len(grid) - 1)])))
    phases = _label_blocks(blocks, float(pic.t[-1])) or phases
    return phases, _ads_from_presence(pic, phases, grid, pr), ""


def _logo_presence(pic: PictureData, phases: List[tuple]):
    play_mask = np.zeros(len(pic.t), bool)
    for a, b, lab in phases:
        if _is_play(lab):
            play_mask |= (pic.t >= a) & (pic.t < b)
    ref = pic.corners[play_mask] if play_mask.sum() > 50 else pic.corners
    if len(ref) < 30:
        return None, "Not enough picture to learn the channel logo."
    ref = ref.astype(np.float32)
    med = np.median(ref, axis=0)                     # (4, CH, CW)
    mad = np.median(np.abs(ref - med), axis=0)
    gy, gx = np.gradient(med, axis=(1, 2))
    edge = np.hypot(gx, gy)
    stable = (mad < 6) & (edge > 10)
    score = (edge * stable).sum(axis=(1, 2))
    c = int(np.argmax(score))
    if score[c] < 400 or stable[c].sum() < 25:
        return None, "No fixed channel logo found, so ad breaks can't be detected for this video."
    mask = stable[c]
    tmpl = edge[c][mask]
    tmpl = (tmpl - tmpl.mean()) / (tmpl.std() + 1e-6)
    pres = np.empty(len(pic.t))
    for i in range(len(pic.t)):
        fy, fx = np.gradient(pic.corners[i, c].astype(np.float32))
        e = np.hypot(fx, fy)[mask]
        e = (e - e.mean()) / (e.std() + 1e-6)
        pres[i] = float((e * tmpl).mean())
    return pres > 0.35, ""


def _ads_from_presence(pic: PictureData, phases: List[tuple], grid: np.ndarray, pr: np.ndarray):
    _, gg = _resample_time(pic.t, pic.green)
    absent = pr < 0.5
    ads = []
    for a, b in _runs(absent):
        t0, t1 = grid[a], grid[min(b, len(grid) - 1)]
        dur = t1 - t0
        if dur < 12 or dur > 20 * 60:
            continue
        inside_play = any(pa <= t0 and t1 <= pb for pa, pb, lab in phases if _is_play(lab))
        green_share = float(gg[a:b].mean())
        if inside_play and green_share > 0.2:
            continue                                  # replay / graphic during play, not an ad
        sure = dur >= 20 and (float(pr[a:b].mean()) < 0.15 or green_share < 0.12)
        ads.append((float(t0), float(t1), sure))
    merged = []
    for a, b, sure in ads:                            # one break = several spots back to back
        if merged and a - merged[-1][1] < 20:
            merged[-1] = (merged[-1][0], b, merged[-1][2] or sure)
        else:
            merged.append((a, b, sure))
    return merged


# --------------------------------------------------------------------------
# matching
# --------------------------------------------------------------------------
@dataclass
class Match:
    lag: int        # frames: audio_frame = video_frame + lag
    score: float
    prom: float


class _Matcher:
    """Normalised cross-correlation of a feature window against the other recording.
    Wide searches use pre-transformed overlapping blocks of the other recording (overlap-save), so
    each search only transforms the short window: ~20x faster than one huge FFT per checkpoint."""

    def __init__(self, A: np.ndarray, R: np.ndarray, W: int, maxlag: int):
        self.A, self.R, self.W, self.maxlag = A, R, W, maxlag
        self.csR = np.concatenate([[0.0], np.cumsum((R.astype(np.float64) ** 2).sum(1))])
        self.csA = np.concatenate([[0.0], np.cumsum((A.astype(np.float64) ** 2).sum(1))])
        self.BN = max(1 << 16, _np2(8 * W))
        self.H = self.BN - W               # new positions covered by each block
        self._blocks = None

    def _block_ffts(self):
        if self._blocks is None:
            blocks = []
            for s0 in range(0, max(1, len(self.R) - self.W + 1), self.H):
                seg = self.R[s0:s0 + self.BN]
                blocks.append(np.fft.rfft(seg, self.BN, axis=0).astype(np.complex64))
            self._blocks = blocks
        return self._blocks

    def win_energy(self, w0: int) -> float:
        return float(self.csA[w0 + self.W] - self.csA[w0])

    def _corr_blocks(self, win: np.ndarray, p0: int, p1: int) -> np.ndarray:
        """Raw correlation for R-window start positions p0..p1-1."""
        blocks = self._block_ffts()
        Af = np.conj(np.fft.rfft(win, self.BN, axis=0).astype(np.complex64))
        out = np.empty(p1 - p0, np.float64)
        k0, k1 = p0 // self.H, (p1 - 1) // self.H
        for k in range(k0, min(k1, len(blocks) - 1) + 1):
            s0 = k * self.H
            c = np.fft.irfft((blocks[k] * Af).sum(axis=1), self.BN)[:self.H]
            a, b = max(p0, s0), min(p1, s0 + self.H)
            out[a - p0:b - p0] = c[a - s0:b - s0]
        return out

    def search(self, w0: int, center: Optional[int] = None, radius: int = 0) -> Optional[Match]:
        W = self.W
        win = self.A[w0:w0 + W]
        if center is None:
            r0 = max(0, w0 - self.maxlag)
            r1 = min(len(self.R), w0 + self.maxlag + W)
        else:
            r0 = max(0, w0 + center - radius)
            r1 = min(len(self.R), w0 + center + radius + W)
        L = (r1 - r0) - W + 1
        if L <= 3:
            return None
        if center is None and L > 4 * W:
            c = self._corr_blocks(win, r0, r0 + L)
        else:
            n = _np2((r1 - r0) + W)
            Af = np.fft.rfft(win, n, axis=0).astype(np.complex64)
            Rf = np.fft.rfft(self.R[r0:r1], n, axis=0).astype(np.complex64)
            Rf *= np.conj(Af)
            c = np.fft.irfft(Rf.sum(axis=1), n)[:L]
        wn = math.sqrt(max(self.win_energy(w0), 1e-9))
        en = np.sqrt(np.maximum(self.csR[r0 + W:r0 + W + L] - self.csR[r0:r0 + L], 0.0))
        score = c / (wn * np.maximum(en, 0.1 * wn))
        lags = r0 + np.arange(L) - w0
        valid = np.abs(lags) <= self.maxlag
        if not valid.any():
            return None
        sc = np.where(valid, score, -np.inf)
        k = int(np.argmax(sc))
        peak = float(sc[k])
        others = score[valid & (np.abs(np.arange(L) - k) > 50)]
        if len(others) < 20:
            return None
        prom = (peak - float(others.mean())) / (float(others.std()) + 1e-9)
        return Match(int(lags[k]), peak, prom)


@dataclass
class Checkpoint:
    t: float          # window centre (s, 4K timeline)
    offset: float     # seconds (audio_time = video_time + offset)
    score: float
    prom: float
    ok: bool


@dataclass
class Segment:
    v0: float
    v1: float
    offset: float          # offset at time tref
    tref: float
    drift: float = 0.0     # d(offset)/dt
    score: float = 0.0
    points: int = 0
    accuracy_ms: Optional[float] = None
    refined: bool = False

    def offset_at(self, t: float) -> float:
        return self.offset + self.drift * (t - self.tref)

    def quality(self) -> str:
        if self.refined and self.accuracy_ms is not None and self.accuracy_ms < 2 and self.score > 0.25:
            return "Excellent"
        if self.refined and self.score > 0.15:
            return "Good"
        return "Fair"


@dataclass
class Piece:
    v0: float
    v1: float
    kind: str              # "src" | "orig" | "silence"
    a0: float = 0.0        # source audio time at v0
    tempo: float = 1.0


@dataclass
class SyncResult:
    duration: float
    segments: List[Segment]
    checkpoints: List[Checkpoint]
    fill_mode: str = "original"       # original | silence | extend
    nudge: float = 0.0                # user fine-tune (s)
    src_duration: float = 0.0
    elapsed: float = 0.0
    loudness_gain_db: float = 0.0     # gain that makes the 1080p audio as loud as the 4K audio
    phases: list = field(default_factory=list)   # [(start, end, label)] 4K timeline, from the picture
    ads: list = field(default_factory=list)      # [(start, end, sure)] 4K timeline
    picture_note: str = ""
    cache_video: str = ""             # lossless copies of both audio tracks made during analysis
    cache_src: str = ""

    def pieces(self) -> List[Piece]:
        segs = sorted(self.segments, key=lambda s: s.v0)
        out: List[Piece] = []
        if self.fill_mode == "extend" and segs:
            segs = [Segment(**{**s.__dict__}) for s in segs]
            segs[0].v0 = 0.0
            segs[-1].v1 = self.duration
            for a, b in zip(segs, segs[1:]):
                mid = (a.v1 + b.v0) / 2
                a.v1, b.v0 = mid, mid
        fill_kind = "silence" if self.fill_mode == "silence" else "orig"
        t = 0.0
        MIN_GAP = 0.5          # never create fill pieces shorter than this
        for s in segs:
            v0, v1 = max(s.v0, t), min(s.v1, self.duration)
            if v1 - v0 < MIN_GAP:
                continue
            if v0 - t < MIN_GAP:
                v0 = t
            else:
                out.append(Piece(t, v0, fill_kind))
            out.append(Piece(v0, v1, "src", a0=v0 + s.offset_at(v0) + self.nudge, tempo=1.0 + s.drift))
            t = v1
        if self.duration - t >= MIN_GAP:
            out.append(Piece(t, self.duration, fill_kind))
        elif out and t < self.duration:
            out[-1].v1 = self.duration
        return out

    def chapters(self) -> List[tuple]:
        """[(time_s, title)] on the 4K audio timeline, from the picture analysis
        (Pre-match, 1st half, Half-time, 2nd half, Post-match).  Ad breaks get their own chapter."""
        if self.phases:
            marks = [(max(0.0, a), lab) for a, b, lab in self.phases]
            for a, b, sure in self.ads:
                marks.append((max(0.0, a), "Ad break"))
                nxt = next((lab for pa, pb, lab in self.phases if pa <= b < pb), None)
                if nxt:
                    marks.append((b, nxt))
            marks.sort()
            out = []
            for t, lab in marks:
                if out and abs(t - out[-1][0]) < 1.0:
                    out[-1] = (out[-1][0], lab)
                elif not out or lab != out[-1][1]:
                    out.append((t, lab))
            if out and out[0][0] > 0:
                out.insert(0, (0.0, out[0][1]))
                out.pop(1)
            return out
        return [(0.0, "Match")]

    def _audio_chapters_unused(self) -> List[tuple]:
        segs = sorted([s for s in self.segments if s.v1 - s.v0 > 60], key=lambda s: s.v0)
        if not segs:
            return [(0.0, "Match")]
        out = []
        if segs[0].v0 > 30:
            out.append((0.0, "Pre-match"))
        if len(segs) == 1:
            names = ["Match"]
        elif len(segs) == 2:
            names = ["1st half", "2nd half"]
        else:
            names = ["1st half", "2nd half"] + [f"Part {i}" for i in range(3, len(segs) + 1)]
        for i, sgm in enumerate(segs):
            out.append((sgm.v0 if out else 0.0, names[i]))
            nxt = segs[i + 1].v0 if i + 1 < len(segs) else self.duration
            if nxt - sgm.v1 > 30:
                out.append((sgm.v1, "Half-time" if (i == 0 and len(segs) >= 2) else
                            ("Post-match" if i + 1 == len(segs) else "Break")))
        return out

    def map_time(self, t: float) -> Optional[float]:
        for p in self.pieces():
            if p.v0 <= t < p.v1:
                if p.kind != "src":
                    return None
                return p.a0 + (t - p.v0) * p.tempo
        return None

    def main_segment(self) -> Optional[Segment]:
        if not self.segments:
            return None
        return max(self.segments, key=lambda s: (round(s.v1 - s.v0), -s.v0))

    def headline(self) -> str:
        m = self.main_segment()
        if not m:
            return "No match"
        off = m.offset_at((m.v0 + m.v1) / 2) + self.nudge
        return fmt_offset(off)

    def summary(self) -> str:
        m = self.main_segment()
        if not m:
            return "No match found."
        lines = []
        off = m.offset_at((m.v0 + m.v1) / 2) + self.nudge
        if off >= 0:
            lines.append(f"The 1080p recording started {fmt_offset(off)[1:]} earlier than the 4K one.")
        else:
            lines.append(f"The 1080p recording started {fmt_offset(off)[1:]} later than the 4K one.")
        if len(self.segments) > 1:
            lines.append(f"{len(self.segments)} matched sections found — the gap between them changes "
                         f"(different half-time / ad-break lengths). Each is synced separately.")
        acc = [s.accuracy_ms for s in self.segments if s.accuracy_ms is not None]
        if acc:
            lines.append(f"Measured precision: ±{max(acc):.2f} ms.")
        drift = [s for s in self.segments if abs(s.drift) > 0]
        if drift:
            ppm = max(abs(s.drift) for s in drift) * 1e6
            lines.append(f"Clock drift detected and corrected ({ppm:.0f} ppm).")
        matched = sum(s.v1 - s.v0 for s in self.segments)
        lines.append(f"Matched {matched / max(self.duration, 1e-9) * 100:.0f}% of the 4K timeline.")
        return "\n".join(lines)


def _smooth(x: np.ndarray, k: int) -> np.ndarray:
    if k <= 1 or len(x) < k:
        return x
    cs = np.concatenate([[0.0], np.cumsum(x, dtype=np.float64)])
    half = k // 2
    idx = np.arange(len(x))
    lo = np.clip(idx - half, 0, len(x))
    hi = np.clip(idx + half + 1, 0, len(x))
    return ((cs[hi] - cs[lo]) / (hi - lo)).astype(np.float32)


def _frame_sim(A, R, f0, f1, lag):
    idx = np.arange(f0, f1)
    j = idx + lag
    ok = (j >= 0) & (j < len(R))
    s = np.zeros(len(idx), np.float32)
    if ok.any():
        s[ok] = (A[idx[ok]] * R[j[ok]]).mean(1)
    return _smooth(s, int(0.5 * FPS) + 1)


def _three_state(s1: np.ndarray, s2: np.ndarray, theta: float):
    """state1 on [0,i), gap on [i,j), state2 on [j,n). Returns (i, j) maximising fit."""
    n = len(s1)
    P1 = np.concatenate([[0.0], np.cumsum(s1, dtype=np.float64)])
    P2 = np.concatenate([[0.0], np.cumsum(s2, dtype=np.float64)])
    ar = np.arange(n + 1)
    f = P1 - theta * ar
    run = np.maximum.accumulate(f)
    arg = np.maximum.accumulate(np.where(f >= run, ar, 0))
    g = theta * ar + (P2[n] - P2)
    tot = run + g
    j = int(np.argmax(tot))
    return int(arg[j]), j


def _gcc_phat(va: np.ndarray, sa: np.ndarray, t: float, off: float, half=5.0, search=0.06):
    L = int(2 * half * SR)
    M = int(search * SR)
    i0 = int(round((t - half) * SR))
    j0 = i0 + int(round(off * SR)) - M
    if i0 < 0 or i0 + L > len(va) or j0 < 0 or j0 + L + 2 * M > len(sa):
        return None
    x = va[i0:i0 + L].astype(np.float64)
    y = sa[j0:j0 + L + 2 * M].astype(np.float64)
    x -= x.mean()
    y -= y.mean()
    if x.std() < 30 or y.std() < 30:
        return None
    n = _np2(2 * L + 2 * M)
    X = np.fft.rfft(x * np.hanning(L), n)
    Y = np.fft.rfft(y, n)
    Rx = np.conj(X) * Y
    Rx /= np.abs(Rx) + 1e-12
    fr = np.fft.rfftfreq(n, 1.0 / SR)
    Rx[(fr < 100) | (fr > 3800)] = 0
    r = np.fft.irfft(Rx, n)
    seg = r[:2 * M + 1]
    k = int(np.argmax(seg))
    if k == 0 or k == 2 * M:
        return None
    noise = float(np.std(np.concatenate([r[2 * M + 50: n // 2]]))) + 1e-12
    q = float(seg[k]) / noise
    y1, y2, y3 = seg[k - 1], seg[k], seg[k + 1]
    den = y1 - 2 * y2 + y3
    frac = 0.5 * (y1 - y3) / den if den != 0 else 0.0
    frac = float(np.clip(frac, -0.5, 0.5))
    return (j0 + k + frac - i0) / SR, q


class Analyzer:
    def __init__(self, tools: Tools, video: MediaInfo, video_track: int, src: MediaInfo, src_track: int,
                 max_offset_s: float = 1200.0, smart: bool = True, fill_mode: str = "original",
                 picture: bool = False):
        self.tools = tools
        self.video, self.vt = video, video_track
        self.src, self.st = src, src_track
        self.max_offset_s = max_offset_s
        self.smart = smart
        self.fill_mode = fill_mode
        self.picture = picture

    def run(self, progress: ProgressFn, cancel: threading.Event) -> SyncResult:
        t_start = time.time()
        _raw_progress = progress

        def progress(f, msg):    # noqa: F811 - stage shares follow real time (reading the files dominates)
            f = float(np.interp(f, [0.0, 0.45, 0.55, 0.88, 0.96, 1.0], [0.0, 0.80, 0.86, 0.95, 0.99, 1.0]))
            _raw_progress(f, msg)
        prog = {"v": 0.0, "s": 0.0, "p": 0.0}
        lock = threading.Lock()
        wv = max(self.video.duration, 1.0)
        ws = max(self.src.duration, 1.0)

        wp = wv if self.picture else 0.0
        msg0 = ("Listening to both audio tracks and watching the picture…" if self.picture
                else "Listening to both audio tracks…")

        def upd(key, val):
            with lock:
                prog[key] = val
                tot = (prog["v"] * wv + prog["s"] * ws + prog["p"] * wp) / (wv + ws + wp)
            progress(0.45 * tot, msg0)

        results = {}
        errors = []
        cancel_local = threading.Event()

        class _Either:
            def is_set(self_inner):
                return cancel.is_set() or cancel_local.is_set()

        either = _Either()

        def job2(key, info, track):
            try:
                results[key] = decode_analysis_audio(self.tools, info, track, lambda p: upd(key, p), either)
            except BaseException as e:  # noqa
                errors.append(e)
                cancel_local.set()

        clean_old_caches()
        cdir = tempfile.mkdtemp(prefix="job_", dir=cache_root())
        cache = {"v": os.path.join(cdir, "video_audio.flac"), "s": os.path.join(cdir, "src_audio.flac")}

        def job2(key, info, track):    # noqa: F811
            try:
                results[key] = decode_analysis_audio(self.tools, info, track, lambda p: upd(key, p), either,
                                                     cache_path=cache[key])
            except BaseException as e:  # noqa
                errors.append(e)
                cancel_local.set()

        pic_box = {}

        def pic_job():
            try:
                pic_box["pic"] = scan_picture(self.tools, self.video, lambda p: upd("p", p), either)
            except Cancelled:
                pass
            except Exception as e:  # noqa - the picture part is a bonus, never fatal
                pic_box["err"] = str(e)

        th = [threading.Thread(target=job2, args=("v", self.video, self.vt), daemon=True),
              threading.Thread(target=job2, args=("s", self.src, self.st), daemon=True),
              ] + ([threading.Thread(target=pic_job, daemon=True)] if self.picture else [])
        for t in th:
            t.start()
        for t in th:
            t.join()
        if cancel.is_set():
            raise Cancelled()
        real = [e for e in errors if not isinstance(e, Cancelled)]
        if real:
            raise real[0]
        if errors:
            raise errors[0]
        va, sa = results["v"], results["s"]

        progress(0.46, "Building audio fingerprints…")
        A = compute_features(va, lambda p: progress(0.46 + 0.04 * p, "Building audio fingerprints…"))
        if cancel.is_set():
            raise Cancelled()
        R = compute_features(sa, lambda p: progress(0.50 + 0.04 * p, "Building audio fingerprints…"))
        if len(A) < 5 * FPS or len(R) < 5 * FPS:
            raise SyncError("The audio is too short to analyse (need at least 5 seconds).")

        duration = self.video.duration - self.video.audio_offset(self.vt) if self.video.duration else len(va) / SR
        duration = max(duration, 1.0)

        W = int(min(WIN_S * FPS, len(A), len(R) - 1))
        step = int(STEP_S * FPS) if W >= WIN_S * FPS else max(1, W // 2)
        starts = list(range(0, max(1, len(A) - W + 1), step))
        if starts[-1] + W < len(A) - step // 3:
            starts.append(len(A) - W)
        min_energy = 0.04 * W * NB
        full_range = len(A) + len(R)

        def scan(maxlag: int, p0: float, p1: float) -> List[Checkpoint]:
            m = _Matcher(A, R, W, maxlag)
            cps: List[Checkpoint] = []
            prev: Optional[int] = None
            misses = 0
            for i, w0 in enumerate(starts):
                if cancel.is_set():
                    raise Cancelled()
                progress(p0 + (p1 - p0) * i / len(starts), f"Matching the timeline… {fmt_time((w0 + W / 2) / FPS)}")
                tc = (w0 + W / 2) / FPS
                if m.win_energy(w0) < min_energy:
                    cps.append(Checkpoint(tc, 0.0, 0.0, 0.0, False))
                    continue
                res = None
                r = None
                if prev is not None:
                    r = m.search(w0, prev, int(8 * FPS))
                    if r and r.score >= 0.10 and r.prom >= 5.0:
                        res = r
                # long stretches with no match (studio, ads, other half-time show): a wide search on
                # every 2nd checkpoint is enough to notice when the match comes back
                if res is None and not (misses >= 3 and misses % 2 == 1):
                    rf = m.search(w0, None)
                    if rf and rf.score >= 0.12 and rf.prom >= 7.0:
                        res = rf
                    r = rf or r
                if res is not None:
                    if misses >= 3 and cps and not cps[-1].ok:      # look back at the skipped checkpoint
                        wb = w0 - step
                        if wb >= 0 and m.win_energy(wb) >= min_energy:
                            rb = m.search(wb, res.lag, int(8 * FPS))
                            if rb and rb.score >= 0.10 and rb.prom >= 5.0:
                                cps[-1] = Checkpoint(cps[-1].t, rb.lag / FPS, rb.score, rb.prom, True)
                    prev = res.lag
                    misses = 0
                    cps.append(Checkpoint(tc, res.lag / FPS, res.score, res.prom, True))
                else:
                    misses += 1
                    cps.append(Checkpoint(tc, (r.lag / FPS) if r else 0.0, r.score if r else 0.0,
                                          r.prom if r else 0.0, False))
            return cps

        def enough(cps: List[Checkpoint]) -> bool:
            n_ok = sum(c.ok for c in cps)
            n_e = sum(1 for c in cps if c.score > 0 or c.ok)
            return n_ok >= 3 and n_ok >= 0.08 * max(1, n_e)

        maxlag = int(min(self.max_offset_s * FPS, full_range)) if self.max_offset_s > 0 else full_range
        cps = scan(maxlag, 0.55, 0.88 if maxlag >= full_range else 0.72)
        if not enough(cps) and maxlag < full_range:
            # the recordings may be further apart than the limit: search the whole files
            cps = scan(full_range, 0.72, 0.88)
        if not enough(cps):
            raise SyncError("Couldn't find enough matching sound between the two videos.\n\n"
                            "Check that both files are the same match and that the right audio tracks are "
                            "chosen (the commentary track of the 1080p, the main track of the 4K).")

        progress(0.88, "Locating half-time and break edges…")
        groups: List[List[Checkpoint]] = []
        for c in cps:
            if not c.ok:
                continue
            if groups and abs(c.offset - groups[-1][-1].offset) <= 0.08:
                groups[-1].append(c)
            else:
                groups.append([c])
        groups = [g for g in groups if len(g) >= 2]      # a lone checkpoint is never trusted
        merged: List[List[Checkpoint]] = []
        for g in groups:
            if merged and abs(np.median([c.offset for c in g]) - np.median([c.offset for c in merged[-1]])) <= 0.08:
                merged[-1].extend(g)
            else:
                merged.append(g)
        groups = merged
        if not groups:
            raise SyncError("Couldn't find enough matching sound between the two videos.\n\n"
                            "Check that both files are the same match and that the right audio tracks are chosen.")
        # short islands far from their neighbours' offsets are replays / highlights shown at another time,
        # not the live match: drop them (the fill mode covers those seconds)
        if len(groups) > 1:
            main_len = max(len(g) for g in groups)
            kept = []
            for i, g in enumerate(groups):
                span = g[-1].t - g[0].t + WIN_S
                off = float(np.median([c.offset for c in g]))
                others = [float(np.median([c.offset for c in h])) for j, h in enumerate(groups)
                          if j != i and len(h) >= 4]
                if span < 90 and len(g) < main_len and others and min(abs(off - o) for o in others) > 30:
                    continue
                kept.append(g)
            groups = kept or groups
        for c in cps:   # flag checkpoints that ended up in dropped groups
            if c.ok and not any(c in g for g in groups):
                c.ok = False

        if not self.smart:
            groups = [max(groups, key=len)]

        Ta = len(A)
        half_w = W // 2
        segs: List[Segment] = []
        for g in groups:
            segs.append(Segment(v0=g[0].t - WIN_S / 2, v1=g[-1].t + WIN_S / 2,
                                offset=float(np.median([c.offset for c in g])), tref=0.0,
                                score=float(np.median([c.score for c in g])), points=len(g)))

        # 1) precise refinement + drift inside the confirmed core of every section
        for k, (s, g) in enumerate(zip(segs, groups)):
            if cancel.is_set():
                raise Cancelled()
            progress(0.88 + 0.08 * k / len(segs), "Refining to sub-millisecond precision…")
            cand = list(g)
            if len(cand) > 15:
                idx = np.linspace(0, len(cand) - 1, 15).round().astype(int)
                cand = [cand[i] for i in idx]
            pts = []
            for c in cand:
                r = _gcc_phat(va, sa, c.t, c.offset)
                if r and r[1] >= 8.0:
                    pts.append((c.t, r[0]))
            s.tref = float(np.mean([c.t for c in g]))
            if not pts:
                continue
            ts = np.array([p[0] for p in pts])
            os_ = np.array([p[1] for p in pts])
            s.tref = float(ts.mean())
            keep = np.ones(len(ts), bool)
            k1, b1 = 0.0, float(np.median(os_))
            for _ in range(4):
                tk, ok_ = ts[keep], os_[keep]
                if len(tk) >= 4 and tk.max() - tk.min() >= 60:
                    k1, b1 = np.polyfit(tk - s.tref, ok_, 1)
                else:
                    k1, b1 = 0.0, float(np.median(ok_))
                res = os_ - (b1 + k1 * (ts - s.tref))
                mad = float(np.median(np.abs(res[keep]))) * 1.4826
                new_keep = np.abs(res) < max(0.0015, 3 * mad)
                if new_keep.sum() < max(1, len(ts) // 2) or (new_keep == keep).all():
                    break
                keep = new_keep
            span = s.v1 - s.v0
            if abs(k1) * span >= 0.002 and abs(k1) < 1e-3:
                s.drift, s.offset = float(k1), float(b1)
            else:
                s.drift = 0.0
                s.offset = float(np.median(os_[keep]))
                res = os_ - s.offset
            r_ok = res[keep]
            s.accuracy_ms = max(0.06, float(np.std(r_ok)) * 1000) if len(r_ok) > 1 else None
            s.points = int(keep.sum())
            s.refined = True

        # 2) exact edges of every section (start of match, half-time, ad breaks, end)
        progress(0.96, "Locating half-time and break edges…")

        def sim_at(seg: Segment, f0: int, f1: int) -> np.ndarray:
            t_mid = (f0 + f1) / 2 / FPS
            lag = int(round(seg.offset_at(t_mid) * FPS))
            sims = [_frame_sim(A, R, f0, f1, lag + d) for d in (-1, 0, 1)]
            return np.maximum.reduce(sims)

        bounds = [[int(g[0].t * FPS) - half_w, int(g[-1].t * FPS) + half_w] for g in groups]
        if self.smart:
            th0 = max(0.03, 0.35 * segs[0].score)
            f0, f1 = 0, min(Ta, int(groups[0][0].t * FPS) + half_w)
            if f1 - f0 > 10:
                s2 = sim_at(segs[0], f0, f1)
                _, j = _three_state(np.full(len(s2), th0, np.float32), s2, th0)
                bounds[0][0] = f0 + j
            else:
                bounds[0][0] = 0
            for k in range(len(groups) - 1):
                f0 = max(0, int(groups[k][-1].t * FPS) - half_w)
                f1 = min(Ta, int(groups[k + 1][0].t * FPS) + half_w)
                th = max(0.03, 0.35 * min(segs[k].score, segs[k + 1].score))
                i, j = _three_state(sim_at(segs[k], f0, f1), sim_at(segs[k + 1], f0, f1), th)
                bounds[k][1] = f0 + i
                bounds[k + 1][0] = f0 + j
            thN = max(0.03, 0.35 * segs[-1].score)
            f0, f1 = max(0, int(groups[-1][-1].t * FPS) - half_w), Ta
            if f1 - f0 > 10:
                s1 = sim_at(segs[-1], f0, f1)
                i, _ = _three_state(s1, np.full(len(s1), thN, np.float32), thN)
                bounds[-1][1] = f0 + i
        else:
            bounds = [[0, Ta]]
        for s, (b0, b1) in zip(segs, bounds):
            s.v0 = max(0.0, b0 / FPS)
            s.v1 = min(duration, b1 / FPS) if b1 < Ta else duration
        if not self.smart:
            segs[0].v0, segs[0].v1 = 0.0, duration
        segs = [s for s in segs if s.v1 - s.v0 > 1.0]
        if not segs:
            raise SyncError("Matching sections were too short to use.")

        # loudness of the two tracks over the matched sections (for "match loudness")
        ev = es_ = 0.0
        for sg in segs:
            for tt in np.linspace(sg.v0 + 2, max(sg.v0 + 2, sg.v1 - 6), 12):
                a = tt + sg.offset_at(tt)
                i0, j0 = int(tt * SR), int(a * SR)
                if i0 < 0 or j0 < 0 or i0 + 4 * SR > len(va) or j0 + 4 * SR > len(sa):
                    continue
                ev += float(np.mean(va[i0:i0 + 4 * SR].astype(np.float64) ** 2))
                es_ += float(np.mean(sa[j0:j0 + 4 * SR].astype(np.float64) ** 2))
        gain = 10 * math.log10(ev / es_) if ev > 0 and es_ > 0 else 0.0
        phases, ads, note = [], [], ""
        pic = pic_box.get("pic")
        d0 = self.video.audio_offset(self.vt)
        if not self.picture:
            pass
        elif pic is not None:
            progress(0.99, "Finding kick-off and half-time…")
            try:
                ph, ad, note = analyze_picture(pic)
                phases = [(a - d0, b - d0, lab) for a, b, lab in ph]
                ads = [(a - d0, b - d0, sure) for a, b, sure in ad] if ADS_ENABLED else []
            except Exception as e:  # noqa
                note = f"Picture analysis failed: {e}"
        else:
            note = "Picture analysis unavailable" + (f": {pic_box['err']}" if pic_box.get("err") else ".")
        progress(1.0, "Done")
        return SyncResult(duration=duration, segments=segs, checkpoints=cps, fill_mode=self.fill_mode,
                          src_duration=len(sa) / SR, elapsed=time.time() - t_start,
                          loudness_gain_db=float(np.clip(gain, -15.0, 6.0)), phases=phases, ads=ads,
                          picture_note=note,
                          cache_video=cache["v"] if os.path.isfile(cache["v"]) else "",
                          cache_src=cache["s"] if os.path.isfile(cache["s"]) else "")


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def _run_ffmpeg(tools: Tools, args: List[str], out_path: str, total_s: float,
                progress: Callable[[float], None], cancel: threading.Event):
    cmd = [tools.ffmpeg, "-nostdin", "-hide_banner", "-y", "-loglevel", "error", *args,
           "-progress", "pipe:1", "-nostats", out_path]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_popen_kwargs())
    err: list = []
    th = threading.Thread(target=_drain, args=(p.stderr, err), daemon=True)
    th.start()
    try:
        for raw in iter(p.stdout.readline, b""):
            if cancel.is_set():
                raise Cancelled()
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    us = int(line.split("=", 1)[1])
                    progress(min(1.0, max(0.0, us / 1e6 / max(total_s, 1e-6))))
                except ValueError:
                    pass
            elif line == "progress=end":
                progress(1.0)
    except BaseException:
        p.kill()
        p.wait()
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise
    p.wait()
    th.join(timeout=2)
    if p.returncode != 0:
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise SyncError("FFmpeg failed:\n" + "\n".join(err[-12:]))


AUDIO_CODECS = {
    "aac": ("AAC (best compatibility)", ["-c:a", "aac", "-aac_coder", "fast"], lambda ch: "320k" if ch <= 2 else "640k"),
    "ac3": ("Dolby Digital AC-3", ["-c:a", "ac3"], lambda ch: "448k" if ch <= 2 else "640k"),
    "flac": ("FLAC (lossless)", ["-c:a", "flac"], None),
}


def build_audio_graph(result: SyncResult, src_track: int, vid_track: int, layout: str,
                      shift: float, src_in: int = 1, vid_in: int = 0, gain_db: float = 0.0,
                      shift_as_silence: bool = False) -> str:
    """FFmpeg filter graph that builds the synced track sample-accurately.
    The result is on the 4K timeline; `shift` = where the 4K audio starts in its file."""
    pieces = [p for p in result.pieces() if p.v1 - p.v0 > 0]
    src_total = int(result.src_duration * OUT_SR) if result.src_duration else 1 << 62
    B = [int(round(p.v0 * OUT_SR)) for p in pieces] + [int(round(pieces[-1].v1 * OUT_SR))]
    plan = []
    for i, p in enumerate(pieces):
        nv = B[i + 1] - B[i]
        if nv <= 0:
            continue
        kind = p.kind
        if kind == "src":
            a_end = p.a0 + (p.v1 - p.v0) * p.tempo
            if a_end <= 0 or p.a0 * OUT_SR >= src_total:
                kind = "orig" if result.fill_mode == "original" else "silence"
        plan.append((kind, p, nv, B[i]))
    fmt = f"aformat=sample_fmts=fltp:sample_rates={OUT_SR}:channel_layouts={layout}"
    n_src = sum(1 for k, *_ in plan if k == "src")
    n_org = sum(1 for k, *_ in plan if k == "orig")
    vol = f",volume={gain_db:.2f}dB" if abs(gain_db) >= 0.05 else ""
    lines = []
    if n_src:
        lines.append(f"[{src_in}:a:{src_track}]aresample={OUT_SR},{fmt}{vol},asplit={n_src}" +
                     "".join(f"[s{i}]" for i in range(n_src)))
    if n_org:
        lines.append(f"[{vid_in}:a:{vid_track}]aresample={OUT_SR},{fmt},asplit={n_org}" +
                     "".join(f"[o{i}]" for i in range(n_org)))
    si = oi = 0
    labels = []
    for idx, (kind, p, nv, b0) in enumerate(plan):
        lab = f"[p{idx}]"
        if kind == "src":
            a0, tempo, lead = p.a0, p.tempo, 0
            if a0 < 0:
                lead = int(round(-a0 / tempo * OUT_SR))
                a0 = 0.0
            S = int(round(a0 * OUT_SR))
            E = S + int(math.ceil(nv * tempo)) + 4096
            ch = f"[s{si}]atrim=start_sample={S}:end_sample={E},asetpts=N/SR/TB"
            si += 1
            if abs(tempo - 1.0) > 1e-8:
                # sample-accurate speed change (atempo is not precise near 1.0):
                # relabel the rate, resample, relabel back -> speed = N1 / N2
                n2 = 10_000_000
                n1 = int(round(n2 * tempo))
                ch += f",asetrate={n1},aresample={n2},asetrate={OUT_SR}"
            if lead > 0:
                ch += f",adelay=delays={lead}S:all=1"
            ch += f",apad=whole_len={nv},atrim=end_sample={nv}{lab}"
        elif kind == "orig":
            ch = (f"[o{oi}]atrim=start_sample={b0}:end_sample={b0 + nv + 4096},asetpts=N/SR/TB,"
                  f"apad=whole_len={nv},atrim=end_sample={nv}{lab}")
            oi += 1
        else:
            ch = f"anullsrc=r={OUT_SR}:cl={layout},{fmt},atrim=end_sample={nv}{lab}"
        lines.append(ch)
        labels.append(lab)
    tail = "".join(labels) + f"concat=n={len(labels)}:v=0:a=1"
    if shift > 0.0005:
        if shift_as_silence:   # real leading silence: the track starts at 0 like the video
            tail += f",adelay=delays={int(round(shift * OUT_SR))}S:all=1"
        else:
            tail += f",asetpts=PTS+{shift:.6f}/TB"
    lines.append(tail + "[aout]")
    return ";\n".join(lines)


def _graph_needs_orig(result: SyncResult) -> bool:
    return result.fill_mode == "original" and any(p.kind == "orig" for p in result.pieces())


def write_chapters(result: SyncResult, shift: float, path: str, kind: str = "ffmeta") -> bool:
    ch = result.chapters()
    if not ch:
        return False
    end = result.duration + shift
    with open(path, "w", encoding="utf-8") as f:
        if kind == "ogm":     # mkvmerge simple chapter format
            for i, (t, title) in enumerate(ch, 1):
                tt = max(0.0, t + shift if t > 0 else 0.0)
                h, m, sec = int(tt // 3600), int(tt % 3600 // 60), tt % 60
                f.write(f"CHAPTER{i:02d}={h:02d}:{m:02d}:{sec:06.3f}\nCHAPTER{i:02d}NAME={title}\n")
        else:
            f.write(";FFMETADATA1\n")
            for i, (t, title) in enumerate(ch):
                st = 0.0 if t <= 0 else t + shift
                en = (ch[i + 1][0] + shift) if i + 1 < len(ch) else end
                f.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={int(st * 1000)}\nEND={int(max(en, st + 0.001) * 1000)}\n"
                        f"title={title}\n")
    return True


@dataclass
class ExportOptions:
    mode: str = "video"            # video | audio
    codec: str = "aac"
    keep_original: bool = False
    language: str = "ara"
    track_name: str = ""
    chapters: bool = True
    match_loudness: bool = False
    muxer: str = "auto"            # auto | mkvmerge | ffmpeg
    remove_ads: bool = False
    stadium51: bool = False        # BETA: 4K stadium sound + Arabic commentary in the centre channel
    stadium_voice_db: float = 0.0  # user trim on top of the automatic level
    stadium_crowd_db: float = 0.0
    stadium_isolate: bool = True   # keep only the commentator's voice from the Arabic track (AI)
    verify: bool = True


def find_mkvmerge() -> Optional[str]:
    p = find_tool("mkvmerge")
    if p:
        return p
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                     os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
            c = os.path.join(base, "MKVToolNix", "mkvmerge.exe")
            if os.path.isfile(c):
                return c
    return None


def find_mkvpropedit() -> Optional[str]:
    m = find_mkvmerge()
    if m:
        c = os.path.join(os.path.dirname(m), "mkvpropedit" + (".exe" if os.name == "nt" else ""))
        if os.path.isfile(c):
            return c
    return find_tool("mkvpropedit")


def _run_mkvmerge(mkvmerge: str, args: List[str], progress: Callable[[float], None], cancel: threading.Event,
                  out_path: str):
    cmd = [mkvmerge, "--gui-mode", *args]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **_popen_kwargs())
    tail: list = []
    try:
        for raw in iter(p.stdout.readline, b""):
            if cancel.is_set():
                raise Cancelled()
            line = raw.decode("utf-8", "replace").strip()
            m = re.match(r"#GUI#progress\s+(\d+)%", line)
            if m:
                progress(int(m.group(1)) / 100.0)
            elif line:
                tail.append(line)
                del tail[:-15]
    except BaseException:
        p.kill()
        p.wait()
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise
    rc = p.wait()
    if rc >= 2:          # 1 = finished with warnings
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise SyncError("mkvmerge failed:\n" + "\n".join(tail[-10:]))


def _mkv_track_ids(mkvmerge: str, path: str) -> dict:
    r = subprocess.run([mkvmerge, "-J", path], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120, **_popen_kwargs())
    data = json.loads(r.stdout or "{}")
    ids = {"video": [], "audio": [], "subtitles": []}
    for t in data.get("tracks", []):
        ids.setdefault(t.get("type"), []).append(t.get("id"))
    return ids


def _decode_mono(tools: Tools, path: str, idx: int) -> np.ndarray:
    r = subprocess.run([tools.ffmpeg, "-v", "error", "-copyts", "-i", path, "-map", f"0:a:{idx}", "-af",
                        "aresample=48000:first_pts=0", "-ac", "1", "-f", "f32le", "-"],
                       capture_output=True, timeout=120, **_popen_kwargs())
    return np.frombuffer(r.stdout, np.float32)


def _lag_ms(ref: np.ndarray, x: np.ndarray, at: float = 1.0, half: float = 0.6, search: float = 0.1) -> float:
    """Where does ref[at-half : at+half] appear in x?  >0 = x is late."""
    sr = 48000
    i0, L, M = int((at - half) * sr), int(2 * half * sr), int(search * sr)
    a = ref[i0:i0 + L].astype(np.float64)
    b = x[i0 - M:i0 + L + M].astype(np.float64)
    if len(a) < L or len(b) < L + 2 * M:
        raise SyncError("calibration audio too short")
    n = _np2(len(a) + len(b))
    R = np.conj(np.fft.rfft(a, n)) * np.fft.rfft(b, n)
    R /= np.abs(R) + 1e-12
    r = np.fft.irfft(R, n)[:2 * M + 1]
    k = int(np.argmax(r))
    if 0 < k < 2 * M:
        y1, y2, y3 = r[k - 1], r[k], r[k + 1]
        den = y1 - 2 * y2 + y3
        k = k + (0.5 * (y1 - y3) / den if den else 0.0)
    return (k - M) / sr * 1000.0


_CAL_CACHE: dict = {}


def calibrate_mkvmerge(tools: Tools, mkvmerge: str, codec: str, work: str) -> str:
    """Encoders add a short lead-in (AAC: 1024 samples). How mkvmerge carries it over differs between
    versions, so measure it once with a 3-second test signal and return the --sync value to use."""
    if codec in _CAL_CACHE:
        return _CAL_CACHE[codec]
    ref = os.path.join(work, "cal_ref.mka")
    enc = os.path.join(work, "cal_enc.mka")
    out = os.path.join(work, "cal_out.mkv")
    q = dict(capture_output=True, timeout=120, **_popen_kwargs())
    subprocess.run([tools.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i",
                    "anoisesrc=d=3:c=pink:r=48000:a=0.4:s=11", "-c:a", "flac", ref], **q)
    _l, cargs, br = AUDIO_CODECS[codec]
    subprocess.run([tools.ffmpeg, "-v", "error", "-y", "-i", ref, *cargs, *(["-b:a", br(6)] if br else []),
                    "-f", "matroska", enc], **q)

    def measure(sync: Optional[str]) -> float:
        args = [mkvmerge, "-q", "-o", out, ref]
        if sync is not None:
            args += ["--sync", f"0:{sync}"]
        args += [enc]
        rc = subprocess.run(args, **q).returncode
        if rc >= 2:
            raise SyncError("mkvmerge calibration failed")
        return _lag_ms(_decode_mono(tools, out, 0), _decode_mono(tools, out, 1))

    lag = measure(None)
    best = "0"
    if abs(lag) > 0.25:
        frac = f"{-lag:.3f}"
        try:
            res = measure(frac)
            best = frac if abs(res) < abs(lag) else "0"
            if abs(res) > 1.0:   # fractional value not honoured -> whole milliseconds
                whole = str(int(round(-lag)))
                if abs(measure(whole)) < abs(res):
                    best = whole
        except SyncError:
            best = str(int(round(-lag)))
    _CAL_CACHE[codec] = best
    return best


# --------------------------------------------------------------------------
# Arabic Stadium 5.1 (BETA)
# --------------------------------------------------------------------------
LAYOUT_CHANNELS = {
    "5.1": ["FL", "FR", "FC", "LFE", "BL", "BR"],
    "5.1(side)": ["FL", "FR", "FC", "LFE", "SL", "SR"],
    "7.1": ["FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"],
    "7.1(wide)": ["FL", "FR", "FC", "LFE", "BL", "BR", "FLC", "FRC"],
    "7.1(wide-side)": ["FL", "FR", "FC", "LFE", "FLC", "FRC", "SL", "SR"],
}


def stadium_supported(video: MediaInfo, vt: int) -> tuple:
    if not video.audio:
        return False, "The 4K video has no audio."
    t = video.audio[min(vt, len(video.audio) - 1)]
    lay = t.ffmpeg_layout()
    if t.channels < 6 or lay not in LAYOUT_CHANNELS:
        return False, (f"The 4K audio is {lay or str(t.channels) + ' channels'} — Arabic Stadium 5.1 needs a 5.1 or "
                       f"7.1 source.")
    return True, lay


def _decode_window(tools: Tools, path: str, t: float, dur: float, pan: str, nch: int) -> np.ndarray:
    r = subprocess.run([tools.ffmpeg, "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-t", f"{dur:.3f}", "-i", path,
                        "-af", f"pan={pan},aresample=8000", "-f", "f32le", "-"],
                       capture_output=True, timeout=120, **_popen_kwargs())
    x = np.frombuffer(r.stdout, np.float32)
    return x[: len(x) // nch * nch].reshape(-1, nch)


def _speech_env(x: np.ndarray) -> np.ndarray:
    sr = 8000
    f = np.fft.rfft(x)
    fr = np.fft.rfftfreq(len(x), 1 / sr)
    f[(fr < 300) | (fr > 3400)] = 0
    y = np.abs(np.fft.irfft(f, len(x)))
    k = int(0.05 * sr)
    y = np.convolve(y, np.ones(k) / k, "same")[::80]
    return y - y.mean()


def check_centre(tools: Tools, video: MediaInfo, vt: int, result: SyncResult) -> dict:
    """Safety check for the 5.1 mix: is the 4K commentary only in the centre channel?  Also measures
    the level the Arabic commentator needs to sit where the original commentator was."""
    ok, lay = stadium_supported(video, vt)
    if not ok:
        return {"ok": False, "level": "unsupported", "message": lay}
    if not result.cache_video or not result.cache_src:
        return {"ok": False, "level": "unsupported", "message": "Run the analysis again first."}
    srcs = sorted([p for p in result.pieces() if p.kind == "src" and p.v1 - p.v0 > 120], key=lambda p: p.v0)
    if not srcs:
        return {"ok": False, "level": "unsupported", "message": "Not enough matched audio to check."}
    times = []
    for p in srcs:
        times += list(np.linspace(p.v0 + 30, p.v1 - 60, 4))
    times = times[:8]
    bleed, fc_rms, ar_rms, side_rms = [], [], [], []
    for t in times:
        x = _decode_window(tools, result.cache_video, t, 20, "3c|c0=FC|c1=FL|c2=FR", 3)
        a = result.map_time(t)
        if a is None or len(x) < 8000 * 10:
            continue
        y = _decode_window(tools, result.cache_src, a, 20, "mono|c0=0.5*c0+0.5*c1", 1)
        if len(y) < 8000 * 10:
            continue
        fc, fl, frr = x[:, 0], x[:, 1], x[:, 2]
        e_c, e_l, e_r = _speech_env(fc), _speech_env(fl), _speech_env(frr)
        cl = float(np.corrcoef(e_c, e_l)[0, 1]) if e_l.std() > 0 else 0.0
        cr = float(np.corrcoef(e_c, e_r)[0, 1]) if e_r.std() > 0 else 0.0
        bleed.append(max(cl, cr))
        fc_rms.append(float(np.sqrt(np.mean(fc ** 2))))
        side_rms.append(float(np.sqrt(np.mean(fl ** 2) + np.mean(frr ** 2))))
        ar_rms.append(float(np.sqrt(np.mean(y[:, 0] ** 2))))
    if not bleed:
        return {"ok": False, "level": "unsupported", "message": "Couldn't read the 4K audio for the check."}
    b = float(np.median(bleed))
    fc = float(np.median(fc_rms)) + 1e-9
    ar = float(np.median(ar_rms)) + 1e-9
    voice_gain = float(np.clip(20 * math.log10(fc / ar), -12, 12))
    if fc < 1e-4:
        return {"ok": False, "level": "bad", "bleed": b, "voice_gain_db": 0.0,
                "message": "The 4K centre channel is silent — there's no commentary to replace."}
    if b > 0.55:
        return {"ok": False, "level": "warn", "bleed": b, "voice_gain_db": voice_gain,
                "message": f"The English commentary also leaks into the left/right speakers (match {b:.0%}). "
                           f"The mix would still contain some English — not recommended for this video."}
    return {"ok": True, "level": "good", "bleed": b, "voice_gain_db": voice_gain,
            "message": f"English commentary is in the centre channel only (leak {b:.0%}) — safe to replace. "
                       f"Arabic level set to {voice_gain:+.1f} dB to match the original commentator."}


def build_voice_graph(result: SyncResult) -> str:
    """[0] = 1080p audio (cache).  [aout] = the synced Arabic track as mono on the 4K timeline (silence
    where it doesn't match), for the voice isolation."""
    import dataclasses
    silent = dataclasses.replace(result, fill_mode="silence")
    ar = build_audio_graph(silent, 0, 0, "stereo", 0.0, src_in=0, vid_in=0, gain_db=0.0).replace("[aout]", "[ar]")
    return ar + f";\n[ar]pan=mono|c0=0.5*c0+0.5*c1,aresample={OUT_SR},aformat=sample_fmts=flt[aout]"


def build_stadium_graph(result: SyncResult, layout: str, voice_db: float, crowd_db: float, shift: float,
                        voice_in: Optional[int] = None, centre_fill_db: float = -9.0) -> str:
    """[0] = 4K multichannel audio (cache), [1] = 1080p audio (cache), [voice_in] = isolated commentator
    voice (mono, 4K timeline) when available.  Output [aout] = 5.1."""
    chans = LAYOUT_CHANNELS[layout]
    import dataclasses
    spans = [(p.v0, p.v1) for p in result.pieces() if p.kind == "src"]
    en = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in spans) or "0"
    if voice_in is not None:
        lines = [f"[{voice_in}:a:0]aresample={OUT_SR},highpass=f=70,volume={voice_db:.2f}dB[voice]"]
    else:
        silent = dataclasses.replace(result, fill_mode="silence")
        ar = build_audio_graph(silent, 0, 0, "stereo", 0.0, src_in=1, vid_in=0, gain_db=0.0).replace("[aout]", "[ar]")
        lines = [ar, f"[ar]pan=mono|c0=0.5*c0+0.5*c1,highpass=f=90,volume={voice_db:.2f}dB[voice]"]
    lines.append(f"[0:a:0]aresample={OUT_SR},aformat=sample_fmts=fltp:channel_layouts={layout},"
                 f"channelsplit=channel_layout={layout}" + "".join(f"[c{c}]" for c in chans))
    fill = voice_in is not None and "FL" in chans and "FR" in chans
    outs = []
    for c in chans:
        if c == "FC":
            lines.append(f"[cFC]volume=0:enable='{en}'[fcm]")
            if fill:
                # the English centre is muted: fill the centre with the 4K stadium (left+right) so the
                # stadium sound stays full instead of leaving a hole in the middle
                lines.append(f"[fl2][fr2]amix=inputs=2:normalize=0,volume={centre_fill_db + crowd_db:.2f}dB,"
                             f"volume=0:enable='not({en})'[cfill]")
                lines.append("[fcm][cfill][voice]amix=inputs=3:normalize=0:duration=first[oFC]")
            else:
                lines.append("[fcm][voice]amix=inputs=2:normalize=0:duration=first[oFC]")
        elif fill and c in ("FL", "FR"):
            lines.append(f"[c{c}]asplit=2[{c.lower()}1][{c.lower()}2]")
            lines.append(f"[{c.lower()}1]volume={crowd_db:.2f}dB:enable='{en}'[o{c}]")
        else:
            lines.append(f"[c{c}]volume={crowd_db:.2f}dB:enable='{en}'[o{c}]")
        outs.append(f"[o{c}]")
    tail = "".join(outs) + f"join=inputs={len(chans)}:channel_layout={layout}"
    if len(chans) > 6:
        tail += ",aformat=channel_layouts=5.1(side)"
    tail += ",alimiter=limit=0.97:level=0:latency=1"
    if shift > 0.0005:
        tail += f",adelay=delays={int(round(shift * OUT_SR))}S:all=1"
    lines.append(tail + "[aout]")
    return ";\n".join(lines)


def check_echo(tools: Tools, path: str, track_idx: int, result: SyncResult, shift: float) -> List[float]:
    """Inside the finished 5.1 track the 4K crowd (left/right) and the Arabic crowd (centre) must line
    up.  Returns the worst offset in ms between them over a few windows."""
    srcs = [p for p in result.pieces() if p.kind == "src" and p.v1 - p.v0 > 120]
    lags = []
    for p in srcs[:3]:
        t = (p.v0 + p.v1) / 2 + shift
        r = subprocess.run([tools.ffmpeg, "-v", "error", "-ss", f"{t:.3f}", "-t", "8", "-i", path,
                            "-map", f"0:a:{track_idx}", "-af", "pan=2c|c0=FC|c1=FL+FR,aresample=48000",
                            "-f", "f32le", "-"], capture_output=True, timeout=180, **_popen_kwargs())
        x = np.frombuffer(r.stdout, np.float32)
        if len(x) < 2 * 48000 * 6:
            continue
        x = x[: len(x) // 2 * 2].reshape(-1, 2)
        try:
            lags.append(_lag_ms(x[:, 1], x[:, 0], at=3.0, half=2.0, search=0.05))
        except SyncError:
            continue
    return lags


# --------------------------------------------------------------------------
# disk space
# --------------------------------------------------------------------------
def estimate_export_bytes(video: MediaInfo, result: SyncResult, opts: "ExportOptions") -> int:
    dur = result.duration
    abytes = int(dur * 320_000 / 8) + int(dur * 640_000 / 8 if opts.stadium51 else 0)
    if opts.codec == "flac":
        abytes = int(dur * 48000 * 2 * 2 * 0.6)
    if opts.mode == "audio":
        return int(abytes * 1.2) + 50_000_000
    vbytes = video.size or 0
    if opts.remove_ads and result.ads and video.duration:
        cut = sum(b - a for a, b, _s in result.ads)
        vbytes = int(vbytes * max(0.0, 1 - cut / video.duration))
    return int((vbytes + abytes * 2) * 1.03) + 200_000_000


def disk_check(out_path: str, need: int) -> tuple:
    d = os.path.dirname(os.path.abspath(out_path)) or "."
    try:
        free = shutil.disk_usage(d).free
    except OSError:
        return True, -1, need
    return free >= need, free, need


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit in ("GB", "TB") else f"{n:.0f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


# --------------------------------------------------------------------------
# export
# --------------------------------------------------------------------------
def _ts(t: float) -> str:
    t = max(0.0, t)
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def _keyframes_between(tools, path: str, a: float, b: float) -> List[float]:
    """Video keyframe times (file time) in [a, b], read from packet flags (fast, no decoding)."""
    try:
        r = subprocess.run([tools.ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals",
                            f"{max(0.0, a - 1):.3f}%{b + 1:.3f}", "-show_entries", "packet=pts_time,flags",
                            "-of", "csv=p=0", path], capture_output=True, text=True, timeout=120,
                           **_popen_kwargs())
        out = []
        for line in r.stdout.splitlines():
            parts = line.strip().split(",")
            if len(parts) >= 2 and "K" in parts[1]:
                try:
                    t = float(parts[0])
                except ValueError:
                    continue
                if a <= t <= b:
                    out.append(t)
        return sorted(out)
    except Exception:
        return []


def _keep_ranges(result: SyncResult, shift: float, total: float, margin: float = 3.0,
                 tools=None, path: Optional[str] = None):
    """File-time ranges to keep when ads are removed.  mkvmerge can only start a part on a keyframe,
    so each part restarts on the last keyframe inside the ad: a little ad may remain, but never a
    second of the match is lost.  An ad with no keyframe inside it is kept."""
    ads = sorted((a + shift, b + shift) for a, b, _s in result.ads)
    keep, t = [], 0.0
    for a, b in ads:
        b2 = b - margin
        if b2 - a < 5:
            continue
        start = b2
        if tools is not None and path:
            kf = [k for k in _keyframes_between(tools, path, a + 0.5, b2) if k > t]
            if not kf:
                continue
            start = kf[-1]
        if a > t:
            keep.append((t, a))
        t = start
    keep.append((t, total))
    return keep


def _shift_chapters_for_cuts(chapters: List[tuple], keep: List[tuple], shift: float) -> List[tuple]:
    out = []
    for t, title in chapters:
        ft = (t + shift) if t > 0 else 0.0
        pos = 0.0
        for a, b in keep:
            if ft < a:
                break
            if ft <= b:
                pos += ft - a
                break
            pos += b - a
        else:
            continue
        if title == "Ad break":
            continue
        if not out or abs(pos - out[-1][0]) > 1:
            out.append((pos, title))
    return out


def export(tools: Tools, video: MediaInfo, vt: int, src: MediaInfo, st: int, result: SyncResult,
           out_path: str, opts: Optional[ExportOptions] = None,
           progress: Optional[ProgressFn] = None, cancel: Optional[threading.Event] = None,
           **legacy):
    """1) build the synced track(s) from the small lossless audio copies made during analysis,
    2) merge with the untouched 4K video - mkvmerge for MKV (fast, keeps HDR/Dolby Vision intact),
    FFmpeg for MP4.  mode="audio" stops after step 1."""
    opts = opts or ExportOptions(codec=legacy.get("codec", "aac"), keep_original=legacy.get("keep_original", False))
    progress = progress or (lambda f, m: None)
    cancel = cancel or threading.Event()
    low = out_path.lower()
    is_mp4 = low.endswith((".mp4", ".m4v", ".mov"))
    audio_only = opts.mode == "audio"
    if is_mp4 and opts.codec == "flac":
        raise SyncError("FLAC audio needs MKV output. Choose MKV or another audio format.")
    track = src.audio[st]
    layout = track.ffmpeg_layout()
    shift = video.audio_offset(vt)
    gain = result.loudness_gain_db if opts.match_loudness else 0.0
    lang = opts.language or "und"
    tname = opts.track_name or language_name(lang)
    mkvmerge = find_mkvmerge() if opts.muxer in ("auto", "mkvmerge") else None
    use_mkv = (not audio_only) and low.endswith(".mkv") and bool(mkvmerge)
    if opts.remove_ads and result.ads and not use_mkv and not audio_only:
        raise SyncError("Removing ads needs MKV output with MKVToolNix.")
    remove_ads = opts.remove_ads and bool(result.ads) and use_mkv

    # inputs: the lossless copies from the analysis, or the original files as a fallback
    v_in = (result.cache_video, 0) if result.cache_video and os.path.isfile(result.cache_video) else (video.path, vt)
    s_in = (result.cache_src, 0) if result.cache_src and os.path.isfile(result.cache_src) else (src.path, st)

    st51 = None
    if opts.stadium51:
        ok, lay51 = stadium_supported(video, vt)
        if not ok:
            raise SyncError(lay51)
        if not (result.cache_video and result.cache_src):
            raise SyncError("Arabic Stadium 5.1 needs a fresh analysis (run Analyze & Sync again).")
        chk = check_centre(tools, video, vt, result)
        st51 = (lay51, chk.get("voice_gain_db", 0.0) + opts.stadium_voice_db, opts.stadium_crowd_db)

    out_dir = os.path.dirname(os.path.abspath(out_path))
    work = tempfile.mkdtemp(prefix=".pitchsync_", dir=out_dir if os.access(out_dir, os.W_OK) else None)
    warnings, notes = [], []
    if st51:
        notes.append(chk.get("message", ""))
        if chk.get("level") == "warn":
            warnings.append(chk["message"])
    try:
        total_dur = result.duration + shift
        chap = os.path.join(work, "chapters.txt")
        use_ch = opts.chapters and write_chapters(result, shift, chap, "ffmeta")
        w_audio = 0.9 if audio_only else (0.35 if use_mkv else 0.3)
        tracks = []      # (path, codec_key, title, default)

        def build(graph, inputs, out, codec_key, title, frac0, frac1, msg):
            args = []
            for pth in inputs:
                args += list(pth) if isinstance(pth, (list, tuple)) else ["-i", pth]
            args += [*tools.filter_args(graph, work), "-map", "[aout]", "-map_chapters", "-1"]
            _l, cargs, br = AUDIO_CODECS[codec_key]
            ch = 6 if title.endswith("(BETA)") else track.channels
            args += cargs + (["-b:a", br(ch)] if br else [])
            args += ["-metadata:s:a:0", f"language={lang}", "-metadata:s:a:0", f"title={title}", "-f", "matroska"]
            _run_ffmpeg(tools, args, out, total_dur, lambda f: progress(frac0 + (frac1 - frac0) * f, msg), cancel)

        # ---------------- step 1: synced track(s)
        direct = audio_only or use_mkv          # encode straight to the final format
        enc = opts.codec if direct else "flac"
        n_tracks = 2 if st51 else 1
        span = w_audio / n_tracks
        k = 0
        if st51:
            lay51, vdb, cdb = st51
            p51 = os.path.join(work, "stadium51.mka")
            enc51 = ("ac3" if opts.codec != "flac" else "flac") if direct else "flac"
            ins51 = [v_in[0], s_in[0]]
            voice_in = None
            f_mix = 0.0
            if opts.stadium_isolate:
                try:
                    import voice_isolate as VI
                    if not VI.available():
                        raise RuntimeError("the voice isolation model isn't installed")
                    n_smp = int(round(result.duration * OUT_SR))
                    raw_in = os.path.join(work, "voice_in.f32")
                    raw_out = os.path.join(work, "voice_clean.f32")
                    progress(0.0, "Preparing the commentator voice…")
                    _run_ffmpeg(tools, ["-i", s_in[0], *tools.filter_args(build_voice_graph(result), work),
                                        "-map", "[aout]", "-t", f"{result.duration:.6f}", "-c:a", "pcm_f32le",
                                        "-f", "f32le"], raw_in, result.duration,
                                lambda f: progress(span * 0.12 * f, "Preparing the commentator voice…"), cancel)
                    n_smp = min(n_smp, os.path.getsize(raw_in) // 4)
                    t_iso = time.time()
                    st_v = VI.process_file(raw_in, raw_out, n_smp, 0.0,
                                           lambda f: progress(span * (0.12 + 0.58 * f),
                                                              f"Isolating the commentator voice (AI)… {f * 100:.0f}%"),
                                           cancel)
                    try:
                        os.remove(raw_in)
                    except OSError:
                        pass
                    # the crowd is gone, so the voice alone is a little quieter than the full track was
                    if st_v["energy_in"] > 0 and st_v["energy_out"] > 0:
                        vdb += float(np.clip(10 * math.log10(st_v["energy_in"] / st_v["energy_out"]), 0.0, 4.0))
                    ins51.append(["-f", "f32le", "-ar", str(OUT_SR), "-ac", "1", "-i", raw_out])
                    voice_in = 2
                    f_mix = 0.7
                    notes.append(f"Commentator voice isolated in {fmt_time(time.time() - t_iso)}: the Arabic crowd "
                                 f"was removed, the stadium sound comes only from the 4K broadcast.")
                except Cancelled:
                    raise
                except Exception as e:  # noqa - never lose the export over the optional AI step
                    if cancel.is_set():
                        raise Cancelled()
                    warnings.append(f"Voice isolation was skipped ({e}). The 5.1 track uses the full Arabic "
                                    f"audio instead.")
            g51 = build_stadium_graph(result, lay51, vdb, cdb, shift, voice_in=voice_in)
            build(g51, ins51, p51, enc51, f"{language_name(lang)} + Stadium 5.1 (BETA)",
                  span * f_mix, span, "Mixing Arabic Stadium 5.1 (BETA)…")
            tracks.append((p51, enc51, f"{language_name(lang)} + Stadium 5.1 (BETA)", True))
            k += 1
        need_orig = _graph_needs_orig(result)
        inputs = [v_in[0], s_in[0]] if need_orig else [s_in[0]]
        graph = build_audio_graph(result, s_in[1], v_in[1], layout, shift, src_in=1 if need_orig else 0,
                                  vid_in=0, gain_db=gain, shift_as_silence=True)
        pst = os.path.join(work, "synced_audio.mka")
        build(graph, inputs, pst, enc, tname, span * k, span * (k + 1), "Building the synced audio track…")
        tracks.append((pst, enc, tname, not st51))

        if audio_only:
            args = []
            for pth, *_r in tracks:
                args += ["-i", pth]
            if use_ch:
                args += ["-f", "ffmetadata", "-i", chap]
            for i in range(len(tracks)):
                args += ["-map", f"{i}:a:0"]
            args += ["-c", "copy", "-map_chapters", str(len(tracks)) if use_ch else "-1"]
            for i, (_p, _c, title, dflt) in enumerate(tracks):
                args += [f"-disposition:a:{i}", "default" if dflt else "0", f"-metadata:s:a:{i}", f"title={title}",
                         f"-metadata:s:a:{i}", f"language={lang}"]
            args += ["-metadata", f"comment=Audio synced with {APP_NAME} {APP_VERSION}"]
            args += ["-f", "mp4"] if low.endswith((".m4a", ".mp4")) else ["-f", "matroska"]
            _run_ffmpeg(tools, args, out_path, total_dur, lambda f: progress(w_audio + 0.1 * f, "Saving…"), cancel)
            progress(1.0, "Export complete")
            return {"warnings": warnings, "notes": notes}

        # ---------------- step 2: merge with the 4K video
        msg2 = "Merging into the 4K video…"
        if use_mkv:
            syncs = {c: (calibrate_mkvmerge(tools, mkvmerge, c, work) if c != "flac" else "0")
                     for c in {t[1] for t in tracks}}
            ids = _mkv_track_ids(mkvmerge, video.path)
            vid_ids, aud_ids = ids.get("video", []), ids.get("audio", [])
            margs = ["-o", out_path, "--title", os.path.splitext(os.path.basename(out_path))[0]]
            if opts.keep_original and aud_ids:
                keep = aud_ids[min(vt, len(aud_ids) - 1)]
                margs += ["--audio-tracks", str(keep), "--default-track-flag", f"{keep}:no",
                          "--track-name", f"{keep}:Original 4K audio"]
            else:
                margs += ["--no-audio"]
            margs += ["--no-chapters", video.path]
            for pth, codec_key, title, dflt in tracks:
                margs += ["--language", f"0:{lang}", "--track-name", f"0:{title}",
                          "--default-track-flag", f"0:{'yes' if dflt else 'no'}", "--no-chapters"]
                sy = syncs.get(codec_key, "0")
                if sy not in ("0", "0.000"):
                    margs += ["--sync", f"0:{sy}"]
                margs += [pth]
            keep_ranges = None
            if remove_ads:
                keep_ranges = _keep_ranges(result, shift, video.duration or total_dur, tools=tools, path=video.path)
                parts = ",+".join(f"{_ts(a)}-{_ts(b)}" for a, b in keep_ranges)
                margs += ["--split", f"parts:{parts}"]
            elif use_ch:
                ogm = os.path.join(work, "chapters_ogm.txt")
                write_chapters(result, shift, ogm, "ogm")
                margs += ["--chapters", ogm]
            order = [f"0:{vid_ids[0]}"] if vid_ids else []
            order += [f"{i + 1}:0" for i in range(len(tracks))]
            margs += ["--track-order", ",".join(order)]
            progress(w_audio, msg2)
            _run_mkvmerge(mkvmerge, margs, lambda f: progress(w_audio + (0.97 - w_audio) * f, msg2), cancel,
                          out_path)
            if not os.path.isfile(out_path):            # split mode may add -001 to the name
                stem, ext = os.path.splitext(out_path)
                alt = f"{stem}-001{ext}"
                if os.path.isfile(alt):
                    os.replace(alt, out_path)
            if remove_ads and use_ch and keep_ranges:
                ogm = os.path.join(work, "chapters_cut.txt")
                with open(ogm, "w", encoding="utf-8") as f:
                    for i, (t, title) in enumerate(_shift_chapters_for_cuts(result.chapters(), keep_ranges,
                                                                            shift), 1):
                        f.write(f"CHAPTER{i:02d}={_ts(t)}\nCHAPTER{i:02d}NAME={title}\n")
                pe = find_mkvpropedit()
                ok = False
                if pe:
                    r = subprocess.run([pe, out_path, "--chapters", ogm], capture_output=True, **_popen_kwargs())
                    ok = r.returncode == 0
                if not ok and os.path.isfile(out_path):     # no mkvpropedit: quick stream-copy remux
                    tmp = out_path + ".chap.mkv"
                    r = subprocess.run([mkvmerge, "-q", "-o", tmp, "--chapters", ogm, "--no-chapters", out_path],
                                       capture_output=True, **_popen_kwargs())
                    if r.returncode in (0, 1) and os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
                        os.replace(tmp, out_path)
                    elif os.path.isfile(tmp):
                        os.remove(tmp)
        else:
            args = ["-i", video.path]
            for pth, *_r in tracks:
                args += ["-i", pth]
            if use_ch:
                args += ["-f", "ffmetadata", "-i", chap]
            args += ["-map", "0:v:0"]
            for i in range(len(tracks)):
                args += ["-map", f"{i + 1}:a:0"]
            if opts.keep_original:
                args += ["-map", f"0:a:{vt}"]
            args += ["-map_chapters", str(len(tracks) + 1) if use_ch else "-1", "-map_metadata", "0", "-c", "copy"]
            for i, (_p, _c, title, dflt) in enumerate(tracks):
                codec_key = "ac3" if title.endswith("(BETA)") else opts.codec
                _l, cargs, br = AUDIO_CODECS[codec_key]
                ch = 6 if title.endswith("(BETA)") else track.channels
                args += [f"-c:a:{i}", cargs[1], *cargs[2:]] + ([f"-b:a:{i}", br(ch)] if br else [])
                args += [f"-disposition:a:{i}", "default" if dflt else "0", f"-metadata:s:a:{i}",
                         f"language={lang}", f"-metadata:s:a:{i}", f"title={title}"]
            if opts.keep_original:
                j = len(tracks)
                args += [f"-disposition:a:{j}", "0", f"-metadata:s:a:{j}", "title=Original 4K audio"]
            args += ["-max_muxing_queue_size", "4096"]
            if is_mp4 and video.vcodec in ("hevc", "h265"):
                args += ["-tag:v", "hvc1"]
            if low.endswith(".mkv"):
                args += ["-f", "matroska"]
            progress(w_audio, msg2)
            _run_ffmpeg(tools, args, out_path, video.duration or total_dur,
                        lambda f: progress(w_audio + (0.97 - w_audio) * f, msg2), cancel)

        # ---------------- step 3: quick check of the finished file
        if opts.verify:
            progress(0.98, "Checking the finished file…")
            try:
                r = subprocess.run([tools.ffprobe, "-v", "error", "-show_entries", "stream=codec_type",
                                    "-of", "json", out_path], capture_output=True, text=True, timeout=120,
                                   **_popen_kwargs())
                kinds = [x.get("codec_type") for x in json.loads(r.stdout or "{}").get("streams", [])]
                if "video" not in kinds or kinds.count("audio") < len(tracks):
                    raise SyncError("The finished file is missing a track — please export again.")
            except (ValueError, subprocess.TimeoutExpired):
                pass
            if st51 and not remove_ads:
                lags = check_echo(tools, out_path, 0, result, shift)
                if len(lags) >= 2 and min(abs(x) for x in lags) > 1.0 and max(lags) - min(lags) < 0.5:
                    warnings.append(f"Arabic Stadium 5.1: the 4K crowd and the Arabic track look "
                                    f"{np.median(lags):+.1f} ms apart. Listen to it before deleting anything.")
                elif lags:
                    notes.append(f"Arabic Stadium 5.1 echo check passed ({max(abs(x) for x in lags):.2f} ms).")
        progress(1.0, "Export complete")
        return {"warnings": warnings, "notes": notes}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def render_preview(tools: Tools, video: MediaInfo, vt: int, src: MediaInfo, st: int,
                   result: Optional[SyncResult], t: float, length: float, mode: str, out_path: str,
                   progress: Optional[Callable[[float], None]] = None,
                   cancel: Optional[threading.Event] = None) -> str:
    """Accurate preview clip. mode: synced | mix | split | original.  t is on the 4K audio timeline."""
    progress = progress or (lambda f: None)
    cancel = cancel or threading.Event()
    d0 = video.audio_offset(vt)
    d1 = src.audio_offset(st)
    a = result.map_time(t) if result else None
    note = ""
    if a is None and mode != "original":
        note = "This moment has no matching 1080p audio — playing the original 4K audio."
        mode = "original"
    args = ["-ss", f"{max(0.0, t + d0):.6f}", "-t", f"{length + 1:.3f}", "-i", video.path]
    lead = 0.0
    if mode != "original":
        if a < 0:
            lead = -a
            a = 0.0
        args += ["-ss", f"{a + d1:.6f}", "-t", f"{length + 1:.3f}", "-i", src.path]
    g = [f"[0:v:0]scale=-2:720:flags=fast_bilinear,format=yuv420p[v]"]
    if mode == "original":
        g.append(f"[0:a:{vt}]aresample=48000,aformat=channel_layouts=stereo[aout]")
    else:
        n = f"[1:a:{st}]aresample=48000"
        if lead > 0:
            n += f",adelay=delays={int(lead * 48000)}S:all=1"
        if mode == "synced":
            g.append(n + ",aformat=channel_layouts=stereo[aout]")
        elif mode == "mix":
            g.append(n + ",aformat=channel_layouts=stereo[n]")
            g.append(f"[0:a:{vt}]aresample=48000,aformat=channel_layouts=stereo[o]")
            g.append("[o][n]amix=inputs=2:duration=shortest:dropout_transition=0,volume=1.6[aout]")
        else:  # split: left original, right synced
            g.append(n + ",aformat=channel_layouts=mono[n]")
            g.append(f"[0:a:{vt}]aresample=48000,aformat=channel_layouts=mono[o]")
            g.append("[o][n]join=inputs=2:channel_layout=stereo[aout]")
    args += ["-filter_complex", ";".join(g), "-map", "[v]", "-map", "[aout]", "-t", f"{length:.3f}"]
    if tools.has_encoder("libx264"):
        args += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-tune", "fastdecode"]
    else:
        args += ["-c:v", "mpeg4", "-q:v", "4"]
    args += ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    _run_ffmpeg(tools, args, out_path, length, progress, cancel)
    return note


# --------------------------------------------------------------------------
# auto-update (GitHub releases)
# --------------------------------------------------------------------------
UPDATE_REPO = "iKLDY/PitchSync"


def _vtuple(v: str) -> tuple:
    nums = re.findall(r"\d+", v or "")
    return tuple(int(x) for x in nums[:3]) + (0,) * (3 - len(nums[:3]))


@dataclass
class UpdateInfo:
    version: str
    notes: str
    installer_url: str
    installer_size: int
    page_url: str


def check_for_update(timeout: float = 8.0) -> Optional[UpdateInfo]:
    """Newest release on GitHub, or None when this copy is up to date (or offline)."""
    import urllib.request
    req = urllib.request.Request(f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json",
                                          "User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    tag = data.get("tag_name", "")
    if _vtuple(tag) <= _vtuple(APP_VERSION):
        return None
    asset = next((a for a in data.get("assets", []) if a.get("name", "").lower().endswith("installer.exe")), None)
    if not asset:
        return None
    return UpdateInfo(version=tag.lstrip("vV"), notes=(data.get("body") or "")[:1500],
                      installer_url=asset.get("browser_download_url", ""), installer_size=int(asset.get("size") or 0),
                      page_url=data.get("html_url", f"https://github.com/{UPDATE_REPO}/releases/latest"))


def download_update(info: UpdateInfo, progress: Callable[[float], None], cancel: threading.Event) -> str:
    import urllib.request
    dest_dir = os.path.join(tempfile.gettempdir(), "PitchSync")
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, f"PitchSync_Installer_{info.version}.exe")
    part = dest + ".part"
    req = urllib.request.Request(info.installer_url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
        total = int(r.headers.get("Content-Length") or info.installer_size or 0)
        done = 0
        while True:
            if cancel.is_set():
                raise Cancelled()
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                progress(min(1.0, done / total))
    if info.installer_size and os.path.getsize(part) != info.installer_size:
        os.remove(part)
        raise SyncError("The update download was incomplete — please try again.")
    os.replace(part, dest)
    return dest


def run_installer(path: str):
    """Start the downloaded installer silently; it closes PitchSync, updates it and opens it again."""
    subprocess.Popen([path, "/SILENT", "/SP-", "/NOCANCEL", "/CLOSEAPPLICATIONS", "/NORESTART"],
                     close_fds=True)


# --------------------------------------------------------------------------
# command line (handy for testing / batch use)
# --------------------------------------------------------------------------
def _cli():
    import argparse
    ap = argparse.ArgumentParser(description=f"{APP_NAME} {APP_VERSION} by {AUTHOR} — command line")
    ap.add_argument("video4k")
    ap.add_argument("video1080")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--track4k", type=int, default=0)
    ap.add_argument("--track1080", type=int, default=0)
    ap.add_argument("--max-offset", type=float, default=20.0, help="minutes")
    ap.add_argument("--simple", action="store_true", help="single offset, no break detection")
    ap.add_argument("--fill", default="original", choices=["original", "silence", "extend"])
    ap.add_argument("--codec", default="aac", choices=list(AUDIO_CODECS))
    ap.add_argument("--keep-original", action="store_true")
    ap.add_argument("--nudge-ms", type=float, default=0.0)
    ap.add_argument("--mode", default="video", choices=["video", "audio"])
    ap.add_argument("--lang", default="ara")
    ap.add_argument("--no-chapters", action="store_true")
    ap.add_argument("--loudness", action="store_true")
    ap.add_argument("--muxer", default="auto", choices=["auto", "mkvmerge", "ffmpeg"])
    ap.add_argument("--json", help="write analysis to json")
    a = ap.parse_args()
    tools = Tools()
    v = probe(tools, a.video4k)
    s = probe(tools, a.video1080)
    cancel = threading.Event()
    last = [0.0]

    def pr(f, msg):
        if time.time() - last[0] > 0.5 or f >= 1:
            last[0] = time.time()
            print(f"\r[{f * 100:5.1f}%] {msg:<60}", end="", flush=True)

    res = Analyzer(tools, v, a.track4k, s, a.track1080, a.max_offset * 60, not a.simple, a.fill).run(pr, cancel)
    res.nudge = a.nudge_ms / 1000
    print()
    print(res.summary())
    for i, sg in enumerate(res.segments):
        print(f"  section {i + 1}: {fmt_time(sg.v0, True)} → {fmt_time(sg.v1, True)}  offset "
              f"{fmt_offset(sg.offset_at(sg.v0))}  drift {sg.drift * 1e6:.1f} ppm  "
              f"acc {sg.accuracy_ms if sg.accuracy_ms is None else round(sg.accuracy_ms, 3)} ms  {sg.quality()}")
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"duration": res.duration, "segments": [s.__dict__ for s in res.segments],
                       "pieces": [p.__dict__ for p in res.pieces()]}, f, indent=2)
    opts = ExportOptions(mode=a.mode, codec=a.codec, keep_original=a.keep_original, language=a.lang,
                         chapters=not a.no_chapters, match_loudness=a.loudness, muxer=a.muxer)
    print("broadcaster:", s.broadcaster.name if s.broadcaster else None, "| chapters:", res.chapters(),
          "| loudness gain dB:", round(res.loudness_gain_db, 2))
    export(tools, v, a.track4k, s, a.track1080, res, a.output, opts, pr, cancel)
    print("\nSaved:", a.output)


if __name__ == "__main__":
    _cli()
