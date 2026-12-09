"""Receives peek's output (port 9113): prints the text, saves BIN blocks to OUTDIR/<name>.bin."""
import os, socket, sys, time
host, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
for _ in range(40):
    try: s = socket.create_connection((host, 9113), timeout=5); break
    except OSError: time.sleep(0.5)
else: sys.exit('no connection')
s.settimeout(30); data = b''
while True:
    b = s.recv(65536)
    if not b: break
    data += b
i = data.find(b'BIN ')
print(data[:i if i >= 0 else len(data)].decode(errors='replace'))
while i >= 0:
    nl = data.index(b'\n', i); _, name, addr, ln = data[i:nl].decode().split(); ln = int(ln)
    blob = data[nl + 1:nl + 1 + ln]; open(os.path.join(out, name + '.bin'), 'wb').write(blob)
    print(f'saved {name} {addr} {len(blob)}/{ln} bytes')
    i = data.find(b'BIN ', nl + 1 + ln) if nl + 1 + ln < len(data) else -1
