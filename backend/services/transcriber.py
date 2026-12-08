import gc
import json
import logging
import math
import os
import re
import subprocess
import sys
import wave
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

if sys.platform == 'win32':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')

from faster_whisper import BatchedInferencePipeline, WhisperModel
from backend.paths import FFMPEG_PATH, FFPROBE_PATH, WHISPER_DIR
from backend.services.media_cache import (
    DEFAULT_WHISPER_CREATOR_HOTWORDS,
    fix_transcript_creator_spelling,
)

logger = logging.getLogger(__name__)


class Transcriber:
    def __init__(self, model_size: str = "medium", device: str = "cuda", compute_type: str = "float16"):
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self.model: Optional[WhisperModel] = None
        self.batched_model: Optional[BatchedInferencePipeline] = None

    def _ensure_model(self):
        """Lazily load faster-whisper model with CUDA support and CPU int8 fallback."""
        if self.model is not None:
            return

        WHISPER_DIR.mkdir(parents=True, exist_ok=True)
        local_snap = WHISPER_DIR / "models--Systran--faster-whisper-medium" / "snapshots" / "main"
        model_path = str(local_snap) if (local_snap / "model.bin").exists() else self.model_size

        try:
            logger.info(f"Loading Whisper model: {model_path} on {self.device}")
            self.model = WhisperModel(
                model_path,
                device=self.device,
                compute_type=self.compute_type,
                download_root=str(WHISPER_DIR),
            )
            self.batched_model = BatchedInferencePipeline(model=self.model) if self.device == "cuda" else None
            logger.info("Whisper model loaded successfully")
        except Exception as e:
            logger.warning(f"CUDA load failed, trying CPU: {e}")
            self.device = "cpu"
            self.compute_type = "int8"
            self.batched_model = None
            self.model = WhisperModel(
                model_path,
                device=self.device,
                compute_type=self.compute_type,
                download_root=str(WHISPER_DIR),
            )
            logger.info("Whisper model loaded on CPU")

    def unload(self):
        """Release Whisper model reference so subsequent LLM/NVENC steps have maximum VRAM."""
        self.batched_model = None
        if self.model is not None:
            self.model = None
            gc.collect()
            logger.info("Whisper model unloaded")

    @staticmethod
    def _split_segment_into_sentences(seg_start: float, seg_end: float, seg_text: str, words: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Restore natural sentence segments from batched VAD chunks using exact word timestamps."""
        if not words:
            text = seg_text.strip()
            return [{'start': seg_start, 'end': seg_end, 'text': text, 'words': []}] if text else []

        sentences: List[Dict[str, Any]] = []
        cur_words: List[Dict[str, Any]] = []
        for idx, word in enumerate(words):
            cur_words.append(word)
            raw_w = str(word.get('word') or '').strip()
            next_gap = (
                float(words[idx + 1]['start']) - float(word['end'])
                if idx + 1 < len(words)
                else 999.0
            )
            span = float(word['end']) - float(cur_words[0]['start'])
            if raw_w.endswith(('.', '!', '?')) or next_gap > 0.7 or (len(cur_words) >= 14 and span >= 4.0):
                text = ''.join(str(w['word']) for w in cur_words).strip()
                if text:
                    sentences.append({
                        'start': float(cur_words[0]['start']),
                        'end': float(cur_words[-1]['end']),
                        'text': text,
                        'words': cur_words,
                    })
                cur_words = []

        if cur_words:
            text = ''.join(str(w['word']) for w in cur_words).strip()
            if text:
                sentences.append({
                    'start': float(cur_words[0]['start']),
                    'end': float(cur_words[-1]['end']),
                    'text': text,
                    'words': cur_words,
                })
        return sentences

    _HALLUCINATION_RE = re.compile(
        r"^(?:[\[(]?(?:music|applause|laughter|sfx|sound|silence|cheering|noise)[\])]?|[♪♫\s.!,?]+)$",
        re.IGNORECASE,
    )

    @staticmethod
    def _load_wav_pcm(audio_path: str) -> Tuple[Optional[np.ndarray], Optional[np.ndarray], int]:
        """Load 16-bit WAV samples normalized to [-1, 1] and return (mid, side, sample_rate)."""
        try:
            with wave.open(audio_path, "rb") as wf:
                if wf.getsampwidth() != 2 or wf.getnframes() <= 0:
                    return None, None, 0
                sr = wf.getframerate()
                ch = wf.getnchannels()
                raw = wf.readframes(wf.getnframes())
            pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            if ch >= 2:
                st = pcm.reshape(-1, ch)
                mid = 0.5 * (st[:, 0] + st[:, 1])
                side = 0.5 * (st[:, 0] - st[:, 1])
                return mid, side, sr
            return pcm, None, sr
        except Exception:
            return None, None, 0

    @staticmethod
    def _segment_rms(pcm: Optional[np.ndarray], sr: int, start: float, end: float) -> float:
        if pcm is None or sr <= 0:
            return 0.0
        s_idx = max(0, int(float(start) * sr))
        e_idx = min(len(pcm), int(float(end) * sr))
        if e_idx <= s_idx:
            return 0.0
        seg = pcm[s_idx:e_idx]
        return float(np.sqrt(np.mean(seg * seg)))

    @staticmethod
    def _segment_timbre(mid: Optional[np.ndarray], sr: int, start: float, end: float) -> Optional[np.ndarray]:
        """Compute L2-normalized 20-band log-spectral vocal timbre vector over voiced frames."""
        if mid is None or sr <= 0:
            return None
        s_idx = max(0, int(float(start) * sr))
        e_idx = min(len(mid), int(float(end) * sr))
        seg = mid[s_idx:e_idx]
        win = max(64, int(0.04 * sr))
        hop = max(32, int(0.02 * sr))
        if len(seg) < win:
            return None
        hann = np.hanning(win)
        freqs = np.fft.rfftfreq(win, 1.0 / sr)
        edges = np.geomspace(120.0, min(4500.0, sr * 0.45), 21)
        band_masks = [(freqs >= edges[k]) & (freqs < edges[k + 1]) for k in range(20)]
        bands = []
        for pos in range(0, len(seg) - win + 1, hop):
            frame = seg[pos:pos + win]
            if float(np.sqrt(np.mean(frame * frame))) < 0.015:
                continue
            spec = np.abs(np.fft.rfft(frame * hann)) ** 2
            vec = np.array(
                [math.log10(float(np.mean(spec[m])) + 1e-8) if np.any(m) else -8.0 for m in band_masks],
                dtype=np.float32,
            )
            bands.append(vec - float(np.mean(vec)))
        if not bands:
            return None
        proto = np.mean(bands, axis=0)
        norm = float(np.linalg.norm(proto))
        return proto / norm if norm > 1e-8 else None

    @staticmethod
    def _segment_pitch_hz(mid: Optional[np.ndarray], sr: int, start: float, end: float) -> float:
        """Estimate median fundamental vocal pitch (F0 in Hz) using CPU autocorrelation."""
        if mid is None or sr < 4000:
            return 0.0
        s_idx = max(0, int(float(start) * sr))
        e_idx = min(len(mid), int(float(end) * sr))
        seg = mid[s_idx:e_idx]
        win = max(256, int(0.05 * sr))
        hop = max(128, int(0.025 * sr))
        if len(seg) < win:
            return 0.0
        min_lag = max(4, int(sr / 330.0))
        max_lag = min(win - 2, int(sr / 70.0))
        if max_lag <= min_lag:
            return 0.0
        pitches: List[float] = []
        for pos in range(0, len(seg) - win + 1, hop):
            frame = seg[pos:pos + win]
            energy = float(np.dot(frame, frame))
            if energy < 1e-4 or float(np.sqrt(energy / win)) < 0.015:
                continue
            frame_z = frame - float(np.mean(frame))
            ac = np.correlate(frame_z, frame_z, mode="full")[win - 1:]
            zero_val = float(ac[0])
            if zero_val <= 1e-8:
                continue
            search = ac[min_lag:max_lag + 1]
            if search.size == 0:
                continue
            best_rel = int(np.argmax(search))
            clarity = float(search[best_rel]) / zero_val
            if clarity >= 0.42:
                lag = min_lag + best_rel
                pitches.append(float(sr) / float(lag))
        if len(pitches) < 2:
            return 0.0
        return float(np.median(pitches))

    @classmethod
    def annotate_speaker_turns(cls, segments: List[Dict[str, Any]], audio_path: Optional[str]) -> List[Dict[str, Any]]:
        """Tag foreground segments with zero-VRAM CPU speaker labels (SPK_0, SPK_1, or UNKNOWN)."""
        if not segments:
            return segments
        if not audio_path or not os.path.isfile(audio_path):
            for seg in segments:
                seg.setdefault("speaker_id", "UNKNOWN")
            return segments

        mid, _, sr = cls._load_wav_pcm(audio_path)
        if mid is None or sr <= 0:
            for seg in segments:
                seg.setdefault("speaker_id", "UNKNOWN")
            return segments

        feats: List[Tuple[int, float, Optional[np.ndarray], float]] = []
        for idx, seg in enumerate(segments):
            st = float(seg.get("start", 0.0) or 0.0)
            en = float(seg.get("end", st) or st)
            dur = max(0.0, en - st)
            if dur < 0.55:
                seg["speaker_id"] = "UNKNOWN"
                continue
            timbre = cls._segment_timbre(mid, sr, st, en)
            pitch = cls._segment_pitch_hz(mid, sr, st, en)
            if timbre is None and pitch <= 0.0:
                seg["speaker_id"] = "UNKNOWN"
                continue
            feats.append((idx, dur, timbre, pitch))

        if not feats:
            return segments

        # Sequential centroid clustering over timbre + log2(pitch) (max 3 speakers so noise never fractures)
        clusters: List[Dict[str, Any]] = []
        raw_assignments: Dict[int, int] = {}

        def _distance_ok(c: Dict[str, Any], timbre: Optional[np.ndarray], pitch: float) -> Tuple[bool, float]:
            c_timbre = c["timbre_sum"]
            c_norm = float(np.linalg.norm(c_timbre))
            sim = 1.0
            if timbre is not None and c_norm > 1e-8:
                sim = float(np.dot(timbre, c_timbre / c_norm))
            oct_diff = 0.0
            if pitch > 0.0 and c["pitches"]:
                med_p = float(np.median(c["pitches"]))
                oct_diff = abs(math.log2(max(40.0, pitch) / max(40.0, med_p)))
            same = (sim >= 0.80 and oct_diff <= 0.34) or (timbre is None and oct_diff <= 0.25)
            score = (1.0 - sim) + oct_diff * 0.85
            return same, score

        for seg_idx, dur, timbre, pitch in feats:
            best_cid = -1
            best_score = 999.0
            for cid, cl in enumerate(clusters):
                same, sc = _distance_ok(cl, timbre, pitch)
                if same and sc < best_score:
                    best_score = sc
                    best_cid = cid

            if best_cid == -1:
                if len(clusters) < 3 and (dur >= 1.1 or not clusters):
                    cid = len(clusters)
                    clusters.append({
                        "cid": cid,
                        "dur": dur,
                        "count": 1,
                        "timbre_sum": timbre.copy() if timbre is not None else np.zeros(20, dtype=np.float32),
                        "pitches": [pitch] if pitch > 0.0 else [],
                    })
                    raw_assignments[seg_idx] = cid
                else:
                    raw_assignments[seg_idx] = -1  # Ambiguous / short interjection
            else:
                cl = clusters[best_cid]
                cl["dur"] += dur
                cl["count"] += 1
                if timbre is not None:
                    cl["timbre_sum"] = cl["timbre_sum"] + timbre
                if pitch > 0.0:
                    cl["pitches"].append(pitch)
                raw_assignments[seg_idx] = best_cid

        # Merge tiny singleton clusters into nearest valid cluster or UNKNOWN, then rank SPK_0 by total speech time
        valid_clusters = [c for c in clusters if c["count"] >= 2 or (len(clusters) == 1 and c["count"] >= 1)]
        valid_clusters.sort(key=lambda c: c["dur"], reverse=True)
        cid_map = {c["cid"]: f"SPK_{rank}" for rank, c in enumerate(valid_clusters)}

        for idx, seg in enumerate(segments):
            raw_cid = raw_assignments.get(idx, -1)
            seg["speaker_id"] = cid_map.get(raw_cid, "UNKNOWN")
        return segments

    def _filter_background_segments(
        self,
        segment_list: List[Any],
        audio_path: str,
    ) -> List[Any]:
        """Keep only foreground streamer voice segments, filtering out game/NPC dialogue & hallucinations."""
        if not segment_list:
            return segment_list

        mid, side, sr = self._load_wav_pcm(audio_path)
        has_stereo = side is not None and float(np.max(np.abs(side))) > 0.002
        seg_metrics: List[Tuple[Any, float, float, Optional[np.ndarray], float]] = []
        valid_rms: List[float] = []

        for seg in segment_list:
            text = str(getattr(seg, "text", "") or "").strip()
            if not text or self._HALLUCINATION_RE.fullmatch(text):
                continue

            no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            avg_logprob = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
            if no_speech > 0.65 or avg_logprob < -1.15:
                continue

            words = getattr(seg, "words", None) or []
            probs = [float(getattr(w, "probability", 1.0) or 0.0) for w in words]
            mean_word_prob = (sum(probs) / len(probs)) if probs else 1.0

            st = float(getattr(seg, "start", 0.0))
            en = float(getattr(seg, "end", 0.0))
            mrms = self._segment_rms(mid, sr, st, en)
            srms = self._segment_rms(side, sr, st, en) if has_stereo else 0.0
            sm_ratio = (srms / max(1e-6, mrms)) if (has_stereo and mrms > 0.0) else 0.0
            timbre = self._segment_timbre(mid, sr, st, en)
            if mrms > 0.0:
                valid_rms.append(mrms)
            seg_metrics.append((seg, mrms, sm_ratio, timbre, mean_word_prob))

        fg_rms = float(np.percentile(valid_rms, 85)) if len(valid_rms) >= 2 else 0.0
        anchors = [
            t for _, mr, sm, t, _ in seg_metrics
            if t is not None and fg_rms > 0.012 and mr >= fg_rms * 0.65 and (not has_stereo or sm <= 0.18)
        ]
        proto: Optional[np.ndarray] = None
        if len(anchors) >= 3:
            raw_proto = np.mean(anchors, axis=0)
            p_norm = float(np.linalg.norm(raw_proto))
            if p_norm > 1e-8:
                proto = raw_proto / p_norm

        filtered: List[Any] = []
        dropped = 0
        for seg, mrms, sm_ratio, timbre, mean_word_prob in seg_metrics:
            if fg_rms > 0.012 and mrms > 0.0:
                rel = mrms / fg_rms
                avg_lp = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
                if rel < 0.44:
                    dropped += 1
                    continue
                if has_stereo and sm_ratio > 0.36 and rel < 0.65:
                    dropped += 1
                    continue
                if proto is not None and timbre is not None:
                    sim = float(np.dot(timbre, proto))
                    if rel < 0.56 and (sim < 0.72 or mean_word_prob < 0.65 or avg_lp < -0.75):
                        dropped += 1
                        continue
            filtered.append(seg)

        if dropped:
            logger.info(
                "Filtered %d game/background voice segments (fg_rms=%.4f, stereo=%s, anchors=%d)",
                dropped,
                fg_rms,
                has_stereo,
                len(anchors),
            )
        return filtered

    def transcribe(
        self,
        audio_path: str,
        language: Optional[str] = None,
        progress_callback=None,
        hotwords: Optional[str] = None,
        annotate_speakers: bool = True,
    ) -> List[Dict[str, Any]]:
        """Transcribe foreground streamer speech and return word-level sentence segments."""
        self._ensure_model()

        if progress_callback:
            progress_callback(0.1, "transcribing", "Starting transcription...")

        vad_opts = dict(
            threshold=0.58,
            min_speech_duration_ms=250,
            min_silence_duration_ms=450,
            speech_pad_ms=180,
        )
        resolved_hotwords = (
            DEFAULT_WHISPER_CREATOR_HOTWORDS
            if hotwords is None
            else str(hotwords).strip()
        )
        transcribe_kwargs = dict(
            language=language,
            beam_size=5,
            word_timestamps=True,
            vad_filter=True,
            vad_parameters=vad_opts,
            no_speech_threshold=0.55,
            log_prob_threshold=-0.85,
            condition_on_previous_text=False,
            hallucination_silence_threshold=1.5,
        )
        if resolved_hotwords:
            transcribe_kwargs["hotwords"] = resolved_hotwords

        # Feed centered mono track directly into Whisper when 16kHz stereo WAV is present
        mid_pcm, side_pcm, sr = self._load_wav_pcm(audio_path)
        whisper_input: Any = (
            mid_pcm.astype(np.float32)
            if (mid_pcm is not None and side_pcm is not None and sr == 16000)
            else audio_path
        )

        if self.batched_model is not None:
            try:
                segments, info = self.batched_model.transcribe(
                    whisper_input,
                    batch_size=8,
                    **transcribe_kwargs,
                )
            except Exception as exc:
                logger.warning("Batched Whisper transcribe failed (%s); falling back to standard mode", exc)
                self.batched_model = None
                segments, info = self.model.transcribe(whisper_input, **transcribe_kwargs)
        else:
            segments, info = self.model.transcribe(whisper_input, **transcribe_kwargs)

        raw_segments = list(segments)
        segment_list = self._filter_background_segments(raw_segments, audio_path)
        results = []
        total = max(1, len(segment_list))

        for i, segment in enumerate(segment_list):
            if progress_callback and i % 5 == 0:
                pct = 0.1 + (i / total) * 0.8
                progress_callback(pct, "transcribing", f"Transcribing... {i}/{len(segment_list)} segments")

            words = []
            if segment.words:
                for word in segment.words:
                    words.append({
                        'word': word.word,
                        'start': word.start,
                        'end': word.end,
                        'probability': word.probability
                    })

            results.extend(
                self._split_segment_into_sentences(segment.start, segment.end, segment.text, words)
            )

        if results:
            active_hints = [
                h.strip() for h in (resolved_hotwords or "").split(",") if h.strip()
            ]
            fix_transcript_creator_spelling(results, active_creators=active_hints or None)
            if annotate_speakers:
                self.annotate_speaker_turns(results, audio_path)

        if progress_callback:
            progress_callback(1.0, "transcribing", f"Transcription complete: {len(results)} segments")

        logger.info(f"Transcribed {len(results)} segments, language: {info.language}")
        return results

    def transcribe_long_audio(
        self,
        audio_path: str,
        chunk_duration: int = 1800,
        progress_callback=None,
        hotwords: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Transcribe long audio by splitting into chunks (supports 1-24 hour streams)."""
        if not os.path.exists(audio_path) or os.path.getsize(audio_path) < 1024:
            logger.warning(f"Audio file missing or empty: {audio_path}; returning empty transcript")
            return []

        cmd = [
            FFPROBE_PATH,
            '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            audio_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        try:
            total_duration = float(result.stdout.strip()) if result.stdout.strip() else 0.0
        except ValueError:
            total_duration = 0.0

        if total_duration <= chunk_duration:
            return self.transcribe(audio_path, progress_callback=progress_callback, hotwords=hotwords)

        logger.info(f"Long audio detected ({total_duration:.1f}s), chunking...")

        all_segments = []
        num_chunks = max(1, math.ceil(total_duration / chunk_duration))

        for chunk_idx in range(num_chunks):
            start = chunk_idx * chunk_duration
            end = min((chunk_idx + 1) * chunk_duration, total_duration)
            if end <= start:
                break

            if progress_callback:
                pct = chunk_idx / num_chunks
                progress_callback(pct, "transcribing", f"Transcribing chunk {chunk_idx+1}/{num_chunks}...")

            chunk_path = audio_path.replace('.wav', f'_chunk{chunk_idx}.wav')
            self._extract_audio_chunk(audio_path, chunk_path, start, end)

            if os.path.exists(chunk_path) and os.path.getsize(chunk_path) > 1024:
                chunk_segments = self.transcribe(chunk_path, hotwords=hotwords, annotate_speakers=False)
                for seg in chunk_segments:
                    seg['start'] += start
                    seg['end'] += start
                    for word in seg.get('words', []):
                        word['start'] += start
                        word['end'] += start
                all_segments.extend(chunk_segments)

            try:
                if os.path.exists(chunk_path):
                    os.remove(chunk_path)
            except OSError:
                pass

        if all_segments:
            self.annotate_speaker_turns(all_segments, audio_path)

        if progress_callback:
            progress_callback(1.0, "transcribing", f"Long transcription complete: {len(all_segments)} segments")

        return all_segments

    def _extract_audio_chunk(self, input_path: str, output_path: str, start: float, end: float):
        """Extract audio chunk using ffmpeg."""
        cmd = [
            FFMPEG_PATH, '-y',
            '-ss', str(start),
            '-t', str(end - start),
            '-i', input_path,
            '-vn',
            '-acodec', 'pcm_s16le',
            '-ar', '16000',
            '-ac', '2',
            output_path
        ]
        subprocess.run(cmd, capture_output=True)

    def save_transcript(self, segments: List[Dict], output_path: str):
        """Save transcript to JSON file."""
        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(segments, f, ensure_ascii=False, indent=2)

    def load_transcript(self, input_path: str) -> List[Dict]:
        """Load transcript from JSON file."""
        with open(input_path, 'r', encoding='utf-8') as f:
            return json.load(f)
