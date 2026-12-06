"""Production facecam auto-detection module.

Wraps the YuNet face detector + multi-frame spatial clustering + stabilized
panel estimator into a clean production interface.
"""
import os
import logging

logger = logging.getLogger(__name__)

_CV2_AVAILABLE = False
_ORT_AVAILABLE = False
_NP_AVAILABLE = False
try:
    import cv2
    _CV2_AVAILABLE = True
except ImportError:
    pass
try:
    import onnxruntime as ort  # noqa: F401
    _ORT_AVAILABLE = True
except ImportError:
    pass
try:
    import numpy as np
    _NP_AVAILABLE = True
except ImportError:
    pass

YUNET_MODEL = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "models", "face_detection_yunet_2023mar.onnx")
)
if not os.path.exists(YUNET_MODEL):
    YUNET_MODEL = r"D:\V AI\backend\models\face_detection_yunet_2023mar.onnx"

CONFIDENCE_THRESHOLD = 0.5
MIN_IOU_WITH_PREVIOUS = 0.3


class _FaceDetector:
    """YuNet face detector via ONNX Runtime."""

    def __init__(self, conf_threshold=0.5, nms_threshold=0.3):
        if not _CV2_AVAILABLE or not _ORT_AVAILABLE or not _NP_AVAILABLE:
            raise RuntimeError("cv2, numpy, or onnxruntime not available")
        import onnxruntime as ort
        self.session = ort.InferenceSession(YUNET_MODEL, providers=["CPUExecutionProvider"])
        self.conf_threshold = conf_threshold
        self.nms_threshold = nms_threshold

    def detect(self, frame):
        """frame: HxWx3 uint8 RGB. Returns list of {x,y,w,h,score}."""
        import numpy as np
        if frame is None or len(frame.shape) != 3 or frame.shape[2] != 3:
            return []

        h, w = frame.shape[:2]
        if h <= 0 or w <= 0:
            return []

        resized = cv2.resize(frame, (640, 640), interpolation=cv2.INTER_LINEAR)
        bgr = resized[:, :, ::-1].astype(np.float32)
        blob = bgr.transpose(2, 0, 1)[np.newaxis, ...]

        outputs = self.session.run(None, {"input": blob})
        out_dict = {o.name: v for o, v in zip(self.session.get_outputs(), outputs)}

        strides = [8, 16, 32]
        all_dets = []
        for si, scale in enumerate(["8", "16", "32"]):
            stride = strides[si]
            cls = out_dict[f"cls_{scale}"][0]
            obj = out_dict[f"obj_{scale}"][0]
            bbox = out_dict[f"bbox_{scale}"][0]
            scores = (cls * obj).flatten()
            mask = scores > self.conf_threshold
            if not mask.any():
                continue
            fm_size = int(640 / stride)
            bboxes_raw = bbox[mask]
            scs = scores[mask]
            indices = np.where(mask)[0]
            for i in range(len(scs)):
                idx = indices[i]
                gx = idx % fm_size
                gy = idx // fm_size
                dx, dy, dw, dh = bboxes_raw[i]
                cx = (gx + dx) * stride
                cy = (gy + dy) * stride
                bw = np.exp(dw) * stride
                bh = np.exp(dh) * stride
                x1 = max(0, int((cx - bw / 2) * (w / 640.0)))
                y1 = max(0, int((cy - bh / 2) * (h / 640.0)))
                x2 = min(w, int((cx + bw / 2) * (w / 640.0)))
                y2 = min(h, int((cy + bh / 2) * (h / 640.0)))
                if x2 > x1 and y2 > y1:
                    all_dets.append({"bbox": (x1, y1, x2, y2), "score": float(scs[i])})

        all_dets.sort(key=lambda d: d["score"], reverse=True)
        kept = []
        for det in all_dets:
            if all(self._iou(det["bbox"], k["bbox"]) < self.nms_threshold for k in kept):
                kept.append(det)

        results = []
        for d in kept:
            x1, y1, x2, y2 = d["bbox"]
            results.append({"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1, "score": round(d["score"], 4)})
        return results

    @staticmethod
    def _iou(box1, box2):
        x1 = max(box1[0], box2[0])
        y1 = max(box1[1], box2[1])
        x2 = min(box1[2], box2[2])
        y2 = min(box1[3], box2[3])
        inter = max(0, x2 - x1) * max(0, y2 - y1)
        area1 = (box1[2] - box1[0]) * (box1[3] - box1[1])
        area2 = (box2[2] - box2[0]) * (box2[3] - box2[1])
        union = area1 + area2 - inter
        return inter / union if union > 0 else 0.0


class _StabilizedEstimator:
    """Temporal panel estimator with EMA smoothing and aspect ratio locking."""

    def __init__(self, aspect_ratios=None, pos_alpha=0.6, size_alpha=0.3, max_jump=150):
        self.aspect_ratios = aspect_ratios or [4 / 3, 16 / 9, 1.0, 3 / 4]
        self.pos_alpha = pos_alpha
        self.size_alpha = size_alpha
        self.max_jump = max_jump
        self.prev_panel = None
        self.locked_ar = None
        self.consecutive_bad = 0

    def reset(self):
        self.prev_panel = None
        self.locked_ar = None
        self.consecutive_bad = 0

    def estimate(self, frame, faces):
        import numpy as np
        h, w = frame.shape[:2]
        if not faces:
            if self.prev_panel is not None:
                self.consecutive_bad += 1
                if self.consecutive_bad > 5:
                    return None, 0.2, "lost"
                return self.prev_panel.copy(), 0.3, "reuse_previous"
            return None, 0.0, "no_faces"

        self.consecutive_bad = 0

        if len(faces) > 1:
            faces = [self._pick_primary_face(faces, w, h)]

        xs = [f["x"] for f in faces]
        ys = [f["y"] for f in faces]
        x2s = [f["x"] + f["w"] for f in faces]
        y2s = [f["y"] + f["h"] for f in faces]
        ux1, uy1 = min(xs), min(ys)
        ux2, uy2 = max(x2s), max(y2s)
        fw, fh = ux2 - ux1, uy2 - uy1
        face_center = (ux1 + fw // 2, uy1 + fh // 2)

        if self.locked_ar is None:
            self.locked_ar = self._pick_best_ar(fw, fh, frame.shape)
        ar = self.locked_ar

        margin_x = int(fw * 0.65)
        margin_y = int(fh * 0.55)
        base_w = fw + 2 * margin_x
        base_h = fh + 2 * margin_y
        if base_w / max(base_h, 1) > ar:
            panel_h = int(base_w / ar)
            panel_w = base_w
        else:
            panel_w = int(base_h * ar)
            panel_h = base_h

        px = face_center[0] - panel_w // 2
        py = face_center[1] - panel_h // 2

        max_area = int(w * h * 0.30)
        if panel_w * panel_h > max_area:
            scale = (max_area / (panel_w * panel_h)) ** 0.5
            panel_w = max(2, int(panel_w * scale))
            panel_h = max(2, int(panel_h * scale))

        px = max(0, min(w - panel_w, px))
        py = max(0, min(h - panel_h, py))
        panel_w = min(panel_w, w - px)
        panel_h = min(panel_h, h - py)

        new_panel = {"x": px, "y": py, "w": panel_w, "h": panel_h}

        if self.prev_panel is not None:
            jump = float(np.sqrt(
                (new_panel["x"] - self.prev_panel["x"]) ** 2 +
                (new_panel["y"] - self.prev_panel["y"]) ** 2
            ))
            alpha = 0.1 if jump > self.max_jump else self.pos_alpha
            new_panel["x"] = int(alpha * new_panel["x"] + (1 - alpha) * self.prev_panel["x"])
            new_panel["y"] = int(alpha * new_panel["y"] + (1 - alpha) * self.prev_panel["y"])
            new_panel["w"] = int(self.size_alpha * new_panel["w"] + (1 - self.size_alpha) * self.prev_panel["w"])
            new_panel["h"] = int(self.size_alpha * new_panel["h"] + (1 - self.size_alpha) * self.prev_panel["h"])
            new_panel["x"] = max(0, min(w - new_panel["w"], new_panel["x"]))
            new_panel["y"] = max(0, min(h - new_panel["h"], new_panel["y"]))

        # Enforce even dimensions for H.264 yuv420p compatibility
        new_panel["w"] = max(2, new_panel["w"] - (new_panel["w"] % 2))
        new_panel["h"] = max(2, new_panel["h"] - (new_panel["h"] % 2))
        if new_panel["x"] + new_panel["w"] > w:
            new_panel["x"] = max(0, w - new_panel["w"])
        if new_panel["y"] + new_panel["h"] > h:
            new_panel["y"] = max(0, h - new_panel["h"])

        conf = 0.5
        all_inside = all(
            new_panel["x"] <= f["x"] and new_panel["y"] <= f["y"] and
            new_panel["x"] + new_panel["w"] >= f["x"] + f["w"] and
            new_panel["y"] + new_panel["h"] >= f["y"] + f["h"]
            for f in faces
        )
        if all_inside:
            conf += 0.2
        if self.prev_panel is not None:
            if self._iou(new_panel, self.prev_panel) > 0.5:
                conf += 0.15
        area_ratio = (new_panel["w"] * new_panel["h"]) / max(1, w * h)
        if 0.03 <= area_ratio <= 0.30:
            conf += 0.1
        if self._is_edge_region(faces[0], w, h):
            conf += 0.05
        conf = min(1.0, conf)

        new_panel["method"] = "auto_facecam_stabilized"
        new_panel["is_estimated"] = True
        new_panel["num_faces"] = len(faces)
        new_panel["locked_ar"] = ar
        self.prev_panel = new_panel.copy()
        return new_panel, round(conf, 3), new_panel["method"]

    @staticmethod
    def _is_edge_region(face, w, h):
        cx = face["x"] + face["w"] / 2.0
        cy = face["y"] + face["h"] / 2.0
        near_x = cx < w * 0.30 or cx > w * 0.70
        near_y = cy < h * 0.35 or cy > h * 0.65
        return near_x or near_y

    def _pick_primary_face(self, faces, w, h):
        if self.prev_panel is not None:
            # Prefer a face near the previous panel track
            def track_score(f):
                iou = self._iou(f, self.prev_panel)
                area = (f["w"] * f["h"]) / max(1, w * h)
                return iou * 2.0 + f["score"] * 0.5 + min(area * 5.0, 0.5)
            return max(faces, key=track_score)
        return max(
            faces,
            key=lambda f: f["score"] + (0.2 if self._is_edge_region(f, w, h) else 0.0) + min((f["w"] * f["h"]) / max(1, w * h) * 3.0, 0.3),
        )

    def _pick_best_ar(self, fw, fh, frame_shape):
        h, w = frame_shape[:2]
        best_ar = 4 / 3
        best_score = -1.0
        for ar in self.aspect_ratios:
            margin_x = int(fw * 0.45)
            margin_y = int(fh * 0.45)
            base_w = fw + 2 * margin_x
            base_h = fh + 2 * margin_y
            if base_w / max(base_h, 1) > ar:
                pw, ph = base_w, int(base_w / ar)
            else:
                pw, ph = int(base_h * ar), base_h
            area_ratio = (pw * ph) / max(1, w * h)
            score = 1.0
            if area_ratio < 0.03 or area_ratio > 0.35:
                score -= 0.3
            if score > best_score:
                best_score = score
                best_ar = ar
        return best_ar

    @staticmethod
    def _iou(a, b):
        x1 = max(a["x"], b["x"])
        y1 = max(a["y"], b["y"])
        x2 = min(a["x"] + a["w"], b["x"] + b["w"])
        y2 = min(a["y"] + a["h"], b["y"] + b["h"])
        inter = max(0, x2 - x1) * max(0, y2 - y1)
        area_a = a["w"] * a["h"]
        area_b = b["w"] * b["h"]
        union = area_a + area_b - inter
        return inter / union if union > 0 else 0.0


class FacecamDetector:
    """Production interface for automatic facecam detection."""

    def __init__(self, conf_threshold=0.5, min_confidence=0.5, sample_frames=8):
        self.face_detector = _FaceDetector(conf_threshold=conf_threshold)
        self.estimator = _StabilizedEstimator()
        self.min_confidence = min_confidence
        self.sample_frames = sample_frames

    def detect_from_video(self, video_path, sample_count=None, start_time=None, end_time=None):
        """Detect stationary streamer facecam across sampled video frames (optionally within a clip window)."""
        import numpy as np
        if sample_count is None:
            sample_count = self.sample_frames

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            logger.error(f"Cannot open video: {video_path}")
            return None

        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if total_frames < 1:
            cap.release()
            return None

        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        if start_time is not None and end_time is not None and end_time > start_time:
            start_frame = max(0, min(total_frames - 1, int(float(start_time) * fps)))
            end_frame = max(start_frame, min(total_frames - 1, int(float(end_time) * fps)))
        else:
            start_frame = int(total_frames * 0.05) if total_frames >= 20 else 0
            end_frame = int(total_frames * 0.95) if total_frames >= 20 else total_frames - 1
        indices = np.linspace(start_frame, max(start_frame, end_frame), min(sample_count, total_frames), dtype=int)

        self.estimator.reset()
        sampled = []
        frames_sampled = 0

        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx))
            ret, frame = cap.read()
            if not ret or frame is None:
                continue
            frames_sampled += 1
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            faces = self.face_detector.detect(rgb)
            if faces:
                sampled.append((frame, faces))

        cap.release()

        if not sampled:
            logger.warning("Facecam detection: no faces found in any sampled frame")
            return None

        h, w = sampled[0][0].shape[:2]
        # Cluster detections spatially so a stationary webcam outranks transient game faces.
        clusters = []
        for frame_idx, (_, faces) in enumerate(sampled):
            for face in faces:
                placed = False
                for cl in clusters:
                    rep = cl["rep"]
                    cx1 = face["x"] + face["w"] / 2.0
                    cy1 = face["y"] + face["h"] / 2.0
                    cx2 = rep["x"] + rep["w"] / 2.0
                    cy2 = rep["y"] + rep["h"] / 2.0
                    norm_dist = (((cx1 - cx2) / max(1, w)) ** 2 + ((cy1 - cy2) / max(1, h)) ** 2) ** 0.5
                    if self.estimator._iou(face, rep) >= 0.25 or norm_dist <= 0.12:
                        cl["items"].append((frame_idx, face))
                        placed = True
                        break
                if not placed:
                    clusters.append({"rep": face, "items": [(frame_idx, face)]})

        def cluster_score(cl):
            unique_frames = len({fi for fi, _ in cl["items"]})
            persistence = unique_frames / max(1, frames_sampled)
            avg_score = sum(f["score"] for _, f in cl["items"]) / len(cl["items"])
            edge_bonus = 0.2 if any(self.estimator._is_edge_region(f, w, h) for _, f in cl["items"]) else 0.0
            return persistence * 2.0 + avg_score * 0.5 + edge_bonus

        best_cluster = max(clusters, key=cluster_score)
        best_by_frame = {}
        for fi, face in best_cluster["items"]:
            if fi not in best_by_frame or face["score"] > best_by_frame[fi]["score"]:
                best_by_frame[fi] = face

        results = []
        confidences = []
        for fi in sorted(best_by_frame.keys()):
            frame, _ = sampled[fi]
            panel, conf, _ = self.estimator.estimate(frame, [best_by_frame[fi]])
            if panel is not None:
                results.append(panel)
                confidences.append(conf)

        if not results:
            return None

        best_idx = int(np.argmax(confidences))
        best_panel = results[best_idx]
        best_conf = confidences[best_idx]

        # Refine panel to actual webcam inset borders when persistent edges exist
        cluster_frames = [sampled[fi][0] for fi in sorted(best_by_frame.keys())]
        cluster_faces = [best_by_frame[fi] for fi in sorted(best_by_frame.keys())]
        refined = self._refine_panel_borders(cluster_frames, cluster_faces, best_panel)
        if refined is not None:
            best_panel = refined

        # Boost confidence slightly when face persisted across multiple frames
        persistence_ratio = len(best_by_frame) / max(1, frames_sampled)
        if len(best_by_frame) >= 2 and persistence_ratio >= 0.4:
            best_conf = min(1.0, round(best_conf + 0.1, 3))

        if best_conf < self.min_confidence:
            logger.warning(f"Facecam detection confidence too low: {best_conf} < {self.min_confidence}")
            return None

        return {
            "x": int(best_panel["x"]),
            "y": int(best_panel["y"]),
            "w": int(best_panel["w"]),
            "h": int(best_panel["h"]),
            "confidence": float(best_conf),
            "method": best_panel.get("method", "auto_facecam_stabilized"),
            "success": True,
            "frames_sampled": frames_sampled,
            "frames_with_face": len(best_by_frame),
        }

    def detect_for_clip(self, video_path, clip_start, clip_end, base_crop):
        """Re-check facecam within a single clip window so mid-stream webcam moves stay framed."""
        if not base_crop:
            return base_crop
        clip_det = self.detect_from_video(
            video_path, sample_count=5, start_time=clip_start, end_time=clip_end
        )
        if not clip_det or not clip_det.get("success") or clip_det.get("frames_with_face", 0) < 2:
            return base_crop

        dx = abs(int(clip_det["x"]) - int(base_crop["x"]))
        dy = abs(int(clip_det["y"]) - int(base_crop["y"]))
        iou = self.estimator._iou(clip_det, base_crop)

        # Update if the clip's webcam cleanly snapped to shifted borders or moved substantially
        if clip_det.get("method") == "auto_facecam_border" and (dy >= 16 or dx >= 32):
            refined = {"x": clip_det["x"], "y": clip_det["y"], "w": clip_det["w"], "h": clip_det["h"]}
            logger.info("Updated facecam crop for clip %.1f-%.1fs: %s -> %s", clip_start, clip_end, base_crop, refined)
            return refined
        if iou < 0.45 and (dy >= 28 or dx >= 40):
            refined = {"x": clip_det["x"], "y": clip_det["y"], "w": clip_det["w"], "h": clip_det["h"]}
            logger.info("Tracked moved facecam for clip %.1f-%.1fs: %s -> %s", clip_start, clip_end, base_crop, refined)
            return refined
        return base_crop

    @staticmethod
    def _refine_panel_borders(frames, faces, init_panel):
        """Snap face-anchored panel to persistent straight webcam borders if present."""
        import numpy as np
        if len(frames) < 2 or not faces:
            return None

        grays = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32) for f in frames[:5]]
        h, w = grays[0].shape[:2]

        # Temporal median of spatial gradients highlights static panel seams while suppressing game motion
        gx_stack = np.stack([np.abs(g[:, 2:] - g[:, :-2]) for g in grays], axis=0)
        gy_stack = np.stack([np.abs(g[2:, :] - g[:-2, :]) for g in grays], axis=0)
        med_gx = np.median(gx_stack, axis=0)  # shape (h, w-2), col index corresponds to x-1
        med_gy = np.median(gy_stack, axis=0)  # shape (h-2, w), row index corresponds to y-1

        fx1 = min(f["x"] for f in faces)
        fy1 = min(f["y"] for f in faces)
        fx2 = max(f["x"] + f["w"] for f in faces)
        fy2 = max(f["y"] + f["h"] for f in faces)
        fw = max(16, fx2 - fx1)
        fh = max(16, fy2 - fy1)

        max_w = int(w * 0.42)
        max_h = int(h * 0.45)

        def find_seam_y(y_start, y_end, x_a, x_b, reverse=False):
            ys = range(y_end - 1, y_start - 1, -1) if reverse else range(y_start, y_end)
            best_y, best_score = None, 0.0
            for y in ys:
                if y < 1 or y >= h - 1:
                    continue
                strip = med_gy[y - 1, x_a:x_b]
                if strip.size == 0:
                    continue
                frac = float(np.mean(strip > 14.0))
                strength = float(np.mean(strip))
                if frac >= 0.55 and strength >= 12.0:
                    score = frac * strength
                    if score > best_score:
                        best_score = score
                        best_y = y
            return best_y

        def find_seam_x(x_start, x_end, y_a, y_b, reverse=False):
            xs = range(x_end - 1, x_start - 1, -1) if reverse else range(x_start, x_end)
            best_x, best_score = None, 0.0
            for x in xs:
                if x < 1 or x >= w - 1:
                    continue
                strip = med_gx[y_a:y_b, x - 1]
                if strip.size == 0:
                    continue
                frac = float(np.mean(strip > 14.0))
                strength = float(np.mean(strip))
                if frac >= 0.55 and strength >= 12.0:
                    score = frac * strength
                    if score > best_score:
                        best_score = score
                        best_x = x
            return best_x

        band_x1 = max(0, fx1 - fw)
        band_x2 = min(w, fx2 + fw)
        band_y1 = max(0, fy1 - fh)
        band_y2 = min(h, fy2 + fh)

        top_y = find_seam_y(max(0, fy1 - max_h // 2), max(1, fy1 - 4), band_x1, band_x2, reverse=True)
        bot_y = find_seam_y(min(h - 1, fy2 + 4), min(h, fy2 + max_h // 2), band_x1, band_x2, reverse=False)
        if top_y is None and fy1 <= h * 0.16:
            top_y = 0
        if bot_y is None and (h - fy2) <= h * 0.16:
            bot_y = h

        check_y1 = top_y if top_y is not None else band_y1
        check_y2 = bot_y if bot_y is not None else band_y2
        left_x = find_seam_x(max(0, fx1 - max_w // 2), max(1, fx1 - 4), check_y1, check_y2, reverse=True)
        right_x = find_seam_x(min(w - 1, fx2 + 4), min(w, fx2 + max_w // 2), check_y1, check_y2, reverse=False)
        if left_x is None and fx1 <= w * 0.16:
            left_x = 0
        if right_x is None and (w - fx2) <= w * 0.16:
            right_x = w

        if left_x is None or right_x is None or top_y is None or bot_y is None:
            return None

        pw = right_x - left_x
        ph = bot_y - top_y
        area_ratio = (pw * ph) / max(1, w * h)
        if pw < fw or ph < fh or not (0.025 <= area_ratio <= 0.35):
            return None
        if not (0.55 <= (pw / max(1, ph)) <= 2.3):
            return None

        pw = max(2, pw - (pw % 2))
        ph = max(2, ph - (ph % 2))
        refined = dict(init_panel)
        refined.update({"x": int(left_x), "y": int(top_y), "w": int(pw), "h": int(ph), "method": "auto_facecam_border", "is_estimated": False})
        return refined

    def detect_from_frame(self, frame):
        """Detect facecam from a single frame. Returns panel dict or None."""
        if frame is None:
            return None
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB) if len(frame.shape) == 3 else frame
        faces = self.face_detector.detect(rgb)
        panel, conf, method = self.estimator.estimate(frame, faces)
        if panel is None or conf < self.min_confidence:
            return None
        return {
            "x": int(panel["x"]),
            "y": int(panel["y"]),
            "w": int(panel["w"]),
            "h": int(panel["h"]),
            "confidence": float(conf),
            "method": method,
            "success": True,
        }
