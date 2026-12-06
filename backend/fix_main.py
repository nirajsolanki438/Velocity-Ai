p = r"D:\V AI\backend\main.py"
s = open(p).read()
old = '                logger.error(f"manual clip {idx} error: {e}", exc_info=True)\n                ok = False'
new = '            except Exception as e:\n                logger.error(f"manual clip {idx} error: {e}", exc_info=True)\n                ok = False'
assert old in s, "old not found"
s = s.replace(old, new)
open(p, "w").write(s)
print("done")

