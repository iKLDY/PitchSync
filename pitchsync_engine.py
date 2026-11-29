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
APP_VERSION = "1.1.0"
AUTHOR = "KLDY"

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
                language=tags.get("language", "") or "", title=tags.get("title", "") or ""))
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
def _drain(stream, sink: list, limit=80):
    for line in iter(stream.readline, b""):
        sink.append(line.decode("utf-8", "replace").rstrip())
        if len(sink) > limit:
            del sink[0]


def decode_analysis_audio(tools: Tools, info: MediaInfo, track: int,
                          on_progress: Callable[[float], None], cancel: threading.Event) -> np.ndarray:
    if not info.audio:
        raise SyncError(f"{info.name} has no audio track.")
    cmd = [tools.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", info.path,
           "-map", f"0:a:{track}", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SR),
           "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"]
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
# matching
# --------------------------------------------------------------------------
@dataclass
class Match:
    lag: int        # frames: audio_frame = video_frame + lag
    score: float
    prom: float


class _Matcher:
    def __init__(self, A: np.ndarray, R: np.ndarray, W: int, maxlag: int):
        self.A, self.R, self.W, self.maxlag = A, R, W, maxlag
        self.csR = np.concatenate([[0.0], np.cumsum((R.astype(np.float64) ** 2).sum(1))])
        self.csA = np.concatenate([[0.0], np.cumsum((A.astype(np.float64) ** 2).sum(1))])
        self._full = None
        self._nfull = 0

    def _full_ffts(self):
        if self._full is None:
            self._nfull = _np2(len(self.R) + self.W)
            self._full = [np.fft.rfft(self.R[:, b], self._nfull).astype(np.complex64) for b in range(NB)]
        return self._full

    def win_energy(self, w0: int) -> float:
        return float(self.csA[w0 + self.W] - self.csA[w0])

    def search(self, w0: int, center: Optional[int] = None, radius: int = 0) -> Optional[Match]:
        W = self.W
        win = self.A[w0:w0 + W]
        if center is None:
            r0, r1 = 0, len(self.R)
            ffts, n = self._full_ffts(), self._nfull
        else:
            r0 = max(0, w0 + center - radius)
            r1 = min(len(self.R), w0 + center + radius + W)
            ffts, n = None, None
        L = (r1 - r0) - W + 1
        if L <= 3:
            return None
        if n is None:
            n = _np2((r1 - r0) + W)
        acc = np.zeros(n // 2 + 1, np.complex128)
        for b in range(NB):
            Af = np.fft.rfft(win[:, b], n)
            Rf = ffts[b] if ffts is not None else np.fft.rfft(self.R[r0:r1, b], n)
            acc += np.conj(Af) * Rf
        c = np.fft.irfft(acc, n)[:L]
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
        """[(time_s, title)] on the 4K audio timeline: Pre-match, 1st half, Half-time, 2nd half, ..."""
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
                 max_offset_s: float = 1200.0, smart: bool = True, fill_mode: str = "original"):
        self.tools = tools
        self.video, self.vt = video, video_track
        self.src, self.st = src, src_track
        self.max_offset_s = max_offset_s
        self.smart = smart
        self.fill_mode = fill_mode

    def run(self, progress: ProgressFn, cancel: threading.Event) -> SyncResult:
        t_start = time.time()
        prog = {"v": 0.0, "s": 0.0}
        lock = threading.Lock()
        wv = max(self.video.duration, 1.0)
        ws = max(self.src.duration, 1.0)

        def upd(key, val):
            with lock:
                prog[key] = val
                tot = (prog["v"] * wv + prog["s"] * ws) / (wv + ws)
            progress(0.45 * tot, "Listening to both audio tracks…")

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

        th = [threading.Thread(target=job2, args=("v", self.video, self.vt), daemon=True),
              threading.Thread(target=job2, args=("s", self.src, self.st), daemon=True)]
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
        maxlag = int(self.max_offset_s * FPS)
        m = _Matcher(A, R, W, maxlag)
        starts = list(range(0, max(1, len(A) - W + 1), step))
        if starts[-1] + W < len(A) - step // 3:
            starts.append(len(A) - W)
        cps: List[Checkpoint] = []
        prev: Optional[int] = None
        min_energy = 0.04 * W * NB
        for i, w0 in enumerate(starts):
            if cancel.is_set():
                raise Cancelled()
            progress(0.55 + 0.33 * i / len(starts), f"Matching the timeline… {fmt_time((w0 + W / 2) / FPS)}")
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
            if res is None:
                rf = m.search(w0, None)
                if rf and rf.score >= 0.12 and rf.prom >= 7.0:
                    res = rf
                r = rf or r
            if res is not None:
                prev = res.lag
                cps.append(Checkpoint(tc, res.lag / FPS, res.score, res.prom, True))
            else:
                cps.append(Checkpoint(tc, (r.lag / FPS) if r else 0.0, r.score if r else 0.0,
                                      r.prom if r else 0.0, False))

        progress(0.88, "Locating half-time and break edges…")
        groups: List[List[Checkpoint]] = []
        for c in cps:
            if not c.ok:
                continue
            if groups and abs(c.offset - groups[-1][-1].offset) <= 0.08:
                groups[-1].append(c)
            else:
                groups.append([c])
        if len(groups) > 1:
            groups = [g for g in groups if len(g) >= 2] or [max(groups, key=len)]
        merged: List[List[Checkpoint]] = []
        for g in groups:
            if merged and abs(np.median([c.offset for c in g]) - np.median([c.offset for c in merged[-1]])) <= 0.08:
                merged[-1].extend(g)
            else:
                merged.append(g)
        groups = merged
        if not groups:
            raise SyncError("Couldn't find matching sound between the two videos.\n\n"
                            "Check that both files are the same match, choose the right audio tracks, "
                            "or increase “Max offset”.")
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
        progress(1.0, "Done")
        return SyncResult(duration=duration, segments=segs, checkpoints=cps, fill_mode=self.fill_mode,
                          src_duration=len(sa) / SR, elapsed=time.time() - t_start,
                          loudness_gain_db=float(np.clip(gain, -15.0, 6.0)))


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
    "aac": ("AAC (best compatibility)", ["-c:a", "aac"], lambda ch: "320k" if ch <= 2 else "640k"),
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
    subprocess.run([tools.ffmpeg, "-v", "error", "-y", "-i", ref, *cargs, *(["-b:a", br(2)] if br else []),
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


def export(tools: Tools, video: MediaInfo, vt: int, src: MediaInfo, st: int, result: SyncResult,
           out_path: str, opts: Optional[ExportOptions] = None,
           progress: Optional[ProgressFn] = None, cancel: Optional[threading.Event] = None,
           **legacy):
    """Two steps: (1) build the synced audio track (only the audio is read and encoded),
    (2) merge it with the untouched 4K video - with mkvmerge for MKV (fast, keeps HDR/Dolby Vision
    metadata intact), FFmpeg otherwise.  mode="audio" stops after step 1."""
    opts = opts or ExportOptions(codec=legacy.get("codec", "aac"), keep_original=legacy.get("keep_original", False))
    progress = progress or (lambda f, m: None)
    cancel = cancel or threading.Event()
    low = out_path.lower()
    is_mp4 = low.endswith((".mp4", ".m4v", ".mov"))
    if is_mp4 and opts.codec == "flac":
        raise SyncError("FLAC audio needs MKV output. Choose MKV or another audio format.")
    track = src.audio[st]
    layout = track.ffmpeg_layout()
    shift = video.audio_offset(vt)
    gain = result.loudness_gain_db if opts.match_loudness else 0.0
    lang = opts.language or "und"
    tname = opts.track_name or language_name(lang)
    out_dir = os.path.dirname(os.path.abspath(out_path))
    work = tempfile.mkdtemp(prefix=".pitchsync_", dir=out_dir if os.access(out_dir, os.W_OK) else None)
    try:
        # ---------------- step 1: synced audio
        audio_only = opts.mode == "audio"
        audio_path = out_path if audio_only else os.path.join(work, "synced_audio.mka")
        need_orig = _graph_needs_orig(result)
        inputs = []
        if need_orig:
            inputs += ["-i", video.path]
        inputs += ["-i", src.path]
        src_in, vid_in = (1, 0) if need_orig else (0, 0)
        graph = build_audio_graph(result, st, vt, layout, shift, src_in=src_in, vid_in=vid_in, gain_db=gain,
                                  shift_as_silence=True)
        args = [*inputs]
        chap = os.path.join(work, "chapters.txt")
        use_ch = opts.chapters and write_chapters(result, shift, chap, "ffmeta")
        if use_ch:
            args += ["-f", "ffmetadata", "-i", chap]
        args += [*tools.filter_args(graph, work), "-map", "[aout]"]
        if use_ch and audio_only:
            args += ["-map_chapters", str(len(inputs) // 2)]
        else:
            args += ["-map_chapters", "-1"]
        _l, cargs, br = AUDIO_CODECS[opts.codec if audio_only else "flac"]   # lossless in-between file
        args += cargs
        if br:
            args += ["-b:a", br(track.channels)]
        args += ["-metadata:s:a:0", f"language={lang}", "-metadata:s:a:0", f"title={tname}",
                 "-metadata", f"comment=Audio synced with {APP_NAME} {APP_VERSION}"]
        if audio_only and low.endswith((".m4a", ".mp4")):
            args += ["-f", "mp4"]
        elif low.endswith(".ac3") or low.endswith(".flac"):
            pass
        else:
            args += ["-f", "matroska"]
        step1 = 1.0 if audio_only else 0.45
        msg1 = "Building the synced audio track…"
        progress(0.0, msg1)
        _run_ffmpeg(tools, args, audio_path, result.duration + shift,
                    lambda f: progress(f * step1, msg1), cancel)
        if audio_only:
            progress(1.0, "Export complete")
            return

        # ---------------- step 2: merge with the 4K video
        mkvmerge = find_mkvmerge() if opts.muxer in ("auto", "mkvmerge") else None
        msg2 = "Merging into the 4K video…"
        if low.endswith(".mkv") and mkvmerge:
            sync = "0"
            if opts.codec != "flac":
                enc_path = os.path.join(work, "synced_audio_enc.mka")
                _l, cargs, br = AUDIO_CODECS[opts.codec]
                eargs = ["-i", audio_path, "-map", "0:a:0", *cargs, *(["-b:a", br(track.channels)] if br else []),
                         "-metadata:s:a:0", f"language={lang}", "-metadata:s:a:0", f"title={tname}",
                         "-f", "matroska"]
                msge = "Encoding the synced audio…"
                _run_ffmpeg(tools, eargs, enc_path, result.duration + shift,
                            lambda f: progress(step1 + 0.15 * f, msge), cancel)
                audio_path = enc_path
                step1 += 0.15
                sync = calibrate_mkvmerge(tools, mkvmerge, opts.codec, work)
            ids = _mkv_track_ids(mkvmerge, video.path)
            vid_ids, aud_ids = ids.get("video", []), ids.get("audio", [])
            margs = ["-o", out_path, "--title", os.path.splitext(os.path.basename(out_path))[0]]
            if opts.keep_original and aud_ids:
                keep = aud_ids[min(vt, len(aud_ids) - 1)]
                margs += ["--audio-tracks", str(keep), "--default-track-flag", f"{keep}:no",
                          "--track-name", f"{keep}:Original 4K audio"]
            else:
                margs += ["--no-audio"]
            if use_ch:
                margs += ["--no-chapters"]
            margs += [video.path]
            margs += ["--language", f"0:{lang}", "--track-name", f"0:{tname}", "--default-track-flag", "0:yes",
                      "--no-chapters"]
            if sync not in ("0", "0.000"):
                margs += ["--sync", f"0:{sync}"]
            margs += [audio_path]
            if use_ch:
                ogm = os.path.join(work, "chapters_ogm.txt")
                write_chapters(result, shift, ogm, "ogm")
                margs += ["--chapters", ogm]
            order = [f"0:{vid_ids[0]}"] if vid_ids else []
            order.append("1:0")
            margs += ["--track-order", ",".join(order)]
            progress(step1, msg2)
            _run_mkvmerge(mkvmerge, margs, lambda f: progress(step1 + (1 - step1) * f, msg2), cancel, out_path)
        else:
            args = ["-i", video.path, "-i", audio_path]
            if use_ch:
                args += ["-f", "ffmetadata", "-i", chap]
            args += ["-map", "0:v:0", "-map", "1:a:0"]
            if opts.keep_original:
                args += ["-map", f"0:a:{vt}"]
            _l, cargs, br = AUDIO_CODECS[opts.codec]
            args += ["-map_chapters", "2" if use_ch else "-1", "-map_metadata", "0", "-c", "copy",
                     "-c:a:0", cargs[1], *(["-b:a:0", br(track.channels)] if br else []),
                     "-disposition:a:0", "default", "-metadata:s:a:0", f"language={lang}",
                     "-metadata:s:a:0", f"title={tname}"]
            if opts.keep_original:
                args += ["-disposition:a:1", "0", "-metadata:s:a:1", "title=Original 4K audio"]
            args += ["-max_muxing_queue_size", "4096"]
            if is_mp4 and video.vcodec in ("hevc", "h265"):
                args += ["-tag:v", "hvc1"]
            if low.endswith(".mkv"):
                args += ["-f", "matroska"]
            progress(step1, msg2)
            _run_ffmpeg(tools, args, out_path, video.duration or result.duration,
                        lambda f: progress(step1 + (1 - step1) * f, msg2), cancel)
        progress(1.0, "Export complete")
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
