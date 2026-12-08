import base64
import json
import logging
import os
import re
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def unload_ollama_model(model: str, ollama_url: str = "http://127.0.0.1:11434") -> float:
    """Ask Ollama to unload ``model`` from VRAM cleanly (``keep_alive: 0``). Returns elapsed seconds."""
    t0 = time.perf_counter()
    if not model:
        return 0.0
    try:
        payload = json.dumps({"model": model, "prompt": "", "keep_alive": 0}).encode("utf-8")
        req = urllib.request.Request(
            f"{ollama_url.rstrip('/')}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8):
            pass
    except Exception as exc:
        logger.debug("Ollama unload skipped for %s: %s", model, exc)
    return round(time.perf_counter() - t0, 3)


def sample_moment_frames(
    source_path: str,
    start_time: float,
    end_time: float,
    audio_peaks: Optional[List[float]] = None,
    output_dir: Optional[str | Path] = None,
    clip_tag: str = "clip",
    max_width: int = 640,
    max_frames: int = 4,
    include_bgr: bool = False,
    cancel_check=None,
) -> List[Dict[str, Any]]:
    """
    Extract 3-4 informative keyframes around a detected moment (Setup, Peak/Mid, Reaction Payoff).
    Never scans every frame; deduplicates timestamps < 1.5s apart and resizes cleanly for 6GB VRAM.
    """
    if cancel_check and cancel_check():
        raise RuntimeError("Job cancelled by user")
    if not source_path or not os.path.isfile(source_path):
        return []
    try:
        import cv2
    except Exception:
        return []

    s_t = max(0.0, float(start_time))
    e_t = max(s_t + 1.0, float(end_time))
    dur = e_t - s_t

    setup_t = max(0.0, s_t + min(2.0, dur * 0.12))
    mid_default = s_t + dur * 0.48
    in_clip_peaks = sorted(
        p for p in (audio_peaks or [])
        if (s_t + 1.5) <= float(p) <= (e_t - 1.5)
    )
    peak_t = float(in_clip_peaks[0]) if in_clip_peaks else mid_default
    payoff_t = s_t + dur * 0.82

    raw_points: List[Tuple[str, float]] = [
        ("setup", setup_t),
        ("peak", peak_t),
        ("payoff", payoff_t),
    ]
    if dur >= 34.0 and max_frames >= 4:
        late_peak = next((float(p) for p in in_clip_peaks if abs(float(p) - peak_t) >= 4.0), s_t + dur * 0.92)
        raw_points.append(("aftermath", late_peak))

    raw_points.sort(key=lambda item: item[1])
    chosen: List[Tuple[str, float]] = []
    for role, ts in raw_points:
        if chosen and abs(ts - chosen[-1][1]) < 1.5:
            continue
        chosen.append((role, round(ts, 2)))
        if len(chosen) >= max_frames:
            break

    out_path = Path(output_dir) if output_dir else None
    if out_path:
        out_path.mkdir(parents=True, exist_ok=True)

    frames_out: List[Dict[str, Any]] = []
    cap = cv2.VideoCapture(source_path)
    if not cap.isOpened():
        return []
    try:
        for idx, (role, ts) in enumerate(chosen, start=1):
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, ts) * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            h, w = frame.shape[:2]
            if w > max_width:
                scale = float(max_width) / float(w)
                frame = cv2.resize(frame, (max_width, max(1, int(round(h * scale)))))
            ok_enc, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
            if not ok_enc:
                continue
            jpg_bytes = buf.tobytes()
            saved_file = None
            if out_path:
                saved_file = str(out_path / f"{clip_tag}_f{idx}_{role}_{ts:.1f}s.jpg")
                Path(saved_file).write_bytes(jpg_bytes)
            entry: Dict[str, Any] = {
                "index": idx,
                "role": role,
                "timestamp": ts,
                "b64": base64.b64encode(jpg_bytes).decode("ascii"),
                "path": saved_file,
                "size": (int(frame.shape[1]), int(frame.shape[0])),
            }
            if include_bgr:
                entry["bgr"] = frame
            frames_out.append(entry)
    finally:
        cap.release()
    return frames_out


def load_saved_frames(frame_paths: List[str]) -> List[Dict[str, Any]]:
    """Reload previously saved keyframe JPEGs cleanly for exact apple-to-apple re-benchmarking."""
    frames: List[Dict[str, Any]] = []
    for idx, p in enumerate(frame_paths, start=1):
        path_obj = Path(p)
        if not path_obj.is_file():
            continue
        raw = path_obj.read_bytes()
        m_role = re.search(r"_f\d+_([a-z]+)_([0-9.]+)s\.jpg$", path_obj.name, re.IGNORECASE)
        role = m_role.group(1) if m_role else f"frame{idx}"
        ts = float(m_role.group(2)) if m_role else 0.0
        frames.append({
            "index": idx,
            "role": role,
            "timestamp": ts,
            "b64": base64.b64encode(raw).decode("ascii"),
            "path": str(path_obj),
        })
    return frames


def extract_spatial_identities(
    sampled_frames: List[Dict[str, Any]],
    match_threshold: float = 0.36,
) -> Dict[str, Any]:
    """
    Run read-only CPU InsightFace matching across sampled frames to determine spatial face layout
    ('left' / 'center' / 'right') and map only confident gallery matches (never guessing unknowns).
    """
    t0 = time.perf_counter()
    try:
        import cv2
        from backend.services.creator_detector import CreatorDetector, match_embedding
    except Exception as exc:
        return {"elapsed_s": 0.0, "error": str(exc), "per_frame": [], "spatial_summary": {}}

    cd = CreatorDetector(match_threshold=match_threshold)
    cd.load_local_reference_images()
    app = cd._get_face_app()
    if app is None:
        return {"elapsed_s": round(time.perf_counter() - t0, 3), "error": "face_app_unavailable", "per_frame": [], "spatial_summary": {}}

    per_frame: List[Dict[str, Any]] = []
    zone_records: Dict[str, Dict[str, Any]] = {}
    max_faces_in_any_frame = 0

    for f in sampled_frames:
        img_path = f.get("path")
        if not img_path or not os.path.isfile(img_path):
            continue
        img = cv2.imread(img_path)
        if img is None:
            continue
        img_h, img_w = img.shape[:2]
        faces = app.get(img) or []
        max_faces_in_any_frame = max(max_faces_in_any_frame, len(faces))

        # Order faces cleanly left-to-right by x_center
        face_entries: List[Dict[str, Any]] = []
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
            matched = match_embedding(emb, cd._gallery, threshold=match_threshold) if (emb is not None and cd._gallery) else None
            ident = matched[0] if matched else "unknown"
            conf = float(matched[1]) if matched else 0.0
            face_entries.append({
                "zone": zone,
                "x_center": round(x_center_norm, 3),
                "area_frac": round(area_frac, 4),
                "identity": ident,
                "confidence": round(conf, 4),
            })

        face_entries.sort(key=lambda d: d["x_center"])
        for fe in face_entries:
            z = fe["zone"]
            rec = zone_records.setdefault(z, {"names": {}, "count": 0, "best_conf": 0.0})
            rec["count"] += 1
            if fe["identity"] != "unknown":
                rec["names"][fe["identity"]] = max(rec["names"].get(fe["identity"], 0.0), fe["confidence"])
                rec["best_conf"] = max(rec["best_conf"], fe["confidence"])

        per_frame.append({
            "frame": f["index"],
            "role": f["role"],
            "face_count": len(face_entries),
            "faces": face_entries,
        })

    # Build strict, conservative spatial summary (no uncertain promotion)
    spatial_summary: Dict[str, Any] = {}
    confirmed_names: List[str] = []
    for zone, rec in zone_records.items():
        if rec["names"]:
            top_name, top_score = max(rec["names"].items(), key=lambda kv: kv[1])
            if top_score >= match_threshold:
                spatial_summary[zone] = {"identity": top_name, "confidence": round(top_score, 4), "appearances": rec["count"]}
                if top_name not in confirmed_names:
                    confirmed_names.append(top_name)
                continue
        spatial_summary[zone] = {"identity": "unknown", "confidence": 0.0, "appearances": rec["count"]}

    return {
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "max_faces_in_frame": max_faces_in_any_frame,
        "confirmed_identities": confirmed_names,
        "spatial_summary": spatial_summary,
        "per_frame": per_frame,
    }


class VisualContextAnalyzer:
    """
    Isolated, strictly TRANSCRIPT-BLIND local Vision-Language analyzer (gemma3:4b Q4_K_M).
    Receives ONLY image frames with spatial instructions (no Whisper text, speaker tags, or names).
    """

    def __init__(
        self,
        ollama_url: str = "http://127.0.0.1:11434",
        vision_model: str = "gemma3:4b",
    ):
        self.ollama_url = ollama_url.rstrip("/")
        self.vision_model = vision_model

    def analyze_frames_blind(
        self,
        sampled_frames: List[Dict[str, Any]],
        keep_alive: str = "1m",
        num_ctx: int = 2560,
        cancel_check=None,
    ) -> Dict[str, Any]:
        """Inspect sampled keyframes completely blind to audio/transcript/names."""
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")
        t0 = time.perf_counter()
        if not sampled_frames:
            return {
                "success": False,
                "error": "No sampled frames provided",
                "elapsed_s": 0.0,
                "visual_observation": {},
            }

        frame_desc = "\n".join(
            f"- Image {f['index']} ({f['role']} @ {f['timestamp']:.1f}s)"
            for f in sampled_frames
        )

        # Strictly blind prompt: zero names, zero transcript, zero audio descriptions
        prompt = (
            "You are inspecting sequential keyframes from a video clip.\n"
            f"Frames (in chronological order):\n{frame_desc}\n\n"
            "STRICT VISUAL RULES:\n"
            "1. Describe ONLY what you literally see in the pixels. Do NOT guess names, gifts, games, or off-screen events.\n"
            "2. Refer to people strictly by position/appearance (e.g., 'person on left', 'person on right', 'solo person in glasses', 'person lying down').\n"
            "3. Count how many people are visibly present (people_count: 0, 1, 2, or 3+).\n"
            "4. If two or more people are shown, compare early vs late frames carefully:\n"
            "   - What is the setting (car, kitchen, room with balloons, outdoor table/equipment, gameplay screen, etc.)?\n"
            "   - What action/gesture/object is actually visible?\n"
            "   - Only choose 'presenting_or_doing_to' when one person is visibly holding/handing a specific object, gift, bag, phone, or food item toward another person; if people are simply gathered/stretching/talking around a table or area, use 'reacted_to', 'conversation', or 'unclear'.\n"
            "5. If unsure of any action or facial expression, explicitly write \"uncertain\".\n\n"
            "Respond ONLY with valid JSON matching this schema:\n"
            "{\n"
            '  "scene_setting": "<where they are visually>",\n'
            '  "people_count": "<1 | 2 | 3+ | 0>",\n'
            '  "visible_event": "<strictly what is happening physically/visually across the frames>",\n'
            '  "left_or_solo_person": "<appearance/action/expression of left or solo person>",\n'
            '  "right_or_other_people": "<appearance/action/expression of right/other people or none>",\n'
            '  "visual_actor_position": "<left | right | center | both | unknown>",\n'
            '  "visual_reactor_position": "<left | right | center | both | unknown>",\n'
            '  "visual_interaction_type": "<presenting_or_doing_to | reacted_to | both_reacted | conversation | solo | unclear>",\n'
            '  "visual_confidence": "<high | medium | low>"\n'
            "}"
        )

        payload = json.dumps({
            "model": self.vision_model,
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                    "images": [f["b64"] for f in sampled_frames],
                }
            ],
            "stream": False,
            "format": "json",
            "keep_alive": keep_alive,
            "options": {
                "temperature": 0.1,
                "num_ctx": num_ctx,
                "num_predict": 240,
            },
        }).encode("utf-8")

        try:
            req = urllib.request.Request(
                f"{self.ollama_url}/api/chat",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            elapsed_s = round(time.perf_counter() - t0, 3)
            msg_text = ((raw.get("message") or {}).get("content") or "").strip()
            parsed = json.loads(msg_text) if msg_text.startswith("{") else {}
            if not isinstance(parsed, dict):
                parsed = {}

            vis_obs = {
                "scene_setting": str(parsed.get("scene_setting") or "").strip(),
                "people_count": str(parsed.get("people_count") or "unknown").strip(),
                "visible_event": str(parsed.get("visible_event") or "").strip(),
                "left_or_solo_person": str(parsed.get("left_or_solo_person") or "").strip(),
                "right_or_other_people": str(parsed.get("right_or_other_people") or "").strip(),
                "visual_actor_position": str(parsed.get("visual_actor_position") or "unknown").strip().lower(),
                "visual_reactor_position": str(parsed.get("visual_reactor_position") or "unknown").strip().lower(),
                "visual_interaction_type": str(parsed.get("visual_interaction_type") or "unclear").strip().lower(),
                "visual_confidence": str(parsed.get("visual_confidence") or "low").strip().lower(),
            }
            return {
                "success": True,
                "elapsed_s": elapsed_s,
                "eval_count": raw.get("eval_count"),
                "prompt_eval_count": raw.get("prompt_eval_count"),
                "load_duration_s": round(float(raw.get("load_duration") or 0) / 1e9, 3),
                "visual_observation": vis_obs,
                "raw_text": msg_text,
            }
        except Exception as exc:
            return {
                "success": False,
                "error": str(exc),
                "elapsed_s": round(time.perf_counter() - t0, 3),
                "visual_observation": {},
            }

    def unload(self) -> float:
        """Unload vision model cleanly from VRAM."""
        return unload_ollama_model(self.vision_model, ollama_url=self.ollama_url)


_UNSUPPORTED_GROUP_GENDER_RE = re.compile(
    r"\b(?:girl|girls|boy|boys|woman|women|man|men|lady|ladies|guy|guys|chick|chicks|dude|dudes|"
    r"friend|friends|bestie|besties|girlfriend|boyfriend|partner|bro|bros|sis|homie|homies|"
    r"everyone|everybody|everybody's|everyone's|all of them|the squad|they all)\b",
    re.IGNORECASE,
)

# Common English/scene words allowed to appear capitalized in hooks without counting as an unverified person name
_ALLOWED_HOOK_CAPS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "did", "do", "does", "for", "from",
    "got", "had", "has", "have", "he", "her", "his", "how", "i", "if", "in", "into", "is", "it",
    "its", "just", "left", "my", "no", "not", "of", "off", "on", "one", "or", "our", "out", "real",
    "right", "she", "so", "someone", "something", "surprise", "surprised", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "three", "to", "too", "two", "unexpected",
    "up", "wait", "was", "watch", "watching", "what", "when", "where", "who", "why", "wild",
    "with", "you", "your",
    "car", "phone", "gift", "bag", "table", "room", "camera", "scream", "joke", "moment",
    "people", "person", "reaction", "quality", "check", "smile", "smiling", "laughing",
    "presenting", "reacting", "standing", "sitting", "looking", "holding", "showing",
    "christmas", "blush", "confession", "crazy", "insane", "volume", "high",
})

_KNOWN_UNVERIFIED_NAMES_RE = re.compile(
    r"\b(?:Nevaeh|Naevah|Neveah|Navaeh|Naveah|Nevah|N3on|Neon|Adin|Ross|Clix|Lacy|LosPollos|Cuffem|Sketch|CaseOh|xQc)\b",
    re.IGNORECASE,
)


def validate_vision_hook(
    hook_text: Optional[str],
    visual_obs: Dict[str, Any],
    face_id_info: Dict[str, Any],
    known_participants: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """
    Strictly validate a hook against grounded visual observations & InsightFace confirmed identities:
    1. Reject ANY unverified creator/person name not confirmed in ``face_id_info['confirmed_identities']``.
    2. Reject unsupported gender or group descriptions ('girls', 'everyone', 'guys', etc.).
    3. Reject directional claims when solo/low-confidence or targeting an unconfirmed/unknown person.
    4. Reject hallucinated objects like 'gift' unless visually observed.
    """
    if not hook_text:
        return False, "empty_hook"
    text = str(hook_text).strip()
    words = text.split()
    if len(words) < 3 or len(words) > 12:
        return False, f"word_count_out_of_range:{len(words)}"

    people_cnt = str(visual_obs.get("people_count") or "unknown").strip()
    confirmed_faces = [c.strip() for c in (face_id_info.get("confirmed_identities") or []) if c and c.strip()]
    confirmed_low = {c.lower() for c in confirmed_faces}
    # Normalize alias ('neon' allowed ONLY if 'n3on' is confirmed)
    if "n3on" in confirmed_low:
        confirmed_low.add("neon")

    # 1) Strict identity check: no unconfirmed creator/person names & no nonsensical self-targeting ('X surprises X')
    name_counts: Dict[str, int] = {}
    for m in _KNOWN_UNVERIFIED_NAMES_RE.finditer(text):
        tok = m.group(0)
        low_tok = tok.lower()
        canon = "n3on" if low_tok == "neon" else low_tok
        if low_tok not in confirmed_low:
            return False, f"unverified_identity:{tok}"
        name_counts[canon] = name_counts.get(canon, 0) + 1
        if name_counts[canon] >= 2:
            return False, f"duplicate_self_identity:{tok}"

    for m in re.finditer(r"(?<!^)\b([A-Z][a-zA-Z0-9_]{2,20})\b", text):
        tok = m.group(1)
        if tok.lower() not in _ALLOWED_HOOK_CAPS and tok.lower() not in confirmed_low:
            return False, f"unverified_proper_noun:{tok}"

    # 2) Unsupported gender / group words
    m_grp = _UNSUPPORTED_GROUP_GENDER_RE.search(text)
    if m_grp:
        return False, f"unsupported_group_or_gender:{m_grp.group(0).lower()}"

    # 2b) Guard unverified gendered pronouns when identity/gender is unknown
    if not confirmed_low:
        m_pron = re.search(r"\b(?:he|him|his|she|her|hers)\b", text, re.IGNORECASE)
        if m_pron:
            return False, f"unsupported_gender_pronoun:{m_pron.group(0).lower()}"
    elif confirmed_low <= {"n3on", "neon"}:
        m_fem = re.search(r"\b(?:she|her|hers)\b", text, re.IGNORECASE)
        if m_fem:
            return False, f"unsupported_gender_pronoun:{m_fem.group(0).lower()}"

    # 3) Directional interaction checks
    itype = str(visual_obs.get("visual_interaction_type") or "unclear").lower()
    vconf = str(visual_obs.get("visual_confidence") or "low").lower()
    # Naming a two-way target ('did that to X', 'reacted to X', 'surprised X', 'caught X') requires X confirmed & >=2 people
    m_target = re.search(
        r"\b(?:did\s+that\s+to|reacted\s+to|caught|surprised|gifted)\s+([A-Za-z0-9_]+)",
        text,
        re.IGNORECASE,
    )
    if m_target:
        tgt = m_target.group(1)
        if people_cnt in ("0", "1") or itype in ("solo", "unclear") or vconf == "low":
            return False, "unverified_directional_claim"
        if tgt.lower() not in confirmed_low and tgt.lower() not in ("that", "this", "a", "something"):
            return False, f"unverified_directional_target:{tgt}"

    if re.search(r"\b(?:caught\s+.*off\s+guard|both\s+of\s+them|both\s+reacted)\b", text, re.IGNORECASE):
        if people_cnt in ("0", "1") or itype in ("solo", "unclear") or vconf == "low":
            return False, "unverified_directional_claim"

    # 4) Prevent hallucinated objects (e.g. 'gift' when no gift/bag/present seen visually)
    vis_all = " ".join([
        str(visual_obs.get("visible_event") or ""),
        str(visual_obs.get("left_or_solo_person") or ""),
        str(visual_obs.get("right_or_other_people") or ""),
    ]).lower()
    if re.search(r"\bgift(?:ed|ing)?\b", text, re.IGNORECASE) and not re.search(
        r"\b(?:gift|bag|backpack|present|box)\b", vis_all
    ):
        return False, "hallucinated_gift_claim"

    return True, "ok"


_VIS_ALLOWED_EMOJI_SET = frozenset(("😭", "🥀", "💀", "👀", "🔥", "❤", "😂"))
_VIS_EMOJI_SCAN_RE = re.compile(
    r"[\U00010000-\U0010ffff\u2600-\u27bf\u2300-\u23ff\u2b00-\u2bff]\ufe0f?",
)


def _infer_mood_emoji(hook_text: str, visual_obs: Optional[Dict[str, Any]] = None) -> str:
    """Pick 1 context-appropriate emoji from the 7-emoji allowlist when enable_emojis=True."""
    combined = f"{hook_text} {(visual_obs or {}).get('visible_event', '')}".lower()
    if re.search(r"\b(?:gift|bag|backpack|present|sweet|love|wholesome|exchange)\b", combined):
        return "❤️"
    if re.search(r"\b(?:laugh|laughing|smile|smiles|smiling|funny|joke|prank|giggle)\b", combined):
        return "😂"
    if re.search(r"\b(?:scream|screams|yell|yelling|freak|panic|wild|crazy|insane)\b", combined):
        return "😭"
    if re.search(r"\b(?:serious|stare|phone|watch|watching|awkward|suspicious|check|unexpected)\b", combined):
        return "👀"
    if re.search(r"\b(?:fire|hype|clutch|insane|clean|goat)\b", combined):
        return "🔥"
    if re.search(r"\b(?:fail|sad|rip|downfall|awkward|ouch)\b", combined):
        return "🥀"
    return "💀"


def clean_and_format_hook(
    raw: Optional[str],
    enable_emojis: bool = True,
    visual_obs: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """
    Sanitize LLM hook text: strip markdown/quotes, enforce the 7-emoji set,
    eliminate dangling commas/colons/periods before emojis, and add a matched emoji when missing.
    """
    hook = (raw or "").split("\n")[0].strip().strip('"').strip("'").lstrip("*").strip()
    if hook.endswith("*") and not re.search(r"\b[A-Za-z]\*{2,}$", hook):
        hook = hook.rstrip("*").strip()
    hook = re.sub(r'([.!?])"+', r"\1", hook)
    hook = hook.replace('"', "").strip()
    if not hook:
        return None

    kept = 0

    def _repl(match: re.Match) -> str:
        nonlocal kept
        tok = match.group(0)
        base = tok[0]
        if not enable_emojis or base not in _VIS_ALLOWED_EMOJI_SET or kept >= 2:
            return ""
        kept += 1
        return "❤️" if base == "❤" else tok

    hook = _VIS_EMOJI_SCAN_RE.sub(_repl, hook)
    hook = re.sub(r"(?<!\u2764)[\ufe0f\u200d]", "", hook)
    # Strip dangling commas/semicolons/colons anywhere right before an emoji or at end of string
    hook = re.sub(r"[,:;]+\s*([\U00010000-\U0010ffff\u2600-\u27bf])", r" \1", hook)
    hook = re.sub(r"\.\s+([\U00010000-\U0010ffff\u2600-\u27bf])", r" \1", hook)
    hook = re.sub(r"(?<=[A-Za-z0-9])\.\s*([\U00010000-\U0010ffff\u2600-\u27bf])", r" \1", hook)
    hook = re.sub(r"([A-Za-z0-9!?])([\U00010000-\U0010ffff\u2600-\u27bf])", r"\1 \2", hook)
    hook = re.sub(r"\s+([,.!?])", r"\1", hook)
    hook = re.sub(r"\s{2,}", " ", hook).strip()
    hook = re.sub(r"[,:;]+$", "", hook).strip()
    if not hook:
        return None

    words = hook.split()
    if len(words) < 3 or len(words) > 14:
        return None

    if enable_emojis and kept == 0:
        emoji = _infer_mood_emoji(hook, visual_obs=visual_obs)
        hook_no_dot = hook[:-1].rstrip(",:; ") if hook.endswith(".") else hook.rstrip(",:; ")
        hook = f"{hook_no_dot} {emoji}"
    elif not enable_emojis:
        hook = hook.rstrip(",:; ").strip()
        last_ch = hook[-1] if hook else ""
        if last_ch not in (".", "!", "?", "'"):
            hook += "."

    if hook and hook[0].islower():
        hook = hook[0].upper() + hook[1:]
    return hook


def build_safe_fallback_hook(
    visual_obs: Dict[str, Any],
    face_id_info: Dict[str, Any],
    enable_emojis: bool = True,
) -> str:
    """Deterministic grounded fallback when LLM retry still fails validation."""
    confirmed = [c for c in (face_id_info.get("confirmed_identities") or []) if c]
    actor = confirmed[0] if len(confirmed) == 1 else ""
    vis_all = " ".join([
        str(visual_obs.get("visible_event") or ""),
        str(visual_obs.get("left_or_solo_person") or ""),
        str(visual_obs.get("right_or_other_people") or ""),
    ]).lower()
    itype = str(visual_obs.get("visual_interaction_type") or "unclear").lower()

    if re.search(r"\b(?:gift|shopping bag|backpack|present)\b", vis_all):
        base = f"{actor} brought out a surprise gift 😭" if actor else "Unexpected surprise gift moment 😭"
    elif re.search(r"\bphone\b", vis_all):
        base = f"{actor} showed something crazy on phone 👀" if actor else "Unexpected moment caught on camera 👀"
    elif itype == "both_reacted":
        base = f"{actor} couldn't stop laughing right here 😂" if actor else "Wait for the reaction at the end 😂"
    elif actor:
        base = f"{actor} was not expecting that 💀"
    else:
        base = "Wait for what happens next 💀"

    cleaned = clean_and_format_hook(base, enable_emojis=enable_emojis, visual_obs=visual_obs)
    return cleaned or ("Wait for what happens next." if not enable_emojis else "Wait for what happens next 💀")
