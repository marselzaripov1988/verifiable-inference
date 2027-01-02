from watchdog import check


class Box:
    def __init__(self): self.sent = []
    def send(self, t): self.sent.append(t)


def run(states, ages, state):
    b = Box()
    check(list(states), {k: k for k in ages}, 3600, state, b, 10000,
          state_of=lambda u: states[u], mtime=lambda p: 10000 - ages[p])
    return b.sent


st = {}
assert run({"vi-arb": "active"}, {"arb": 60}, st) == []
s = run({"vi-arb": "failed"}, {"arb": 4000}, st)
assert len(s) == 1 and "vi-arb" in s[0] and "66 мин" in s[0], s
assert run({"vi-arb": "failed"}, {"arb": 5000}, st) == []   # без повторов
s = run({"vi-arb": "active"}, {"arb": 10}, st)
assert len(s) == 1 and s[0].startswith("✅"), s
import os, tempfile
from watchdog import admins
with tempfile.NamedTemporaryFile("w", delete=False) as f:
    f.write("TG_TOKEN=t\nADMINS=11, 22\n")
m = admins(f.name)
assert [x.chat for x in m.senders] == ["11", "22"]
os.remove(f.name)
print("watchdog ok")
