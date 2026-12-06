p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
needle = "        {mode === 'manual' && (\n"
start = s.index(needle)
end_marker = "        )}\n\n        {showManualEditor && manualJob && ("
end = s.index(end_marker, start)
new_section = """        {mode === 'manual' && (
          <section className="input-section">
            <h2>Manual Batch Editor</h2>
            <p>Load an existing manual job by ID to crop and export clips.</p>
            <div style={{ marginBottom: '12px' }}>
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
            {manualJob && (
              <div>
                <p>Loaded job: {manualJob.id} ({manualJob.clips.length} clips)</p>
              </div>
            )}
          </section>
        )}


s = s[:start] + new_section + s[end:]
open(p, "w").write(s)
print("done")

"""
