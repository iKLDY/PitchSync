"""PitchSync self-test: builds two small test recordings, syncs them and checks the exported
audio lines up (for each audio format and both merge methods). Writes selftest_log.txt."""
import os
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pitchsync_engine as E  # noqa: E402

here = os.path.dirname(os.path.abspath(__file__))
log_path = os.path.join(here, "selftest_log.txt")
logf = open(log_path, "w", encoding="utf-8")


def log(*a):
    msg = " ".join(str(x) for x in a)
    print(msg, flush=True)
    logf.write(msg + "\n")
    logf.flush()


tools = E.Tools()
log("ffmpeg:", tools.ffmpeg)
log("mkvmerge:", E.find_mkvmerge())
work = tempfile.mkdtemp(prefix="pitchsync_selftest_")
run = lambda a: subprocess.run(a, capture_output=True, **E._popen_kwargs())  # noqa: E731
ff = [tools.ffmpeg, "-v", "error", "-y"]
base = os.path.join(work, "base.wav")
run(ff + ["-f", "lavfi", "-i", "anoisesrc=d=90:c=pink:r=48000:a=0.3:s=3", "-f", "lavfi", "-i",
          "anoisesrc=d=90:c=brown:r=48000:a=0.3:s=5", "-filter_complex",
          "[0]volume='0.5+0.5*sin(t*1.7)*sin(t*0.37)':eval=frame[a];[a][1]amix=inputs=2,aformat=channel_layouts=stereo",
          base])
v4k = os.path.join(work, "Test.Match.2160p.STAN.WEB-DL.mkv")
run(ff + ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=90", "-i", base, "-c:v", "libx264", "-preset",
          "ultrafast", "-c:a", "aac", "-b:a", "192k", "-shortest", v4k])
v1080 = os.path.join(work, "Test.Match.1080p.beIN.SPORTS.mp4")
run(ff + ["-f", "lavfi", "-i", "anoisesrc=d=7.3:c=white:r=48000:a=0.2:s=9", "-i", base, "-f", "lavfi", "-i",
          "testsrc=s=320x180:r=25:d=98", "-filter_complex",
          "[0]aformat=channel_layouts=stereo[x];[x][1]concat=n=2:v=0:a=1[a]", "-map", "2:v", "-map", "[a]",
          "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-shortest",
          v1080])
vi, si = E.probe(tools, v4k), E.probe(tools, v1080)
log("broadcasters:", vi.broadcaster and vi.broadcaster.name, "/", si.broadcaster and si.broadcaster.name)
res = E.Analyzer(tools, vi, 0, si, 0).run(lambda f, m: None, threading.Event())
log("offset:", res.headline(), "sections:", len(res.segments), "chapters:", res.chapters())


def measure(path):
    a = E._decode_mono(tools, path, 0)
    b = E._decode_mono(tools, path, 1)
    return [round(float(E._lag_ms(b, a, at=t)), 3) for t in (20.0, 45.0, 70.0)]


ok = True
for muxer in ("mkvmerge", "ffmpeg"):
    for codec in ("aac", "ac3", "flac"):
        out = os.path.join(work, f"out_{muxer}_{codec}.mkv")
        t0 = time.time()
        try:
            E.export(tools, vi, 0, si, 0, res, out, E.ExportOptions(codec=codec, keep_original=True, muxer=muxer))
            lags = measure(out)
            good = all(abs(x) <= 0.6 for x in lags)
            ok &= good
            log(f"{muxer:9s} {codec:5s} synced-vs-original lag ms: {lags}  {'OK' if good else 'WRONG'}  "
                f"({time.time() - t0:.1f}s)")
        except Exception as e:  # noqa
            ok = False
            log(f"{muxer:9s} {codec:5s} FAILED: {e}")
log("calibration:", E._CAL_CACHE)
log("SELFTEST", "PASSED" if ok else "FAILED")
