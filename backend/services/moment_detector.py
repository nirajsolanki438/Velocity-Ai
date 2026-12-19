import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Dict, List, Optional

from backend.models.schemas import Moment
from backend.paths import FFMPEG_PATH
from backend.services.media_cache import ensure_ollama_running

logger = logging.getLogger(__name__)


class MomentDetector:
    def __init__(self, ollama_url: str = "http://127.0.0.1:11434", model: str = "qwen2.5:7b"):
        self.ollama_url = ollama_url
        self.model = model
        self._ollama_unavailable = False
        self._check_ollama()

    def _check_ollama(self):
        """Verify Ollama is running and model is available (auto-starting local Ollama if stopped)."""
        for attempt in range(2):
            try:
                req = urllib.request.Request(f"{self.ollama_url}/api/tags")
                with urllib.request.urlopen(req, timeout=3) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode('utf-8'))
                        models = data.get('models', [])
                        model_names = [m['name'] for m in models]
                        if self.model not in model_names and not any(m.startswith(self.model) for m in model_names):
                            self._ollama_unavailable = True
                            logger.warning(f"Model {self.model} not found. Available: {model_names}")
                        else:
                            self._ollama_unavailable = False
                            logger.info(f"Ollama ready with model: {self.model}")
                    else:
                        self._ollama_unavailable = True
                        logger.warning("Ollama not responding")
                    return
            except Exception as e:
                if attempt == 0 and ensure_ollama_running(self.ollama_url):
                    continue
                self._ollama_unavailable = True
                logger.warning(f"Ollama check failed: {e}. Will use rule-based fallback.")

    def detect_moments(
        self,
        transcript: List[Dict],
        video_info: Dict,
        config,
        progress_callback=None,
        cancel_check=None,
        pause_check=None,
        source_path: Optional[str] = None,
        scan_start: float = 0.0,
        scan_end: Optional[float] = None,
        audio_peaks: Optional[List[float]] = None,
        known_participants: Optional[List[str]] = None,
        heatmap: Optional[List[Dict]] = None,
    ) -> List[Moment]:
        """Detect interesting moments using rule-based signals, audio loudness spikes, + Ollama."""
        while pause_check and pause_check():
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            time.sleep(0.25)
        if cancel_check and cancel_check():
            raise RuntimeError("Job cancelled by user")
        if progress_callback:
            progress_callback(0.1, "detecting_moments", "Analyzing transcript & audio peaks...")

        requested_model = (getattr(config, "ollama_model", None) or "").strip()
        if requested_model and requested_model != self.model:
            self.model = requested_model
            self._ollama_unavailable = False
            self._check_ollama()

        resolved_peaks: List[float] = list(audio_peaks) if audio_peaks is not None else []
        if audio_peaks is None and source_path and os.path.isfile(source_path):
            resolved_peaks = self._detect_audio_peaks(
                source_path,
                start_offset=float(scan_start or 0.0),
                end_offset=scan_end,
            )

        video_duration = float(video_info.get('duration', 0) or 0)
        candidates = self._find_candidates(
            transcript,
            video_info,
            config,
            audio_peaks=resolved_peaks,
            scan_start=float(scan_start or 0.0),
            scan_end=scan_end,
            heatmap=heatmap,
        )

        if not candidates:
            logger.warning("No candidates available after fallback window generation.")
            if progress_callback:
                progress_callback(1.0, "detecting_moments", "Detected 0 moments")
            return []

        # Prioritize top rule-scored candidates before invoking Ollama so long/30-clip VODs stay fast
        max_ai_candidates = min(max(int(getattr(config, 'target_count', 10)) * 3, 24), 60)
        candidates_sorted = sorted(candidates, key=lambda c: c['score'], reverse=True)[:max_ai_candidates]
        candidates_sorted.sort(key=lambda c: c['start'])

        if progress_callback:
            progress_callback(
                0.3,
                "detecting_moments",
                f"Found {len(candidates_sorted)} candidates, analyzing...",
            )

        moments: List[Moment] = []
        batch_size = 6
        total_batches = max(1, (len(candidates_sorted) - 1) // batch_size + 1)

        for i in range(0, len(candidates_sorted), batch_size):
            while pause_check and pause_check():
                if cancel_check and cancel_check():
                    raise RuntimeError("Job cancelled by user")
                time.sleep(0.25)
            if cancel_check and cancel_check():
                raise RuntimeError("Job cancelled by user")
            batch = candidates_sorted[i:i + batch_size]
            if progress_callback:
                pct = 0.3 + (i / len(candidates_sorted)) * 0.6
                progress_callback(
                    pct,
                    "detecting_moments",
                    f"AI analyzing batch {i // batch_size + 1}/{total_batches}",
                )
            batch_moments = self._analyze_batch(
                batch,
                transcript,
                config,
                video_duration,
                known_participants=known_participants,
            )
            moments.extend(batch_moments)

        moments = self._rank_and_filter(moments, config, video_duration)

        if progress_callback:
            progress_callback(1.0, "detecting_moments", f"Detected {len(moments)} moments")

        return moments

    @staticmethod
    def _detect_audio_peaks(
        source_path: str,
        start_offset: float = 0.0,
        end_offset: Optional[float] = None,
        ffmpeg_path: str = FFMPEG_PATH,
    ) -> List[float]:
        """Scan 1-second RMS audio energy via FFmpeg pipe to detect sudden screams/loud reactions."""
        if not os.path.isfile(ffmpeg_path):
            ffmpeg_path = "ffmpeg"
        cmd = [ffmpeg_path, "-hide_banner", "-loglevel", "error"]
        if start_offset > 0:
            cmd.extend(["-ss", f"{start_offset:.3f}"])
        cmd.extend(["-i", source_path])
        if end_offset is not None and end_offset > start_offset:
            cmd.extend(["-t", f"{end_offset - start_offset:.3f}"])
        cmd.extend(["-vn", "-ac", "1", "-ar", "4000", "-f", "s16le", "pipe:1"])

        try:
            res = subprocess.run(cmd, capture_output=True, timeout=45)
            if res.returncode != 0 or len(res.stdout) < 8000:
                return []
            import numpy as np
            samples = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32)
            usable = (len(samples) // 4000) * 4000
            if usable < 4000:
                return []
            blocks = samples[:usable].reshape(-1, 4000)
            rms = np.sqrt(np.mean(blocks * blocks, axis=1))
            nonzero = rms[rms > 5.0]
            if len(nonzero) < 3:
                return []
            baseline = float(np.median(nonzero))
            p92 = float(np.percentile(nonzero, 92))
            thresh = max(baseline * 2.25, p92, 950.0)
            peak_secs = np.flatnonzero(rms >= thresh)
            if len(peak_secs) == 0:
                return []

            clustered: List[float] = []
            last_t = -999.0
            for sec in peak_secs:
                abs_t = start_offset + float(sec) + 0.5
                if abs_t - last_t >= 12.0:
                    clustered.append(abs_t)
                    last_t = abs_t
            scanned_sec = len(rms)
            peak_cap = max(30, min(90, int(max(1.0, scanned_sec / 3600.0) * 18)))
            logger.info("Detected %d audio loudness spikes for hype/scream boosting", len(clustered[:peak_cap]))
            return clustered[:peak_cap]
        except Exception as exc:
            logger.debug("Audio peak scan skipped: %s", exc)
            return []

    def _find_candidates(
        self,
        transcript: List[Dict],
        video_info: Dict,
        config=None,
        audio_peaks: Optional[List[float]] = None,
        scan_start: float = 0.0,
        scan_end: Optional[float] = None,
        heatmap: Optional[List[Dict]] = None,
    ) -> List[Dict]:
        """Rule-based candidate detection with audio loudness peak boosting & silent scream capture."""
        candidates = []
        video_duration = float(video_info.get('duration', 0) or 0)
        eff_start = max(0.0, float(scan_start or 0.0))
        eff_end = min(video_duration, float(scan_end)) if (scan_end is not None and video_duration > 0) else (
            float(scan_end) if scan_end is not None else video_duration
        )
        min_dur = float(getattr(config, 'min_duration', 15) if config else 15)
        max_dur = float(getattr(config, 'max_duration', 45) if config else 45)
        target_count = int(getattr(config, 'target_count', 10) if config else 10)
        peaks = list(audio_peaks or [])
        hm_peaks = [
            (
                float(h.get('start', h.get('start_time', 0)) or 0),
                float(h.get('end', h.get('end_time', 0)) or 0),
                float(h.get('value', 0) or 0),
            )
            for h in (heatmap or [])
            if isinstance(h, dict) and float(h.get('value', 0) or 0) >= 0.50
        ]

        keywords = {
            'funny': [
                'funny', 'hilarious', 'lol', 'lmao', 'lmfao', 'joke', 'laughing',
                'bro', 'wtf', 'bruh', 'deadass', 'trolling', 'aint no way', "ain't no way", 'wild',
            ],
            'exciting': [
                'insane', 'crazy', 'unbelievable', 'amazing', 'incredible', 'wow', 'omg',
                'no way', 'no shot', 'lets go', "let's go", 'chat', 'clip that', 'clip it', 'cooked',
            ],
            'clutch': [
                'clutch', 'clutched', '1v', 'ace', 'pentakill', 'quadra', 'triple kill',
                'double kill', 'win', 'won', 'one hp', '1 hp', 'killed him', 'got him', 'headshot',
            ],
            'shocking': [
                'shocking', 'unexpected', 'surprised', 'what the', 'holy', 'oh my god',
                'wait what', 'bro what', 'what is that', 'banned', 'scared', 'died',
            ],
            'emotional': ['sad', 'crying', 'tears', 'emotional', 'heartbreaking', 'love', 'sorry'],
            'reaction': ['react', 'reaction', 'look at', 'oh no', 'watch this', 'get out', 'shut up', 'im dead', "i'm dead"],
        }
        laughter_patterns = [r'h[ae]+h[ae]+', r'l[ou]+l', r'xdd+']
        raw_focus = (getattr(config, 'topic_focus', None) or '') if config else ''
        focus_terms = [t.strip().lower() for t in re.split(r'[,;]+', raw_focus) if t.strip()]

        tr_list = list(transcript or [])
        prev_end = -999.0
        prev_spk = "UNKNOWN"
        for idx_s, seg in enumerate(tr_list):
            score = 0.0
            reasons = []
            raw_text = str(seg.get('text', '') or '')
            text = raw_text.lower()
            words = seg.get('words', []) or []
            start = float(seg.get('start', 0) or 0)
            end = float(seg.get('end', start) or start)
            duration = max(0.0, end - start)
            cur_spk = str(seg.get('speaker_id') or 'UNKNOWN').strip() or 'UNKNOWN'

            if focus_terms and any(term in text for term in focus_terms):
                score += 0.3
                reasons.append('topic_focus')

            if peaks and any((start - 4.0) <= pt <= (end + 4.0) for pt in peaks):
                score += 0.32
                reasons.append('audio_peak')

            if hm_peaks and any((start - 3.0) <= h_e and (end + 3.0) >= h_s for h_s, h_e, _ in hm_peaks):
                score += 0.35
                reasons.append('viewer_heatmap')

            # Rapid cross-talk / speaker banter exchange
            if (
                prev_end >= 0.0
                and 0.0 <= (start - prev_end) <= 2.5
                and cur_spk != "UNKNOWN"
                and prev_spk != "UNKNOWN"
                and cur_spk != prev_spk
            ):
                score += 0.16
                reasons.append('speaker_banter')

            # Shock silence: abrupt stunned pause right after a punchy question/exclamation
            if idx_s + 1 < len(tr_list):
                nxt_start = float(tr_list[idx_s + 1].get('start', end) or end)
                pause_gap = nxt_start - end
                if 2.5 <= pause_gap <= 6.5 and ('?' in raw_text or '!' in raw_text) and len(raw_text.split()) >= 4:
                    score += 0.14
                    reasons.append('shock_pause')

            matched_cats = set()
            for category, kws in keywords.items():
                for kw in kws:
                    if kw in text:
                        score += 0.16
                        matched_cats.add(category)
                        reasons.append(f"keyword:{category}:{kw}")
                        if len(matched_cats) >= 3:
                            break

            for pattern in laughter_patterns:
                if re.search(pattern, text):
                    score += 0.22
                    reasons.append('laughter')
                    break

            exclamation_count = raw_text.count('!')
            if exclamation_count >= 1:
                score += min(0.28, 0.12 * exclamation_count)
                reasons.append('exclamation')

            question_count = raw_text.count('?')
            if question_count > 0:
                score += min(0.18, 0.06 * question_count)
                reasons.append('questions')

            if duration > 0 and words:
                wps = len(words) / duration
                if wps > 2.6:
                    score += 0.14
                    reasons.append('fast_speech')
                if (start - prev_end) <= 1.2 and duration <= 4.0 and wps >= 2.2:
                    score += 0.1
                    reasons.append('speech_burst')
            prev_end = max(prev_end, end)
            if cur_spk != "UNKNOWN":
                prev_spk = cur_spk

            if 6 <= duration <= 40:
                score += 0.06

            caps_words = len(re.findall(r'\b[A-Z]{3,}\b', raw_text))
            if caps_words > 1:
                score += 0.1
                reasons.append('shouting')

            if score >= 0.15 and raw_text.strip():
                candidates.append({
                    'start': start,
                    'end': end,
                    'text': raw_text.strip(),
                    'score': min(score, 1.0),
                    'reasons': reasons or ['speech_segment'],
                })

        merge_span = min(max_dur, max(min_dur + 6.0, min_dur + (max_dur - min_dur) * 0.45))
        merged = self._merge_candidates(candidates, gap_threshold=4.5, max_span=merge_span)

        # Inject high viewer-replay heatmap windows missed by speech keywords
        if hm_peaks:
            win_len = min(max_dur, max(min_dur + 4.0, min_dur + (max_dur - min_dur) * 0.35))
            for h_s, h_e, h_val in sorted(hm_peaks, key=lambda x: x[2], reverse=True)[:15]:
                h_mid = (h_s + h_e) * 0.5
                if not any((c['start'] - 6.0) <= h_mid <= (c['end'] + 6.0) for c in merged):
                    p_s = max(eff_start, h_mid - win_len * 0.45)
                    p_e = min(eff_end if eff_end > 0 else p_s + win_len, p_s + win_len)
                    if eff_end > 0 and (p_e - p_s) < min_dur:
                        p_s = max(eff_start, p_e - min_dur)
                    nearby_txt = " ".join(
                        str(seg.get('text', '') or '').strip()
                        for seg in tr_list
                        if seg.get('end', 0) >= p_s and seg.get('start', 0) <= p_e
                    ).strip()
                    merged.append({
                        'start': p_s,
                        'end': p_e,
                        'text': nearby_txt or 'High viewer replay spike moment!',
                        'score': min(0.92, round(0.55 + h_val * 0.35, 3)),
                        'reasons': ['viewer_heatmap'],
                    })

        # Inject pure audio-scream / high-reaction peaks missed by speech-only rules
        if peaks:
            win_len = min(max_dur, max(min_dur + 3.0, min_dur + (max_dur - min_dur) * 0.30))
            for pt in peaks:
                if not any((c['start'] - 6.0) <= pt <= (c['end'] + 6.0) for c in merged):
                    p_s = max(eff_start, pt - win_len * 0.4)
                    p_e = min(eff_end if eff_end > 0 else p_s + win_len, p_s + win_len)
                    if eff_end > 0 and (p_e - p_s) < min_dur:
                        p_s = max(eff_start, p_e - min_dur)
                    nearby_txt = " ".join(
                        str(seg.get('text', '') or '').strip()
                        for seg in tr_list
                        if seg.get('end', 0) >= p_s and seg.get('start', 0) <= p_e
                    ).strip()
                    merged.append({
                        'start': p_s,
                        'end': p_e,
                        'text': nearby_txt or 'High-volume scream or sudden reaction peak!',
                        'score': 0.74,
                        'reasons': ['audio_peak', 'scream_reaction'],
                    })

        # Add overlapping dialogue arcs so normal-tone jokes & banter without keywords still reach AI scoring
        if len(tr_list) >= 6:
            dlg_win = min(max_dur, max(min_dur + 4.0, (min_dur + max_dur) * 0.55))
            dlg_candidates = self._build_overlapping_dialogue_windows(tr_list, dlg_win, stride=max(10.0, dlg_win * 0.5))
            existing_ranges = [(c['start'], c['end']) for c in merged]
            added_dlg = 0
            for d_win in sorted(dlg_candidates, key=lambda x: x['score'], reverse=True):
                if added_dlg >= max(target_count, 8):
                    break
                overlaps = any(
                    max(0.0, min(d_win['end'], e) - max(d_win['start'], s)) > 6.0
                    for s, e in existing_ranges
                )
                if not overlaps:
                    merged.append(d_win)
                    existing_ranges.append((d_win['start'], d_win['end']))
                    added_dlg += 1

        # Fallback: if too few rule hits, build sliding speech windows so valid VODs still produce clips
        if len(merged) < min(target_count, 3) and tr_list:
            window_target = min(max_dur, max(min_dur, (min_dur + max_dur) * 0.6))
            windows = self._build_speech_windows(tr_list, window_target)
            existing_ranges = [(c['start'], c['end']) for c in merged]
            for win in windows:
                overlaps = any(
                    not (win['end'] <= s or win['start'] >= e)
                    for s, e in existing_ranges
                )
                if not overlaps:
                    merged.append(win)
                    existing_ranges.append((win['start'], win['end']))

        # Final fallback for silent/gameplay-only videos with known duration
        avail_dur = (eff_end - eff_start) if eff_end > eff_start else video_duration
        if not merged and avail_dur >= min_dur:
            step = max(min_dur, avail_dur / max(1, min(target_count, 5)))
            clip_len = min(max_dur, max(min_dur, avail_dur))
            t = eff_start
            end_cap = eff_end if eff_end > eff_start else video_duration
            while t + min_dur <= end_cap + 0.1 and len(merged) < target_count:
                end_t = min(end_cap, t + clip_len)
                if end_t - t >= min_dur:
                    merged.append({
                        'start': t,
                        'end': end_t,
                        'text': '',
                        'score': 0.35,
                        'reasons': ['gameplay_window'],
                    })
                t += step

        logger.info(f"Found {len(merged)} candidate moments after merging/fallback")
        return merged

    @staticmethod
    def _build_speech_windows(transcript: List[Dict], window_target: float) -> List[Dict]:
        windows = []
        cur_start = None
        cur_end = 0.0
        cur_texts: List[str] = []

        for seg in transcript:
            txt = str(seg.get('text', '') or '').strip()
            if not txt:
                continue
            s = float(seg.get('start', 0) or 0)
            e = float(seg.get('end', s) or s)
            if cur_start is None:
                cur_start = s
                cur_end = e
                cur_texts = [txt]
                continue
            if (e - cur_start) <= window_target and (s - cur_end) <= 8.0:
                cur_end = max(cur_end, e)
                cur_texts.append(txt)
            else:
                windows.append({
                    'start': cur_start,
                    'end': cur_end,
                    'text': ' '.join(cur_texts),
                    'score': 0.35,
                    'reasons': ['speech_window'],
                })
                cur_start = s
                cur_end = e
                cur_texts = [txt]

        if cur_start is not None and cur_texts:
            windows.append({
                'start': cur_start,
                'end': cur_end,
                'text': ' '.join(cur_texts),
                'score': 0.35,
                'reasons': ['speech_window'],
            })
        return windows

    @staticmethod
    def _build_overlapping_dialogue_windows(
        transcript: List[Dict],
        window_len: float,
        stride: float = 14.0,
    ) -> List[Dict]:
        """Build overlapping dialogue arcs for normal-volume jokes/banter lacking loud keywords."""
        clean_segs = [
            seg for seg in (transcript or [])
            if str(seg.get('text', '') or '').strip()
        ]
        if not clean_segs:
            return []
        min_t = float(clean_segs[0].get('start', 0) or 0)
        max_t = float(clean_segs[-1].get('end', min_t) or min_t)
        windows: List[Dict] = []
        t = min_t
        while t < max_t - 6.0:
            w_end = t + window_len
            segs_in = [
                s for s in clean_segs
                if float(s.get('end', 0) or 0) > t and float(s.get('start', 0) or 0) < w_end
            ]
            if len(segs_in) >= 2:
                txt = ' '.join(str(s.get('text', '') or '').strip() for s in segs_in)
                words_cnt = len(txt.split())
                if words_cnt >= 18:
                    q_ex = txt.count('?') + txt.count('!')
                    speakers = {
                        str(s.get('speaker_id') or '').strip()
                        for s in segs_in
                        if str(s.get('speaker_id') or '').strip() not in ('', 'UNKNOWN')
                    }
                    dlg_score = 0.34 + min(0.14, words_cnt / 450.0) + min(0.12, q_ex * 0.03) + (0.08 if len(speakers) >= 2 else 0.0)
                    windows.append({
                        'start': float(segs_in[0].get('start', t) or t),
                        'end': min(w_end, float(segs_in[-1].get('end', w_end) or w_end)),
                        'text': txt,
                        'score': round(min(0.66, dlg_score), 3),
                        'reasons': ['dialogue_arc'] + (['multi_speaker'] if len(speakers) >= 2 else []),
                    })
            t += stride
        return windows

    def _merge_candidates(
        self,
        candidates: List[Dict],
        gap_threshold: float = 5.0,
        max_span: float = 60.0,
    ) -> List[Dict]:
        """Merge nearby candidate segments without exceeding max_span."""
        if not candidates:
            return []

        ordered = sorted(candidates, key=lambda c: c['start'])
        merged = []
        current = ordered[0].copy()
        current['reasons'] = list(current['reasons'])

        for cand in ordered[1:]:
            if cand['start'] - current['end'] <= gap_threshold and (cand['end'] - current['start']) <= max_span:
                current['end'] = max(current['end'], cand['end'])
                current['text'] = (current['text'] + ' ' + cand['text']).strip()
                current['score'] = max(current['score'], cand['score'])
                current['reasons'].extend(cand['reasons'])
            else:
                merged.append(current)
                current = cand.copy()
                current['reasons'] = list(current['reasons'])

        merged.append(current)
        return merged

    @staticmethod
    def _extract_speaker_turns(
        transcript: Optional[List[Dict]],
        start_t: float,
        end_t: float,
        pre_pad: float = 18.0,
        max_lines: int = 12,
    ) -> List[str]:
        """Collect speaker-labeled setup + clip turns cleanly without dropping pre-clip action."""
        if not transcript:
            return []
        win_s = max(0.0, float(start_t) - pre_pad)
        turns: List[str] = []
        for seg in transcript:
            st = float(seg.get('start', 0) or 0)
            en = float(seg.get('end', st) or st)
            if en < win_s or st > float(end_t) + 2.0:
                continue
            txt = str(seg.get('text', '') or '').strip()
            if not txt:
                continue
            spk = str(seg.get('speaker_id') or 'UNKNOWN').strip() or 'UNKNOWN'
            phase = "setup" if en < float(start_t) else "clip"
            turns.append(f"[{st:.1f}s|{phase}|{spk}] {txt[:180]}")
        if len(turns) > max_lines:
            setup = [t for t in turns if "|setup|" in t][-3:]
            in_clip = [t for t in turns if "|clip|" in t][: max(1, max_lines - len(setup))]
            turns = setup + in_clip
        return turns

    def _analyze_batch(
        self,
        batch: List[Dict],
        transcript: List[Dict],
        config=None,
        video_duration: float = 0.0,
        known_participants: Optional[List[str]] = None,
    ) -> List[Moment]:
        """Analyze a batch of candidate moments in one Ollama request with per-item fallback."""
        if not batch:
            return []

        min_dur = float(getattr(config, 'min_duration', 15) if config else 15)
        max_dur = float(getattr(config, 'max_duration', 45) if config else 45)

        def get_context(cand: Dict) -> str:
            c_start = max(0.0, cand['start'] - 20.0)
            c_end = cand['end'] + 25.0
            return ' '.join([
                (
                    f"[{seg.get('start', 0):.1f}s"
                    + (f"|{seg.get('speaker_id')}" if seg.get('speaker_id') and seg.get('speaker_id') != 'UNKNOWN' else "")
                    + f"] {str(seg.get('text', '')).strip()}"
                )
                for seg in transcript
                if seg.get('end', 0) >= c_start and seg.get('start', 0) <= c_end
            ])

        contexts = [get_context(c) for c in batch]
        parsed_by_idx: Dict[int, Moment] = {}

        topic_focus = (getattr(config, 'topic_focus', None) or '').strip() if config else ''

        if not self._ollama_unavailable and len(batch) > 1:
            batch_prompt = self._build_batch_prompt(batch, contexts, min_dur, max_dur, topic_focus=topic_focus)
            num_pred = min(560, 110 * len(batch))
            batch_res = self._query_ollama(batch_prompt, num_predict=num_pred)
            if not batch_res:
                batch_res = self._query_ollama(batch_prompt, num_predict=num_pred)
            if isinstance(batch_res, dict) and isinstance(batch_res.get("moments"), list):
                for item in batch_res["moments"]:
                    if not isinstance(item, dict):
                        continue
                    try:
                        idx = int(item.get("index", -1))
                    except (TypeError, ValueError):
                        continue
                    if 0 <= idx < len(batch) and idx not in parsed_by_idx:
                        m = self._parse_ollama_response(
                            batch[idx],
                            item,
                            config,
                            video_duration,
                            transcript,
                            known_participants=known_participants,
                        )
                        if m:
                            parsed_by_idx[idx] = m
            elif batch_res is None:
                self._ollama_unavailable = True
                logger.warning("Ollama unavailable; using rule-based scoring for remaining candidates")

        moments: List[Moment] = []
        for idx, cand in enumerate(batch):
            if idx in parsed_by_idx:
                moments.append(parsed_by_idx[idx])
                continue

            if not self._ollama_unavailable:
                prompt = self._build_prompt(cand, contexts[idx], min_dur, max_dur, topic_focus=topic_focus)
                try:
                    result = self._query_ollama(prompt)
                    if not result:
                        result = self._query_ollama(prompt)
                    if result:
                        moment = self._parse_ollama_response(
                            cand,
                            result,
                            config,
                            video_duration,
                            transcript,
                            known_participants=known_participants,
                        )
                        if moment:
                            moments.append(moment)
                            continue
                    else:
                        self._ollama_unavailable = True
                        logger.warning("Ollama unavailable; using rule-based scoring for remaining candidates")
                except Exception as e:
                    self._ollama_unavailable = True
                    logger.warning(f"Ollama analysis failed for candidate: {e}")

            moment = self._create_fallback_moment(
                cand,
                config,
                video_duration,
                transcript,
                known_participants=known_participants,
            )
            if moment:
                moments.append(moment)

        return moments

    def _build_batch_prompt(
        self,
        batch: List[Dict],
        contexts: List[str],
        min_dur: float = 15.0,
        max_dur: float = 45.0,
        topic_focus: str = "",
    ) -> str:
        short_dur = int(round(min(max_dur, min_dur + 3.0)))
        mid_dur = int(round(min(max_dur, min_dur + (max_dur - min_dur) * 0.40)))
        focus_line = f"\nTopic priority (rate higher ONLY if relevant): {topic_focus}" if topic_focus else ""
        items_text = []
        for i, (cand, ctx) in enumerate(zip(batch, contexts)):
            sig = ', '.join(cand.get('reasons', [])[:4])
            items_text.append(
                f"[{i}] ({cand['start']:.1f}s-{cand['end']:.1f}s) signals=[{sig}] "
                f"{cand['text'][:320]} | Ctx: {ctx[:520]}"
            )
        joined = "\n".join(items_text)
        return f"""You are a strict YouTube Shorts / TikTok viral gaming clip editor.
Rate ALL {len(batch)} segments (index 0 through {len(batch)-1}) — you MUST include EVERY index 0..{len(batch)-1} in the "moments" JSON array.
Allowed best_category values: funny, exciting, skill, shocking, emotional, discussion.
SCORING RUBRIC for entertainment_value (integer 1-10):
- 8-10: Genuinely funny jokes, wild rage, loud screams, insane clutches, fails, or shocking twists.
- 5-7: Moderately entertaining banter or decent gameplay moment.
- 1-4: Boring walking around, menu reading, calm small talk, or routine narration (NEVER inflate boring segments!).
Set clip_start/clip_end strictly to the real natural start and payoff end ({int(min_dur)}-{int(max_dur)}s total): keep quick jokes/reactions tight ({int(min_dur)}-{short_dur + 7}s), and only use {mid_dur}-{int(max_dur)}s when the setup genuinely needs it. Keep description under 7 words and name the SPECIFIC joke, topic, discovery, or action (NEVER generic placeholders like 'Clutch moment', 'Surprise in-game event', or 'Bro reaction').{focus_line}

{joined}

Return JSON only with all {len(batch)} entries:
{{"moments": [{{"index": 0, "best_category": "discussion", "description": "<3-6 word summary of calm segment>", "clip_start": 10.0, "clip_end": {10.0 + short_dur:.1f}, "entertainment_value": 2}}, {{"index": 1, "best_category": "exciting", "description": "<3-6 word summary of THIS exact reaction>", "clip_start": 45.0, "clip_end": {45.0 + mid_dur:.1f}, "entertainment_value": 9}}]}}"""

    def _build_prompt(
        self,
        candidate: Dict,
        context: str,
        min_dur: float = 15.0,
        max_dur: float = 45.0,
        topic_focus: str = "",
    ) -> str:
        short_dur = min(max_dur, min_dur + 3.0)
        ex_end = max(candidate['end'], candidate['start'] + short_dur)
        focus_line = f"\nUser topic priority (boost score if relevant): {topic_focus}" if topic_focus else ""
        return f"""Analyze this stream segment for viral clip potential. Rate 0-10.
Allowed clip length: {int(min_dur)}-{int(max_dur)}s. Keep punchy jokes/reactions tight ({int(min_dur)}-{int(round(short_dur + 5))}s); only stretch longer when a story/setup needs extra context.{focus_line}

CONTEXT (around moment):
{context[:1000]}

CANDIDATE SEGMENT ({candidate['start']:.1f}s - {candidate['end']:.1f}s):
{candidate['text'][:600]}

DETECTED SIGNALS: {', '.join(candidate['reasons'][:6])}

Rate for each category (0-10):
- FUNNY: Humor, jokes, sarcasm, funny reactions
- EXCITING: High energy, hype moments, intense gameplay
- SKILL: Impressive plays, clutches, outplays
- SHOCKING: Unexpected, surprising, wtf moments
- EMOTIONAL: Sad, touching, heartfelt, reactions
- DISCUSSION: Interesting stories, debates, conversations

Return JSON only:
{{
  "scores": {{"funny": 0, "exciting": 0, "skill": 0, "shocking": 0, "emotional": 0, "discussion": 0}},
  "best_category": "category_name",
  "description": "Brief description of why this moment is clip-worthy",
  "clip_start": {candidate['start']:.1f},
  "clip_end": {ex_end:.1f},
  "entertainment_value": 5
}}"""

    def _query_ollama(self, prompt: str, num_predict: int = 200) -> Optional[Dict]:
        """Query Ollama API using urllib with explicit per-request timeout."""
        payload = json.dumps({
            "model": self.model,
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "keep_alive": "2m",
            "options": {"temperature": 0.25, "num_predict": int(num_predict), "num_ctx": 2560}
        }).encode('utf-8')

        req = urllib.request.Request(
            f"{self.ollama_url}/api/generate",
            data=payload,
            headers={'Content-Type': 'application/json'},
            method='POST'
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                if resp.status == 200:
                    response_data = json.loads(resp.read().decode('utf-8'))
                    return json.loads(response_data['response'])
            return None
        except Exception as e:
            logger.warning(f"Ollama query failed: {e}")
            return None

    def _normalize_bounds(
        self,
        start: float,
        end: float,
        config,
        video_duration: float,
        transcript: Optional[List[Dict]] = None,
    ) -> tuple[float, float]:
        min_dur = float(getattr(config, 'min_duration', 15) if config else 15)
        max_dur = float(getattr(config, 'max_duration', 45) if config else 45)
        start = max(0.0, float(start))
        end = max(start, float(end))
        if video_duration > 0:
            start = min(start, max(0.0, video_duration - 1.0))
            end = min(end, video_duration)

        dur = end - start
        if dur < min_dur:
            # Keep medium clips tight near min_dur; expand ultra-short bursts moderately
            if dur >= 8.0:
                target_dur = min(max_dur, min_dur + 2.5)
            else:
                target_dur = min(max_dur, max(min_dur + 4.0, min_dur + (max_dur - min_dur) * 0.35))
            if video_duration > 0:
                target_dur = min(target_dur, video_duration)
            deficit = max(0.0, target_dur - dur)
            start = max(0.0, start - deficit * 0.35)
            end = start + target_dur
            if video_duration > 0 and end > video_duration:
                end = video_duration
                start = max(0.0, end - target_dur)

            if transcript:
                # Snap gently toward nearest surrounding sentence bounds without exceeding max_dur
                for seg in transcript:
                    s_t, e_t = float(seg.get('start', 0)), float(seg.get('end', 0))
                    if 0 <= start - s_t <= 3.0 and (end - s_t) <= max_dur:
                        start = s_t
                        break
                for seg in transcript:
                    s_t, e_t = float(seg.get('start', 0)), float(seg.get('end', 0))
                    if 0 <= e_t - end <= 3.0 and (e_t - start) <= max_dur and (video_duration <= 0 or e_t <= video_duration):
                        end = e_t
                        break
        elif dur > max_dur:
            end = start + max_dur
        return round(start, 2), round(end, 2)

    def _parse_ollama_response(
        self,
        candidate: Dict,
        response: Dict,
        config=None,
        video_duration: float = 0.0,
        transcript: Optional[List[Dict]] = None,
        known_participants: Optional[List[str]] = None,
    ) -> Optional[Moment]:
        try:
            entertainment = float(response.get('entertainment_value', 5) or 5)
            best_cat = str(response.get('best_category', 'discussion') or 'discussion').lower().strip()
            description = str(response.get('description', '') or '').strip()

            raw_start = response.get('clip_start', candidate['start'])
            raw_end = response.get('clip_end', candidate['end'])
            try:
                clip_start = float(raw_start)
                clip_end = float(raw_end)
            except (TypeError, ValueError):
                clip_start = float(candidate['start'])
                clip_end = float(candidate['end'])

            # Reject hallucinated timestamps far outside the candidate window
            if clip_end <= clip_start or abs(clip_start - candidate['start']) > 35.0:
                clip_start = float(candidate['start'])
                clip_end = float(candidate['end'])

            clip_start, clip_end = self._normalize_bounds(clip_start, clip_end, config, video_duration, transcript)
            if clip_end <= clip_start:
                return None

            turns = self._extract_speaker_turns(transcript, clip_start, clip_end)
            parts = list(dict.fromkeys([str(p).strip() for p in (known_participants or []) if str(p).strip()]))

            return Moment(
                start_time=clip_start,
                end_time=clip_end,
                score=max(0.0, min(1.0, entertainment / 10.0)),
                category=best_cat,
                description=description or "Detected moment",
                transcript_segment=candidate['text'][:600],
                participants=parts,
                speaker_turns=turns,
            )
        except Exception as e:
            logger.warning(f"Failed to parse Ollama response: {e}")
            return None

    def _create_fallback_moment(
        self,
        candidate: Dict,
        config=None,
        video_duration: float = 0.0,
        transcript: Optional[List[Dict]] = None,
        known_participants: Optional[List[str]] = None,
    ) -> Optional[Moment]:
        """Create moment from rule-based analysis only."""
        score = float(candidate['score'])
        if score < 0.15:
            return None

        reasons = candidate['reasons']
        category = 'general'
        for r in reasons:
            if 'keyword:' in r:
                category = r.split(':')[1]
                break
            if r == 'laughter':
                category = 'funny'
                break
            if r in ('exclamation', 'shouting', 'fast_speech'):
                category = 'exciting'
                break

        start_t, end_t = self._normalize_bounds(
            candidate['start'], candidate['end'], config, video_duration, transcript
        )
        if end_t <= start_t:
            return None

        turns = self._extract_speaker_turns(transcript, start_t, end_t)
        parts = list(dict.fromkeys([str(p).strip() for p in (known_participants or []) if str(p).strip()]))

        return Moment(
            start_time=start_t,
            end_time=end_t,
            score=min(score, 0.8),
            category=category,
            description=f"Detected via: {', '.join(reasons[:3])}",
            transcript_segment=candidate['text'][:600],
            participants=parts,
            speaker_turns=turns,
        )

    def _rank_and_filter(
        self,
        moments: List[Moment],
        config,
        video_duration: float = 0.0,
    ) -> List[Moment]:
        """Rank moments by score and filter overlapping ranges."""
        if not moments:
            return []

        moments.sort(key=lambda m: m.score, reverse=True)
        filtered = []
        for moment in moments:
            overlap = False
            for existing in filtered:
                if not (moment.end_time <= existing.start_time or moment.start_time >= existing.end_time):
                    overlap_duration = min(moment.end_time, existing.end_time) - max(moment.start_time, existing.start_time)
                    if overlap_duration > 5.0:
                        overlap = True
                        break
            if not overlap:
                filtered.append(moment)

        target_count = int(getattr(config, 'target_count', 10) if config else 10)
        # Prioritize strong (>= 0.55) viral moments; if below target_count, top up with decent (>= 0.45) moments while rejecting <0.45 filler
        strong = [m for m in filtered if float(m.score) >= 0.55]
        if strong:
            if len(strong) < target_count:
                strong_ids = {id(m) for m in strong}
                decent = [
                    m for m in filtered
                    if id(m) not in strong_ids and float(m.score) >= 0.45
                ]
                strong.extend(decent[:target_count - len(strong)])
            return strong[:target_count]
        return filtered[:target_count]
