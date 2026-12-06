p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
s = s.replace("  const [loading, setLoading] = useState(false);\n", "  const [loading, setLoading] = useState(false);\n  const [error, setError] = useState<string | null>(null);\n")
# remove UI reference to loadExistingManualJob (button block)
old = """            <div style={{ marginTop: '8px' }}>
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
            </div>"""
s = s.replace(old, "")
open(p, "w").write(s)
print("done")

