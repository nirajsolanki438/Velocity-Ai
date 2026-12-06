import urllib.request, json, time
base='http://127.0.0.1:8000'
vod=r'D:\V AI\temp\test_video.mp4'
clips=[
 {'index':0,'start_time':1,'end_time':10,'gameplay_rect':{'x':10,'y':10,'w':100,'h':100},'facecam_rect':{'x':20,'y':20,'w':50,'h':50},'composition_ratio':0.5,'enable_subtitles':True,'hook_text':'Hook 1'},
 {'index':1,'start_time':5,'end_time':12,'gameplay_rect':{'x':5,'y':5,'w':200,'h':120},'facecam_rect':{'x':30,'y':30,'w':60,'h':40},'composition_ratio':0.45,'enable_subtitles':False,'hook_text':'Hook 2'},
 {'index':2,'start_time':2,'end_time':8,'gameplay_rect':{'x':0,'y':0,'w':320,'h':240},'facecam_rect':{'x':10,'y':10,'w':80,'h':60},'composition_ratio':0.55,'enable_subtitles':True,'hook_text':'Hook 3'},
]
data=json.dumps({'source_path':vod,'clips':clips}).encode()
req=urllib.request.Request(base+'/api/manual/jobs', data=data, headers={'Content-Type':'application/json'})
res=json.loads(urllib.request.urlopen(req).read())
jid=res['id']
print('job', jid)
urllib.request.urlopen(urllib.request.Request(base+f'/api/manual/jobs/{jid}/approve', method='POST'))
urllib.request.urlopen(urllib.request.Request(base+'/api/manual/export', data=json.dumps({'job_id':jid}).encode(), headers={'Content-Type':'application/json'}, method='POST'))
for i in range(120):
    time.sleep(3)
    s=json.loads(urllib.request.urlopen(base+f'/api/manual/export/status/{jid}').read())
    print(s.get('status'), s.get('progress'), s.get('current_step'))
    if s.get('status') in ('completed','failed'):
        print('RESULTS', s.get('results'))
        print('ERRORS', s.get('per_clip_errors'))
        break
