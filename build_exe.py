"""Builds PitchSync for Windows - no Python needed to RUN the results:

  PitchSync_Installer.exe   installer (Start menu, desktop shortcut, uninstaller, fast start)
  PitchSync.exe             portable single file

Usage:  python build_exe.py            (both)
        python build_exe.py setup      (installer only)
        python build_exe.py portable   (single exe only)
"""
import glob
import os
import re
import tempfile
import urllib.request
import shutil
import subprocess
import sys

import PyInstaller.__main__
import PySide6

import pitchsync_engine as E

here = os.path.dirname(os.path.abspath(__file__))
os.chdir(here)
pyside_dir = os.path.dirname(PySide6.__file__)
sep = os.pathsep
mode = sys.argv[1] if len(sys.argv) > 1 else "both"


def log(msg):
    print(f">>> {msg}", flush=True)


# ---------------------------------------------------------------- FFmpeg
FF_DLL = re.compile(r"^(avcodec|avdevice|avfilter|avformat|avutil|postproc|swresample|swscale)-\d+\.dll$", re.I)


def real_tool(name):
    """Find a real (non-shim) ffmpeg/ffprobe and any DLLs it needs."""
    exe = name + ".exe"
    cands = [os.path.join(here, exe)]
    la = os.environ.get("LOCALAPPDATA", "")
    pk = os.path.join(la, "Microsoft", "WinGet", "Packages")
    if os.path.isdir(pk):
        for d in sorted(os.listdir(pk)):
            if "ffmpeg" in d.lower():
                cands += glob.glob(os.path.join(pk, d, "**", exe), recursive=True)
    f = E.find_tool(name)
    if f:
        cands.append(f)
    for c in cands:
        if not c or not os.path.isfile(c):
            continue
        c = os.path.realpath(c)
        folder = os.path.dirname(c)
        dlls = [p for p in glob.glob(os.path.join(folder, "*.dll"))
                if FF_DLL.match(os.path.basename(p))]
        size = os.path.getsize(c)
        if size > 5_000_000 or dlls:          # static build, or shared build with its DLLs
            try:
                ok = subprocess.run([c, "-hide_banner", "-version"], capture_output=True, timeout=30).returncode == 0
            except Exception:
                ok = False
            if ok:
                return c, dlls
    return None, []


# ---------------------------------------------------------------- Inno Setup
def find_iscc():
    cands = [shutil.which("iscc"), shutil.which("ISCC")]
    for base in (os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                 os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
        cands.append(os.path.join(base, "Inno Setup 6", "ISCC.exe"))
    return next((c for c in cands if c and os.path.isfile(c)), None)


def ensure_iscc():
    iscc = find_iscc()
    if iscc or os.name != "nt":
        return iscc
    winget = shutil.which("winget") or os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft",
                                                    "WindowsApps", "winget.exe")
    if os.path.isfile(winget):
        log("Inno Setup not found - installing it with winget")
        subprocess.run([winget, "install", "-e", "--id", "JRSoftware.InnoSetup", "--silent", "--scope", "user",
                        "--accept-source-agreements", "--accept-package-agreements"])
        iscc = find_iscc()
        if iscc:
            return iscc
    log("Downloading Inno Setup 6 from jrsoftware.org")
    setup = os.path.join(tempfile.gettempdir(), "innosetup-installer.exe")
    req = urllib.request.Request("https://jrsoftware.org/download.php/is.exe", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=180) as r, open(setup, "wb") as f:
        shutil.copyfileobj(r, f)
    log(f"Installing Inno Setup ({os.path.getsize(setup) / 1e6:.1f} MB) for this user only")
    target = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Inno Setup 6")
    subprocess.run([setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER", "/SP-",
                    f"/DIR={target}"], check=False)
    return find_iscc()


def ensure_mkvmerge():
    m = os.path.join(here, "mkvmerge.exe")
    if os.path.isfile(m):
        return m
    m = E.find_mkvmerge()
    if m or os.name != "nt":
        return m
    winget = shutil.which("winget") or os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft",
                                                    "WindowsApps", "winget.exe")
    if os.path.isfile(winget):
        log("MKVToolNix not found - installing it with winget")
        subprocess.run([winget, "install", "-e", "--id", "MoritzBunkus.MKVToolNix", "--silent",
                        "--accept-source-agreements", "--accept-package-agreements"])
    return E.find_mkvmerge()


ffmpeg, ff_dlls = real_tool("ffmpeg")
ffprobe, fp_dlls = real_tool("ffprobe")
if not (ffmpeg and ffprobe):
    raise SystemExit("A working ffmpeg.exe / ffprobe.exe was not found - put them next to build_exe.py")
log(f"FFmpeg:  {ffmpeg}  (+{len(ff_dlls)} DLLs)")
log(f"FFprobe: {ffprobe}  (+{len(fp_dlls)} DLLs)")
mkvmerge = ensure_mkvmerge()
if not mkvmerge:
    raise SystemExit("mkvmerge.exe (MKVToolNix) not found:  winget install MoritzBunkus.MKVToolNix")
mkvmerge = os.path.realpath(mkvmerge)
log(f"mkvmerge: {mkvmerge}")
mkvpropedit = os.path.join(os.path.dirname(mkvmerge), "mkvpropedit.exe")
mkvpropedit = mkvpropedit if os.path.isfile(mkvpropedit) else None
log(f"mkvpropedit: {mkvpropedit}")

common = [
    "pitchsync.py", "--windowed", "--noconfirm", "--clean", "--log-level", "WARN",
    "--name", "PitchSync",
    "--icon", "pitchsync.ico",
    "--add-data", f"pitchsync.ico{sep}.",
    "--add-binary", f"{ffmpeg}{sep}.",
    "--add-binary", f"{ffprobe}{sep}.",
    "--add-binary", f"{mkvmerge}{sep}.",
    *(["--add-binary", f"{mkvpropedit}{sep}."] if mkvpropedit else []),
    "--hidden-import", "PySide6.QtMultimedia",
    "--hidden-import", "PySide6.QtMultimediaWidgets",
    "--hidden-import", "voice_isolate",
]
# commentator voice isolation (Arabic Stadium 5.1): onnxruntime + the DeepFilterNet3 model
try:
    import onnxruntime  # noqa: F401
    common += ["--collect-binaries", "onnxruntime", "--hidden-import", "onnxruntime",
               "--add-data", f"models{os.sep}deepfilternet3{sep}models{os.sep}deepfilternet3"]
    log("voice isolation: onnxruntime + DeepFilterNet3 bundled")
except ImportError:
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "onnxruntime"], check=False)
    try:
        import onnxruntime  # noqa: F401,F811
        common += ["--collect-binaries", "onnxruntime", "--hidden-import", "onnxruntime",
                   "--add-data", f"models{os.sep}deepfilternet3{sep}models{os.sep}deepfilternet3"]
        log("voice isolation: onnxruntime installed and bundled")
    except ImportError:
        log("voice isolation: onnxruntime NOT available - the option will be hidden in this build")
for dll in sorted(set(ff_dlls) | set(fp_dlls)):
    common += ["--add-binary", f"{dll}{sep}."]
for dll in glob.glob(os.path.join(pyside_dir, "av*.dll")) + glob.glob(os.path.join(pyside_dir, "sw*.dll")):
    common += ["--add-binary", f"{dll}{sep}PySide6"]
for mod in ["tkinter", "unittest", "pydoc", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
            "PySide6.QtWebEngineQuick", "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.QtCharts",
            "PySide6.QtDataVisualization", "PySide6.QtQuick3D", "PySide6.QtPdf", "PySide6.QtPdfWidgets",
            "PySide6.QtBluetooth", "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtDesigner"]:
    common += ["--exclude-module", mod]

made = []
if mode in ("both", "setup"):
    iscc = ensure_iscc()
    if not iscc:
        raise SystemExit("Inno Setup 6 is needed for the installer:  winget install JRSoftware.InnoSetup")
    log(f"Inno Setup: {iscc}")
    log("Building the app folder (PyInstaller)...")
    PyInstaller.__main__.run(common + ["--onedir", "--distpath", "dist", "--workpath", "build/dir"])
    bundled = glob.glob(os.path.join("dist", "PitchSync", "**", "ffmpeg.exe"), recursive=True)
    if bundled:
        r = subprocess.run([bundled[0], "-hide_banner", "-version"], capture_output=True, text=True)
        log("Bundled FFmpeg check: " + ((r.stdout or "").splitlines() or ["FAILED"])[0])
        if r.returncode != 0:
            raise SystemExit("The bundled FFmpeg does not run.")
    bm = glob.glob(os.path.join("dist", "PitchSync", "**", "mkvmerge.exe"), recursive=True)
    if bm:
        r = subprocess.run([bm[0], "--version"], capture_output=True, text=True)
        log("Bundled mkvmerge check: " + ((r.stdout or "").strip().splitlines() or ["FAILED"])[0])
        if r.returncode != 0:
            raise SystemExit("The bundled mkvmerge does not run.")
    mods = glob.glob(os.path.join("dist", "PitchSync", "**", "deepfilternet3", "enc.onnx"), recursive=True)
    ort_dll = glob.glob(os.path.join("dist", "PitchSync", "**", "onnxruntime*.dll"), recursive=True) + \
        glob.glob(os.path.join("dist", "PitchSync", "**", "onnxruntime_pybind11_state*"), recursive=True)
    log(f"Voice isolation bundle check: model {'OK' if mods else 'MISSING'}, onnxruntime {'OK' if ort_dll else 'MISSING'}")
    log("Creating PitchSync_Installer.exe (Inno Setup)...")
    subprocess.run([iscc, "/Qp", "pitchsync.iss"], check=True)
    made.append("PitchSync_Installer.exe")

if mode in ("both", "portable"):
    log("Building portable PitchSync.exe (PyInstaller one-file)...")
    PyInstaller.__main__.run(common + ["--onefile", "--distpath", "dist_portable", "--workpath", "build/one"])
    shutil.copy2(os.path.join("dist_portable", "PitchSync.exe"), "PitchSync.exe")
    made.append("PitchSync.exe")

for junk in ("build", "dist", "dist_portable", "PitchSync.spec"):
    p = os.path.join(here, junk)
    if os.path.isdir(p):
        shutil.rmtree(p, ignore_errors=True)
    elif os.path.isfile(p):
        os.remove(p)

for m in made:
    log(f"MADE {m}  ({os.path.getsize(m) / 1e6:.0f} MB)")
log("BUILD OK" if made else "BUILD FAILED")
