"""Tests for facecam_detector module."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from services.facecam_detector import FacecamDetector
import cv2

def test_detect_from_frame_returns_panel():
    fd = FacecamDetector()
    frame = cv2.imread(r"D:\V AI\inspection\facecam_guard\pilot_frames\frame_0000_t0.0s.jpg")
    result = fd.detect_from_frame(frame)
    assert result is not None
    assert result["success"] is True
    assert result["confidence"] >= 0.5
    assert all(k in result for k in ["x", "y", "w", "h", "confidence", "method"])

def test_detect_from_video_returns_panel():
    fd = FacecamDetector()
    result = fd.detect_from_video(r"D:\V AI\backend\temp\test_split.mp4")
    assert result is not None
    assert result["success"] is True
    assert result["confidence"] >= 0.5
    assert result["frames_sampled"] > 0

def test_detect_from_nonexistent_video():
    fd = FacecamDetector()
    result = fd.detect_from_video(r"D:\V AI\backend\temp\nonexistent.mp4")
    assert result is None

if __name__ == "__main__":
    test_detect_from_frame_returns_panel()
    print("PASS: test_detect_from_frame_returns_panel")
    test_detect_from_video_returns_panel()
    print("PASS: test_detect_from_video_returns_panel")
    test_detect_from_nonexistent_video()
    print("PASS: test_detect_from_nonexistent_video")
    print("All tests passed.")