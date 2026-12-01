import subprocess
import sys
import time

procs = []
for i in range(1, 4):
    p = subprocess.Popen(
        [sys.executable, "MP.py", "--auto", "--verbose"],
        stdin=subprocess.PIPE,
        text=True,
    )
    p.stdin.write(f"Player{i}\ntestroom\n")
    p.stdin.flush()
    procs.append(p)
    time.sleep(0.2)

for p in procs:
    p.wait()