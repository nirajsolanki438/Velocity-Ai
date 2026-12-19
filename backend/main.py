import os
import re
import sys
import logging
if sys.platform == 'win32':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
import asyncio
import json
import shutil
import tempfile
import threading
import urllib.request
import uuid
import weakref
from pathlib import Path
from typing import Any, Dict, Optional, List, Literal
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, HTTPException, BackgroundTasks, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, HttpUrl

from backend.models.schemas import (
    ClipJob, JobStatus, VideoInput, VideoSourceType, ClipConfig,
    JobProgress, FacecamPosition, LayoutMode, Moment, normalize_kick_streamer_overlay
)
from backend.paths import (
    GAMEPLAY_POOL_DIR,
    LOGS_DIR,
    OUTPUT_DIR,
    STAGED_DIR,
    UPLOADS_DIR,
)
from backend.services.auth_client import AuthClient
from backend.services.downloader import VideoDownloader
from backend.services.clip_assembler import ClipAssembler
from backend.services.job_store import JobStore

# Configure logging
LOGS_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOGS_DIR / "app.log", encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# In-memory job storage backed by JobStore
jobs: Dict[str, ClipJob] = {}
jobs_lock = threading.Lock()
cancelled_jobs: set = set()
paused_jobs: set = set()
paused_pre_status: Dict[str, JobStatus] = {}
progress_subscribers: Dict[str, List[asyncio.Queue]] = {}
job_store = JobStore()
auth_client = AuthClient()
main_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)


def _get_heavy_job_semaphore() -> asyncio.Semaphore:
    """Serialize heavy Whisper/Ollama/NVENC jobs 1-at-a-time per event loop to protect 6GB VRAM."""
    loop = asyncio.get_running_loop()
    sem = _loop_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _loop_semaphores[loop] = sem
    return sem


class ApprovedMomentsPayload(BaseModel):
    moments: List[Moment]


class ParseMomentsTxtPayload(BaseModel):
    raw_text: str


class LoginPayload(BaseModel):
    email: str
    password: str


class AdminAddFriendPayload(BaseModel):
    email: str
    password: str
    max_devices: int = 1
    expires_at: Optional[str] = None


class AdminUpdateUserPayload(BaseModel):
    user_id: str
    is_active: Optional[bool] = None
    max_devices: Optional[int] = None
    expires_at: Optional[str] = "__UNSET__"
    reset_devices: bool = False


def is_job_cancelled(job_id: str) -> bool:
    with jobs_lock:
        if job_id in cancelled_jobs:
            return True
        j = jobs.get(job_id)
        return j is not None and j.status == JobStatus.CANCELLED


def is_job_paused(job_id: str) -> bool:
    with jobs_lock:
        if job_id in cancelled_jobs:
            return False
        if job_id in paused_jobs:
            return True
        j = jobs.get(job_id)
        return j is not None and j.status == JobStatus.PAUSED

ACTIVE_JOB_STATUSES = {
    JobStatus.PENDING,
    JobStatus.DOWNLOADING,
    JobStatus.TRANSCRIBING,
    JobStatus.DETECTING_MOMENTS,
    JobStatus.ASSEMBLING_CLIPS,
    JobStatus.PAUSED,
}
DEFAULT_OUTPUT_DIR = OUTPUT_DIR
STAGED_CLIPS_ROOT = STAGED_DIR


def _is_staged_clip(clip_path: str) -> bool:
    if not clip_path:
        return False
    p = Path(clip_path)
    try:
        p.resolve().relative_to(STAGED_CLIPS_ROOT.resolve())
        return True
    except (ValueError, OSError):
        return p.parent.parent.name.lower() == "staged"


def _resolve_job_export_dir(job: ClipJob) -> Path:
    custom_out = getattr(job.input.clip_config, "output_dir", None)
    if custom_out and str(custom_out).strip():
        return Path(str(custom_out).strip())
    return DEFAULT_OUTPUT_DIR


def _remove_file_and_empty_stage_dir(file_path: str) -> None:
    try:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        pass
    if _is_staged_clip(file_path):
        try:
            parent = Path(file_path).parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass


def _prune_staged_from_job(job: ClipJob) -> int:
    """Remove un-downloaded staged preview clips from a job without marking it failed."""
    removed = 0
    aligned = len(job.moments) == len(job.clips)
    kept_clips: List[str] = []
    kept_moments = []
    for idx, clip_path in enumerate(job.clips):
        if _is_staged_clip(clip_path):
            _remove_file_and_empty_stage_dir(clip_path)
            removed += 1
            continue
        kept_clips.append(clip_path)
        if aligned:
            kept_moments.append(job.moments[idx])
    if removed:
        job.clips = kept_clips
        if aligned:
            job.moments = kept_moments
    return removed


def cleanup_all_unsaved_previews() -> int:
    """Delete all un-downloaded staged preview clips across jobs and disk."""
    removed = 0
    with jobs_lock:
        for job in jobs.values():
            removed += _prune_staged_from_job(job)

    if STAGED_CLIPS_ROOT.is_dir():
        try:
            shutil.rmtree(STAGED_CLIPS_ROOT, ignore_errors=True)
            STAGED_CLIPS_ROOT.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    if removed:
        persist_job_records()
    return removed


def persist_job_records():
    """Persist complete job snapshots atomically without touching media files."""
    with jobs_lock:
        ai_snapshot = {k: v.model_copy(deep=True) for k, v in jobs.items()}
    job_store.save(ai_snapshot)


def _append_error(existing: Optional[str], message: str) -> str:
    return f"{existing}; {message}" if existing else message


def restore_job_records(store: Optional[JobStore] = None):
    """Restore records and mark interrupted or missing-file jobs honestly."""
    active_store = store or job_store
    restored_jobs = active_store.load()
    for job in restored_jobs.values():
        _prune_staged_from_job(job)
        if not job.source_video_path and job.input.file_path:
            job.source_video_path = job.input.file_path
        if job.status in ACTIVE_JOB_STATUSES:
            job.status = JobStatus.INTERRUPTED
            job.current_step = "interrupted"
            job.error = _append_error(job.error, "Processing was interrupted by a backend restart; retry this job.")
        if job.source_video_path and not os.path.isfile(job.source_video_path):
            if job.status in ACTIVE_JOB_STATUSES or not job.clips:
                job.status = JobStatus.FAILED
            job.error = _append_error(job.error, f"Source VOD is missing: {job.source_video_path}")
        missing_clips = [path for path in job.clips if not os.path.isfile(path)]
        if missing_clips:
            job.status = JobStatus.FAILED
            job.error = _append_error(job.error, "Export file(s) missing: " + ", ".join(missing_clips))
        if job.transcript_path and not os.path.isfile(job.transcript_path):
            job.error = _append_error(job.error, f"Transcript cache is missing: {job.transcript_path}")
        if job.status == JobStatus.COMPLETED and job.moments and len(job.clips) < len(job.moments):
            output_indexes = set()
            for path in job.clips:
                match = re.search(r"_clip(\d+)_", os.path.basename(path))
                if match:
                    output_indexes.add(int(match.group(1)) - 1)
            if output_indexes:
                job.failed_clip_indices = sorted(set(range(len(job.moments))) - output_indexes)
            else:
                job.failed_clip_indices = list(range(len(job.clips), len(job.moments)))
            job.status = JobStatus.PARTIALLY_COMPLETED
            job.current_step = "partially_completed"
            job.error = _append_error(
                job.error,
                f"Created {len(job.clips)} of {len(job.moments)} clips; "
                f"failed clip(s): {', '.join(str(i + 1) for i in job.failed_clip_indices)}.",
            )

    if STAGED_CLIPS_ROOT.is_dir():
        try:
            shutil.rmtree(STAGED_CLIPS_ROOT, ignore_errors=True)
            STAGED_CLIPS_ROOT.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    with jobs_lock:
        jobs.clear()
        jobs.update(restored_jobs)
    if restored_jobs:
        active_store.save(dict(restored_jobs))


# Services
downloader = VideoDownloader()
assembler = ClipAssembler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global main_loop
    main_loop = asyncio.get_running_loop()
    logger.info("Starting VELOCITY AI backend (Automatic mode)...")
    restore_job_records()
    yield
    logger.info("Shutting down VELOCITY AI backend...")
    cleanup_all_unsaved_previews()


app = FastAPI(
    title="VELOCITY AI Backend",
    description="Automatic stream clipping API",
    version="2.0.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "*",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def update_progress(
    job_id: str,
    progress: float,
    step: str,
    message: str = None,
    telemetry: Optional[Dict[str, Any]] = None,
):
    """Update job progress and telemetry, and notify SSE subscribers (thread-safe)."""
    should_persist = False
    with jobs_lock:
        if job_id not in jobs:
            return
        job = jobs[job_id]
        job.progress = max(0.0, min(1.0, float(progress)))
        job.current_step = step
        protected_statuses = (
            JobStatus.FAILED,
            JobStatus.COMPLETED,
            JobStatus.CANCELLED,
            JobStatus.AWAITING_REVIEW,
            JobStatus.PAUSED,
        )
        if job.status in protected_statuses:
            pass
        elif step == "downloading":
            job.status = JobStatus.DOWNLOADING
        elif step == "transcribing":
            job.status = JobStatus.TRANSCRIBING
        elif step == "detecting_moments":
            job.status = JobStatus.DETECTING_MOMENTS
        elif step in ("assembling", "fetching_sections"):
            job.status = JobStatus.ASSEMBLING_CLIPS
        job.updated_at = datetime.now()

        merged = dict(job.telemetry or {})
        if telemetry:
            for k, v in telemetry.items():
                if v is not None:
                    merged[k] = v
        merged["step"] = step
        if message:
            merged["detail"] = message
            logs = list(merged.get("activity_log") or [])
            # Avoid noisy byte-counter lines in the event timeline; keep meaningful state changes
            clean_msg = message.strip()
            is_noisy_tick = ("MB / " in clean_msg or "MB fetched" in clean_msg) and logs and logs[-1].get("step") == step
            if not is_noisy_tick and (not logs or logs[-1].get("message") != clean_msg):
                logs.append({
                    "ts": job.updated_at.strftime("%H:%M:%S"),
                    "step": step,
                    "message": clean_msg,
                })
                if len(logs) > 8:
                    logs = logs[-8:]
                merged["activity_log"] = logs
        # Clear active network speed cleanly once step moves past downloading/fetching
        if step not in ("downloading", "fetching_sections") and (
            not telemetry or "speed_bps" not in telemetry
        ):
            merged["speed_bps"] = 0.0
            merged["active_downloads"] = 0
        job.telemetry = merged

        subscribers = list(progress_subscribers.get(job_id, []))
        payload = JobProgress(
            job_id=job_id,
            status=job.status,
            progress=job.progress,
            current_step=step,
            message=message,
            telemetry=dict(merged),
        )
        if step == "assembling" and round(job.progress, 2) in (0.5, 0.7, 0.75, 0.95, 1.0):
            should_persist = True

    for queue in subscribers:
        try:
            loop = main_loop
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(queue.put_nowait, payload)
            else:
                queue.put_nowait(payload)
        except Exception:
            pass

    if should_persist:
        persist_job_records()


async def _finalize_render_job(job_id: str, clip_paths: List[str]):
    if not clip_paths:
        raise RuntimeError(
            "No clips were produced. Check that the source video has detectable moments "
            "and that the selected layout mode is compatible with the facecam configuration."
        )

    with jobs_lock:
        job = jobs[job_id]
        expected_count = len(job.moments)
        failed_indexes = sorted(set(job.failed_clip_indices))
        partially_completed = len(clip_paths) < expected_count or bool(failed_indexes)
        job.status = JobStatus.PARTIALLY_COMPLETED if partially_completed else JobStatus.COMPLETED
        job.progress = 1.0
        job.current_step = "partially_completed" if partially_completed else "completed"
        job.error = (
            f"Created {len(clip_paths)} of {expected_count} clips; failed clip(s): "
            f"{', '.join(str(i + 1) for i in failed_indexes)}."
            if partially_completed else None
        )
        job.updated_at = datetime.now()
        final_step = job.current_step
    summary = f"Created {len(clip_paths)} of {expected_count} clips"
    update_progress(job_id, 1.0, final_step, summary)
    persist_job_records()


def _mark_job_exception(job_id: str, exc: Exception):
    cancelled = is_job_cancelled(job_id) or "cancelled" in str(exc).lower()
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        if cancelled:
            _prune_staged_from_job(job)
            job.status = JobStatus.CANCELLED
            job.current_step = "cancelled"
            job.error = "Cancelled by user"
            cancelled_jobs.discard(job_id)
        else:
            job.status = JobStatus.FAILED
            job.error = str(exc)
        job.updated_at = datetime.now()
        cur_prog = job.progress
        step = "cancelled" if cancelled else "failed"
        msg = "Cancelled by user" if cancelled else f"Error: {str(exc)}"
    update_progress(job_id, cur_prog, step, msg)
    persist_job_records()


async def process_job(job_id: str):
    """Background task to process an automatic clip job (heavy work offloaded to thread)."""
    with jobs_lock:
        cancelled_jobs.discard(job_id)
        paused_jobs.discard(job_id)
        paused_pre_status.pop(job_id, None)
        job = jobs.get(job_id)
    if not job:
        logger.error(f"Job {job_id} not found")
        return

    cancel_check = lambda: is_job_cancelled(job_id)
    pause_check = lambda: is_job_paused(job_id)
    update_progress(job_id, 0.02, "pending", "Queued — waiting to start...")

    try:
        async with _get_heavy_job_semaphore():
            if cancel_check():
                raise RuntimeError("Job cancelled by user")

            batch_paths = [
                p for p in ([job.input.file_path] + list(getattr(job.input, "extra_file_paths", None) or []))
                if p
            ]
            if job.input.source_type == VideoSourceType.LOCAL and len(batch_paths) > 1:
                total_v = len(batch_paths)
                failed_videos: List[str] = []
                with jobs_lock:
                    job.status = JobStatus.ASSEMBLING_CLIPS
                    job.clips = []
                    job.moments = []
                    job.failed_clip_indices = []
                    job.error = None
                persist_job_records()

                for v_idx, v_path in enumerate(batch_paths):
                    while pause_check():
                        if cancel_check():
                            raise RuntimeError("Job cancelled by user")
                        await asyncio.sleep(0.25)
                    if cancel_check():
                        raise RuntimeError("Job cancelled by user")

                    v_name = Path(v_path).name
                    base_pct = 0.04 + (v_idx / total_v) * 0.94
                    span_pct = (1.0 / total_v) * 0.94

                    def make_batch_cb(cur_idx: int, cur_name: str, b_pct: float, s_pct: float):
                        def _cb(p: float, s: str, m: str = None, t: Optional[Dict[str, Any]] = None):
                            scaled_p = b_pct + max(0.0, min(1.0, float(p))) * s_pct
                            with jobs_lock:
                                done_so_far = len(job.clips)
                            tel = dict(t or {})
                            tel["clips_done"] = done_so_far
                            tel["clips_total"] = max(total_v, done_so_far + (total_v - cur_idx))
                            tel["clips_count"] = done_so_far
                            tel["batch_video_index"] = cur_idx + 1
                            tel["batch_video_total"] = total_v
                            step_name = "assembling" if s in ("downloading", "assembling", "fetching_sections") else s
                            prefixed = f"Video {cur_idx + 1}/{total_v} ({cur_name}): {m or s}"
                            update_progress(job_id, scaled_p, step_name, prefixed, telemetry=tel)
                        return _cb

                    cb_fn = make_batch_cb(v_idx, v_name, base_pct, span_pct)
                    cb_fn(0.0, "assembling", "Starting...")
                    try:
                        v_info = await asyncio.to_thread(downloader.get_video_info, v_path)
                        v_dur = float(v_info.get("duration") or 0.0)
                        sub_input = job.input.model_copy(update={"file_path": v_path, "extra_file_paths": []})
                        sub_job = job.model_copy(
                            update={
                                "source_video_path": v_path,
                                "video_duration": v_dur,
                                "input": sub_input,
                                "moments": [],
                                "clips": [],
                                "failed_clip_indices": [],
                            }
                        )
                        new_clips = await asyncio.to_thread(
                            assembler.assemble_clips,
                            sub_job,
                            cb_fn,
                            cancel_check,
                            pause_check,
                            f"v{v_idx + 1}_",
                        )
                        for m in sub_job.moments:
                            m.source_file_path = v_path
                        with jobs_lock:
                            job.clips.extend(new_clips)
                            if len(new_clips) == len(sub_job.moments):
                                job.moments.extend(sub_job.moments)
                            else:
                                # Keep 1-to-1 alignment with rendered clips if subset succeeded
                                kept_m = [
                                    sub_job.moments[idx]
                                    for idx in range(len(sub_job.moments))
                                    if idx not in sub_job.failed_clip_indices
                                ]
                                job.moments.extend(kept_m[:len(new_clips)])
                            total_rendered = len(job.clips)
                            job.updated_at = datetime.now()
                        persist_job_records()
                        update_progress(
                            job_id,
                            base_pct + span_pct,
                            "assembling",
                            f"Completed Video {v_idx + 1}/{total_v}: {v_name} ({total_rendered} clips ready)",
                            telemetry={
                                "phase": "batch_rendering",
                                "clips_done": total_rendered,
                                "clips_total": max(total_v, total_rendered + (total_v - v_idx - 1)),
                                "clips_count": total_rendered,
                                "failed_count": len(failed_videos),
                            },
                        )
                    except Exception as vid_exc:
                        if cancel_check() or "cancelled" in str(vid_exc).lower():
                            raise
                        logger.warning(f"Batch video {v_idx + 1}/{total_v} ({v_name}) failed: {vid_exc}")
                        failed_videos.append(f"{v_idx + 1} ({v_name})")
                        with jobs_lock:
                            job.failed_clip_indices.append(v_idx)
                        update_progress(
                            job_id,
                            base_pct + span_pct,
                            "assembling",
                            f"Skipped Video {v_idx + 1}/{total_v} ({v_name}): {vid_exc}",
                            telemetry={"failed_count": len(failed_videos)},
                        )

                with jobs_lock:
                    total_rendered = len(job.clips)
                    if not total_rendered:
                        raise RuntimeError(f"All {total_v} videos failed to produce clips.")
                    partial = bool(failed_videos)
                    job.status = JobStatus.PARTIALLY_COMPLETED if partial else JobStatus.COMPLETED
                    job.progress = 1.0
                    job.current_step = job.status.value
                    job.source_video_path = batch_paths[0]
                    job.error = (
                        f"Created {total_rendered} clips; failed video(s): {', '.join(failed_videos)}."
                        if partial else None
                    )
                    job.updated_at = datetime.now()
                    final_step = job.current_step
                update_progress(
                    job_id,
                    1.0,
                    final_step,
                    f"Completed {total_rendered} clips across {total_v} videos",
                    telemetry={
                        "phase": "completed",
                        "clips_done": total_rendered,
                        "clips_total": total_rendered,
                        "clips_count": total_rendered,
                        "failed_count": len(failed_videos),
                    },
                )
                persist_job_records()
                return

            with jobs_lock:
                job.status = JobStatus.DOWNLOADING
            persist_job_records()
            update_progress(job_id, 0.05, "downloading", "Starting download...")

            source_path = await asyncio.to_thread(
                downloader.download,
                job,
                lambda p, s, m, t=None: update_progress(job_id, p, s, m, telemetry=t),
                cancel_check,
                pause_check,
            )
            if cancel_check():
                raise RuntimeError("Job cancelled by user")

            with jobs_lock:
                job.source_video_path = source_path
            persist_job_records()

            video_info = await asyncio.to_thread(downloader.get_video_info, source_path)
            with jobs_lock:
                job.video_duration = video_info.get('duration', 0)
            logger.info(f"Video duration: {job.video_duration:.1f}s")

            if getattr(job.input.clip_config, "attach_gameplay_only", False):
                clip_paths = await asyncio.to_thread(
                    assembler.assemble_clips,
                    job,
                    lambda p, s, m, t=None: update_progress(job_id, p, s, m, telemetry=t),
                    cancel_check,
                    pause_check,
                )
                await _finalize_render_job(job_id, clip_paths)
                return

            with jobs_lock:
                job.status = JobStatus.TRANSCRIBING
            persist_job_records()
            update_progress(job_id, 0.1, "transcribing", "Starting transcription...")

            transcribe_only_mode = bool(getattr(job.input.clip_config, "transcribe_only", False))
            if transcribe_only_mode:
                segs = await asyncio.to_thread(
                    assembler.prepare_transcript_only,
                    job,
                    lambda p, s, m, t=None: update_progress(job_id, p, s, m, telemetry=t),
                    cancel_check,
                    pause_check,
                )
                with jobs_lock:
                    job.status = JobStatus.AWAITING_TRANSCRIPT
                    job.progress = 0.55
                    job.current_step = "awaiting_transcript"
                    job.updated_at = datetime.now()
                update_progress(
                    job_id,
                    0.55,
                    "awaiting_transcript",
                    f"Transcript ready ({len(segs)} segments) — copy or import TXT clips",
                    telemetry={"segments_found": len(segs), "speed_bps": 0.0, "active_downloads": 0},
                )
                persist_job_records()
                return

            review_mode = bool(getattr(job.input.clip_config, "review_before_render", False))
            if review_mode:
                moments = await asyncio.to_thread(
                    assembler.prepare_review,
                    job,
                    lambda p, s, m, t=None: update_progress(job_id, p, s, m, telemetry=t),
                    cancel_check,
                    pause_check,
                )
                if not moments:
                    raise RuntimeError("No detectable moments found in this video.")
                with jobs_lock:
                    job.status = JobStatus.AWAITING_REVIEW
                    job.progress = 0.72
                    job.current_step = "awaiting_review"
                    job.updated_at = datetime.now()
                update_progress(
                    job_id,
                    0.72,
                    "awaiting_review",
                    f"Review {len(moments)} detected moments before rendering",
                    telemetry={"clips_total": len(moments), "speed_bps": 0.0, "active_downloads": 0},
                )
                persist_job_records()
                return

            clip_paths = await asyncio.to_thread(
                assembler.assemble_clips,
                job,
                lambda p, s, m, t=None: update_progress(job_id, p, s, m, telemetry=t),
                cancel_check,
                pause_check,
            )
            await _finalize_render_job(job_id, clip_paths)

    except Exception as e:
        logger.error(f"Job {job_id} stopped/failed: {e}", exc_info=True)
        _mark_job_exception(job_id, e)


async def render_approved_task(job_id: str):
    """Background task to render only user-approved/edited moments into staged clips."""
    with jobs_lock:
        cancelled_jobs.discard(job_id)
        paused_jobs.discard(job_id)
        paused_pre_status.pop(job_id, None)
        job = jobs.get(job_id)
    if not job:
        return

    cancel_check = lambda: is_job_cancelled(job_id)
    pause_check = lambda: is_job_paused(job_id)
    try:
        async with _get_heavy_job_semaphore():
            if cancel_check():
                raise RuntimeError("Job cancelled by user")
            clip_paths = await asyncio.to_thread(
                assembler.render_approved_moments,
                job,
                lambda p, s, m, t=None: update_progress(job_id, p, s, m, telemetry=t),
                cancel_check,
                pause_check,
            )
            await _finalize_render_job(job_id, clip_paths)
    except Exception as e:
        logger.error(f"Approved render failed for {job_id}: {e}", exc_info=True)
        _mark_job_exception(job_id, e)


@app.post("/api/jobs", response_model=ClipJob)
async def create_job(
    background_tasks: BackgroundTasks,
    source_type: VideoSourceType = Form(...),
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    file_path: Optional[str] = Form(None),
    file_paths_json: Optional[str] = Form(None),
    url: Optional[HttpUrl] = Form(None),
    min_duration: int = Form(15),
    max_duration: int = Form(45),
    target_count: int = Form(10),
    enable_captions: bool = Form(True),
    enable_dynamic_captions: bool = Form(False),
    enable_hook_banner: bool = Form(True),
    enable_emojis: bool = Form(True),
    enable_live_indicator: bool = Form(False),
    enable_facecam: bool = Form(False),
    facecam_crop_x: int = Form(0),
    facecam_crop_y: int = Form(0),
    facecam_crop_w: int = Form(0),
    facecam_crop_h: int = Form(0),
    facecam_position: FacecamPosition = Form(FacecamPosition.TOP_RIGHT),
    facecam_size_percent: float = Form(15.0),
    layout_mode: LayoutMode = Form(LayoutMode.BACKGROUND_FILL),
    caption_vertical_position: float = Form(0.5),
    caption_horizontal_position: float = Form(0.5),
    caption_width_percent: float = Form(80.0),
    caption_font_size: int = Form(44),
    caption_bg_opacity: float = Form(0.9),
    caption_corner_radius: int = Form(18),
    caption_duration: float = Form(60.0),
    enable_subtitles: bool = Form(False),
    subtitle_font: str = Form("Arial"),
    subtitle_font_size: int = Form(48),
    subtitle_vertical_position: float = Form(0.42),
    subtitle_bg_opacity: float = Form(0.6),
    subtitle_style: str = Form("word_pop"),
    subtitle_highlight_color: str = Form("#FACC15"),
    hook_theme: Literal["light", "dark"] = Form("light"),
    censor_profanity: bool = Form(True),
    review_before_render: bool = Form(False),
    transcribe_only: bool = Form(False),
    normalize_audio: bool = Form(True),
    render_quality: Literal["fast", "high"] = Form("fast"),
    color_pop: bool = Form(False),
    ollama_model: str = Form("gemma2:9b"),
    enable_visual_hooks: bool = Form(False),
    visual_hook_model: str = Form("gemma3:4b"),
    topic_focus: Optional[str] = Form(None),
    creator_hints: Optional[str] = Form(None),
    clip_range_start: Optional[float] = Form(None),
    clip_range_end: Optional[float] = Form(None),
    enable_custom_gameplay: bool = Form(False),
    attach_gameplay_only: bool = Form(False),
    kick_full_frame_streamer: bool = Form(False),
    kick_streamer_overlay: Optional[str] = Form(None),
    gameplay_folder: Optional[str] = Form(None),
    gameplay_paths_json: Optional[str] = Form(None),
    gameplay_files: Optional[List[UploadFile]] = File(None),
    output_dir: Optional[str] = Form(None),
):
    """Create a new automatic clip job from local file or URL."""
    try:
        await asyncio.to_thread(auth_client.require_active_access)
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    if min_duration > max_duration:
        min_duration, max_duration = max_duration, min_duration

    if clip_range_start is not None and clip_range_start < 0:
        clip_range_start = 0.0
    if clip_range_end is not None and clip_range_end <= 0:
        clip_range_end = None
    if (
        clip_range_start is not None
        and clip_range_end is not None
        and clip_range_end <= clip_range_start
    ):
        raise HTTPException(status_code=400, detail="End time must be greater than start time")

    all_local_paths: List[str] = []
    seen_local = set()

    def _add_local_path(p: str):
        norm = os.path.normpath(p)
        if norm not in seen_local:
            seen_local.add(norm)
            all_local_paths.append(norm)

    if file:
        upload_dir = UPLOADS_DIR
        upload_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path((file.filename or "upload.mp4").replace("\\", "/")).name
        up_p = str(upload_dir / f"{uuid.uuid4().hex}_{safe_name}")
        with open(up_p, "wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
        _add_local_path(up_p)
    if files:
        upload_dir = UPLOADS_DIR
        upload_dir.mkdir(parents=True, exist_ok=True)
        for up in files:
            if not up or not up.filename:
                continue
            safe_name = Path(up.filename.replace("\\", "/")).name
            up_p = str(upload_dir / f"{uuid.uuid4().hex}_{safe_name}")
            with open(up_p, "wb") as f:
                while True:
                    chunk = await up.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            _add_local_path(up_p)
    if file_path:
        if not os.path.isfile(file_path):
            raise HTTPException(status_code=400, detail=f"Local file not found: {file_path}")
        _add_local_path(file_path)
    if file_paths_json:
        try:
            raw_paths = json.loads(file_paths_json)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid file_paths_json")
        if isinstance(raw_paths, list):
            for rp in raw_paths:
                if not isinstance(rp, str) or not rp.strip():
                    continue
                if not os.path.isfile(rp):
                    raise HTTPException(status_code=400, detail=f"Local file not found: {rp}")
                _add_local_path(rp)

    file_path_var = all_local_paths[0] if all_local_paths else None
    extra_file_paths = all_local_paths[1:] if len(all_local_paths) > 1 else []
    if all_local_paths:
        source_type = VideoSourceType.LOCAL
    elif not url:
        raise HTTPException(status_code=400, detail="Provide either a video file, local file_path, or URL")

    if url and "kick.com" in str(url).lower():
        source_type = VideoSourceType.KICK

    parsed_gp_paths: List[str] = []
    if gameplay_paths_json:
        try:
            raw_list = json.loads(gameplay_paths_json)
            if isinstance(raw_list, list):
                parsed_gp_paths = [str(p) for p in raw_list if isinstance(p, str) and p.strip()]
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid gameplay_paths_json")

    if gameplay_files:
        gp_dir = GAMEPLAY_POOL_DIR
        gp_dir.mkdir(parents=True, exist_ok=True)
        for gp_up in gameplay_files:
            if not gp_up or not gp_up.filename:
                continue
            gp_name = Path(gp_up.filename.replace("\\", "/")).name
            gp_dest = gp_dir / gp_name
            with open(gp_dest, "wb") as gf:
                while True:
                    chunk = await gp_up.read(1024 * 1024)
                    if not chunk:
                        break
                    gf.write(chunk)
            parsed_gp_paths.append(str(gp_dest))

    if attach_gameplay_only:
        enable_custom_gameplay = True
        layout_mode = LayoutMode.SPLIT_50
        enable_facecam = False
        enable_hook_banner = False
        enable_subtitles = False
        enable_captions = False
        transcribe_only = False
        review_before_render = False
        kick_full_frame_streamer = True
    elif enable_custom_gameplay:
        layout_mode = LayoutMode.SPLIT_50
        enable_facecam = True

    resolved_output_dir: Optional[str] = None
    if output_dir and output_dir.strip():
        try:
            out_path = Path(output_dir.strip())
            out_path.mkdir(parents=True, exist_ok=True)
            resolved_output_dir = str(out_path)
        except OSError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot use export folder '{output_dir.strip()}': {exc}",
            )

    resolved_kick_overlay = (
        normalize_kick_streamer_overlay(kick_streamer_overlay)
        if source_type in (VideoSourceType.KICK, VideoSourceType.LOCAL) else None
    )

    env_visual_hooks = os.environ.get("VELOCITY_ENABLE_VISUAL_HOOKS", "0").strip().lower() in (
        "1", "true", "yes", "on",
    )
    resolved_visual_hooks = (
        bool(enable_visual_hooks)
        if isinstance(enable_visual_hooks, bool)
        else False
    ) or env_visual_hooks
    resolved_visual_model = (
        (visual_hook_model if isinstance(visual_hook_model, str) else "gemma3:4b").strip()
        or "gemma3:4b"
    )

    clip_config = ClipConfig(
        min_duration=min_duration,
        max_duration=max_duration,
        target_count=target_count,
        enable_captions=enable_captions,
        enable_dynamic_captions=enable_dynamic_captions,
        enable_hook_banner=enable_hook_banner,
        enable_emojis=enable_emojis,
        enable_live_indicator=enable_live_indicator,
        enable_facecam=enable_facecam,
        facecam_crop_x=facecam_crop_x,
        facecam_crop_y=facecam_crop_y,
        facecam_crop_w=facecam_crop_w,
        facecam_crop_h=facecam_crop_h,
        facecam_position=facecam_position,
        facecam_size_percent=facecam_size_percent,
        layout_mode=layout_mode,
        caption_vertical_position=caption_vertical_position,
        caption_horizontal_position=caption_horizontal_position,
        caption_width_percent=caption_width_percent,
        caption_font_size=caption_font_size,
        caption_bg_opacity=caption_bg_opacity,
        caption_corner_radius=caption_corner_radius,
        caption_duration=caption_duration,
        enable_subtitles=enable_subtitles,
        subtitle_font=subtitle_font,
        subtitle_font_size=subtitle_font_size,
        subtitle_vertical_position=subtitle_vertical_position,
        subtitle_bg_opacity=subtitle_bg_opacity,
        subtitle_style=subtitle_style,
        subtitle_highlight_color=(subtitle_highlight_color or "#FACC15").strip() or "#FACC15",
        hook_theme=hook_theme,
        censor_profanity=censor_profanity,
        review_before_render=review_before_render,
        transcribe_only=transcribe_only,
        normalize_audio=normalize_audio,
        render_quality=render_quality,
        color_pop=color_pop,
        ollama_model=(ollama_model or "qwen2.5:7b").strip() or "qwen2.5:7b",
        enable_visual_hooks=resolved_visual_hooks,
        visual_hook_model=resolved_visual_model,
        topic_focus=topic_focus.strip() if topic_focus and topic_focus.strip() else None,
        creator_hints=creator_hints.strip() if creator_hints and creator_hints.strip() else None,
        clip_range_start=clip_range_start,
        clip_range_end=clip_range_end,
        enable_custom_gameplay=enable_custom_gameplay,
        attach_gameplay_only=attach_gameplay_only,
        kick_full_frame_streamer=kick_full_frame_streamer,
        kick_streamer_overlay=resolved_kick_overlay,
        gameplay_folder=gameplay_folder.strip() if gameplay_folder and gameplay_folder.strip() else None,
        gameplay_paths=parsed_gp_paths,
        output_dir=resolved_output_dir,
    )

    if enable_custom_gameplay and not ClipAssembler._resolve_gameplay_pool(clip_config):
        raise HTTPException(
            status_code=400,
            detail="Kick / Custom Gameplay mode requires at least 1 gameplay clip (upload 10-20 gameplay clips or enter a valid gameplay folder).",
        )

    video_input = VideoInput(
        source_type=source_type,
        file_path=file_path_var,
        extra_file_paths=extra_file_paths,
        url=url,
        clip_config=clip_config
    )

    job = ClipJob(input=video_input, source_video_path=file_path_var)
    with jobs_lock:
        jobs[job.id] = job
    persist_job_records()

    background_tasks.add_task(process_job, job.id)

    logger.info(f"Created automatic job {job.id} for {source_type}")
    return job


@app.get("/api/jobs/{job_id}", response_model=ClipJob)
async def get_job(job_id: str):
    """Get job status and results."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        return jobs[job_id]


@app.get("/api/jobs", response_model=List[ClipJob])
async def list_jobs():
    """List all jobs (most recent first)."""
    with jobs_lock:
        return sorted(jobs.values(), key=lambda j: j.created_at, reverse=True)


@app.get("/api/jobs/{job_id}/progress")
async def job_progress(job_id: str):
    """Server-sent events for real-time progress updates."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")

    queue: asyncio.Queue = asyncio.Queue()
    progress_subscribers.setdefault(job_id, []).append(queue)

    terminal_statuses = {
        JobStatus.AWAITING_TRANSCRIPT,
        JobStatus.AWAITING_REVIEW,
        JobStatus.COMPLETED,
        JobStatus.PARTIALLY_COMPLETED,
        JobStatus.CANCELLED,
        JobStatus.FAILED,
        JobStatus.INTERRUPTED,
    }

    async def event_generator():
        try:
            with jobs_lock:
                job = jobs.get(job_id)
                if not job:
                    return
                initial = JobProgress(
                    job_id=job_id,
                    status=job.status,
                    progress=job.progress,
                    current_step=job.current_step,
                    message=job.error or (job.telemetry or {}).get("detail"),
                    telemetry=dict(job.telemetry) if job.telemetry else None,
                )
            yield f"data: {initial.model_dump_json()}\n\n"
            if initial.status in terminal_statuses:
                return

            while True:
                progress = await queue.get()
                yield f"data: {progress.model_dump_json()}\n\n"
                if progress.status in terminal_statuses:
                    break
        finally:
            subs = progress_subscribers.get(job_id)
            if subs and queue in subs:
                subs.remove(queue)
            if subs is not None and not subs:
                progress_subscribers.pop(job_id, None)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


def _export_single_clip_to_dir(clip_path: str, dest_dir: Path) -> str:
    """Move a staged preview clip into dest_dir safely (never crashing if preview stream still holds a lock)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    src = Path(clip_path)
    dst = dest_dir / src.name
    if _is_staged_clip(clip_path):
        try:
            if dst.exists() and dst.resolve() != src.resolve():
                os.remove(str(dst))
            os.rename(str(src), str(dst))
        except OSError:
            if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
                shutil.copy2(str(src), str(dst))
            try:
                os.unlink(str(src))
            except OSError:
                logger.debug("Deferred cleanup for locked staged preview clip: %s", src)
        try:
            if src.parent.is_dir() and not any(src.parent.iterdir()):
                src.parent.rmdir()
        except OSError:
            pass
        return str(dst)

    try:
        if src.resolve() != dst.resolve():
            shutil.copy2(str(src), str(dst))
    except OSError:
        if str(src) != str(dst):
            shutil.copy2(str(src), str(dst))
    return str(dst)


@app.post("/api/cleanup-unsaved")
async def cleanup_unsaved_endpoint():
    """Discard all un-downloaded staged preview clips across all jobs."""
    removed = cleanup_all_unsaved_previews()
    return {"removed": removed}


@app.post("/api/clips/{job_id}/save-all")
async def save_all_clips_to_folder(
    job_id: str, target_dir: Optional[str] = Form(None)
):
    """Export all staged/rendered clips from a job into the target (or configured) folder."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        clip_paths = list(job.clips)
        default_dir = _resolve_job_export_dir(job)

    dest_dir = (
        Path(target_dir.strip())
        if target_dir and target_dir.strip()
        else default_dir
    )
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Cannot create folder '{dest_dir}': {exc}")

    saved_files: List[str] = []
    updated_paths = list(clip_paths)
    failed_exports: List[str] = []
    for idx, src_str in enumerate(clip_paths):
        if not src_str:
            continue
        if not os.path.isfile(src_str):
            candidate = dest_dir / Path(src_str).name
            if candidate.is_file():
                updated_paths[idx] = str(candidate)
                saved_files.append(str(candidate))
            continue
        try:
            exported_path = _export_single_clip_to_dir(src_str, dest_dir)
            saved_files.append(exported_path)
            if _is_staged_clip(src_str):
                updated_paths[idx] = exported_path
        except Exception as exc:
            logger.warning("Failed to export clip %s: %s", src_str, exc)
            failed_exports.append(f"#{idx + 1}: {exc}")

    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].clips = updated_paths
            jobs[job_id].updated_at = datetime.now()
    persist_job_records()

    if not saved_files:
        detail = f"Failed to export clips to '{dest_dir}'"
        if failed_exports:
            detail += f": {failed_exports[0]}"
        raise HTTPException(status_code=500 if failed_exports else 404, detail=detail)

    return {
        "saved_dir": str(dest_dir),
        "count": len(saved_files),
        "files": saved_files,
        "clips": updated_paths,
    }


@app.post("/api/clips/{job_id}/{clip_index}/download")
async def download_single_clip(
    job_id: str, clip_index: int, target_dir: Optional[str] = Form(None)
):
    """Explicitly export a single preview clip to the download/export folder."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if clip_index < 0 or clip_index >= len(job.clips):
            raise HTTPException(status_code=404, detail="Clip not found")
        clip_path = job.clips[clip_index]
        default_dir = _resolve_job_export_dir(job)

    dest_dir = (
        Path(target_dir.strip())
        if target_dir and target_dir.strip()
        else default_dir
    )
    if not clip_path or not os.path.isfile(clip_path):
        candidate = dest_dir / Path(clip_path).name if clip_path else None
        if candidate and candidate.is_file():
            with jobs_lock:
                if job_id in jobs and clip_index < len(jobs[job_id].clips):
                    jobs[job_id].clips[clip_index] = str(candidate)
                    updated_clips = list(jobs[job_id].clips)
                else:
                    updated_clips = []
            persist_job_records()
            return {
                "clip_index": clip_index,
                "path": str(candidate),
                "saved_dir": str(dest_dir),
                "clips": updated_clips,
                "already_exported": True,
            }
        raise HTTPException(status_code=404, detail="Clip file not found")
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Cannot create folder '{dest_dir}': {exc}")

    was_staged = _is_staged_clip(clip_path)
    exported_path = _export_single_clip_to_dir(clip_path, dest_dir)

    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        cur_job = jobs[job_id]
        if was_staged and clip_index < len(cur_job.clips):
            cur_job.clips[clip_index] = exported_path
            cur_job.updated_at = datetime.now()
        updated_clips = list(cur_job.clips)

    if was_staged:
        persist_job_records()

    return {
        "clip_index": clip_index,
        "path": exported_path,
        "saved_dir": str(dest_dir),
        "clips": updated_clips,
        "already_exported": not was_staged,
    }


@app.post("/api/clips/{job_id}/discard-unsaved")
async def discard_unsaved_clips(job_id: str):
    """Delete any un-downloaded staged preview clips for this job."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        removed = _prune_staged_from_job(job)
        job.updated_at = datetime.now()
        updated_clips = list(job.clips)
        updated_moments = [m.model_dump() for m in job.moments]
    if removed:
        persist_job_records()
    return {
        "removed": removed,
        "clips": updated_clips,
        "moments": updated_moments,
    }


@app.delete("/api/clips/{job_id}/{clip_index}")
async def delete_single_clip(job_id: str, clip_index: int):
    """Delete a specific clip (staged preview or exported file) from the job and disk."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if clip_index < 0 or clip_index >= len(job.clips):
            raise HTTPException(status_code=404, detail="Clip not found")
        clip_path = job.clips.pop(clip_index)
        if len(job.moments) == len(job.clips) + 1:
            job.moments.pop(clip_index)
        job.updated_at = datetime.now()
        updated_clips = list(job.clips)
        updated_moments = [m.model_dump() for m in job.moments]

    _remove_file_and_empty_stage_dir(clip_path)
    persist_job_records()
    return {
        "deleted": True,
        "clips": updated_clips,
        "moments": updated_moments,
    }


@app.get("/api/clips/{job_id}/{clip_index}")
async def get_clip(job_id: str, clip_index: int):
    """Stream a staged or exported clip."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if clip_index < 0 or clip_index >= len(job.clips):
            raise HTTPException(status_code=404, detail="Clip not found")
        clip_path = job.clips[clip_index]

    if not os.path.exists(clip_path):
        raise HTTPException(status_code=404, detail="Clip file not found")

    return FileResponse(
        clip_path,
        media_type="video/mp4",
        filename=os.path.basename(clip_path)
    )


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str):
    """Delete a job and its generated clip files."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if job.status in ACTIVE_JOB_STATUSES:
            raise HTTPException(status_code=409, detail="Cannot delete a running job")
        clips_to_delete = list(job.clips)
        source_video_path = job.source_video_path
        source_type = job.input.source_type
        del jobs[job_id]

    for clip_path in clips_to_delete:
        _remove_file_and_empty_stage_dir(clip_path)

    staged_job_dir = STAGED_CLIPS_ROOT / job_id
    if staged_job_dir.is_dir():
        shutil.rmtree(staged_job_dir, ignore_errors=True)

    if source_video_path and source_type != VideoSourceType.LOCAL:
        try:
            os.remove(source_video_path)
        except OSError:
            pass

    persist_job_records()
    return {"message": "Job deleted"}


@app.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: str, background_tasks: BackgroundTasks):
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if job.status in ACTIVE_JOB_STATUSES:
            raise HTTPException(status_code=409, detail="Job is already running")
        _prune_staged_from_job(job)
        job.status = JobStatus.PENDING
        job.progress = 0.0
        job.error = None
        job.current_step = ""
        job.clips = []
        job.moments = []
        job.failed_clip_indices = []
        job.updated_at = datetime.now()
    persist_job_records()
    background_tasks.add_task(process_job, job_id)
    logger.info(f"Retrying job {job_id}")
    return {"message": "retry started", "job_id": job_id}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    """Cooperatively cancel an active or paused job."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if job.status not in ACTIVE_JOB_STATUSES and job.status != JobStatus.AWAITING_REVIEW:
            return {"message": "Job already finished", "status": job.status}
        cancelled_jobs.add(job_id)
        paused_jobs.discard(job_id)
        paused_pre_status.pop(job_id, None)
        _prune_staged_from_job(job)
        job.status = JobStatus.CANCELLED
        job.current_step = "cancelled"
        job.error = "Cancelled by user"
        job.updated_at = datetime.now()
        prog = job.progress
    update_progress(job_id, prog, "cancelled", "Cancelled by user")
    persist_job_records()
    return {"message": "cancel requested", "job_id": job_id}


@app.post("/api/jobs/{job_id}/pause")
async def pause_job(job_id: str):
    """Pause an active downloading, transcribing, or exporting job safely."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if job.status == JobStatus.PAUSED:
            return {"message": "already paused", "job_id": job_id, "status": job.status}
        if job.status not in ACTIVE_JOB_STATUSES:
            raise HTTPException(status_code=409, detail="Job cannot be paused in its current state")
        paused_pre_status[job_id] = job.status
        paused_jobs.add(job_id)
        job.status = JobStatus.PAUSED
        job.updated_at = datetime.now()
        prog = job.progress
    update_progress(job_id, prog, "paused", "Paused by user")
    persist_job_records()
    return {"message": "paused", "job_id": job_id, "status": JobStatus.PAUSED}


@app.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str):
    """Resume a paused job cleanly right where it left off."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if job.status != JobStatus.PAUSED:
            return {"message": "Job is not paused", "job_id": job_id, "status": job.status}
        paused_jobs.discard(job_id)
        restored = paused_pre_status.pop(job_id, JobStatus.ASSEMBLING_CLIPS)
        job.status = restored
        job.updated_at = datetime.now()
        prog = job.progress
        step = job.current_step or "assembling"
    update_progress(job_id, prog, step, "Resuming processing...")
    persist_job_records()
    return {"message": "resumed", "job_id": job_id, "status": restored}


def _load_job_transcript_segments(job: ClipJob) -> List[Dict[str, Any]]:
    t_path = Path(job.transcript_path) if job.transcript_path else (assembler.temp_dir / f"{job.id}_transcript.json")
    if t_path.is_file():
        try:
            return assembler.transcriber.load_transcript(str(t_path))
        except Exception:
            pass
    if job.source_video_path:
        src_key = assembler._source_cache_key(job, job.source_video_path)
        if src_key:
            cached = assembler.cache.load_transcript(f"{src_key}_fg2")
            if isinstance(cached, list):
                return cached
    return []


@app.get("/api/jobs/{job_id}/transcript")
async def get_job_transcript(job_id: str):
    """Return Notepad-formatted timestamped transcript for copy/download."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
    segs = _load_job_transcript_segments(job)
    src_lbl = str(job.input.url or job.input.file_path or job.id)
    cfg = job.input.clip_config
    req_count = int(cfg.target_count or 10)
    min_dur = int(cfg.min_duration or 15)
    max_dur = int(cfg.max_duration or 45)
    formatted = ClipAssembler.format_transcript_txt(
        segs,
        source_label=src_lbl,
        target_count=req_count,
        min_duration=min_dur,
        max_duration=max_dur,
    )
    return {
        "job_id": job.id,
        "segment_count": len(segs),
        "target_count": req_count,
        "min_duration": min_dur,
        "max_duration": max_dur,
        "text": formatted,
        "video_duration": job.video_duration,
    }


@app.post("/api/jobs/{job_id}/parse-moments-txt")
async def parse_job_moments_txt(job_id: str, payload: ParseMomentsTxtPayload):
    """Parse VIDEO N / Timestamp / Caption TXT blocks for preview & editing before rendering."""
    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
    segs = _load_job_transcript_segments(job)
    dur = float(job.video_duration or 0.0)
    parsed_moments, errors = ClipAssembler.parse_moments_txt(
        payload.raw_text,
        transcript=segs,
        video_duration=dur,
    )
    return {
        "job_id": job.id,
        "moments": [m.model_dump() for m in parsed_moments],
        "errors": errors,
        "count": len(parsed_moments),
    }


@app.post("/api/jobs/{job_id}/render-approved")
async def render_approved_moments_route(
    job_id: str, payload: ApprovedMomentsPayload, background_tasks: BackgroundTasks
):
    """Render only user-reviewed/selected or TXT-imported moments."""
    try:
        await asyncio.to_thread(auth_client.require_active_access)
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    if not payload.moments:
        raise HTTPException(status_code=400, detail="Select at least 1 moment to render")

    with jobs_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        job = jobs[job_id]
        if job.status in ACTIVE_JOB_STATUSES:
            raise HTTPException(status_code=409, detail="Job is already running")
        cancelled_jobs.discard(job_id)
        if job.status == JobStatus.AWAITING_TRANSCRIPT and any(
            (m.hook_text or "").strip() for m in payload.moments
        ):
            job.input.clip_config.enable_hook_banner = True
        job.moments = list(payload.moments)
        job.clips = []
        job.failed_clip_indices = []
        job.error = None
        job.status = JobStatus.ASSEMBLING_CLIPS
        job.progress = 0.74
        job.current_step = "assembling"
        job.updated_at = datetime.now()
    persist_job_records()
    background_tasks.add_task(render_approved_task, job_id)
    return {"message": "rendering approved moments", "job_id": job_id, "count": len(payload.moments)}


@app.get("/api/models")
async def list_ollama_models():
    """List local Ollama LLM models with sensible defaults (prioritizing 6GB-VRAM friendly models)."""
    defaults = ["qwen2.5:7b", "gemma3:4b", "gemma2:9b"]
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/tags")
        with urllib.request.urlopen(req, timeout=2) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                names = [
                    str(m.get("name"))
                    for m in data.get("models", [])
                    if isinstance(m, dict) and m.get("name")
                ]
                if names:
                    pref = {"qwen2.5:7b": 0, "gemma3:4b": 1, "gemma2:9b": 2}
                    names.sort(key=lambda n: (pref.get(n, 10), n))
                    return {"models": names}
    except Exception:
        pass
    return {"models": defaults}


@app.get("/api/gameplay-pool")
async def list_gameplay_pool():
    """List saved random background gameplay clips available for Kick / Custom Gameplay mode."""
    gp_dir = GAMEPLAY_POOL_DIR
    gp_dir.mkdir(parents=True, exist_ok=True)
    exts = {'.mp4', '.mkv', '.mov', '.webm', '.flv', '.avi'}
    items = []
    for f in sorted(gp_dir.iterdir()):
        if f.is_file() and f.suffix.lower() in exts:
            items.append({"name": f.name, "path": str(f), "size_bytes": f.stat().st_size})
    return {"clips": items, "count": len(items)}


@app.post("/api/gameplay-pool/upload")
async def upload_gameplay_pool(files: List[UploadFile] = File(...)):
    """Upload multiple random gameplay clips (e.g. 10-20) into the reusable gameplay pool."""
    gp_dir = GAMEPLAY_POOL_DIR
    gp_dir.mkdir(parents=True, exist_ok=True)
    exts = {'.mp4', '.mkv', '.mov', '.webm', '.flv', '.avi'}
    saved = []
    for up in files:
        if not up or not up.filename:
            continue
        safe_name = Path(up.filename.replace("\\", "/")).name
        if Path(safe_name).suffix.lower() not in exts:
            continue
        dest = gp_dir / safe_name
        with open(dest, "wb") as out_f:
            while True:
                chunk = await up.read(1024 * 1024)
                if not chunk:
                    break
                out_f.write(chunk)
        saved.append({"name": safe_name, "path": str(dest), "size_bytes": dest.stat().st_size})
    return {"uploaded": saved, "count": len(saved)}


@app.delete("/api/gameplay-pool/{filename}")
async def delete_gameplay_clip(filename: str):
    """Remove a single clip from the gameplay pool."""
    safe_name = Path(filename.replace("\\", "/")).name
    target = GAMEPLAY_POOL_DIR / safe_name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Gameplay clip not found")
    target.unlink()
    return {"deleted": safe_name}


@app.delete("/api/gameplay-pool")
async def clear_gameplay_pool():
    """Clear all clips from the saved gameplay pool."""
    gp_dir = GAMEPLAY_POOL_DIR
    removed = 0
    if gp_dir.is_dir():
        for f in gp_dir.iterdir():
            if f.is_file():
                f.unlink()
                removed += 1
    return {"removed": removed}


_gameplay_dialog_lock = threading.Lock()


def _browse_system_gameplay_sync(mode: str) -> List[str]:
    """Open native Windows file or folder picker via tkinter on a worker thread."""
    import tkinter as tk
    from tkinter import filedialog

    with _gameplay_dialog_lock:
        root = tk.Tk()
        try:
            root.withdraw()
            try:
                root.wm_attributes("-topmost", True)
            except Exception:
                pass
            root.update()
            if mode == "folder":
                selected = filedialog.askdirectory(
                    parent=root,
                    title="Select Gameplay Footage Folder",
                    mustexist=True,
                )
                return [os.path.normpath(selected)] if selected else []

            selected = filedialog.askopenfilenames(
                parent=root,
                title="Select Gameplay Video(s)",
                filetypes=[
                    ("Video files", "*.mp4 *.mkv *.mov *.webm *.avi"),
                    ("All files", "*.*"),
                ],
            )
            return [os.path.normpath(p) for p in selected] if selected else []
        finally:
            try:
                root.destroy()
            except Exception:
                pass


@app.post("/api/gameplay-dialog/browse")
async def browse_system_gameplay(mode: str = "files"):
    """Open a native OS file or folder dialog and return selected local paths."""
    if mode not in ("files", "folder"):
        raise HTTPException(status_code=400, detail="mode must be 'files' or 'folder'")
    paths = await asyncio.to_thread(_browse_system_gameplay_sync, mode)
    return {"mode": mode, "paths": paths}


@app.get("/api/auth/status")
async def auth_status_route():
    """Check current saved login session + Supabase access & device lock."""
    return await asyncio.to_thread(auth_client.get_session_status, True)


@app.post("/api/auth/login")
async def auth_login_route(payload: LoginPayload):
    """Sign in with Supabase email/password, verify Admin approval, and save persistent session."""
    try:
        return await asyncio.to_thread(auth_client.login, payload.email, payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/api/auth/signup")
async def auth_signup_route(payload: LoginPayload):
    """Create a pending account in Supabase Auth (Admin still must activate it in app_users)."""
    try:
        return await asyncio.to_thread(auth_client.signup, payload.email, payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/api/auth/logout")
async def auth_logout_route():
    """Sign out and clear local saved session."""
    await asyncio.to_thread(auth_client.logout)
    return {"ok": True}


@app.get("/api/auth/admin/users")
async def auth_admin_list_users_route():
    """Admin-only: list all approved/disabled friend accounts."""
    try:
        return {"users": await asyncio.to_thread(auth_client.admin_list_users)}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/auth/admin/add-friend")
async def auth_admin_add_friend_route(payload: AdminAddFriendPayload):
    """Admin-only: create a friend login and activate it in app_users."""
    try:
        row = await asyncio.to_thread(
            auth_client.admin_add_friend,
            payload.email,
            payload.password,
            payload.max_devices,
            payload.expires_at,
        )
        return {"user": row}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/auth/admin/update-user")
async def auth_admin_update_user_route(payload: AdminUpdateUserPayload):
    """Admin-only: enable/disable access, change device cap/expiry, or reset linked PCs."""
    try:
        row = await asyncio.to_thread(
            auth_client.admin_update_user,
            payload.user_id,
            payload.is_active,
            payload.max_devices,
            payload.expires_at,
            payload.reset_devices,
        )
        return {"user": row}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/auth/admin/users/{user_id}")
async def auth_admin_delete_user_route(user_id: str):
    """Admin-only: remove a friend's app access row."""
    try:
        await asyncio.to_thread(auth_client.admin_delete_user, user_id)
        return {"deleted": user_id}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "version": "2.0.0",
        "mode": "automatic",
        "services": {
            "downloader": "ready",
            "transcriber": "ready",
            "moment_detector": "ready",
            "clip_assembler": "ready"
        }
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
