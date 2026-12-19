import json
import logging
import os
import subprocess
import time
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, Optional

import yt_dlp

from backend.models.schemas import ClipJob, VideoSourceType
from backend.paths import FFMPEG_PATH, FFPROBE_PATH, TEMP_DIR
from backend.services.media_cache import (
    MediaCache,
    canonical_url_key,
    clean_streamer_handle,
    extract_creators_from_metadata,
    extract_streamer_from_url,
)

logger = logging.getLogger(__name__)

SUPPORTED_VIDEO_EXTS = {'.mp4', '.mkv', '.mov', '.webm', '.flv', '.avi'}
SUPPORTED_AUDIO_EXTS = {'.m4a', '.mp3', '.aac', '.opus', '.ogg', '.wav', '.flac', '.weba'}
AUDIO_FIRST_MIN_DURATION = 180.0
FULL_VOD_BATCH_MIN_CLIPS = 10
FULL_VOD_BATCH_MAX_DURATION = 5400.0
_HD_VIDEO_FORMAT = 'bestvideo[height=1080]+bestaudio/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best'


class VideoDownloader:
    def __init__(self, output_dir: str | Path = TEMP_DIR, cache: Optional[MediaCache] = None):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg_path = FFMPEG_PATH
        self.ffprobe_path = FFPROBE_PATH
        self.cache = cache or MediaCache()

    def _save_online_metadata(self, url_key: str, url: str, info_dict: Optional[Dict[str, Any]]) -> None:
        if not info_dict:
            return
        raw_uploader = (
            info_dict.get('channel')
            or info_dict.get('uploader')
            or info_dict.get('creator')
            or info_dict.get('uploader_id')
        )
        detected_streamer = clean_streamer_handle(raw_uploader) or extract_streamer_from_url(url)
        video_title = str(info_dict.get('title') or '').strip() or None
        video_desc = str(info_dict.get('description') or '').strip()[:1500] or None
        thumb = str(info_dict.get('thumbnail') or '').strip() or None
        channel_url = str(info_dict.get('channel_url') or info_dict.get('uploader_url') or '').strip() or None
        meta_creators = extract_creators_from_metadata(
            info_dict,
            main_streamer=detected_streamer,
        )
        raw_heatmap = info_dict.get('heatmap')
        heatmap_peaks: List[Dict[str, float]] = []
        if isinstance(raw_heatmap, list):
            for entry in raw_heatmap:
                if not isinstance(entry, dict):
                    continue
                try:
                    val = float(entry.get('value', 0) or 0)
                    st = float(entry.get('start_time', entry.get('start', 0)) or 0)
                    en = float(entry.get('end_time', entry.get('end', st)) or st)
                except (TypeError, ValueError):
                    continue
                if val >= 0.45 and en > st:
                    heatmap_peaks.append({
                        "start": round(st, 1),
                        "end": round(en, 1),
                        "value": round(val, 4),
                    })
            if len(heatmap_peaks) > 40:
                heatmap_peaks = sorted(heatmap_peaks, key=lambda x: x["value"], reverse=True)[:40]
                heatmap_peaks.sort(key=lambda x: x["start"])
        self.cache.update_meta(
            url_key,
            streamer_name=detected_streamer,
            video_title=video_title,
            video_description=video_desc,
            video_thumbnail=thumb,
            channel_url=channel_url,
            video_cohosts=meta_creators or None,
            heatmap=heatmap_peaks or None,
        )

    def _ensure_cached_online_metadata(self, url_key: str, url: str) -> None:
        """Backfill rich description/tags/co-hosts when an older cached stream lacked them."""
        meta = self.cache.load_meta(url_key)
        if meta.get("video_cohosts") and meta.get("video_description"):
            return
        probe_info: Optional[Dict[str, Any]] = None
        try:
            with yt_dlp.YoutubeDL({
                'quiet': True,
                'no_warnings': True,
                'extract_flat': False,
                'retries': 2,
                'extractor_retries': 2,
            }) as ydl_meta:
                probe_info = ydl_meta.extract_info(url, download=False)
        except Exception as exc:
            logger.debug("Cached metadata backfill probe skipped (%s)", exc)
        if isinstance(probe_info, dict) and probe_info:
            self._save_online_metadata(url_key, url, probe_info)
        elif meta.get("video_title") and not meta.get("video_cohosts"):
            derived = extract_creators_from_metadata(
                title=meta.get("video_title"),
                main_streamer=meta.get("streamer_name"),
            )
            if derived:
                self.cache.update_meta(url_key, video_cohosts=derived)

    def download(self, job: ClipJob, progress_callback=None, cancel_check=None, pause_check=None) -> str:
        """Download video from URL or validate local file. Returns local file path."""
        source = job.input

        if source.source_type == VideoSourceType.LOCAL:
            return self._handle_local_file(source.file_path, job)
        elif source.source_type in (
            VideoSourceType.YOUTUBE,
            VideoSourceType.TWITCH,
            VideoSourceType.KICK,
            VideoSourceType.OTHER,
        ):
            return self._download_from_url(
                str(source.url),
                job,
                progress_callback,
                cancel_check=cancel_check,
                pause_check=pause_check,
            )
        else:
            raise ValueError(f"Unsupported source type: {source.source_type}")

    def _handle_local_file(self, file_path: str, job: ClipJob) -> str:
        """Validate and return local file path."""
        if not file_path or not os.path.exists(file_path):
            raise FileNotFoundError(f"Local file not found: {file_path}")

        ext = Path(file_path).suffix.lower()
        if ext not in SUPPORTED_VIDEO_EXTS:
            raise ValueError(f"Unsupported file format: {ext}")

        logger.info(f"Using local file: {file_path}")
        return file_path

    @staticmethod
    def _build_url_key(url: str, r_start: Optional[float], r_end: Optional[float]) -> str:
        base_key = canonical_url_key(url)
        if r_start is not None or r_end is not None:
            s_tag = f"{float(r_start or 0.0):.1f}"
            e_tag = f"{float(r_end):.1f}" if r_end is not None else "end"
            return f"{base_key}_r_{s_tag}_{e_tag}"
        return base_key

    def _cleanup_partial_job_files(self, job_id: str):
        """Remove partial .part/.ytdl leftovers if download was cancelled or failed."""
        for p in self.output_dir.glob(f"{job_id}_*"):
            try:
                if p.is_file():
                    p.unlink()
            except OSError:
                pass

    def _download_from_url(
        self,
        url: str,
        job: ClipJob,
        progress_callback=None,
        cancel_check=None,
        pause_check=None,
    ) -> str:
        """Download full/section VOD, or use Audio/Low-Res Scan-First mode for long/muxed VODs."""
        cfg = job.input.clip_config
        r_start = getattr(cfg, "clip_range_start", None)
        r_end = getattr(cfg, "clip_range_end", None)
        has_section = r_start is not None or r_end is not None
        url_key = self._build_url_key(url, r_start, r_end)

        while pause_check and pause_check():
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            time.sleep(0.25)
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")

        cached_src = self.cache.get_cached_video(url_key)
        if cached_src:
            self._ensure_cached_online_metadata(url_key, url)
            ext = Path(cached_src).suffix.lower() or ".mp4"
            job_local = str(self.output_dir / f"{job.id}_cached{ext}")
            self.cache.link_or_copy(cached_src, job_local)
            logger.info(f"Reused cached download for {url_key}: {job_local}")
            if progress_callback:
                progress_callback(0.9, "downloading", "Reused cached video download")
            return job_local

        for scan_suffix in ("_scan", "_audio"):
            cached_scan = self.cache.get_cached_video(f"{url_key}{scan_suffix}")
            if cached_scan:
                self._ensure_cached_online_metadata(url_key, url)
                ext = Path(cached_scan).suffix.lower() or ".m4a"
                job_scan = str(self.output_dir / f"{job.id}_scan{ext}")
                self.cache.link_or_copy(cached_scan, job_scan)
                logger.info(f"Reused cached lightweight scan stream for {url_key}: {job_scan}")
                if progress_callback:
                    progress_callback(0.9, "downloading", "Reused cached lightweight stream (1080p clips fetch on demand)")
                return job_scan

        if progress_callback:
            progress_callback(0.06, "downloading", "Checking stream duration & formats...")

        scan_mode: Optional[str] = None  # "audio" | "lowres" | None
        probe_info: Dict[str, Any] = {}
        for attempt in range(3):
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            try:
                with yt_dlp.YoutubeDL({
                    'quiet': True,
                    'no_warnings': True,
                    'extract_flat': False,
                    'retries': 3,
                    'extractor_retries': 3,
                }) as ydl_probe:
                    probe_info = ydl_probe.extract_info(url, download=False) or {}
                break
            except Exception as exc:
                logger.debug("Stream pre-probe attempt %d failed (%s)", attempt + 1, exc)

        total_dur = float(probe_info.get('duration') or 0.0)
        self._save_online_metadata(url_key, url, probe_info)
        formats = probe_info.get('formats') or []
        has_audio_only_fmt = any(
            f.get('vcodec') == 'none' and f.get('acodec') not in (None, 'none')
            for f in formats
        )
        has_lowres_fmt = any(
            (f.get('height') or 9999) <= 480 and f.get('acodec') not in (None, 'none')
            for f in formats
        )
        eff_start = float(r_start or 0.0) if has_section else 0.0
        eff_end = float(r_end) if (has_section and r_end is not None) else total_dur
        eff_dur = max(0.0, eff_end - eff_start) if eff_end > 0 else total_dur

        # Always use Audio-First / Low-res scan for streams over 3 minutes (or unknown duration)
        # so only selected 1080p clip sections are downloaded later instead of the whole VOD.
        should_scan_light = (eff_dur == 0.0) or (eff_dur > AUDIO_FIRST_MIN_DURATION)
        if should_scan_light:
            if has_audio_only_fmt:
                scan_mode = "audio"
                logger.info("Audio-First mode enabled (dur=%.1fs, skipping full 1080p download)", eff_dur)
            elif has_lowres_fmt or not formats:
                # Muxed HLS sites (e.g. Kick / Twitch) lack audio-only tracks: use lowest resolution instead of 1080p
                scan_mode = "lowres"
                logger.info("Low-res Scan-First mode enabled for muxed stream (dur=%.1fs, skipping 1080p download)", eff_dur)

        if progress_callback:
            if scan_mode == "audio":
                msg = "Downloading lightweight audio only for AI scan..."
            elif scan_mode == "lowres":
                msg = "Downloading lightweight 160p/360p stream for AI scan (1080p clips fetch later)..."
            elif has_section:
                msg = "Downloading selected stream section..."
            else:
                msg = "Starting download..."
            progress_callback(0.1, "downloading", msg)

        base_net_opts = {
            'quiet': False,
            'no_warnings': False,
            'extract_flat': False,
            'writethumbnail': False,
            'writeinfojson': False,
            'retries': 5,
            'fragment_retries': 5,
            'extractor_retries': 3,
            'concurrent_fragment_downloads': 4,
            'progress_hooks': [self._make_progress_hook(job, progress_callback, cancel_check, pause_check)],
        }
        ff_dir = os.path.dirname(self.ffmpeg_path)
        if ff_dir:
            base_net_opts['ffmpeg_location'] = ff_dir

        if scan_mode == "audio":
            ydl_opts = {
                **base_net_opts,
                'format': 'bestaudio/best',
                'outtmpl': str(self.output_dir / f"{job.id}_scan.%(ext)s"),
            }
        elif scan_mode == "lowres":
            ydl_opts = {
                **base_net_opts,
                'format': 'bestaudio/worst[acodec!=none]/best[height<=360][acodec!=none]/best[height<=480][acodec!=none]/best',
                'outtmpl': str(self.output_dir / f"{job.id}_scan.%(ext)s"),
            }
        else:
            ydl_opts = {
                **base_net_opts,
                'format': _HD_VIDEO_FORMAT,
                'outtmpl': str(self.output_dir / f"{job.id}_%(title).80s.%(ext)s"),
                'merge_output_format': 'mp4',
            }

        if has_section:
            sec_s = float(r_start or 0.0)
            sec_e = float(r_end) if r_end is not None else float("inf")
            ydl_opts['download_ranges'] = yt_dlp.utils.download_range_func(None, [(sec_s, sec_e)])
            ydl_opts['force_keyframes_at_cuts'] = True

        try:
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    filename = ydl.prepare_filename(info)
            except yt_dlp.utils.DownloadError as first_err:
                if cancel_check and cancel_check():
                    raise
                if not has_section:
                    raise
                logger.warning("Section scan download hit error (%s); retrying without download_ranges", first_err)
                fallback_opts = {k: v for k, v in ydl_opts.items() if k not in ('download_ranges', 'force_keyframes_at_cuts')}
                fallback_opts['extractor_args'] = {'youtube': {'player_client': ['android', 'tv', 'web']}}
                with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    filename = ydl.prepare_filename(info)
            self._save_online_metadata(url_key, url, info)

            if progress_callback:
                progress_callback(0.9, "downloading", "Download complete")

            if scan_mode in ("audio", "lowres"):
                resolved = filename if os.path.exists(filename) else None
                if not resolved:
                    for f in self.output_dir.glob(f"{job.id}_scan.*"):
                        if f.is_file() and f.suffix.lower() in (SUPPORTED_AUDIO_EXTS | SUPPORTED_VIDEO_EXTS):
                            resolved = str(f)
                            break
                if resolved:
                    logger.info(f"Downloaded lightweight scan stream ({scan_mode}): {resolved}")
                    self.cache.put_cached_video(f"{url_key}_scan", resolved)
                    return resolved
            else:
                resolved = self._resolve_segment_file(filename, f"{job.id}_*")
                if resolved:
                    logger.info(f"Downloaded: {resolved}")
                    self.cache.put_cached_video(url_key, resolved)
                    return resolved

            raise FileNotFoundError("Downloaded file not found")

        except yt_dlp.utils.DownloadCancelled:
            self._cleanup_partial_job_files(job.id)
            raise RuntimeError("Job cancelled by user")
        except yt_dlp.utils.DownloadError as e:
            if cancel_check and cancel_check():
                self._cleanup_partial_job_files(job.id)
                raise RuntimeError("Job cancelled by user")
            logger.error(f"Download failed: {e}")
            raise RuntimeError(f"Failed to download video: {e}")
        except Exception as e:
            if cancel_check and cancel_check():
                self._cleanup_partial_job_files(job.id)
                raise RuntimeError("Job cancelled by user")
            logger.error(f"Unexpected download error: {e}")
            raise

    def _resolve_segment_file(self, filename: str, pattern: str) -> Optional[str]:
        merged_mp4 = os.path.splitext(filename)[0] + '.mp4'
        if os.path.exists(merged_mp4):
            return merged_mp4
        if os.path.exists(filename):
            return filename
        for f in self.output_dir.glob(pattern):
            if f.is_file() and f.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                return str(f)
        return None

    def _trim_local_section(self, full_video: str, out_mp4: str, start: float, end: float) -> bool:
        dur = max(0.5, float(end) - float(start))
        cmd = [
            self.ffmpeg_path, '-y', '-nostdin',
            '-ss', f"{max(0.0, float(start)):.3f}",
            '-i', full_video,
            '-t', f"{dur:.3f}",
            '-c', 'copy',
            '-avoid_negative_ts', 'make_zero',
            out_mp4,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        return res.returncode == 0 and os.path.isfile(out_mp4) and os.path.getsize(out_mp4) > 0

    def download_full_vod_for_batch(
        self,
        url: str,
        job_id: str,
        cancel_check=None,
        pause_check=None,
        progress_callback=None,
    ) -> str:
        """Download full 1080p stream once (with MediaCache) so large multi-clip batches slice locally."""
        while pause_check and pause_check():
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            time.sleep(0.25)
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")

        url_key = canonical_url_key(url)
        cached_full = self.cache.get_cached_video(url_key)
        if cached_full and os.path.isfile(cached_full):
            logger.info("Reused cached full 1080p VOD for batch slice (%s): %s", url_key, cached_full)
            return cached_full

        full_tpl = str(self.output_dir / f"{job_id}_fullhd.%(ext)s")
        full_opts: Dict[str, Any] = {
            'format': _HD_VIDEO_FORMAT,
            'outtmpl': full_tpl,
            'merge_output_format': 'mp4',
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'retries': 5,
            'fragment_retries': 5,
            'extractor_retries': 3,
            'concurrent_fragment_downloads': 4,
            'progress_hooks': [self._make_progress_hook(None, progress_callback, cancel_check, pause_check)],
        }
        ff_dir = os.path.dirname(self.ffmpeg_path)
        if ff_dir:
            full_opts['ffmpeg_location'] = ff_dir

        try:
            with yt_dlp.YoutubeDL(full_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = ydl.prepare_filename(info)
        except yt_dlp.utils.DownloadCancelled:
            raise RuntimeError("Job cancelled by user")
        except Exception as exc:
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            raise RuntimeError(f"Failed to download full 1080p VOD: {exc}") from exc

        resolved = self._resolve_segment_file(filename, f"{job_id}_fullhd.*")
        if resolved:
            self.cache.put_cached_video(url_key, resolved)
            return resolved
        raise FileNotFoundError("Downloaded full 1080p VOD not found")

    def download_clip_section(
        self,
        url: str,
        job_id: str,
        clip_idx: int,
        start: float,
        end: float,
        cancel_check=None,
        pause_check=None,
        progress_callback=None,
    ) -> str:
        """Fetch only the [start, end] 1080p clip segment, falling back to full 1080p cache + local slice on 403."""
        while pause_check and pause_check():
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            time.sleep(0.25)
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")

        out_tpl = str(self.output_dir / f"{job_id}_seg{clip_idx + 1}.%(ext)s")
        seg_mp4 = str(self.output_dir / f"{job_id}_seg{clip_idx + 1}.mp4")

        url_key = canonical_url_key(url)
        cached_full = self.cache.get_cached_video(url_key)
        if cached_full and os.path.isfile(cached_full):
            if self._trim_local_section(cached_full, seg_mp4, start, end):
                return seg_mp4

        base_opts: Dict[str, Any] = {
            'format': _HD_VIDEO_FORMAT,
            'outtmpl': out_tpl,
            'merge_output_format': 'mp4',
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'retries': 5,
            'fragment_retries': 5,
            'extractor_retries': 3,
            'concurrent_fragment_downloads': 4,
            'progress_hooks': [self._make_progress_hook(None, progress_callback, cancel_check, pause_check)],
        }
        ff_dir = os.path.dirname(self.ffmpeg_path)
        if ff_dir:
            base_opts['ffmpeg_location'] = ff_dir

        attempts = [
            {
                **base_opts,
                'download_ranges': yt_dlp.utils.download_range_func(None, [(float(start), float(end))]),
                'force_keyframes_at_cuts': True,
            },
            {
                **base_opts,
                'extractor_args': {'youtube': {'player_client': ['android', 'tv', 'web']}},
                'download_ranges': yt_dlp.utils.download_range_func(None, [(float(start), float(end))]),
                'force_keyframes_at_cuts': True,
            },
        ]

        last_err: Optional[Exception] = None
        for idx_try, opts in enumerate(attempts):
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    filename = ydl.prepare_filename(info)
                resolved = self._resolve_segment_file(filename, f"{job_id}_seg{clip_idx + 1}.*")
                if resolved:
                    return resolved
            except yt_dlp.utils.DownloadCancelled:
                raise RuntimeError("Job cancelled by user")
            except yt_dlp.utils.DownloadError as exc:
                if cancel_check and cancel_check():
                    raise RuntimeError("Job cancelled by user")
                last_err = exc
                logger.warning("Clip section download attempt %d failed (%s)", idx_try + 1, exc)

        logger.info("Falling back to full 1080p native yt-dlp download + local slice for %s", url_key)
        try:
            full_resolved = self.download_full_vod_for_batch(
                url, job_id, cancel_check=cancel_check, pause_check=pause_check, progress_callback=progress_callback
            )
        except Exception as exc:
            raise RuntimeError(f"Failed to download 1080p clip section {clip_idx + 1}: {last_err or exc}") from exc

        if self._trim_local_section(full_resolved, seg_mp4, start, end):
            return seg_mp4
        return full_resolved

    @staticmethod
    def _emit_cb(progress_callback, pct: float, step: str, message: str, telemetry: Optional[Dict[str, Any]] = None):
        if not progress_callback:
            return
        try:
            progress_callback(pct, step, message, telemetry)
        except TypeError:
            progress_callback(pct, step, message)

    def _make_progress_hook(self, job: Optional[ClipJob], progress_callback, cancel_check=None, pause_check=None):
        last_emit = [0.0]

        def hook(d):
            while pause_check and pause_check():
                if cancel_check and cancel_check():
                    raise yt_dlp.utils.DownloadCancelled("Cancelled by user")
                time.sleep(0.25)
            if cancel_check and cancel_check():
                raise yt_dlp.utils.DownloadCancelled("Cancelled by user")
            if not progress_callback:
                return
            status = d.get('status')
            if status == 'downloading':
                now = time.monotonic()
                if (now - last_emit[0]) < 0.28:
                    return
                last_emit[0] = now
                total = int(d.get('total_bytes') or d.get('total_bytes_estimate') or 0)
                downloaded = int(d.get('downloaded_bytes') or 0)
                speed = float(d.get('speed') or 0.0)
                dl_eta = d.get('eta')
                frag_i = d.get('fragment_index')
                frag_n = d.get('fragment_count')
                speed_txt = f" · {speed / (1024 * 1024):.1f} MB/s" if speed > 0 else ""
                eta_txt = f" · ETA {int(dl_eta)}s" if isinstance(dl_eta, (int, float)) and dl_eta >= 0 else ""
                tel: Dict[str, Any] = {
                    "phase": "downloading",
                    "speed_bps": round(speed, 1),
                    "downloaded_bytes": downloaded,
                    "total_bytes": total,
                    "dl_eta_sec": int(dl_eta) if isinstance(dl_eta, (int, float)) and dl_eta >= 0 else None,
                    "fragment_index": frag_i,
                    "fragment_count": frag_n,
                    "active_downloads": 1,
                }
                if total > 0:
                    pct = min(0.1 + (downloaded / total) * 0.8, 0.9)
                    self._emit_cb(
                        progress_callback,
                        pct,
                        "downloading",
                        f"Downloading... {downloaded/1024/1024:.1f} MB / {total/1024/1024:.1f} MB{speed_txt}{eta_txt}",
                        tel,
                    )
                elif downloaded > 0:
                    self._emit_cb(
                        progress_callback,
                        0.35,
                        "downloading",
                        f"Downloading stream... {downloaded/1024/1024:.1f} MB{speed_txt}{eta_txt}",
                        tel,
                    )
            elif status == 'finished':
                total = int(d.get('total_bytes') or d.get('downloaded_bytes') or 0)
                self._emit_cb(
                    progress_callback,
                    0.9,
                    "downloading",
                    "Download finished, finalizing stream...",
                    {
                        "phase": "downloading",
                        "speed_bps": 0.0,
                        "downloaded_bytes": total,
                        "total_bytes": total,
                        "dl_eta_sec": 0,
                        "active_downloads": 0,
                    },
                )
        return hook

    def get_video_info(self, file_path: str) -> Dict[str, Any]:
        """Get video duration and metadata safely using ffprobe JSON output."""
        cmd = [
            self.ffprobe_path,
            '-v', 'error',
            '-show_entries', 'stream=codec_type,width,height,duration,r_frame_rate:format=duration',
            '-of', 'json',
            file_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            try:
                data = json.loads(result.stdout)
                streams = data.get('streams') or []
                stream = next((s for s in streams if s.get('codec_type') == 'video'), {})
                has_audio = any(s.get('codec_type') == 'audio' for s in streams)
                fmt = data.get('format') or {}
                fps_str = stream.get('r_frame_rate', '30/1')
                fps = float(Fraction(fps_str)) if fps_str and fps_str != '0/0' else 30.0
                dur = float(stream.get('duration') or fmt.get('duration') or 0)
                return {
                    'width': int(stream.get('width', 0) or 0),
                    'height': int(stream.get('height', 0) or 0),
                    'fps': fps,
                    'duration': dur,
                    'has_audio': has_audio,
                }
            except Exception as e:
                logger.warning(f"Failed to parse ffprobe output for {file_path}: {e}")
        return {'width': 0, 'height': 0, 'duration': 0, 'fps': 30.0}


def source_is_twitch(url: str) -> bool:
    return 'twitch.tv' in url.lower()


def source_is_kick(url: str) -> bool:
    return 'kick.com' in url.lower()
