p = r"D:\V AI\frontend\src\App.tsx"
lines = open(p).read().splitlines()
i = lines.index("  const approveAll = async () => {")
j = lines.index("    await saveCurrentClip();", i)
lines.insert(j+1, "    await Promise.all(Object.values(saveQueueRef.current));")
lines.insert(j+2, "    if (Object.values(saveStatusRef.current).includes('error')) { setError('Cannot approve: save failed'); return; }")
k = lines.index("      const res = await fetch(`${API}/api/manual/jobs/${manualJob.id}/approve`, { method: 'POST' });", i)
lines.insert(k, "      const latest = await fetch(`${API}/api/manual/jobs/${manualJob.id}`).then(r=>r.json());")
lines.insert(k+1, "      setManualJob(latest);")
open(p, "w").write("\n".join(lines) + "\n")
print("done")

