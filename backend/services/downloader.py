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
from backend.services.media_cache import (
    MediaCache,
    canonical_url_key,
    clean_streamer_handle,
    extract_streamer_from_url,
)

logger = logging.getLogger(__name__)

SUPPORTED_VIDEO_EXTS = {'.mp4', '.mkv', '.mov', '.webm', '.flv', '.avi'}
SUPPORTED_AUDIO_EXTS = {'.m4a', '.mp3', '.aac', '.opus', '.ogg', '.wav', '.flac', '.weba'}
AUDIO_FIRST_MIN_DURATION = 180.0
_HD_VIDEO_FORMAT = 'bestvideo[height=1080]+bestaudio/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best'


class VideoDownloader:
    def __init__(self, output_dir: str = r"D:\V AI\backend\temp", cache: Optional[MediaCache] = None):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg_path = r"D:\V AI\tools\ffmpeg\bin\ffmpeg.exe"
        self.ffprobe_path = self.ffmpeg_path.replace('ffmpeg.exe', 'ffprobe.exe')
        self.cache = cache or MediaCache()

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
        raw_uploader = (
            probe_info.get('channel')
            or probe_info.get('uploader')
            or probe_info.get('creator')
            or probe_info.get('uploader_id')
        )
        detected_streamer = clean_streamer_handle(raw_uploader) or extract_streamer_from_url(url)
        video_title = str(probe_info.get('title') or '').strip() or None
        if detected_streamer or video_title:
            self.cache.update_meta(url_key, streamer_name=detected_streamer, video_title=video_title)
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

        # Treat known long streams (>3m) AND unknown-duration stream VODs as needing lightweight scan first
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
            'ffmpeg_location': os.path.dirname(self.ffmpeg_path),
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
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = ydl.prepare_filename(info)
                raw_up = (
                    (info or {}).get('channel')
                    or (info or {}).get('uploader')
                    or (info or {}).get('creator')
                    or (info or {}).get('uploader_id')
                )
                det_name = clean_streamer_handle(raw_up) or extract_streamer_from_url(url)
                det_title = str((info or {}).get('title') or '').strip() or None
                if det_name or det_title:
                    self.cache.update_meta(url_key, streamer_name=det_name, video_title=det_title)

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
                    merged_mp4 = os.path.splitext(filename)[0] + '.mp4'
                    resolved = None
                    if os.path.exists(merged_mp4):
                        resolved = merged_mp4
                    elif os.path.exists(filename):
                        resolved = filename
                    else:
                        for f in self.output_dir.glob(f"{job.id}_*"):
                            if f.is_file() and f.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                                resolved = str(f)
                                break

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

    def download_clip_section(
        self,
        url: str,
        job_id: str,
        clip_idx: int,
        start: float,
        end: float,
        cancel_check=None,
        pause_check=None,
    ) -> str:
        """Fetch only the [start, end] 1080p clip segment from a VOD URL instead of downloading the whole stream."""
        while pause_check and pause_check():
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            time.sleep(0.25)
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")
        out_tpl = str(self.output_dir / f"{job_id}_seg{clip_idx + 1}.%(ext)s")
        ydl_opts = {
            'format': _HD_VIDEO_FORMAT,
            'outtmpl': out_tpl,
            'merge_output_format': 'mp4',
            'ffmpeg_location': os.path.dirname(self.ffmpeg_path),
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'retries': 5,
            'fragment_retries': 5,
            'extractor_retries': 3,
            'concurrent_fragment_downloads': 4,
            'download_ranges': yt_dlp.utils.download_range_func(None, [(float(start), float(end))]),
            'force_keyframes_at_cuts': True,
            'progress_hooks': [self._make_progress_hook(None, None, cancel_check, pause_check)],
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)

        merged_mp4 = os.path.splitext(filename)[0] + '.mp4'
        if os.path.exists(merged_mp4):
            return merged_mp4
        if os.path.exists(filename):
            return filename
        for f in self.output_dir.glob(f"{job_id}_seg{clip_idx + 1}.*"):
            if f.is_file() and f.suffix.lower() in SUPPORTED_VIDEO_EXTS:
                return str(f)
        raise FileNotFoundError(f"Failed to download 1080p clip section {clip_idx + 1} ({start:.1f}-{end:.1f}s)")

    def _make_progress_hook(self, job: Optional[ClipJob], progress_callback, cancel_check=None, pause_check=None):
        def hook(d):
            while pause_check and pause_check():
                if cancel_check and cancel_check():
                    raise yt_dlp.utils.DownloadCancelled("Cancelled by user")
                time.sleep(0.25)
            if cancel_check and cancel_check():
                raise yt_dlp.utils.DownloadCancelled("Cancelled by user")
            if not progress_callback:
                return
            if d['status'] == 'downloading':
                total = d.get('total_bytes') or d.get('total_bytes_estimate', 0)
                downloaded = d.get('downloaded_bytes', 0)
                if total > 0:
                    pct = min(0.1 + (downloaded / total) * 0.8, 0.9)
                    progress_callback(pct, "downloading", f"Downloading... {downloaded/1024/1024:.1f}MB / {total/1024/1024:.1f}MB")
                elif downloaded > 0:
                    progress_callback(0.35, "downloading", f"Downloading lightweight stream... {downloaded/1024/1024:.1f}MB")
            elif d['status'] == 'finished':
                progress_callback(0.9, "downloading", "Download finished, processing...")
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
