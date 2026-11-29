"""Commentator voice isolation for Arabic Stadium 5.1.

Runs the DeepFilterNet3 speech-enhancement model (MIT / Apache-2.0, H. Schröter et al.) with
onnxruntime. Everything that is not speech - crowd, chants, whistles, ball kicks - is removed from the
Arabic track, so the stadium sound comes only from the 4K broadcast (no doubled, "empty room" sound).

The feature extraction, deep filtering and STFT follow the reference implementation (libDF) exactly,
in plain numpy, processed in overlapping chunks so a full match fits in memory.
"""
from __future__ import annotations

import math
import os
import sys
import threading
from typing import Callable, Optional

import numpy as np

SR = 48000
FFT = 960
HOP = 480
NB_ERB = 32
NB_DF = 96
DF_ORDER = 5
DF_LOOKAHEAD = 2
CONV_LOOKAHEAD = 2
ALPHA = 0.99            # round(exp(-hop / sr / tau), 3) with tau = 1 s
FREQS = FFT // 2 + 1


def model_dir() -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "models", "deepfilternet3")


def available() -> bool:
    try:
        import onnxruntime  # noqa: F401
    except Exception:
        return False
    d = model_dir()
    return all(os.path.isfile(os.path.join(d, f)) for f in ("enc.onnx", "erb_dec.onnx", "df_dec.onnx"))


def _erb_widths() -> np.ndarray:
    def f2e(f):
        return 9.265 * math.log1p(f / (24.7 * 9.265))

    def e2f(e):
        return 24.7 * 9.265 * (math.exp(e / 9.265) - 1.0)

    lo, hi = f2e(0.0), f2e(SR / 2)
    step = (hi - lo) / NB_ERB
    fw = SR / FFT
    erb, prev, over = [], 0, 0
    for i in range(1, NB_ERB + 1):
        fb = int(round(e2f(lo + i * step) / fw))
        nb = fb - prev - over
        if nb < 2:
            over = 2 - nb
            nb = 2
        else:
            over = 0
        erb.append(nb)
        prev = fb
    erb[-1] += 1
    extra = sum(erb) - FREQS
    if extra > 0:
        erb[-1] -= extra
    return np.array(erb, np.int64)


_W = _erb_widths()
_BAND = np.repeat(np.arange(NB_ERB), _W)             # band index of every frequency bin
_BANDMAT = (np.eye(NB_ERB)[_BAND] / _W[_BAND][:, None]).astype(np.float32)     # [481, 32]
_WIN = np.sin(0.5 * np.pi * np.sin(0.5 * np.pi * (np.arange(FFT) + 0.5) / (FFT // 2)) ** 2).astype(np.float32)
_WNORM = 1.0 / (FFT * FFT / (2 * HOP))


def _ema(x: np.ndarray, s0: np.ndarray) -> np.ndarray:
    """s[t] = x[t]*(1-a) + s[t-1]*a along axis 0, vectorised in blocks (exact, stable)."""
    a = ALPHA
    B = 256
    i = np.arange(B)
    A = np.tril(a ** (i[:, None] - i[None, :]).clip(0)) * (1 - a)      # [B, B]
    p = a ** (i + 1)                                                   # carry-in weights
    out = np.empty_like(x)
    s = s0.astype(np.float64)
    for b0 in range(0, len(x), B):
        xb = x[b0:b0 + B].astype(np.float64)
        n = len(xb)
        sb = A[:n, :n] @ xb + p[:n, None] * s[None, :]
        out[b0:b0 + n] = sb
        s = sb[-1]
    return out


def _stft(x: np.ndarray) -> np.ndarray:
    """libDF analysis: frame k windows samples [(k-1)*HOP, (k+1)*HOP)."""
    xp = np.concatenate([np.zeros(FFT - HOP, np.float32), x.astype(np.float32)])
    n = (len(xp) - FFT) // HOP + 1
    idx = np.arange(FFT)[None, :] + HOP * np.arange(n)[:, None]
    return (np.fft.rfft(xp[idx] * _WIN, axis=1) * _WNORM).astype(np.complex64)


def _istft(X: np.ndarray, length: int) -> np.ndarray:
    fr = np.fft.irfft(X, FFT, axis=1).astype(np.float32) * FFT * _WIN
    out = np.zeros(HOP * (len(X) + 1), np.float32)
    out[:HOP * len(X)] += fr[:, :HOP].reshape(-1)
    out[HOP:HOP * (len(X) + 1)] += fr[:, HOP:].reshape(-1)
    return out[:length]


class VoiceIsolator:
    def __init__(self, threads: int = 1):
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, threads)
        so.inter_op_num_threads = 1
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        so.log_severity_level = 3
        d = model_dir()
        prov = ["CPUExecutionProvider"]
        self.enc = ort.InferenceSession(os.path.join(d, "enc.onnx"), so, providers=prov)
        self.erb_dec = ort.InferenceSession(os.path.join(d, "erb_dec.onnx"), so, providers=prov)
        self.df_dec = ort.InferenceSession(os.path.join(d, "df_dec.onnx"), so, providers=prov)

    # ---- features over the whole signal (exponential norms carry across chunks) ----
    @staticmethod
    def features(spec: np.ndarray):
        p = (spec.real ** 2 + spec.imag ** 2)
        erb = 10 * np.log10(p @ _BANDMAT + 1e-10)      # mean power per ERB band
        s = _ema(erb, np.linspace(-60.0, -90.0, NB_ERB))
        feat_erb = ((erb - s) / 40.0).astype(np.float32)
        mag = np.abs(spec[:, :NB_DF]).astype(np.float64)
        u = _ema(mag, np.linspace(0.001, 0.0001, NB_DF))
        cs = spec[:, :NB_DF] / np.sqrt(u).astype(np.float32)
        feat_spec = np.stack([cs.real, cs.imag]).astype(np.float32)       # [2, T, 96]
        return feat_erb, feat_spec

    def _run(self, spec, feat_erb, feat_spec, atten_lim_db: float):
        T = len(spec)
        # conv lookahead: features are shifted 2 frames earlier, zero padded at the end
        fe = np.concatenate([feat_erb[CONV_LOOKAHEAD:], np.zeros((CONV_LOOKAHEAD, NB_ERB), np.float32)])
        fs = np.concatenate([feat_spec[:, CONV_LOOKAHEAD:], np.zeros((2, CONV_LOOKAHEAD, NB_DF), np.float32)], 1)
        e0, e1, e2, e3, emb, c0, _lsnr = self.enc.run(None, {"feat_erb": fe[None, None],
                                                              "feat_spec": fs[None]})
        m = self.erb_dec.run(None, {"emb": emb, "e3": e3, "e2": e2, "e1": e1, "e0": e0})[0][0, 0]   # [T,32]
        coefs = self.df_dec.run(None, {"emb": emb, "c0": c0})[0][0]                                    # [T,96,10]
        out = spec * m[:, _BAND]
        cf = coefs.reshape(T, NB_DF, DF_ORDER, 2)
        cf = cf[..., 0] + 1j * cf[..., 1]                                                              # [T,96,5]
        sp = np.concatenate([np.zeros((DF_ORDER - 1 - DF_LOOKAHEAD, NB_DF), np.complex64), spec[:, :NB_DF],
                             np.zeros((DF_LOOKAHEAD, NB_DF), np.complex64)])
        acc = np.zeros((T, NB_DF), np.complex64)
        for n in range(DF_ORDER):
            acc += sp[n:n + T] * cf[:, :, n]
        out[:, :NB_DF] = acc
        if atten_lim_db and atten_lim_db > 0:
            lim = 10 ** (-atten_lim_db / 20)
            out = spec * lim + out * (1 - lim)
        return out

    def process(self, x: np.ndarray, atten_lim_db: float = 0.0,
                on_progress: Optional[Callable[[float], None]] = None,
                cancel: Optional[threading.Event] = None, chunk_s: float = 60.0, ctx_s: float = 4.0) -> np.ndarray:
        """x: mono float32 at 48 kHz.  Returns the isolated voice, same length and timing."""
        n0 = len(x)
        x = np.concatenate([x.astype(np.float32), np.zeros(FFT, np.float32)])
        spec = _stft(x)
        fe, fs = self.features(spec)
        T = len(spec)
        ch, cx = int(chunk_s * SR / HOP), int(ctx_s * SR / HOP)
        out = np.empty_like(spec)
        for a in range(0, T, ch):
            if cancel is not None and cancel.is_set():
                raise RuntimeError("cancelled")
            b = min(T, a + ch)
            a0, b0 = max(0, a - cx), min(T, b + cx)          # context so the recurrent layers settle
            y = self._run(spec[a0:b0], fe[a0:b0], fs[:, a0:b0], atten_lim_db)
            out[a:b] = y[a - a0:a - a0 + (b - a)]
            if on_progress:
                on_progress(b / T)
        y = _istft(out, len(x))
        d = FFT - HOP
        return y[d:d + n0]


def _features_chunk(spec: np.ndarray):
    """Features for a chunk.  The exponential norms (1 s time constant) start from the chunk's own
    first frames; the chunk context (several seconds) lets them settle before the part that is kept."""
    p = spec.real ** 2 + spec.imag ** 2
    erb = 10 * np.log10(p @ _BANDMAT + 1e-10)
    k = min(len(erb), 50)
    s = _ema(erb, erb[:k].mean(0))
    feat_erb = ((erb - s) / 40.0).astype(np.float32)
    mag = np.abs(spec[:, :NB_DF]).astype(np.float64)
    u = _ema(mag, np.maximum(mag[:k].mean(0), 1e-4))
    cs = spec[:, :NB_DF] / np.sqrt(u).astype(np.float32)
    return feat_erb, np.stack([cs.real, cs.imag]).astype(np.float32)


def _physical_cores() -> int:
    n = os.cpu_count() or 2
    return max(1, n // 2 if n >= 4 else n)      # hyper-threads don't help this model


def process_file(src: str, dst: str, n_samples: int, atten_lim_db: float = 0.0,
                 on_progress: Optional[Callable[[float], None]] = None,
                 cancel: Optional[threading.Event] = None, chunk_s: float = 60.0, ctx_s: float = 5.0,
                 workers: int = 0) -> dict:
    """Streams a raw float32 mono 48 kHz file through the model (a full match never sits in memory).
    Chunks run in parallel (one CPU core each - the model's recurrent layers don't benefit from more
    threads per chunk), silent chunks are skipped, and neighbouring chunks are cross-faded.
    Writes the isolated voice to dst (same format and length).  Returns level statistics."""
    from concurrent.futures import ThreadPoolExecutor

    workers = workers or min(8, _physical_cores())
    vi = VoiceIsolator(threads=1)
    x = np.memmap(src, dtype=np.float32, mode="r", shape=(n_samples,))
    lead = FFT - HOP                         # zeros before the signal (analysis memory)
    T = (lead + n_samples) // HOP + 1        # frames covering the padded signal
    ch, cx = int(chunk_s * SR / HOP), int(ctx_s * SR / HOP)
    xf = min(cx - 2, int(0.5 * SR / HOP))    # 0.5 s cross-fade between chunks
    starts = list(range(0, T, ch))

    def work(a: int):
        """Returns padded samples [(a+1)*HOP, (b+1+xf)*HOP) = original [a*HOP, (b+xf)*HOP)."""
        if cancel is not None and cancel.is_set():
            return None
        b = min(T, a + ch)
        a0, b0 = max(0, a - cx), min(T, b + cx + 1)
        p0, p1 = a0 * HOP, b0 * HOP + HOP
        seg = np.zeros(p1 - p0, np.float32)
        o0, o1 = max(0, p0 - lead), min(n_samples, p1 - lead)
        if o1 > o0:
            seg[o0 + lead - p0:o1 + lead - p0] = x[o0:o1]
        k0 = (a + 1) * HOP - p0
        k1 = (b + 1 + xf) * HOP - p0
        if not np.any(np.abs(seg) > 1e-6):            # silence (no Arabic audio here): nothing to do
            return np.zeros(max(0, min(k1, len(seg)) - k0), np.float32)
        n = (len(seg) - FFT) // HOP + 1
        idx = np.arange(FFT)[None, :] + HOP * np.arange(n)[:, None]
        spec = (np.fft.rfft(seg[idx] * _WIN, axis=1) * _WNORM).astype(np.complex64)
        fe, fs = _features_chunk(spec)
        y = vi._run(spec, fe, fs, atten_lim_db)
        fr = np.fft.irfft(y, FFT, axis=1).astype(np.float32) * FFT * _WIN
        ola = np.zeros(HOP * (n + 1), np.float32)
        ola[:HOP * n] += fr[:, :HOP].reshape(-1)
        ola[HOP:] += fr[:, HOP:].reshape(-1)
        return ola[k0:min(k1, len(ola))].copy()

    e_in = e_out = 0.0
    tail = None
    done = 0
    with open(dst, "wb") as fo, ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {}
        nxt = 0
        for i, a in enumerate(starts):
            # keep a bounded number of chunks in flight, written strictly in order
            while nxt < len(starts) and nxt < i + 2 * workers:
                pending[nxt] = pool.submit(work, starts[nxt])
                nxt += 1
            keep = pending.pop(i).result()
            if keep is None or (cancel is not None and cancel.is_set()):
                for f in pending.values():
                    f.cancel()
                raise RuntimeError("cancelled")
            b = min(T, a + ch)
            if tail is not None:
                m = min(len(tail), len(keep))
                ramp = np.linspace(0.0, 1.0, m, dtype=np.float32)
                keep[:m] = tail[:m] * (1 - ramp) + keep[:m] * ramp
            main = (b - a) * HOP if b < T else len(keep)
            tail = keep[main:] if b < T else None
            keep = keep[:main]
            q0 = a * HOP
            q1 = min(n_samples, q0 + len(keep))
            if q1 > q0:
                out = keep[:q1 - q0]
                fo.write(out.tobytes())
                src_part = np.asarray(x[q0:q1], np.float64)
                e_in += float(np.dot(src_part, src_part))
                e_out += float(np.dot(out.astype(np.float64), out))
            done += 1
            if on_progress:
                on_progress(done / len(starts))
    del x
    return {"energy_in": e_in, "energy_out": e_out}
