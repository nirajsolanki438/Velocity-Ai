p = r"D:\V AI\backend\models\manual_schemas.py"
s = open(p).read()
old = '    subtitle_text: str = ""'
new = '    subtitle_text: str = ""\n    subtitle_segments: List[dict] = Field(default_factory=list)'
assert old in s
s = s.replace(old, new)
open(p, "w").write(s)
print("done")

