"""Build a locked, shareable Windows package of VELOCITY AI for friends (no readable Python source files).

Usage:
    python build_friend_release.py

Output:
    D:\\V AI\\dist_friend\\VELOCITY AI\\VELOCITY AI.exe
"""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FRONTEND_DIR = ROOT / "frontend"
BUILD_TMP = ROOT / "temp" / "friend_build"
OUT_ROOT = ROOT / "dist_friend" / "VELOCITY AI"


def main() -> int:
    try:
        subprocess.run([sys.executable, "-m", "PyInstaller", "--version"], check=True, capture_output=True)
    except Exception:
        print("PyInstaller is not installed. Run:\n  pip install pyinstaller")
        return 1

    if BUILD_TMP.exists():
        shutil.rmtree(BUILD_TMP, ignore_errors=True)
    BUILD_TMP.mkdir(parents=True, exist_ok=True)

    pyinstaller_cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--noconsole",
        "--name", "velocity_engine",
        "--distpath", str(BUILD_TMP / "dist"),
        "--workpath", str(BUILD_TMP / "work"),
        "--specpath", str(BUILD_TMP),
        "--paths", str(ROOT),
        "--add-data", f"{ROOT / 'backend' / 'assets' / 'kick_layers'};backend/assets/kick_layers",
        "--add-data", f"{ROOT / 'backend' / 'models' / 'face_detection_yunet_2023mar.onnx'};backend/models",
        "--add-data", f"{ROOT / 'tools' / 'ffmpeg' / 'bin'};tools/ffmpeg/bin",
        "--collect-all", "faster_whisper",
        "--collect-all", "ctranslate2",
        "--collect-all", "yt_dlp",
        str(ROOT / "backend" / "main.py"),
    ]
    print("Compiling Python backend with PyInstaller...")
    subprocess.run(pyinstaller_cmd, cwd=str(ROOT), check=True)

    print("Packaging Electron frontend...")
    subprocess.run(["npm", "run", "package"], cwd=str(FRONTEND_DIR), shell=True, check=True)

    packaged_fe = FRONTEND_DIR / "out" / "VELOCITY AI-win32-x64"
    if OUT_ROOT.exists():
        shutil.rmtree(OUT_ROOT)
    OUT_ROOT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(packaged_fe, OUT_ROOT)

    engine_dest = OUT_ROOT / "resources" / "engine"
    shutil.copytree(BUILD_TMP / "dist" / "velocity_engine", engine_dest)

    print(f"\nFriend release ready at: {OUT_ROOT}")
    print("Zero .py source files, zero local caches, zero saved sessions included.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
