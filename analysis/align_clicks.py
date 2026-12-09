"""Aligns the haptic events of a PS5 and a larp capture and tests PS5 = clip(g * larp mix).

    python -I align_clicks.py <ps5 folder> <larp folder>
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from compare_caps import load, RATE  # noqa: E402


def onsets(x, thresh):
    m = np.abs(x).max(axis=1)
    idx = np.flatnonzero(m > thresh)
    out = []
    for i in idx:
        if not out or i - out[-1] > 0.2 * RATE:
            out.append(i)
    return out


ps5 = load(os.path.join(sys.argv[1], 'haptics.wav'))
mix = load(os.path.join(sys.argv[2], 'haptics.wav'))
sent = load(os.path.join(sys.argv[2], 'haptics-sent.wav'))
PAD = 4000  # room before the first event
ps5, mix, sent = (np.vstack([np.zeros((PAD, x.shape[1])), x]) for x in (ps5, mix, sent))
po, lo = onsets(ps5, 0.05), onsets(mix, 0.05)
print('PS5 event onsets s :', [round((i - PAD) / RATE, 3) for i in po])
print('larp event onsets s:', [round((i - PAD) / RATE, 3) for i in lo])
W = int(0.30 * RATE)
for k, (p, l) in enumerate(zip(po, lo)):
    a = ps5[p - 200:p + W]
    best = None
    for sh in range(-2000, 2001):
        b = mix[l - 200 + sh:l + W + sh]
        if len(b) != len(a):
            continue
        # best linear gain on the unclipped PS5 samples
        ok = np.abs(a) < 0.999
        g = np.sum(a[ok] * b[ok]) / max(np.sum(b[ok] ** 2), 1e-12)
        err = np.sqrt(np.mean((a - np.clip(g * b, -1, 1)) ** 2))
        if best is None or err < best[0]:
            best = (err, sh, g, b)
    err, sh, g, b = best
    e10 = np.sqrt(np.mean((a - np.clip(10 * b, -1, 1)) ** 2))
    corr = np.corrcoef(a[:, 0], np.clip(g * b, -1, 1)[:, 0])[0, 1]
    ls = sent[l - 200 + sh:l + W + sh] if l + W + sh <= len(sent) else None
    print(f'event {k}: fitted gain {g:6.2f} ({20 * np.log10(abs(g)):+.1f} dB), shift {sh:+d} samples, '
          f'rms err {err:.4f} (x10: {e10:.4f}), corr {corr:.4f}; '
          f'PS5 rms {np.sqrt(np.mean(a ** 2)):.3f}, clip(x10 mix) rms {np.sqrt(np.mean(np.clip(10 * b, -1, 1) ** 2)):.3f}')
