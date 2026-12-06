p = r"D:\V AI\frontend\src\App.tsx"
lines = open(p).read().splitlines()
i = lines.index("  const exportAll = async () => {")
j = lines.index("    await saveCurrentClip();", i)
lines.insert(j+1, "    await Promise.all(Object.values(saveQueueRef.current));")
lines.insert(j+2, "    if (Object.values(saveStatusRef.current).includes('error')) { setError('Cannot export: save failed'); return; }")
# find setManualJob exporting line
idx = [n for n,l in enumerate(lines) if "setManualJob({ ...manualJob, status: 'exporting'" in l][0]
lines[idx] = "    const latest = await fetch(`${API}/api/manual/jobs/${manualJob.id}`).then(r=>r.json());"
lines.insert(idx+1, "    setManualJob({ ...latest, status: 'exporting', progress: 0 });")
# update export body job_id
for n,l in enumerate(lines):
    if "body: JSON.stringify({ job_id: manualJob.id })" in l:
        lines[n] = "        body: JSON.stringify({ job_id: latest.id }),"
open(p, "w").write("\n".join(lines) + "\n")
print("done")

