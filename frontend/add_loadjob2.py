p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
s = s.replace(
    "  const [error, setError] = useState<string | null>(null);\n",
    "  const [error, setError] = useState<string | null>(null);\n  const [loadJobId, setLoadJobId] = useState('');\n",
)
marker = "  const createManualJob = async () => {\n"
func = """  const loadExistingManualJob = async () => {
    if (!loadJobId.trim()) return;
    setError(null);
    try {
      const res = await fetch(`${API}/api/manual/jobs/${loadJobId.trim()}`);
      if (!res.ok) throw new Error('Manual job not found');
      const job: ManualBatchJob = await res.json();
      setManualJob(job);
      setSelectedClipIndex(0);
      if (job.clips.length > 0) applyClipSettings(job.clips[0]);
      setShowManualEditor(true);
    } catch (e: any) {
      setError(e.message || 'Failed to load manual job');
    }
  };


assert marker in s
s = s.replace(marker, func + marker, 1)
open(p, "w").write(s)
print("done")

