p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
needle = "        {mode === 'manual' && (\n          <section className=\"input-section\">\n"
insert = needle + """            <div style={{ marginBottom: '12px' }}>
              <input
                type="text"
                value={loadJobId}
                onChange={(e) => setLoadJobId(e.target.value)}
                placeholder="Existing manual job ID (e.g. eee4c046)"
                style={{ marginRight: '8px' }}
              />
              <button
                className="start-btn"
                onClick={loadExistingManualJob}
                style={{ background: '#4488ff' }}
              >
                Load Existing Manual Job
              </button>
            </div>

assert needle in s, "needle missing"
s = s.replace(needle, insert, 1)
open(p, "w").write(s)
print("done")

"""
