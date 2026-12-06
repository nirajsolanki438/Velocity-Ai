p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
# add state after error state
s = s.replace(
    "  const [error, setError] = useState<string | null>(null);\n",
    "  const [error, setError] = useState<string | null>(null);\n  const [loadJobId, setLoadJobId] = useState('');\n",
)
# add function before createManualJob
marker = "  const createManualJob = async () => {\n"
func = '''  const loadExistingManualJob = async () => {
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

'''
assert marker in s
s = s.replace(marker, func + marker, 1)
# add UI button after Create Manual Job button block
old = """            >
              {loading ? 'Creating...' : 'Create Manual Job (Standalone)'}
            </button>

new = old + """
            <div style={{ marginTop: '8px' }}>
              <input
                type=\"text\"
                value={loadJobId}
                onChange={(e) => setLoadJobId(e.target.value)}
                placeholder=\"Existing manual job ID\"
                style={{ marginRight: '8px' }}
              />
              <button
                className=\"start-btn\"
                onClick={loadExistingManualJob}
                style={{ background: '#4488ff' }}
              >
                Load Existing Manual Job
              </button>
            </div>

assert old in s
s = s.replace(old, new, 1)
open(p, "w").write(s)
print("done")

