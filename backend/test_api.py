import urllib.request, json, time, os, mimetypes

# Use http.client for proper multipart
import http.client

boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
filePath = r"D:\V AI\temp\test_video_speech.mp4"

# Build body
body = b""
fields = {
    "source_type": "local",
    "min_duration": "15",
    "max_duration": "45",
    "target_count": "5",
    "enable_captions": "true",
    "enable_emojis": "true",
    "facecam_position": "top_right",
    "facecam_size_percent": "15",
}
for name, value in fields.items():
    body += f"--{boundary}\r\n".encode()
    body += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
    body += f"{value}\r\n".encode()

# File
body += f"--{boundary}\r\n".encode()
body += f'Content-Disposition: form-data; name="file"; filename="test_video_speech.mp4"\r\n'.encode()
body += b"Content-Type: video/mp4\r\n\r\n"
with open(filePath, "rb") as f:
    body += f.read()
body += b"\r\n"
body += f"--{boundary}--\r\n".encode()

conn = http.client.HTTPConnection("localhost", 8000)
conn.request("POST", "/api/jobs", body=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
resp = conn.getresponse()
data = resp.read().decode()
print(f"Status: {resp.status}")
job = json.loads(data)
print(f"Job ID: {job['id']}")
print(f"Status: {job['status']}")

# Poll progress
print("\n--- Progress ---")
for i in range(60):
    conn2 = http.client.HTTPConnection("localhost", 8000)
    conn2.request("GET", f"/api/jobs/{job['id']}")
    resp2 = conn2.getresponse()
    j = json.loads(resp2.read().decode())
    conn2.close()
    print(f"  {j['status']} - {j['progress']*100:.0f}% - {j['current_step']}")
    if j['status'] in ('completed', 'failed'):
        break
    time.sleep(2)

if j['status'] == 'completed':
    print(f"\n--- Results ---")
    print(f"Clips: {len(j['clips'])}")
    for i, clip in enumerate(j['clips']):
        print(f"  Clip {i+1}: {os.path.basename(clip)}")
    print(f"Moments: {len(j['moments'])}")
    for m in j['moments']:
        print(f"  {m['category']}: {m['start_time']:.1f}-{m['end_time']:.1f} score={m['score']:.2f}")
    
    # Test clip download
    conn3 = http.client.HTTPConnection("localhost", 8000)
    conn3.request("GET", f"/api/clips/{job['id']}/0")
    resp3 = conn3.getresponse()
    clip_data = resp3.read()
    conn3.close()
    print(f"\nClip download: SUCCESS ({len(clip_data)/1024/1024:.1f} MB)")
    
    # Test ZIP download
    conn4 = http.client.HTTPConnection("localhost", 8000)
    conn4.request("GET", f"/api/clips/{job['id']}/zip")
    resp4 = conn4.getresponse()
    zip_data = resp4.read()
    conn4.close()
    print(f"ZIP download: SUCCESS ({len(zip_data)/1024/1024:.1f} MB)")
else:
    print(f"\nError: {j.get('error')}")
conn.close()
