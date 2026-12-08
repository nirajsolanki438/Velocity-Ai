"""
Automated test suite for strictly grounded production visual hook generation.
Covers:
- Feature flag isolation (enable_visual_hooks=False preserves text-only behavior)
- InsightFace identity grounding, unknown preservation, and non-overwrite of Moment metadata
- Deterministic actor == reactor role sanitization
- Validator rejection of unsupported names, self-targeting, gender/group/relationship words,
  pronouns, directional claims, and hallucinated gifts
- Punctuation cleanup, profanity masking, and enable_emojis toggle
- Sequential VRAM unloading order (qwen unload -> gemma -> gemma unload -> qwen -> qwen unload)
- Failure handling, targeted retry, deterministic fallback, and mid-pipeline preservation
- Cancellation support across sampling, Gemma, Qwen, and retry
- Once-per-moment execution across Review-Before-Render & Immediate Export (zero duplicate face scans)
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.models.schemas import ClipConfig, ClipJob, Moment, VideoInput, VideoSourceType
from backend.services.clip_assembler import ClipAssembler
from backend.services.creator_detector import CreatorDetector
from backend.services.visual_context import (
    build_safe_fallback_hook,
    clean_and_format_hook,
    validate_vision_hook,
)
from backend.services.visual_hook_composer import VisualHookComposer, sanitize_visual_roles


class _FakeResp:
    def __init__(self, body: dict):
        self._data = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._data


def _make_dummy_video(path: Path, seconds: float = 12.0, fps: int = 10) -> str:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, float(fps), (320, 180))
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    frame[:, :] = (40, 80, 120)
    for i in range(int(seconds * fps)):
        f = frame.copy()
        cv2.putText(f, f"f{i}", (20, 90), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
        writer.write(f)
    writer.release()
    return str(path)


class TestVisualHooksPipeline(unittest.TestCase):
    def test_01_feature_flag_disabled_by_default_preserves_legacy_pipeline(self):
        cfg = ClipConfig()
        self.assertFalse(cfg.enable_visual_hooks)
        self.assertEqual(cfg.visual_hook_model, "gemma3:4b")

        m_def = Moment(
            start_time=0.0,
            end_time=10.0,
            score=0.9,
            category="funny",
            description="Funny moment",
            transcript_segment="Bro what just happened right now",
            participants=["LegacyUser"],
            interaction_summary="actor=LegacyUser, reactor=Other",
        )
        self.assertEqual(m_def.visual_identities, [])
        self.assertIsNone(m_def.visual_interaction_summary)
        self.assertFalse(m_def.visual_analyzed)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            job = ClipJob(
                id="flag01",
                input=VideoInput(
                    source_type=VideoSourceType.LOCAL,
                    file_path="dummy.mp4",
                    clip_config=ClipConfig(enable_visual_hooks=False, enable_hook_banner=True),
                ),
                moments=[m_def],
            )
            with patch("backend.services.clip_assembler.ClipAssembler._generate_visual_hooks_for_moments") as mock_vis:
                with patch.object(assembler.video_processor, "ocr_clip_samples", return_value=[""]):
                    with patch.object(assembler, "_generate_hooks_for_moments", return_value=["LegacyUser was wild 😭"]):
                        with patch.object(assembler, "_create_single_clip", return_value=str(tmp_path / "out" / "c1.mp4")):
                            with patch.object(assembler.video_processor, "probe_video", return_value={"width": 1920, "height": 1080, "duration": 20.0}):
                                job.source_video_path = _make_dummy_video(tmp_path / "dummy.mp4", seconds=12.0)
                                assembler._render_moments(
                                    job,
                                    source_path=job.source_video_path,
                                    transcript=[],
                                    video_info={"width": 1920, "height": 1080, "duration": 20.0},
                                    cached_meta={},
                                )
            mock_vis.assert_not_called()
            self.assertEqual(m_def.hook_text, "LegacyUser was wild 😭")
            self.assertEqual(m_def.participants, ["LegacyUser"])
            self.assertEqual(m_def.interaction_summary, "actor=LegacyUser, reactor=Other")

    def test_02_strict_validator_rejects_unverified_names_self_target_gender_group_and_gift(self):
        vis_solo = {
            "people_count": "1",
            "visible_event": "person sitting inside car looking at camera",
            "left_or_solo_person": "smiling slightly",
            "right_or_other_people": "none",
            "visual_interaction_type": "solo",
            "visual_confidence": "high",
        }
        vis_duo_nogift = {
            "people_count": "2",
            "visible_event": "two people talking around an outdoor table",
            "left_or_solo_person": "person on left smiling",
            "right_or_other_people": "person on right listening",
            "visual_interaction_type": "conversation",
            "visual_confidence": "high",
        }
        vis_duo_gift = {
            "people_count": "2",
            "visible_event": "person holding a shopping bag gift out to another person",
            "left_or_solo_person": "holding bag",
            "right_or_other_people": "smiling",
            "visual_interaction_type": "presenting_or_doing_to",
            "visual_confidence": "high",
        }
        fid_n3on_only = {"confirmed_identities": ["N3on"]}
        fid_none = {"confirmed_identities": []}

        # Reject unverified creator names (Nevaeh not in confirmed_identities)
        ok, reason = validate_vision_hook("N3on surprised Nevaeh with a gift 💀", vis_duo_gift, fid_n3on_only)
        self.assertFalse(ok)
        self.assertIn("unverified_identity", reason)

        # Reject duplicate self-targeting ('N3on ... N3on')
        ok, reason = validate_vision_hook("N3on surprises N3on with a gift ❤️", vis_duo_gift, fid_n3on_only)
        self.assertFalse(ok)
        self.assertIn("duplicate_self_identity", reason)

        # Reject unsupported gender/group/relationship words
        for bad in (
            "N3on shared a joke with the girls 🔥",
            "N3on exchanges with a friend in the room 😂",
            "N3on caught everyone off guard 😭",
            "Wait till the guys see this 💀",
        ):
            ok, reason = validate_vision_hook(bad, vis_duo_nogift, fid_n3on_only)
            self.assertFalse(ok, f"Expected rejection for: {bad}")
            self.assertIn("unsupported_group_or_gender", reason)

        # Reject unsupported female pronouns when only N3on is confirmed
        ok, reason = validate_vision_hook("N3on caught her smiling right there 😂", vis_duo_nogift, fid_n3on_only)
        self.assertFalse(ok)
        self.assertIn("unsupported_gender_pronoun", reason)

        # Reject any gendered pronouns when zero creators are confirmed
        ok, reason = validate_vision_hook("He was not expecting that reaction 💀", vis_solo, fid_none)
        self.assertFalse(ok)
        self.assertIn("unsupported_gender_pronoun", reason)

        # Reject unverified directional claim in solo scene
        ok, reason = validate_vision_hook("N3on reacted to someone right here 😭", vis_solo, fid_n3on_only)
        self.assertFalse(ok)
        self.assertEqual(reason, "unverified_directional_claim")

        # Reject hallucinated gift claim when visual has no bag/gift/box
        ok, reason = validate_vision_hook("N3on's gift reveal right here ❤️", vis_duo_nogift, fid_n3on_only)
        self.assertFalse(ok)
        self.assertEqual(reason, "hallucinated_gift_claim")

        # Approve strictly grounded hooks
        ok, _ = validate_vision_hook("N3on's gift exchange ❤️", vis_duo_gift, fid_n3on_only)
        self.assertTrue(ok)
        ok, _ = validate_vision_hook("Wait for what happens next 💀", vis_duo_nogift, fid_none)
        self.assertTrue(ok)

    def test_03_deterministic_actor_reactor_sanitization_and_punctuation_emoji_cleanup(self):
        vis_duo = {"visual_interaction_type": "presenting_or_doing_to"}
        vis_solo = {"visual_interaction_type": "solo"}

        # actor == reactor deterministically collapsed so reactor='unknown'
        self.assertEqual(sanitize_visual_roles("N3on", "N3on", ["N3on"], vis_duo), ("N3on", "unknown"))
        self.assertEqual(sanitize_visual_roles("Neon", "n3on", ["N3on"], vis_duo), ("N3on", "unknown"))
        # Unconfirmed names downgraded to 'unknown'
        self.assertEqual(sanitize_visual_roles("N3on", "Nevaeh", ["N3on"], vis_duo), ("N3on", "unknown"))
        self.assertEqual(sanitize_visual_roles("Nevaeh", "N3on", ["N3on"], vis_duo), ("unknown", "N3on"))
        # Solo scene forces reactor='unknown'
        self.assertEqual(sanitize_visual_roles("N3on", "Nevaeh", ["N3on", "Nevaeh"], vis_solo), ("N3on", "unknown"))

        # Punctuation cleanup before emojis & disable emoji parity
        self.assertEqual(
            clean_and_format_hook("Two people smell good, 🔥", enable_emojis=True),
            "Two people smell good 🔥",
        )
        self.assertEqual(
            clean_and_format_hook("N3on smiles. 😂", enable_emojis=True),
            "N3on smiles 😂",
        )
        self.assertEqual(
            clean_and_format_hook("dark street background🔥", enable_emojis=True),
            "Dark street background 🔥",
        )
        # Auto-appends mood-matched emoji cleanly when missing & enabled
        formatted = clean_and_format_hook("N3on screams in the car.", enable_emojis=True)
        self.assertEqual(formatted, "N3on screams in the car 😭")
        # Strips all emojis including inside deterministic fallback when enable_emojis=False
        self.assertEqual(
            clean_and_format_hook("Two people smell good, 🔥", enable_emojis=False),
            "Two people smell good.",
        )
        fb_no_emoji = build_safe_fallback_hook(
            {"visible_event": "person holding shopping bag", "visual_interaction_type": "presenting_or_doing_to"},
            {"confirmed_identities": ["N3on"]},
            enable_emojis=False,
        )
        self.assertEqual(fb_no_emoji, "N3on brought out a surprise gift.")

    def test_04_sequential_unload_order_retry_fallback_and_non_overwrite_of_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vid = _make_dummy_video(tmp_path / "vod.mp4", seconds=12.0)

            moments = [
                Moment(
                    start_time=0.0,
                    end_time=5.0,
                    score=0.95,
                    category="funny",
                    description="Clip 1",
                    transcript_segment="Yo look at the girls right there",
                    participants=["ExistingParticipant"],
                    interaction_summary="actor=ExistingA, reactor=ExistingB",
                ),
                Moment(
                    start_time=5.5,
                    end_time=10.5,
                    score=0.9,
                    category="reaction",
                    description="Clip 2",
                    transcript_segment="Wait no way what happened",
                ),
            ]

            call_seq = []

            def fake_urlopen(req, timeout=30):
                url = getattr(req, "full_url", "")
                if url.endswith("/api/tags"):
                    call_seq.append("tags")
                    return _FakeResp({"models": [{"name": "gemma3:4b"}, {"name": "qwen2.5:7b"}]})
                body = json.loads(req.data.decode("utf-8"))
                model = body.get("model")
                if body.get("prompt", "") == "" and body.get("keep_alive") == 0:
                    call_seq.append(f"unload:{model}")
                    return _FakeResp({})
                if "/api/chat" in url:
                    call_seq.append(f"chat:{model}")
                    return _FakeResp({
                        "message": {
                            "content": json.dumps({
                                "scene_setting": "room",
                                "people_count": "2",
                                "visible_event": "two people standing near counter",
                                "left_or_solo_person": "smiling",
                                "right_or_other_people": "reacting",
                                "visual_actor_position": "left",
                                "visual_reactor_position": "right",
                                "visual_interaction_type": "both_reacted",
                                "visual_confidence": "high",
                            })
                        }
                    })
                call_seq.append(f"generate:{model}")
                prompt = body.get("prompt", "")
                if "Rejected Hook" in prompt:
                    # Clip 1 retry succeeds; Clip 2 keeps returning invalid so fallback kicks in
                    if "the girls" in prompt:
                        return _FakeResp({"response": "N3on couldn't stop laughing 😂"})
                    return _FakeResp({"response": "Nevaeh reacted to N3on 😭"})
                return _FakeResp({
                    "response": json.dumps({
                        "hooks": [
                            {"id": 1, "actor": "N3on", "reactor": "N3on", "hook": "N3on joked with the girls 😂"},
                            {"id": 2, "actor": "N3on", "reactor": "Nevaeh", "hook": "N3on surprised Nevaeh right here 💀"},
                        ]
                    })
                })

            cd = CreatorDetector()
            analyze_calls = []

            def fake_analyze_frames(frames_per_clip, candidate_names=None, channel_urls=None, cancel_check=None):
                analyze_calls.append(len(frames_per_clip))
                return [["N3on"] for _ in frames_per_clip], [
                    {"confirmed_identities": ["N3on"], "spatial_summary": {"left": {"identity": "N3on", "confidence": 0.62, "appearances": 2}}, "max_faces_in_frame": 2}
                    for _ in frames_per_clip
                ]

            cd.analyze_sampled_frames = fake_analyze_frames

            composer = VisualHookComposer()
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = composer.generate_visual_hooks(
                    moments=moments,
                    frame_sources=[(vid, 0.0, 5.0), (vid, 5.5, 10.5)],
                    pending_indices=[0, 1],
                    creator_detector=cd,
                    candidate_names=["N3on", "Nevaeh"],
                    enable_emojis=True,
                )

            # Verify single InsightFace scan
            self.assertEqual(analyze_calls, [2])
            # Verify sequential VRAM lifecycle: unload qwen -> gemma -> unload gemma -> qwen -> unload qwen
            self.assertEqual(call_seq[0], "tags")
            self.assertEqual(call_seq[1], "unload:qwen2.5:7b")
            self.assertEqual(call_seq[2:4], ["chat:gemma3:4b", "chat:gemma3:4b"])
            self.assertEqual(call_seq[4], "unload:gemma3:4b")
            self.assertIn("generate:qwen2.5:7b", call_seq[5:])
            self.assertEqual(call_seq[-1], "unload:qwen2.5:7b")

            # Clip 1 repaired via retry; Clip 2 fell back deterministically after invalid retry
            self.assertEqual(res["hooks"][0], "N3on couldn't stop laughing 😂")
            self.assertEqual(res["hooks"][1], "N3on couldn't stop laughing right here 😂")
            self.assertEqual(res["telemetry"]["retries_triggered"], 2)
            self.assertEqual(res["telemetry"]["retry_succeeded"], 1)
            self.assertEqual(res["telemetry"]["deterministic_fallback_used"], 1)
            # Sanitized visual role guarantees actor != reactor
            self.assertEqual(res["visual_interactions"][0], "actor=N3on, reactor=unknown")
            # Pre-existing Moment participants & interaction_summary untouched
            self.assertEqual(moments[0].participants, ["ExistingParticipant"])
            self.assertEqual(moments[0].interaction_summary, "actor=ExistingA, reactor=ExistingB")

    def test_05_mid_pipeline_failure_preserves_approved_hooks_and_avoids_duplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vid = _make_dummy_video(tmp_path / "vod2.mp4", seconds=16.0)
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))

            moments = [
                Moment(start_time=0.0, end_time=3.5, score=0.9, category="a", description="", transcript_segment="Clip 0 words"),
                Moment(start_time=4.0, end_time=7.5, score=0.9, category="b", description="", transcript_segment="Clip 1 words"),
                Moment(start_time=8.0, end_time=11.5, score=0.9, category="c", description="", transcript_segment="Clip 2 words"),
                Moment(start_time=12.0, end_time=15.5, score=0.9, category="d", description="", transcript_segment="Clip 3 words"),
                Moment(start_time=1.0, end_time=4.5, score=0.9, category="e", description="", transcript_segment="Clip 4 failed later"),
            ]
            # Clip 0 already has an approved hook from earlier step -> must NEVER be re-analyzed or overwritten
            moments[0].hook_text = "Pre-approved user hook 🔥"
            moments[0].visual_analyzed = True

            def fake_tags_ok(self_c):
                return True

            call_idx = {"batch": 0}

            def fake_urlopen(req, timeout=30):
                url = getattr(req, "full_url", "")
                if url.endswith("/api/tags"):
                    return _FakeResp({"models": [{"name": "gemma3:4b"}]})
                body = json.loads(req.data.decode("utf-8"))
                if body.get("prompt", "") == "" and body.get("keep_alive") == 0:
                    return _FakeResp({})
                if "/api/chat" in url:
                    return _FakeResp({
                        "message": {
                            "content": json.dumps({
                                "scene_setting": "car",
                                "people_count": "1",
                                "visible_event": "person smiling in car",
                                "left_or_solo_person": "smiling",
                                "right_or_other_people": "none",
                                "visual_actor_position": "center",
                                "visual_reactor_position": "unknown",
                                "visual_interaction_type": "solo",
                                "visual_confidence": "high",
                            })
                        }
                    })
                # Batch 1 succeeds; if later call happens, raise transient network error
                call_idx["batch"] += 1
                if call_idx["batch"] == 1:
                    return _FakeResp({
                        "response": json.dumps({
                            "hooks": [
                                {"id": 1, "actor": "N3on", "reactor": "unknown", "hook": "N3on smiles in the car 😂"},
                                {"id": 2, "actor": "N3on", "reactor": "unknown", "hook": "N3on reacts in the car 👀"},
                                {"id": 3, "actor": "N3on", "reactor": "unknown", "hook": "N3on laughs in the car 😂"},
                                {"id": 4, "actor": "N3on", "reactor": "unknown", "hook": "N3on looks shocked 💀"},
                            ]
                        })
                    })
                raise OSError("Simulated Ollama disconnect mid-pipeline")

            job = ClipJob(
                id="midfail",
                input=VideoInput(
                    source_type=VideoSourceType.LOCAL,
                    file_path=vid,
                    clip_config=ClipConfig(enable_visual_hooks=True, enable_emojis=True),
                ),
                source_video_path=vid,
                moments=moments,
            )

            with patch.object(CreatorDetector, "analyze_sampled_frames", return_value=([["N3on"]] * 4, [{"confirmed_identities": ["N3on"], "spatial_summary": {}}] * 4)) as mock_cd:
                with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                    all_ok, _ = assembler._generate_visual_hooks_for_moments(
                        job=job,
                        moments=moments,
                        frame_sources=[(vid, m.start_time, m.end_time) for m in moments],
                        config=job.input.clip_config,
                        streamer_name="N3on",
                        video_title="Stream",
                        cached_meta={},
                    )

            self.assertTrue(all_ok)
            # Only 4 pending indices (1..4) were sent to InsightFace, NOT moment 0
            self.assertEqual(len(mock_cd.call_args.args[0]), 4)
            # Pre-approved Clip 0 untouched
            self.assertEqual(moments[0].hook_text, "Pre-approved user hook 🔥")
            # Clips 1..4 received validated hooks cleanly
            self.assertEqual(moments[1].hook_text, "N3on smiles in the car 😂")
            self.assertEqual(moments[4].hook_text, "N3on looks shocked 💀")

    def test_06_cancellation_propagates_cleanly_without_fallback_swallowing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vid = _make_dummy_video(tmp_path / "cancel.mp4", seconds=8.0)
            m = Moment(start_time=0.0, end_time=5.0, score=0.9, category="x", description="", transcript_segment="test")

            calls = {"count": 0}

            def cancel_after_one():
                calls["count"] += 1
                return calls["count"] >= 2

            composer = VisualHookComposer()
            with patch.object(composer, "is_vision_model_available", return_value=True):
                with self.assertRaises(RuntimeError) as ctx:
                    composer.generate_visual_hooks(
                        moments=[m],
                        frame_sources=[(vid, 0.0, 5.0)],
                        pending_indices=[0],
                        creator_detector=CreatorDetector(),
                        cancel_check=cancel_after_one,
                    )
            self.assertIn("cancel", str(ctx.exception).lower())

    def test_07_review_before_render_runs_visual_analysis_strictly_once_per_moment(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vid = _make_dummy_video(tmp_path / "review.mp4", seconds=12.0)
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))

            moments = [
                Moment(start_time=0.0, end_time=5.0, score=0.9, category="funny", description="", transcript_segment="First moment here"),
                Moment(start_time=5.5, end_time=11.0, score=0.85, category="funny", description="", transcript_segment="Second moment here"),
            ]
            job = ClipJob(
                id="rev01",
                input=VideoInput(
                    source_type=VideoSourceType.LOCAL,
                    file_path=vid,
                    clip_config=ClipConfig(
                        enable_visual_hooks=True,
                        review_before_render=True,
                        enable_hook_banner=True,
                    ),
                ),
                source_video_path=vid,
                moments=moments,
            )

            composer_calls = {"count": 0}

            def fake_vis_hooks(self_c, *, moments, pending_indices, **kwargs):
                composer_calls["count"] += 1
                hooks = {i: f"Clip {i+1} reaction 😂" for i in pending_indices}
                return {
                    "vision_available": True,
                    "hooks": hooks,
                    "visual_identities": {i: ["N3on"] for i in pending_indices},
                    "visual_interactions": {i: "actor=N3on, reactor=unknown" for i in pending_indices},
                    "analyzed_indices": set(pending_indices),
                    "confirmed_creators_per_moment": {i: ["N3on"] for i in pending_indices},
                    "telemetry": {},
                }

            with patch("backend.services.visual_hook_composer.VisualHookComposer.generate_visual_hooks", autospec=True, side_effect=fake_vis_hooks):
                # Phase 1: prepare_review (generates hooks ONCE during _prepare_pipeline)
                ok1, _ = assembler._generate_visual_hooks_for_moments(
                    job=job,
                    moments=moments,
                    frame_sources=[(vid, m.start_time, m.end_time) for m in moments],
                    config=job.input.clip_config,
                    streamer_name="N3on",
                    video_title="Stream",
                    cached_meta={},
                )
                self.assertTrue(ok1)
                self.assertEqual(composer_calls["count"], 1)
                self.assertTrue(all(m.visual_analyzed for m in moments))

                # Phase 2: render_approved_moments -> _render_moments must NOT re-run visual analysis
                with patch.object(assembler.video_processor, "probe_video", return_value={"width": 320, "height": 180, "duration": 12.0}):
                    with patch.object(assembler, "_create_single_clip", return_value=str(tmp_path / "out" / "r.mp4")):
                        with patch.object(assembler.video_processor, "ocr_clip_samples", return_value=["", ""]):
                            assembler._render_moments(
                                job,
                                source_path=vid,
                                transcript=[],
                                video_info={"width": 320, "height": 180, "duration": 12.0},
                                cached_meta={},
                            )
                self.assertEqual(composer_calls["count"], 1)


if __name__ == "__main__":
    unittest.main()
