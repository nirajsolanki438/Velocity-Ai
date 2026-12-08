import json
import logging
import os
import random
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.models.schemas import ClipConfig, ClipJob, LayoutMode, Moment, VideoSourceType
from backend.services.media_cache import (
    DEFAULT_WHISPER_CREATOR_HOTWORDS,
    MediaCache,
    canonical_url_key,
    canonicalize_creator_name,
    clean_streamer_handle,
    extract_cohosts_from_text,
    extract_ocr_confirmed_names,
    extract_streamer_from_filename,
    extract_streamer_from_url,
    file_cache_key,
    fix_transcript_creator_spelling,
)
from backend.paths import GAMEPLAY_POOL_DIR, OUTPUT_DIR, TEMP_DIR
from backend.services.transcriber import Transcriber
from backend.services.video_processor import VideoProcessor

logger = logging.getLogger(__name__)
SUPPORTED_VIDEO_EXTS = {'.mp4', '.mkv', '.mov', '.webm', '.flv', '.avi'}
SUPPORTED_AUDIO_EXTS = {'.m4a', '.mp3', '.aac', '.opus', '.ogg', '.wav', '.flac', '.weba'}

_SENSITIVE_WORD_RE = re.compile(
    r"\b("
    r"mother[-*]?f+[*u]+c*k+(?:er|ers|ing|in|ed|s)?|"
    r"f+[*u]+c*k+(?:er|ers|ing|in|ed|s|head|heads|tard|tards|wit|wits|face|boy|boys)?|"
    r"(?:bull|dip|ape|bat|horse|chicken)?s+[h*]+[*i]+t+(?:s|ty|tier|tiest|ting|ted|head|heads|post|posts|show|shows)?|"
    r"b+[*i]+t+c+h+(?:es|ing|ed|y|ier|iest)?|"
    r"(?:jack|dumb|smart|bad|fat|hard|wise|punk|tight|cheap)?ass(?:hole|holes|es|hat|hats|wipe|wipes)?|"
    r"b+a+s+t+a+r+d+s?|"
    r"c+[*u]+n+t+s?|"
    r"d+[*i]+c+k+(?:s|head|heads|ish|ed|ing)?|"
    r"c+[*o]+c+k+(?:s|sucker|suckers|sucking|head|heads|block|blocker|blocking|blocked)?|"
    r"p+[*u]+s+s+(?:y|ies)|"
    r"w+h+o+r+e+(?:s|d|ing)?|"
    r"s+l+[*u]+t+(?:s|ty|tier|tiest)?|"
    r"n+[*i]+g+g+(?:a|as|ah|ahs|er|ers)|"
    r"f+a+g+(?:s|got|gots|gotry)?|"
    r"r+e+t+a+r+d+(?:s|ed|ing)?|"
    r"t+w+a+t+s?|"
    r"w+a+n+k+(?:er|ers|ing|ed)?|"
    r"p+r+[*i]+c+k+s?|"
    r"b+o+l+l+o+c+k+s|"
    r"p+[*i]+s+s+(?:ed|ing|es)?|"
    r"(?:god)?d+a+m+n+(?:it|ed|ing|s)?"
    r")\b",
    re.IGNORECASE,
)


def _mask_sensitive_match(match: re.Match) -> str:
    word = match.group(0)
    if len(word) <= 1:
        return word
    return word[0] + ("*" * max(2, len(word) - 1))


_MASKED_PROFANITY_RE = re.compile(r"\b[a-zA-Z]\*{2,}(?:[a-zA-Z]+)?(?!\w)")


class ClipAssembler:
    def __init__(
        self,
        output_dir: str | Path = OUTPUT_DIR,
        temp_dir: str | Path = TEMP_DIR,
        cache: Optional[MediaCache] = None,
    ):
        self.output_dir = Path(output_dir)
        self.temp_dir = Path(temp_dir)
        self.staging_dir = self.temp_dir / "staged"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

        self.video_processor = VideoProcessor()
        self.transcriber = Transcriber()
        self.cache = cache or MediaCache()

    @staticmethod
    def _resolve_streamer_context(
        job: ClipJob,
        source_path: Optional[str],
        cached_meta: Optional[Dict[str, Any]],
    ) -> tuple[Optional[str], Optional[str]]:
        """Detect main streamer name and video title only when genuinely identifiable (never guess)."""
        meta = cached_meta or {}
        streamer = clean_streamer_handle(meta.get("streamer_name"))
        title = str(meta.get("video_title") or "").strip() or None
        if not streamer and job.input.source_type != VideoSourceType.LOCAL and job.input.url:
            streamer = extract_streamer_from_url(str(job.input.url))
        if not streamer:
            streamer = (
                extract_streamer_from_filename(source_path)
                or extract_streamer_from_filename(job.input.file_path)
            )
        return streamer, title

    @staticmethod
    def _parse_creator_hints(raw_hints: Optional[str]) -> List[str]:
        if not raw_hints:
            return []
        found: List[str] = []
        seen: set[str] = set()
        for part in re.split(r"[,;\n/|]+", str(raw_hints)):
            cleaned = clean_streamer_handle(part) or part.strip()
            canon = canonicalize_creator_name(cleaned) or cleaned
            if not canon or len(canon) < 2:
                continue
            low = canon.lower()
            if low not in seen:
                seen.add(low)
                found.append(canon)
        return found

    def _resolve_cohosts_context(
        self,
        job: ClipJob,
        source_path: Optional[str],
        streamer_name: Optional[str],
        video_title: Optional[str],
        ocr_texts: Optional[List[str]] = None,
        moments: Optional[List[Moment]] = None,
        cached_meta: Optional[Dict[str, Any]] = None,
        face_creators: Optional[List[List[str]]] = None,
        creator_hints: Optional[str] = None,
    ) -> List[List[str]]:
        """Detect verified co-streamers / other people per clip from hints, metadata, face ID, title, and OCR."""
        meta = cached_meta or {}
        base_cohosts: List[str] = []
        seen_base: set[str] = set()
        main_low = (streamer_name or "").strip().lower()

        def _add_base(raw_name: Optional[str]) -> None:
            if not raw_name:
                return
            canon = canonicalize_creator_name(raw_name) or raw_name.strip()
            low = canon.lower()
            if not canon or low == main_low or low in seen_base:
                return
            seen_base.add(low)
            base_cohosts.append(canon)

        for hint_name in self._parse_creator_hints(creator_hints):
            _add_base(hint_name)
        meta_cohosts = meta.get("video_cohosts")
        if isinstance(meta_cohosts, list):
            for mc in meta_cohosts:
                _add_base(str(mc))

        for src_txt in (
            video_title,
            meta.get("video_description"),
            Path(source_path).stem if source_path else None,
            Path(job.input.file_path).stem if job.input.file_path else None,
        ):
            for name in extract_cohosts_from_text(src_txt, main_streamer=streamer_name):
                _add_base(name)

        num = len(moments or [])
        per_clip: List[List[str]] = []
        for idx in range(num):
            clip_list = list(base_cohosts)
            clip_seen = set(seen_base)

            def _add_clip(raw_name: Optional[str]) -> None:
                if not raw_name:
                    return
                canon = canonicalize_creator_name(raw_name) or raw_name.strip()
                low = canon.lower()
                if not canon or low == main_low or low in clip_seen:
                    return
                clip_seen.add(low)
                clip_list.append(canon)

            if face_creators and idx < len(face_creators):
                for fc_name in face_creators[idx]:
                    _add_clip(fc_name)

            ocr_txt = ocr_texts[idx] if (ocr_texts and idx < len(ocr_texts)) else ""
            if ocr_txt and moments:
                seg_clean = self._strip_sensitive_from_caption((moments[idx].transcript_segment or "").strip())
                spoken_cands = self._extract_transcript_guest_names(seg_clean, streamer_name=streamer_name)
                for name in extract_ocr_confirmed_names(ocr_txt, spoken_cands, main_streamer=streamer_name):
                    _add_clip(name)
            per_clip.append(clip_list)
        return per_clip

    @staticmethod
    def _is_audio_only_source(source_path: str, video_info: Optional[Dict[str, Any]] = None) -> bool:
        """True for audio-only scans OR low-res `_scan.*` proxies that should fetch 1080p clips on render."""
        if not source_path:
            return False
        name = Path(source_path).name.lower()
        if "_scan." in name:
            return True
        if Path(source_path).suffix.lower() in SUPPORTED_AUDIO_EXTS:
            return True
        if video_info is not None and int(video_info.get("width", 0) or 0) <= 0:
            return True
        return False

    @staticmethod
    def _compute_clip_bounds(
        moment: Moment,
        config,
        video_dur: float,
        exact_bounds: bool = False,
    ) -> tuple[float, float]:
        pad_before = 0.0 if exact_bounds else 2.0
        pad_after = 0.0 if exact_bounds else 2.0
        clip_start = max(0.0, float(moment.start_time) - pad_before)
        clip_end = (
            min(video_dur, float(moment.end_time) + pad_after)
            if video_dur > 0
            else float(moment.end_time) + pad_after
        )
        duration = clip_end - clip_start
        if not exact_bounds:
            if duration < config.min_duration:
                clip_end = (
                    min(video_dur, clip_start + config.min_duration)
                    if video_dur > 0
                    else clip_start + config.min_duration
                )
                if (clip_end - clip_start) < config.min_duration and clip_start > 0:
                    clip_start = max(0.0, clip_end - config.min_duration)
            elif duration > config.max_duration:
                clip_end = clip_start + config.max_duration
        return clip_start, clip_end

    @staticmethod
    def _shift_transcript_for_segment(
        transcript: List[Dict],
        offset: float,
        win_start: float,
        win_end: float,
    ) -> List[Dict]:
        shifted: List[Dict] = []
        for seg in transcript:
            s0 = float(seg.get("start", 0.0))
            s1 = float(seg.get("end", 0.0))
            if s1 <= win_start or s0 >= win_end:
                continue
            words = []
            for w in seg.get("words") or []:
                words.append({
                    **w,
                    "start": max(0.0, float(w.get("start", 0.0)) - offset),
                    "end": max(0.0, float(w.get("end", 0.0)) - offset),
                })
            shifted.append({
                **seg,
                "start": max(0.0, s0 - offset),
                "end": max(0.0, s1 - offset),
                "words": words,
            })
        return shifted

    @staticmethod
    def _source_cache_key(job: ClipJob, source_path: str) -> Optional[str]:
        cfg = job.input.clip_config
        r_start = getattr(cfg, "clip_range_start", None)
        r_end = getattr(cfg, "clip_range_end", None)
        if job.input.source_type != VideoSourceType.LOCAL and job.input.url:
            base = canonical_url_key(str(job.input.url))
        else:
            base = file_cache_key(source_path)
        if base and (r_start is not None or r_end is not None):
            s_tag = f"{float(r_start or 0.0):.1f}"
            e_tag = f"{float(r_end):.1f}" if r_end is not None else "end"
            return f"{base}_r_{s_tag}_{e_tag}"
        return base

    def assemble_clips(self, job: ClipJob, progress_callback=None, cancel_check=None, pause_check=None) -> List[str]:
        """
        Main pipeline: extract audio -> transcribe -> detect moments -> detect facecam -> stage preview clips.
        Rendered clips remain staged until the user explicitly downloads/exports them.
        Returns list of staged clip file paths.
        """
        try:
            source_path, transcript, video_info, cached_meta = self._prepare_pipeline(
                job,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                pause_check=pause_check,
                generate_hooks=False,
            )
            if not job.moments:
                return []
            return self._render_moments(
                job,
                source_path=source_path,
                transcript=transcript,
                video_info=video_info,
                cached_meta=cached_meta,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                pause_check=pause_check,
            )
        except Exception as e:
            logger.error(f"Clip assembly failed: {e}", exc_info=True)
            if progress_callback:
                progress_callback(0, "failed", f"Error: {str(e)}")
            raise

    def prepare_review(self, job: ClipJob, progress_callback=None, cancel_check=None, pause_check=None) -> List[Moment]:
        """Run Steps 1-5 (audio, transcript, moments, hooks) without rendering MP4s yet."""
        try:
            self._prepare_pipeline(
                job, progress_callback=progress_callback, cancel_check=cancel_check, pause_check=pause_check
            )
            return list(job.moments)
        except Exception as e:
            logger.error(f"Moment preparation failed: {e}", exc_info=True)
            if progress_callback:
                progress_callback(0, "failed", f"Error: {str(e)}")
            raise

    def render_approved_moments(
        self, job: ClipJob, progress_callback=None, cancel_check=None, pause_check=None
    ) -> List[str]:
        """Render only user-approved/edited moments from job.moments into staged previews."""
        try:
            source_path = job.source_video_path
            if not source_path or not os.path.exists(source_path):
                raise FileNotFoundError(f"Source video not found: {source_path}")
            src_key = self._source_cache_key(job, source_path)
            cached_meta = self.cache.load_meta(src_key)

            transcript: List[Dict] = []
            tr_cache_key = f"{src_key}_fg2" if src_key else None
            t_path = Path(job.transcript_path) if job.transcript_path else (self.temp_dir / f"{job.id}_transcript.json")
            if t_path.exists():
                transcript = self.transcriber.load_transcript(str(t_path))
            elif tr_cache_key and (cached_tr := self.cache.load_transcript(tr_cache_key)) is not None:
                transcript = cached_tr
            if transcript:
                resolved_streamer, resolved_title = self._resolve_streamer_context(job, source_path, cached_meta)
                active_creators = self._collect_active_creators(
                    job, resolved_streamer, resolved_title, cached_meta
                )
                fix_transcript_creator_spelling(transcript, active_creators=active_creators or None)

            video_info = cached_meta.get("video_info")
            if not (isinstance(video_info, dict) and video_info.get("width", 0) > 0):
                video_info = self.video_processor.probe_video(source_path)
            job.video_duration = video_info.get("duration", job.video_duration)

            return self._render_moments(
                job,
                source_path=source_path,
                transcript=transcript,
                video_info=video_info,
                cached_meta=cached_meta,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                pause_check=pause_check,
                exact_bounds=True,
            )
        except Exception as e:
            logger.error(f"Approved clip render failed: {e}", exc_info=True)
            if progress_callback:
                progress_callback(0, "failed", f"Error: {str(e)}")
            raise

    def _collect_active_creators(
        self,
        job: ClipJob,
        streamer_name: Optional[str],
        video_title: Optional[str],
        cached_meta: Optional[Dict[str, Any]],
    ) -> List[str]:
        meta = cached_meta or {}
        config = job.input.clip_config
        hint_names = self._parse_creator_hints(getattr(config, "creator_hints", None))
        active: List[str] = []
        for cand in (
            ([streamer_name] if streamer_name else [])
            + hint_names
            + list(meta.get("video_cohosts") or [])
            + extract_cohosts_from_text(video_title, main_streamer=streamer_name)
        ):
            c_name = canonicalize_creator_name(str(cand)) or str(cand).strip()
            if c_name and c_name not in active:
                active.append(c_name)
        return active

    def _prepare_pipeline(
        self,
        job: ClipJob,
        progress_callback=None,
        cancel_check=None,
        pause_check=None,
        generate_hooks: bool = True,
    ):
        def check_cancel():
            while pause_check and pause_check():
                if cancel_check and cancel_check():
                    raise RuntimeError("Job cancelled by user")
                time.sleep(0.25)
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")

        check_cancel()
        if progress_callback:
            progress_callback(0.05, "assembling", "Starting clip assembly...")

        source_path = job.source_video_path
        if not source_path or not os.path.exists(source_path):
            raise FileNotFoundError(f"Source video not found: {source_path}")

        src_key = self._source_cache_key(job, source_path)
        cached_meta = self.cache.load_meta(src_key)
        config = job.input.clip_config

        video_info = self.video_processor.probe_video(source_path)
        is_audio_only = self._is_audio_only_source(source_path, video_info)
        if not is_audio_only:
            cached_vi = cached_meta.get("video_info")
            if isinstance(cached_vi, dict) and cached_vi.get("width", 0) > 0 and cached_vi.get("height", 0) > 0:
                video_info = cached_vi
            elif video_info.get("width", 0) > 0 and video_info.get("height", 0) > 0:
                self.cache.update_meta(src_key, video_info=video_info)

        r_start_cfg = getattr(config, "clip_range_start", None)
        r_end_cfg = getattr(config, "clip_range_end", None)
        is_local_range = (
            job.input.source_type == VideoSourceType.LOCAL
            and (r_start_cfg is not None or r_end_cfg is not None)
        )
        audio_url_section_offset = (
            max(0.0, float(r_start_cfg or 0.0))
            if (is_audio_only and job.input.source_type != VideoSourceType.LOCAL and (r_start_cfg is not None or r_end_cfg is not None))
            else 0.0
        )
        if audio_url_section_offset > 0.0 and float(video_info.get("duration", 0) or 0) > 0:
            video_info = {**video_info, "duration": audio_url_section_offset + float(video_info["duration"])}
        job.video_duration = video_info['duration']

        range_start = max(0.0, float(r_start_cfg or 0.0)) if is_local_range else 0.0
        max_dur_v = float(video_info.get('duration', 0) or 0)
        range_end = (
            min(max_dur_v, float(r_end_cfg))
            if (is_local_range and r_end_cfg is not None and max_dur_v > 0)
            else (float(r_end_cfg) if (is_local_range and r_end_cfg is not None) else None)
        )

        transcript_path = self.temp_dir / f"{job.id}_transcript.json"
        job.transcript_path = str(transcript_path)
        tr_cache_key = f"{src_key}_fg2" if src_key else None
        resolved_streamer, resolved_title = self._resolve_streamer_context(job, source_path, cached_meta)
        active_creators = self._collect_active_creators(
            job, resolved_streamer, resolved_title, cached_meta
        )
        whisper_hotwords = ", ".join(
            list(dict.fromkeys(active_creators + [h.strip() for h in DEFAULT_WHISPER_CREATOR_HOTWORDS.split(",") if h.strip()]))
        )

        if transcript_path.exists():
            if progress_callback:
                progress_callback(0.15, "assembling", "Loading cached transcript...")
            transcript = self.transcriber.load_transcript(str(transcript_path))
            fix_transcript_creator_spelling(transcript, active_creators=active_creators or None)
            logger.info(f"Reused job transcript: {len(transcript)} segments")
        elif tr_cache_key and (cached_transcript := self.cache.load_transcript(tr_cache_key)) is not None:
            if progress_callback:
                progress_callback(0.45, "transcribing", "Loaded cached source transcript")
            transcript = cached_transcript
            fix_transcript_creator_spelling(transcript, active_creators=active_creators or None)
            self.transcriber.save_transcript(transcript, str(transcript_path))
            logger.info(f"Reused cached source transcript ({tr_cache_key}): {len(transcript)} segments")
        else:
            audio_path = self.temp_dir / f"{job.id}_full_audio.wav"
            if not audio_path.exists():
                if progress_callback:
                    progress_callback(
                        0.1,
                        "assembling",
                        "Extracting selected audio section..." if is_local_range else "Extracting audio...",
                    )
                ok = self.video_processor.extract_audio(
                    source_path,
                    str(audio_path),
                    start=range_start,
                    end=range_end,
                )
                if not ok:
                    logger.warning("Audio extraction returned non-zero or empty file; proceeding cautiously.")
            else:
                logger.info(f"Reusing existing audio: {audio_path}")

            check_cancel()
            if progress_callback:
                progress_callback(0.15, "transcribing", "Transcribing audio...")
            transcript = self.transcriber.transcribe_long_audio(
                str(audio_path),
                progress_callback=lambda p, s, m: progress_callback(0.15 + p * 0.3, s, m) if progress_callback else None,
                hotwords=whisper_hotwords,
            )
            shift_base = range_start if is_local_range else audio_url_section_offset
            if shift_base > 0.0:
                for seg in transcript:
                    seg['start'] = float(seg.get('start', 0.0)) + shift_base
                    seg['end'] = float(seg.get('end', 0.0)) + shift_base
                    for w in seg.get('words') or []:
                        w['start'] = float(w.get('start', 0.0)) + shift_base
                        w['end'] = float(w.get('end', 0.0)) + shift_base
            self.transcriber.save_transcript(transcript, str(transcript_path))
            if tr_cache_key:
                self.cache.save_transcript(tr_cache_key, transcript)
            # Unload Whisper before Ollama runs so both never contend for 6 GB VRAM
            self.transcriber.unload()

        check_cancel()

        if progress_callback:
            progress_callback(0.5, "detecting_moments", "Detecting moments...")

        model_name = (getattr(config, "ollama_model", None) or "qwen2.5:7b").strip() or "qwen2.5:7b"

        from .moment_detector import MomentDetector
        moment_detector = MomentDetector(model=model_name)
        det_scan_start = range_start if is_local_range else audio_url_section_offset
        det_scan_end = range_end if is_local_range else (
            float(r_end_cfg) if (is_audio_only and r_end_cfg is not None) else None
        )
        # Note: sliced URL audio starts at 0.0 on disk, so offset detected audio spike times cleanly.
        precomputed_peaks = None
        if audio_url_section_offset > 0.0:
            precomputed_peaks = [
                p + audio_url_section_offset
                for p in moment_detector._detect_audio_peaks(source_path, start_offset=0.0, end_offset=None)
            ]
        moments = moment_detector.detect_moments(
            transcript, video_info, config,
            progress_callback=lambda p, s, m: progress_callback(0.5 + p * 0.2, s, m) if progress_callback else None,
            cancel_check=cancel_check,
            pause_check=pause_check,
            source_path=source_path,
            scan_start=det_scan_start,
            scan_end=det_scan_end,
            audio_peaks=precomputed_peaks,
            known_participants=active_creators,
        )
        job.moments = moments

        if not moments:
            logger.warning("No moments detected")
            if progress_callback:
                progress_callback(1.0, "assembling", "No moments found")
            return source_path, transcript, video_info, cached_meta

        check_cancel()
        if generate_hooks and config.enable_hook_banner:
            streamer_name, video_title = self._resolve_streamer_context(job, source_path, cached_meta)
            vis_done = False
            reusable_face_creators: Optional[List[List[str]]] = None
            if (
                bool(getattr(config, "enable_visual_hooks", False))
                and not self._is_audio_only_source(source_path, video_info)
            ):
                if progress_callback:
                    progress_callback(0.71, "detecting_moments", "Analyzing visual context for hook captions...")
                vis_done, reusable_face_creators = self._generate_visual_hooks_for_moments(
                    job=job,
                    moments=moments,
                    frame_sources=[
                        (source_path, max(0.0, float(m.start_time)), max(float(m.start_time) + 0.5, float(m.end_time)))
                        for m in moments
                    ],
                    config=config,
                    streamer_name=streamer_name,
                    video_title=video_title,
                    cached_meta=cached_meta,
                    audio_peaks=precomputed_peaks,
                    progress_callback=progress_callback,
                    cancel_check=check_cancel,
                )

            if not vis_done or any(not (m.hook_text or "").strip() for m in moments):
                clip_cohosts = self._resolve_cohosts_context(
                    job,
                    source_path=source_path,
                    streamer_name=streamer_name,
                    video_title=video_title,
                    moments=moments,
                    cached_meta=cached_meta,
                    face_creators=reusable_face_creators,
                    creator_hints=getattr(config, "creator_hints", None),
                )
                if progress_callback:
                    progress_callback(0.71, "detecting_moments", "Generating hook captions...")
                generated = self._generate_hooks_for_moments(
                    moments,
                    enable_hook_banner=bool(config.enable_hook_banner),
                    enable_emojis=bool(config.enable_emojis),
                    model=model_name,
                    streamer_name=streamer_name,
                    video_title=video_title,
                    clip_cohosts=clip_cohosts,
                    cancel_check=check_cancel,
                )
                for idx, m in enumerate(moments):
                    if not (m.hook_text or "").strip() and idx < len(generated) and generated[idx]:
                        m.hook_text = generated[idx]

        self._unload_ollama(model=model_name)
        return source_path, transcript, video_info, cached_meta

    def _render_moments(
        self,
        job: ClipJob,
        source_path: str,
        transcript: List[Dict],
        video_info: Dict,
        cached_meta: Dict,
        progress_callback=None,
        cancel_check=None,
        pause_check=None,
        exact_bounds: bool = False,
    ) -> List[str]:
        def check_cancel():
            while pause_check and pause_check():
                if cancel_check and cancel_check():
                    raise RuntimeError("Job cancelled by user")
                time.sleep(0.25)
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")

        check_cancel()
        src_key = self._source_cache_key(job, source_path)
        config = job.input.clip_config
        moments = list(job.moments)
        if not moments:
            return []

        probed_src = self.video_processor.probe_video(source_path)
        audio_only_url = (
            job.input.source_type != VideoSourceType.LOCAL
            and bool(job.input.url)
            and self._is_audio_only_source(source_path, probed_src)
        )
        # If Step 1 downloaded audio-only for a long VOD, fetch ONLY the winning 1080p clip sections now.
        clip_sources: Dict[int, tuple[str, Dict[str, Any], float, float, float]] = {}
        detect_src_path = source_path
        detect_video_info = video_info
        if audio_only_url:
            from .downloader import VideoDownloader
            sec_downloader = VideoDownloader(output_dir=str(self.temp_dir), cache=self.cache)
            vod_dur = float(job.video_duration or video_info.get("duration") or 0.0)
            bounds_list = [self._compute_clip_bounds(m, config, vod_dur, exact_bounds) for m in moments]
            if (
                len(moments) >= 8
                and 0.0 < vod_dur <= 5400.0
                and hasattr(sec_downloader, "download_full_vod_for_batch")
            ):
                if progress_callback:
                    progress_callback(
                        0.71,
                        "assembling",
                        f"Downloading 1080p stream once for {len(moments)} clips (faster than {len(moments)} section fetches)...",
                    )
                full_vod = sec_downloader.download_full_vod_for_batch(
                    str(job.input.url),
                    job.id,
                    cancel_check=check_cancel,
                    pause_check=pause_check,
                )
                full_info = self.video_processor.probe_video(full_vod)
                for idx, (c_start, c_end) in enumerate(bounds_list):
                    clip_sources[idx] = (full_vod, full_info, 0.0, c_start, c_end)
            else:
                dl_lock = threading.Lock()
                done_dl = 0

                def fetch_one_section(idx_and_bounds):
                    idx, (c_start, c_end) = idx_and_bounds
                    check_cancel()
                    dl_start = max(0.0, c_start - 2.0)
                    dl_end = min(vod_dur, c_end + 2.0) if vod_dur > 0 else (c_end + 2.0)
                    seg_path = sec_downloader.download_clip_section(
                        str(job.input.url), job.id, idx, dl_start, dl_end,
                        cancel_check=check_cancel,
                        pause_check=pause_check,
                    )
                    seg_info = self.video_processor.probe_video(seg_path)
                    return idx, seg_path, seg_info, dl_start, c_start, c_end

                if progress_callback:
                    progress_callback(
                        0.71,
                        "assembling",
                        f"Fetching {len(moments)} 1080p clip sections (skipping full VOD)...",
                    )
                max_dl_workers = max(1, min(3, len(moments)))
                with ThreadPoolExecutor(max_workers=max_dl_workers) as dl_pool:
                    futs = [dl_pool.submit(fetch_one_section, (idx, b)) for idx, b in enumerate(bounds_list)]
                    for fut in as_completed(futs):
                        idx, seg_path, seg_info, dl_start, c_start, c_end = fut.result()
                        clip_sources[idx] = (seg_path, seg_info, dl_start, c_start, c_end)
                        if progress_callback:
                            with dl_lock:
                                done_dl += 1
                                pct = 0.71 + (done_dl / max(1, len(moments))) * 0.06
                                progress_callback(
                                    pct,
                                    "assembling",
                                    f"Fetched 1080p section {done_dl}/{len(moments)}...",
                                )
            if 0 in clip_sources:
                detect_src_path, detect_video_info, _, _, _ = clip_sources[0]

        custom_gp_mode = bool(getattr(config, "enable_custom_gameplay", False))
        gameplay_pool: List[str] = []
        gp_durations: Dict[str, float] = {}
        facecam_crop = None
        manual_fc_override = bool(config.facecam_crop_w > 0 and config.facecam_crop_h > 0)
        fc_detector = None

        if custom_gp_mode:
            config.layout_mode = LayoutMode.SPLIT_50
            gameplay_pool = self._resolve_gameplay_pool(config)
            if not gameplay_pool:
                raise ValueError(
                    "Kick / Custom Gameplay mode requires at least 1 gameplay clip. "
                    "Upload 10-20 gameplay clips or select a gameplay folder."
                )
            random.shuffle(gameplay_pool)
            logger.info(f"Kick / Custom Gameplay mode active with {len(gameplay_pool)} gameplay clips")

            if not getattr(config, "kick_full_frame_streamer", False):
                if config.facecam_crop_w > 0 and config.facecam_crop_h > 0:
                    facecam_crop = {
                        "x": config.facecam_crop_x,
                        "y": config.facecam_crop_y,
                        "w": config.facecam_crop_w,
                        "h": config.facecam_crop_h,
                    }
                else:
                    cached_fc = cached_meta.get("facecam")
                    if isinstance(cached_fc, dict) and cached_fc.get("w", 0) > 0 and cached_fc.get("h", 0) > 0:
                        src_area = max(1, int(video_info.get("width", 0)) * int(video_info.get("height", 0)))
                        if (cached_fc["w"] * cached_fc["h"]) <= src_area * 0.32:
                            facecam_crop = dict(cached_fc)
                            logger.info(f"Reused cached Kick facecam inset: {facecam_crop}")
                    else:
                        if progress_callback:
                            progress_callback(0.77, "assembling", "Checking stream for facecam inset...")
                        try:
                            from .facecam_detector import FacecamDetector
                            fc_detector = FacecamDetector()
                            detection = fc_detector.detect_from_video(detect_src_path)
                            src_area = max(1, int(detect_video_info.get("width", 0)) * int(detect_video_info.get("height", 0)))
                            if (
                                detection
                                and detection.get("success")
                                and detection.get("confidence", 0) >= 0.5
                                and (detection["w"] * detection["h"]) <= src_area * 0.32
                            ):
                                facecam_crop = {
                                    "x": detection["x"],
                                    "y": detection["y"],
                                    "w": detection["w"],
                                    "h": detection["h"],
                                }
                                self.cache.update_meta(src_key, facecam=facecam_crop)
                        except Exception as e:
                            logger.warning(f"Kick facecam check skipped ({e}); using full stream frame for top 50%")
            else:
                logger.info("Full-frame Kick streamer enabled for top 50% half")
        elif config.enable_facecam:
            if config.facecam_crop_w > 0 and config.facecam_crop_h > 0:
                facecam_crop = {
                    "x": config.facecam_crop_x,
                    "y": config.facecam_crop_y,
                    "w": config.facecam_crop_w,
                    "h": config.facecam_crop_h,
                }
            elif isinstance(cached_meta.get("facecam"), dict) and cached_meta["facecam"].get("w", 0) > 0:
                facecam_crop = dict(cached_meta["facecam"])
                config.facecam_crop_x = facecam_crop["x"]
                config.facecam_crop_y = facecam_crop["y"]
                config.facecam_crop_w = facecam_crop["w"]
                config.facecam_crop_h = facecam_crop["h"]
                logger.info(f"Reused cached auto facecam: {facecam_crop}")
            else:
                if progress_callback:
                    progress_callback(0.77, "assembling", "Auto-detecting facecam region...")
                try:
                    from .facecam_detector import FacecamDetector
                    fc_detector = FacecamDetector()
                    detection = fc_detector.detect_from_video(detect_src_path)
                    if detection and detection.get("success") and detection.get("confidence", 0) >= 0.5:
                        config.facecam_crop_x = detection["x"]
                        config.facecam_crop_y = detection["y"]
                        config.facecam_crop_w = detection["w"]
                        config.facecam_crop_h = detection["h"]
                        facecam_crop = {
                            "x": detection["x"],
                            "y": detection["y"],
                            "w": detection["w"],
                            "h": detection["h"],
                        }
                        self.cache.update_meta(src_key, facecam=facecam_crop)
                        logger.info(
                            f"Auto-detected facecam: {detection['w']}x{detection['h']} "
                            f"at ({detection['x']}, {detection['y']}) conf={detection['confidence']:.3f}"
                        )
                    else:
                        logger.warning("Facecam auto-detection failed or low confidence; falling back to background_fill")
                        config.layout_mode = LayoutMode.BACKGROUND_FILL
                        config.enable_facecam = False
                except Exception as e:
                    logger.error(f"Facecam auto-detection error: {e}")
                    config.layout_mode = LayoutMode.BACKGROUND_FILL
                    config.enable_facecam = False

        check_cancel()
        if progress_callback:
            progress_callback(0.75, "assembling", f"Creating {len(moments)} clips...")

        model_name = (getattr(config, "ollama_model", None) or "qwen2.5:7b").strip() or "qwen2.5:7b"
        streamer_name, video_title = self._resolve_streamer_context(job, source_path, cached_meta)
        ocr_samples: List[tuple[str, float]] = []
        face_windows: List[tuple[str, float, float]] = []
        ocr_texts: List[str] = []
        face_creators: List[List[str]] = []
        visual_hooks_enabled = bool(getattr(config, "enable_visual_hooks", False))
        visual_all_resolved = False
        hooks: List[Optional[str]] = [
            (m.hook_text.strip() if (config.enable_hook_banner and m.hook_text and m.hook_text.strip()) else None)
            for m in moments
        ]

        if config.enable_hook_banner and any(not (m.hook_text or "").strip() for m in moments):
            for idx, m in enumerate(moments):
                if audio_only_url and idx in clip_sources:
                    s_path, s_info, dl_s, c_s, c_e = clip_sources[idx]
                    local_s = max(0.0, c_s - dl_s)
                    local_e = max(local_s + 0.5, c_e - dl_s)
                    local_mid = (local_s + local_e) * 0.5
                    ocr_samples.append((s_path, local_mid))
                    face_windows.append((s_path, local_s, local_e))
                else:
                    s_t = max(0.0, float(m.start_time))
                    e_t = max(s_t + 0.5, float(m.end_time))
                    local_mid = (s_t + e_t) * 0.5
                    ocr_samples.append((source_path, local_mid))
                    face_windows.append((source_path, s_t, e_t))

            if visual_hooks_enabled:
                visual_all_resolved, reused_faces = self._generate_visual_hooks_for_moments(
                    job=job,
                    moments=moments,
                    frame_sources=face_windows,
                    config=config,
                    streamer_name=streamer_name,
                    video_title=video_title,
                    cached_meta=cached_meta,
                    progress_callback=progress_callback,
                    cancel_check=check_cancel,
                )
                if reused_faces is not None:
                    face_creators = reused_faces

            still_pending = any(not (m.hook_text or "").strip() for m in moments)
            if not visual_hooks_enabled or still_pending:
                ocr_texts = self.video_processor.ocr_clip_samples(ocr_samples)
                if not face_creators:
                    try:
                        from .creator_detector import CreatorDetector

                        all_cands, ch_urls = self._gather_creator_candidates(
                            config=config,
                            source_path=source_path,
                            streamer_name=streamer_name,
                            video_title=video_title,
                            cached_meta=cached_meta,
                        )
                        creator_detector = CreatorDetector()
                        face_creators = creator_detector.detect_creators_across_clip_windows(
                            face_windows,
                            candidate_names=all_cands,
                            channel_urls=ch_urls or None,
                        )
                    except Exception as exc:
                        logger.debug("CreatorDetector face pass skipped: %s", exc)

        if not visual_hooks_enabled:
            clip_cohosts = self._resolve_cohosts_context(
                job,
                source_path=source_path,
                streamer_name=streamer_name,
                video_title=video_title,
                ocr_texts=ocr_texts,
                moments=moments,
                cached_meta=cached_meta,
                face_creators=face_creators,
                creator_hints=getattr(config, "creator_hints", None),
            )
            hooks = self._generate_hooks_for_moments(
                moments,
                enable_hook_banner=bool(config.enable_hook_banner),
                enable_emojis=bool(config.enable_emojis),
                model=model_name,
                streamer_name=streamer_name,
                video_title=video_title,
                clip_cohosts=clip_cohosts,
                cancel_check=check_cancel,
            )
            for idx, moment in enumerate(moments):
                if idx < len(clip_cohosts) and clip_cohosts[idx]:
                    merged_p = list(dict.fromkeys(([streamer_name] if streamer_name else []) + clip_cohosts[idx] + list(moment.participants or [])))
                    moment.participants = [p for p in merged_p if p]
                if idx < len(hooks) and hooks[idx] and not (moment.hook_text or "").strip():
                    moment.hook_text = hooks[idx]
        elif config.enable_hook_banner and any(not (m.hook_text or "").strip() for m in moments):
            # Partial/unavailable visual fallback: fill ONLY still-empty hooks without overwriting existing metadata or approved hooks
            clip_cohosts = self._resolve_cohosts_context(
                job,
                source_path=source_path,
                streamer_name=streamer_name,
                video_title=video_title,
                ocr_texts=ocr_texts,
                moments=moments,
                cached_meta=cached_meta,
                face_creators=face_creators,
                creator_hints=getattr(config, "creator_hints", None),
            )
            hooks = self._generate_hooks_for_moments(
                moments,
                enable_hook_banner=bool(config.enable_hook_banner),
                enable_emojis=bool(config.enable_emojis),
                model=model_name,
                streamer_name=streamer_name,
                video_title=video_title,
                clip_cohosts=clip_cohosts,
                cancel_check=check_cancel,
            )
            for idx, moment in enumerate(moments):
                if idx < len(hooks) and hooks[idx] and not (moment.hook_text or "").strip():
                    moment.hook_text = hooks[idx]
        if config.enable_hook_banner:
            hooks = [
                (m.hook_text.strip() if (m.hook_text and m.hook_text.strip()) else hooks[i])
                for i, m in enumerate(moments)
            ]

        if facecam_crop is not None and not manual_fc_override and fc_detector is None:
            try:
                from .facecam_detector import FacecamDetector
                fc_detector = FacecamDetector()
            except Exception as exc:
                logger.debug("Per-clip facecam tracker init skipped: %s", exc)

        render_tasks = []
        used_gp_ranges: Dict[str, List[tuple]] = {}
        for idx, moment in enumerate(moments):
            t_fc_crop = facecam_crop
            if audio_only_url and idx in clip_sources:
                seg_path, seg_info, dl_start, c_start, c_end = clip_sources[idx]
                local_start = max(0.0, c_start - dl_start)
                seg_dur = float(seg_info.get("duration") or 0.0)
                local_end = min(seg_dur, c_end - dl_start) if seg_dur > 0 else max(local_start + 1.0, c_end - dl_start)
                clip_src = seg_path
                clip_info = seg_info
                clip_moment = moment.model_copy(update={"start_time": local_start, "end_time": local_end})
                clip_transcript = self._shift_transcript_for_segment(transcript, dl_start, c_start, c_end)
                clip_exact = True
            else:
                clip_src = source_path
                clip_info = video_info
                clip_moment = moment
                clip_transcript = transcript
                clip_exact = exact_bounds

            if fc_detector is not None and facecam_crop is not None and not manual_fc_override:
                try:
                    win_s = max(0.0, float(clip_moment.start_time) - 2.0)
                    win_e = float(clip_moment.end_time) + 2.0
                    t_fc_crop = fc_detector.detect_for_clip(clip_src, win_s, win_e, facecam_crop)
                except Exception as exc:
                    logger.debug("Per-clip facecam check failed for clip %s: %s", idx + 1, exc)

            gp_path = None
            gp_start = 0.0
            if custom_gp_mode and gameplay_pool:
                gp_path = gameplay_pool[idx % len(gameplay_pool)]
                if gp_path not in gp_durations:
                    try:
                        gp_durations[gp_path] = float(self.video_processor.probe_video(gp_path).get("duration", 0) or 0)
                    except Exception:
                        gp_durations[gp_path] = 0.0
                gp_dur = gp_durations[gp_path]
                est_clip_dur = min(config.max_duration, max(config.min_duration, (moment.end_time - moment.start_time) + 4.0))
                gp_start = self._pick_non_overlapping_start(
                    gp_dur, est_clip_dur, used_gp_ranges.setdefault(gp_path, [])
                )
            render_tasks.append(
                (idx, clip_moment, hooks[idx], gp_path, gp_start, t_fc_crop, clip_src, clip_info, clip_transcript, clip_exact)
            )

        results_by_idx: Dict[int, Optional[str]] = {}
        job.clips = []
        job.failed_clip_indices = []
        progress_lock = threading.Lock()
        completed_renders = 0

        def run_render(task):
            check_cancel()
            (
                t_idx,
                t_moment,
                t_hook,
                t_gp_path,
                t_gp_start,
                t_fc,
                t_src,
                t_info,
                t_transcript,
                t_exact,
            ) = task
            return t_idx, self._create_single_clip(
                job, t_moment, t_idx, t_src, t_transcript,
                facecam_crop=t_fc, hook_text=t_hook,
                gameplay_path=t_gp_path, gameplay_start=t_gp_start,
                src_info=t_info,
                exact_bounds=t_exact,
                cancel_check=cancel_check,
                pause_check=pause_check,
            )

        max_workers = min(2, len(render_tasks))
        if max_workers <= 1:
            for task in render_tasks:
                check_cancel()
                if progress_callback:
                    pct = 0.75 + (completed_renders / max(1, len(render_tasks))) * 0.2
                    progress_callback(pct, "assembling", f"Creating clip {completed_renders + 1}/{len(render_tasks)}...")
                r_idx, r_path = run_render(task)
                results_by_idx[r_idx] = r_path
                completed_renders += 1
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(run_render, task) for task in render_tasks]
                for fut in as_completed(futures):
                    r_idx, r_path = fut.result()
                    with progress_lock:
                        results_by_idx[r_idx] = r_path
                        completed_renders += 1
                        if progress_callback:
                            pct = 0.75 + (completed_renders / max(1, len(render_tasks))) * 0.2
                            progress_callback(pct, "assembling", f"Rendered {completed_renders}/{len(render_tasks)} clips...")

        clip_paths: List[str] = []
        for idx in range(len(moments)):
            cp = results_by_idx.get(idx)
            if cp:
                clip_paths.append(cp)
                job.clips.append(cp)
            else:
                job.failed_clip_indices.append(idx)

        self._cleanup_temp(job.id)
        if progress_callback:
            progress_callback(1.0, "assembling", f"Complete! Created {len(clip_paths)} clips")
        return clip_paths

    @staticmethod
    def _resolve_gameplay_pool(config) -> List[str]:
        """Collect valid gameplay clip paths from explicit paths, folder, or saved pool."""
        seen = set()
        resolved: List[str] = []

        def add_file(p: str):
            norm = os.path.normpath(p)
            if norm not in seen and os.path.isfile(norm) and Path(norm).suffix.lower() in SUPPORTED_VIDEO_EXTS:
                seen.add(norm)
                resolved.append(norm)

        for p in (getattr(config, "gameplay_paths", None) or []):
            if p:
                add_file(p)

        folder = getattr(config, "gameplay_folder", None)
        if folder:
            cleaned = folder.strip().strip('"').strip("'")
            if os.path.isfile(cleaned):
                add_file(cleaned)
            elif os.path.isdir(cleaned):
                for item in sorted(Path(cleaned).iterdir()):
                    if item.is_file():
                        add_file(str(item))

        if not resolved and GAMEPLAY_POOL_DIR.is_dir():
            for item in sorted(GAMEPLAY_POOL_DIR.iterdir()):
                if item.is_file():
                    add_file(str(item))

        return resolved

    @staticmethod
    def _pick_non_overlapping_start(
        gp_dur: float,
        clip_dur: float,
        used_ranges: List[tuple],
    ) -> float:
        """Pick a random non-overlapping cut offset from a multi-minute gameplay video when available."""
        if gp_dur <= clip_dur + 1.0:
            return 0.0

        occupied = sorted((max(0.0, s), min(gp_dur, e)) for s, e in used_ranges)
        free = []
        cursor = 0.0
        for s, e in occupied:
            if s - cursor >= clip_dur:
                free.append((cursor, s))
            cursor = max(cursor, e)
        if gp_dur - cursor >= clip_dur:
            free.append((cursor, gp_dur))

        if free:
            interval_s, interval_e = random.choices(
                free,
                weights=[max(1, int((b - a) // clip_dur)) for a, b in free],
                k=1,
            )[0]
            span = interval_e - interval_s
            total_slots = max(1, int(span // clip_dur))
            slot_idx = random.randint(0, total_slots - 1)
            slack = max(0.0, span - total_slots * clip_dur)
            jitter = round(random.uniform(0.0, slack), 2) if slack > 0.01 else 0.0
            start = round(
                min(interval_e - clip_dur, interval_s + slot_idx * clip_dur + jitter),
                2,
            )
        else:
            start = round(random.uniform(0.0, gp_dur - clip_dur), 2)

        used_ranges.append((start, start + clip_dur))
        return start

    def _create_single_clip(
        self,
        job: ClipJob,
        moment: Moment,
        idx: int,
        source_path: str,
        transcript: List[Dict],
        facecam_crop: Optional[Dict[str, int]] = None,
        hook_text: Optional[str] = None,
        gameplay_path: Optional[str] = None,
        gameplay_start: float = 0.0,
        src_info: Optional[Dict[str, Any]] = None,
        exact_bounds: bool = False,
        cancel_check=None,
        pause_check=None,
    ) -> Optional[str]:
        """Create a single clip with optional subtitles, facecam, and hook caption."""
        config = job.input.clip_config
        video_dur = float(
            (src_info or {}).get("duration") or job.video_duration or 0.0
        )
        clip_start, clip_end = self._compute_clip_bounds(
            moment, config, video_dur, exact_bounds=exact_bounds
        )

        if clip_end <= clip_start:
            logger.error(f"Clip {idx} invalid range {clip_start}..{clip_end}")
            return None

        safe_cat = re.sub(r'[^a-zA-Z0-9_-]+', '_', (moment.category or 'moment').strip()).strip('_') or 'moment'
        staged_dir = self.staging_dir / job.id
        staged_dir.mkdir(parents=True, exist_ok=True)
        clip_path = staged_dir / f"{job.id}_clip{idx+1}_{safe_cat}.mp4"
        temp_clip = self.temp_dir / f"{job.id}_clip{idx+1}_temp.mp4"

        caption_ass_path = None
        if getattr(config, "enable_subtitles", False):
            censor = getattr(config, "censor_profanity", True)
            caption_segments = self._get_caption_segments(
                transcript, clip_start, clip_end, censor=censor
            )
            if caption_segments:
                sub_vy_override = None
                if getattr(config, "layout_mode", None) == LayoutMode.BACKGROUND_FILL:
                    probe = src_info if (src_info and src_info.get("width") and src_info.get("height")) else None
                    if probe is None:
                        try:
                            probe = self.video_processor.probe_video(source_path)
                        except Exception:
                            probe = None
                    if probe:
                        sw = max(1, int(probe.get("width") or 1920))
                        sh = max(1, int(probe.get("height") or 1080))
                        fg_h = max(2, int(round(sh * min(1080.0 / sw, 1920.0 / sh))))
                        fg_top_y = (1920.0 - fg_h) / 2.0
                        fg_bottom_y = (1920.0 + fg_h) / 2.0
                        if fg_top_y >= 220 and fg_bottom_y <= 1680:
                            min_sub_vy = min(0.86, (fg_bottom_y + 100.0) / 1920.0)
                            cur_sub_vy = float(getattr(config, "subtitle_vertical_position", 0.42))
                            sub_vy_override = max(cur_sub_vy, min_sub_vy)
                caption_ass_path = self._write_ass_sentences(
                    caption_segments, job.id, idx, config=config, vy_override=sub_vy_override
                )

        is_kick_source = (
            job.input.source_type in (VideoSourceType.KICK, VideoSourceType.LOCAL)
            or "kick.com" in str(job.input.url or "").lower()
        )
        try:
            success = self.video_processor.cut_video(
                source_path,
                str(temp_clip),
                clip_start,
                clip_end,
                config,
                facecam_path=None,
                hook_text=hook_text,
                caption_ass_path=caption_ass_path,
                facecam_crop=facecam_crop,
                gameplay_path=gameplay_path,
                gameplay_start=gameplay_start,
                src_info=src_info,
                cancel_check=cancel_check,
                pause_check=pause_check,
                allow_kick_overlay=is_kick_source,
            )
        except ValueError as e:
            logger.error(f"Clip {idx} failed: {e}")
            return None

        if not success:
            logger.error(f"Failed to cut clip {idx}")
            return None

        try:
            shutil.move(str(temp_clip), str(clip_path))
            return str(clip_path)
        except OSError:
            logger.exception("Failed to move rendered clip %s into output path %s", idx + 1, clip_path)
            return None

    @staticmethod
    def _censor_sensitive_words(text: str) -> str:
        """Mask sensitive profanity/slurs in subtitles (e.g. 'fuck' -> 'f***')."""
        if not text:
            return text
        return _SENSITIVE_WORD_RE.sub(_mask_sensitive_match, text)

    @staticmethod
    def _strip_sensitive_from_caption(text: str) -> str:
        """Remove sensitive or censored profanity words completely from hook captions."""
        if not text:
            return text

        def _is_bad(tok: str) -> bool:
            return bool(
                _SENSITIVE_WORD_RE.fullmatch(tok)
                or _MASKED_PROFANITY_RE.fullmatch(tok)
            )

        cleaned = re.sub(
            r"\b(what|who|where|how|why)\s+the\s+([^\s.,!?]+)",
            lambda m: m.group(1) if _is_bad(m.group(2)) else m.group(0),
            text,
            flags=re.IGNORECASE,
        )
        cleaned = _SENSITIVE_WORD_RE.sub("", cleaned)
        cleaned = _MASKED_PROFANITY_RE.sub("", cleaned)
        cleaned = re.sub(r"\s+([,.;!?])", r"\1", cleaned)
        cleaned = re.sub(r"([,.;])\s*([,.!?])", r"\2", cleaned)
        cleaned = re.sub(r"^\s*[,.;:-]+\s*", "", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        if cleaned:
            for idx, ch in enumerate(cleaned):
                if ch.isalpha():
                    cleaned = cleaned[:idx] + ch.upper() + cleaned[idx + 1:]
                    break
        return cleaned

    def _get_caption_segments(
        self,
        transcript: List[Dict],
        clip_start: float,
        clip_end: float,
        censor: bool = True,
    ) -> List[Dict]:
        """Extract relevant transcript segments for captioning without dropping zero-duration aligned words."""
        duration = clip_end - clip_start
        segments = []
        for seg in transcript:
            if seg['end'] > clip_start and seg['start'] < clip_end:
                words = []
                for w in seg.get('words', []):
                    raw_s = float(w['start'])
                    raw_e = float(w['end'])
                    raw_word = str(w.get('word', ''))
                    if raw_e >= clip_start and raw_s < clip_end and raw_word.strip():
                        ws = max(0.0, raw_s - clip_start)
                        we = min(duration, max(ws + 0.08, raw_e - clip_start))
                        if we > ws:
                            word_val = self._censor_sensitive_words(raw_word) if censor else raw_word
                            words.append({'word': word_val, 'start': ws, 'end': we})
                s = max(0.0, float(seg['start']) - clip_start)
                e = min(duration, float(seg['end']) - clip_start)
                if e > s:
                    seg_text = self._censor_sensitive_words(seg['text']) if censor else seg['text']
                    segments.append({
                        'start': s,
                        'end': e,
                        'text': seg_text,
                        'words': words,
                    })
        return segments

    @staticmethod
    def _hex_to_ass_color(hex_color: str) -> str:
        raw = (hex_color or "").strip().lstrip("#")
        if len(raw) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in raw):
            rr, gg, bb = raw[0:2], raw[2:4], raw[4:6]
            return f"&H00{bb.upper()}{gg.upper()}{rr.upper()}&"
        return "&H0015CCFA&"

    @staticmethod
    def _escape_ass_text(text: str) -> str:
        return text.replace('\\', '\\\\').replace('{', '\\{').replace('}', '\\}')

    @staticmethod
    def _format_subtitle_text(text: str) -> str:
        """Strip intrusive subtitle punctuation (quotes, commas, periods, etc.) and convert to uppercase."""
        cleaned = str(text or "")
        cleaned = re.sub(r'[,"\u201c\u201d\u2018\u2019;:\u2026!?]+', '', cleaned)
        cleaned = re.sub(r'(?<!\d)\.(?!\d)', '', cleaned)
        cleaned = re.sub(r"(?<!\w)'|'(?!\w)", '', cleaned)
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        return cleaned.upper()

    def _write_ass_sentences(
        self,
        caption_segments: List[Dict],
        job_id: str,
        idx: int,
        config=None,
        vy_override: Optional[float] = None,
    ) -> str:
        """Generate ASS subtitle file with sentence-based cues."""
        ass_path = self.temp_dir / f"{job_id}_clip{idx+1}_subs.ass"
        font = getattr(config, 'subtitle_font', 'Arial') if config else 'Arial'
        fs = int(getattr(config, 'subtitle_font_size', 40) if config else 40)
        vy = float(
            vy_override
            if vy_override is not None else
            (getattr(config, 'subtitle_vertical_position', 0.75) if config else 0.75)
        )
        opacity = float(getattr(config, 'subtitle_bg_opacity', 0.6) if config else 0.6)
        style = getattr(config, 'subtitle_style', 'box') if config else 'box'
        censor = bool(getattr(config, 'censor_profanity', True)) if config else True
        hl_ass = self._hex_to_ass_color(
            getattr(config, 'subtitle_highlight_color', '#FACC15') if config else '#FACC15'
        )

        def format_sub(text: str) -> str:
            cleaned = self._censor_sensitive_words(text) if censor else text
            return self._escape_ass_text(self._format_subtitle_text(cleaned))

        margin_v = max(20, min(1800, int((1.0 - max(0.0, min(1.0, vy))) * 1920)))
        # ASS alpha: 00 is opaque, FF is fully transparent
        ass_alpha = round((1.0 - max(0.0, min(1.0, opacity))) * 255)

        if style == 'box':
            border_style = 3
            outline = 10
            shadow = 0
            outline_colour = f"&H{ass_alpha:02X}000000"
        elif style == 'word_pop':
            border_style = 1
            outline = max(3, round(fs * 0.11))
            shadow = 2
            outline_colour = "&H00000000"
        elif style == 'outline':
            border_style = 1
            outline = 3
            shadow = 0
            outline_colour = f"&H{ass_alpha:02X}000000"
        else:
            border_style = 1
            outline = 0
            shadow = 0
            outline_colour = f"&H{ass_alpha:02X}000000"

        header = f"""[Script Info]
Title: VAI Subtitles
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{fs},&H00FFFFFF,&H0000FFFF,{outline_colour},&H{ass_alpha:02X}000000,-1,0,0,0,100,100,0,0,{border_style},{outline},{shadow},2,60,60,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

        def fmt(t):
            t = max(0.0, float(t))
            h = int(t // 3600)
            m = int((t % 3600) // 60)
            s = t % 60
            return f"{h}:{m:02d}:{s:05.2f}"

        lines = [header]

        if style == 'word_pop':
            word_events = []
            for seg in caption_segments:
                words = seg.get('words') or []
                if words:
                    for w in words:
                        raw_word = (w.get('word') or '').strip()
                        if raw_word and format_sub(raw_word):
                            word_events.append({
                                'word': raw_word,
                                'start': float(w['start']),
                                'end': float(w['end']),
                            })
                else:
                    tokens = [t.strip() for t in (seg.get('text') or '').split() if t.strip() and format_sub(t.strip())]
                    if tokens and seg['end'] > seg['start']:
                        step = (seg['end'] - seg['start']) / len(tokens)
                        for idx_tok, tok in enumerate(tokens):
                            word_events.append({
                                'word': tok,
                                'start': float(seg['start']) + idx_tok * step,
                                'end': float(seg['start']) + (idx_tok + 1) * step,
                            })

            word_events.sort(key=lambda item: item['start'])

            # Group into punchy 2-3 word pop phrases without splitting awkwardly mid-pause
            pop_chunks = []
            cur_chunk = []
            for i_w, w in enumerate(word_events):
                cur_chunk.append(w)
                next_gap = (
                    word_events[i_w + 1]['start'] - w['end']
                    if i_w + 1 < len(word_events)
                    else 999.0
                )
                char_len = sum(len(x['word']) for x in cur_chunk) + max(0, len(cur_chunk) - 1)
                if (
                    len(cur_chunk) >= 3
                    or w['word'].endswith(('.', '!', '?'))
                    or (len(cur_chunk) >= 2 and char_len >= 16)
                    or next_gap > 0.35
                ):
                    pop_chunks.append({
                        'words': list(cur_chunk),
                        'start': float(cur_chunk[0]['start']),
                        'end': float(cur_chunk[-1]['end']),
                    })
                    cur_chunk = []
            if cur_chunk:
                pop_chunks.append({
                    'words': list(cur_chunk),
                    'start': float(cur_chunk[0]['start']),
                    'end': float(cur_chunk[-1]['end']),
                })

            prev_end = 0.0
            for i_chunk, chunk in enumerate(pop_chunks):
                c_start = max(prev_end, chunk['start'])
                c_end = max(c_start + 0.14, chunk['end'])
                if i_chunk + 1 < len(pop_chunks):
                    next_start = float(pop_chunks[i_chunk + 1]['start'])
                    if next_start > c_start + 0.14:
                        c_end = min(c_end, next_start)
                prev_end = c_end

                c_words = chunk['words']
                dur_ms = max(140, int(round((c_end - c_start) * 1000)))
                t1 = max(30, min(70, int(dur_ms * 0.25)))
                t2 = max(t1 + 30, min(140, int(dur_ms * 0.55)))
                fad_out = max(15, min(40, int(dur_ms * 0.15)))
                pop_in_tag = (
                    f"\\fscx75\\fscy75"
                    f"\\t(0,{t1},\\fscx112\\fscy112)"
                    f"\\t({t1},{t2},\\fscx100\\fscy100)"
                )

                if len(c_words) <= 1:
                    single_txt = format_sub(c_words[0]['word']) if c_words else ""
                    lines.append(
                        f"Dialogue: 0,{fmt(c_start)},{fmt(c_end)},Default,,0,0,0,,{{\\fad(0,{fad_out}){pop_in_tag}\\c{hl_ass}}}{single_txt}"
                    )
                    continue

                slice_start = c_start
                for k_w in range(len(c_words)):
                    is_first = k_w == 0
                    is_last = k_w == len(c_words) - 1
                    if is_last:
                        slice_end = c_end
                    else:
                        next_ws = float(c_words[k_w + 1]['start'])
                        slice_end = max(slice_start + 0.06, min(c_end - 0.04 * (len(c_words) - 1 - k_w), next_ws))
                    if slice_end <= slice_start:
                        slice_end = slice_start + 0.06

                    tagged_parts = []
                    for j_w, item_w in enumerate(c_words):
                        word_esc = format_sub(item_w['word'])
                        if j_w == k_w:
                            tagged_parts.append(f"{{\\c{hl_ass}}}{word_esc}")
                        else:
                            tagged_parts.append(f"{{\\c&HFFFFFF&}}{word_esc}")
                    phrase_ass = " ".join(tagged_parts)
                    prefix_tags = ""
                    if is_first and is_last:
                        prefix_tags = f"{{\\fad(0,{fad_out}){pop_in_tag}}}"
                    elif is_first:
                        prefix_tags = f"{{{pop_in_tag}}}"
                    elif is_last:
                        prefix_tags = f"{{\\fad(0,{fad_out})}}"

                    lines.append(
                        f"Dialogue: 0,{fmt(slice_start)},{fmt(slice_end)},Default,,0,0,0,,{prefix_tags}{phrase_ass}"
                    )
                    slice_start = slice_end

            ass_path.write_text('\n'.join(lines), encoding='utf-8')
            return str(ass_path)

        prev_cue_end = 0.0
        for seg in caption_segments:
            words = seg.get('words') or []
            if not words:
                text = format_sub(seg['text'].strip())
                cs = max(prev_cue_end, float(seg['start']))
                ce = max(cs + 0.1, float(seg['end']))
                if text and ce > cs:
                    prev_cue_end = ce
                    lines.append(f"Dialogue: 0,{fmt(cs)},{fmt(ce)},Default,,0,0,0,,{text}")
                continue

            cue_words = []
            cue_start = None
            max_words_per_cue = 5 if style == 'box' else 8
            for w in words:
                if cue_start is None:
                    cue_start = w['start']
                cue_words.append(w)
                word_text = w['word'].strip()
                is_sentence_end = word_text.endswith(('.', '!', '?'))
                if is_sentence_end or len(cue_words) >= max_words_per_cue:
                    texts = [t for t in (format_sub(x['word'].strip()) for x in cue_words if x['word'].strip()) if t]
                    if texts:
                        if style != 'box' and len(texts) > 6:
                            mid = len(texts) // 2
                            cue_text = ' '.join(texts[:mid]) + '\\N' + ' '.join(texts[mid:])
                        else:
                            cue_text = ' '.join(texts)
                        cs = max(prev_cue_end, float(cue_start))
                        cue_end = max(cs + 0.1, float(cue_words[-1]['end']))
                        prev_cue_end = cue_end
                        lines.append(f"Dialogue: 0,{fmt(cs)},{fmt(cue_end)},Default,,0,0,0,,{cue_text}")
                    cue_words = []
                    cue_start = None

            if cue_words:
                texts = [format_sub(x['word'].strip()) for x in cue_words if x['word'].strip()]
                if texts:
                    if style != 'box' and len(texts) > 6:
                        mid = len(texts) // 2
                        cue_text = ' '.join(texts[:mid]) + '\\N' + ' '.join(texts[mid:])
                    else:
                        cue_text = ' '.join(texts)
                    cs = max(prev_cue_end, float(cue_start))
                    cue_end = max(cs + 0.1, float(cue_words[-1]['end']))
                    prev_cue_end = cue_end
                    lines.append(f"Dialogue: 0,{fmt(cs)},{fmt(cue_end)},Default,,0,0,0,,{cue_text}")

        ass_path.write_text('\n'.join(lines), encoding='utf-8')
        return str(ass_path)

    _ALLOWED_HOOK_EMOJIS = ("😭", "🥀", "💀", "👀", "🔥", "❤️", "😂")
    _ALLOWED_HOOK_EMOJI_SET = frozenset(("😭", "🥀", "💀", "👀", "🔥", "❤", "😂"))
    _EMOJI_SCAN_RE = re.compile(
        r"[\U00010000-\U0010ffff\u2600-\u27bf\u2300-\u23ff\u2b00-\u2bff]\ufe0f?",
    )

    @classmethod
    def _filter_hook_emojis(cls, text: str, enable_emojis: bool = True) -> str:
        """Keep at most 2 emojis strictly from 😭🥀💀👀🔥❤️😂, or strip all emojis when disabled."""
        if not text:
            return ""
        kept_count = 0

        def _repl(match: re.Match) -> str:
            nonlocal kept_count
            token = match.group(0)
            base = token[0]
            if not enable_emojis or base not in cls._ALLOWED_HOOK_EMOJI_SET:
                return ""
            if kept_count >= 2:
                return ""
            kept_count += 1
            return "❤️" if base == "❤" else token

        cleaned = cls._EMOJI_SCAN_RE.sub(_repl, text)
        # Remove any orphan variation selectors / ZWJ left behind
        cleaned = re.sub(r"(?<!\u2764)[\ufe0f\u200d]", "", cleaned)
        cleaned = re.sub(r"[,:;]+\s*([\U00010000-\U0010ffff\u2600-\u27bf])", r" \1", cleaned)
        cleaned = re.sub(r"([A-Za-z0-9!?])([\U00010000-\U0010ffff\u2600-\u27bf])", r"\1 \2", cleaned)
        cleaned = re.sub(r"[,:;]+$", "", cleaned)
        cleaned = re.sub(r"\s+([,.!?])", r"\1", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return cleaned

    @staticmethod
    def _clean_hook_text(raw: str, enable_emojis: bool = True) -> Optional[str]:
        hook = (raw or "").split('\n')[0].strip().strip('"').strip("'").lstrip('*').strip()
        if hook.endswith('*') and not re.search(r'\b[A-Za-z]\*{2,}$', hook):
            hook = hook.rstrip('*').strip()
        hook = re.sub(r'([.!?])"+', r'\1', hook)
        hook = hook.replace('"', '').strip()
        hook = ClipAssembler._filter_hook_emojis(hook, enable_emojis=enable_emojis)
        hook = ClipAssembler._strip_sensitive_from_caption(hook)
        words = hook.split()
        if 3 <= len(words) <= 14:
            last_char = hook[-1] if hook else ''
            if last_char not in ('.', '!', '?', "'") and ord(last_char) < 0x2600:
                hook += '.'
            return hook
        return None

    @staticmethod
    def _fallback_hook_text(moment: Moment) -> str:
        raw_seg = (moment.transcript_segment or '').strip()
        parts = re.split(r'([.!?]+)', raw_seg)
        sentences = []
        for i in range(0, len(parts) - 1, 2):
            raw_t = parts[i].strip()
            punct = parts[i + 1].strip() if i + 1 < len(parts) else ''
            has_bad = bool(_SENSITIVE_WORD_RE.search(raw_t) or _MASKED_PROFANITY_RE.search(raw_t))
            clean_t = ClipAssembler._strip_sensitive_from_caption(raw_t)
            if len(clean_t.split()) >= 3:
                sentences.append((clean_t, punct, has_bad))
        complete = [s for s in sentences if s[1]]
        if complete:
            clean_complete = [s for s in complete if not s[2]] or complete
            candidates = [s for s in clean_complete if len(s[0].split()) >= 4] or clean_complete
            best_text, best_punct, _ = min(candidates, key=lambda s: len(s[0].split()))
            snippet = best_text + best_punct
            if len(snippet.split()) <= 12:
                return snippet[0].upper() + snippet[1:]
            return ' '.join(snippet.split()[:12])
        cleaned = re.sub(r'\s+', ' ', ClipAssembler._strip_sensitive_from_caption(raw_seg)).strip()
        words = cleaned.split()
        if len(words) >= 4:
            snippet = ' '.join(words[:10]).rstrip(',;:') + '...'
            return snippet[0].upper() + snippet[1:]
        clean_desc = ClipAssembler._clean_hook_description(moment.description)
        if len(clean_desc.split()) >= 3:
            return clean_desc[0].upper() + clean_desc[1:]
        return "Watch this gaming moment!"

    _GENERIC_DESC_RE = re.compile(
        r"^(?:"
        r"(?:loud|calm|funny|insane|crazy|epic|hype|random|wild)\s+(?:hype\s+|menu\s+)?(?:reaction|moment|talk|clip|banter|gameplay)s?"
        r"|high\s+energy\s+highlight(?:\s+clip)?"
        r"|3-6\s+word\s+summary.*"
        r")[.!]?$",
        re.IGNORECASE,
    )

    @classmethod
    def _clean_hook_description(cls, raw_desc: Optional[str]) -> str:
        desc = cls._strip_sensitive_from_caption((raw_desc or "").strip())
        if not desc or cls._GENERIC_DESC_RE.match(desc):
            return ""
        return desc

    _NON_GUEST_WORDS = frozenset({
        "i", "im", "ive", "ill", "id", "god", "jesus", "lord", "bro", "bruh", "chat",
        "man", "men", "dude", "guy", "guys", "fam", "yo", "hey", "hi", "hello", "bye",
        "wait", "what", "why", "who", "where", "when", "how", "yes", "yeah", "yep",
        "no", "nah", "nope", "ok", "okay", "omg", "lol", "lmao", "wtf", "please",
        "stop", "look", "listen", "sorry", "damn", "heck", "calm", "chill", "real",
        "gta", "grand", "theft", "auto", "vice", "city", "los", "santos", "angeles",
        "liberty", "america", "american", "usa", "uk", "youtube", "twitch", "kick",
        "tiktok", "discord", "instagram", "twitter", "reddit", "xbox", "playstation",
        "sony", "nintendo", "steam", "pc", "ai", "npc", "fps", "hud", "afk", "vip",
        "hawaii", "honolulu", "miami", "florida", "california", "texas", "york", "vegas", "dubai",
        "london", "paris", "tokyo", "india", "canada", "mexico", "australia", "europe", "asia",
        "times", "square", "starbucks", "rodeo", "target", "walmart", "mcdonalds", "chipotle",
        "uber", "lyft", "iphone", "chicago", "atlanta", "seattle", "boston", "orlando", "ohio",
        "nobu", "innout", "wingstop", "canes", "chickfila",
        "police", "cops", "cop", "fbi", "swat", "sir", "miss", "mr", "mrs", "dr",
        "coach", "boss", "king", "queen", "dad", "mom", "mommy", "daddy", "christmas",
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
        "january", "february", "march", "april", "may", "june", "july", "august",
        "september", "october", "november", "december", "car", "truck", "river",
        "bridge", "ramp", "jump", "door", "house", "helicopter", "plane", "boat",
        "game", "stream", "clip", "video", "server", "lobby", "first", "second",
        "third", "last", "only", "everyone", "everybody", "somebody", "someone",
        "nobody", "anyone", "nothing", "everything", "something", "right", "here",
        "there", "now", "then", "just", "very", "really", "actually", "literally",
    })

    @classmethod
    def _extract_transcript_guest_names(cls, seg: str, streamer_name: Optional[str] = None) -> List[str]:
        """Identify clear third-party guest names mentioned in subtitles (excluding main streamer & common words)."""
        if not seg:
            return []
        main_tokens = {t.lower() for t in re.findall(r"[A-Za-z0-9_]+", streamer_name or "")}
        found: List[str] = []
        seen: set[str] = set()
        # Catch vocatives ("Yo Lampy", "Wait Mike"), intro phrasing ("Lampy here"), or mid-sentence capitalized names.
        patterns = (
            r"\b(?i:yo|hey|bro|bruh|wait|look|listen|sorry|stop)\s+([A-Z][a-zA-Z0-9_]{2,15})\b",
            r"\b([A-Z][a-zA-Z0-9_]{2,15})\s+(?i:here|stop|why|wait|did|just)\b",
            r"(?:,\s+|(?<![.!?]\s)(?<=\s))([A-Z][a-z]{2,15})(?:'s)?\b",
        )
        for pat in patterns:
            for match in re.finditer(pat, seg):
                raw = match.group(1).strip()
                low = raw.lower()
                if low in seen or low in cls._NON_GUEST_WORDS or low in main_tokens:
                    continue
                if raw.isupper() or len(raw) < 3:
                    continue
                seen.add(low)
                found.append(raw)
        return found

    def _hook_prompt_rules(
        self,
        enable_emojis: bool,
        streamer_name: Optional[str],
        guest_names: List[str],
        cohosts: Optional[List[str]] = None,
    ) -> str:
        """Build shared hook prompt rules so single and batched generation enforce identical quality."""
        emoji_rule = (
            "- Optional: include 1 to 2 relevant emojis ONLY from this exact 7-emoji set "
            "(NEVER use any emoji outside this list): "
            "😭 (crying/unbelievable/hilarious), 🥀 (sad/downfall/fail/L), 💀 (dead/shocking/embarrassing), "
            "👀 (suspicious/drama/tease), 🔥 (hype/insane/clutch), ❤️ (wholesome/love/sweet), 😂 (funny/laughing)."
            if enable_emojis else
            "- Do NOT include any emojis."
        )
        cohost_list = [c for c in (cohosts or []) if c]
        cohost_low = {c.lower() for c in cohost_list}
        unverified_guests = [g for g in guest_names if g.lower() not in cohost_low]
        forbidden_rule = (
            f"- FORBIDDEN GUEST NAMES (NEVER write these words): {', '.join(unverified_guests)}.\n"
            if unverified_guests else ""
        )
        if cohost_list:
            cohost_names_str = ", ".join(cohost_list)
            people_rule = (
                f"- CONFIRMED OTHER CREATORS / PEOPLE ON STREAM: {cohost_names_str}.\n"
                f"- Distinguish who performed the action (actor) and who reacted (reactor) from the speaker turns & setup context.\n"
                f"- Use natural Mixed Case (NOT ALL CAPS) punchy phrasing when clearly supported, e.g.:\n"
                f"  '{streamer_name or cohost_list[0]} did that 😭', '{streamer_name or cohost_list[0]} did that to {cohost_list[0]} 💀', "
                f"'{cohost_list[0]}'s reaction to {streamer_name or 'that'} 😭', '{streamer_name or cohost_list[0]} caught {cohost_list[0]} off guard'.\n"
                f"- NEVER invent or guess any unverified person outside those confirmed participants; if speaker attribution is unclear, write a great reaction hook without guessing names.\n"
            )
        else:
            people_rule = (
                f"- NEVER mention any guest, friend, teammate, or other person's name from the transcript (leave guest names out completely). "
                f"(BAD: '{streamer_name} yells at Dave for crashing' or 'Dave hits a crazy stunt' -> "
                f"GOOD: '{streamer_name} did that 😭' or 'Nobody was expecting that 😭')\n"
                f"- ONLY mention '{streamer_name}' when the clip is clearly {streamer_name}'s own moment/reaction; otherwise leave ALL people's names out.\n"
                if streamer_name else
                "- NEVER mention any person's name from the transcript or invent a name "
                "(BAD: 'Dave hits a crazy stunt' -> GOOD: 'Nobody was expecting that 😭').\n"
            )
        return (
            "STRICT RULES:\n"
            "- Keep wording 100% clean: NEVER include profanity, swear words, slurs, or censored f*** words.\n"
            f"{forbidden_rule}"
            f"{people_rule}"
            "- NEVER invent or guess any person's name or unsupported interaction.\n"
            "- Write in natural Mixed Case (never ALL CAPS). 3-10 words maximum. Short, natural, viral streamer hook.\n"
            "- Do NOT force game names (e.g. GTA 6) into every caption unless essential.\n"
            "- NEVER invent outcomes or facts not in the transcript.\n"
            f"{emoji_rule}"
        )

    @staticmethod
    def _mentions_forbidden_guest(text: str, guest_names: List[str]) -> bool:
        return any(
            re.search(rf"\b{re.escape(g)}(?:'s)?\b", text, re.IGNORECASE)
            for g in guest_names
        )

    def _build_clip_interaction_context(
        self,
        moment: Moment,
        streamer_name: Optional[str],
        cohost_list: List[str],
    ) -> str:
        """Format setup/action turns, clip reaction turns, and speaker mapping for local Ollama reasoning."""
        turns = list(getattr(moment, "speaker_turns", None) or [])
        seg = self._strip_sensitive_from_caption((moment.transcript_segment or "").strip())
        desc = self._clean_hook_description(moment.description)

        spk_hints: Dict[str, str] = {}
        if streamer_name:
            spk_hints["SPK_0"] = f"Speaker A ({streamer_name}, primary)"
        else:
            spk_hints["SPK_0"] = "Speaker A (primary voice)"
        if len(cohost_list) == 1:
            spk_hints["SPK_1"] = f"Speaker B ({cohost_list[0]})"
        elif len(cohost_list) > 1:
            spk_hints["SPK_1"] = f"Speaker B (one of: {', '.join(cohost_list[:3])})"
        else:
            spk_hints["SPK_1"] = "Speaker B (other voice)"

        setup_lines: List[str] = []
        clip_lines: List[str] = []
        for raw_turn in turns:
            m_t = re.match(r"^\[([0-9.]+s)\|(setup|clip)\|([^\]]+)\]\s*(.+)$", str(raw_turn))
            if not m_t:
                continue
            ts_lbl, phase, spk_raw, line_txt = m_t.groups()
            clean_txt = self._strip_sensitive_from_caption(line_txt.strip())
            if not clean_txt:
                continue
            spk_lbl = spk_hints.get(spk_raw, "Unknown speaker" if spk_raw == "UNKNOWN" else spk_raw)
            formatted = f"[{ts_lbl} {spk_lbl}]: {clean_txt}"
            if phase == "setup":
                setup_lines.append(formatted)
            else:
                clip_lines.append(formatted)

        parts: List[str] = []
        if cohost_list:
            parts.append(f"  Confirmed Other Creators / Faces: {', '.join(cohost_list)}")
        if setup_lines:
            parts.append("  Setup / Trigger Turns (before reaction):\n    " + "\n    ".join(setup_lines[-3:]))
        if clip_lines:
            parts.append("  Clip Turns:\n    " + "\n    ".join(clip_lines[:7]))
        elif seg:
            parts.append(f"  Transcript: {seg[:420]}")
        if desc:
            parts.append(f"  Context Note: {desc[:150]}")
        return "\n".join(parts)

    def _generate_hooks_for_moments(
        self,
        moments: List[Moment],
        enable_hook_banner: bool = True,
        enable_emojis: bool = True,
        model: str = "qwen2.5:7b",
        streamer_name: Optional[str] = None,
        video_title: Optional[str] = None,
        clip_cohosts: Optional[List[List[str]]] = None,
        cancel_check=None,
    ) -> List[Optional[str]]:
        """Generate participant-aware hook captions 100% locally using Ollama batches (6/request)."""
        if not enable_hook_banner:
            return [None] * len(moments)

        hooks: List[Optional[str]] = [None] * len(moments)
        pending: List[int] = []
        for idx, m in enumerate(moments):
            preset = (m.hook_text or "").strip()
            if preset:
                hooks[idx] = preset
            else:
                pending.append(idx)

        if not pending:
            return hooks

        batch_size = 6
        ollama_down = False
        for start_i in range(0, len(pending), batch_size):
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            chunk_indices = pending[start_i:start_i + batch_size]
            if len(chunk_indices) <= 1 or ollama_down:
                for idx in chunk_indices:
                    ch_list = clip_cohosts[idx] if (clip_cohosts and idx < len(clip_cohosts)) else None
                    hooks[idx] = (
                        self._fallback_hook_text(moments[idx])
                        if ollama_down else
                        self._make_hook(
                            moments[idx],
                            enable_emojis=enable_emojis,
                            model=model,
                            streamer_name=streamer_name,
                            video_title=video_title,
                            cohosts=ch_list,
                        )
                    )
                continue

            batch_cohosts = [
                (clip_cohosts[i] if (clip_cohosts and i < len(clip_cohosts)) else [])
                for i in chunk_indices
            ]
            batch_out, hit_conn_err = self._make_hooks_batch(
                [moments[i] for i in chunk_indices],
                enable_emojis=enable_emojis,
                model=model,
                streamer_name=streamer_name,
                video_title=video_title,
                batch_cohosts=batch_cohosts,
            )
            if hit_conn_err:
                ollama_down = True
            for local_i, global_idx in enumerate(chunk_indices):
                cand = batch_out[local_i]
                if cand:
                    hooks[global_idx] = cand
                elif ollama_down:
                    hooks[global_idx] = self._fallback_hook_text(moments[global_idx])
                else:
                    ch_list = clip_cohosts[global_idx] if (clip_cohosts and global_idx < len(clip_cohosts)) else None
                    hooks[global_idx] = self._make_hook(
                        moments[global_idx],
                        enable_emojis=enable_emojis,
                        model=model,
                        streamer_name=streamer_name,
                        video_title=video_title,
                        cohosts=ch_list,
                    )
        return hooks

    def _make_hooks_batch(
        self,
        moments_batch: List[Moment],
        enable_emojis: bool = True,
        model: str = "qwen2.5:7b",
        streamer_name: Optional[str] = None,
        video_title: Optional[str] = None,
        batch_cohosts: Optional[List[List[str]]] = None,
    ) -> tuple[List[Optional[str]], bool]:
        """Generate up to 6 clean hook captions in one Ollama request."""
        results: List[Optional[str]] = [None] * len(moments_batch)
        all_guests: List[str] = []
        seen_guests: set[str] = set()
        merged_cohosts: List[str] = []
        seen_cohosts: set[str] = set()
        items_text: List[str] = []
        per_guests: List[List[str]] = []

        for pos, moment in enumerate(moments_batch):
            c_list = batch_cohosts[pos] if (batch_cohosts and pos < len(batch_cohosts)) else []
            c_low = {c.lower() for c in c_list}
            for c in c_list:
                if c.lower() not in seen_cohosts:
                    seen_cohosts.add(c.lower())
                    merged_cohosts.append(c)

            seg = self._strip_sensitive_from_caption((moment.transcript_segment or '').strip())
            desc = self._clean_hook_description(moment.description)
            turns = getattr(moment, "speaker_turns", None) or []
            if not seg and not desc and not turns:
                results[pos] = "Watch this moment!"
                per_guests.append([])
                continue
            raw_g = self._extract_transcript_guest_names(seg, streamer_name=streamer_name)
            g_list = [g for g in raw_g if g.lower() not in c_low]
            per_guests.append(g_list)
            for g in g_list:
                if g.lower() not in seen_guests:
                    seen_guests.add(g.lower())
                    all_guests.append(g)
            ctx_block = self._build_clip_interaction_context(moment, streamer_name, c_list)
            items_text.append(f"Clip {pos + 1}:\n{ctx_block}")

        if not items_text:
            return results, False

        rules = self._hook_prompt_rules(enable_emojis, streamer_name, all_guests, cohosts=merged_cohosts)
        name_line = (
            f"Detected Main Streamer: {streamer_name}\n"
            if streamer_name else
            "Detected Main Streamer: Unknown\n"
        )
        title_line = f"Stream Title / Filename: {video_title[:120]}\n" if video_title else ""
        prompt = (
            f"You are a viral gaming & IRL clip hook writer. For EACH of the {len(moments_batch)} clips below:\n"
            f"1) Identify who acted/triggered the moment (actor) and who reacted (reactor) using speaker labels & setup turns.\n"
            f"2) Write ONE punchy Mixed-Case hook caption (3-10 words).\n"
            f"{rules}\n\n"
            f"{name_line}"
            f"{title_line}"
            + "\n".join(items_text)
            + '\n\nRespond ONLY with valid JSON: {"hooks": [{"id": 1, "actor": "...", "reactor": "...", "hook": "..."}, ...]}'
        )
        try:
            payload = json.dumps({
                "model": model or "qwen2.5:7b",
                "prompt": prompt,
                "stream": False,
                "format": "json",
                "keep_alive": "2m",
                "options": {
                    "temperature": 0.3,
                    "num_predict": min(560, 95 * len(moments_batch)),
                    "num_ctx": 2560,
                },
            }).encode('utf-8')
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw_obj = json.loads(resp.read().decode('utf-8'))
                text = (raw_obj.get("response") or "").strip()
                parsed = json.loads(text) if text.startswith("{") else {}
                hook_items = parsed.get("hooks") if isinstance(parsed, dict) else None
                if isinstance(hook_items, list):
                    for item in hook_items:
                        if not isinstance(item, dict):
                            continue
                        try:
                            idx_1 = int(item.get("id", -1)) - 1
                        except (TypeError, ValueError):
                            continue
                        if 0 <= idx_1 < len(moments_batch) and results[idx_1] is None:
                            cleaned = self._clean_hook_text(str(item.get("hook") or ""), enable_emojis=enable_emojis)
                            if cleaned and not self._mentions_forbidden_guest(cleaned, per_guests[idx_1]):
                                results[idx_1] = cleaned
                                actor = str(item.get("actor") or "").strip()
                                reactor = str(item.get("reactor") or "").strip()
                                if actor or reactor:
                                    moments_batch[idx_1].interaction_summary = f"actor={actor or 'unknown'}, reactor={reactor or 'unknown'}"
        except Exception as exc:
            logger.warning("Batched hook generation failed (%s); falling back", exc)
            return results, True
        return results, False

    def _make_hook(
        self,
        moment: Moment,
        enable_emojis: bool = True,
        model: str = "qwen2.5:7b",
        streamer_name: Optional[str] = None,
        video_title: Optional[str] = None,
        cohosts: Optional[List[str]] = None,
    ) -> Optional[str]:
        """Generate a clean, participant-aware local hook caption using main streamer + verified co-hosts/speakers."""
        seg = self._strip_sensitive_from_caption((moment.transcript_segment or '').strip())
        desc = self._clean_hook_description(moment.description)
        turns = getattr(moment, "speaker_turns", None) or []
        if not seg and not desc and not turns:
            return "Watch this moment!"

        cohost_list = [c for c in (cohosts or []) if c]
        cohost_low = {c.lower() for c in cohost_list}
        name_line = (
            f"Detected Main Streamer: {streamer_name}\n"
            if streamer_name else
            "Detected Main Streamer: Unknown\n"
        )
        title_line = f"Stream Title / Filename: {video_title[:120]}\n" if video_title else ""
        raw_guests = self._extract_transcript_guest_names(seg, streamer_name=streamer_name)
        guest_names = [g for g in raw_guests if g.lower() not in cohost_low]
        rules = self._hook_prompt_rules(enable_emojis, streamer_name, guest_names, cohosts=cohost_list)
        ctx_block = self._build_clip_interaction_context(moment, streamer_name, cohost_list)

        for attempt in range(2):
            try:
                temp = 0.35 if attempt == 0 else 0.15
                retry_note = (
                    "- IMPORTANT: Rewrite WITHOUT any guest or friend name.\n"
                    if attempt > 0 and guest_names else ""
                )
                prompt = (
                    "You are a viral gaming & IRL clip hook writer. Identify who performed the action and who reacted, "
                    "then create one short Mixed-Case hook caption (3-10 words).\n"
                    f"{rules}\n"
                    f"{retry_note}"
                    "Respond with ONLY the hook text, nothing else.\n\n"
                    f"{name_line}"
                    f"{title_line}"
                    f"Clip Context:\n{ctx_block}"
                )
                payload = json.dumps({
                    "model": model or "qwen2.5:7b",
                    "prompt": prompt,
                    "stream": False,
                    "keep_alive": "2m",
                    "options": {"temperature": temp, "num_predict": 40, "num_ctx": 2048}
                }).encode('utf-8')
                req = urllib.request.Request(
                    "http://127.0.0.1:11434/api/generate",
                    data=payload,
                    headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=45) as resp:
                    result = json.loads(resp.read().decode('utf-8'))
                    cleaned = self._clean_hook_text(result.get("response", ""), enable_emojis=enable_emojis)
                    if cleaned:
                        if self._mentions_forbidden_guest(cleaned, guest_names):
                            logger.warning(f"Rejected hook mentioning guest name on attempt {attempt+1}: {cleaned}")
                            continue
                        return cleaned
            except Exception as e:
                logger.warning(f"Ollama hook generation attempt {attempt+1} failed: {e}")

        return self._fallback_hook_text(moment)

    def _gather_creator_candidates(
        self,
        config: ClipConfig,
        source_path: Optional[str],
        streamer_name: Optional[str],
        video_title: Optional[str],
        cached_meta: Optional[Dict[str, Any]],
    ) -> tuple[List[str], Dict[str, str]]:
        """Collect candidate creator names + channel URLs strictly for local face reference lookup."""
        hint_cands = self._parse_creator_hints(getattr(config, "creator_hints", None))
        meta_cands = list(cached_meta.get("video_cohosts") or []) if isinstance(cached_meta, dict) else []
        title_cands = extract_cohosts_from_text(video_title, main_streamer=streamer_name)
        file_cands = extract_cohosts_from_text(
            Path(source_path).stem if source_path else None, main_streamer=streamer_name
        )
        all_cands: List[str] = []
        for c in (([streamer_name] if streamer_name else []) + hint_cands + meta_cands + title_cands + file_cands):
            if c and c not in all_cands:
                all_cands.append(c)
        ch_urls: Dict[str, str] = {}
        if streamer_name and isinstance(cached_meta, dict) and cached_meta.get("channel_url"):
            ch_urls[streamer_name] = str(cached_meta["channel_url"])
        return all_cands, ch_urls

    def _generate_visual_hooks_for_moments(
        self,
        job: ClipJob,
        moments: List[Moment],
        frame_sources: List[tuple[str, float, float]],
        config: ClipConfig,
        streamer_name: Optional[str],
        video_title: Optional[str],
        cached_meta: Optional[Dict[str, Any]],
        audio_peaks: Optional[List[float]] = None,
        progress_callback=None,
        cancel_check=None,
    ) -> tuple[bool, Optional[List[List[str]]]]:
        """
        Run strictly grounded visual hook pipeline ONCE per pending moment.
        Never overwrites existing hook_text, moment.participants, or moment.interaction_summary.
        Returns (all_resolved_ok, reusable_face_creators_per_moment).
        """
        pending_indices = [
            i for i, m in enumerate(moments)
            if not (m.hook_text or "").strip() and not bool(getattr(m, "visual_analyzed", False))
        ]
        if not pending_indices:
            return True, None

        vis_frames_dir = self.temp_dir / f"{job.id}_vis_frames"
        reusable_faces: Optional[List[List[str]]] = None
        try:
            from .creator_detector import CreatorDetector
            from .visual_hook_composer import VisualHookComposer

            src_for_cands = frame_sources[0][0] if frame_sources else job.source_video_path
            all_cands, ch_urls = self._gather_creator_candidates(
                config=config,
                source_path=src_for_cands,
                streamer_name=streamer_name,
                video_title=video_title,
                cached_meta=cached_meta,
            )
            text_model = (getattr(config, "ollama_model", None) or "qwen2.5:7b").strip() or "qwen2.5:7b"
            vision_model = (getattr(config, "visual_hook_model", None) or "gemma3:4b").strip() or "gemma3:4b"

            composer = VisualHookComposer(
                vision_model=vision_model,
                text_model=text_model,
            )
            vis_res = composer.generate_visual_hooks(
                moments=moments,
                frame_sources=frame_sources,
                pending_indices=pending_indices,
                creator_detector=CreatorDetector(),
                candidate_names=all_cands,
                channel_urls=ch_urls or None,
                enable_emojis=bool(config.enable_emojis),
                audio_peaks=audio_peaks,
                temp_frames_dir=vis_frames_dir,
                sanitize_fn=self._strip_sensitive_from_caption,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )

            conf_map = vis_res.get("confirmed_creators_per_moment") or {}
            if conf_map:
                reusable_faces = [list(conf_map.get(i, [])) for i in range(len(moments))]

            if not vis_res.get("vision_available"):
                return False, reusable_faces

            hooks_map = vis_res.get("hooks") or {}
            vis_ids_map = vis_res.get("visual_identities") or {}
            vis_inter_map = vis_res.get("visual_interactions") or {}
            analyzed_set = vis_res.get("analyzed_indices") or set()

            for idx in pending_indices:
                m = moments[idx]
                if idx in vis_ids_map and not m.visual_identities:
                    m.visual_identities = list(vis_ids_map[idx])
                if idx in vis_inter_map and not m.visual_interaction_summary:
                    m.visual_interaction_summary = str(vis_inter_map[idx])
                if idx in analyzed_set:
                    m.visual_analyzed = True
                if idx in hooks_map and hooks_map[idx] and not (m.hook_text or "").strip():
                    m.hook_text = hooks_map[idx]

            all_ok = all(
                bool((moments[i].hook_text or "").strip())
                for i in pending_indices
            )
            return all_ok, reusable_faces
        except Exception as exc:
            if "cancel" in str(exc).lower():
                raise
            logger.warning("Visual hook pipeline fell back after error: %s", exc)
            return False, reusable_faces
        finally:
            if vis_frames_dir.exists():
                try:
                    shutil.rmtree(vis_frames_dir, ignore_errors=True)
                except Exception:
                    pass

    @staticmethod
    def _unload_ollama(model: str = "qwen2.5:7b"):
        """Ask Ollama to release VRAM before FFmpeg NVENC runs."""
        try:
            payload = json.dumps({"model": model, "prompt": "", "keep_alive": 0}).encode('utf-8')
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3):
                pass
        except Exception:
            pass

    def _cleanup_temp(self, job_id: str):
        """Clean up temporary files for a job while preserving transcript cache."""
        for f in self.temp_dir.glob(f"{job_id}_*"):
            if f.name == f"{job_id}_transcript.json":
                continue
            try:
                if f.is_dir():
                    shutil.rmtree(f, ignore_errors=True)
                else:
                    f.unlink()
            except OSError:
                pass
