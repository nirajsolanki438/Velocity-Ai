import sys; sys.path.insert(0,r'D:\V AI')
from backend.services.manual_renderer import render_manual_clip
src=r'D:\V AI\temp\test_video.mp4'
gp={'x':10,'y':10,'w':300,'h':200}; fc={'x':20,'y':20,'w':80,'h':60}
segs=[{'start':1.0,'end':3.0,'text':'Hello world'},{'start':4.0,'end':6.0,'text':'Second line'}]
on=render_manual_clip(src, r'D:\V AI\backend\output\timed_sub_ON.mp4', gp, fc, 1, 8, 0.5, enable_subtitles=True, hook_text='Hook', subtitle_segments=segs)
off=render_manual_clip(src, r'D:\V AI\backend\output\timed_sub_OFF.mp4', gp, fc, 1, 8, 0.5, enable_subtitles=False, hook_text='Hook', subtitle_segments=segs)
print('ON', on, 'OFF', off)
