"""
Modular production orchestrator for strictly grounded visual hook generation.

Lifecycle (respecting 6GB VRAM sequential constraint):
1. Check local Ollama /api/tags for vision_model (default: gemma3:4b).
2. Sample 3-4 informative keyframes once per pending moment (with cancellation checks).
3. Run single-pass CPU InsightFace via CreatorDetector.analyze_sampled_frames (no duplicate scan).
4. Unload any resident text LLM (qwen2.5:7b) before loading gemma3:4b.
5. Run strictly transcript-blind Gemma 3:4b across sampled keyframes; unload gemma3:4b in finally block.
6. Run batched Qwen2.5:7b composition + targeted validator retry + deterministic safe fallback.
7. Unload qwen2.5:7b cleanly before FFmpeg/NVENC runs.
"""

import json
import logging
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from backend.models.schemas import Moment
from backend.services.visual_context import (
    VisualContextAnalyzer,
    build_safe_fallback_hook,
    clean_and_format_hook,
    sample_moment_frames,
    unload_ollama_model,
    validate_vision_hook,
)

logger = logging.getLogger(__name__)


def _is_cancellation_error(exc: Exception) -> bool:
    return "cancel" in str(exc).lower()


def _canonicalize_confirmed_role(
    raw_role: Optional[str],
    confirmed_identities: List[str],
) -> str:
    """Resolve an LLM actor/reactor label ONLY against InsightFace-confirmed creator names."""
    tok = str(raw_role or "").strip()
    if not tok or tok.lower() in ("unknown", "none", "n/a", "someone", "other", "unverified"):
        return "unknown"
    conf_map = {c.lower(): c for c in (confirmed_identities or []) if c}
    low = tok.lower()
    if low == "neon" and "n3on" in conf_map:
        return conf_map["n3on"]
    if low in conf_map:
        return conf_map[low]
    return "unknown"


def sanitize_visual_roles(
    raw_actor: Optional[str],
    raw_reactor: Optional[str],
    confirmed_identities: List[str],
    visual_obs: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """
    Deterministically sanitize visual actor/reactor metadata:
    - Never assign an unconfirmed identity (unknowns stay 'unknown').
    - Never allow actor and reactor to be the same confirmed person.
    - Force reactor='unknown' when visual scene is solo/unclear.
    """
    actor = _canonicalize_confirmed_role(raw_actor, confirmed_identities)
    reactor = _canonicalize_confirmed_role(raw_reactor, confirmed_identities)
    itype = str((visual_obs or {}).get("visual_interaction_type") or "unclear").strip().lower()
    if itype in ("solo", "unclear"):
        reactor = "unknown"
    if actor != "unknown" and reactor != "unknown" and actor.lower() == reactor.lower():
        reactor = "unknown"
    return actor, reactor


def _format_strict_spatial_block(face_id_info: Dict[str, Any]) -> str:
    sp = face_id_info.get("spatial_summary") or {}
    confirmed = face_id_info.get("confirmed_identities") or []
    lines = []
    for zone in ("left", "center", "right"):
        if zone in sp:
            info = sp[zone]
            if info.get("identity") and info["identity"] != "unknown":
                lines.append(
                    f"    {zone}: CONFIRMED '{info['identity']}' "
                    f"(similarity={info.get('confidence', 0.0)}, frames={info.get('appearances', 1)})"
                )
            else:
                lines.append(
                    f"    {zone}: UNKNOWN person (no reference match above threshold; DO NOT name or guess gender)"
                )
    if not lines:
        lines.append("    no faces matched clearly")
    return (
        f"  Confirmed Creator Identities (InsightFace ONLY): {', '.join(confirmed) if confirmed else 'NONE'}\n"
        "  Spatial Face Positions:\n" + "\n".join(lines)
    )


def _format_neutral_turns(moment: Moment) -> str:
    """Format transcript turns neutrally without unverified guest tags."""
    turns = list(getattr(moment, "speaker_turns", None) or [])
    if turns:
        lines = [f"    {raw}" for raw in turns[-8:]]
        return (
            "  Transcript Turns (neutral speaker tags; do NOT guess identities from audio wording):\n"
            + "\n".join(lines)
        )
    seg = (moment.transcript_segment or "").strip()
    return f"  Transcript Text: {seg[:320]}"


class VisualHookComposer:
    """Isolated, strict-grounding visual hook orchestrator for production jobs."""

    def __init__(
        self,
        ollama_url: str = "http://127.0.0.1:11434",
        vision_model: str = "gemma3:4b",
        text_model: str = "qwen2.5:7b",
    ):
        self.ollama_url = ollama_url.rstrip("/")
        self.vision_model = (vision_model or "gemma3:4b").strip() or "gemma3:4b"
        self.text_model = (text_model or "qwen2.5:7b").strip() or "qwen2.5:7b"

    def is_vision_model_available(self) -> bool:
        """Return True iff Ollama is reachable and ``self.vision_model`` is installed locally."""
        try:
            req = urllib.request.Request(f"{self.ollama_url}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            target_low = self.vision_model.lower()
            target_base = target_low.split(":", 1)[0]
            for entry in (data.get("models") or []):
                name = str((entry or {}).get("name") or "").strip().lower()
                if not name:
                    continue
                if name == target_low or name.startswith(target_low + "-"):
                    return True
                if ":" not in target_low and name.split(":", 1)[0] == target_base:
                    return True
            return False
        except Exception as exc:
            logger.debug("Ollama /api/tags vision availability check failed: %s", exc)
            return False

    def _compose_batch(
        self,
        moments_batch: List[Moment],
        vis_batch: List[Dict[str, Any]],
        face_batch: List[Dict[str, Any]],
        enable_emojis: bool = True,
        sanitize_fn: Optional[Callable[[str], str]] = None,
        cancel_check=None,
    ) -> Tuple[List[Optional[str]], List[Dict[str, str]]]:
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")

        items_txt: List[str] = []
        for idx1, (m, vres, fid) in enumerate(zip(moments_batch, vis_batch, face_batch), start=1):
            vo = (vres or {}).get("visual_observation") or {}
            face_block = _format_strict_spatial_block(fid)
            turn_block = _format_neutral_turns(m)
            vis_block = (
                "  Visual Event Observation (from frames ONLY):\n"
                f"    setting={vo.get('scene_setting') or 'unknown'} | people_count={vo.get('people_count', '?')}\n"
                f"    visible_event={vo.get('visible_event') or 'unclear'}\n"
                f"    left_or_solo={vo.get('left_or_solo_person') or 'n/a'}\n"
                f"    right_or_other={vo.get('right_or_other_people') or 'none'}\n"
                f"    visual_role: actor_pos={vo.get('visual_actor_position')}, "
                f"reactor_pos={vo.get('visual_reactor_position')}, "
                f"interaction={vo.get('visual_interaction_type')}, conf={vo.get('visual_confidence')}"
            )
            items_txt.append(f"Clip {idx1}:\n{vis_block}\n{face_block}\n{turn_block}")

        emoji_line = (
            "1 relevant emoji ONLY from 😭🥀💀👀🔥❤️😂"
            if enable_emojis else
            "ZERO emojis"
        )
        prompt = (
            f"You are a factual viral clip hook writer. For EACH of the {len(moments_batch)} clips below:\n"
            "STRICT IDENTITY & TRUTH RULES:\n"
            "1. ONLY use creator names listed in 'Confirmed Creator Identities' for THAT clip.\n"
            "   - NEVER infer or invent any other person's name from scene context, clothing, gender, or audio.\n"
            "   - Any UNKNOWN person MUST stay unnamed (say 'someone' or focus on the confirmed person's reaction/action).\n"
            "   - NEVER repeat the same creator name twice in one hook and NEVER put the same creator in both actor and reactor.\n"
            "2. NEVER use unsupported gender, group, or relationship descriptions ('girls', 'boys', 'guys', 'men', 'women', 'friend', 'girlfriend', 'everyone', 'everybody', 'she', 'her').\n"
            "3. NEVER invent two-person directional claims ('X did that to Y', 'caught everyone off guard') unless BOTH people are confirmed by InsightFace AND people_count >= 2.\n"
            f"4. Write 1 short punchy sentence-case viral clip hook (4-9 words, NOT Title Case and NOT a dry photo caption describing clothes or street background), {emoji_line}.\n"
            "   - If 'Confirmed Creator Identities' lists a creator (e.g. N3on), use that creator's name naturally instead of 'Person' when they are in the clip.\n\n"
            + "\n".join(items_txt)
            + '\n\nRespond ONLY with valid JSON: {"hooks": [{"id": 1, "actor": "<confirmed or unknown>", "reactor": "<confirmed or unknown>", "hook": "..."}, ...]}'
        )

        payload = json.dumps({
            "model": self.text_model,
            "prompt": prompt,
            "stream": False,
            "format": "json",
            "keep_alive": "2m",
            "options": {"temperature": 0.15, "num_predict": min(700, 110 * len(moments_batch)), "num_ctx": 4096},
        }).encode("utf-8")

        req = urllib.request.Request(
            f"{self.ollama_url}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw_obj = json.loads(resp.read().decode("utf-8"))

        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")

        hooks_out: List[Optional[str]] = [None] * len(moments_batch)
        roles_out: List[Dict[str, str]] = [{"actor": "unknown", "reactor": "unknown"} for _ in moments_batch]

        txt = (raw_obj.get("response") or "").strip()
        parsed = json.loads(txt) if txt.startswith("{") else {}
        for item in (parsed.get("hooks") or []):
            if not isinstance(item, dict):
                continue
            try:
                idx1 = int(item.get("id", -1)) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= idx1 < len(moments_batch):
                vo = (vis_batch[idx1] or {}).get("visual_observation") or {}
                confirmed = (face_batch[idx1] or {}).get("confirmed_identities") or []
                actor, reactor = sanitize_visual_roles(
                    item.get("actor"),
                    item.get("reactor"),
                    confirmed,
                    visual_obs=vo,
                )
                roles_out[idx1] = {"actor": actor, "reactor": reactor}

                raw_hook = str(item.get("hook") or "")
                if sanitize_fn:
                    raw_hook = sanitize_fn(raw_hook)
                hooks_out[idx1] = clean_and_format_hook(
                    raw_hook,
                    enable_emojis=enable_emojis,
                    visual_obs=vo,
                )
        return hooks_out, roles_out

    def _retry_rejected_hook(
        self,
        moment: Moment,
        visual_obs: Dict[str, Any],
        face_id_info: Dict[str, Any],
        rejected_hook: Optional[str],
        reject_reason: str,
        enable_emojis: bool = True,
        sanitize_fn: Optional[Callable[[str], str]] = None,
        cancel_check=None,
    ) -> Optional[str]:
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")

        confirmed = face_id_info.get("confirmed_identities") or []
        allowed_str = ", ".join(confirmed) if confirmed else "NONE (write completely unnamed hook)"
        vis_event = visual_obs.get("visible_event") or "reaction moment"
        emoji_note = (
            "with 1 emoji from 😭🥀💀👀🔥❤️😂"
            if enable_emojis else
            "with ZERO emojis"
        )
        prompt = (
            "Your previous clip hook was REJECTED by the factual validator.\n"
            f"Rejected Hook: {rejected_hook!r}\n"
            f"Rejection Reason: {reject_reason}\n"
            f"Allowed Creator Names (ONLY): {allowed_str}\n"
            f"Observed Visual Event: {vis_event}\n"
            f"People Count: {visual_obs.get('people_count', '?')}\n"
            f"Transcript Context: {(moment.transcript_segment or '')[:220]}\n\n"
            "REWRITE RULES:\n"
            "- Fix the exact rejection reason above.\n"
            "- Do NOT mention any unverified creator names and NEVER repeat a creator name twice.\n"
            "- Do NOT use 'girls', 'boys', 'guys', 'men', 'women', 'friend', 'girlfriend', 'everyone', or 'everybody'.\n"
            "- Do NOT make unverified 'did that to' or 'caught off guard' claims.\n"
            f"- Write 4-9 words in natural sentence case (NOT Title Case) {emoji_note}. Respond with ONLY the rewritten hook."
        )
        payload = json.dumps({
            "model": self.text_model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "2m",
            "options": {"temperature": 0.1, "num_predict": 45, "num_ctx": 2048},
        }).encode("utf-8")

        try:
            req = urllib.request.Request(
                f"{self.ollama_url}/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            raw_hook = str(raw.get("response") or "")
            if sanitize_fn:
                raw_hook = sanitize_fn(raw_hook)
            return clean_and_format_hook(
                raw_hook,
                enable_emojis=enable_emojis,
                visual_obs=visual_obs,
            )
        except Exception as exc:
            if _is_cancellation_error(exc):
                raise
            logger.warning("Visual hook targeted retry failed: %s", exc)
            return None

    def generate_visual_hooks(
        self,
        moments: List[Moment],
        frame_sources: List[Tuple[str, float, float]],
        pending_indices: List[int],
        creator_detector: Any,
        candidate_names: Optional[List[str]] = None,
        channel_urls: Optional[Dict[str, str]] = None,
        enable_emojis: bool = True,
        audio_peaks: Optional[List[float]] = None,
        temp_frames_dir: Optional[Path] = None,
        sanitize_fn: Optional[Callable[[str], str]] = None,
        progress_callback=None,
        cancel_check=None,
    ) -> Dict[str, Any]:
        """
        Execute sequential visual hook pipeline ONLY for ``pending_indices`` (where
        moment.hook_text is empty and moment.visual_analyzed is False).

        Returns dict:
        - ``vision_available``: bool
        - ``hooks``: Dict[int, str] (only validated hooks resolved safely)
        - ``visual_identities``: Dict[int, List[str]] (confirmed InsightFace IDs per moment)
        - ``visual_interactions``: Dict[int, str] (sanitized actor/reactor strings)
        - ``analyzed_indices``: Set[int] (moments that completed visual analysis)
        - ``confirmed_creators_per_moment``: Dict[int, List[str]] (reusable by fallback _resolve_cohosts_context)
        - ``telemetry``: Dict[str, Any]
        """
        t_start = time.perf_counter()
        result: Dict[str, Any] = {
            "vision_available": False,
            "hooks": {},
            "visual_identities": {},
            "visual_interactions": {},
            "analyzed_indices": set(),
            "confirmed_creators_per_moment": {},
            "telemetry": {
                "pass1_valid": 0,
                "retries_triggered": 0,
                "retry_succeeded": 0,
                "deterministic_fallback_used": 0,
                "gemma_elapsed_s": 0.0,
                "insightface_elapsed_s": 0.0,
                "qwen_elapsed_s": 0.0,
            },
        }
        if not pending_indices:
            result["vision_available"] = True
            return result

        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")

        if not self.is_vision_model_available():
            logger.info("Vision model '%s' unavailable in Ollama; using existing text-only pipeline", self.vision_model)
            return result

        result["vision_available"] = True

        # Step 1: Sample 3-4 keyframes ONCE per pending moment
        if progress_callback:
            progress_callback(0.73, "assembling", f"Sampling keyframes for {len(pending_indices)} clips...")

        sampled_per_pending: List[List[Dict[str, Any]]] = []
        valid_pending_positions: List[int] = []
        for idx in pending_indices:
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            m = moments[idx]
            if (m.hook_text or "").strip() or getattr(m, "visual_analyzed", False):
                continue
            src_path, s_t, e_t = frame_sources[idx]
            frames = sample_moment_frames(
                source_path=src_path,
                start_time=s_t,
                end_time=e_t,
                audio_peaks=audio_peaks,
                output_dir=temp_frames_dir,
                clip_tag=f"m{idx}",
                include_bgr=True,
                cancel_check=cancel_check,
            )
            if frames:
                valid_pending_positions.append(idx)
                sampled_per_pending.append(frames)

        if not valid_pending_positions:
            return result

        # Step 2: Single-pass CPU InsightFace (ZERO duplicate video scans or face inferences)
        t_face0 = time.perf_counter()
        confirmed_lists, spatial_infos = creator_detector.analyze_sampled_frames(
            sampled_per_pending,
            candidate_names=candidate_names,
            channel_urls=channel_urls,
            cancel_check=cancel_check,
        )
        result["telemetry"]["insightface_elapsed_s"] = round(time.perf_counter() - t_face0, 3)

        # Free BGR numpy matrices before loading Ollama vision model into VRAM
        for frames in sampled_per_pending:
            for f in frames:
                f.pop("bgr", None)

        for pos_i, global_idx in enumerate(valid_pending_positions):
            conf_ids = list(confirmed_lists[pos_i])
            result["visual_identities"][global_idx] = conf_ids
            result["confirmed_creators_per_moment"][global_idx] = conf_ids

        # Step 3: Ensure text LLM is UNLOADED before Gemma 3:4b enters 6GB VRAM
        unload_ollama_model(self.text_model, ollama_url=self.ollama_url)

        # Step 4: Strictly TRANSCRIPT-BLIND Gemma 3:4b visual observation pass
        if progress_callback:
            progress_callback(0.74, "assembling", f"Analyzing visual context ({self.vision_model})...")

        analyzer = VisualContextAnalyzer(ollama_url=self.ollama_url, vision_model=self.vision_model)
        vis_results: List[Dict[str, Any]] = []
        t_vis0 = time.perf_counter()
        try:
            for pos_i, frames in enumerate(sampled_per_pending):
                if cancel_check and cancel_check():
                    raise RuntimeError("Job cancelled by user")
                try:
                    vres = analyzer.analyze_frames_blind(
                        frames,
                        keep_alive="1m",
                        num_ctx=2560,
                        cancel_check=cancel_check,
                    )
                except Exception as exc:
                    if _is_cancellation_error(exc):
                        raise
                    logger.warning("Blind Gemma observation failed on clip %d: %s", valid_pending_positions[pos_i], exc)
                    vres = {"success": False, "error": str(exc), "visual_observation": {}}
                vis_results.append(vres)
        finally:
            # Always release Gemma VRAM before Qwen runs
            analyzer.unload()
        result["telemetry"]["gemma_elapsed_s"] = round(time.perf_counter() - t_vis0, 3)

        # Retain only clips where Gemma returned a valid visual observation
        ok_positions = [
            pos_i for pos_i, vres in enumerate(vis_results)
            if vres.get("success") and isinstance(vres.get("visual_observation"), dict)
        ]
        if not ok_positions:
            logger.warning("Visual observation produced no valid outputs; falling back to text-only hooks")
            return result

        # Step 5: Sequential Qwen2.5:7b batched compose + validator + targeted retry + safe fallback
        t_qwen0 = time.perf_counter()
        try:
            for b_start in range(0, len(ok_positions), 4):
                if cancel_check and cancel_check():
                    raise RuntimeError("Job cancelled by user")
                chunk_pos = ok_positions[b_start:b_start + 4]
                chunk_global = [valid_pending_positions[p] for p in chunk_pos]
                chunk_moments = [moments[g] for g in chunk_global]
                chunk_vis = [vis_results[p] for p in chunk_pos]
                chunk_faces = [spatial_infos[p] for p in chunk_pos]

                try:
                    p1_hooks, p1_roles = self._compose_batch(
                        chunk_moments,
                        chunk_vis,
                        chunk_faces,
                        enable_emojis=enable_emojis,
                        sanitize_fn=sanitize_fn,
                        cancel_check=cancel_check,
                    )
                except Exception as exc:
                    if _is_cancellation_error(exc):
                        raise
                    # Mid-pipeline failure guard: preserve any already-approved earlier clips & fail safely here
                    logger.warning("Visual compose batch failed (%s); preserving prior hooks & applying safe fallbacks", exc)
                    p1_hooks = [None] * len(chunk_pos)
                    p1_roles = [{"actor": "unknown", "reactor": "unknown"} for _ in chunk_pos]

                for local_i, global_idx in enumerate(chunk_global):
                    if cancel_check and cancel_check():
                        raise RuntimeError("Job cancelled by user")
                    # Never overwrite an already populated/approved hook
                    if (moments[global_idx].hook_text or "").strip() or global_idx in result["hooks"]:
                        continue

                    vo = (chunk_vis[local_i] or {}).get("visual_observation") or {}
                    fid = chunk_faces[local_i]
                    confirmed = fid.get("confirmed_identities") or []
                    role_info = p1_roles[local_i]
                    cand_hook = p1_hooks[local_i]

                    valid_ok, reject_reason = validate_vision_hook(
                        cand_hook,
                        vo,
                        fid,
                        confirmed,
                    )
                    if valid_ok and cand_hook:
                        result["telemetry"]["pass1_valid"] += 1
                        final_hook = cand_hook
                    else:
                        result["telemetry"]["retries_triggered"] += 1
                        retry_cand = self._retry_rejected_hook(
                            moments[global_idx],
                            vo,
                            fid,
                            cand_hook,
                            reject_reason,
                            enable_emojis=enable_emojis,
                            sanitize_fn=sanitize_fn,
                            cancel_check=cancel_check,
                        )
                        retry_ok, _ = validate_vision_hook(
                            retry_cand,
                            vo,
                            fid,
                            confirmed,
                        )
                        if retry_ok and retry_cand:
                            result["telemetry"]["retry_succeeded"] += 1
                            final_hook = retry_cand
                        else:
                            result["telemetry"]["deterministic_fallback_used"] += 1
                            fb = build_safe_fallback_hook(vo, fid, enable_emojis=enable_emojis)
                            if sanitize_fn:
                                fb = clean_and_format_hook(sanitize_fn(fb), enable_emojis=enable_emojis, visual_obs=vo) or fb
                            fb_ok, _ = validate_vision_hook(fb, vo, fid, confirmed)
                            final_hook = fb if fb_ok else (
                                "Wait for what happens next." if not enable_emojis else "Wait for what happens next 💀"
                            )

                    # Deterministically guarantee sanitized actor != reactor in metadata
                    actor, reactor = sanitize_visual_roles(
                        role_info.get("actor"),
                        role_info.get("reactor"),
                        confirmed,
                        visual_obs=vo,
                    )
                    result["hooks"][global_idx] = final_hook
                    result["visual_interactions"][global_idx] = f"actor={actor}, reactor={reactor}"
                    result["analyzed_indices"].add(global_idx)
        finally:
            unload_ollama_model(self.text_model, ollama_url=self.ollama_url)
            result["telemetry"]["qwen_elapsed_s"] = round(time.perf_counter() - t_qwen0, 3)
            result["telemetry"]["total_elapsed_s"] = round(time.perf_counter() - t_start, 3)

        return result
