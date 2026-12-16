"""Stand-in for a headless planning agent: epic -> two L features, L -> an S and an M leaf."""
import json
import re
import sys

prompt = sys.stdin.read()
m = re.search(r"Task \S+#(\d+) \(size (\w+)\)", prompt)
n, size = m.group(1), m.group(2)
py = sys.executable.replace("\\", "/")


def leaf(i, sz):
    path = f"t{n}_{i}.txt"
    return {"title": f"leaf {n}.{i}", "goal": f"write {path}", "size": sz, "scope": {"paths": [path]},
            "acceptance": [f'"{py}" -c "import os,sys; sys.exit(not os.path.exists(\'{path}\'))"']}


if size == "epic":
    out = [{"title": "feature A", "goal": "build feature A end to end", "size": "L"},
           {"title": "feature B", "goal": "build feature B end to end", "size": "L", "depends_on_local": [0]}]
else:
    out = [leaf(0, "S"), leaf(1, "M")]
print("Here is the plan:\n" + json.dumps(out))
