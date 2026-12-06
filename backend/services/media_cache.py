"""Bounded cache for downloaded source media, transcripts, video probes, and facecam crops."""
import hashlib
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from backend.paths import CACHE_DIR as DEFAULT_CACHE_DIR

logger = logging.getLogger(__name__)

MAX_CACHED_VIDEOS = 3
MAX_CACHED_VIDEO_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
MAX_CACHED_META_SETS = 30


def canonical_url_key(url: str) -> str:
    """Build a stable cache key for a stream/video URL, normalizing YouTube tracking parameters."""
    raw = str(url or "").strip()
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    path = parsed.path or ""

    yt_id = None
    if "youtu.be" in host:
        parts = [p for p in path.split("/") if p]
        if parts:
            yt_id = parts[0]
    elif "youtube.com" in host:
        qs = parse_qs(parsed.query)
        if qs.get("v"):
            yt_id = qs["v"][0]
        else:
            m = re.match(r"^/(?:shorts|live|embed)/([A-Za-z0-9_-]{6,})", path)
            if m:
                yt_id = m.group(1)

    if yt_id and re.match(r"^[A-Za-z0-9_-]{6,}$", yt_id):
        return f"yt_{yt_id}"

    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"url_{digest}"


_NON_STREAMER_WORDS = {
    "video", "videos", "stream", "streams", "recording", "recordings", "clip", "clips",
    "vod", "vods", "test", "sample", "gaming", "gameplay", "untitled", "export", "obs",
    "desktop", "youtube", "twitch", "kick", "watch", "shorts", "live", "full", "final",
    "movie", "screen", "audio", "part", "browse", "directory", "category", "search",
    "settings", "h264", "720p", "1080p", "1440p", "2160p", "4k", "60fps", "30fps",
    "gta", "valorant", "fortnite", "minecraft", "cs2", "apex", "cod", "early", "first",
    "review", "kar1", "rev1",
}


def clean_streamer_handle(raw: Optional[str]) -> Optional[str]:
    """Normalize a verified channel/handle name without inventing fake names for generic words."""
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", str(raw).strip().lstrip("@")).strip("_- .")
    # Strip trailing platform tags like LosPollosTV, N3onLive, FooVODs only when a real base remains
    cleaned = re.sub(r"(?<=[A-Za-z0-9]{4})(?:tv|live|vods?|clips?|official|gaming)$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip("_- .")
    if not (3 <= len(cleaned) <= 24) or " " in cleaned and len(cleaned.split()) > 2:
        return None
    alpha_cnt = sum(1 for ch in cleaned if ch.isalpha())
    if alpha_cnt < 2 or cleaned.lower() in _NON_STREAMER_WORDS:
        return None
    # Preserve intentional mixed casing (e.g. LosPollos, xQc); otherwise capitalize nicely (n3on -> N3on, lacy -> Lacy)
    if cleaned.islower() or cleaned.isupper():
        return cleaned[0].upper() + cleaned[1:].lower()
    return cleaned


def extract_streamer_from_url(url: Optional[str]) -> Optional[str]:
    """Extract streamer handle from Twitch/Kick channel VOD URLs when valid."""
    if not url:
        return None
    try:
        parsed = urlparse(str(url).strip())
        host = (parsed.netloc or "").lower()
        parts = [p for p in (parsed.path or "").split("/") if p]
        if ("twitch.tv" in host or "kick.com" in host) and parts:
            cand = parts[0]
            if cand.lower() not in _NON_STREAMER_WORDS:
                return clean_streamer_handle(cand)
    except Exception:
        pass
    return None


def extract_streamer_from_filename(file_path: Optional[str]) -> Optional[str]:
    """Detect streamer name ONLY from clear filename patterns; returns None for generic filenames."""
    if not file_path:
        return None
    stem = Path(file_path).stem
    stem = re.sub(r"^[0-9a-f]{32}_", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"\s*[\(\[](?:720p|1080p|1440p|2160p|4k|h264|x264|60fps)[^\)\]]*[\)\]]", "", stem, flags=re.IGNORECASE).strip()

    # Pattern 1: "Title - Streamer" (e.g. "Playing GTA 6 For The FIRST Time! - Lacy")
    if " - " in stem:
        tail = stem.rsplit(" - ", 1)[-1].strip()
        if len(tail.split()) <= 2:
            if name := clean_streamer_handle(tail.replace(" ", "") if len(tail.split()) == 1 else tail):
                return name

    # Pattern 2: "2026-11-18-n3on-playing-gta-6-early"
    m_dated = re.match(r"^\d{4}[-_]\d{2}[-_]\d{2}[-_]([A-Za-z0-9_]{3,24})(?:[-_]|$)", stem)
    if m_dated:
        if name := clean_streamer_handle(m_dated.group(1)):
            return name

    # Pattern 3: "UD_lospollostv_shorts_..." / "twitch_lacy_..." / "kick_n3on_..."
    m_pref = re.match(r"^(?:ud|twitch|kick|yt)[-_]([A-Za-z0-9]{3,24})(?:[-_]|$)", stem, flags=re.IGNORECASE)
    if m_pref:
        if name := clean_streamer_handle(m_pref.group(1)):
            return name

    return None


def file_cache_key(file_path: str) -> Optional[str]:
    """Build a content-sensitive cache key from resolved path, byte size, and mtime_ns."""
    try:
        resolved = os.path.abspath(file_path)
        st = os.stat(resolved)
        sig = f"{resolved.lower()}|{st.st_size}|{st.st_mtime_ns}"
        return f"file_{hashlib.sha256(sig.encode('utf-8')).hexdigest()[:16]}"
    except OSError:
        return None


class MediaCache:
    """LRU-bounded on-disk cache for source videos, transcripts, and video metadata."""

    def __init__(self, cache_dir: Path = DEFAULT_CACHE_DIR):
        self.cache_dir = Path(cache_dir)
        self.videos_dir = self.cache_dir / "videos"
        self.meta_dir = self.cache_dir / "meta"
        self.videos_dir.mkdir(parents=True, exist_ok=True)
        self.meta_dir.mkdir(parents=True, exist_ok=True)

    def get_cached_video(self, key: str) -> Optional[str]:
        """Return path to cached video if present and non-empty, updating LRU mtime."""
        if not key:
            return None
        for path in self.videos_dir.glob(f"{key}.*"):
            if path.is_file() and path.stat().st_size > 1024:
                try:
                    os.utime(path, None)
                except OSError:
                    pass
                return str(path)
        return None

    def put_cached_video(self, key: str, source_file: str) -> Optional[str]:
        """Store a downloaded video in the bounded LRU video cache (hardlink when possible)."""
        if not key or not source_file or not os.path.isfile(source_file):
            return None
        src_size = os.path.getsize(source_file)
        if src_size < 1024 or src_size > MAX_CACHED_VIDEO_BYTES:
            return None

        ext = Path(source_file).suffix.lower() or ".mp4"
        dest = self.videos_dir / f"{key}{ext}"
        try:
            self._prune_videos(reserve_bytes=src_size, keep_key=key)
            if dest.exists():
                os.utime(dest, None)
                return str(dest)
            try:
                os.link(source_file, dest)
            except OSError:
                shutil.copy2(source_file, dest)
            return str(dest)
        except Exception as exc:
            logger.debug("Video cache write skipped for %s: %s", key, exc)
            return None

    @staticmethod
    def link_or_copy(src: str, dest: str) -> str:
        """Create a fast zero-copy hardlink into a job's temp path (fallback copy2)."""
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        if os.path.exists(dest):
            return dest
        try:
            os.link(src, dest)
        except OSError:
            shutil.copy2(src, dest)
        return dest

    def load_transcript(self, key: Optional[str]) -> Optional[List[Dict[str, Any]]]:
        if not key:
            return None
        path = self.meta_dir / f"{key}_transcript.json"
        if path.is_file():
            try:
                os.utime(path, None)
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def save_transcript(self, key: Optional[str], transcript: List[Dict[str, Any]]):
        if not key or transcript is None:
            return
        try:
            self._prune_meta()
            path = self.meta_dir / f"{key}_transcript.json"
            path.write_text(json.dumps(transcript, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.debug("Transcript cache write skipped: %s", exc)

    def load_meta(self, key: Optional[str]) -> Dict[str, Any]:
        if not key:
            return {}
        path = self.meta_dir / f"{key}_meta.json"
        if path.is_file():
            try:
                os.utime(path, None)
                data = json.loads(path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
        return {}

    def update_meta(self, key: Optional[str], **fields):
        if not key:
            return
        try:
            self._prune_meta()
            path = self.meta_dir / f"{key}_meta.json"
            data = self.load_meta(key)
            data.update({k: v for k, v in fields.items() if v is not None})
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.debug("Meta cache write skipped: %s", exc)

    def _prune_videos(self, reserve_bytes: int = 0, keep_key: str = ""):
        files = [f for f in self.videos_dir.iterdir() if f.is_file()]
        files.sort(key=lambda f: f.stat().st_mtime)
        total = sum(f.stat().st_size for f in files)
        while files and (
            len(files) >= MAX_CACHED_VIDEOS
            or (total + reserve_bytes) > MAX_CACHED_VIDEO_BYTES
        ):
            victim = files.pop(0)
            if keep_key and victim.stem == keep_key:
                continue
            try:
                vsize = victim.stat().st_size
                victim.unlink()
                total -= vsize
            except OSError:
                pass

    def _prune_meta(self):
        files = [f for f in self.meta_dir.glob("*_meta.json") if f.is_file()]
        if len(files) <= MAX_CACHED_META_SETS:
            return
        files.sort(key=lambda f: f.stat().st_mtime)
        for victim in files[:len(files) - MAX_CACHED_META_SETS]:
            stem_key = victim.name.replace("_meta.json", "")
            for suffix in ("_meta.json", "_transcript.json"):
                target = self.meta_dir / f"{stem_key}{suffix}"
                if target.exists():
                    try:
                        target.unlink()
                    except OSError:
                        pass
