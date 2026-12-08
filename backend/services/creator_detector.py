import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from backend.paths import CREATORS_DIR
from backend.services.media_cache import canonicalize_creator_name

logger = logging.getLogger(__name__)

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_DEFAULT_MATCH_THRESHOLD = 0.36
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)


def _normalize_vec(vec: Sequence[float] | np.ndarray) -> Optional[np.ndarray]:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-8:
        return None
    return arr / norm


def match_embedding(
    embedding: Sequence[float] | np.ndarray,
    gallery: Dict[str, List[np.ndarray]],
    threshold: float = _DEFAULT_MATCH_THRESHOLD,
) -> Optional[Tuple[str, float]]:
    """Return ``(creator_name, score)`` for the closest match in ``gallery`` above ``threshold``."""
    probe = _normalize_vec(embedding)
    if probe is None or not gallery:
        return None

    best_name: Optional[str] = None
    best_score = float(threshold)
    for name, refs in gallery.items():
        if not name or not refs:
            continue
        for ref in refs:
            ref_vec = _normalize_vec(ref)
            if ref_vec is None or ref_vec.shape != probe.shape:
                continue
            score = float(np.dot(probe, ref_vec))
            if score >= best_score:
                best_score = score
                best_name = name
    if best_name is None:
        return None
    return best_name, round(best_score, 4)


class CreatorDetector:
    """Automatic creator face recognizer using CPU InsightFace + cached reference embeddings."""

    _model_lock = threading.Lock()
    _shared_face_app: Any = None
    _shared_app_failed: bool = False

    def __init__(
        self,
        creators_dir: str | Path = CREATORS_DIR,
        match_threshold: float = _DEFAULT_MATCH_THRESHOLD,
    ):
        self.creators_dir = Path(creators_dir)
        self.creators_dir.mkdir(parents=True, exist_ok=True)
        self.embeddings_path = self.creators_dir / "embeddings.json"
        self.match_threshold = float(match_threshold)
        self._gallery_lock = threading.Lock()
        self._gallery: Dict[str, List[np.ndarray]] = self._load_saved_gallery()

    def _load_saved_gallery(self) -> Dict[str, List[np.ndarray]]:
        gallery: Dict[str, List[np.ndarray]] = {}
        if not self.embeddings_path.exists():
            return gallery
        try:
            raw = json.loads(self.embeddings_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug("Could not read creator embeddings cache (%s): %s", self.embeddings_path, exc)
            return gallery
        if not isinstance(raw, dict):
            return gallery

        for raw_name, entries in raw.items():
            canon = canonicalize_creator_name(str(raw_name)) or str(raw_name).strip()
            if not canon or not isinstance(entries, list):
                continue
            vecs: List[np.ndarray] = []
            for item in entries:
                raw_vec = item.get("embedding") if isinstance(item, dict) else item
                if isinstance(raw_vec, list):
                    normed = _normalize_vec(raw_vec)
                    if normed is not None:
                        vecs.append(normed)
            if vecs:
                gallery.setdefault(canon, []).extend(vecs[:5])
        return gallery

    def _save_gallery(self) -> None:
        try:
            payload: Dict[str, List[List[float]]] = {}
            for name, vecs in self._gallery.items():
                clean_vecs: List[List[float]] = []
                for vec in vecs[:5]:
                    normed = _normalize_vec(vec)
                    if normed is not None:
                        clean_vecs.append([round(float(x), 6) for x in normed.tolist()])
                if clean_vecs:
                    payload[name] = clean_vecs
            tmp = self.embeddings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self.embeddings_path)
        except Exception as exc:
            logger.debug("Failed saving creator embeddings cache: %s", exc)

    def add_embedding(self, creator_name: str, embedding: Sequence[float] | np.ndarray, save: bool = True) -> bool:
        """Store a reference face embedding for ``creator_name``."""
        canon = canonicalize_creator_name(creator_name) or str(creator_name or "").strip()
        normed = _normalize_vec(embedding)
        if not canon or normed is None:
            return False
        with self._gallery_lock:
            existing = self._gallery.setdefault(canon, [])
            # Avoid duplicate near-identical reference vectors
            for vec in existing:
                if vec.shape == normed.shape and float(np.dot(vec, normed)) > 0.96:
                    return True
            existing.append(normed)
            if len(existing) > 5:
                del existing[:-5]
            if save:
                self._save_gallery()
        return True

    @classmethod
    def _get_face_app(cls) -> Any:
        if cls._shared_face_app is not None:
            return cls._shared_face_app
        if cls._shared_app_failed:
            return None
        with cls._model_lock:
            if cls._shared_face_app is not None:
                return cls._shared_face_app
            if cls._shared_app_failed:
                return None
            try:
                from insightface.app import FaceAnalysis

                app = FaceAnalysis(
                    name="buffalo_l",
                    allowed_modules=["detection", "recognition"],
                    providers=["CPUExecutionProvider"],
                )
                app.prepare(ctx_id=-1, det_thresh=0.5, det_size=(640, 640))
                cls._shared_face_app = app
                logger.info("InsightFace buffalo_l initialized on CPUExecutionProvider")
                return app
            except Exception as exc:
                cls._shared_app_failed = True
                logger.warning("InsightFace unavailable (%s); continuing without face ID", exc)
                return None

    def _extract_primary_embedding_from_bgr(self, img_bgr: np.ndarray) -> Optional[np.ndarray]:
        if img_bgr is None or getattr(img_bgr, "size", 0) == 0:
            return None
        app = self._get_face_app()
        if app is None:
            return None
        try:
            faces = app.get(img_bgr)
        except Exception as exc:
            logger.debug("InsightFace get() failed on reference image: %s", exc)
            return None
        if not faces:
            return None

        def _face_area(f: Any) -> float:
            bbox = getattr(f, "bbox", None)
            if bbox is None or len(bbox) < 4:
                return 0.0
            return max(0.0, float(bbox[2] - bbox[0])) * max(0.0, float(bbox[3] - bbox[1]))

        best = max(faces, key=_face_area)
        emb = getattr(best, "normed_embedding", None)
        if emb is None:
            emb = getattr(best, "embedding", None)
        return _normalize_vec(emb) if emb is not None else None

    def load_local_reference_images(self) -> int:
        """Index any reference photos saved directly in ``CREATORS_DIR``."""
        added = 0
        pending_files: List[Tuple[str, Path]] = []
        for entry in sorted(self.creators_dir.iterdir()):
            if entry.is_file() and entry.suffix.lower() in _IMAGE_EXTS:
                name = canonicalize_creator_name(entry.stem) or entry.stem.strip()
                if name:
                    pending_files.append((name, entry))
            elif entry.is_dir() and not entry.name.startswith("_"):
                name = canonicalize_creator_name(entry.name) or entry.name.strip()
                if not name:
                    continue
                for img_file in sorted(entry.iterdir()):
                    if img_file.is_file() and img_file.suffix.lower() in _IMAGE_EXTS:
                        pending_files.append((name, img_file))

        if not pending_files:
            return 0
        try:
            import cv2
        except Exception:
            return 0

        for creator_name, path in pending_files:
            if creator_name in self._gallery and len(self._gallery[creator_name]) >= 3:
                continue
            img = cv2.imread(str(path))
            if img is None:
                continue
            emb = self._extract_primary_embedding_from_bgr(img)
            if emb is not None and self.add_embedding(creator_name, emb, save=False):
                added += 1

        if added:
            with self._gallery_lock:
                self._save_gallery()
            logger.info("Indexed %d local creator face references from %s", added, self.creators_dir)
        return added

    @staticmethod
    def _fetch_bytes(url: str, timeout: float = 4.5) -> Optional[bytes]:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) >= 400:
                return None
            return resp.read(3 * 1024 * 1024)

    @classmethod
    def _discover_public_avatar_url(cls, creator_name: str, channel_url: Optional[str] = None) -> Optional[str]:
        """Try public channel/profile pages for a single creator avatar URL (best-effort)."""
        handle = re.sub(r"[^a-zA-Z0-9_]", "", (creator_name or "").strip())
        if not handle:
            return None

        # 1) Kick public channel API often includes direct profile_pic URL
        for slug in {handle.lower(), handle}:
            try:
                raw = cls._fetch_bytes(f"https://kick.com/api/v2/channels/{urllib.parse.quote(slug)}", timeout=3.5)
                if raw:
                    obj = json.loads(raw.decode("utf-8", errors="ignore"))
                    user_obj = obj.get("user") if isinstance(obj, dict) else None
                    pic = (user_obj or {}).get("profile_pic") if isinstance(user_obj, dict) else None
                    if isinstance(pic, str) and pic.startswith("http"):
                        return pic
            except Exception:
                pass

        # 2) Direct channel URL / YouTube handle og:image fallback
        page_candidates: List[str] = []
        if channel_url and str(channel_url).startswith("http"):
            page_candidates.append(str(channel_url))
        page_candidates.append(f"https://www.youtube.com/@{urllib.parse.quote(handle)}")
        page_candidates.append(f"https://www.twitch.tv/{urllib.parse.quote(handle.lower())}")

        og_re = re.compile(
            r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\'](https?://[^"\']+)["\']',
            re.IGNORECASE,
        )
        for page_url in page_candidates:
            try:
                raw_html = cls._fetch_bytes(page_url, timeout=4.0)
                if not raw_html:
                    continue
                text = raw_html.decode("utf-8", errors="ignore")
                match = og_re.search(text)
                if match:
                    img_url = match.group(1).replace("&amp;", "&")
                    if img_url.startswith("http"):
                        return img_url
            except Exception:
                continue
        return None

    def ensure_creator_references(
        self,
        candidate_names: Iterable[str],
        channel_urls: Optional[Dict[str, str]] = None,
    ) -> int:
        """Load local images and best-effort fetch public avatars for uncached candidate creators."""
        added = self.load_local_reference_images()
        app = self._get_face_app()
        if app is None:
            return added

        try:
            import cv2
        except Exception:
            return added

        fetched_count = 0
        for raw_name in candidate_names:
            canon = canonicalize_creator_name(str(raw_name)) or str(raw_name or "").strip()
            if not canon or canon in self._gallery:
                continue
            if fetched_count >= 4:
                break
            ch_url = (channel_urls or {}).get(canon) or (channel_urls or {}).get(canon.lower())
            avatar_url = self._discover_public_avatar_url(canon, channel_url=ch_url)
            if not avatar_url:
                continue
            fetched_count += 1
            try:
                img_bytes = self._fetch_bytes(avatar_url, timeout=4.5)
                if not img_bytes:
                    continue
                arr = np.frombuffer(img_bytes, dtype=np.uint8)
                img_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if img_bgr is None:
                    continue
                emb = self._extract_primary_embedding_from_bgr(img_bgr)
                if emb is not None and self.add_embedding(canon, emb, save=False):
                    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", canon).strip("_") or "creator"
                    out_file = self.creators_dir / f"{safe_stem}.jpg"
                    if not out_file.exists():
                        try:
                            cv2.imwrite(str(out_file), img_bgr)
                        except Exception:
                            pass
                    added += 1
                    logger.info("Auto-enrolled creator reference face for %s", canon)
            except Exception as exc:
                logger.debug("Avatar enrollment skipped for %s (%s)", canon, exc)

        if added:
            with self._gallery_lock:
                self._save_gallery()
        return added

    def match_frame_bgr(self, frame_bgr: np.ndarray) -> List[str]:
        """Return unique recognized creator names visible in ``frame_bgr``."""
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0 or not self._gallery:
            return []
        app = self._get_face_app()
        if app is None:
            return []
        try:
            faces = app.get(frame_bgr)
        except Exception as exc:
            logger.debug("InsightFace frame inference failed: %s", exc)
            return []

        found: List[Tuple[str, float]] = []
        seen: set[str] = set()
        for face in faces:
            emb = getattr(face, "normed_embedding", None)
            if emb is None:
                emb = getattr(face, "embedding", None)
            if emb is None:
                continue
            match = match_embedding(emb, self._gallery, threshold=self.match_threshold)
            if match is None:
                continue
            name, score = match
            low = name.lower()
            if low not in seen:
                seen.add(low)
                found.append((name, score))
        found.sort(key=lambda item: item[1], reverse=True)
        return [name for name, _ in found]

    def detect_creators_in_samples(
        self,
        samples: List[Tuple[str, float]],
        candidate_names: Optional[Iterable[str]] = None,
        channel_urls: Optional[Dict[str, str]] = None,
    ) -> List[List[str]]:
        """Detect known creator faces per ``(video_path, timestamp_sec)`` sample."""
        if not samples:
            return []
        if candidate_names:
            self.ensure_creator_references(candidate_names, channel_urls=channel_urls)
        else:
            self.load_local_reference_images()

        if not self._gallery or self._get_face_app() is None:
            return [[] for _ in samples]

        try:
            import cv2
        except Exception:
            return [[] for _ in samples]

        results: List[List[str]] = [[] for _ in samples]
        caps: Dict[str, Any] = {}
        bucket_cache: Dict[Tuple[str, int], List[str]] = {}
        try:
            for idx, (src_path, ts) in enumerate(samples):
                if not src_path or not os.path.isfile(src_path):
                    continue
                bucket = int(max(0.0, float(ts)) // 3)
                key = (src_path, bucket)
                if key in bucket_cache:
                    results[idx] = list(bucket_cache[key])
                    continue
                cap = caps.get(src_path)
                if cap is None:
                    cap = cv2.VideoCapture(src_path)
                    caps[src_path] = cap
                if not cap.isOpened():
                    continue
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(ts)) * 1000.0)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                matched = self.match_frame_bgr(frame)
                bucket_cache[key] = matched
                results[idx] = list(matched)
        finally:
            for cap in caps.values():
                try:
                    cap.release()
                except Exception:
                    pass
        return results

    def detect_creators_across_clip_windows(
        self,
        windows: List[Tuple[str, float, float]],
        candidate_names: Optional[Iterable[str]] = None,
        channel_urls: Optional[Dict[str, str]] = None,
    ) -> List[List[str]]:
        """Sample start/mid/end frames per clip window so moving cameras or guest entrances are caught."""
        if not windows:
            return []
        per_clip_offsets = (0.18, 0.50, 0.84)
        samples: List[Tuple[str, float]] = []
        clip_sample_counts: List[int] = []
        for src_path, start_s, end_s in windows:
            s_t = max(0.0, float(start_s))
            e_t = max(s_t + 0.5, float(end_s))
            dur = e_t - s_t
            pts = [s_t + dur * frac for frac in per_clip_offsets] if dur >= 3.0 else [s_t + dur * 0.5]
            clip_sample_counts.append(len(pts))
            for ts in pts:
                samples.append((src_path, ts))

        raw_matches = self.detect_creators_in_samples(
            samples,
            candidate_names=candidate_names,
            channel_urls=channel_urls,
        )

        aggregated: List[List[str]] = []
        cursor = 0
        for cnt in clip_sample_counts:
            counts: Dict[str, int] = {}
            order: List[str] = []
            for frame_names in raw_matches[cursor:cursor + cnt]:
                for name in frame_names:
                    if name not in counts:
                        counts[name] = 0
                        order.append(name)
                    counts[name] += 1
            cursor += cnt
            order.sort(key=lambda n: counts[n], reverse=True)
            aggregated.append(order)
        return aggregated

    def match_frame_spatial_bgr(self, frame_bgr: np.ndarray) -> List[Dict[str, Any]]:
        """Run single-frame InsightFace matching preserving spatial zones ('left'/'center'/'right') & confidences."""
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return []
        app = self._get_face_app()
        if app is None:
            return []
        try:
            faces = app.get(frame_bgr) or []
        except Exception as exc:
            logger.debug("InsightFace spatial frame inference failed: %s", exc)
            return []

        img_h, img_w = frame_bgr.shape[:2]
        entries: List[Dict[str, Any]] = []
        for fc in faces:
            bbox = getattr(fc, "bbox", None)
            if bbox is None or len(bbox) < 4:
                continue
            x1, y1, x2, y2 = [float(v) for v in bbox[:4]]
            area_frac = max(0.0, (x2 - x1) * (y2 - y1)) / max(1.0, float(img_w * img_h))
            x_center_norm = ((x1 + x2) * 0.5) / max(1.0, float(img_w))
            if x_center_norm < 0.38:
                zone = "left"
            elif x_center_norm > 0.62:
                zone = "right"
            else:
                zone = "center"

            emb = getattr(fc, "normed_embedding", None)
            if emb is None:
                emb = getattr(fc, "embedding", None)
            matched = (
                match_embedding(emb, self._gallery, threshold=self.match_threshold)
                if (emb is not None and self._gallery)
                else None
            )
            ident = matched[0] if matched else "unknown"
            conf = float(matched[1]) if matched else 0.0
            entries.append({
                "zone": zone,
                "x_center": round(x_center_norm, 3),
                "area_frac": round(area_frac, 4),
                "identity": ident,
                "confidence": round(conf, 4),
            })

        entries.sort(key=lambda d: d["x_center"])
        return entries

    def analyze_sampled_frames(
        self,
        frames_per_clip: List[List[Dict[str, Any]]],
        candidate_names: Optional[Iterable[str]] = None,
        channel_urls: Optional[Dict[str, str]] = None,
        cancel_check=None,
    ) -> Tuple[List[List[str]], List[Dict[str, Any]]]:
        """
        Single CPU InsightFace pass over pre-sampled clip keyframes.
        Returns (confirmed_per_clip, spatial_per_clip) without re-opening videos or running duplicate inference.
        Unknown faces (< threshold or no gallery match) always remain 'unknown'.
        """
        t0 = time.perf_counter()
        if not frames_per_clip:
            return [], []

        if candidate_names:
            self.ensure_creator_references(candidate_names, channel_urls=channel_urls)
        else:
            self.load_local_reference_images()

        confirmed_per_clip: List[List[str]] = []
        spatial_per_clip: List[Dict[str, Any]] = []

        if self._get_face_app() is None:
            empty_sp = {"elapsed_s": 0.0, "max_faces_in_frame": 0, "confirmed_identities": [], "spatial_summary": {}, "per_frame": []}
            return [[] for _ in frames_per_clip], [dict(empty_sp) for _ in frames_per_clip]

        try:
            import cv2
        except Exception:
            empty_sp = {"elapsed_s": 0.0, "max_faces_in_frame": 0, "confirmed_identities": [], "spatial_summary": {}, "per_frame": []}
            return [[] for _ in frames_per_clip], [dict(empty_sp) for _ in frames_per_clip]

        for clip_frames in frames_per_clip:
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            c_t0 = time.perf_counter()
            per_frame: List[Dict[str, Any]] = []
            zone_records: Dict[str, Dict[str, Any]] = {}
            max_faces = 0
            ident_counts: Dict[str, int] = {}

            for f in (clip_frames or []):
                if cancel_check and cancel_check():
                    raise RuntimeError("Job cancelled by user")
                img = f.get("bgr")
                if img is None:
                    img_path = f.get("path")
                    if img_path and os.path.isfile(img_path):
                        img = cv2.imread(img_path)
                if img is None:
                    continue

                face_entries = self.match_frame_spatial_bgr(img)
                max_faces = max(max_faces, len(face_entries))
                seen_in_frame: set[str] = set()
                for fe in face_entries:
                    z = fe["zone"]
                    rec = zone_records.setdefault(z, {"names": {}, "count": 0, "best_conf": 0.0})
                    rec["count"] += 1
                    ident = fe["identity"]
                    if ident != "unknown":
                        rec["names"][ident] = max(rec["names"].get(ident, 0.0), fe["confidence"])
                        rec["best_conf"] = max(rec["best_conf"], fe["confidence"])
                        if ident not in seen_in_frame:
                            seen_in_frame.add(ident)
                            ident_counts[ident] = ident_counts.get(ident, 0) + 1

                per_frame.append({
                    "frame": f.get("index"),
                    "role": f.get("role"),
                    "face_count": len(face_entries),
                    "faces": face_entries,
                })

            spatial_summary: Dict[str, Any] = {}
            confirmed_names: List[str] = []
            for zone, rec in zone_records.items():
                if rec["names"]:
                    top_name, top_score = max(rec["names"].items(), key=lambda kv: kv[1])
                    if top_score >= self.match_threshold:
                        spatial_summary[zone] = {
                            "identity": top_name,
                            "confidence": round(top_score, 4),
                            "appearances": rec["count"],
                        }
                        if top_name not in confirmed_names:
                            confirmed_names.append(top_name)
                        continue
                spatial_summary[zone] = {
                    "identity": "unknown",
                    "confidence": 0.0,
                    "appearances": rec["count"],
                }

            confirmed_sorted = sorted(confirmed_names, key=lambda n: ident_counts.get(n, 0), reverse=True)
            confirmed_per_clip.append(confirmed_sorted)
            spatial_per_clip.append({
                "elapsed_s": round(time.perf_counter() - c_t0, 3),
                "max_faces_in_frame": max_faces,
                "confirmed_identities": confirmed_sorted,
                "spatial_summary": spatial_summary,
                "per_frame": per_frame,
            })

        logger.debug(
            "Single-pass spatial InsightFace processed %d clips in %.2fs",
            len(frames_per_clip),
            time.perf_counter() - t0,
        )
        return confirmed_per_clip, spatial_per_clip
