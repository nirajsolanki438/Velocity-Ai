p = r"D:\V AI\frontend\src\App.tsx"
lines = open(p).read().splitlines()
i = lines.index("  const approveAll = async () => {")
j = lines.index("    await saveCurrentClip();", i)
lines.insert(j+1, "    await Promise.all(Object.values(saveQueueRef.current));")
lines.insert(j+2, "    if (Object.values(saveStatusRef.current).includes('error')) { setError('Cannot approve: save failed'); return; }")
idx = [n for n,l in enumerate(lines) if "api/manual/jobs/${manualJob.id}/approve" in l][0]
lines.insert(idx, "      const latest = await fetch(`${API}/api/manual/jobs/${manualJob.id}`).then(r=>r.json());")
lines.insert(idx+1, "      setManualJob(latest);")
open(p, "w").write("\n".join(lines) + "\n")
print("done")

