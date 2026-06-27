"""
Music Detector Launcher - handles everything the bat file can't.
Finds Python, installs deps (multi-strategy), self-tests, launches.
"""
import os
import sys
import subprocess
import shutil
import urllib.request
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent
MAIN_SCRIPT = ROOT / "music_detector.py"
ERROR_FILE = ROOT / "startup_error.txt"
IS_WINDOWS = sys.platform == "win32"


def log(msg):
    print(f"  {msg}", flush=True)

def fail(msg):
    print(f"\n  [ERROR] {msg}", flush=True)
    ERROR_FILE.write_text(msg, encoding="utf-8")
    sys.exit(1)


def run(cmd, timeout=90):
    """Run a command, return (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0,
        )
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except FileNotFoundError:
        return -1, "", "command not found"
    except subprocess.TimeoutExpired:
        return -2, "", "timed out"


# ═══════════════════════════════════════════════════════════
#  Step 1: Find a working Python 3.9+
# ═══════════════════════════════════════════════════════════

def _py_ver(py_path):
    """Return (major, minor) or None."""
    rc, out, _ = run([str(py_path), "--version"])
    if rc == 0 and out:
        parts = out.replace("Python ", "").strip().split(".")
        if len(parts) >= 2:
            try:
                return int(parts[0]), int(parts[1])
            except ValueError:
                pass
    return None


def find_python():
    """Search for Python 3.9+ across common install locations."""
    candidates = []

    # PATH lookup
    for name in ("python", "python3"):
        p = shutil.which(name)
        if p and p not in (str(c) for c in candidates):
            candidates.append(Path(p))

    # Common directories
    search_roots = []
    localapp = os.environ.get("LOCALAPPDATA", "")
    progfiles = os.environ.get("ProgramFiles", "")
    progfiles_x86 = os.environ.get("ProgramFiles(x86)", "")

    if localapp:
        search_roots.append(Path(localapp) / "Programs" / "Python")
    if progfiles:
        search_roots.append(Path(progfiles))
    if progfiles_x86:
        search_roots.append(Path(progfiles_x86))

    # Also check C:\ for Python3* dirs
    c_root = Path("C:\\")
    if c_root.is_dir():
        search_roots.append(c_root)

    for root in search_roots:
        if not root.is_dir():
            continue
        try:
            for entry in sorted(root.iterdir(), reverse=True):
                if not entry.is_dir():
                    continue
                if entry.name.lower().startswith("python3"):
                    py_exe = entry / "python.exe"
                    if py_exe.is_file():
                        candidates.append(py_exe)
        except PermissionError:
            continue

    # Test each candidate
    seen = set()
    for py in candidates:
        key = str(py.resolve())
        if key in seen:
            continue
        seen.add(key)
        ver = _py_ver(py)
        if ver and ver[0] == 3 and ver[1] >= 9:
            return py

    return None


# ═══════════════════════════════════════════════════════════
#  Step 2: Install dependencies (multi-strategy)
# ═══════════════════════════════════════════════════════════

def _pip_install(python, args, label):
    """Try a pip install strategy. Returns True on success."""
    log(f"Strategy: {label}")
    rc, out, err = run([str(python), "-m", "pip", "install", "--quiet"] + args)
    if rc == 0:
        return True
    # Show condensed error
    if err:
        lines = [l for l in err.splitlines() if l.strip()]
        for line in lines[-3:]:
            print(f"         pip: {line.strip()[:120]}", flush=True)
    return False


def check_deps(python):
    """Quick check: can we import everything?"""
    # 核心依赖（必须）
    rc, _, _ = run([str(python), "-c",
        "import shazamio,soundcard,pystray; from PIL import Image; import numpy"])
    return rc == 0


def _check_import(python, mod_name) -> bool:
    """Check if a Python module is importable."""
    rc, _, _ = run([str(python), "-c", f"import {mod_name}"])
    return rc == 0


def check_acoustid(python) -> bool:
    """Check if AcoustID is ready: fpcalc available + requests installed."""
    fc = shutil.which("fpcalc")
    if not fc:
        fc = ROOT / "fpcalc.exe"
        if not fc.is_file():
            fc = None
    if not fc:
        return False
    return _check_import(python, "requests")


def install_deps(python):
    """
    Three-tier strategy: --user (conda-safe) -> normal pip -> venv (bulletproof).
    AcoustID is set up separately as optional.
    Returns (success: bool, final_python: Path).
    """
    pkgs = ["shazamio", "soundcard", "pystray", "Pillow", "numpy"]
    label_width = 52
    print(f"  {'─' * label_width}")

    # ── Strategy 1: --user (most compatible, avoids conda RECORD issues) ──
    if _pip_install(python, ["--user"] + pkgs, "pip install --user"):
        return True, python

    # ── Strategy 2: regular pip install ──
    if _pip_install(python, pkgs, "pip install (system)"):
        return True, python

    # ── Strategy 3: isolated venv (guaranteed to work on any Windows) ──
    log("Strategy: creating isolated venv...")
    venv_dir = ROOT / ".venv"
    rc, out, err = run([str(python), "-m", "venv", "--clear", str(venv_dir)])
    if rc != 0:
        print(f"         venv creation failed: {(err or out)[:200]}", flush=True)
        return False, python

    venv_python = venv_dir / ("Scripts" if IS_WINDOWS else "bin") / "python.exe"
    if not venv_python.is_file():
        print("         venv python not found after creation", flush=True)
        return False, python

    if _pip_install(venv_python, pkgs, "pip install (venv)"):
        log(f"Venv ready: {venv_dir}")
        return True, venv_python

    print(f"  {'─' * label_width}")
    return False, python


def install_acoustid(python):
    """
    Install AcoustID support (completely free):
    1. Ensure requests is installed (shazamio transitive dep, usually present)
    2. Download fpcalc.exe portable from Chromaprint GitHub releases
    Sets FPCALC env var so the detector finds it.
    """
    print(f"  {'─' * 52}")
    log("AcoustID (free, optional) - setting up...")

    # Step 1: ensure requests
    if not _check_import(python, "requests"):
        log("Installing requests...")
        _pip_install(python, ["requests"], "pip install requests")
    else:
        log("requests already available.")

    # Step 2: download fpcalc.exe
    fpcalc_exe = ROOT / "fpcalc.exe"
    if fpcalc_exe.is_file():
        log("fpcalc.exe already present.")
    else:
        log("Downloading fpcalc.exe (Chromaprint 1.6.0, ~1.7 MB)...")
        url = ("https://github.com/acoustid/chromaprint/releases/download/"
               "v1.6.0/chromaprint-fpcalc-1.6.0-windows-x86_64.zip")
        zip_path = ROOT / "_fpcalc_temp.zip"
        try:
            urllib.request.urlretrieve(url, str(zip_path))
            with zipfile.ZipFile(zip_path, "r") as zf:
                for name in zf.namelist():
                    if name.endswith("fpcalc.exe"):
                        with zf.open(name) as src, open(fpcalc_exe, "wb") as dst:
                            dst.write(src.read())
                        break
            zip_path.unlink(missing_ok=True)
            if fpcalc_exe.is_file():
                log("fpcalc.exe installed successfully.")
            else:
                log("fpcalc.exe not found in downloaded archive.")
                return False
        except Exception as e:
            zip_path.unlink(missing_ok=True)
            log(f"Download failed: {e}")
            print("         Manual: https://acoustid.org/chromaprint", flush=True)
            print("         Place fpcalc.exe in the project folder.", flush=True)
            return False

    # Set FPCALC env var
    os.environ["FPCALC"] = str(fpcalc_exe)
    log("AcoustID setup complete!")
    return True


# ═══════════════════════════════════════════════════════════
#  Step 3: Find pythonw
# ═══════════════════════════════════════════════════════════

def find_pythonw(python):
    pyw = Path(str(python).replace("python.exe", "pythonw.exe"))
    if pyw.is_file():
        return pyw
    pw = shutil.which("pythonw")
    return Path(pw) if pw else None


# ═══════════════════════════════════════════════════════════
#  Step 4: Launch the detector
# ═══════════════════════════════════════════════════════════

def launch(python, pythonw):
    ERROR_FILE.write_text("")

    if pythonw:
        log("Launching with pythonw (silent)...")
        subprocess.Popen(
            [str(pythonw), str(MAIN_SCRIPT)],
            cwd=str(ROOT),
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        log("No pythonw found - using VBS hidden launcher...")
        vbs = ROOT / "_launch.vbs"
        vbs.write_text(
            'CreateObject("Wscript.Shell").Run '
            f'"""{python}"" """{MAIN_SCRIPT}""", 0, False',
            encoding="ascii",
        )
        subprocess.run(
            ["cscript", "//nologo", str(vbs)],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        vbs.unlink(missing_ok=True)

    import time
    time.sleep(3)

    if ERROR_FILE.is_file() and ERROR_FILE.read_text("utf-8").strip():
        print(f"\n  [FAIL] Startup error:")
        print(f"  {ERROR_FILE.read_text('utf-8')}")
        sys.exit(1)

    print("\n  [OK] Music Detector is running!")
    print(f"  Results:  {ROOT / 'music_log.txt'}")
    print(f"  Runtime:  {ROOT / 'runtime_log.txt'}")


# ═══════════════════════════════════════════════════════════
#  Main
# ═══════════════════════════════════════════════════════════

def main():
    print("=" * 44)
    print("    Music Detector v5.3 - Launcher")
    print("=" * 44)
    print()

    # --- 1. Find Python ---
    print("[1/3] Finding Python 3.9+ ...")
    python = find_python()
    if not python:
        fail(
            "Python 3.9+ not found.\n\n"
            "  Install from: https://www.python.org/downloads/\n"
            '  During install, check: [x] "Add Python to PATH"\n'
        )
    print(f"       {python}")

    # --- 2. Ensure dependencies ---
    print("[2/3] Checking dependencies...")
    if not check_deps(python):
        ok, python = install_deps(python)
        if not ok:
            fail(
                "Failed to install dependencies.\n\n"
                "  Try manually:\n"
                f'    "{python}" -m pip install shazamio soundcard pystray\n'
                "  If that fails, check your network / firewall.\n"
            )
    else:
        print("       All core dependencies OK.")

    # --- 2.5 Optional: AcoustID ---
    if not check_acoustid(python):
        install_acoustid(python)
    else:
        print("       AcoustID already set up.")

    # --- 3. Launch ---
    print("[3/3] Starting Music Detector...")
    pythonw = find_pythonw(python)
    launch(python, pythonw)


if __name__ == "__main__":
    main()
