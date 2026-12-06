p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
s = s.replace("  const [loadJobId, setLoadJobId] = useState('');\n", "")
start = s.index("  const loadExistingManualJob = async () => {")
end = s.index("  const createManualJob = async () => {")
s = s[:start] + s[end:]
open(p, "w").write(s)
print("done")

