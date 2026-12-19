"""Comprehensive automated tests for the VELOCITY AI Automatic pipeline."""
import json
import os
import re
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import cv2

from backend.main import app, health_check
from backend.models.schemas import ClipConfig, ClipJob, LayoutMode, Moment, VideoInput, VideoSourceType
from backend.services.clip_assembler import ClipAssembler
from backend.services.facecam_detector import FacecamDetector
from backend.services.job_store import JobStore
from backend.services.moment_detector import MomentDetector
from backend.services.video_processor import VideoProcessor

FFMPEG = r"D:\V AI\tools\ffmpeg\bin\ffmpeg.exe"
FFPROBE = r"D:\V AI\tools\ffmpeg\bin\ffprobe.exe"
PILOT_FRAMES_DIR = Path(r"D:\V AI\inspection\facecam_guard\pilot_frames")
REAL_SPEECH_WAV = Path(r"D:\V AI\backend\temp\acceptance_real_speech.wav")


def _build_stream_sample_video(out_path: str, num_frames: int = 18, fps: int = 1) -> str:
    """Create a 1920x1080 MP4 from real pilot stream frames + real speech WAV."""
    frames = sorted(PILOT_FRAMES_DIR.glob("*.jpg"))[:num_frames]
    assert len(frames) >= 6, "Need pilot_frames to build stream sample"

    with tempfile.TemporaryDirectory() as tmp:
        list_file = Path(tmp) / "frames.txt"
        lines = []
        for f in frames:
            lines.append(f"file '{str(f).replace(chr(92), '/')}'")
            lines.append(f"duration {1.0 / fps:.4f}")
        lines.append(f"file '{str(frames[-1]).replace(chr(92), '/')}'")
        list_file.write_text("\n".join(lines), encoding="utf-8")

        cmd = [
            FFMPEG, "-y",
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-i", str(REAL_SPEECH_WAV),
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-shortest",
            out_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        assert res.returncode == 0, f"Sample build failed: {res.stderr[-1000:]}"
    return out_path


class TestAutomaticPipeline(unittest.TestCase):
    def test_manual_routes_removed_and_auto_health(self):
        route_paths = {r.path for r in app.routes if hasattr(r, "path")}
        self.assertIn("/api/health", route_paths)
        self.assertIn("/api/jobs", route_paths)
        self.assertNotIn("/api/clips/{job_id}/zip", route_paths)
        self.assertIn("/api/clips/{job_id}/save-all", route_paths)
        self.assertIn("/api/clips/{job_id}/{clip_index}/download", route_paths)
        self.assertIn("/api/clips/{job_id}/discard-unsaved", route_paths)
        self.assertIn("/api/clips/{job_id}/{clip_index}", route_paths)
        self.assertIn("/api/cleanup-unsaved", route_paths)
        self.assertIn("/api/jobs/{job_id}/cancel", route_paths)
        self.assertIn("/api/jobs/{job_id}/render-approved", route_paths)
        self.assertIn("/api/models", route_paths)
        self.assertIn("/api/gameplay-pool", route_paths)
        self.assertIn("/api/gameplay-pool/upload", route_paths)
        self.assertIn("/api/gameplay-dialog/browse", route_paths)
        self.assertFalse(any("/manual" in p for p in route_paths), f"Found manual routes: {route_paths}")

        coro = health_check()
        try:
            coro.send(None)
        except StopIteration as exc:
            body = exc.value
        else:
            self.fail("health_check did not complete synchronously")
        self.assertEqual(body["status"], "healthy")
        self.assertEqual(body["mode"], "automatic")

    def test_job_store_preserves_legacy_manual_jobs_passively(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "job_records.json"
            payload = {
                "version": 1,
                "jobs": [
                    {
                        "id": "auto1234",
                        "status": "completed",
                        "progress": 1.0,
                        "current_step": "completed",
                        "input": {"source_type": "local", "file_path": __file__},
                        "moments": [],
                        "clips": [],
                    }
                ],
                "manual_jobs": [{"id": "legacy_manual_1"}],
            }
            store_path.write_text(json.dumps(payload), encoding="utf-8")
            store = JobStore(store_path)
            loaded = store.load()
            self.assertIn("auto1234", loaded)
            store.save(loaded)
            saved_raw = json.loads(store_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved_raw["manual_jobs"]), 1)
            self.assertEqual(saved_raw["manual_jobs"][0]["id"], "legacy_manual_1")

    def test_facecam_detector_frame_and_bounds(self):
        frame_path = PILOT_FRAMES_DIR / "frame_0000_t0.0s.jpg"
        frame = cv2.imread(str(frame_path))
        self.assertIsNotNone(frame)
        detector = FacecamDetector()
        res = detector.detect_from_frame(frame)
        self.assertIsNotNone(res)
        self.assertTrue(res["success"])
        self.assertGreaterEqual(res["confidence"], 0.5)
        h, w = frame.shape[:2]
        self.assertGreaterEqual(res["x"], 0)
        self.assertGreaterEqual(res["y"], 0)
        self.assertLessEqual(res["x"] + res["w"], w)
        self.assertLessEqual(res["y"] + res["h"], h)
        self.assertEqual(res["w"] % 2, 0)
        self.assertEqual(res["h"] % 2, 0)

    def test_moment_detector_sliding_window_and_clamping(self):
        detector = MomentDetector()
        detector._ollama_unavailable = True
        calm_transcript = [
            {"start": 0.0, "end": 8.0, "text": "Walking down the street in the city right now", "words": []},
            {"start": 8.5, "end": 17.5, "text": "Checking out the map and driving around the block", "words": []},
        ]
        config = ClipConfig(min_duration=15, max_duration=30, target_count=3)
        moments = detector.detect_moments(calm_transcript, {"duration": 20.0}, config)
        self.assertGreaterEqual(len(moments), 1)
        for m in moments:
            self.assertGreaterEqual(m.start_time, 0.0)
            self.assertLessEqual(m.end_time, 20.0)
            self.assertGreaterEqual(m.end_time - m.start_time, 15.0)

        # Verify hallucinated Ollama timestamps are rejected and clamped
        cand = {"start": 40.0, "end": 60.0, "text": "What just happened?!", "score": 0.8, "reasons": ["exclamation"]}
        parsed = detector._parse_ollama_response(
            cand,
            {
                "best_category": "shocking",
                "description": "Wild moment",
                "clip_start": 500.0,
                "clip_end": 900.0,
                "entertainment_value": 9,
            },
            config=config,
            video_duration=100.0,
        )
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed.start_time, 40.0, delta=0.1)
        self.assertAlmostEqual(parsed.end_time, 60.0, delta=0.1)

        # Verify batched Ollama response evaluates all items in 1 call
        detector._ollama_unavailable = False
        batch = [
            {"start": 10.0, "end": 26.0, "text": "No way bro!", "score": 0.7, "reasons": ["exclamation"]},
            {"start": 40.0, "end": 58.0, "text": "Haha hilarious!", "score": 0.8, "reasons": ["laughter"]},
        ]
        calls = []

        def fake_query(prompt, num_predict=200):
            calls.append(num_predict)
            return {
                "moments": [
                    {"index": 0, "best_category": "exciting", "description": "Shock", "clip_start": 10.0, "clip_end": 26.0, "entertainment_value": 8},
                    {"index": 1, "best_category": "funny", "description": "Laugh", "clip_start": 40.0, "clip_end": 58.0, "entertainment_value": 9},
                ]
            }

        detector._query_ollama = fake_query
        batched = detector._analyze_batch(batch, calm_transcript, config=config, video_duration=100.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(batched), 2)
        self.assertEqual(batched[0].category, "exciting")
        self.assertEqual(batched[1].category, "funny")

        # Verify short <min_duration reactions expand toward [min_duration, max_duration] midpoint
        short_cand = {"start": 100.0, "end": 106.0, "text": "Oh my god no way!", "score": 0.9, "reasons": ["exclamation"]}
        wide_cfg = ClipConfig(min_duration=15, max_duration=45, target_count=3)
        expanded = detector._create_fallback_moment(short_cand, config=wide_cfg, video_duration=300.0)
        self.assertIsNotNone(expanded)
        self.assertGreaterEqual(expanded.end_time - expanded.start_time, 25.0)
        self.assertLessEqual(expanded.end_time - expanded.start_time, 45.0)

        # Verify 9-14s reactions stay tight (~17-20s) even when max_duration=60 (no forced 45-60s bloat)
        tight_cfg = ClipConfig(min_duration=15, max_duration=60, target_count=3)
        tight_cand = {"start": 100.0, "end": 111.0, "text": "Wait what just happened?!", "score": 0.9, "reasons": ["exclamation"]}
        tight_m = detector._create_fallback_moment(tight_cand, config=tight_cfg, video_duration=300.0)
        self.assertIsNotNone(tight_m)
        self.assertGreaterEqual(tight_m.end_time - tight_m.start_time, 15.0)
        self.assertLessEqual(tight_m.end_time - tight_m.start_time, 22.0)

        # Verify quality floor skips boring <0.55 filler when genuine strong moments exist
        mixed_moments = [
            Moment(start_time=10.0, end_time=30.0, score=0.85, category="funny", description="Strong", transcript_segment="Hahaha no way"),
            Moment(start_time=50.0, end_time=70.0, score=0.72, category="exciting", description="Hype", transcript_segment="Oh my god clutch"),
            Moment(start_time=90.0, end_time=110.0, score=0.35, category="discussion", description="Boring filler", transcript_segment="Checking map"),
        ]
        ranked = detector._rank_and_filter(mixed_moments, ClipConfig(min_duration=15, max_duration=30, target_count=5))
        self.assertEqual(len(ranked), 2)
        self.assertTrue(all(m.score >= 0.55 for m in ranked))

        # When strong (>=0.55) count is below target_count, moderate >=0.45 moments fill remaining slots cleanly
        moderate_mix = mixed_moments + [
            Moment(start_time=140.0, end_time=165.0, score=0.50, category="funny", description="Good banter", transcript_segment="That was actually clean"),
        ]
        ranked_topup = detector._rank_and_filter(moderate_mix, ClipConfig(min_duration=15, max_duration=30, target_count=5))
        self.assertEqual(len(ranked_topup), 3)

    def test_ass_subtitle_alpha_and_escaping(self):
        with tempfile.TemporaryDirectory() as tmp:
            assembler = ClipAssembler(output_dir=tmp, temp_dir=tmp)
            cfg = ClipConfig(enable_subtitles=True, subtitle_bg_opacity=0.8, subtitle_style="box")
            segs = [
                {
                    "start": 0.5,
                    "end": 3.0,
                    "text": "Hello {world}",
                    "words": [
                        {"word": "Hello", "start": 0.5, "end": 1.2},
                        {"word": "{world}.", "start": 1.3, "end": 2.8},
                    ],
                }
            ]
            ass_path = assembler._write_ass_sentences(segs, "testjob", 0, config=cfg)
            content = Path(ass_path).read_text(encoding="utf-8")
            # opacity 0.8 -> ASS alpha = 0.2 * 255 = 51 = 0x33
            self.assertIn("&H33000000", content)
            self.assertIn("HELLO \\{WORLD\\}", content)
            self.assertNotIn("\\{WORLD\\}.", content)

            pop_cfg = ClipConfig(enable_subtitles=True, subtitle_style="word_pop")
            pop_segs = [
                {
                    "start": 0.5,
                    "end": 3.0,
                    "text": '"One," two, three four "{world}."',
                    "words": [
                        {"word": '"One,"', "start": 0.5, "end": 0.8},
                        {"word": "two,", "start": 0.8, "end": 1.1},
                        {"word": "three", "start": 1.1, "end": 1.4},
                        {"word": "four", "start": 1.4, "end": 1.7},
                        {"word": '"{world}."', "start": 1.7, "end": 2.4},
                    ],
                }
            ]
            pop_path = assembler._write_ass_sentences(pop_segs, "testjob_pop", 0, config=pop_cfg)
            pop_content = Path(pop_path).read_text(encoding="utf-8")
            dialogue_lines = [ln for ln in pop_content.splitlines() if ln.startswith("Dialogue:")]
            self.assertEqual(len(dialogue_lines), 5)
            self.assertIn("\\fscx75\\fscy75", pop_content)
            self.assertIn("\\c&H0015CCFA&", dialogue_lines[0])
            self.assertIn("ONE", dialogue_lines[0])
            self.assertIn("TWO", dialogue_lines[0])
            self.assertIn("THREE", dialogue_lines[0])
            self.assertIn("FOUR", dialogue_lines[3])
            self.assertIn("\\{WORLD\\}", dialogue_lines[4])
            text_fields = "\n".join(re.sub(r"\{\\[^}]*\}", "", ln.split(",,")[-1]) for ln in dialogue_lines)
            for ch in (',', '.', '"'):
                self.assertNotIn(ch, text_fields)

            # Ensure zero-duration Whisper word alignments (e.g. start == end) are preserved without overlap
            raw_transcript = [
                {
                    "start": 10.0,
                    "end": 12.0,
                    "text": "Oh, got work.",
                    "words": [
                        {"word": "Oh,", "start": 10.0, "end": 10.0},
                        {"word": "got", "start": 10.5, "end": 10.5},
                        {"word": "work.", "start": 10.8, "end": 11.4},
                    ],
                }
            ]
            clipped = assembler._get_caption_segments(raw_transcript, 9.5, 13.0)
            self.assertEqual([w["word"] for w in clipped[0]["words"]], ["Oh,", "got", "work."])

            # Verify sensitive words are censored cleanly (e.g. fuck -> f***) without breaking normal words
            self.assertEqual(
                ClipAssembler._censor_sensitive_words("Fuck, this class cockpit shit is fucking wild!"),
                "F***, this class cockpit s*** is f****** wild!",
            )
            swearing_transcript = [
                {
                    "start": 1.0,
                    "end": 3.5,
                    "text": "What the fuck, bitch!",
                    "words": [
                        {"word": "What", "start": 1.0, "end": 1.3},
                        {"word": "the", "start": 1.3, "end": 1.5},
                        {"word": "fuck,", "start": 1.5, "end": 2.0},
                        {"word": "bitch!", "start": 2.0, "end": 2.6},
                    ],
                }
            ]
            censored_segs = assembler._get_caption_segments(swearing_transcript, 0.0, 5.0)
            self.assertEqual([w["word"] for w in censored_segs[0]["words"]], ["What", "the", "f***,", "b****!"])
            self.assertEqual(censored_segs[0]["text"], "What the f***, b****!")
            censored_pop = Path(assembler._write_ass_sentences(censored_segs, "testjob_censor", 0, config=pop_cfg)).read_text(encoding="utf-8")
            plain_pop = re.sub(r"\{[^}]*\}", "", censored_pop)
            self.assertIn("WHAT THE F***", plain_pop)
            self.assertIn("B****", plain_pop)
            self.assertNotIn("fuck", censored_pop.lower())
            self.assertNotIn("bitch", censored_pop.lower())
            self.assertEqual(
                ClipAssembler._clean_hook_text("**What the f*** just happened**", enable_emojis=False),
                "What just happened.",
            )
            self.assertEqual(
                ClipAssembler._clean_hook_text("Fuck, this is fucking insane!", enable_emojis=False),
                "This is insane!",
            )

    def test_end_to_end_automatic_export_split50_and_subtitles(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample_vod = str(tmp_path / "stream_sample.mp4")
            _build_stream_sample_video(sample_vod, num_frames=18, fps=1)

            out_dir = tmp_path / "output"
            work_tmp = tmp_path / "work"
            assembler = ClipAssembler(output_dir=str(out_dir), temp_dir=str(work_tmp))

            # Pre-seed a realistic transcript or let Whisper transcribe real audio
            # Here we let real Whisper CUDA transcribe the 18s real speech audio end-to-end!
            config = ClipConfig(
                min_duration=15,
                max_duration=20,
                target_count=1,
                enable_hook_banner=True,
                enable_emojis=True,
                enable_facecam=True,
                layout_mode=LayoutMode.SPLIT_50,
                enable_subtitles=True,
                subtitle_style="box",
            )
            job = ClipJob(
                id="e2etest1",
                input=VideoInput(source_type=VideoSourceType.LOCAL, file_path=sample_vod, clip_config=config),
                source_video_path=sample_vod,
            )

            clips = assembler.assemble_clips(job)
            self.assertEqual(len(clips), 1)
            clip_file = Path(clips[0])
            self.assertTrue(clip_file.exists())
            self.assertGreater(clip_file.stat().st_size, 100_000)

            # Verify ZIP archive is NOT created (ZIP disabled to avoid double storage)
            zip_file = out_dir / "e2etest1_all_clips.zip"
            self.assertFalse(zip_file.exists())

            # Verify ffprobe stream specs
            vp = VideoProcessor()
            info = vp.probe_video(str(clip_file))
            self.assertEqual(info["width"], 1080)
            self.assertEqual(info["height"], 1920)
            self.assertGreaterEqual(info["duration"], 15.0)
            self.assertLessEqual(info["duration"], 20.5)
            self.assertEqual(info["codec"], "h264")

            # Verify audio stream exists
            aud = subprocess.run(
                [FFPROBE, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(clip_file)],
                capture_output=True, text=True,
            )
            self.assertEqual(aud.stdout.strip(), "aac")

            # Verify no leaked temp hook_*.* files in backend/temp
            leaked = list(Path(r"D:\V AI\backend\temp").glob("hook_*.*"))
            self.assertEqual(leaked, [])

    def test_kick_custom_gameplay_split50_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            kick_streamer = str(tmp_path / "kick_streamer.mp4")
            _build_stream_sample_video(kick_streamer, num_frames=18, fps=1)

            # Create 2 short random gameplay clips (e.g. 6s color/testsrc2) in a gameplay folder
            gp_dir = tmp_path / "gameplay_pool"
            gp_dir.mkdir(parents=True, exist_ok=True)
            for idx, src_expr in enumerate(("testsrc2=s=1280x720:r=30:d=6", "smptebars=s=1280x720:r=30:d=22")):
                gp_file = gp_dir / f"gp_{idx+1}.mp4"
                subprocess.run(
                    [
                        FFMPEG, "-y", "-f", "lavfi", "-i", src_expr,
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                        str(gp_file),
                    ],
                    check=True, capture_output=True,
                )

            out_dir = tmp_path / "output"
            work_tmp = tmp_path / "work"
            assembler = ClipAssembler(output_dir=str(out_dir), temp_dir=str(work_tmp))

            config = ClipConfig(
                min_duration=15,
                max_duration=18,
                target_count=1,
                enable_hook_banner=True,
                enable_emojis=False,
                enable_custom_gameplay=True,
                kick_full_frame_streamer=True,
                gameplay_folder=str(gp_dir),
                layout_mode=LayoutMode.SPLIT_50,
                enable_subtitles=False,
            )
            job = ClipJob(
                id="kicktest1",
                input=VideoInput(source_type=VideoSourceType.LOCAL, file_path=kick_streamer, clip_config=config),
                source_video_path=kick_streamer,
            )

            clips = assembler.assemble_clips(job)
            self.assertEqual(len(clips), 1)
            clip_file = Path(clips[0])
            self.assertTrue(clip_file.exists())

            vp = VideoProcessor()
            info = vp.probe_video(str(clip_file))
            self.assertEqual(info["width"], 1080)
            self.assertEqual(info["height"], 1920)
            self.assertGreaterEqual(info["duration"], 15.0)
            self.assertEqual(info["codec"], "h264")

            # Save inspection frames to scratch so we can inspect them visually
            vis_dir = Path(r"C:\Users\NIRAJ SOLANKI\.gemini\antigravity\brain\7bbba38a-acd8-4203-bce7-b4f80a38a8fc\scratch\kick_mode_check")
            vis_dir.mkdir(parents=True, exist_ok=True)
            for t in (1.5, 12.0):
                subprocess.run(
                    [FFMPEG, "-y", "-ss", str(t), "-i", str(clip_file), "-frames:v", "1", str(vis_dir / f"kick_t{t}.png")],
                    check=True, capture_output=True,
                )

            # Verify Kick source_type with enable_custom_gameplay=False uses streamer's own gameplay (no pool required)
            cfg_stream_gp = ClipConfig(
                min_duration=15,
                max_duration=18,
                target_count=1,
                enable_facecam=True,
                enable_custom_gameplay=False,
                layout_mode=LayoutMode.SPLIT_50,
            )
            job_stream_gp = ClipJob(
                id="kickown1",
                input=VideoInput(source_type=VideoSourceType.KICK, file_path=kick_streamer, clip_config=cfg_stream_gp),
                source_video_path=kick_streamer,
            )
            own_clips = assembler.assemble_clips(job_stream_gp)
            self.assertEqual(len(own_clips), 1)
            self.assertTrue(Path(own_clips[0]).exists())

            # Verify non-overlapping random slicing across 1 single long footage file (and file-path resolution)
            single_long_cfg = ClipConfig(enable_custom_gameplay=True, gameplay_folder=str(gp_dir / "gp_1.mp4"))
            resolved_single = ClipAssembler._resolve_gameplay_pool(single_long_cfg)
            self.assertEqual(len(resolved_single), 1)
            used_ranges = []
            picks = [ClipAssembler._pick_non_overlapping_start(200.0, 30.0, used_ranges) for _ in range(5)]
            self.assertEqual(len(picks), 5)
            for i in range(len(used_ranges)):
                for j in range(i + 1, len(used_ranges)):
                    s1, e1 = used_ranges[i]
                    s2, e2 = used_ranges[j]
                    self.assertTrue(e1 <= s2 + 1e-6 or e2 <= s1 + 1e-6, f"Overlapping gameplay slices: {used_ranges}")

    def test_media_cache_and_sentence_splitter(self):
        from backend.services.media_cache import MediaCache, canonical_url_key
        from backend.services.transcriber import Transcriber

        self.assertEqual(
            canonical_url_key("https://youtu.be/zqb_bIRIAVI?si=abc123"),
            "yt_zqb_bIRIAVI",
        )
        self.assertEqual(
            canonical_url_key("https://www.youtube.com/watch?v=zqb_bIRIAVI&t=12s"),
            "yt_zqb_bIRIAVI",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = MediaCache(tmp_path / "cache")
            src = tmp_path / "sample.mp4"
            src.write_bytes(b"0" * 4096)
            cached = cache.put_cached_video("yt_zqb_bIRIAVI", str(src))
            self.assertIsNotNone(cached)
            self.assertEqual(cache.get_cached_video("yt_zqb_bIRIAVI"), cached)

            cache.save_transcript("yt_zqb_bIRIAVI", [{"start": 0.0, "end": 1.0, "text": "Hi.", "words": []}])
            self.assertEqual(len(cache.load_transcript("yt_zqb_bIRIAVI")), 1)

        split = Transcriber._split_segment_into_sentences(
            0.0, 5.0, "Wait what? Oh no!",
            [
                {"word": " Wait", "start": 0.0, "end": 0.4, "probability": 0.9},
                {"word": " what?", "start": 0.4, "end": 0.9, "probability": 0.9},
                {"word": " Oh", "start": 1.0, "end": 1.3, "probability": 0.9},
                {"word": " no!", "start": 1.3, "end": 1.8, "probability": 0.9},
            ],
        )
        self.assertEqual(len(split), 2)
        self.assertEqual(split[0]["text"], "Wait what?")
        self.assertEqual(split[1]["text"], "Oh no!")

    def test_sparse_keyframe_audio_video_sync(self):
        import numpy as np
        import wave

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_av = str(tmp_path / "sparse_gop_av.mp4")
            out_av = str(tmp_path / "cut_av.mp4")
            out_wav = str(tmp_path / "cut_audio.wav")
            src_noaud = str(tmp_path / "video_only.mp4")
            out_noaud = str(tmp_path / "cut_noaud.mp4")

            build_cmd = [
                FFMPEG, "-y",
                "-f", "lavfi", "-i", "color=c=black:s=640x360:r=30:d=12,drawbox=color=white:t=fill:enable='between(t,6.0,6.25)'",
                "-f", "lavfi", "-i", "aevalsrc='if(between(t,6.0,6.25),0.8*sin(2*PI*1000*t),0)':s=48000:d=12",
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "120", "-keyint_min", "120", "-sc_threshold", "0",
                "-pix_fmt", "yuv420p", "-c:a", "aac", src_av,
            ]
            res = subprocess.run(build_cmd, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr[-1000:])

            vp = VideoProcessor()
            cfg = ClipConfig(min_duration=15, max_duration=15, target_count=1, layout_mode=LayoutMode.BACKGROUND_FILL, enable_hook_banner=False)
            # Cut mid-GOP (between 4.0s and 8.0s keyframes): flash & beep must both appear at ~0.80s
            ok = vp.cut_video(src_av, out_av, 5.20, 9.00, cfg)
            self.assertTrue(ok)

            cap = cv2.VideoCapture(out_av)
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            flash_time = None
            frame_idx = 0
            while True:
                ret, frame = cap.read()
                if not ret:
                    break
                if frame.mean() > 120.0:
                    flash_time = frame_idx / fps
                    break
                frame_idx += 1
            cap.release()
            self.assertIsNotNone(flash_time, "White flash frame missing from mid-GOP cut!")

            wav_res = subprocess.run([FFMPEG, "-y", "-i", out_av, "-ac", "1", "-ar", "48000", out_wav], capture_output=True, text=True)
            self.assertEqual(wav_res.returncode, 0, wav_res.stderr[-1000:])
            with wave.open(out_wav, "rb") as wf:
                samples = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
                rate = wf.getframerate()
            beep_indices = np.flatnonzero(np.abs(samples) > 4000)
            self.assertGreater(len(beep_indices), 0, "Audio beep missing from mid-GOP cut!")
            beep_time = float(beep_indices[0]) / float(rate)

            self.assertAlmostEqual(flash_time, 0.80, delta=0.10)
            self.assertAlmostEqual(beep_time, 0.80, delta=0.10)
            self.assertLessEqual(abs(flash_time - beep_time), 0.08, f"A/V out of sync: video={flash_time:.3f}s audio={beep_time:.3f}s")

            # Also verify video-only source without audio cuts cleanly
            subprocess.run([FFMPEG, "-y", "-i", src_av, "-an", "-c:v", "copy", src_noaud], check=True, capture_output=True)
            self.assertTrue(vp.cut_video(src_noaud, out_noaud, 5.20, 9.00, cfg))
            self.assertTrue(Path(out_noaud).exists())

    def test_custom_output_dir_and_batch_export(self):
        from backend.main import (
            app,
            discard_unsaved_clips,
            download_single_clip,
            jobs,
            jobs_lock,
            persist_job_records,
            restore_job_records,
            save_all_clips_to_folder,
        )

        def run_sync(coro):
            try:
                coro.send(None)
            except StopIteration as exc:
                return exc.value
            self.fail("Coroutine did not complete synchronously")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            default_out = tmp_path / "default_out"
            custom_out = tmp_path / "custom_out"
            batch_copy_dir = tmp_path / "batch_dest"
            sample_vod = str(tmp_path / "vod.mp4")
            subprocess.run([
                FFMPEG, "-y", "-f", "lavfi", "-i", "color=c=blue:s=640x360:r=30:d=16",
                "-f", "lavfi", "-t", "16", "-i", "anullsrc=r=48000:cl=stereo",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                sample_vod,
            ], check=True, capture_output=True)

            assembler = ClipAssembler(output_dir=str(default_out), temp_dir=str(tmp_path / "tmp"))
            cfg = ClipConfig(
                min_duration=15,
                max_duration=15,
                target_count=2,
                layout_mode=LayoutMode.BACKGROUND_FILL,
                enable_hook_banner=False,
                output_dir=str(custom_out),
            )
            custom_job = ClipJob(
                id="outtest1",
                input=VideoInput(source_type=VideoSourceType.LOCAL, file_path=sample_vod, clip_config=cfg),
                source_video_path=sample_vod,
                video_duration=16.0,
            )
            from backend.models.schemas import Moment
            m1 = Moment(start_time=0.0, end_time=15.0, score=0.9, category="funny", description="Keep", transcript_segment="Hello")
            m2 = Moment(start_time=0.5, end_time=15.5, score=0.8, category="hype", description="Discard", transcript_segment="World")
            custom_job.moments = [m1, m2]
            staged_1 = assembler._create_single_clip(custom_job, m1, 0, sample_vod, [], src_info={"width": 640, "height": 360, "fps": 30.0, "duration": 16.0, "has_audio": True})
            staged_2 = assembler._create_single_clip(custom_job, m2, 1, sample_vod, [], src_info={"width": 640, "height": 360, "fps": 30.0, "duration": 16.0, "has_audio": True})
            self.assertIsNotNone(staged_1)
            self.assertIsNotNone(staged_2)
            self.assertEqual(Path(staged_1).parent.parent.name, "staged")
            self.assertFalse(custom_out.exists(), "Clips should stay staged and not export before download")

            custom_job.clips = [staged_1, staged_2]
            restore_job_records()
            with jobs_lock:
                jobs[custom_job.id] = custom_job
            try:
                # Download clip 0 only -> exports to custom_out and removes staged_1
                dl_res = run_sync(download_single_clip(custom_job.id, 0, None))
                exported_1 = Path(dl_res["path"])
                self.assertEqual(exported_1.parent.resolve(), custom_out.resolve())
                self.assertTrue(exported_1.exists())
                self.assertFalse(Path(staged_1).exists())
                self.assertTrue(Path(staged_2).exists())

                # Discard unsaved -> deletes staged_2 while keeping downloaded clip 0 safe
                disc_res = run_sync(discard_unsaved_clips(custom_job.id))
                self.assertEqual(disc_res["removed"], 1)
                self.assertFalse(Path(staged_2).exists())
                self.assertTrue(exported_1.exists())
                self.assertEqual(len(disc_res["clips"]), 1)

                # Save all remaining downloaded clips into another picked folder
                saved_res = run_sync(save_all_clips_to_folder(custom_job.id, str(batch_copy_dir)))
                self.assertEqual(saved_res["count"], 1)
                self.assertTrue((batch_copy_dir / exported_1.name).exists())

                # Verify ZIP route was removed
                route_paths = {r.path for r in app.routes}
                self.assertNotIn("/api/clips/{job_id}/zip", route_paths)
            finally:
                with jobs_lock:
                    jobs.pop(custom_job.id, None)
                persist_job_records()

    def test_review_mode_quality_loudnorm_and_topic_focus(self):
        from backend.main import cancel_job, jobs, jobs_lock, list_ollama_models, persist_job_records, restore_job_records
        from backend.models.schemas import JobStatus

        def run_sync(coro):
            try:
                coro.send(None)
            except StopIteration as exc:
                return exc.value
            self.fail("Coroutine did not complete synchronously")

        models_res = run_sync(list_ollama_models())
        self.assertIn("models", models_res)
        self.assertGreater(len(models_res["models"]), 0)

        # Verify topic_focus boosts matching candidates
        det = MomentDetector()
        det._ollama_unavailable = True
        transcript = [
            {"start": 0.0, "end": 5.0, "text": "walking around map casually", "words": []},
            {"start": 6.0, "end": 12.0, "text": "insane penta headshot clutch right now", "words": []},
        ]
        cfg_focus = ClipConfig(min_duration=15, max_duration=20, target_count=1, topic_focus="headshot")
        cands = det._find_candidates(transcript, {"duration": 20.0}, cfg_focus)
        self.assertTrue(any("topic_focus" in c["reasons"] for c in cands))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample_vod = str(tmp_path / "vod_review.mp4")
            subprocess.run([
                FFMPEG, "-y", "-f", "lavfi", "-i", "color=c=navy:s=640x360:r=30:d=18",
                "-f", "lavfi", "-t", "18", "-i", "sine=frequency=440:sample_rate=48000",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                sample_vod,
            ], check=True, capture_output=True)

            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            t_file = tmp_path / "tmp" / "rev1_transcript.json"
            t_file.parent.mkdir(parents=True, exist_ok=True)
            t_file.write_text(json.dumps([
                {"start": 0.0, "end": 8.0, "text": "What a crazy headshot clutch moment!", "words": []},
                {"start": 9.0, "end": 17.0, "text": "Talking normally about settings.", "words": []},
            ]), encoding="utf-8")

            cfg_rev = ClipConfig(
                min_duration=15,
                max_duration=20,
                target_count=2,
                layout_mode=LayoutMode.BACKGROUND_FILL,
                enable_hook_banner=True,
                enable_emojis=False,
                review_before_render=True,
                normalize_audio=True,
                render_quality="high",
                color_pop=True,
                topic_focus="headshot",
            )
            rev_job = ClipJob(
                id="rev1",
                input=VideoInput(source_type=VideoSourceType.LOCAL, file_path=sample_vod, clip_config=cfg_rev),
                source_video_path=sample_vod,
            )
            moments = assembler.prepare_review(rev_job)
            self.assertGreaterEqual(len(moments), 1)
            self.assertFalse(any((tmp_path / "tmp" / "staged").glob("**/*.mp4")), "Review prep must not render MP4s yet")

            # Keep only 1 approved moment with edited hook_text and render
            approved = moments[0].model_copy(update={"start_time": 0.0, "end_time": 15.0, "hook_text": "Edited custom hook headline!"})
            rev_job.moments = [approved]
            rendered = assembler.render_approved_moments(rev_job)
            self.assertEqual(len(rendered), 1)
            self.assertTrue(Path(rendered[0]).exists())

            # Test cancel route cleanly sets CANCELLED
            restore_job_records()
            cancel_job_obj = ClipJob(
                id="can1",
                status=JobStatus.TRANSCRIBING,
                progress=0.3,
                input=VideoInput(source_type=VideoSourceType.LOCAL, file_path=sample_vod, clip_config=cfg_rev),
            )
            with jobs_lock:
                jobs[cancel_job_obj.id] = cancel_job_obj
            try:
                res = run_sync(cancel_job(cancel_job_obj.id))
                self.assertEqual(res["job_id"], "can1")
                self.assertEqual(jobs["can1"].status, JobStatus.CANCELLED)
            finally:
                with jobs_lock:
                    jobs.pop("can1", None)
                persist_job_records()

    def test_09_audio_peaks_karaoke_dark_hook_and_section_range(self):
        """Verify audio spike detection, karaoke word_pop ASS, dark hook theme, and range cache keys."""
        assembler_cls = ClipAssembler
        self.assertEqual(assembler_cls._hex_to_ass_color("#FACC15"), "&H0015CCFA&")
        self.assertEqual(assembler_cls._hex_to_ass_color("#38BDF8"), "&H00F8BD38&")
        self.assertEqual(assembler_cls._hex_to_ass_color("invalid"), "&H0015CCFA&")

        base_job = ClipJob(
            id="ck_base",
            input=VideoInput(
                source_type=VideoSourceType.YOUTUBE,
                url="https://youtube.com/watch?v=xyz123",
                clip_config=ClipConfig(),
            ),
        )
        range_job = ClipJob(
            id="ck_range",
            input=VideoInput(
                source_type=VideoSourceType.YOUTUBE,
                url="https://youtube.com/watch?v=xyz123",
                clip_config=ClipConfig(clip_range_start=60.0, clip_range_end=120.0),
            ),
        )
        base_key = assembler_cls._source_cache_key(base_job, "")
        range_key = assembler_cls._source_cache_key(range_job, "")
        self.assertNotEqual(base_key, range_key)
        self.assertIn("_r_60.0_120.0", range_key)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scream_vod = str(tmp_path / "scream_vod.mp4")
            subprocess.run(
                [
                    FFMPEG,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=navy:s=640x360:r=30:d=24",
                    "-f",
                    "lavfi",
                    "-t",
                    "24",
                    "-i",
                    "aevalsrc=if(between(t\\,11\\,14)\\,0.92*sin(2*PI*880*t)\\,0.03*sin(2*PI*220*t)):s=48000",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-shortest",
                    scream_vod,
                ],
                check=True,
                capture_output=True,
            )

            det = MomentDetector()
            det._ollama_unavailable = True
            peaks = det._detect_audio_peaks(scream_vod, start_offset=5.0, end_offset=23.0)
            self.assertTrue(any(10.0 <= p <= 15.5 for p in peaks), f"Expected spike around 11-14s, got {peaks}")

            quiet_transcript = [
                {
                    "start": 6.0,
                    "end": 18.0,
                    "text": "quiet gameplay moment right here",
                    "words": [
                        {"word": "quiet", "start": 6.2, "end": 6.7},
                        {"word": "gameplay", "start": 6.8, "end": 7.5},
                        {"word": "moment", "start": 7.6, "end": 8.2},
                    ],
                },
            ]
            cfg_peak = ClipConfig(
                min_duration=15,
                max_duration=18,
                target_count=2,
                clip_range_start=5.0,
                clip_range_end=23.0,
            )
            cands = det._find_candidates(
                quiet_transcript,
                {"duration": 24.0},
                cfg_peak,
                audio_peaks=peaks,
                scan_start=5.0,
                scan_end=23.0,
            )
            self.assertTrue(any("audio_peak" in c["reasons"] for c in cands))
            for cand in cands:
                self.assertGreaterEqual(cand["start"], 5.0)
                self.assertLessEqual(cand["end"], 23.0)

            from backend.models.schemas import Moment

            t_kar = tmp_path / "tmp" / "kar1_transcript.json"
            t_kar.parent.mkdir(parents=True, exist_ok=True)
            t_kar.write_text(
                json.dumps(
                    [
                        {
                            "start": 6.0,
                            "end": 12.0,
                            "text": "quiet gameplay moment",
                            "words": [
                                {"word": "quiet", "start": 6.0, "end": 6.8},
                                {"word": "gameplay", "start": 6.9, "end": 7.8},
                                {"word": "moment", "start": 7.9, "end": 8.8},
                            ],
                        }
                    ]
                ),
                encoding="utf-8",
            )

            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            cfg_karaoke = ClipConfig(
                min_duration=15,
                max_duration=18,
                target_count=1,
                layout_mode=LayoutMode.BACKGROUND_FILL,
                enable_hook_banner=True,
                enable_emojis=False,
                hook_theme="dark",
                enable_subtitles=True,
                subtitle_style="word_pop",
                subtitle_highlight_color="#38BDF8",
                render_quality="fast",
            )
            moment = Moment(
                start_time=5.0,
                end_time=20.0,
                score=0.92,
                category="reaction",
                description="Scream clutch audio spike",
                transcript_segment="quiet gameplay moment",
                hook_text="UNBELIEVABLE SCREAM CLUTCH!",
            )
            job_k = ClipJob(
                id="kar1",
                input=VideoInput(source_type=VideoSourceType.LOCAL, file_path=scream_vod, clip_config=cfg_karaoke),
                source_video_path=scream_vod,
                moments=[moment],
            )
            rendered = assembler.render_approved_moments(job_k)
            self.assertEqual(len(rendered), 1)
            self.assertTrue(Path(rendered[0]).exists())

            caption_segs = assembler._get_caption_segments(
                json.loads(t_kar.read_text(encoding="utf-8")),
                moment.start_time,
                moment.end_time,
            )
            ass_path = assembler._write_ass_sentences(caption_segs, "kar_sub_check", 0, config=cfg_karaoke)
            ass_content = Path(ass_path).read_text(encoding="utf-8")
            self.assertIn(r"\c&H00F8BD38&", ass_content)
            dialogue_lines = [ln for ln in ass_content.splitlines() if ln.startswith("Dialogue:")]
            self.assertGreaterEqual(len(dialogue_lines), 3)

    def test_10_foreground_speaker_filter_ignores_game_voices(self):
        """Verify Transcriber filters quiet game/NPC voices, wide-stereo game audio, and music hallucinations."""
        from types import SimpleNamespace
        import wave
        import numpy as np
        from backend.services.transcriber import Transcriber

        tr = Transcriber()
        sr = 16000
        # Stereo WAV:
        # 0..3s: centered mono streamer speech (L=R=0.65)
        # 4..6s: faint mono NPC voice (L=R=0.04)
        # 7..9s: wide-stereo panned game trailer dialogue (L=0.45, R=-0.10 -> high side/mid)
        st = np.zeros((sr * 10, 2), dtype=np.float32)
        t3 = np.linspace(0.0, 3.0, sr * 3, endpoint=False)
        t2 = np.linspace(0.0, 2.0, sr * 2, endpoint=False)
        fg_sig = 0.65 * np.sin(2.0 * np.pi * 220.0 * t3)
        st[0 : sr * 3, 0] = fg_sig
        st[0 : sr * 3, 1] = fg_sig
        bg_sig = 0.04 * np.sin(2.0 * np.pi * 330.0 * t2)
        st[sr * 4 : sr * 6, 0] = bg_sig
        st[sr * 4 : sr * 6, 1] = bg_sig
        stereo_game = 0.45 * np.sin(2.0 * np.pi * 440.0 * t2)
        st[sr * 7 : sr * 9, 0] = stereo_game
        st[sr * 7 : sr * 9, 1] = -0.10 * np.sin(2.0 * np.pi * 440.0 * t2)
        pcm16 = np.clip(st * 32767.0, -32768, 32767).astype(np.int16)

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = str(Path(tmp) / "mixed_stereo.wav")
            with wave.open(wav_path, "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(pcm16.tobytes())

            fg_seg = SimpleNamespace(
                start=0.2,
                end=2.8,
                text="Bro did you just see that shot!",
                no_speech_prob=0.05,
                avg_logprob=-0.22,
                words=[SimpleNamespace(word="Bro", probability=0.95)],
            )
            bg_game_seg = SimpleNamespace(
                start=4.1,
                end=5.9,
                text="Reloading cover me soldier.",
                no_speech_prob=0.18,
                avg_logprob=-0.45,
                words=[SimpleNamespace(word="Reloading", probability=0.82)],
            )
            stereo_game_seg = SimpleNamespace(
                start=7.1,
                end=8.9,
                text="Cutscene character speaking across stereo.",
                no_speech_prob=0.12,
                avg_logprob=-0.35,
                words=[SimpleNamespace(word="Cutscene", probability=0.85)],
            )
            music_hallucination = SimpleNamespace(
                start=0.0,
                end=0.1,
                text="[Music]",
                no_speech_prob=0.1,
                avg_logprob=-0.2,
                words=[],
            )
            kept = tr._filter_background_segments(
                [fg_seg, bg_game_seg, stereo_game_seg, music_hallucination],
                wav_path,
            )
            self.assertEqual([s.text for s in kept], ["Bro did you just see that shot!"])

    def test_11_cancel_check_ffmpeg_no_pipe_deadlock(self):
        """Ensure cut_video with cancel_check never deadlocks when FFmpeg writes large stderr logs."""
        vp = VideoProcessor()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = str(tmp_path / "long_src.mp4")
            out = str(tmp_path / "long_out.mp4")
            subprocess.run(
                [
                    FFMPEG,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=1280x720:rate=60:duration=22",
                    "-f",
                    "lavfi",
                    "-t",
                    "22",
                    "-i",
                    "sine=frequency=440:sample_rate=48000",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-shortest",
                    src,
                ],
                check=True,
                capture_output=True,
            )
            cfg = ClipConfig(
                layout_mode=LayoutMode.BACKGROUND_FILL,
                enable_hook_banner=False,
                enable_subtitles=False,
                normalize_audio=True,
                color_pop=True,
                render_quality="fast",
            )
            ok = vp.cut_video(
                src,
                out,
                start=2.0,
                end=20.0,
                config=cfg,
                cancel_check=lambda: False,
            )
            self.assertTrue(ok)
            self.assertTrue(Path(out).exists())
            self.assertGreater(Path(out).stat().st_size, 10000)

    def test_12_audio_first_url_section_download_and_render(self):
        """Verify Audio-First VOD mode skips full 1080p download, picks audio-only for long URLs, and fetches only clip sections."""
        from unittest.mock import patch
        import shutil
        from backend.models.schemas import Moment
        from backend.services.downloader import VideoDownloader
        from backend.services.media_cache import MediaCache

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            iso_cache = MediaCache(cache_dir=tmp_path / "cache")
            # 1) Verify VideoDownloader selects 'bestaudio/best' for a 7-hour YouTube VOD
            seen_formats = []

            class FakeYDL:
                def __init__(self, opts):
                    self.opts = opts
                    seen_formats.append(opts.get("format"))

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def extract_info(self, url, download=True):
                    if not download:
                        return {
                            "duration": 25200.0,
                            "formats": [
                                {"vcodec": "none", "acodec": "mp4a.40.2"},
                                {"vcodec": "avc1", "acodec": "none", "height": 1080},
                            ],
                        }
                    out = tmp_path / "url7h_scan.m4a"
                    out.write_bytes(b"\x00" * 2048)
                    return {"id": "long7h", "ext": "m4a"}

                def prepare_filename(self, info):
                    return str(tmp_path / "url7h_scan.m4a")

            class FakeYDLKick(FakeYDL):
                def extract_info(self, url, download=True):
                    if not download:
                        # Muxed HLS only (like Kick): no audio-only format, unknown duration
                        return {
                            "duration": None,
                            "formats": [
                                {"vcodec": "avc1", "acodec": "mp4a.40.2", "height": 160},
                                {"vcodec": "avc1", "acodec": "mp4a.40.2", "height": 1080},
                            ],
                        }
                    out = tmp_path / "kick7h_scan.mp4"
                    out.write_bytes(b"\x00" * 2048)
                    return {"id": "kick7h", "ext": "mp4"}

                def prepare_filename(self, info):
                    return str(tmp_path / "kick7h_scan.mp4")

            dl = VideoDownloader(output_dir=str(tmp_path), cache=iso_cache)
            dl_job = ClipJob(
                id="url7h",
                input=VideoInput(
                    source_type=VideoSourceType.YOUTUBE,
                    url="https://youtube.com/watch?v=long7hrvod",
                    clip_config=ClipConfig(),
                ),
            )
            with patch("yt_dlp.YoutubeDL", FakeYDL):
                audio_res = dl._download_from_url("https://youtube.com/watch?v=long7hrvod", dl_job)
            self.assertTrue(audio_res.endswith(".m4a"))
            self.assertIn("bestaudio/best", seen_formats)

            seen_formats.clear()
            kick_job = ClipJob(
                id="kick7h",
                input=VideoInput(
                    source_type=VideoSourceType.KICK,
                    url="https://kick.com/streamer/videos/01a234d8",
                    clip_config=ClipConfig(),
                ),
            )
            with patch("yt_dlp.YoutubeDL", FakeYDLKick):
                kick_res = dl._download_from_url("https://kick.com/streamer/videos/01a234d8", kick_job)
            self.assertIn("_scan.", kick_res)
            self.assertTrue(any("worst[acodec!=none]" in (fmt or "") for fmt in seen_formats))

            # 2) Build a local audio-only .m4a (representing a 140s remote stream audio) + mock section fetch
            audio_only_m4a = str(tmp_path / "stream_audio.m4a")
            seg_source_mp4 = str(tmp_path / "remote_1080p_slice.mp4")
            subprocess.run(
                [
                    FFMPEG, "-y", "-f", "lavfi", "-t", "140", "-i", "sine=frequency=330:sample_rate=44100",
                    "-c:a", "aac", audio_only_m4a,
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    FFMPEG, "-y",
                    "-f", "lavfi", "-i", "color=c=navy:s=1280x720:r=30:d=22",
                    "-f", "lavfi", "-t", "22", "-i", "sine=frequency=440:sample_rate=48000",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    seg_source_mp4,
                ],
                check=True,
                capture_output=True,
            )

            fetched_sections = []

            def fake_section_dl(self_dl, url, job_id, clip_idx, start, end, cancel_check=None, pause_check=None):
                fetched_sections.append((clip_idx, round(start, 2), round(end, 2)))
                seg_out = tmp_path / "tmp" / f"{job_id}_seg{clip_idx + 1}.mp4"
                seg_out.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [FFMPEG, "-y", "-i", seg_source_mp4, "-c", "copy", str(seg_out)],
                    check=True,
                    capture_output=True,
                )
                return str(seg_out)

            t_file = tmp_path / "tmp" / "aud1_transcript.json"
            t_file.parent.mkdir(parents=True, exist_ok=True)
            t_file.write_text(
                json.dumps([
                    {
                        "start": 101.0,
                        "end": 115.0,
                        "text": "Insane clutch moment in the final circle!",
                        "words": [
                            {"word": "Insane", "start": 101.5, "end": 102.5},
                            {"word": "clutch!", "start": 102.6, "end": 104.0},
                        ],
                    }
                ]),
                encoding="utf-8",
            )

            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"), cache=iso_cache)
            job_url = ClipJob(
                id="aud1",
                input=VideoInput(
                    source_type=VideoSourceType.YOUTUBE,
                    url="https://youtube.com/watch?v=long7hrvod",
                    clip_config=ClipConfig(
                        min_duration=15,
                        max_duration=18,
                        layout_mode=LayoutMode.BACKGROUND_FILL,
                        enable_hook_banner=True,
                        enable_emojis=False,
                        enable_subtitles=True,
                        subtitle_style="word_pop",
                        render_quality="fast",
                    ),
                ),
                source_video_path=audio_only_m4a,
                video_duration=140.0,
                moments=[
                    Moment(
                        start_time=100.0,
                        end_time=116.0,
                        score=0.95,
                        category="hype",
                        description="Final circle clutch",
                        transcript_segment="Insane clutch moment in the final circle!",
                        hook_text="Unbelievable final circle clutch!",
                    )
                ],
            )
            with patch.object(VideoDownloader, "download_clip_section", fake_section_dl):
                rendered = assembler.render_approved_moments(job_url)

            self.assertEqual(len(fetched_sections), 1)
            self.assertEqual(fetched_sections[0], (0, 98.0, 118.0))
            self.assertEqual(len(rendered), 1)
            self.assertTrue(Path(rendered[0]).exists())
            self.assertFalse((tmp_path / "tmp" / "aud1_seg1.mp4").exists())

    def test_13_pause_and_resume_job_routes(self):
        """Verify /pause and /resume routes toggle PAUSED status cleanly without losing job state."""
        from backend.main import jobs, jobs_lock, pause_job, paused_jobs, paused_pre_status, resume_job
        from backend.models.schemas import JobStatus

        def run_sync(coro):
            try:
                coro.send(None)
            except StopIteration as exc:
                return exc.value
            self.fail("Coroutine did not complete synchronously")

        p_job = ClipJob(
            id="pau1",
            status=JobStatus.ASSEMBLING_CLIPS,
            progress=0.8,
            current_step="assembling",
            input=VideoInput(source_type=VideoSourceType.LOCAL, file_path="dummy.mp4", clip_config=ClipConfig()),
        )
        with jobs_lock:
            jobs[p_job.id] = p_job
        try:
            r1 = run_sync(pause_job(p_job.id))
            self.assertEqual(r1["status"], JobStatus.PAUSED)
            self.assertEqual(jobs[p_job.id].status, JobStatus.PAUSED)
            self.assertIn(p_job.id, paused_jobs)

            r2 = run_sync(resume_job(p_job.id))
            self.assertEqual(r2["status"], JobStatus.ASSEMBLING_CLIPS)
            self.assertEqual(jobs[p_job.id].status, JobStatus.ASSEMBLING_CLIPS)
            self.assertNotIn(p_job.id, paused_jobs)
        finally:
            with jobs_lock:
                jobs.pop(p_job.id, None)
                paused_jobs.discard(p_job.id)
                paused_pre_status.pop(p_job.id, None)

    def test_14_streamer_name_detection_no_guessing_and_hook_context(self):
        """Verify streamer name extraction without guessing on generic files, plus main-streamer-only hook context."""
        from unittest.mock import patch
        from backend.services.media_cache import (
            clean_streamer_handle,
            extract_streamer_from_filename,
            extract_streamer_from_url,
        )

        self.assertEqual(clean_streamer_handle("lospollostv"), "Lospollos")
        self.assertEqual(clean_streamer_handle("LosPollosTV"), "LosPollos")
        self.assertEqual(extract_streamer_from_filename(r"C:\Downloads\Playing GTA 6 For The FIRST Time! - Lacy (720p, h264).mp4"), "Lacy")
        self.assertEqual(extract_streamer_from_filename("2026-11-18-n3on-playing-gta-6-early.mp4"), "N3on")
        self.assertEqual(extract_streamer_from_url("https://kick.com/lospollostv/videos/01a234d8"), "Lospollos")
        self.assertIsNone(extract_streamer_from_filename("OBS_Recording_2026.mkv"))
        self.assertIsNone(extract_streamer_from_filename("stream_sample.mp4"))
        self.assertIsNone(extract_streamer_from_filename("GTA 6 Gameplay.mp4"))

        assembler = ClipAssembler()
        self.assertEqual(
            assembler._extract_transcript_guest_names(
                "Yo Lampy why did you crash my car, wait Mike help!",
                streamer_name="LosPollos",
            ),
            ["Lampy", "Mike"],
        )
        self.assertEqual(
            assembler._extract_transcript_guest_names(
                "Bro wait what is happening, LosPollos is losing it!",
                streamer_name="LosPollos",
            ),
            [],
        )

        captured_prompts = []
        queued_responses = [
            "N3on can't believe what just happened!",
            "Door camp catches everyone off guard!",
            "LosPollos yells at Lampy after crashing!",
            "LosPollos loses it over that car crash!",
        ]

        class FakeResp:
            def __init__(self, txt):
                self._txt = txt
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({"response": self._txt}).encode("utf-8")

        def fake_urlopen(req, timeout=45):
            body = json.loads(req.data.decode("utf-8"))
            captured_prompts.append(body.get("prompt", ""))
            return FakeResp(queued_responses.pop(0))

        mom = Moment(
            start_time=10.0,
            end_time=28.0,
            score=0.9,
            category="funny",
            description="Wild reaction",
            transcript_segment="Yo chat wait what is happening right now?!",
        )
        mom_guest = Moment(
            start_time=30.0,
            end_time=48.0,
            score=0.92,
            category="funny",
            description="Car crash troll",
            transcript_segment="Yo Lampy why did you crash my car into the river bro?!",
        )
        with patch("urllib.request.urlopen", fake_urlopen):
            hook1 = assembler._make_hook(mom, enable_emojis=False, streamer_name="N3on")
            hook2 = assembler._make_hook(mom, enable_emojis=False, streamer_name=None)
            hook3 = assembler._make_hook(mom_guest, enable_emojis=False, streamer_name="LosPollos")
        self.assertEqual(hook1, "N3on can't believe what just happened!")
        self.assertEqual(hook2, "Door camp catches everyone off guard!")
        self.assertEqual(hook3, "LosPollos loses it over that car crash!")
        self.assertEqual(len(captured_prompts), 4)
        self.assertIn("Detected Main Streamer: N3on", captured_prompts[0])
        self.assertIn("leave guest names out completely", captured_prompts[0])
        self.assertIn("Detected Main Streamer: Unknown", captured_prompts[1])
        self.assertIn("FORBIDDEN GUEST NAMES (NEVER write these words): Lampy", captured_prompts[2])
        self.assertIn("Rewrite WITHOUT any guest or friend name", captured_prompts[3])

        # Verify emojis are restricted strictly to 😭🥀💀👀🔥❤️😂 (max 2) when enabled, and stripped when off
        self.assertEqual(
            ClipAssembler._clean_hook_text("N3on goes crazy right here 😱🔥🚀❤️😂", enable_emojis=True),
            "N3on goes crazy right here 🔥❤️",
        )
        self.assertEqual(
            ClipAssembler._clean_hook_text("N3on falls off cliff 🥀💀😂", enable_emojis=True),
            "N3on falls off cliff 🥀💀",
        )
        self.assertEqual(
            ClipAssembler._clean_hook_text("N3on goes crazy right here 😭🔥❤️😂", enable_emojis=False),
            "N3on goes crazy right here.",
        )

    def test_15_kick_streamer_overlay_placement_and_scope(self):
        """Verify Kick streamer layer assets, below-caption overlay placement, and Kick-only scoping."""
        import cv2
        import numpy as np
        from unittest.mock import patch
        from backend.models.schemas import (
            KICK_STREAMER_OVERLAY_SLUGS,
            Moment,
            normalize_kick_streamer_overlay,
        )
        from backend.services.video_processor import KICK_LAYERS_DIR

        self.assertEqual(KICK_STREAMER_OVERLAY_SLUGS, ("lospollostv", "cuffem", "n3on", "adinross"))
        self.assertEqual(normalize_kick_streamer_overlay("neon"), "n3on")
        self.assertEqual(normalize_kick_streamer_overlay("LosPollosTV"), "lospollostv")
        self.assertEqual(normalize_kick_streamer_overlay("CUFFEM"), "cuffem")
        self.assertEqual(normalize_kick_streamer_overlay("adinross"), "adinross")
        self.assertIsNone(normalize_kick_streamer_overlay("random_streamer"))

        for slug in KICK_STREAMER_OVERLAY_SLUGS:
            png_path = KICK_LAYERS_DIR / f"{slug}.png"
            self.assertTrue(png_path.exists(), f"Missing Kick layer asset: {png_path}")
            img = cv2.imread(str(png_path), cv2.IMREAD_UNCHANGED)
            self.assertIsNotNone(img)
            self.assertEqual(img.shape, (102, 1024, 4))

        vp = VideoProcessor()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = str(tmp_path / "kick_src.mp4")
            out_kick = str(tmp_path / "kick_out.mp4")
            subprocess.run(
                [
                    FFMPEG, "-y",
                    "-f", "lavfi", "-i", "color=c=#243b6b:size=1280x720:rate=30:duration=4",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", src,
                ],
                check=True,
                capture_output=True,
            )

            cfg_kick = ClipConfig(
                layout_mode=LayoutMode.SPLIT_50,
                enable_facecam=True,
                enable_hook_banner=True,
                hook_theme="light",
                enable_emojis=False,
                enable_subtitles=False,
                render_quality="fast",
                kick_streamer_overlay="n3on",
            )
            ok = vp.cut_video(
                src,
                out_kick,
                start=0.0,
                end=3.0,
                config=cfg_kick,
                hook_text="N3on loses it right here!",
                facecam_crop={"x": 20, "y": 20, "w": 320, "h": 180},
                allow_kick_overlay=True,
            )
            self.assertTrue(ok)
            self.assertTrue(Path(out_kick).exists())

            cap = cv2.VideoCapture(out_kick)
            cap.set(cv2.CAP_PROP_POS_FRAMES, 45)
            ret, frame = cap.read()
            cap.release()
            self.assertTrue(ret)
            self.assertEqual(frame.shape[:2], (1920, 1080))
            # Green KICK logo pixels (BGR: low B/R, high G) must appear strictly below y=960 caption center (around y=1005..1160)
            below_strip = frame[990:1200, :, :]
            green_mask = (below_strip[:, :, 1] > 160) & (below_strip[:, :, 2] < 100) & (below_strip[:, :, 0] < 100)
            self.assertGreater(int(green_mask.sum()), 500)
            # Black Kick bar must touch both left (x=1) and right (x=1078) edges on solid strip rows
            bar_mid = below_strip[110:145, :, :]
            self.assertLess(int(bar_mid[:, 1, :].max()), 30)
            self.assertLess(int(bar_mid[:, 1078, :].max()), 30)
            # Ensure green KICK logo does NOT overlap the hook caption center zone (y=880..980)
            above_strip = frame[880:980, :, :]
            green_above = (above_strip[:, :, 1] > 160) & (above_strip[:, :, 2] < 100) & (above_strip[:, :, 0] < 100)
            self.assertEqual(int(green_above.sum()), 0)

            # Verify ClipAssembler passes allow_kick_overlay=True ONLY for Kick & Local jobs (never YouTube)
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            seen_allow = []

            def fake_cut(*args, **kwargs):
                seen_allow.append(kwargs.get("allow_kick_overlay"))
                Path(args[1]).write_bytes(b"mp4")
                return True

            m = Moment(
                start_time=0.0,
                end_time=15.0,
                score=0.9,
                category="funny",
                description="test",
                transcript_segment="test transcript",
            )
            job_yt = ClipJob(
                id="yt_no_kick",
                input=VideoInput(source_type=VideoSourceType.YOUTUBE, url="https://www.youtube.com/watch?v=abc", clip_config=cfg_kick),
                source_video_path=src,
                video_duration=20.0,
            )
            job_kick = ClipJob(
                id="kick_yes",
                input=VideoInput(source_type=VideoSourceType.KICK, url="https://kick.com/n3on/videos/123", clip_config=cfg_kick),
                source_video_path=src,
                video_duration=20.0,
            )
            job_local = ClipJob(
                id="local_yes",
                input=VideoInput(source_type=VideoSourceType.LOCAL, file_path=src, clip_config=cfg_kick),
                source_video_path=src,
                video_duration=20.0,
            )
            with patch.object(assembler.video_processor, "cut_video", side_effect=fake_cut):
                assembler._create_single_clip(job_yt, m, 0, src, [])
                assembler._create_single_clip(job_kick, m, 0, src, [])
                assembler._create_single_clip(job_local, m, 0, src, [])
            self.assertEqual(seen_allow, [False, True, True])

    def test_16_auth_client_and_device_gate(self):
        """Verify Supabase AuthClient login, device lock, token refresh, and create_job auth enforcement."""
        import asyncio
        from unittest.mock import patch
        from fastapi import HTTPException
        from backend.main import create_job
        from backend.services.auth_client import AuthClient, get_device_id

        dev_id = get_device_id()
        self.assertTrue(dev_id.startswith("win_") and len(dev_id) == 28)

        with tempfile.TemporaryDirectory() as tmp:
            sess_file = Path(tmp) / "auth_session.json"
            client = AuthClient(session_path=sess_file)

            unauth = client.get_session_status(force_remote=True)
            self.assertFalse(unauth["authenticated"])
            self.assertFalse(unauth["allowed"])

            # Mock Supabase login + device approval RPC
            def fake_http(path, method="GET", body=None, bearer=None, prefer=None):
                if "grant_type=password" in path:
                    return 200, {
                        "access_token": "tok_admin_1",
                        "refresh_token": "rt_admin_1",
                        "expires_in": 3600,
                        "user": {"id": "uid-1", "email": body["email"]},
                    }
                if "verify_and_register_device" in path:
                    self.assertEqual(body["p_device_id"], dev_id)
                    return 200, {
                        "allowed": True,
                        "role": "admin",
                        "email": "admin@test.com",
                        "expires_at": None,
                    }
                if path.startswith("/rest/v1/app_users"):
                    return 200, [{"id": "u2", "email": "friend@test.com", "is_active": True}]
                return 200, {}

            with patch.object(client, "_http", side_effect=fake_http):
                res = client.login("admin@test.com", "secret123")
                self.assertTrue(res["authenticated"])
                self.assertTrue(res["allowed"])
                self.assertEqual(res["role"], "admin")
                self.assertTrue(sess_file.exists())

                status = client.get_session_status(force_remote=True)
                self.assertTrue(status["allowed"])
                self.assertEqual(status["email"], "admin@test.com")
                users = client.admin_list_users()
                self.assertEqual(len(users), 1)

            # Denied device / disabled friend fails login cleanly and does not save session
            client.logout()
            self.assertFalse(sess_file.exists())

            def fake_denied(path, method="GET", body=None, bearer=None, prefer=None):
                if "grant_type=password" in path:
                    return 200, {
                        "access_token": "tok_f",
                        "refresh_token": "rt_f",
                        "expires_in": 3600,
                        "user": {"id": "uid-2", "email": "friend@test.com"},
                    }
                return 200, {"allowed": False, "reason": "Access disabled by Admin"}

            with patch.object(client, "_http", side_effect=fake_denied):
                with self.assertRaises(PermissionError) as ctx:
                    client.login("friend@test.com", "pass123")
                self.assertIn("disabled", str(ctx.exception).lower())
            self.assertFalse(sess_file.exists())

            # Verify create_job rejects unauthenticated calls with HTTP 401
            async def run_blocked_job():
                from starlette.datastructures import Headers
                from fastapi import BackgroundTasks
                with patch("backend.main.auth_client", client):
                    await create_job(
                        background_tasks=BackgroundTasks(),
                        source_type=VideoSourceType.LOCAL,
                        file_path="dummy.mp4",
                    )

            with self.assertRaises(HTTPException) as http_ctx:
                asyncio.run(run_blocked_job())
            self.assertEqual(http_ctx.exception.status_code, 401)

    def test_17_heavy_job_semaphore_serializes_concurrent_runs(self):
        """Verify _get_heavy_job_semaphore serializes queued batch jobs 1-at-a-time across loops."""
        import asyncio
        from backend.main import _get_heavy_job_semaphore

        active = 0
        max_active = 0
        order: list[str] = []

        async def simulated_heavy_job(label: str):
            nonlocal active, max_active
            async with _get_heavy_job_semaphore():
                active += 1
                max_active = max(max_active, active)
                order.append(f"start:{label}")
                await asyncio.sleep(0.02)
                order.append(f"end:{label}")
                active -= 1

        async def run_batch():
            await asyncio.gather(*(simulated_heavy_job(f"v{i}") for i in range(4)))

        asyncio.run(run_batch())
        self.assertEqual(max_active, 1)
        self.assertEqual(len(order), 8)
        for idx in range(0, 8, 2):
            self.assertTrue(order[idx].startswith("start:"))
            self.assertEqual(order[idx + 1], "end:" + order[idx].split(":", 1)[1])

        # Second distinct event loop gets a fresh Semaphore without loop-binding errors
        asyncio.run(run_batch())
        self.assertEqual(max_active, 1)

    def test_18_batch_hooks_and_large_vod_single_download(self):
        """Verify batched Ollama hooks + guest filtering and single full-1080p batch download on <=90m VODs."""
        from unittest.mock import patch
        import shutil
        from backend.models.schemas import Moment
        from backend.services.downloader import VideoDownloader
        from backend.services.media_cache import MediaCache

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            moments = [
                Moment(
                    start_time=i * 10.0,
                    end_time=i * 10.0 + 20.0,
                    score=0.9,
                    category="funny",
                    description="Big gaming fail",
                    transcript_segment="Yo Lampy watch me hit this wild jump right now" if i == 1 else "Bro this jump is insane right now",
                )
                for i in range(4)
            ]

            call_count = 0

            class FakeResp:
                def __init__(self, body: dict):
                    self._data = json.dumps(body).encode("utf-8")
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
                def read(self):
                    return self._data

            def fake_urlopen(req, timeout=60):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    # Batch response: clip 2 mentions forbidden guest "Lampy" + disallowed emoji "🎉"
                    return FakeResp({
                        "response": json.dumps({
                            "hooks": [
                                {"id": 1, "hook": "Insane jump moment 🔥🎉"},
                                {"id": 2, "hook": "LosPollos yells at Lampy on stream"},
                                {"id": 3, "hook": "Nobody expected that crash 😭"},
                                {"id": 4, "hook": "Chat lost it right here 💀"},
                            ]
                        })
                    })
                # Single-item fallback only for rejected clip 2
                return FakeResp({"response": "LosPollos misses the jump completely 😭"})

            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                hooks = assembler._generate_hooks_for_moments(
                    moments,
                    enable_hook_banner=True,
                    enable_emojis=True,
                    streamer_name="LosPollos",
                )

            self.assertEqual(call_count, 2)  # 1 batch call for 4 clips + 1 retry ONLY for rejected clip 2
            self.assertEqual(hooks[0], "Insane jump moment 🔥")  # 🎉 stripped by 7-emoji filter
            self.assertNotIn("Lampy", hooks[1])
            self.assertIn("LosPollos", hooks[1])
            self.assertEqual(hooks[2], "Nobody expected that crash 😭")
            self.assertEqual(hooks[3], "Chat lost it right here 💀")

            # Verify downloader still chooses lightweight audio-first scan (never full 1080p upfront) even for 30 clips on <=90m VOD
            src_mp4 = str(tmp_path / "vod40m.mp4")
            subprocess.run(
                [
                    FFMPEG, "-y", "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=30:d=4",
                    "-f", "lavfi", "-t", "4", "-i", "anullsrc=r=48000:cl=stereo",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", src_mp4,
                ],
                check=True,
                capture_output=True,
            )
            cache = MediaCache(cache_dir=str(tmp_path / "cache"))
            dl = VideoDownloader(output_dir=str(tmp_path / "dl"), cache=cache)
            seen_formats = []

            class FakeBatchYDL:
                def __init__(self, opts):
                    self.opts = opts
                    seen_formats.append(opts.get("format"))
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
                def extract_info(self, url, download=True):
                    if not download:
                        return {
                            "duration": 2400.0,
                            "title": "40m Stream",
                            "formats": [{"vcodec": "none", "acodec": "aac"}],
                        }
                    return {"id": "b1", "ext": "mp4", "title": "40m Stream"}
                def prepare_filename(self, info):
                    target = str(tmp_path / "dl" / "b30_stream.mp4")
                    shutil.copyfile(src_mp4, target)
                    return target

            job_30 = ClipJob(
                id="b30",
                input=VideoInput(
                    source_type=VideoSourceType.YOUTUBE,
                    url="https://www.youtube.com/watch?v=batch30vod99",
                    clip_config=ClipConfig(target_count=30),
                ),
            )
            with patch("backend.services.downloader.yt_dlp.YoutubeDL", FakeBatchYDL):
                out_path = dl.download(job_30)
            self.assertTrue(os.path.isfile(out_path))
            self.assertIn("bestaudio/best", seen_formats)

    def test_19_background_fill_hook_above_and_subs_below_middle_video(self):
        """Verify background_fill (50/50 Split OFF) places hook above middle video and subtitles below it."""
        import cv2
        import numpy as np
        import shutil
        from backend.models.schemas import Moment

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_bg = str(tmp_path / "bg_src.mp4")
            subprocess.run(
                [
                    FFMPEG, "-y",
                    "-f", "lavfi", "-i", "color=c=#1e40af:size=1280x720:rate=30:d=5",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=5",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", src_bg,
                ],
                check=True,
                capture_output=True,
            )

            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            cfg = ClipConfig(
                min_duration=15,
                max_duration=20,
                target_count=1,
                layout_mode=LayoutMode.BACKGROUND_FILL,
                enable_facecam=False,
                enable_hook_banner=True,
                enable_subtitles=True,
                subtitle_style="word_pop",
                subtitle_font_size=48,
                subtitle_vertical_position=0.42,
                caption_vertical_position=0.50,
                hook_theme="light",
                render_quality="fast",
            )
            moment = Moment(
                start_time=0.0,
                end_time=4.5,
                score=0.95,
                category="hype",
                description="Insane stream reaction",
                transcript_segment="THIS IS CLEANLY BELOW MIDDLE VIDEO",
                hook_text="THIS HOOK CAPTION SITS ABOVE THE VIDEO 🔥",
            )
            transcript = [
                {
                    "start": 0.5,
                    "end": 4.0,
                    "text": "THIS IS CLEANLY BELOW MIDDLE VIDEO",
                    "words": [
                        {"word": "THIS", "start": 0.5, "end": 1.1},
                        {"word": "IS", "start": 1.1, "end": 1.8},
                        {"word": "BELOW", "start": 1.8, "end": 2.6},
                        {"word": "VIDEO", "start": 2.6, "end": 3.5},
                    ],
                }
            ]
            job = ClipJob(
                id="bgfill1",
                input=VideoInput(source_type=VideoSourceType.LOCAL, file_path=src_bg, clip_config=cfg),
                source_video_path=src_bg,
                video_duration=5.0,
                moments=[moment],
            )

            t_file = tmp_path / "tmp" / "bgfill1_transcript.json"
            t_file.parent.mkdir(parents=True, exist_ok=True)
            t_file.write_text(json.dumps(transcript), encoding="utf-8")

            rendered = assembler.render_approved_moments(job)
            self.assertEqual(len(rendered), 1)
            out_mp4 = rendered[0]
            self.assertTrue(Path(out_mp4).exists())

            # Inspect frame at t=1.4s:
            # Middle 16:9 video is y=656..1264 (blue #1e40af).
            # White light-theme hook card pixels (luminance >= 220) must be strictly above y=656,
            # while white/yellow subtitle pixels must be strictly below y=1264 (NOT inside 656..1264!).
            frame_png = tmp_path / "bgfill_check.png"
            subprocess.run(
                [FFMPEG, "-y", "-ss", "1.4", "-i", out_mp4, "-frames:v", "1", str(frame_png)],
                check=True,
                capture_output=True,
            )
            img = cv2.imread(str(frame_png))
            self.assertIsNotNone(img)
            self.assertEqual(img.shape[:2], (1920, 1080))

            # Middle video band y=680..1240 must have ZERO bright white/yellow caption/subtitle overlays
            mid_band = img[680:1240, 120:960]
            mid_bright = np.sum((mid_band[:, :, 2] > 210) & (mid_band[:, :, 1] > 200))
            self.assertEqual(int(mid_bright), 0, "Found caption/subtitle pixels overlapping middle video!")

            # Top blurred band y=0..640 must contain the bright white hook card
            top_band = img[0:640, 120:960]
            top_bright = np.sum((top_band[:, :, 2] > 220) & (top_band[:, :, 1] > 220) & (top_band[:, :, 0] > 220))
            self.assertGreater(int(top_bright), 2000, "Expected hook card above middle video")

            # Bottom blurred band y=1280..1850 must contain the speech subtitles
            bot_band = img[1280:1850, 120:960]
            bot_bright = np.sum((bot_band[:, :, 2] > 200) & (bot_band[:, :, 1] > 180))
            self.assertGreater(int(bot_bright), 300, "Expected speech subtitles below middle video")

    def test_20_cohost_title_and_windows_ocr_detection(self):
        """Verify free co-streamer detection from titles/filenames + Windows OCR allows verified other creators in hooks."""
        from unittest.mock import patch
        import cv2
        import numpy as np
        from backend.models.schemas import Moment
        from backend.services.media_cache import extract_cohosts_from_text, extract_ocr_confirmed_names
        from backend.services.video_processor import VideoProcessor

        co_title = extract_cohosts_from_text("LosPollos & N3on Play NBA 2K ft. Clix", main_streamer="LosPollos")
        self.assertEqual(co_title, ["N3on", "Clix"])
        co_with = extract_cohosts_from_text("Playing GTA 6 with Lacy, Stabber and Ron", main_streamer="LosPollos")
        self.assertEqual(co_with, ["Lacy", "Stabber", "Ron"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vid_path = str(tmp_path / "ocr_vid.mp4")
            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
            writer = cv2.VideoWriter(vid_path, fourcc, 10.0, (960, 540))
            frame = np.zeros((540, 960, 3), dtype=np.uint8)
            cv2.putText(frame, "Discord Call: Clix  N3on", (40, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (255, 255, 255), 3)
            for _ in range(20):
                writer.write(frame)
            writer.release()

            vp = VideoProcessor()
            ocr_texts = vp.ocr_clip_samples([(vid_path, 1.0)])
            self.assertEqual(len(ocr_texts), 1)
            self.assertTrue("clix" in ocr_texts[0].lower(), f"Expected Clix in OCR text, got: {ocr_texts[0]!r}")

            confirmed = extract_ocr_confirmed_names(ocr_texts[0], transcript_names=["N3on", "Mike"], main_streamer="LosPollos")
            self.assertIn("N3on", confirmed)
            self.assertNotIn("Mike", confirmed)

            # Hook generator allows confirmed co-hosts while still rejecting unconfirmed guest names
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            moments = [
                Moment(start_time=0.0, end_time=18.0, score=0.9, category="funny", description="Collab", transcript_segment="Yo N3on why did Clix just do that"),
                Moment(start_time=20.0, end_time=38.0, score=0.9, category="funny", description="Unverified", transcript_segment="Yo Lampy wait up"),
            ]

            class FakeResp:
                def __init__(self, body: dict):
                    self._data = json.dumps(body).encode("utf-8")
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
                def read(self):
                    return self._data

            calls = []
            def fake_urlopen(req, timeout=60):
                calls.append(json.loads(req.data.decode("utf-8")).get("prompt", ""))
                if len(calls) == 1:
                    return FakeResp({
                        "response": json.dumps({
                            "hooks": [
                                {"id": 1, "hook": "N3on and Clix shock LosPollos right here 😭"},
                                {"id": 2, "hook": "Lampy loses it on stream 💀"},
                            ]
                        })
                    })
                return FakeResp({"response": "Unbelievable reaction catches everyone off guard 💀"})

            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                hooks = assembler._generate_hooks_for_moments(
                    moments,
                    enable_hook_banner=True,
                    enable_emojis=True,
                    streamer_name="LosPollos",
                    clip_cohosts=[["N3on", "Clix"], []],
                )
            self.assertIn("N3on", hooks[0])
            self.assertIn("Clix", hooks[0])
            self.assertNotIn("Lampy", hooks[1])
            self.assertIn("CONFIRMED OTHER CREATORS / PEOPLE ON STREAM: N3on, Clix", calls[0])

    def test_21_local_multispeaker_participants_and_interaction_hooks(self):
        """Verify 100% local filename co-host ID, CPU speaker separation, participant/turn preservation, and interaction hooks."""
        import wave
        from unittest.mock import patch
        import numpy as np
        from backend.models.schemas import Moment
        from backend.services.creator_detector import CreatorDetector, match_embedding
        from backend.services.media_cache import (
            extract_cohosts_from_text,
            extract_creators_from_metadata,
            extract_streamer_from_filename,
            fix_transcript_creator_spelling,
        )
        from backend.services.transcriber import Transcriber

        # 1) Hyphenated local filename & rich online VOD metadata co-host extraction
        local_name = "2026-11-30-n3on-n3on-x-nevaeh-special-surprise.mp4"
        self.assertEqual(extract_streamer_from_filename(local_name), "N3on")
        self.assertEqual(extract_cohosts_from_text(Path(local_name).stem, main_streamer="N3on"), ["Nevaeh"])

        vod_info = {
            "title": "Insane Stream Night",
            "description": "Special stream with @navaeh and Adin Ross tonight!\nfeat. neon",
            "tags": ["N3on", "navaeh", "irl"],
            "chapters": [{"title": "Intro with Sketch"}],
        }
        creators = extract_creators_from_metadata(vod_info, main_streamer="LosPollos")
        self.assertIn("Nevaeh", creators)
        self.assertIn("Adin Ross", creators)
        self.assertIn("N3on", creators)
        self.assertIn("Sketch", creators)

        title_only = "Nevaeh And Neon  Hawaii Day 1 Full Live Kick Stream 11/23/26 #Nevaeh #Neon"
        self.assertEqual(extract_creators_from_metadata(title=title_only), ["Nevaeh", "N3on"])
        self.assertEqual(ClipAssembler._clean_hook_description("Loud hype reaction"), "")
        self.assertNotIn("Honolulu", ClipAssembler._extract_transcript_guest_names("Rodeo in Honolulu and Starbucks"))

        # 2) Whisper transcript creator spelling fixes
        segs = [
            {
                "start": 0.0,
                "end": 3.0,
                "text": "neon and naevah reacted to that clip in Hawaii",
                "words": [
                    {"word": "neon", "start": 0.1, "end": 0.4},
                    {"word": "and", "start": 0.4, "end": 0.6},
                    {"word": "naevah", "start": 0.6, "end": 1.0},
                ],
            }
        ]
        fix_transcript_creator_spelling(segs, active_creators=["N3on", "Nevaeh"])
        self.assertTrue(segs[0]["text"].startswith("N3on and Nevaeh"))
        self.assertEqual(segs[0]["words"][0]["word"], "N3on")
        self.assertEqual(segs[0]["words"][2]["word"], "Nevaeh")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 3) Zero-VRAM CPU speaker turn separation across dual vocal pitches (~120 Hz vs ~240 Hz)
            sr = 16000
            dur_s = 12.0
            t = np.linspace(0, dur_s, int(sr * dur_s), endpoint=False)
            sig = np.zeros_like(t)
            for s_t, e_t, f0 in ((0.5, 2.8, 120.0), (3.2, 5.2, 240.0), (5.8, 8.5, 120.0), (9.0, 11.2, 240.0)):
                m = (t >= s_t) & (t <= e_t)
                sig[m] = 0.28 * np.sin(2.0 * np.pi * f0 * t[m]) + 0.14 * np.sin(2.0 * np.pi * (2.0 * f0) * t[m])
            wav_path = str(tmp_path / "dual_speakers.wav")
            pcm16 = (np.clip(sig, -1.0, 1.0) * 32767.0).astype(np.int16)
            with wave.open(wav_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(pcm16.tobytes())

            diar_segs = [
                {"start": 0.5, "end": 2.8, "text": "Look at what I just bought", "words": []},
                {"start": 3.2, "end": 5.2, "text": "Wait what did you actually do?", "words": []},
                {"start": 5.8, "end": 8.5, "text": "I surprised you right here", "words": []},
                {"start": 9.0, "end": 11.2, "text": "No way you actually did that!", "words": []},
            ]
            Transcriber.annotate_speaker_turns(diar_segs, wav_path)
            self.assertIn(diar_segs[0]["speaker_id"], ("SPK_0", "SPK_1"))
            self.assertEqual(diar_segs[0]["speaker_id"], diar_segs[2]["speaker_id"])
            self.assertEqual(diar_segs[1]["speaker_id"], diar_segs[3]["speaker_id"])
            self.assertNotEqual(diar_segs[0]["speaker_id"], diar_segs[1]["speaker_id"])

            # 4) MomentDetector preserves participants & setup+clip speaker turns into Moment
            det = MomentDetector()
            det._ollama_unavailable = True
            cand = {"start": 3.0, "end": 11.5, "text": "Wait what did you actually do?!", "score": 0.9, "reasons": ["exclamation"]}
            m_preserved = det._create_fallback_moment(
                cand,
                config=ClipConfig(min_duration=15, max_duration=30),
                video_duration=20.0,
                transcript=diar_segs,
                known_participants=["N3on", "Nevaeh"],
            )
            self.assertIsNotNone(m_preserved)
            self.assertEqual(m_preserved.participants, ["N3on", "Nevaeh"])
            self.assertTrue(any("|SPK_" in turn for turn in m_preserved.speaker_turns))

            # 5) InsightFace embedding store + multi-window aggregation structure
            cd = CreatorDetector(creators_dir=tmp_path / "creators")
            v_nevaeh = np.zeros(512, dtype=np.float32)
            v_nevaeh[0] = 1.0
            self.assertTrue(cd.add_embedding("naevah", v_nevaeh))
            probe = np.zeros(512, dtype=np.float32)
            probe[0] = 0.99
            matched = match_embedding(probe, CreatorDetector(creators_dir=tmp_path / "creators")._gallery, threshold=0.36)
            self.assertEqual(matched[0], "Nevaeh")

            # 6) 100% local Ollama batched interaction-aware hooks (Mixed Case, actor/reactor, no Gemini API calls)
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            batch_moments = [
                Moment(
                    start_time=3.0,
                    end_time=18.0,
                    score=0.95,
                    category="reaction",
                    description="Surprise moment",
                    transcript_segment="Wait what did you actually do?",
                    speaker_turns=[
                        "[0.5s|setup|SPK_0] Look at what I just bought",
                        "[3.2s|clip|SPK_1] Wait what did you actually do?",
                    ],
                    participants=["N3on", "Nevaeh"],
                ),
                Moment(
                    start_time=30.0,
                    end_time=46.0,
                    score=0.88,
                    category="funny",
                    description="Reaction moment",
                    transcript_segment="Bro nobody expected that!",
                    speaker_turns=["[31.0s|clip|UNKNOWN] Bro nobody expected that!"],
                ),
            ]

            class FakeHTTPResp:
                def __init__(self, body: dict):
                    self._data = json.dumps(body).encode("utf-8")
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
                def read(self):
                    return self._data

            prompts_seen = []

            def fake_local_ollama(req, timeout=60):
                url_str = getattr(req, "full_url", "")
                self.assertIn("127.0.0.1:11434", url_str)
                prompts_seen.append(json.loads(req.data.decode("utf-8")).get("prompt", ""))
                return FakeHTTPResp({
                    "response": json.dumps({
                        "hooks": [
                            {
                                "id": 1,
                                "actor": "N3on",
                                "reactor": "Nevaeh",
                                "hook": "N3on caught Nevaeh off guard 😭",
                            },
                            {
                                "id": 2,
                                "actor": "unknown",
                                "reactor": "unknown",
                                "hook": "Nobody was expecting that 💀",
                            },
                        ]
                    })
                })

            with patch("urllib.request.urlopen", side_effect=fake_local_ollama):
                hooks_local = assembler._generate_hooks_for_moments(
                    batch_moments,
                    enable_hook_banner=True,
                    enable_emojis=True,
                    streamer_name="N3on",
                    video_title="Nevaeh And Neon Hawaii Stream",
                    clip_cohosts=[["Nevaeh"], []],
                )
            self.assertEqual(len(prompts_seen), 1)
            self.assertIn("Speaker A (N3on, primary)", prompts_seen[0])
            self.assertIn("Speaker B (Nevaeh)", prompts_seen[0])
            self.assertIn("Setup / Trigger Turns", prompts_seen[0])
            self.assertIn("Mixed Case (never ALL CAPS)", prompts_seen[0])
            self.assertEqual(hooks_local[0], "N3on caught Nevaeh off guard 😭")
            self.assertFalse(hooks_local[0].isupper())
            self.assertEqual(batch_moments[0].interaction_summary, "actor=N3on, reactor=Nevaeh")
            self.assertEqual(hooks_local[1], "Nobody was expecting that 💀")

    def test_22_unique_hooks_streamer_fallback_and_avoid_repeats(self):
        """Ensure identical batch hooks are deduplicated and offline fallbacks stay unique & streamer-grounded."""
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            moments = [
                Moment(
                    start_time=float(i * 25),
                    end_time=float(i * 25 + 18),
                    score=0.9 - i * 0.05,
                    category="reaction",
                    description="Big reaction",
                    transcript_segment="Bro what just happened right there",
                )
                for i in range(4)
            ]

            class FakeHTTPResp:
                def __init__(self, body: dict):
                    self._data = json.dumps(body).encode("utf-8")
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
                def read(self):
                    return self._data

            single_prompts = []

            def fake_dup_ollama(req, timeout=60):
                prompt = json.loads(req.data.decode("utf-8")).get("prompt", "")
                if '"hooks": [' in prompt:
                    return FakeHTTPResp({
                        "response": json.dumps({
                            "hooks": [
                                {"id": 1, "actor": "N3on", "reactor": "Nevaeh", "hook": "N3on caught Nevaeh off guard 💀"},
                                {"id": 2, "actor": "N3on", "reactor": "Nevaeh", "hook": "N3on caught Nevaeh off guard 💀"},
                                {"id": 3, "actor": "N3on", "reactor": "Nevaeh", "hook": "N3on caught Nevaeh off guard 💀"},
                                {"id": 4, "actor": "N3on", "reactor": "Nevaeh", "hook": "Nevaeh's reaction to N3on 😭"},
                            ]
                        })
                    })
                single_prompts.append(prompt)
                idx_reply = len(single_prompts)
                if idx_reply == 1:
                    return FakeHTTPResp({"response": "N3on did that to Nevaeh 😂"})
                return FakeHTTPResp({"response": "Nevaeh couldn't believe N3on 😭"})

            with patch("urllib.request.urlopen", side_effect=fake_dup_ollama):
                deduped = assembler._generate_hooks_for_moments(
                    moments,
                    enable_hook_banner=True,
                    enable_emojis=True,
                    streamer_name="N3on",
                    video_title="N3on x Nevaeh Stream",
                    clip_cohosts=[["Nevaeh"]] * 4,
                )
            self.assertEqual(len(deduped), 4)
            norm_deduped = [ClipAssembler._hook_similarity_key(h) for h in deduped]
            self.assertEqual(len(set(norm_deduped)), 4)
            self.assertTrue(all("n3on" in h.lower() or "nevaeh" in h.lower() for h in deduped))
            self.assertTrue(any("ALREADY USED HOOKS" in p for p in single_prompts))

            # Offline Ollama (WinError 10061) fallback: all 4 clips stay unique and mention N3on
            def fake_down(req, timeout=60):
                raise ConnectionRefusedError("[WinError 10061] target machine actively refused it")

            with patch("urllib.request.urlopen", side_effect=fake_down):
                offline_hooks = assembler._generate_hooks_for_moments(
                    moments,
                    enable_hook_banner=True,
                    enable_emojis=True,
                    streamer_name="N3on",
                    video_title="N3on x Nevaeh Stream",
                    clip_cohosts=[["Nevaeh"]] * 4,
                )
            self.assertEqual(len(offline_hooks), 4)
            norm_offline = [ClipAssembler._hook_similarity_key(h) for h in offline_hooks]
            self.assertEqual(len(set(norm_offline)), 4)
            self.assertTrue(all("n3on" in h.lower() for h in offline_hooks))
            self.assertFalse(any("Watch this gaming moment" in h for h in offline_hooks))

            # Vague blank templates ("N3on did this 😭", "N3on lost it here 😂", "N3on screamed 💀") trigger specific retry
            self.assertTrue(ClipAssembler._is_vague_filler_hook("N3on did this 😭"))
            self.assertTrue(ClipAssembler._is_vague_filler_hook("N3on lost it here 😂"))
            self.assertTrue(ClipAssembler._is_vague_filler_hook("N3on screamed 💀"))
            self.assertFalse(ClipAssembler._is_vague_filler_hook("N3on discovers pay to win 💀"))

            vague_moments = [
                Moment(start_time=0.0, end_time=15.0, score=0.9, category="funny", description="Pay to win discovery", transcript_segment="Wait I can pay to win right now"),
                Moment(start_time=20.0, end_time=35.0, score=0.85, category="shocking", description="Airplane jump", transcript_segment="Can't believe I jumped out of that airplane and survived"),
            ]
            vague_retries = []

            def fake_vague_then_specific(req, timeout=60):
                prompt = json.loads(req.data.decode("utf-8")).get("prompt", "")
                if '"hooks": [' in prompt:
                    return FakeHTTPResp({
                        "response": json.dumps({
                            "hooks": [
                                {"id": 1, "actor": "N3on", "reactor": "unknown", "hook": "N3on did this 😭"},
                                {"id": 2, "actor": "N3on", "reactor": "unknown", "hook": "N3on screamed 💀"},
                            ]
                        })
                    })
                vague_retries.append(prompt)
                if len(vague_retries) == 1:
                    return FakeHTTPResp({"response": "N3on finds out he can pay to win 💀"})
                return FakeHTTPResp({"response": "N3on survived jumping from a plane 😭"})

            with patch("urllib.request.urlopen", side_effect=fake_vague_then_specific):
                specific_hooks = assembler._generate_hooks_for_moments(
                    vague_moments,
                    enable_hook_banner=True,
                    enable_emojis=True,
                    streamer_name="N3on",
                )
            self.assertEqual(specific_hooks[0], "N3on finds out he can pay to win 💀")
            self.assertEqual(specific_hooks[1], "N3on survived jumping from a plane 😭")
            self.assertTrue(any("TOO VAGUE" in p for p in vague_retries))

    def test_23_stage1_heatmap_dialogue_arcs_and_banter_signals(self):
        """Verify Stage 1 MomentDetector upgrades: yt-dlp heatmap, speaker banter, shock pause, and overlapping dialogue windows."""
        from backend.services.downloader import VideoDownloader
        from backend.services.media_cache import MediaCache
        from backend.services.moment_detector import MomentDetector

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache = MediaCache(cache_dir=str(tmp_path / "cache"))
            dl = VideoDownloader(cache=cache)
            dl._save_online_metadata(
                "yt_hm_demo",
                "https://www.youtube.com/watch?v=hm_demo",
                {
                    "title": "N3on x Nevaeh Stream",
                    "uploader": "N3on",
                    "heatmap": [
                        {"start_time": 10.0, "end_time": 20.0, "value": 0.2},
                        {"start_time": 95.0, "end_time": 110.0, "value": 0.91},
                    ],
                },
            )
            saved_meta = cache.load_meta("yt_hm_demo")
            self.assertTrue(saved_meta.get("heatmap"))
            self.assertEqual(len(saved_meta["heatmap"]), 1)
            self.assertAlmostEqual(saved_meta["heatmap"][0]["start"], 95.0)

            md = MomentDetector()
            md._ollama_unavailable = True  # Test deterministic Stage 1 candidate signals offline
            cfg = ClipConfig(min_duration=15, max_duration=35, target_count=5)
            # Build normal-tone dialogue with zero trigger keywords, plus speaker banter, shock pause, and heatmap spike
            transcript = [
                {"start": 10.0, "end": 15.0, "text": "So I walked into the store with my card ready for dinner.", "speaker_id": "SPK_0"},
                {"start": 15.5, "end": 20.0, "text": "Wait you told the cashier it was my birthday?", "speaker_id": "SPK_1"},
                {"start": 24.0, "end": 29.0, "text": "Yes and they started clapping right at our table.", "speaker_id": "SPK_0"},
                {"start": 30.0, "end": 35.0, "text": "Nobody could stop staring at the entire booth.", "speaker_id": "SPK_1"},
                {"start": 36.0, "end": 41.0, "text": "Then the manager came out holding a huge bowl.", "speaker_id": "SPK_0"},
                {"start": 42.0, "end": 47.0, "text": "We still talk about that night every single week.", "speaker_id": "SPK_1"},
                {"start": 96.0, "end": 104.0, "text": "Okay check out what happens on the bridge right here.", "speaker_id": "SPK_0"},
            ]
            cands = md._find_candidates(
                transcript,
                {"duration": 130.0},
                cfg,
                heatmap=saved_meta["heatmap"],
            )
            all_reasons = [r for c in cands for r in c.get("reasons", [])]
            self.assertIn("viewer_heatmap", all_reasons)
            self.assertIn("speaker_banter", all_reasons)
            self.assertIn("shock_pause", all_reasons)
            self.assertTrue(
                any("dialogue_arc" in c.get("reasons", []) or "speaker_banter" in c.get("reasons", []) for c in cands)
            )

    def test_24_transcribe_only_and_txt_moments_import(self):
        """Verify transcribe_only skips MomentDetector, parses VIDEO/Timestamp/Caption TXT verbatim, and keeps subtitles separate."""
        import asyncio
        from unittest.mock import patch
        from backend.main import get_job_transcript, jobs, jobs_lock, parse_job_moments_txt, ParseMomentsTxtPayload

        raw_txt = (
            "VIDEO 1\n"
            "Timestamp: 00:02 - 00:09\n"
            "Caption: N3ON tells Nevaeh something unexpected.\n\n"
            "VIDEO 2\n"
            "Timestamp: 00:10 - 00:17\n"
            "Caption: N3ON surprises Nevaeh with a special gift.\n\n"
            "VIDEO 3\n"
            "Timestamp: 00:15 - 00:10\n"
            "Caption: Invalid range should warn.\n"
        )
        sample_tr = [
            {"start": 2.2, "end": 5.0, "text": "Wait listen to what happened", "speaker_id": "SPK_0"},
            {"start": 10.5, "end": 16.5, "text": "Open this bag right now", "speaker_id": "SPK_1"},
        ]
        parsed, errors = ClipAssembler.parse_moments_txt(raw_txt, transcript=sample_tr, video_duration=30.0)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(len(errors), 1)
        self.assertIn("End time", errors[0])
        self.assertAlmostEqual(parsed[0].start_time, 2.0)
        self.assertAlmostEqual(parsed[0].end_time, 9.0)
        self.assertEqual(parsed[0].hook_text, "N3ON tells Nevaeh something unexpected.")
        self.assertEqual(parsed[1].hook_text, "N3ON surprises Nevaeh with a special gift.")
        self.assertIn("Wait listen to what happened", parsed[0].transcript_segment)
        self.assertNotIn("N3ON tells Nevaeh", parsed[0].transcript_segment)

        # Formatted transcript output includes requested clip count + ChatGPT instructions
        formatted = ClipAssembler.format_transcript_txt(
            sample_tr,
            source_label="demo.mp4",
            target_count=7,
            min_duration=20,
            max_duration=45,
        )
        self.assertIn("Requested Videos to Export: 7", formatted)
        self.assertIn("Target Clip Duration: 20s - 45s each", formatted)
        self.assertIn("EXACTLY 7 entries", formatted)
        self.assertIn("Timestamp: MM:SS - MM:SS", formatted)
        self.assertIn("[00:02 - 00:05] [SPK_0] Wait listen to what happened", formatted)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample_vod = str(tmp_path / "n3on_nevaeh_demo.mp4")
            subprocess.run(
                [
                    FFMPEG, "-y", "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=30:d=18",
                    "-f", "lavfi", "-t", "18", "-i", "anullsrc=r=48000:cl=stereo",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", sample_vod,
                ],
                check=True,
                capture_output=True,
            )
            assembler = ClipAssembler(output_dir=str(tmp_path / "out"), temp_dir=str(tmp_path / "tmp"))
            job = ClipJob(
                id="txtmode1",
                source_video_path=sample_vod,
                input=VideoInput(
                    source_type=VideoSourceType.LOCAL,
                    file_path=sample_vod,
                    clip_config=ClipConfig(
                        target_count=7,
                        min_duration=20,
                        max_duration=45,
                        transcribe_only=True,
                        enable_hook_banner=True,
                        enable_subtitles=True,
                    ),
                ),
            )
            with patch.object(assembler.transcriber, "transcribe_long_audio", return_value=sample_tr), \
                 patch.object(assembler.transcriber, "unload"), \
                 patch("backend.services.moment_detector.MomentDetector.detect_moments", side_effect=AssertionError("MomentDetector must not run in transcribe_only")):
                segs = assembler.prepare_transcript_only(job)
            self.assertEqual(len(segs), 2)
            self.assertEqual(job.moments, [])

            # Verify FastAPI transcript & TXT parse routes and render_approved_moments preserving exact caption & bounds
            with jobs_lock:
                jobs[job.id] = job
            try:
                tr_resp = asyncio.run(get_job_transcript(job.id))
                self.assertEqual(tr_resp["segment_count"], 2)
                self.assertEqual(tr_resp["target_count"], 7)
                self.assertIn("Requested Videos to Export: 7", tr_resp["text"])
                self.assertIn("Wait listen to what happened", tr_resp["text"])
                parse_resp = asyncio.run(parse_job_moments_txt(job.id, ParseMomentsTxtPayload(raw_text=raw_txt)))
                self.assertEqual(parse_resp["count"], 2)
                self.assertEqual(parse_resp["moments"][0]["hook_text"], "N3ON tells Nevaeh something unexpected.")
            finally:
                with jobs_lock:
                    jobs.pop(job.id, None)

            job.moments = parsed
            with patch.object(assembler, "_generate_hooks_for_moments", side_effect=AssertionError("Hook LLM must not rewrite provided TXT captions")):
                rendered_paths = assembler.render_approved_moments(job)
            self.assertEqual(len(rendered_paths), 2)
            for p in rendered_paths:
                self.assertTrue(os.path.isfile(p))

    def test_25_cached_facecam_reused_for_lowres_scan_custom_gameplay(self):
        """Ensure custom split_50 checks cached 1080p facecam against detect_video_info and falls back to FacecamDetector if skipped."""
        from unittest.mock import patch
        from backend.services.media_cache import MediaCache

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scan_mp4 = str(tmp_path / "kick_scan.mp4")
            hd_clip = str(tmp_path / "kick_hd.mp4")
            gp_clip = str(tmp_path / "gp.mp4")
            Path(scan_mp4).write_bytes(b"scan")
            Path(hd_clip).write_bytes(b"hd")
            Path(gp_clip).write_bytes(b"gp")

            assembler = ClipAssembler(
                output_dir=str(tmp_path / "out"),
                temp_dir=str(tmp_path / "tmp"),
                cache=MediaCache(cache_dir=tmp_path / "cache"),
            )
            src_key = "url_scan_test_25"
            assembler.cache.update_meta(src_key, facecam={"x": 1377, "y": 769, "w": 530, "h": 298}, facecam_v=2)

            job = ClipJob(
                id="kickfc25",
                source_video_path=scan_mp4,
                video_duration=100.0,
                moments=[
                    Moment(
                        id="m1",
                        start_time=10.0,
                        end_time=35.0,
                        score=1.0,
                        category="custom",
                        description="test",
                        transcript_segment="test speech",
                        hook_text="LosPollos reacts",
                    )
                ],
                input=VideoInput(
                    source_type=VideoSourceType.KICK,
                    url="https://kick.com/lospollostv/videos/test-25",
                    clip_config=ClipConfig(
                        layout_mode=LayoutMode.SPLIT_50,
                        enable_facecam=True,
                        enable_custom_gameplay=True,
                        kick_full_frame_streamer=False,
                        gameplay_paths=[gp_clip],
                    ),
                ),
            )

            captured_fc = []

            def fake_probe(path):
                if path == hd_clip:
                    return {"width": 1920, "height": 1080, "duration": 29.0, "fps": 30.0}
                if path == gp_clip:
                    return {"width": 1920, "height": 1080, "duration": 60.0, "fps": 30.0}
                return {"width": 284, "height": 160, "duration": 100.0, "fps": 30.0}

            def fake_create(j, m, i, src, tr, **kwargs):
                captured_fc.append(kwargs.get("facecam_crop"))
                out_p = str(tmp_path / f"out_{i}.mp4")
                Path(out_p).write_bytes(b"mp4")
                return out_p

            # Case 1: Cached 1080p facecam (530x298) must be reused despite 284x160 scan video_info
            with patch.object(assembler, "_source_cache_key", return_value=src_key), \
                 patch.object(assembler.video_processor, "probe_video", side_effect=fake_probe), \
                 patch("backend.services.downloader.VideoDownloader.download_clip_section", return_value=hd_clip), \
                 patch.object(assembler, "_create_single_clip", side_effect=fake_create), \
                 patch("backend.services.facecam_detector.FacecamDetector.detect_for_clip", side_effect=lambda *a, **kw: a[3]):
                assembler._render_moments(
                    job,
                    source_path=scan_mp4,
                    transcript=[],
                    video_info={"width": 284, "height": 160, "duration": 100.0},
                    cached_meta=assembler.cache.load_meta(src_key),
                    exact_bounds=True,
                )
            self.assertEqual(captured_fc, [{"x": 1377, "y": 769, "w": 530, "h": 298}])

            # Case 2: Oversized cached facecam (even with facecam_v=2) falls through to FacecamDetector instead of None
            captured_fc.clear()
            assembler.cache.update_meta(src_key, facecam={"x": 0, "y": 0, "w": 1900, "h": 1000}, facecam_v=2)
            det_ok = {"x": 50, "y": 40, "w": 360, "h": 270, "confidence": 0.92, "success": True}
            with patch.object(assembler, "_source_cache_key", return_value=src_key), \
                 patch.object(assembler.video_processor, "probe_video", side_effect=fake_probe), \
                 patch("backend.services.downloader.VideoDownloader.download_clip_section", return_value=hd_clip), \
                 patch.object(assembler, "_create_single_clip", side_effect=fake_create), \
                 patch("backend.services.facecam_detector.FacecamDetector.detect_from_video", return_value=det_ok) as mock_det, \
                 patch("backend.services.facecam_detector.FacecamDetector.detect_for_clip", side_effect=lambda *a, **kw: a[3]):
                assembler._render_moments(
                    job,
                    source_path=scan_mp4,
                    transcript=[],
                    video_info={"width": 284, "height": 160, "duration": 100.0},
                    cached_meta=assembler.cache.load_meta(src_key),
                    exact_bounds=True,
                )
            mock_det.assert_called_once()
            self.assertEqual(captured_fc, [{"x": 50, "y": 40, "w": 360, "h": 270}])

            # Case 3: Legacy unversioned cached facecam (no facecam_v) in standard split_50 is ignored and re-detected
            captured_fc.clear()
            legacy_key = "url_legacy_test_25"
            assembler.cache.update_meta(
                legacy_key,
                facecam={"x": 993, "y": 354, "w": 644, "h": 484},
                facecam_embedding=[0.25] * 512,
            )
            std_job = job.model_copy(deep=True)
            std_job.input.clip_config.enable_custom_gameplay = False
            std_det = {
                "x": 0, "y": 400, "w": 420, "h": 280,
                "confidence": 0.97, "success": True,
                "face_embedding": [0.5] * 512,
            }
            with patch.object(assembler, "_source_cache_key", return_value=legacy_key), \
                 patch.object(assembler.video_processor, "probe_video", side_effect=fake_probe), \
                 patch("backend.services.downloader.VideoDownloader.download_clip_section", return_value=hd_clip), \
                 patch.object(assembler, "_create_single_clip", side_effect=fake_create), \
                 patch("backend.services.facecam_detector.FacecamDetector.detect_from_video", return_value=std_det) as mock_std_det, \
                 patch("backend.services.facecam_detector.FacecamDetector.detect_for_clip", side_effect=lambda *a, **kw: a[3]):
                assembler._render_moments(
                    std_job,
                    source_path=scan_mp4,
                    transcript=[],
                    video_info={"width": 284, "height": 160, "duration": 100.0},
                    cached_meta=assembler.cache.load_meta(legacy_key),
                    exact_bounds=True,
                )
            mock_std_det.assert_called_once()
            self.assertEqual(captured_fc, [{"x": 0, "y": 400, "w": 420, "h": 280}])
            re_meta = assembler.cache.load_meta(legacy_key)
            self.assertEqual(re_meta.get("facecam_v"), 2)
            self.assertEqual(re_meta.get("facecam"), {"x": 0, "y": 400, "w": 420, "h": 280})

    def test_26_multiface_react_identity_locked_split50(self):
        """Verify corner PIP beats 2 big central faces and identity lock keeps main streamer on top 50% across screen changes."""
        import cv2
        import numpy as np
        from unittest.mock import patch
        from backend.services.media_cache import MediaCache

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            react_mp4 = str(tmp_path / "react_3people.mp4")
            w, h = 960, 540
            vw = cv2.VideoWriter(react_mp4, cv2.VideoWriter_fourcc(*"mp4v"), 10.0, (w, h))
            # Synthetic 3-person react frame:
            # - Corner PIP inset on left (x=20..220, y=180..340) with sharp bright border
            # - Two bigger non-bordered central scene faces around x=360 and x=620
            corner_face = {"x": 85, "y": 215, "w": 46, "h": 54, "score": 0.62}
            center_a = {"x": 340, "y": 140, "w": 115, "h": 135, "score": 0.93}
            center_b = {"x": 570, "y": 135, "w": 120, "h": 140, "score": 0.91}
            for _ in range(12):
                fr = np.full((h, w, 3), 45, dtype=np.uint8)
                # Bordered corner inset box
                cv2.rectangle(fr, (20, 180), (220, 340), (18, 22, 28), -1)
                cv2.rectangle(fr, (20, 180), (220, 340), (240, 240, 240), 2)
                vw.write(fr)
            vw.release()

            det = FacecamDetector()
            main_vec = np.zeros(512, dtype=np.float32)
            main_vec[0] = 1.0
            stranger_a = np.zeros(512, dtype=np.float32)
            stranger_a[1] = 1.0
            stranger_b = np.zeros(512, dtype=np.float32)
            stranger_b[2] = 1.0

            def fake_embed(frame, face_box):
                cx = face_box["x"] + face_box["w"] * 0.5
                if cx < 250:
                    return main_vec
                if cx < 500:
                    return stranger_a
                return stranger_b

            # 1) Initial VOD detection picks the bordered corner inset over the 2 higher-score center faces
            with patch.object(det.face_detector, "detect", return_value=[center_a, center_b, corner_face]), \
                 patch.object(FacecamDetector, "extract_face_embedding", side_effect=fake_embed):
                init_det = det.detect_from_video(react_mp4)
            self.assertIsNotNone(init_det)
            self.assertLess(init_det["x"] + init_det["w"] * 0.5, 250)
            self.assertEqual(len(init_det["face_embedding"]), 512)
            base_crop = {"x": init_det["x"], "y": init_det["y"], "w": init_det["w"], "h": init_det["h"]}

            # 2) Screen with ONLY the 2 strangers must NOT hijack base_crop onto stranger faces
            with patch.object(det.face_detector, "detect", return_value=[center_a, center_b]), \
                 patch.object(FacecamDetector, "extract_face_embedding", side_effect=fake_embed):
                held = det.detect_for_clip(
                    react_mp4, 0.0, 1.0, base_crop, main_face_embedding=init_det["face_embedding"]
                )
            self.assertEqual(held, base_crop)

            # 3) Main streamer moves to bottom-right (while 2 strangers remain in middle) -> follows ONLY main streamer
            moved_main_mp4 = str(tmp_path / "moved_corner.mp4")
            vw2 = cv2.VideoWriter(moved_main_mp4, cv2.VideoWriter_fourcc(*"mp4v"), 10.0, (w, h))
            moved_corner_face = {"x": 790, "y": 370, "w": 52, "h": 62, "score": 0.65}
            for _ in range(10):
                fr = np.full((h, w, 3), 45, dtype=np.uint8)
                cv2.rectangle(fr, (720, 340), (940, 520), (18, 22, 28), -1)
                cv2.rectangle(fr, (720, 340), (940, 520), (240, 240, 240), 2)
                vw2.write(fr)
            vw2.release()

            def fake_embed_moved(frame, face_box):
                cx = face_box["x"] + face_box["w"] * 0.5
                return main_vec if cx > 700 else stranger_a

            with patch.object(det.face_detector, "detect", return_value=[center_a, center_b, moved_corner_face]), \
                 patch.object(FacecamDetector, "extract_face_embedding", side_effect=fake_embed_moved):
                tracked = det.detect_for_clip(
                    moved_main_mp4, 0.0, 1.0, base_crop, main_face_embedding=init_det["face_embedding"]
                )
            self.assertGreater(tracked["x"], 680)
            self.assertGreater(tracked["y"], 300)

            # 4) Standard 50/50 mode (enable_custom_gameplay=False) persists facecam_embedding and passes it to detect_for_clip
            assembler = ClipAssembler(
                output_dir=str(tmp_path / "out"),
                temp_dir=str(tmp_path / "tmp"),
                cache=MediaCache(cache_dir=tmp_path / "cache"),
            )
            src_key = "local_react_split50_26"
            job = ClipJob(
                id="split26",
                source_video_path=react_mp4,
                video_duration=1.2,
                moments=[
                    Moment(
                        id="m1",
                        start_time=0.0,
                        end_time=1.0,
                        score=1.0,
                        category="custom",
                        description="react test",
                        transcript_segment="yo look at this",
                        hook_text="Wait for his reaction",
                    )
                ],
                input=VideoInput(
                    source_type=VideoSourceType.LOCAL,
                    file_path=react_mp4,
                    clip_config=ClipConfig(
                        layout_mode=LayoutMode.SPLIT_50,
                        enable_facecam=True,
                        enable_custom_gameplay=False,
                    ),
                ),
            )
            seen_emb_args = []

            def fake_clip_det(v_p, ws, we, bc, **kw):
                seen_emb_args.append(kw.get("main_face_embedding"))
                return bc

            def fake_create(j, m, i, src, tr, **kwargs):
                out_p = str(tmp_path / f"split50_{i}.mp4")
                Path(out_p).write_bytes(b"mp4")
                return out_p

            det_payload = {
                "x": 20, "y": 180, "w": 200, "h": 160,
                "confidence": 0.98, "success": True,
                "face_embedding": init_det["face_embedding"],
            }
            with patch.object(assembler, "_source_cache_key", return_value=src_key), \
                 patch.object(assembler.video_processor, "probe_video", return_value={"width": w, "height": h, "duration": 1.2, "fps": 10.0}), \
                 patch("backend.services.facecam_detector.FacecamDetector.detect_from_video", return_value=det_payload), \
                 patch("backend.services.facecam_detector.FacecamDetector.detect_for_clip", side_effect=fake_clip_det), \
                 patch.object(assembler, "_create_single_clip", side_effect=fake_create):
                assembler._render_moments(
                    job,
                    source_path=react_mp4,
                    transcript=[],
                    video_info={"width": w, "height": h, "duration": 1.2, "fps": 10.0},
                    cached_meta={},
                    exact_bounds=True,
                )
            saved_meta = assembler.cache.load_meta(src_key)
            self.assertEqual(saved_meta.get("facecam"), {"x": 20, "y": 180, "w": 200, "h": 160})
            self.assertEqual(len(saved_meta.get("facecam_embedding") or []), 512)
            self.assertEqual(seen_emb_args, [init_det["face_embedding"]])

    def test_27_live_progress_telemetry_speed_and_render_stats(self):
        from unittest.mock import patch
        from backend.services.downloader import VideoDownloader
        from backend.services.media_cache import MediaCache
        from backend.models.schemas import JobStatus
        import backend.main as backend_main

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1) Downloader progress hook emits real speed/bytes for 4-arg callbacks and stays safe for 3-arg
            dl = VideoDownloader(output_dir=str(tmp_path / "dl"))
            four_events = []
            hook4 = dl._make_progress_hook(
                "1080p VOD",
                lambda p, s, m, t=None: four_events.append((p, s, m, t)),
            )
            hook4({
                "status": "downloading",
                "downloaded_bytes": 12 * 1024 * 1024,
                "total_bytes": 48 * 1024 * 1024,
                "speed": 6.5 * 1024 * 1024,
                "eta": 5,
                "fragment_index": 3,
                "fragment_count": 12,
            })
            self.assertEqual(len(four_events), 1)
            _, st, msg, tel = four_events[0]
            self.assertEqual(st, "downloading")
            self.assertIn("MB/s", msg)
            self.assertAlmostEqual(tel["speed_bps"], 6.5 * 1024 * 1024, places=1)
            self.assertEqual(tel["downloaded_bytes"], 12 * 1024 * 1024)
            self.assertEqual(tel["total_bytes"], 48 * 1024 * 1024)
            self.assertEqual(tel["dl_eta_sec"], 5)

            three_events = []
            hook3 = dl._make_progress_hook(
                "1080p VOD",
                lambda p, s, m: three_events.append((p, s, m)),
            )
            hook3({
                "status": "downloading",
                "downloaded_bytes": 4 * 1024 * 1024,
                "total_bytes": 16 * 1024 * 1024,
                "speed": 2.0 * 1024 * 1024,
            })
            self.assertEqual(len(three_events), 1)

            # 2) main.update_progress merges telemetry, deduplicates noisy MB ticks, maps fetching_sections, and resets stale speed
            job_id = "tel27"
            job = ClipJob(
                id=job_id,
                input=VideoInput(
                    source_type=VideoSourceType.LOCAL,
                    file_path="dummy.mp4",
                    clip_config=ClipConfig(),
                ),
            )
            backend_main.jobs[job_id] = job
            try:
                backend_main.update_progress(
                    job_id,
                    0.73,
                    "fetching_sections",
                    "Downloading 1080p clips (0/2)",
                    telemetry={"speed_bps": 5_000_000.0, "sections_total": 2, "sections_done": 0, "active_downloads": 2},
                )
                self.assertEqual(job.status, JobStatus.ASSEMBLING_CLIPS)
                backend_main.update_progress(
                    job_id,
                    0.75,
                    "fetching_sections",
                    "12.0 MB fetched @ 5.0 MB/s (1/2)",
                    telemetry={"speed_bps": 5_242_880.0, "sections_done": 1},
                )
                # Noisy byte tick on same step should not bloat activity_log
                self.assertEqual(len(job.telemetry.get("activity_log", [])), 1)
                self.assertEqual(job.telemetry["sections_total"], 2)
                self.assertEqual(job.telemetry["sections_done"], 1)

                backend_main.update_progress(
                    job_id,
                    0.82,
                    "assembling",
                    "Rendered clip 1/2",
                    telemetry={"clips_done": 1, "clips_total": 2, "encoder": "nvenc"},
                )
                self.assertEqual(job.telemetry["speed_bps"], 0.0)
                self.assertEqual(job.telemetry["active_downloads"], 0)
                self.assertEqual(len(job.telemetry.get("activity_log", [])), 2)
            finally:
                backend_main.jobs.pop(job_id, None)

            # 3) ClipAssembler._render_moments emits render telemetry and honors 3-arg & 4-arg callbacks
            assembler = ClipAssembler(
                output_dir=str(tmp_path / "out"),
                temp_dir=str(tmp_path / "tmp"),
                cache=MediaCache(cache_dir=tmp_path / "cache"),
            )
            src_mp4 = str(tmp_path / "src.mp4")
            Path(src_mp4).write_bytes(b"mp4")
            r_job = ClipJob(
                id="ren27",
                source_video_path=src_mp4,
                video_duration=20.0,
                moments=[
                    Moment(
                        id="m1",
                        start_time=1.0,
                        end_time=6.0,
                        score=0.9,
                        category="custom",
                        description="d",
                        transcript_segment="line",
                        hook_text="hook",
                    )
                ],
                input=VideoInput(
                    source_type=VideoSourceType.LOCAL,
                    file_path=src_mp4,
                    clip_config=ClipConfig(layout_mode=LayoutMode.SPLIT_50, enable_facecam=False),
                ),
            )

            def fake_create(j, m, i, src, tr, **kwargs):
                out_p = str(tmp_path / f"ren_{i}.mp4")
                Path(out_p).write_bytes(b"clip")
                return out_p

            render_tels = []
            three_arg_only = []
            with patch.object(assembler, "_source_cache_key", return_value="local_tel27"), \
                 patch.object(assembler.video_processor, "probe_video", return_value={"width": 1920, "height": 1080, "duration": 20.0, "fps": 30.0}), \
                 patch.object(assembler, "_create_single_clip", side_effect=fake_create):
                assembler._render_moments(
                    r_job,
                    source_path=src_mp4,
                    transcript=[],
                    video_info={"width": 1920, "height": 1080, "duration": 20.0, "fps": 30.0},
                    cached_meta={},
                    progress_callback=lambda p, s, m, t=None: render_tels.append((s, t)),
                    exact_bounds=True,
                )
                assembler._render_moments(
                    r_job,
                    source_path=src_mp4,
                    transcript=[],
                    video_info={"width": 1920, "height": 1080, "duration": 20.0, "fps": 30.0},
                    cached_meta={},
                    progress_callback=lambda p, s, m: three_arg_only.append((p, s, m)),
                    exact_bounds=True,
                )

            tels = [t for _, t in render_tels if isinstance(t, dict)]
            self.assertTrue(any(t.get("clips_done") == 1 and t.get("clips_total") == 1 for t in tels))
            self.assertTrue(any(t.get("resolution") == "1080×1920" for t in tels))
            self.assertGreaterEqual(len(three_arg_only), 1)


if __name__ == "__main__":
    unittest.main()
