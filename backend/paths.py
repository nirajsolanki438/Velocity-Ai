"""Central path resolution for both D:\\V AI source runs and compiled/frozen friend builds."""

import os
import sys
from pathlib import Path

IS_FROZEN = bool(getattr(sys, "frozen", False))

if IS_FROZEN:
    _MEIPASS = getattr(sys, "_MEIPASS", None)
    BUNDLE_ROOT = Path(_MEIPASS).resolve() if _MEIPASS else Path(sys.executable).resolve().parent
    DATA_ROOT = Path(
        os.environ.get("VELOCITY_DATA_DIR")
        or (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "VELOCITY AI")
    ).resolve()
else:
    BUNDLE_ROOT = Path(__file__).resolve().parent.parent
    DATA_ROOT = BUNDLE_ROOT / "backend"

BACKEND_BUNDLE_DIR = (BUNDLE_ROOT / "backend") if (BUNDLE_ROOT / "backend").is_dir() else BUNDLE_ROOT

# Read-only bundled assets / tools
KICK_LAYERS_DIR = BACKEND_BUNDLE_DIR / "assets" / "kick_layers"
YUNET_MODEL_PATH = BACKEND_BUNDLE_DIR / "models" / "face_detection_yunet_2023mar.onnx"

_BUNDLED_FFMPEG = BUNDLE_ROOT / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
_LOCAL_FFMPEG = Path(r"D:\V AI\tools\ffmpeg\bin\ffmpeg.exe")
if _BUNDLED_FFMPEG.exists():
    FFMPEG_PATH = str(_BUNDLED_FFMPEG)
elif _LOCAL_FFMPEG.exists():
    FFMPEG_PATH = str(_LOCAL_FFMPEG)
else:
    FFMPEG_PATH = "ffmpeg"

_BUNDLED_FFPROBE = BUNDLE_ROOT / "tools" / "ffmpeg" / "bin" / "ffprobe.exe"
_LOCAL_FFPROBE = Path(r"D:\V AI\tools\ffmpeg\bin\ffprobe.exe")
if _BUNDLED_FFPROBE.exists():
    FFPROBE_PATH = str(_BUNDLED_FFPROBE)
elif _LOCAL_FFPROBE.exists():
    FFPROBE_PATH = str(_LOCAL_FFPROBE)
else:
    FFPROBE_PATH = "ffprobe"

# Writable app data directories
OUTPUT_DIR = DATA_ROOT / "output"
TEMP_DIR = DATA_ROOT / "temp"
STAGED_DIR = TEMP_DIR / "staged"
UPLOADS_DIR = TEMP_DIR / "uploads"
CACHE_DIR = DATA_ROOT / "cache"
STATE_DIR = DATA_ROOT / "state"
LOGS_DIR = DATA_ROOT / "logs"
GAMEPLAY_POOL_DIR = DATA_ROOT / "gameplay_pool"
WHISPER_DIR = DATA_ROOT / "models" / "whisper"
CREATORS_DIR = DATA_ROOT / "creators"
JOB_STORE_PATH = STATE_DIR / "job_records.json"
AUTH_SESSION_PATH = STATE_DIR / "auth_session.json"
