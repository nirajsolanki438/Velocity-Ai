import sys; sys.path.insert(0,r'D:\V AI')
from backend.services.manual_renderer import render_manual_clip
src=r'D:\V AI\temp\test_video.mp4'
gp={'x':10,'y':10,'w':300,'h':200}; fc={'x':20,'y':20,'w':80,'h':60}
on=render_manual_clip(src, r'D:\V AI\backend\output\subtitle_test_ON.mp4', gp, fc, 1, 8, 0.5, enable_subtitles=True, hook_text='Hook', subtitle_text='Test subtitle')
off=render_manual_clip(src, r'D:\V AI\backend\output\subtitle_test_OFF.mp4', gp, fc, 1, 8, 0.5, enable_subtitles=False, hook_text='Hook', subtitle_text='Test subtitle')
print('ON', on, 'OFF', off)
