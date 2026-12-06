import sys, json
sys.path.insert(0, r'D:\V AI')
from backend.services.manual_renderer import render_manual_clip
job=json.load(open(r'D:\V AI\backend\state\job_records.json'))  # not manual
# load manual job from API instead
import urllib.request
mj=json.loads(urllib.request.urlopen('http://127.0.0.1:8000/api/manual/jobs/eee4c046').read())
spec=mj['clips'][0]
src=mj['source_path']
ok=render_manual_clip(src, r'D:\V AI\backend\output\preview_clip0.mp4',
  spec['gameplay_rect'], spec['facecam_rect'], spec['start_time'], spec['end_time'],
  spec['composition_ratio'], enable_subtitles=spec['enable_subtitles'],
  hook_text=spec['hook_text'], subtitle_segments=spec['subtitle_segments'])
print('rendered', ok)
