"""Extended tests for facecam_detector module."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from services.facecam_detector import FacecamDetector, _StabilizedEstimator
import cv2
import numpy as np

def test_color_conversion_bgr():
    """Test that BGR frames are handled (converted to RGB internally)."""
    fd = FacecamDetector()
    frame_bgr = cv2.imread(r"D:\V AI\inspection\facecam_guard\pilot_frames\frame_0000_t0.0s.jpg")
    result = fd.detect_from_frame(frame_bgr)
    assert result is not None and result["success"] is True

def test_crop_boundaries_within_frame():
    """Verify detected crop is within frame bounds."""
    fd = FacecamDetector()
    frame = cv2.imread(r"D:\V AI\inspection\facecam_guard\pilot_frames\frame_0000_t0.0s.jpg")
    h, w = frame.shape[:2]
    result = fd.detect_from_frame(frame)
    assert result is not None
    assert result["x"] >= 0 and result["y"] >= 0
    assert result["x"] + result["w"] <= w
    assert result["y"] + result["h"] <= h
    assert result["w"] > 0 and result["h"] > 0

def test_temporal_stability():
    """Test that estimator produces stable results across frames."""
    fd = FacecamDetector()
    est = fd.estimator
    import glob
    frames = sorted(glob.glob(r"D:\V AI\inspection\facecam_guard\pilot_frames\*.jpg"))[:5]
    panels = []
    for f in frames:
        frame = cv2.imread(f)
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        faces = fd.face_detector.detect(rgb)
        panel, conf, method = est.estimate(frame, faces)
        if panel:
            panels.append((panel["x"], panel["y"], panel["w"], panel["h"]))
    # Check stability: no extreme jumps between consecutive panels
    for i in range(1, len(panels)):
        dx = abs(panels[i][0] - panels[i-1][0])
        dy = abs(panels[i][1] - panels[i-1][1])
        assert dx < 200 and dy < 200, f"Jump too large: dx={dx}, dy={dy}"

def test_area_cap():
    """Verify panel area never exceeds 30% of frame."""
    fd = FacecamDetector()
    frame = cv2.imread(r"D:\V AI\inspection\facecam_guard\pilot_frames\frame_0000_t0.0s.jpg")
    h, w = frame.shape[:2]
    result = fd.detect_from_frame(frame)
    if result:
        area_ratio = (result["w"] * result["h"]) / (w * h)
        assert area_ratio <= 0.31, f"Area ratio {area_ratio} exceeds 30%"

if __name__ == "__main__":
    test_color_conversion_bgr()
    print("PASS: test_color_conversion_bgr")
    test_crop_boundaries_within_frame()
    print("PASS: test_crop_boundaries_within_frame")
    test_temporal_stability()
    print("PASS: test_temporal_stability")
    test_area_cap()
    print("PASS: test_area_cap")
    print("All extended tests passed.")