import html
import json
import logging
import os
import shutil
import subprocess
import tempfile
import textwrap
import time
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.models.schemas import ClipConfig, FacecamPosition, normalize_kick_streamer_overlay
from backend.paths import FFMPEG_PATH, FFPROBE_PATH, KICK_LAYERS_DIR, TEMP_DIR as DEFAULT_TEMP_DIR

logger = logging.getLogger(__name__)

_EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


class VideoProcessor:
    def __init__(self):
        self.ffmpeg_path = FFMPEG_PATH
        self.ffprobe_path = FFPROBE_PATH

    def _render_hook_png(
        self,
        hook_text: str,
        target_w: int,
        target_h: int,
        fs: int,
        vx: float,
        vy: float,
        width_pct: float,
        opacity: float,
        radius: int,
        temp_dir: Path,
        theme: str = "light",
    ) -> Optional[str]:
        """Render the hook caption banner as a transparent RGBA PNG with color Windows emojis via Edge."""
        edge_exe = next((p for p in _EDGE_PATHS if os.path.exists(p)), None)
        if not edge_exe:
            return None

        clamped_opacity = max(0.0, min(1.0, opacity))
        clamped_w = max(25.0, min(95.0, width_pct))
        left_px = max(80, min(target_w - 80, int(target_w * vx)))
        top_px = max(60, min(target_h - 60, int(target_h * vy)))
        pad_v = max(12, int(fs * 0.34))
        pad_h = max(18, int(fs * 0.52))
        safe_text = html.escape(" ".join(hook_text.split()))
        is_dark = str(theme).lower() == "dark"
        bg_rgba = (
            f"rgba(11, 16, 29, {clamped_opacity:.3f})"
            if is_dark else
            f"rgba(255, 255, 255, {clamped_opacity:.3f})"
        )
        fg_color = "#FFFFFF" if is_dark else "#000000"
        border_rule = (
            "border: 2px solid rgba(255, 255, 255, 0.18); "
            "box-shadow: 0 12px 30px rgba(0, 0, 0, 0.45);"
            if is_dark else
            "box-shadow: 0 10px 28px rgba(0, 0, 0, 0.28);"
        )

        html_doc = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {target_w}px;
    height: {target_h}px;
    overflow: hidden;
    background: transparent;
  }}
  .banner {{
    position: absolute;
    left: {left_px}px;
    top: {top_px}px;
    transform: translate(-50%, -50%);
    max-width: {clamped_w:.1f}%;
    width: max-content;
    background: {bg_rgba};
    color: {fg_color};
    {border_rule}
    border-radius: {max(0, radius)}px;
    padding: {pad_v}px {pad_h}px;
    font-family: "Segoe UI", Arial, "Segoe UI Emoji", "Apple Color Emoji", "Noto Color Emoji", sans-serif;
    font-size: {fs}px;
    font-weight: 700;
    line-height: 1.26;
    text-align: center;
    overflow-wrap: break-word;
    white-space: normal;
  }}
</style>
</head>
<body>
  <div class="banner">{safe_text}</div>
</body>
</html>
"""
        html_path: Optional[str] = None
        profile_dir: Optional[str] = None
        png_path: Optional[str] = None
        try:
            temp_dir.mkdir(parents=True, exist_ok=True)
            fd_html, html_path = tempfile.mkstemp(prefix="hook_", suffix=".html", dir=str(temp_dir))
            with os.fdopen(fd_html, 'w', encoding='utf-8') as f:
                f.write(html_doc)
            fd_png, png_path = tempfile.mkstemp(prefix="hook_", suffix=".png", dir=str(temp_dir))
            os.close(fd_png)
            profile_dir = tempfile.mkdtemp(prefix="hook_edge_", dir=str(temp_dir))

            cmd = [
                edge_exe,
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={profile_dir}",
                "--default-background-color=00000000",
                f"--window-size={target_w},{target_h}",
                f"--screenshot={png_path}",
                Path(html_path).as_uri(),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            if res.returncode == 0 and png_path and os.path.exists(png_path) and os.path.getsize(png_path) > 0:
                return png_path
            logger.warning("Edge hook banner render failed (rc=%s): %s", res.returncode, (res.stderr or "")[:200])
        except Exception as exc:
            logger.warning("Edge hook banner render failed (%s); falling back to ASS", exc)
        finally:
            if html_path and os.path.exists(html_path):
                try:
                    os.remove(html_path)
                except OSError:
                    pass
            if profile_dir and os.path.exists(profile_dir):
                shutil.rmtree(profile_dir, ignore_errors=True)

        if png_path and os.path.exists(png_path):
            try:
                os.remove(png_path)
            except OSError:
                pass
        return None

    def probe_video(self, input_path: str) -> Dict[str, Any]:
        """Get video metadata safely using ffprobe JSON output."""
        cmd = [
            self.ffprobe_path,
            '-v', 'error',
            '-show_entries', 'stream=codec_type,width,height,duration,r_frame_rate,codec_name:stream_tags=rotate:format=duration',
            '-of', 'json',
            input_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"ffprobe failed: {result.stderr}")

        data = json.loads(result.stdout)
        streams = data.get('streams') or []
        stream = next((s for s in streams if s.get('codec_type') == 'video'), streams[0] if streams else {})
        has_audio = any(s.get('codec_type') == 'audio' for s in streams)
        fmt = data.get('format') or {}

        fps_str = stream.get('r_frame_rate', '30/1')
        try:
            fps = float(Fraction(fps_str)) if fps_str and fps_str != '0/0' else 30.0
        except (ValueError, ZeroDivisionError):
            fps = 30.0

        raw_dur = stream.get('duration') or fmt.get('duration') or 0
        try:
            duration = float(raw_dur)
        except (TypeError, ValueError):
            duration = 0.0

        raw_rot = (stream.get('tags') or {}).get('rotate', 0)
        try:
            rotate = int(raw_rot)
        except (TypeError, ValueError):
            rotate = 0

        return {
            'width': int(stream.get('width', 0) or 0),
            'height': int(stream.get('height', 0) or 0),
            'duration': duration,
            'fps': fps,
            'codec': stream.get('codec_name', 'unknown'),
            'rotate': rotate,
            'has_audio': has_audio,
        }

    def _has_audio_stream(self, input_path: str) -> bool:
        """Check if input media contains an audio stream."""
        cmd = [
            self.ffprobe_path,
            '-v', 'error',
            '-select_streams', 'a:0',
            '-show_entries', 'stream=codec_type',
            '-of', 'csv=p=0',
            input_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        return result.returncode == 0 and bool(result.stdout.strip())

    def has_facecam_track(self, input_path: str) -> bool:
        """Check if video has multiple video tracks (potential facecam)."""
        cmd = [
            self.ffprobe_path,
            '-v', 'error',
            '-select_streams', 'v',
            '-show_entries', 'stream=index,codec_name',
            '-of', 'csv=p=0',
            input_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            lines = [line for line in result.stdout.strip().split('\n') if line.strip()]
            return len(lines) > 1
        return False

    @staticmethod
    def _sample_gray_frames(source_path: str, start: float, duration: float) -> Optional[List[Any]]:
        """Decode up to 3 grayscale frames once via OpenCV for vectorized UI-bar trimming."""
        if duration <= 0:
            return None
        try:
            import cv2
        except ImportError:
            return None

        cap = cv2.VideoCapture(source_path)
        if not cap.isOpened():
            return None
        try:
            frames = []
            for fraction in (0.15, 0.5, 0.85):
                ts_ms = max(0.0, (float(start) + float(duration) * fraction) * 1000.0)
                cap.set(cv2.CAP_PROP_POS_MSEC, ts_ms)
                ret, frame = cap.read()
                if ret and frame is not None:
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if len(frame.shape) == 3 else frame
                    frames.append(gray)
            return frames if frames else None
        except Exception:
            return None
        finally:
            cap.release()

    def _sample_bgr_frames(
        self,
        source_path: str,
        start: float,
        duration: float,
        src_w: int,
        src_h: int,
    ) -> List[Any]:
        """Sample evenly spaced full-resolution BGR frames for static overlay analysis."""
        if src_w < 64 or src_h < 64 or duration <= 0.2:
            return []
        try:
            import cv2
        except Exception:
            return []
        cap = cv2.VideoCapture(source_path)
        if not cap.isOpened():
            return []
        bgr_frames = []
        try:
            for fraction in (0.10, 0.24, 0.40, 0.56, 0.72, 0.88):
                ts_ms = max(0.0, (float(start) + float(duration) * fraction) * 1000.0)
                cap.set(cv2.CAP_PROP_POS_MSEC, ts_ms)
                ret, frame = cap.read()
                if ret and frame is not None and frame.shape[0] == src_h and frame.shape[1] == src_w:
                    bgr_frames.append(frame)
        except Exception:
            return []
        finally:
            cap.release()
        return bgr_frames

    def _detect_portrait_seam_and_caption_mask(
        self,
        bgr_frames: List[Any],
        src_w: int,
        src_h: int,
        temp_dir: Path,
        logo_boxes: Optional[List[Dict[str, int]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Detect horizontal split seam / KICK bar in portrait inputs and any rounded caption card (straddling or below)."""
        if src_h <= src_w or len(bgr_frames) < 4:
            return None
        try:
            import cv2
            import numpy as np
            import uuid

            mid_banners = [
                b for b in (logo_boxes or [])
                if b.get("is_banner") and int(src_h * 0.30) <= b.get("raw_y", 0) <= int(src_h * 0.78)
            ]
            banner_top: Optional[int] = min(int(b["raw_y"]) for b in mid_banners) if mid_banners else None
            banner_bot: Optional[int] = (
                max(int(b["raw_y"]) + int(b.get("raw_h", 0)) for b in mid_banners)
                if mid_banners else None
            )

            grays = [cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY).astype(np.float32) for fr in bgr_frames]
            side_w = max(24, min(96, int(src_w * 0.08)))
            y_lo = int(src_h * 0.34)
            y_hi = int(src_h * 0.64)
            seam_y: Optional[int] = None
            if y_hi > y_lo + 10:
                diffs = np.zeros(y_hi - y_lo, dtype=np.float32)
                for g in grays:
                    left_right = np.concatenate([g[:, :side_w], g[:, -side_w:]], axis=1)
                    band_diff = np.abs(left_right[y_lo + 1:y_hi + 1] - left_right[y_lo:y_hi]).mean(axis=1)
                    diffs += band_diff
                diffs /= float(len(grays))
                # If a KICK banner exists, prefer sharp edges strictly at or above banner_top so we never snap below KICK
                search_hi = min(y_hi, banner_top) - y_lo if banner_top is not None else len(diffs)
                if search_hi >= 8:
                    sub_diffs = diffs[:search_hi]
                    best_idx = int(np.argmax(sub_diffs))
                    cand_y = y_lo + best_idx + 1
                    med_diff = float(np.median(diffs))
                    if float(sub_diffs[best_idx]) >= max(10.0, med_diff * 2.1):
                        seam_y = cand_y

            if banner_top is not None:
                # Only keep an edge seam strictly above banner_top if it is clearly separate (e.g. y=960 vs KICK at y=1116)
                if seam_y is None or seam_y >= banner_top - int(src_h * 0.03):
                    seam_y = max(2, banner_top)
            elif seam_y is None:
                seam_y = src_h // 2

            # Search for persistent rounded white caption card:
            # Either straddling seam_y (Type 1) OR floating below KICK banner (Type 2)
            win_y0 = max(0, seam_y - int(src_h * 0.14))
            ref_bot = banner_bot if banner_bot is not None else seam_y
            win_y1 = min(src_h, max(seam_y, ref_bot) + int(src_h * 0.24))
            min_hits = max(3, int(len(bgr_frames) * 0.75))

            white_hits = np.zeros((win_y1 - win_y0, src_w), dtype=np.uint8)
            for fr in bgr_frames:
                sub = fr[win_y0:win_y1]
                hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
                wmask = (hsv[:, :, 1] < 40) & (hsv[:, :, 2] > 220)
                white_hits += wmask.astype(np.uint8)

            card_mask = ((white_hits >= min_hits).astype(np.uint8)) * 255
            contours, _ = cv2.findContours(card_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            best_card = None
            best_area = 0
            for cnt in contours:
                x, y_rel, w, h = cv2.boundingRect(cnt)
                y0 = win_y0 + y_rel
                cx = (x + w * 0.5) / float(src_w)
                if not (0.28 <= cx <= 0.72):
                    continue
                if w < int(src_w * 0.30) or w > int(src_w * 0.94):
                    continue
                if h < 20 or h > int(src_h * 0.24):
                    continue

                is_overhang = (y0 <= seam_y + 10) and ((y0 + h) >= seam_y + 6) and ((y0 + h - seam_y) <= int(src_h * 0.22))
                is_below_banner = (y0 >= (banner_bot - 6 if banner_bot is not None else seam_y - 2)) and ((y0 + h) <= win_y1)
                if not is_overhang and not is_below_banner:
                    continue

                area = w * h
                filled_roi = np.zeros((h, w), dtype=np.uint8)
                shifted = cnt.copy()
                shifted[:, :, 0] -= x
                shifted[:, :, 1] -= y_rel
                cv2.drawContours(filled_roi, [shifted], -1, 255, -1)
                solidity = float(np.count_nonzero(filled_roi)) / float(max(1, area))
                if solidity < 0.76:
                    continue
                if area > best_area:
                    best_area = area
                    erode_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
                    if is_overhang:
                        rel_cut_y = max(0, seam_y - y0)
                        over_mask = filled_roi[rel_cut_y:, :].copy()
                        if over_mask.shape[0] >= 6 and over_mask.shape[1] >= 20:
                            over_mask = cv2.erode(over_mask, erode_k, iterations=1)
                            over_mask[0, :] = filled_roi[rel_cut_y, :]
                            ys, xs = np.where(over_mask > 0)
                            if len(ys) > 0:
                                mx0, mx1 = int(xs.min()), int(xs.max()) + 1
                                my1 = int(ys.max()) + 1
                                tight = over_mask[:my1, mx0:mx1]
                                mask_file = temp_dir / f"cap_mask_{uuid.uuid4().hex[:8]}.png"
                                cv2.imwrite(str(mask_file), tight)
                                best_card = {
                                    "seam_y": seam_y,
                                    "cap_x": x + mx0,
                                    "cap_y": seam_y,
                                    "cap_w": int(tight.shape[1]),
                                    "cap_h": int(tight.shape[0]),
                                    "overlay_gap_px": 0,
                                    "mask_path": str(mask_file),
                                }
                    else:
                        full_mask = cv2.erode(filled_roi, erode_k, iterations=1)
                        ys, xs = np.where(full_mask > 0)
                        if len(ys) > 0:
                            mx0, mx1 = int(xs.min()), int(xs.max()) + 1
                            my0, my1 = int(ys.min()), int(ys.max()) + 1
                            tight = full_mask[my0:my1, mx0:mx1]
                            mask_file = temp_dir / f"cap_mask_{uuid.uuid4().hex[:8]}.png"
                            cv2.imwrite(str(mask_file), tight)
                            best_card = {
                                "seam_y": seam_y,
                                "cap_x": x + mx0,
                                "cap_y": y0 + my0,
                                "cap_w": int(tight.shape[1]),
                                "cap_h": int(tight.shape[0]),
                                "overlay_gap_px": max(14, int(y0 + my0 - (banner_bot or seam_y))),
                                "mask_path": str(mask_file),
                            }

            if best_card:
                logger.info("Detected portrait split seam y=%d + caption card: %s", seam_y, best_card)
                return best_card
            logger.info("Detected portrait split seam y=%d (no static caption card)", seam_y)
            return {"seam_y": seam_y}
        except Exception as exc:
            logger.debug("Portrait seam analysis skipped: %s", exc)
            return None

    def _detect_kick_logo_boxes(
        self,
        source_path: str,
        start: float,
        duration: float,
        src_w: int,
        src_h: int,
        bgr_frames: Optional[List[Any]] = None,
    ) -> List[Dict[str, int]]:
        """Detect static Kick neon-green corner badges or KICK streamer banners across frames."""
        frames = bgr_frames if bgr_frames is not None else self._sample_bgr_frames(source_path, start, duration, src_w, src_h)
        if len(frames) < 4:
            return []
        try:
            import cv2
            import numpy as np
        except Exception:
            return []
        bgr_frames = frames

        try:
            hit_counts = np.zeros((src_h, src_w), dtype=np.uint8)
            gray_stack = []
            for fr in bgr_frames:
                hsv = cv2.cvtColor(fr, cv2.COLOR_BGR2HSV)
                # Kick signature neon green (#53FC18): H ~36..70, high S & V
                mask = (
                    (hsv[:, :, 0] >= 36)
                    & (hsv[:, :, 0] <= 70)
                    & (hsv[:, :, 1] >= 165)
                    & (hsv[:, :, 2] >= 170)
                )
                hit_counts += mask.astype(np.uint8)
                gray_stack.append(cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY))

            min_hits = max(3, int(len(bgr_frames) * 0.75))
            persistent = ((hit_counts >= min_hits).astype(np.uint8)) * 255
            if int(np.count_nonzero(persistent)) < 180:
                return []

            kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
            merged = cv2.dilate(persistent, kernel, iterations=2)
            num_labels, _, stats, _ = cv2.connectedComponentsWithStats(merged)

            boxes: List[Dict[str, int]] = []
            for lbl in range(1, num_labels):
                x, y, w, h, _ = [int(v) for v in stats[lbl]]
                if w < 14 or h < 14 or (w * h) < 260:
                    continue
                if w > int(src_w * 0.45) or h > int(src_h * 0.22):
                    continue
                cx = (x + w * 0.5) / float(src_w)
                cy = (y + h * 0.5) / float(src_h)
                in_corner = (cy <= 0.28 or cy >= 0.72) and (cx <= 0.30 or cx >= 0.70)

                # Also check static black horizontal KICK banner strip (e.g. KICK | KICK.COM/...)
                # Note: top of green "KICK" letters often sits ~20-30px higher than the black pill bar,
                # so test row-wise dark coverage inside the lower half + slightly below the green letters.
                is_dark_banner = False
                if x <= int(src_w * 0.16) and h <= int(src_h * 0.16) and w <= int(src_w * 0.38):
                    band_y0 = max(0, y + int(h * 0.30))
                    band_y1 = min(src_h, y + h + max(6, int(h * 0.25)))
                    right_x0 = min(src_w - 1, x + w)
                    if right_x0 < int(src_w * 0.85) and band_y1 > band_y0:
                        banner_hits = 0
                        for g in gray_stack:
                            strip = g[band_y0:band_y1, right_x0:]
                            row_dark = (strip <= 34).mean(axis=1)
                            if (row_dark >= 0.65).mean() >= 0.35:
                                banner_hits += 1
                        if banner_hits >= min_hits:
                            is_dark_banner = True

                if not in_corner and not is_dark_banner:
                    continue

                pad = max(8, min(16, int(max(w, h) * 0.18)))
                bx = max(1, x - pad)
                by = max(1, y - pad)
                bw = (src_w - 2 - bx) if is_dark_banner else min(w + 2 * pad, src_w - 2 - bx)
                bh = min(h + 2 * pad, src_h - 2 - by)
                if bw >= 8 and bh >= 8:
                    boxes.append({
                        "x": bx,
                        "y": by,
                        "w": bw,
                        "h": bh,
                        "is_banner": 1 if is_dark_banner else 0,
                        "raw_y": y,
                        "raw_h": h,
                    })
                    logger.info("Detected static Kick logo/banner to remove: %s", boxes[-1])

            return boxes[:2]
        except Exception as exc:
            logger.debug("Kick logo detection skipped: %s", exc)
            return []

    def _trim_black_ui_bars(
        self,
        source_path: str,
        rect: Dict[str, int],
        start: float,
        duration: float,
        gray_frames: Optional[List[Any]] = None,
    ) -> Dict[str, int]:
        """Exclude uniform black stream-UI bars from a crop rectangle."""
        x, y, w, h = int(rect["x"]), int(rect["y"]), int(rect["w"]), int(rect["h"])
        if w <= 1 or h <= 1 or duration <= 0:
            return rect

        threshold = 10

        def largest_run(flags):
            best_start, best_end = 0, -1
            run_start = None
            for index, flag in enumerate(flags + [False]):
                if flag and run_start is None:
                    run_start = index
                elif not flag and run_start is not None:
                    if index - 1 - run_start > best_end - best_start:
                        best_start, best_end = run_start, index - 1
                    run_start = None
            return best_start, best_end

        sampled = gray_frames if gray_frames is not None else self._sample_gray_frames(source_path, start, duration)
        if sampled:
            try:
                import numpy as np
                row_content = np.zeros(h, dtype=bool)
                col_content = np.zeros(w, dtype=bool)
                used = 0
                for gframe in sampled:
                    fh, fw = gframe.shape[:2]
                    if y + h > fh or x + w > fw:
                        continue
                    crop = gframe[y:y + h, x:x + w]
                    dark = crop <= threshold
                    row_content |= (dark.mean(axis=1) < 0.92)
                    col_content |= (dark.mean(axis=0) < 0.92)
                    used += 1
                if used > 0:
                    top, bottom = largest_run(row_content.tolist())
                    left, right = largest_run(col_content.tolist())
                    new_w, new_h = right - left + 1, bottom - top + 1
                    if new_w < w * 0.5 or new_h < h * 0.5:
                        return rect
                    new_w = max(2, new_w - (new_w % 2))
                    new_h = max(2, new_h - (new_h % 2))
                    if (left, top, new_w, new_h) == (0, 0, w, h):
                        return rect
                    trimmed = {"x": x + left, "y": y + top, "w": new_w, "h": new_h}
                    logger.info("Trimmed black UI bars from %s to %s", rect, trimmed)
                    return trimmed
            except Exception as exc:
                logger.debug("NumPy UI bar trim failed (%s); using ffmpeg fallback", exc)

        frames = []
        for fraction in (0.15, 0.5, 0.85):
            timestamp = max(0.0, float(start) + float(duration) * fraction)
            result = subprocess.run(
                [
                    self.ffmpeg_path, "-hide_banner", "-loglevel", "error",
                    "-ss", f"{timestamp:.3f}",
                    "-i", source_path, "-frames:v", "1",
                    "-vf", f"crop={w}:{h}:{x}:{y},format=gray",
                    "-f", "rawvideo", "-",
                ],
                capture_output=True,
            )
            if result.returncode == 0 and len(result.stdout) == w * h:
                frames.append(result.stdout)

        if not frames:
            return rect

        # A row/column is content unless ALL sampled frames are >=92% pure near-black,
        # so dark night/indoor gameplay scenes are never mistaken for black UI bars.
        row_content = [False] * h
        col_content = [False] * w
        for data in frames:
            for row in range(h):
                if not row_content[row]:
                    line = data[row * w:(row + 1) * w]
                    dark = sum(1 for value in line if value <= threshold)
                    if dark < w * 0.92:
                        row_content[row] = True
            for col in range(w):
                if not col_content[col]:
                    dark = sum(1 for row in range(h) if data[row * w + col] <= threshold)
                    if dark < h * 0.92:
                        col_content[col] = True

        top, bottom = largest_run(row_content)
        left, right = largest_run(col_content)
        new_w, new_h = right - left + 1, bottom - top + 1
        if new_w < w * 0.5 or new_h < h * 0.5:
            return rect

        # Ensure even dimensions for yuv420p
        new_w = max(2, new_w - (new_w % 2))
        new_h = max(2, new_h - (new_h % 2))
        if (left, top, new_w, new_h) == (0, 0, w, h):
            return rect

        trimmed = {"x": x + left, "y": y + top, "w": new_w, "h": new_h}
        logger.info("Trimmed black UI bars from %s to %s", rect, trimmed)
        return trimmed

    def _auto_gameplay_rect(
        self,
        source_w: int,
        source_h: int,
        facecam_crop: Optional[Dict[str, int]],
    ) -> Dict[str, int]:
        """Compute an automatic gameplay crop, excluding dedicated sidecam columns when safe."""
        gx, gy, gw, gh = 0, 0, source_w, source_h
        if facecam_crop and facecam_crop.get("w", 0) > 0 and facecam_crop.get("h", 0) > 0:
            fx = int(facecam_crop["x"])
            fw = int(facecam_crop["w"])
            # If facecam hugs the left or right edge and excluding it still leaves >= 55% width
            if fx <= source_w * 0.08 and (source_w - (fx + fw)) >= source_w * 0.55:
                gx = fx + fw
                gw = source_w - gx
            elif (fx + fw) >= source_w * 0.92 and fx >= source_w * 0.55:
                gx = 0
                gw = fx
        gw = max(2, gw - (gw % 2))
        gh = max(2, gh - (gh % 2))
        return {"x": gx, "y": gy, "w": gw, "h": gh}

    @staticmethod
    def _normalize_facecam_crop(
        facecam_crop: Optional[Dict[str, int]],
        source_w: int,
        source_h: int,
    ) -> Optional[Dict[str, int]]:
        if not facecam_crop:
            return None
        x = max(0, int(facecam_crop.get("x", 0)))
        y = max(0, int(facecam_crop.get("y", 0)))
        w = int(facecam_crop.get("w", 0))
        h = int(facecam_crop.get("h", 0))
        if w <= 0 or h <= 0 or source_w <= 0 or source_h <= 0:
            return None
        w = min(w, source_w - x)
        h = min(h, source_h - y)
        w = w - (w % 2)
        h = h - (h % 2)
        if w < 16 or h < 16:
            return None
        return {"x": x, "y": y, "w": w, "h": h}

    @staticmethod
    def _set_process_paused(pid: int, pause: bool) -> bool:
        """Suspend or resume an active FFmpeg child process on Windows without losing render progress."""
        if os.name != "nt" or not pid:
            return False
        try:
            import ctypes
            PROCESS_SUSPEND_RESUME = 0x0800
            kernel32 = ctypes.windll.kernel32
            ntdll = ctypes.windll.ntdll
            handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(pid))
            if not handle:
                return False
            try:
                status = (
                    ntdll.NtSuspendProcess(handle)
                    if pause else
                    ntdll.NtResumeProcess(handle)
                )
                return status == 0
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    def cut_video(
        self,
        input_path: str,
        output_path: str,
        start: float,
        end: float,
        config: ClipConfig,
        facecam_path: Optional[str] = None,
        hook_text: Optional[str] = None,
        caption_ass_path: Optional[str] = None,
        progress_callback=None,
        facecam_crop: Optional[Dict[str, int]] = None,
        gameplay_path: Optional[str] = None,
        gameplay_start: float = 0.0,
        src_info: Optional[Dict[str, Any]] = None,
        cancel_check=None,
        pause_check=None,
        allow_kick_overlay: bool = True,
    ) -> bool:
        """Cut video segment and apply vertical 1080x1920 layout, facecam, subtitles, and hook banner."""
        while pause_check and pause_check():
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            time.sleep(0.25)
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")
        duration = max(0.1, float(end) - float(start))
        target_w, target_h = config.target_resolution

        src_info = src_info or self.probe_video(input_path)
        src_w, src_h = src_info["width"], src_info["height"]
        if src_w <= 0 or src_h <= 0:
            raise RuntimeError(f"Invalid video dimensions for {input_path}: {src_w}x{src_h}")

        if facecam_crop is None and getattr(config, "facecam_crop_w", 0) > 0 and getattr(config, "facecam_crop_h", 0) > 0:
            facecam_crop = {
                "x": config.facecam_crop_x,
                "y": config.facecam_crop_y,
                "w": config.facecam_crop_w,
                "h": config.facecam_crop_h,
            }
        norm_fc = self._normalize_facecam_crop(facecam_crop, src_w, src_h)
        has_separate_fc = bool(facecam_path and os.path.exists(facecam_path))
        has_external_gp = bool(gameplay_path and os.path.exists(gameplay_path))

        layout = getattr(config, "layout_mode", None)
        layout_val = layout.value if hasattr(layout, "value") else str(layout)

        filters = []
        # Decode a lead-in buffer before `start` so sparse-keyframe streams reach an I-frame
        # before trimming BOTH video and audio identically at `lead` (prevents 0.5-1.6s audio delay).
        seek_lead = min(max(0.0, float(start)), 10.0)
        seek_in = max(0.0, float(start) - seek_lead)
        read_dur = duration + seek_lead + 1.5
        v_trim = f"trim=start={seek_lead:.3f}:duration={duration:.3f},setpts=PTS-STARTPTS"
        has_audio = bool(src_info["has_audio"]) if "has_audio" in src_info else self._has_audio_stream(input_path)
        input_args = ['-ss', f"{seek_in:.3f}", '-t', f"{read_dur:.3f}", '-i', input_path]
        temp_files = []

        main_gray = self._sample_gray_frames(input_path, start, duration)

        if layout_val == 'split_50':
            face_h = target_h // 2
            game_h = target_h - face_h
            cap_overlay_info: Optional[Dict[str, Any]] = None

            if has_external_gp:
                # Kick / custom gameplay mode: top 50% = streamer from input_path, bottom 50% = external gameplay clip
                gp_info = self.probe_video(gameplay_path)
                gp_w, gp_h = gp_info["width"], gp_info["height"]
                gp_dur = float(gp_info.get("duration", 0) or 0)
                if gp_w <= 0 or gp_h <= 0:
                    raise RuntimeError(f"Invalid gameplay clip dimensions for {gameplay_path}: {gp_w}x{gp_h}")

                out_fps = max(24, min(60, int(round(src_info.get("fps") or 30))))
                if gp_dur >= duration + 0.25:
                    gp_seek = max(0.0, min(float(gameplay_start), gp_dur - duration))
                    gp_lead = min(gp_seek, 10.0)
                    gp_seek_in = max(0.0, gp_seek - gp_lead)
                    gp_read_dur = duration + gp_lead + 1.5
                    input_args.extend(['-ss', f"{gp_seek_in:.3f}", '-t', f"{gp_read_dur:.3f}", '-i', gameplay_path])
                    gp_trim = f"trim=start={gp_lead:.3f}:duration={duration:.3f},setpts=PTS-STARTPTS"
                else:
                    gp_seek = 0.0
                    input_args.extend(['-stream_loop', '-1', '-t', f"{duration:.3f}", '-i', gameplay_path])
                    gp_trim = "setpts=PTS-STARTPTS"

                attach_gp_only = bool(getattr(config, "attach_gameplay_only", False))
                top_raw = norm_fc if norm_fc else {"x": 0, "y": 0, "w": src_w, "h": src_h}
                fc_rect = (
                    top_raw
                    if attach_gp_only
                    else self._trim_black_ui_bars(input_path, top_raw, start, duration, gray_frames=main_gray)
                )
                kick_delogo_filters = ""
                top_crop_offset_y = "(ih-oh)/2"
                if attach_gp_only:
                    sampled_bgr = self._sample_bgr_frames(input_path, start, duration, src_w, src_h)
                    logo_boxes = self._detect_kick_logo_boxes(
                        input_path, start, duration, src_w, src_h, bgr_frames=sampled_bgr
                    )
                    if src_h > src_w:
                        seam_info = self._detect_portrait_seam_and_caption_mask(
                            sampled_bgr, src_w, src_h, DEFAULT_TEMP_DIR, logo_boxes=logo_boxes
                        )
                        if seam_info and seam_info.get("seam_y"):
                            seam_y = int(seam_info["seam_y"])
                            fc_rect = {"x": 0, "y": 0, "w": src_w, "h": seam_y}
                            scaled_top_h = int(round(seam_y * (float(target_w) / float(max(1, src_w)))))
                            face_h = max(int(target_h * 0.38), min(int(target_h * 0.56), scaled_top_h))
                            face_h = max(2, face_h - (face_h % 2))
                            game_h = target_h - face_h
                            top_crop_offset_y = "0"
                            if seam_info.get("mask_path"):
                                temp_files.append(seam_info["mask_path"])
                                cap_overlay_info = seam_info
                        else:
                            mid_banners = [
                                b for b in logo_boxes
                                if b.get("is_banner") and int(src_h * 0.30) <= b.get("raw_y", 0) <= int(src_h * 0.78)
                            ]
                            if mid_banners:
                                cut_bottom = max(2, min(src_h, min(b["raw_y"] for b in mid_banners)))
                            else:
                                cut_bottom = max(2, min(src_h, int(round(src_h * 0.56))))
                            fc_rect = {"x": 0, "y": 0, "w": src_w, "h": cut_bottom}
                            scaled_top_h = int(round(cut_bottom * (float(target_w) / float(max(1, src_w)))))
                            face_h = max(int(target_h * 0.38), min(int(target_h * 0.58), scaled_top_h))
                            face_h = max(2, face_h - (face_h % 2))
                            game_h = target_h - face_h
                            top_crop_offset_y = "0"

                    valid_boxes = [
                        b for b in logo_boxes
                        if not (b.get("is_banner") and src_h > src_w)
                        and (b["y"] + b["h"]) <= (fc_rect["y"] + fc_rect["h"])
                        and b["x"] < (fc_rect["x"] + fc_rect["w"])
                    ]
                    if valid_boxes:
                        kick_delogo_filters = "".join(
                            f",delogo=x={b['x']}:y={b['y']}:w={b['w']}:h={b['h']}"
                            for b in valid_boxes
                        )
                gp_rect = self._trim_black_ui_bars(
                    gameplay_path, {"x": 0, "y": 0, "w": gp_w, "h": gp_h},
                    gp_seek, min(duration, max(0.5, gp_dur - gp_seek)) if gp_dur > 0 else 1.0,
                )

                if cap_overlay_info:
                    filters.append(f"[0:v]{v_trim},split=2[src_top][src_cap]")
                    filters.append(
                        f"[src_top]{kick_delogo_filters.lstrip(',') + ',' if kick_delogo_filters else ''}"
                        f"crop={fc_rect['w']}:{fc_rect['h']}:{fc_rect['x']}:{fc_rect['y']},"
                        f"scale={target_w}:{face_h}:force_original_aspect_ratio=increase,"
                        f"crop={target_w}:{face_h}:(iw-ow)/2:{top_crop_offset_y},fps={out_fps},setsar=1[cam]"
                    )
                else:
                    filters.append(
                        f"[0:v]{v_trim}{kick_delogo_filters},"
                        f"crop={fc_rect['w']}:{fc_rect['h']}:{fc_rect['x']}:{fc_rect['y']},"
                        f"scale={target_w}:{face_h}:force_original_aspect_ratio=increase,"
                        f"crop={target_w}:{face_h}:(iw-ow)/2:{top_crop_offset_y},fps={out_fps},setsar=1[cam]"
                    )
                filters.append(
                    f"[1:v]{gp_trim},"
                    f"crop={gp_rect['w']}:{gp_rect['h']}:{gp_rect['x']}:{gp_rect['y']},"
                    f"scale={target_w}:{game_h}:force_original_aspect_ratio=increase,"
                    f"crop={target_w}:{game_h},fps={out_fps},setsar=1[game]"
                )
            else:
                if not has_separate_fc and not norm_fc:
                    raise ValueError(
                        "SPLIT_50 layout requires either an auto-detected/configured facecam crop or facecam_path."
                    )
                gp_rect = self._auto_gameplay_rect(src_w, src_h, norm_fc)
                gp_rect = self._trim_black_ui_bars(input_path, gp_rect, start, duration, gray_frames=main_gray)

                if has_separate_fc:
                    input_args.extend(['-ss', f"{seek_in:.3f}", '-t', f"{read_dur:.3f}", '-i', facecam_path])
                    filters.append(
                        f"[1:v]{v_trim},"
                        f"scale={target_w}:{face_h}:force_original_aspect_ratio=increase,"
                        f"crop={target_w}:{face_h},setsar=1[cam]"
                    )
                    filters.append(
                        f"[0:v]{v_trim},"
                        f"crop={gp_rect['w']}:{gp_rect['h']}:{gp_rect['x']}:{gp_rect['y']},"
                        f"scale={target_w}:{game_h}:force_original_aspect_ratio=increase,"
                        f"crop={target_w}:{game_h},setsar=1[game]"
                    )
                else:
                    fc_rect = self._trim_black_ui_bars(input_path, norm_fc, start, duration, gray_frames=main_gray)
                    filters.append(f"[0:v]{v_trim},split=2[src_cam][src_game]")
                    filters.append(
                        f"[src_cam]crop={fc_rect['w']}:{fc_rect['h']}:{fc_rect['x']}:{fc_rect['y']},"
                        f"scale={target_w}:{face_h}:force_original_aspect_ratio=increase,"
                        f"crop={target_w}:{face_h},setsar=1[cam]"
                    )
                    filters.append(
                        f"[src_game]crop={gp_rect['w']}:{gp_rect['h']}:{gp_rect['x']}:{gp_rect['y']},"
                        f"scale={target_w}:{game_h}:force_original_aspect_ratio=increase,"
                        f"crop={target_w}:{game_h},setsar=1[game]"
                    )
            if cap_overlay_info:
                scale_r = float(target_w) / float(max(1, src_w))
                out_cw = max(2, int(round(cap_overlay_info["cap_w"] * scale_r)))
                out_ch = max(2, int(round(cap_overlay_info["cap_h"] * scale_r)))
                out_cx = max(0, min(target_w - out_cw, int(round(cap_overlay_info["cap_x"] * scale_r))))
                gap_px = int(round(float(cap_overlay_info.get("overlay_gap_px", 0)) * scale_r))
                out_cy = min(target_h - out_ch - 16, face_h + max(0, gap_px))
                mask_idx = sum(1 for arg in input_args if arg == '-i')
                input_args.extend(['-loop', '1', '-t', f"{duration:.3f}", '-i', cap_overlay_info["mask_path"]])
                filters.append("[cam][game]vstack=inputs=2[v_split]")
                filters.append(
                    f"[src_cap]crop={cap_overlay_info['cap_w']}:{cap_overlay_info['cap_h']}:{cap_overlay_info['cap_x']}:{cap_overlay_info['cap_y']},"
                    f"scale={out_cw}:{out_ch},fps={out_fps},format=rgb24[cap_rgb]"
                )
                filters.append(
                    f"[{mask_idx}:v]scale={out_cw}:{out_ch},fps={out_fps},format=gray[cap_a]"
                )
                filters.append("[cap_rgb][cap_a]alphamerge[cap_rgba]")
                filters.append(
                    f"[v_split][cap_rgba]overlay={out_cx}:{out_cy}:eof_action=pass,format=yuv420p[v_main]"
                )
            else:
                filters.append("[cam][game]vstack=inputs=2,format=yuv420p[v_main]")
            vlabel = '[v_main]'
            bg_fg_top_y: Optional[float] = None
        else:
            bg_fg_top_y = None
            gp_rect = self._trim_black_ui_bars(
                input_path, {"x": 0, "y": 0, "w": src_w, "h": src_h}, start, duration, gray_frames=main_gray
            )
            need_inline_fc = (not has_separate_fc) and (norm_fc is not None) and bool(getattr(config, "enable_facecam", False))
            if need_inline_fc:
                filters.append(f"[0:v]{v_trim},split=2[src_main][src_fc]")
                main_in = "[src_main]"
            else:
                filters.append(f"[0:v]{v_trim}[src_main]")
                main_in = "[src_main]"

            if layout_val == 'background_fill':
                fg_scale = min(target_w / max(1, gp_rect['w']), target_h / max(1, gp_rect['h']))
                fg_h = max(2, int(round(gp_rect['h'] * fg_scale)))
                bg_fg_top_y = (target_h - fg_h) / 2.0
                filters.append(
                    f"{main_in}crop={gp_rect['w']}:{gp_rect['h']}:{gp_rect['x']}:{gp_rect['y']},split=2[bg][fg];"
                    f"[bg]scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
                    f"crop={target_w}:{target_h},boxblur=20:5,setsar=1[bgblur];"
                    f"[fg]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,setsar=1[fgfit];"
                    f"[bgblur][fgfit]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v_main]"
                )
            else:
                filters.append(
                    f"{main_in}crop={gp_rect['w']}:{gp_rect['h']}:{gp_rect['x']}:{gp_rect['y']},"
                    f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
                    f"crop={target_w}:{target_h},setsar=1,format=yuv420p[v_main]"
                )
            vlabel = '[v_main]'

            # Floating corner facecam overlay for non-split_50 modes
            if has_separate_fc:
                fc_info = self.probe_video(facecam_path)
                fc_aspect = fc_info['width'] / fc_info['height'] if fc_info['height'] > 0 else 16 / 9
                facecam_w = int(target_w * config.facecam_size_percent / 100)
                facecam_h = max(2, int(facecam_w / fc_aspect))
                border = 3
                facecam_w_b = facecam_w + 2 * border
                facecam_h_b = facecam_h + 2 * border
                pos = self._get_facecam_position(config.facecam_position, target_w, target_h, facecam_w_b, facecam_h_b)
                filters.append(
                    f"[1:v]{v_trim},scale={facecam_w}:{facecam_h}:force_original_aspect_ratio=decrease,"
                    f"pad={facecam_w_b}:{facecam_h_b}:{border}:{border}:black,setsar=1[v_facecam]"
                )
                filters.append(f"{vlabel}[v_facecam]overlay={pos['x']}:{pos['y']}[v_fc]")
                vlabel = '[v_fc]'
                input_args.extend(['-ss', f"{seek_in:.3f}", '-t', f"{read_dur:.3f}", '-i', facecam_path])
            elif need_inline_fc and norm_fc:
                fc_aspect = norm_fc["w"] / max(1, norm_fc["h"])
                facecam_w = int(target_w * config.facecam_size_percent / 100)
                facecam_h = max(2, int(facecam_w / fc_aspect))
                border = 3
                facecam_w_b = facecam_w + 2 * border
                facecam_h_b = facecam_h + 2 * border
                pos = self._get_facecam_position(config.facecam_position, target_w, target_h, facecam_w_b, facecam_h_b)
                filters.append(
                    f"[src_fc]crop={norm_fc['w']}:{norm_fc['h']}:{norm_fc['x']}:{norm_fc['y']},"
                    f"scale={facecam_w}:{facecam_h}:force_original_aspect_ratio=decrease,"
                    f"pad={facecam_w_b}:{facecam_h_b}:{border}:{border}:black,setsar=1[v_facecam]"
                )
                filters.append(f"{vlabel}[v_facecam]overlay={pos['x']}:{pos['y']}[v_fc]")
                vlabel = '[v_fc]'

        # Speech subtitles via ASS (when enabled)
        if caption_ass_path and os.path.exists(caption_ass_path):
            ass_path = caption_ass_path.replace('\\', '/').replace(':', '\\:').replace("'", "\\'")
            filters.append(f"{vlabel}subtitles='{ass_path}'[v_cap]")
            vlabel = '[v_cap]'

        # Contextual hook banner: render RGBA PNG via Edge for original full-color emojis + rounded corners,
        # falling back cleanly to ASS subtitles if Edge is unavailable.
        kick_slug = normalize_kick_streamer_overlay(getattr(config, 'kick_streamer_overlay', None))
        has_kick_overlay = bool(
            allow_kick_overlay and kick_slug and (KICK_LAYERS_DIR / f"{kick_slug}.png").exists()
        )
        hook_bottom_y: Optional[int] = None
        if hook_text and hook_text.strip():
            fs = int(getattr(config, 'caption_font_size', 44))
            vy = float(getattr(config, 'caption_vertical_position', 0.5))
            vx = float(getattr(config, 'caption_horizontal_position', 0.5))
            width_pct = float(getattr(config, 'caption_width_percent', 80.0))
            opacity = float(getattr(config, 'caption_bg_opacity', 0.9))
            padding = int(getattr(config, 'caption_corner_radius', 18))
            dur = float(getattr(config, 'caption_duration', 60.0))
            theme = str(getattr(config, 'hook_theme', 'light') or 'light').lower()
            end_t = duration if dur <= 0 else min(duration, dur)
            temp_dir = DEFAULT_TEMP_DIR

            # In background_fill (50/50 Split OFF), keep hook caption (and optional Kick bar) cleanly
            # in the top blurred zone ABOVE the centered middle video instead of overlapping it.
            eff_vy = vy
            max_hook_bottom: Optional[int] = None
            if layout_val == 'background_fill' and bg_fg_top_y is not None and bg_fg_top_y >= 220:
                kick_reserve = 135 if has_kick_overlay else 28
                max_hook_bottom = max(120, int(bg_fg_top_y - kick_reserve))
                anchor_center_px = max(125.0, float(max_hook_bottom) - 90.0)
                eff_vy = min(vy, anchor_center_px / float(target_h))

            hook_png = self._render_hook_png(
                hook_text=hook_text,
                target_w=target_w,
                target_h=target_h,
                fs=fs,
                vx=vx,
                vy=eff_vy,
                width_pct=width_pct,
                opacity=opacity,
                radius=padding,
                temp_dir=temp_dir,
                theme=theme,
            )
            if hook_png:
                hook_shift_y = 0
                try:
                    import cv2
                    import numpy as np
                    hook_rgba = cv2.imread(hook_png, cv2.IMREAD_UNCHANGED)
                    if hook_rgba is not None and hook_rgba.ndim == 3 and hook_rgba.shape[2] == 4:
                        solid_ys = np.where(hook_rgba[:, :, 3] > 40)[0]
                        if len(solid_ys):
                            hook_top_y = int(solid_ys.min())
                            hook_bottom_y = int(solid_ys.max())
                            if max_hook_bottom is not None and hook_bottom_y > max_hook_bottom:
                                hook_shift_y = max(-(hook_top_y - 36), max_hook_bottom - hook_bottom_y)
                                hook_bottom_y += hook_shift_y
                except Exception:
                    pass
                temp_files.append(hook_png)
                hook_idx = sum(1 for arg in input_args if arg == '-i')
                input_args.extend(['-i', hook_png])
                filters.append(
                    f"[{hook_idx}:v]format=rgba[hook_rgba];"
                    f"{vlabel}[hook_rgba]overlay=0:{hook_shift_y}:enable='between(t,0,{end_t:.3f})'[v_hook]"
                )
                vlabel = '[v_hook]'
            else:
                max_chars = max(14, int((target_w * (width_pct / 100.0)) / max(10.0, fs * 0.56)))
                wrapped_lines = textwrap.wrap(
                    hook_text.replace("\n", " ").strip(), width=max_chars, break_long_words=True
                )
                esc_lines = [
                    line.replace('\\', '\\\\').replace('{', '\\{').replace('}', '\\}')
                    for line in wrapped_lines
                ]
                hook_ass_text = r'\N'.join(esc_lines)

                ass_alpha = round((1.0 - max(0.0, min(1.0, opacity))) * 255)
                px = max(120, min(target_w - 120, int(target_w * vx)))
                py = max(80, min(target_h - 80, int(target_h * eff_vy)))
                est_half_h = int((len(wrapped_lines) * fs * 1.28) / 2 + padding)
                if max_hook_bottom is not None and (py + est_half_h) > max_hook_bottom:
                    py = max(80, max_hook_bottom - est_half_h)
                hook_bottom_y = min(target_h - 160, py + est_half_h)
                eh = int(end_t // 3600)
                em = int((end_t % 3600) // 60)
                es = end_t % 60
                end_str = f"{eh}:{em:02d}:{es:05.2f}"

                ass_fg = "&H00FFFFFF" if theme == "dark" else "&H00000000"
                ass_bg = f"&H{ass_alpha:02X}1D100B" if theme == "dark" else f"&H{ass_alpha:02X}FFFFFF"

                ass_content = (
                    "[Script Info]\n"
                    "Title: VAI Hook\n"
                    "ScriptType: v4.00+\n"
                    f"PlayResX: {target_w}\n"
                    f"PlayResY: {target_h}\n\n"
                    "[V4+ Styles]\n"
                    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
                    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
                    "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                    f"Style: Hook,Arial,{fs},{ass_fg},&H000000FF,{ass_bg},{ass_bg},"
                    f"-1,0,0,0,100,100,0,0,3,{padding},0,5,40,40,40,1\n\n"
                    "[Events]\n"
                    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                    f"Dialogue: 0,0:00:00.00,{end_str},Hook,,0,0,0,,{{\\pos({px},{py})}}{hook_ass_text}\n"
                )

                temp_dir.mkdir(parents=True, exist_ok=True)
                fd, tf_path = tempfile.mkstemp(prefix="hook_", suffix=".ass", dir=str(temp_dir))
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    f.write(ass_content)
                temp_files.append(tf_path)
                ass_hook_path = tf_path.replace('\\', '/').replace(':', '\\:').replace("'", "\\'")

                filters.append(f"{vlabel}subtitles='{ass_hook_path}'[v_hook]")
                vlabel = '[v_hook]'

        if has_kick_overlay:
            layer_file = KICK_LAYERS_DIR / f"{kick_slug}.png"
            if layer_file.exists():
                import cv2
                layer_img = cv2.imread(str(layer_file), cv2.IMREAD_UNCHANGED)
                if layer_img is not None:
                    orig_h, orig_w = layer_img.shape[:2]
                    crop_lr = 14 if orig_w > 120 else 0
                    eff_w = max(1, orig_w - (crop_lr * 2))
                    scaled_w = target_w
                    scaled_h = max(24, int(round(orig_h * (scaled_w / eff_w))))
                    if hook_bottom_y is not None:
                        gap = max(22, int(target_h * 0.012))
                        base_y = hook_bottom_y + gap
                    elif layout_val == 'background_fill' and bg_fg_top_y is not None and bg_fg_top_y >= 220:
                        base_y = int(bg_fg_top_y - scaled_h - 24)
                    else:
                        vy = float(getattr(config, 'caption_vertical_position', 0.5))
                        base_y = int(target_h * vy) + 14
                    kick_x = 0
                    kick_y = max(20, min(target_h - scaled_h - 20, base_y))
                    kick_idx = sum(1 for arg in input_args if arg == '-i')
                    input_args.extend(['-i', str(layer_file)])
                    crop_expr = f",crop={eff_w}:{orig_h}:{crop_lr}:0" if crop_lr else ""
                    scale_expr = (
                        f",scale={scaled_w}:{scaled_h}:flags=lanczos"
                        if (scaled_w != eff_w or scaled_h != orig_h) else ""
                    )
                    filters.append(
                        f"[{kick_idx}:v]format=rgba{crop_expr}{scale_expr}[kick_rgba];"
                        f"{vlabel}[kick_rgba]overlay={kick_x}:{kick_y}:eof_action=repeat[v_kick]"
                    )
                    vlabel = '[v_kick]'

        if getattr(config, 'enable_live_indicator', False):
            filters.append(
                f"{vlabel}drawtext=text='LIVE':fontfile='C\\:/Windows/Fonts/arialbd.ttf':"
                f"fontsize=28:fontcolor=red:borderw=2:bordercolor=black:"
                f"x=20:y=20[v_live]"
            )
            vlabel = '[v_live]'

        if getattr(config, "color_pop", False):
            filters.append(f"{vlabel}eq=contrast=1.04:saturation=1.08[v_out]")
        else:
            filters.append(f"{vlabel}null[v_out]")

        if has_audio:
            audio_chain = f"[0:a]atrim=start={seek_lead:.3f}:duration={duration:.3f},asetpts=PTS-STARTPTS"
            if getattr(config, "normalize_audio", True):
                audio_chain += ",loudnorm=I=-14:TP=-1.5:LRA=11"
            filters.append(f"{audio_chain}[a_out]")
        filter_complex = ';'.join(filters)

        output_dir = os.path.dirname(output_path) or "."
        os.makedirs(output_dir, exist_ok=True)
        fd, nvenc_path = tempfile.mkstemp(prefix=f"{Path(output_path).stem}_nvenc_", suffix=".mp4", dir=output_dir)
        os.close(fd)
        fd, cpu_path = tempfile.mkstemp(prefix=f"{Path(output_path).stem}_cpu_", suffix=".mp4", dir=output_dir)
        os.close(fd)

        quality_high = getattr(config, "render_quality", "fast") == "high"
        nvenc_cq = '19' if quality_high else '23'
        nvenc_bv = '8M' if quality_high else '5M'
        nvenc_max = '12M' if quality_high else '8M'
        nvenc_buf = '16M' if quality_high else '10M'
        cpu_crf = '19' if quality_high else '23'

        def run_ffmpeg_cmd(cmd_args: List[str]):
            if cancel_check is None and pause_check is None:
                return subprocess.run(cmd_args, capture_output=True, text=True)
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as err_file:
                proc = subprocess.Popen(
                    cmd_args,
                    stdout=subprocess.DEVNULL,
                    stderr=err_file,
                )
                is_suspended = False
                try:
                    while proc.poll() is None:
                        if cancel_check and cancel_check():
                            if is_suspended:
                                self._set_process_paused(proc.pid, False)
                                is_suspended = False
                            proc.terminate()
                            try:
                                proc.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait()
                            raise RuntimeError("Job cancelled by user")
                        want_pause = bool(pause_check and pause_check())
                        if want_pause and not is_suspended:
                            if self._set_process_paused(proc.pid, True):
                                is_suspended = True
                        elif not want_pause and is_suspended:
                            self._set_process_paused(proc.pid, False)
                            is_suspended = False
                        if is_suspended:
                            time.sleep(0.25)
                            continue
                        try:
                            proc.wait(timeout=0.25)
                        except subprocess.TimeoutExpired:
                            continue
                except BaseException:
                    if is_suspended:
                        self._set_process_paused(proc.pid, False)
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    raise
                err_file.seek(0)
                err = err_file.read()[-4000:]
                return subprocess.CompletedProcess(cmd_args, proc.returncode, "", err)

        audio_map = ['-map', '[a_out]', '-c:a', 'aac', '-b:a', '128k'] if has_audio else ['-an']
        command_base = [
            self.ffmpeg_path, '-y', '-nostdin', '-filter_complex_threads', '2',
            *input_args,
            '-filter_complex', filter_complex, '-map', '[v_out]', *audio_map,
            '-pix_fmt', 'yuv420p',
            '-shortest', '-movflags', '+faststart',
        ]
        try:
            nvenc_command = [
                *command_base, '-c:v', 'h264_nvenc', '-preset', 'p4', '-rc', 'vbr',
                '-cq', nvenc_cq, '-b:v', nvenc_bv, '-maxrate', nvenc_max, '-bufsize', nvenc_buf,
                nvenc_path,
            ]
            nvenc_result = run_ffmpeg_cmd(nvenc_command)
            if nvenc_result.returncode == 0 and os.path.isfile(nvenc_path) and os.path.getsize(nvenc_path) > 0:
                os.replace(nvenc_path, output_path)
                return True

            nvenc_error = (nvenc_result.stderr or "NVENC produced no usable output")[-2000:]
            logger.warning("NVENC clip render failed; retrying with CPU encoder: %s", nvenc_error)
            if progress_callback:
                progress_callback(0.9, "cutting", "GPU encoding failed; retrying with CPU encoding...")

            cpu_command = [
                *command_base, '-c:v', 'libx264', '-preset', 'medium', '-crf', cpu_crf,
                '-threads:v', '4', cpu_path,
            ]
            cpu_result = run_ffmpeg_cmd(cpu_command)
            if cpu_result.returncode != 0 or not os.path.isfile(cpu_path) or os.path.getsize(cpu_path) == 0:
                logger.error("CPU clip render fallback failed: %s", (cpu_result.stderr or "no output")[-2000:])
                return False

            os.replace(cpu_path, output_path)
            logger.info("CPU encoding fallback completed for %s", output_path)
            return True
        finally:
            for attempt_path in (nvenc_path, cpu_path, *temp_files):
                try:
                    if attempt_path and os.path.exists(attempt_path):
                        os.remove(attempt_path)
                except OSError:
                    logger.warning("Could not remove temporary file %s", attempt_path)

    def _get_facecam_position(
        self,
        position: FacecamPosition,
        target_w: int,
        target_h: int,
        facecam_w: int,
        facecam_h: int,
    ) -> Dict[str, int]:
        margin = 20
        positions = {
            FacecamPosition.TOP_RIGHT: {'x': target_w - facecam_w - margin, 'y': margin},
            FacecamPosition.TOP_LEFT: {'x': margin, 'y': margin},
            FacecamPosition.BOTTOM_RIGHT: {'x': target_w - facecam_w - margin, 'y': target_h - facecam_h - margin},
            FacecamPosition.BOTTOM_LEFT: {'x': margin, 'y': target_h - facecam_h - margin},
        }
        return positions.get(position, positions[FacecamPosition.TOP_RIGHT])

    def extract_audio(self, input_path: str, output_path: str, start: float = 0, end: float = None) -> bool:
        """Extract speech-focused 16kHz stereo WAV for transcription (keeps L/R center separation, leaves clip audio untouched)."""
        cmd = [
            self.ffmpeg_path, '-y',
            '-ss', str(start),
            '-i', input_path,
            '-vn',
            '-af', 'highpass=f=120,lowpass=f=4800',
            '-acodec', 'pcm_s16le',
            '-ar', '16000',
            '-ac', '2',
        ]
        if end is not None and end > start:
            cmd.extend(['-t', str(end - start)])
        cmd.append(output_path)

        result = subprocess.run(cmd, capture_output=True, text=True)
        return result.returncode == 0 and os.path.exists(output_path)

    def ocr_clip_samples(self, samples: List[Tuple[str, float]]) -> List[str]:
        """Run free built-in Windows WinRT OCR across 1 frame per clip sample (0 extra installs/VRAM)."""
        if os.name != "nt" or not samples:
            return [""] * len(samples)
        try:
            import cv2
        except Exception:
            return [""] * len(samples)

        temp_dir = DEFAULT_TEMP_DIR
        temp_dir.mkdir(parents=True, exist_ok=True)
        unique_keys: Dict[Tuple[str, int], str] = {}
        sample_to_key: List[Optional[Tuple[str, int]]] = []
        caps: Dict[str, Any] = {}
        try:
            for src_path, ts in samples:
                if not src_path or not os.path.isfile(src_path):
                    sample_to_key.append(None)
                    continue
                bucket = int(max(0.0, float(ts)) // 3)
                key = (src_path, bucket)
                sample_to_key.append(key)
                if key in unique_keys:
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
                fd, png_path = tempfile.mkstemp(prefix="ocr_", suffix=".png", dir=str(temp_dir))
                os.close(fd)
                if cv2.imwrite(png_path, frame):
                    unique_keys[key] = png_path
                else:
                    try:
                        os.remove(png_path)
                    except OSError:
                        pass
        finally:
            for cap in caps.values():
                try:
                    cap.release()
                except Exception:
                    pass

        if not unique_keys:
            return [""] * len(samples)

        ps_path = None
        results_by_png: Dict[str, str] = {}
        try:
            fd_ps, ps_path = tempfile.mkstemp(prefix="ocr_batch_", suffix=".ps1", dir=str(temp_dir))
            ps_code = (
                "param([string[]]$Paths)\n"
                "Add-Type -AssemblyName System.Runtime.WindowsRuntime\n"
                "$null = [System.IO.WindowsRuntimeStreamExtensions]\n"
                "$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]\n"
                "$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]\n"
                "$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { "
                "$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]\n"
                "function Await($op, $type) { $m = $asTaskGeneric.MakeGenericMethod($type); return $m.Invoke($null, @($op)).GetAwaiter().GetResult() }\n"
                "$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()\n"
                "if (-not $engine) { exit 0 }\n"
                "foreach ($fp in $Paths) {\n"
                "  try {\n"
                "    $fs = [System.IO.File]::OpenRead($fp)\n"
                "    $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($fs)\n"
                "    $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])\n"
                "    $bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])\n"
                "    $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])\n"
                "    $stream.Dispose(); $fs.Dispose()\n"
                "    $clean = ($res.Text -replace \"[\\r\\n]+\", \" \").Trim()\n"
                "    Write-Output ($fp + \"`t\" + $clean)\n"
                "  } catch {\n"
                "    Write-Output ($fp + \"`t\")\n"
                "  }\n"
                "}\n"
            )
            with os.fdopen(fd_ps, "w", encoding="utf-8") as f:
                f.write(ps_code)

            png_list = list(unique_keys.values())
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps_path, *png_list]
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    if "\t" in line:
                        fp_key, txt = line.split("\t", 1)
                        results_by_png[fp_key] = txt.strip()
        except Exception as exc:
            logger.debug("Windows OCR screen-name scan skipped (%s)", exc)
        finally:
            if ps_path and os.path.exists(ps_path):
                try:
                    os.remove(ps_path)
                except OSError:
                    pass
            for png_p in unique_keys.values():
                if os.path.exists(png_p):
                    try:
                        os.remove(png_p)
                    except OSError:
                        pass

        out_texts: List[str] = []
        for k in sample_to_key:
            png_p = unique_keys.get(k) if k is not None else None
            out_texts.append(results_by_png.get(png_p, "") if png_p else "")
        return out_texts
