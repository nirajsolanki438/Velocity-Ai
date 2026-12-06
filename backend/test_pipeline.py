#!/usr/bin/env python
"""
Test script to verify the full VELOCITY AI backend pipeline.
Run this after Ollama model (gemma2:9b) is downloaded.
"""
import asyncio
import os
import sys
import tempfile
import subprocess
from pathlib import Path

# Add backend to path
sys.path.insert(0, r"D:\V AI\backend")

from services.clip_assembler import ClipAssembler
from services.transcriber import Transcriber
from services.video_processor import VideoProcessor
from services.moment_detector import MomentDetector
from models.schemas import ClipJob, VideoInput, VideoSourceType, ClipConfig, FacecamPosition

def create_test_video(output_path: str, duration: int = 60) -> bool:
    """Create a synthetic test video with audio using FFmpeg."""
    ffmpeg = r"D:\V AI\tools\ffmpeg\bin\ffmpeg.exe"
    
    # Create a test video with color bars and synthetic audio
    cmd = [
        ffmpeg, '-y',
        '-f', 'lavfi', '-i', f'testsrc2=duration={duration}:size=1920x1080:rate=30',
        '-f', 'lavfi', '-i', f'sine=frequency=440:duration={duration}',
        '-c:v', 'libx264', '-preset', 'fast', '-crf', '23',
        '-c:a', 'aac', '-b:a', '128k',
        '-pix_fmt', 'yuv420p',
        output_path
    ]
    
    print(f"Creating test video: {output_path}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    
    if result.returncode == 0:
        print(f"Test video created successfully ({os.path.getsize(output_path) / 1024 / 1024:.1f} MB)")
        return True
    else:
        print(f"Failed to create test video: {result.stderr}")
        return False

def download_test_video(output_path: str) -> bool:
    """Download a short gaming video for testing."""
    ffmpeg = r"D:\V AI\tools\ffmpeg\bin\ffmpeg.exe"
    
    # Download a short sample from a reliable source
    # Using a public domain / creative commons sample
    test_urls = [
        "https://sample-videos.com/video321/mp4/720/big_buck_bunny_720p_1mb.mp4",
    ]
    
    for url in test_urls:
        print(f"Downloading test video from {url}...")
        cmd = [
            ffmpeg, '-y',
            '-i', url,
            '-t', '120',  # Limit to 2 minutes
            '-c', 'copy',
            output_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0 and os.path.exists(output_path):
            print(f"Downloaded test video: {output_path}")
            return True
        print(f"Failed: {result.stderr[:200]}")
    
    return False

async def test_full_pipeline():
    """Test the complete pipeline with a local video file."""
    
    # Create or get test video
    test_video = r"D:\V AI\backend\test_video.mp4"
    
    if not os.path.exists(test_video):
        print("No test video found, creating synthetic one...")
        if not create_test_video(test_video, duration=60):
            print("Trying to download test video...")
            if not download_test_video(test_video):
                print("ERROR: Could not create or download test video")
                return False
    
    print(f"\n=== Testing VELOCITY AI Pipeline ===")
    print(f"Test video: {test_video}")
    
    # Create job config
    clip_config = ClipConfig(
        min_duration=15,
        max_duration=45,
        target_count=5,
        enable_captions=True,
        enable_emojis=True,
        facecam_position=FacecamPosition.TOP_RIGHT,
        facecam_size_percent=15.0
    )
    
    video_input = VideoInput(
        source_type=VideoSourceType.LOCAL,
        file_path=test_video,
        clip_config=clip_config
    )
    
    job = ClipJob(input=video_input)
    job.source_video_path = test_video
    
    print(f"Job ID: {job.id}")
    print(f"Config: {clip_config.min_duration}-{clip_config.max_duration}s clips, target {clip_config.target_count}")
    
    # Progress callback
    def progress_cb(progress, step, message):
        bar = "█" * int(progress * 20) + "░" * (20 - int(progress * 20))
        print(f"  [{bar}] {progress*100:.0f}% - {step}: {message}")
    
    # Test 1: Video Processor
    print("\n--- Test 1: Video Processor ---")
    vp = VideoProcessor()
    video_info = vp.probe_video(test_video)
    print(f"Video info: {video_info['width']}x{video_info['height']}, {video_info['duration']:.1f}s, {video_info['fps']:.1f}fps")
    
    # Test 2: Audio Extraction
    print("\n--- Test 2: Audio Extraction ---")
    audio_path = r"D:\V AI\backend\temp\test_audio.wav"
    os.makedirs(os.path.dirname(audio_path), exist_ok=True)
    success = vp.extract_audio(test_video, audio_path)
    print(f"Audio extraction: {'SUCCESS' if success else 'FAILED'}")
    
    # Test 3: Transcription
    print("\n--- Test 3: Transcription (faster-whisper) ---")
    transcriber = Transcriber()
    try:
        transcript = transcriber.transcribe(audio_path, progress_callback=progress_cb)
        print(f"Transcription: SUCCESS - {len(transcript)} segments")
        for seg in transcript[:5]:
            print(f"  [{seg['start']:.1f}-{seg['end']:.1f}] {seg['text'][:80]}")
        if len(transcript) > 5:
            print(f"  ... and {len(transcript) - 5} more segments")
    except Exception as e:
        print(f"Transcription FAILED: {e}")
        return False
    
    # Test 4: Moment Detection
    print("\n--- Test 4: Moment Detection (Ollama + Rules) ---")
    moment_detector = MomentDetector()
    moments = moment_detector.detect_moments(transcript, video_info, clip_config, progress_callback=progress_cb)
    print(f"Moment detection: {'SUCCESS' if moments else 'NO MOMENTS FOUND'}")
    for i, m in enumerate(moments):
        print(f"  Moment {i+1}: [{m.start_time:.1f}-{m.end_time:.1f}] {m.category} (score: {m.score:.2f}) - {m.description[:60]}")
    
    if not moments:
        print("WARNING: No moments detected. This may be expected for synthetic test video.")
        print("The rule-based fallback should still find some candidates.")
    
    # Test 5: Clip Assembly
    if moments:
        print("\n--- Test 5: Clip Assembly (FFmpeg NVENC) ---")
        assembler = ClipAssembler()
        try:
            clip_paths = assembler.assemble_clips(job, progress_callback=progress_cb)
            print(f"Clip assembly: SUCCESS - {len(clip_paths)} clips created")
            for i, path in enumerate(clip_paths):
                size = os.path.getsize(path) / 1024 / 1024
                print(f"  Clip {i+1}: {os.path.basename(path)} ({size:.1f} MB)")
        except Exception as e:
            print(f"Clip assembly FAILED: {e}")
            import traceback
            traceback.print_exc()
            return False
    else:
        print("\n--- Skipping Clip Assembly (no moments) ---")
    
    print("\n=== Pipeline Test Complete ===")
    return True

if __name__ == "__main__":
    print("VELOCITY AI Backend Pipeline Test")
    print("=" * 50)
    
    # Check Ollama is running
    import urllib.request
    try:
        req = urllib.request.Request("http://localhost:11434/api/tags")
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                import json
                data = json.loads(resp.read().decode())
                models = [m['name'] for m in data.get('models', [])]
                print(f"Ollama models available: {models}")
                if 'gemma2:9b' not in models:
                    print("WARNING: gemma2:9b not found! Run: ollama pull gemma2:9b")
            else:
                print("Ollama not responding")
    except Exception as e:
        print(f"Ollama check failed: {e}")
        print("Make sure Ollama is running: ollama serve")
    
    asyncio.run(test_full_pipeline())