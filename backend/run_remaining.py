import sys, json, os
sys.path.insert(0, r'D:\V AI')
from backend.services.manual_renderer import render_manual_clip
import urllib.request
mj=json.loads(urllib.request.urlopen('http://127.0.0.1:8000/api/manual/jobs/eee4c046').read())
src=mj['source_path']
sx, sy = 1280/1920, 720/1080
results={}
for spec in mj['clips']:
    if spec['index']==0: continue
    def sc(r):
        return {'x':int(r['x']*sx),'y':int(r['y']*sy),'w':max(1,int(r['w']*sx)),'h':max(1,int(r['h']*sy))}
    gp=sc(spec['gameplay_rect']); fc=sc(spec['facecam_rect'])
    out=f"D:\\V AI\\backend\\output\\remaining_clip{spec['index']}.mp4"
    if os.path.exists(out):
        print('skip exists', out); continue
    ok=render_manual_clip(src, out, gp, fc, spec['start_time'], spec['end_time'], spec['composition_ratio'], enable_subtitles=spec['enable_subtitles'], hook_text=spec['hook_text'], subtitle_segments=spec['subtitle_segments'])
    results[spec['index']]=ok
    print('clip', spec['index'], ok)
print('RESULTS', results)
