import sys
sys.path.insert(0, r"D:\V AI")
from backend.services.facecam_detector import FacecamDetector
vod = r"D:\V AI\backend\temp\uploads\825129860b0341deb032db6a19fe7de6_521cbb56_Whatever You Steal in GTA 6, You Keep!.mp4"
d = FacecamDetector()
print("RESULT", d.detect_from_video(vod))
