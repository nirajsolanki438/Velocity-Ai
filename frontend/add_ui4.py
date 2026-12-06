p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
needle = "          <section className=\"input-section\">\n            <div className=\"tabs\">\n              <button\n                className={sourceType === 'local' ? 'active' : ''}\n                onClick={() => setSourceType('local')}\n              >\n                Upload File\n              </button>\n"
# This needle appears twice (auto and manual). We want the second occurrence.
idx = s.find(needle)
idx2 = s.find(needle, idx+1)
assert idx2 != -1
insert = """            <div style={{ marginBottom: '12px' }}>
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

s = s[:idx2] + insert + s[idx2:]
open(p, "w").write(s)
print("done")

"""
