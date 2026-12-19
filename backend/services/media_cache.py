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


_KNOWN_CREATORS: Dict[str, str] = {
    "n3on": "N3on",
    "neon": "N3on",
    "n30n": "N3on",
    "nevaeh": "Nevaeh",
    "naevah": "Nevaeh",
    "neveah": "Nevaeh",
    "navaeh": "Nevaeh",
    "naveah": "Nevaeh",
    "nevah": "Nevaeh",
    "adinross": "Adin Ross",
    "adin": "Adin Ross",
    "lospollos": "LosPollos",
    "lospollostv": "LosPollos",
    "cuffem": "Cuffem",
    "lacy": "Lacy",
    "clix": "Clix",
    "stableronaldo": "Stable Ronaldo",
    "stabber": "Stabber",
    "jasontheween": "JasonTheWeen",
    "plaqueboymax": "Plaqueboymax",
    "kaicenat": "Kai Cenat",
    "kai": "Kai Cenat",
    "ishowspeed": "IShowSpeed",
    "caseoh": "CaseOh",
    "sketch": "Sketch",
    "dukedennis": "Duke Dennis",
    "fanum": "Fanum",
    "agent00": "Agent00",
    "xqc": "xQc",
}

DEFAULT_WHISPER_CREATOR_HOTWORDS = (
    "N3on, Nevaeh, Adin Ross, LosPollos, Cuffem, Lacy, Clix, "
    "Stable Ronaldo, JasonTheWeen, Plaqueboymax, Kai Cenat, IShowSpeed, CaseOh, Sketch, xQc"
)


def canonicalize_creator_name(raw: Optional[str]) -> Optional[str]:
    """Normalize common creator spellings/homophones (e.g. navaeh -> Nevaeh, neon -> N3on)."""
    if not raw:
        return None
    cleaned = clean_streamer_handle(raw)
    if not cleaned:
        return None
    compact = re.sub(r"[^a-z0-9]", "", cleaned.lower())
    if compact in _KNOWN_CREATORS:
        return _KNOWN_CREATORS[compact]
    return cleaned


def apply_creator_spelling_fixes(text: str, active_creators: Optional[List[str]] = None) -> str:
    """Fix common Whisper homophone misspellings in subtitles only for active/known creators."""
    if not text:
        return text
    out = text
    active_low = {re.sub(r"[^a-z0-9]", "", c.lower()) for c in (active_creators or [])}
    # Nevaeh variants are almost always the creator name in English transcripts
    out = re.sub(r"\b(?:navaeh|naveah|naevah|neveah|nevah)\b", "Nevaeh", out, flags=re.IGNORECASE)
    # Only rewrite 'neon' -> 'N3on' when N3on is confirmed in the stream/hints
    if "n3on" in active_low or "neon" in active_low:
        out = re.sub(r"\bneon\b", "N3on", out, flags=re.IGNORECASE)
    return out


def fix_transcript_creator_spelling(
    segments: List[Dict[str, Any]],
    active_creators: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Apply creator spelling fixes across Whisper transcript segments and word tokens in-place."""
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        if isinstance(seg.get("text"), str):
            seg["text"] = apply_creator_spelling_fixes(seg["text"], active_creators=active_creators)
        for word_obj in seg.get("words") or []:
            if isinstance(word_obj, dict) and isinstance(word_obj.get("word"), str):
                word_obj["word"] = apply_creator_spelling_fixes(word_obj["word"], active_creators=active_creators)
    return segments


def extract_creators_from_metadata(
    title: Optional[str | Dict[str, Any]] = None,
    description: Optional[str] = None,
    tags: Optional[List[str]] = None,
    chapters: Optional[List[Dict[str, Any]]] = None,
    main_streamer: Optional[str] = None,
) -> List[str]:
    """Extract verified co-creators from rich YouTube/Kick/Twitch metadata (description, tags, @mentions, links)."""
    if isinstance(title, dict):
        meta_obj = title
        title = str(meta_obj.get("title") or "").strip() or None
        if description is None:
            description = str(meta_obj.get("description") or "").strip() or None
        if tags is None and isinstance(meta_obj.get("tags"), list):
            tags = meta_obj.get("tags")
        if chapters is None and isinstance(meta_obj.get("chapters"), list):
            chapters = meta_obj.get("chapters")
    found: List[str] = []
    seen: set[str] = set()
    main_low = re.sub(r"[^a-z0-9]", "", (main_streamer or "").lower())

    def _add(raw_name: Optional[str]):
        canon = canonicalize_creator_name(raw_name)
        if not canon:
            return
        low = re.sub(r"[^a-z0-9]", "", canon.lower())
        if not low or low in seen or low == main_low or low in _COHOST_STOPWORDS or low in _NON_STREAMER_WORDS:
            return
        seen.add(low)
        found.append(canon)

    if title:
        for n in extract_cohosts_from_text(title, main_streamer=main_streamer):
            _add(n)
        title_low = re.sub(r"[^a-z0-9\s]", " ", title.lower())
        for alias, canon in _KNOWN_CREATORS.items():
            if len(alias) >= 4 and re.search(rf"\b{re.escape(alias)}\b", title_low):
                _add(canon)
        for hm in re.finditer(r"#([A-Za-z0-9_]{3,24})\b", title):
            htag = hm.group(1)
            comp = re.sub(r"[^a-z0-9]", "", htag.lower())
            if comp in _KNOWN_CREATORS:
                _add(_KNOWN_CREATORS[comp])

    if description:
        for m in re.finditer(r"@([A-Za-z0-9_]{3,24})\b", description):
            _add(m.group(1))
        for m in re.finditer(
            r"(?:youtube\.com/@|kick\.com/|twitch\.tv/|instagram\.com/|tiktok\.com/@)([A-Za-z0-9_.]{3,24})\b",
            description,
            flags=re.IGNORECASE,
        ):
            _add(m.group(1))
        for n in extract_cohosts_from_text(description[:2500], main_streamer=main_streamer):
            _add(n)
        desc_low = re.sub(r"[^a-z0-9\s]", " ", description[:3000].lower())
        for alias, canon in _KNOWN_CREATORS.items():
            if len(alias) >= 4 and re.search(rf"\b{re.escape(alias)}\b", desc_low):
                _add(canon)

    for tag in (tags or []):
        clean_t = str(tag or "").strip()
        if not clean_t:
            continue
        comp = re.sub(r"[^a-z0-9]", "", clean_t.lower())
        if comp in _KNOWN_CREATORS:
            _add(_KNOWN_CREATORS[comp])

    for ch in (chapters or []):
        ch_title = str((ch or {}).get("title") or "").strip()
        if ch_title:
            for n in extract_cohosts_from_text(ch_title, main_streamer=main_streamer):
                _add(n)

    return found


_COHOST_STOPWORDS = frozenset({
    "the", "and", "with", "feat", "featuring", "for", "from", "first", "time", "playing",
    "play", "plays", "live", "irl", "reacts", "reacting", "watch", "watching", "best",
    "funny", "crazy", "insane", "moments", "highlights", "part", "episode", "full",
    "stream", "vod", "clip", "clips", "shorts", "new", "day", "night", "house", "server",
    "roleplay", "rank", "ranked", "duo", "trio", "squad", "challenge", "collab",
})


def _ocr_norm_token(text: str) -> str:
    """Normalize OCR homoglyphs (0/O, 1/l/I) for fuzzy token comparison."""
    return re.sub(r"[^a-z0-9]", "", text.lower()).replace("0", "o").replace("1", "l")


def extract_cohosts_from_text(text: Optional[str], main_streamer: Optional[str] = None) -> List[str]:
    """Extract verified co-streamer/collab names joined by &, x, +, ft., with, vs, etc."""
    if not text:
        return []
    raw = re.sub(r"\s*[\(\[](?:720p|1080p|1440p|2160p|4k|h264|x264|60fps)[^\)\]]*[\)\]]", "", str(text), flags=re.IGNORECASE)
    main_low = (main_streamer or "").strip().lower()
    found: List[str] = []
    seen: set[str] = set()
    hits: List[tuple[int, str]] = []

    def _add(cand: str):
        cleaned = clean_streamer_handle(cand)
        if not cleaned:
            return
        low = cleaned.lower()
        if low in seen or low == main_low or low in _COHOST_STOPWORDS or low in _NON_STREAMER_WORDS:
            return
        # Reject single plain lowercase words unless explicitly @tagged; preserve handles like Clix, N3on, LosPollos
        if cand.islower() and not any(ch.isdigit() for ch in cand):
            return
        seen.add(low)
        found.append(cleaned)

    # Pattern A: explicit @mentions (e.g., "@Clix", "@N3on")
    for m in re.finditer(r"@([A-Za-z0-9_]{3,24})\b", raw):
        hits.append((m.start(), m.group(1)))

    # Pattern C: collab lists after ft./feat./featuring/with/vs ("with Lacy, Stabber and Ron", "ft. Clix")
    for m in re.finditer(
        r"\b(?:ft|feat|featuring|with|vs)\.?\s+([A-Za-z0-9_@]+(?:\s*(?:,|&|\+|x|\band\b)\s*[A-Za-z0-9_@]+)*)",
        raw,
        flags=re.IGNORECASE,
    ):
        chunk = m.group(1)
        offset = m.start(1)
        pos = 0
        for part in re.split(r"(\s*(?:,|&|\+|\band\b)\s*)", chunk, flags=re.IGNORECASE):
            tok = part.strip().lstrip("@")
            if (
                tok
                and not re.fullmatch(r"(?:,|&|\+|and)", tok, flags=re.IGNORECASE)
                and (tok[0].isupper() or any(ch.isdigit() for ch in tok))
                and tok.lower() not in _COHOST_STOPWORDS
            ):
                hits.append((offset + pos, tok))
            pos += len(part)

    # Pattern B: paired names joined by &, x, +, or And ("LosPollos & N3on", "Nevaeh And Neon")
    for m in re.finditer(
        r"\b([A-Z][A-Za-z0-9_]{2,20})\s*(?:&|\+|\bx\b|\b[Aa]nd\b)\s*([A-Z][A-Za-z0-9_]{2,20})\b",
        raw,
    ):
        g1, g2 = m.group(1), m.group(2)
        if g1.lower() not in _COHOST_STOPWORDS and g2.lower() not in _COHOST_STOPWORDS:
            hits.append((m.start(1), canonicalize_creator_name(g1) or g1))
            hits.append((m.start(2), canonicalize_creator_name(g2) or g2))

    # Pattern B2: explicit #Hashtag creator mentions matching known creators (e.g., #Nevaeh #Neon)
    for m in re.finditer(r"#([A-Za-z0-9_]{3,24})\b", raw):
        comp = re.sub(r"[^a-z0-9]", "", m.group(1).lower())
        if comp in _KNOWN_CREATORS:
            hits.append((m.start(), _KNOWN_CREATORS[comp]))

    # Pattern D: lowercase/hyphenated filename collabs ("2026-11-30-n3on-x-nevaeh", "lacy-with-clix")
    for m in re.finditer(
        r"(?<![A-Za-z0-9])([A-Za-z0-9]{3,20})(?:[-_\s]+)(?:&|\+|x|and|with|ft\.?|feat\.?|vs\.?)(?:[-_\s]+)([A-Za-z0-9]{3,20})(?![A-Za-z0-9])",
        raw,
        flags=re.IGNORECASE,
    ):
        g1, g2 = m.group(1), m.group(2)
        for pos_g, tok in ((m.start(1), g1), (m.start(2), g2)):
            low_t = tok.lower()
            comp = re.sub(r"[^a-z0-9]", "", low_t)
            if low_t in _COHOST_STOPWORDS or low_t in _NON_STREAMER_WORDS:
                continue
            if comp in _KNOWN_CREATORS:
                hits.append((pos_g, _KNOWN_CREATORS[comp]))
            elif tok[0].isupper() and not tok.isupper():
                hits.append((pos_g, tok))

    # Known-creator slug tokens in hyphen/underscore filenames (when 4+ chars, e.g. -nevaeh-)
    for m in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z0-9]{4,20})(?![A-Za-z0-9])", raw):
        comp = re.sub(r"[^a-z0-9]", "", m.group(1).lower())
        if comp in _KNOWN_CREATORS:
            hits.append((m.start(1), _KNOWN_CREATORS[comp]))

    hits.sort(key=lambda item: item[0])
    for _, cand in hits:
        _add(cand)
    return found


def extract_ocr_confirmed_names(
    ocr_text: Optional[str],
    transcript_names: Optional[List[str]] = None,
    main_streamer: Optional[str] = None,
) -> List[str]:
    """Identify other people verified on-screen via Discord/@handles/URLs or matching transcript names."""
    if not ocr_text:
        return []
    main_low = (main_streamer or "").strip().lower()
    found: List[str] = []
    seen: set[str] = set()

    def _add(cand: Optional[str]):
        cleaned = clean_streamer_handle(cand)
        if not cleaned:
            return
        low = cleaned.lower()
        if low in seen or low == main_low or low in _COHOST_STOPWORDS or low in _NON_STREAMER_WORDS:
            return
        seen.add(low)
        found.append(cleaned)

    # 1. Explicit @handles or channel URLs visible on stream overlays / Discord / chat
    for m in re.finditer(r"@([A-Za-z0-9_]{3,24})\b", ocr_text):
        _add(m.group(1))
    for m in re.finditer(r"(?:kick\.com|twitch\.tv)/([A-Za-z0-9_]{3,24})\b", ocr_text, flags=re.IGNORECASE):
        _add(m.group(1))

    # 2. Cross-verify any person name heard in speech against tokens visible on screen (handles N3on <-> N30n)
    ocr_tokens = [_ocr_norm_token(tok) for tok in re.findall(r"[A-Za-z0-9_]{3,24}", ocr_text)]
    ocr_token_set = {t for t in ocr_tokens if len(t) >= 3}
    for sp_name in (transcript_names or []):
        norm_sp = _ocr_norm_token(sp_name)
        if len(norm_sp) >= 3 and norm_sp in ocr_token_set:
            _add(sp_name)

    return found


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


_OLLAMA_LAST_START_ATTEMPT: float = 0.0


def ensure_ollama_running(
    ollama_url: str = "http://127.0.0.1:11434",
    timeout_s: float = 6.0,
    cancel_check=None,
) -> bool:
    """
    Ensure local Ollama server is reachable; auto-launch `ollama serve` on Windows if installed.
    Returns True if `/api/tags` responds 200, False otherwise. Never bypasses mocked `urlopen`.
    """
    import subprocess
    import time
    import urllib.request

    global _OLLAMA_LAST_START_ATTEMPT
    # Skip probe & subprocess launch when tests monkeypatch urllib.request.urlopen
    if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
        return False

    tags_url = f"{ollama_url.rstrip('/')}/api/tags"
    parsed = urlparse(tags_url)
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False

    try:
        req = urllib.request.Request(tags_url)
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if getattr(resp, "status", 200) == 200:
                return True
    except Exception:
        pass

    now = time.time()
    if now - _OLLAMA_LAST_START_ATTEMPT < 20.0:
        return False
    _OLLAMA_LAST_START_ATTEMPT = now

    ollama_exe = shutil.which("ollama")
    if not ollama_exe and os.name == "nt":
        candidate = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
        if candidate.is_file():
            ollama_exe = str(candidate)
    if not ollama_exe:
        return False

    try:
        kwargs: Dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
        subprocess.Popen([ollama_exe, "serve"], **kwargs)
        logger.info("Auto-started local Ollama service (%s)", ollama_exe)
    except Exception as exc:
        logger.warning("Failed to auto-start Ollama (%s): %s", ollama_exe, exc)
        return False

    deadline = time.time() + max(1.0, float(timeout_s))
    while time.time() < deadline:
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")
        time.sleep(0.35)
        try:
            req = urllib.request.Request(tags_url)
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                if getattr(resp, "status", 200) == 200:
                    return True
        except Exception:
            pass
    return False
