p = r"D:\V AI\frontend\src\App.tsx"
s = open(p).read()
s = s.replace("  const [loadJobId, setLoadJobId] = useState();", "  const [loadJobId, setLoadJobId] = useState('');")
open(p, "w").write(s)
print("done")

