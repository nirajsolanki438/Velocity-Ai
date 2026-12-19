from pydantic import BaseModel, HttpUrl, Field
from typing import Any, Dict, Optional, List, Literal
from enum import Enum
import uuid
from datetime import datetime


class JobStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    TRANSCRIBING = "transcribing"
    DETECTING_MOMENTS = "detecting_moments"
    AWAITING_TRANSCRIPT = "awaiting_transcript"
    AWAITING_REVIEW = "awaiting_review"
    ASSEMBLING_CLIPS = "assembling_clips"
    PAUSED = "paused"
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


KICK_STREAMER_OVERLAY_SLUGS = ("lospollostv", "cuffem", "n3on", "adinross")
_KICK_OVERLAY_ALIASES = {
    "lospollostv": "lospollostv",
    "lospollos": "lospollostv",
    "cuffem": "cuffem",
    "n3on": "n3on",
    "neon": "n3on",
    "adinross": "adinross",
    "adin": "adinross",
}


def normalize_kick_streamer_overlay(value: Optional[str]) -> Optional[str]:
    """Normalize supported Kick streamer overlay keys (lospollostv, cuffem, n3on, adinross)."""
    if not value:
        return None
    slug = str(value).strip().lower().lstrip("@")
    slug = slug.split("kick.com/")[-1].split("/")[0].split("?")[0].strip()
    return _KICK_OVERLAY_ALIASES.get(slug)


class VideoSourceType(str, Enum):
    LOCAL = "local"
    YOUTUBE = "youtube"
    TWITCH = "twitch"
    KICK = "kick"
    OTHER = "other"


class LayoutMode(str, Enum):
    CENTER_CROP = "center_crop"
    BACKGROUND_FILL = "background_fill"
    SPLIT_50 = "split_50"


class FacecamPosition(str, Enum):
    TOP_RIGHT = "top_right"
    TOP_LEFT = "top_left"
    BOTTOM_RIGHT = "bottom_right"
    BOTTOM_LEFT = "bottom_left"


class ClipConfig(BaseModel):
    min_duration: int = Field(default=15, ge=15, le=60)
    max_duration: int = Field(default=45, ge=15, le=60)
    target_count: int = Field(default=10, ge=1, le=30)
    enable_captions: bool = True
    enable_dynamic_captions: bool = False
    enable_hook_banner: bool = True
    enable_emojis: bool = True
    enable_facecam: bool = False
    facecam_crop_x: int = 0
    facecam_crop_y: int = 0
    facecam_crop_w: int = 0
    facecam_crop_h: int = 0
    facecam_position: FacecamPosition = FacecamPosition.TOP_RIGHT
    facecam_size_percent: float = Field(default=15.0, ge=5.0, le=30.0)
    layout_mode: LayoutMode = LayoutMode.BACKGROUND_FILL
    enable_live_indicator: bool = False
    # Hook caption settings
    caption_vertical_position: float = Field(default=0.5, ge=0.0, le=1.0)
    caption_horizontal_position: float = Field(default=0.5, ge=0.0, le=1.0)
    caption_width_percent: float = Field(default=80.0, ge=30.0, le=100.0)
    caption_font_size: int = Field(default=44, ge=12, le=96)
    caption_bg_opacity: float = Field(default=0.9, ge=0.0, le=1.0)
    caption_corner_radius: int = Field(default=18, ge=0, le=40)
    caption_duration: float = Field(default=60.0, ge=0.0, le=60.0)
    target_resolution: tuple = (1080, 1920)
    # Speech subtitle settings
    enable_subtitles: bool = False
    subtitle_font: str = "Arial"
    subtitle_font_size: int = Field(default=48, ge=12, le=80)
    subtitle_vertical_position: float = Field(default=0.42, ge=0.0, le=1.0)
    subtitle_bg_opacity: float = Field(default=0.6, ge=0.0, le=1.0)
    subtitle_style: str = "word_pop"  # word_pop, box, outline, none
    subtitle_highlight_color: str = "#FACC15"
    hook_theme: Literal["light", "dark"] = "light"
    censor_profanity: bool = True
    review_before_render: bool = False
    transcribe_only: bool = False
    normalize_audio: bool = True
    render_quality: Literal["fast", "high"] = "fast"
    color_pop: bool = False
    ollama_model: str = "qwen2.5:7b"
    enable_visual_hooks: bool = False
    visual_hook_model: str = "gemma3:4b"
    creator_hints: Optional[str] = None
    topic_focus: Optional[str] = None
    clip_range_start: Optional[float] = Field(default=None, ge=0.0)
    clip_range_end: Optional[float] = Field(default=None, gt=0.0)
    # Kick / custom external gameplay pool (bottom 50% in split_50)
    enable_custom_gameplay: bool = False
    attach_gameplay_only: bool = False
    kick_full_frame_streamer: bool = False
    kick_streamer_overlay: Optional[str] = None
    gameplay_folder: Optional[str] = None
    gameplay_paths: List[str] = Field(default_factory=list)
    output_dir: Optional[str] = None


class VideoInput(BaseModel):
    source_type: VideoSourceType
    file_path: Optional[str] = None
    extra_file_paths: List[str] = Field(default_factory=list)
    url: Optional[HttpUrl] = None
    clip_config: ClipConfig = ClipConfig()


class Moment(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    start_time: float
    end_time: float
    score: float
    category: str
    description: str
    transcript_segment: str
    hook_text: Optional[str] = None
    source_file_path: Optional[str] = None
    participants: List[str] = Field(default_factory=list)
    speaker_turns: List[str] = Field(default_factory=list)
    interaction_summary: Optional[str] = None
    # Strictly isolated visual identity & interaction metadata (never overwrites participants/interaction_summary)
    visual_identities: List[str] = Field(default_factory=list)
    visual_interaction_summary: Optional[str] = None
    visual_analyzed: bool = False


class ClipJob(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    status: JobStatus = JobStatus.PENDING
    progress: float = 0.0
    current_step: str = ""
    input: VideoInput
    moments: List[Moment] = []
    clips: List[str] = []
    failed_clip_indices: List[int] = Field(default_factory=list)
    error: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    source_video_path: Optional[str] = None
    transcript_path: Optional[str] = None
    video_duration: Optional[float] = None
    telemetry: Optional[Dict[str, Any]] = None


class JobProgress(BaseModel):
    job_id: str
    status: JobStatus
    progress: float
    current_step: str
    message: Optional[str] = None
    telemetry: Optional[Dict[str, Any]] = None


class ClipResult(BaseModel):
    job_id: str
    clip_path: str
    moment: Moment
    duration: float
