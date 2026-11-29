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
run(ff + ["-f", "lavfi", "-i", "anoisesrc=d=200:c=pink:r=48000:a=0.3:s=3", "-f", "lavfi", "-i",
          "anoisesrc=d=200:c=brown:r=48000:a=0.3:s=5", "-filter_complex",
          "[0]volume='0.5+0.5*sin(t*1.7)*sin(t*0.37)':eval=frame[a];[a][1]amix=inputs=2,aformat=channel_layouts=stereo",
          base])
v4k = os.path.join(work, "Test.Match.2160p.STAN.WEB-DL.mkv")
run(ff + ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=200", "-i", base, "-c:v", "libx264", "-preset",
          "ultrafast", "-c:a", "aac", "-b:a", "192k", "-shortest", v4k])
v1080 = os.path.join(work, "Test.Match.1080p.beIN.SPORTS.mp4")
run(ff + ["-f", "lavfi", "-i", "anoisesrc=d=7.3:c=white:r=48000:a=0.2:s=9", "-i", base, "-f", "lavfi", "-i",
          "testsrc=s=320x180:r=25:d=208", "-filter_complex",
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
# ---- ad removal (mkvmerge): cut 30-45 s, the audio must stay in sync after the cut
if E.find_mkvmerge():
    import copy
    r2 = copy.deepcopy(res)
    r2.ads = [(30.0, 45.0, True)]
    r2.phases = [(0.0, 200.0, "Match")]
    out = os.path.join(work, "out_noads.mkv")
    try:
        E.export(tools, vi, 0, si, 0, r2, out, E.ExportOptions(codec="aac", keep_original=True, remove_ads=True))
        d = float(subprocess.run([tools.ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                  out], capture_output=True, text=True).stdout.strip() or 0)
        lags = measure(out)
        nch = subprocess.run([tools.ffprobe, "-v", "error", "-show_chapters", "-of", "csv=p=0", out],
                             capture_output=True, text=True).stdout.strip().count("\n") + 1
        log("remove ads: chapters in output:", nch, E.find_mkvpropedit() or "(mkvmerge remux)")
        good = 186 <= d <= 192 and all(abs(x) <= 0.6 for x in lags)
        ok &= good
        log(f"remove ads: duration {d:.1f}s (expect 186-192), lag ms {lags}  {'OK' if good else 'WRONG'}")
    except Exception as e:  # noqa
        ok = False
        log("remove ads FAILED:", e)
        for f in sorted(os.listdir(work)):
            if f.startswith("out_noads"):
                pth = os.path.join(work, f)
                d = subprocess.run([tools.ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    pth], capture_output=True, text=True).stdout.strip()
                log("   file:", f, os.path.getsize(pth), "bytes, duration", d)

# ---- Arabic Stadium 5.1 (BETA)
v51 = os.path.join(work, "Test.Match.2160p.51.mkv")
run(ff + ["-i", v4k, "-f", "lavfi", "-i", "anoisesrc=d=200:c=white:r=48000:a=0.2:s=21", "-filter_complex",
          "[0:a]pan=mono|c0=0.5*c0+0.5*c1[m];[m]asplit=5[a][b][c][d][e];[1]highpass=f=300,lowpass=f=3000[sp];"
          "[a][b][sp][c][d][e]join=inputs=6:channel_layout=5.1(side)[o]",
          "-map", "0:v", "-map", "[o]", "-c:v", "copy", "-c:a", "ac3", "-b:a", "640k", v51])
try:
    v5 = E.probe(tools, v51)
    r5 = E.Analyzer(tools, v5, 0, si, 0).run(lambda f, m: None, threading.Event())
    out = os.path.join(work, "out_51.mkv")
    info = E.export(tools, v5, 0, si, 0, r5, out, E.ExportOptions(codec="aac", stadium51=True, keep_original=True))
    log("stadium 5.1:", info)
    pr = subprocess.run([tools.ffprobe, "-v", "error", "-select_streams", "a", "-show_entries",
                         "stream=channels,codec_name:stream_tags=title:format=duration", "-of", "compact", out],
                        capture_output=True, text=True).stdout
    log(pr.strip())
    iso = any("isolated" in n for n in info.get("notes", []))
    good51 = "channels=6" in pr and iso
    ok &= good51
    log("stadium 5.1 with voice isolation:", "OK" if good51 else "WRONG")
    t0 = time.time()
    info2 = E.export(tools, v5, 0, si, 0, r5, os.path.join(work, "out_51_plain.mkv"),
                     E.ExportOptions(codec="aac", stadium51=True, keep_original=True, stadium_isolate=False))
    log("stadium 5.1 without isolation:", "OK" if not any("isolated" in n for n in info2.get("notes", []))
        else "WRONG", f"({time.time() - t0:.1f}s)")
except Exception as e:  # noqa
    ok = False
    log("stadium 5.1 FAILED:", e)

log("calibration:", E._CAL_CACHE)
log("SELFTEST", "PASSED" if ok else "FAILED")
