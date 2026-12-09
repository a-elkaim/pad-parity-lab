"""Finds haptic events in a decoded padcap haptics.wav (2 ch float 48 kHz) and describes them:
start time, duration, peak per channel, dominant frequency; saves the distinct shapes.
    python haptics_clicks.py <capture folder>"""
import array, cmath, math, os, struct, sys
d = sys.argv[1]
raw = open(os.path.join(d, 'haptics.wav'), 'rb').read()
pos = raw.index(b'data') + 8
x = array.array('f', raw[pos:])
L, R = x[0::2], x[1::2]
RATE = 48000
env = [max(abs(a), abs(b)) for a, b in zip(L, R)]
events, i, n = [], 0, len(env)
while i < n:
    if env[i] > 0.01:
        s = i; quiet = 0
        while i < n and quiet < 480:  # ends after 10 ms below threshold
            quiet = quiet + 1 if env[i] < 0.002 else 0
            i += 1
        events.append((s, i - quiet))
    i += 1
def domfreq(sig):
    m = min(len(sig), 4096)
    sig = sig[:m]
    best, bf = 0, 0
    for f in range(20, 1000, 5):
        acc = sum(v * cmath.exp(-2j * math.pi * f * k / RATE) for k, v in enumerate(sig[::4]))
        if abs(acc) > best: best, bf = abs(acc), f
    return bf
print(f'{len(events)} haptic events in {n / RATE:.1f} s')
shapes = {}
for s, e in events:
    l, r = L[s:e], R[s:e]
    pl, pr = max(map(abs, l)), max(map(abs, r))
    key = (round((e - s) / 48), round(pl, 2), round(pr, 2))
    f = domfreq(list(l) if pl >= pr else list(r))
    shapes.setdefault(key, []).append(s)
    print(f't={s / RATE:8.3f}s  dur={(e - s) / RATE * 1000:6.1f} ms  peakL={pl:.3f} peakR={pr:.3f}  ~{f} Hz')
print('\ndistinct shapes (duration ms, peakL, peakR): count')
for k, v in sorted(shapes.items(), key=lambda kv: -len(kv[1])):
    print(' ', k, len(v))
# save the first instance of the most common shape as text samples for inspection
k, v = max(shapes.items(), key=lambda kv: len(kv[1]))
s = v[0]
with open(os.path.join(d, 'click-example.csv'), 'w') as f:
    f.write('sample,L,R\n')
    for j in range(s, min(s + 4800, n)):
        f.write(f'{j - s},{L[j]:.5f},{R[j]:.5f}\n')
