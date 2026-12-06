p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
needle = "              {loading ? 'Creating...' : 'Create Manual Job (Standalone)'}\n            </button>\n"
assert needle in s
insert = needle + """            <div style={{ marginTop: '8px' }}>
              <input
                type="text"
                value={loadJobId}
                onChange={(e) => setLoadJobId(e.target.value)}
                placeholder="Existing manual job ID"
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

s = s.replace(needle, insert, 1)
open(p, "w").write(s)
print("done")

"""
