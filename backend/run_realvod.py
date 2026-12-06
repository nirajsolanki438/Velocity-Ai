import asyncio, os, sys
sys.path.insert(0, r"D:\V AI")
from services.clip_assembler import ClipAssembler
from services.transcriber import Transcriber
from services.video_processor import VideoProcessor
from services.moment_detector import MomentDetector
from models.schemas import ClipJob, VideoInput, VideoSourceType, ClipConfig, FacecamPosition, LayoutMode

async def main():
    vod = r"D:\V AI\backend\temp\uploads\825129860b0341deb032db6a19fe7de6_521cbb56_Whatever You Steal in GTA 6, You Keep!.mp4"
    print("exists", os.path.exists(vod), os.path.getsize(vod)/1024/1024)
    vp = VideoProcessor()
    info = vp.probe_video(vod)
    print("info", info)
    clip_config = ClipConfig(
        min_duration=15, max_duration=45, target_count=5,
        enable_captions=True, enable_hook_banner=True, enable_emojis=True,
        enable_facecam=True, layout_mode=LayoutMode.BACKGROUND_FILL,
        facecam_position=FacecamPosition.TOP_RIGHT, facecam_size_percent=15.0,
    )
    video_input = VideoInput(source_type=VideoSourceType.LOCAL, file_path=vod, clip_config=clip_config)
    job = ClipJob(input=video_input)
    job.source_video_path = vod
    def cb(p,s,m): print(f"[{p*100:5.1f}%] {s}: {m}")
    assembler = ClipAssembler()
    paths = await asyncio.to_thread(assembler.assemble_clips, job, cb)
    print("CLIPS", paths)
    for p in paths:
        print(p, os.path.getsize(p)/1024/1024)

asyncio.run(main())
