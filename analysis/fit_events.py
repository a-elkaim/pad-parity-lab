"""Per-event gain between a PS5 and a larp capture of the same short sequence.

    python -I fit_events.py <ps5 folder> <larp folder> [search s]

For each PS5 burst, finds the larp-mix segment (within +-search s) and gain g that
best explain it as clip(g * larp), on the samples the PS5 did not clip.
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from compare_caps import load, bursts, RATE  # noqa: E402

ps5 = load(os.path.join(sys.argv[1], 'haptics.wav'))
mix = load(os.path.join(sys.argv[2], 'haptics.wav'))
search = float(sys.argv[3]) if len(sys.argv) > 3 else 0.4
PAD = int(search * RATE) + RATE
mixp = np.vstack([np.zeros((PAD, 2)), mix, np.zeros((PAD, 2))])
a_all = ps5.mean(axis=1)
m_all = mixp.mean(axis=1)
print(' PS5 burst      ms  | larp at   corr   gain     dB   | PS5 peak  larp peak')
for a0, a1 in bursts(ps5):
    a0 = max(a0 - 256, 0)
    a = a_all[a0:a1 + 512]
    ok = np.abs(a) < 0.999
    n = len(a)
    # cross-correlation over the search range (FFT)
    lo, hi = a0 + PAD - int(search * RATE), a0 + PAD + int(search * RATE) + n
    seg = m_all[lo:hi]
    if len(seg) < n:
        continue
    L = 1 << int(np.ceil(np.log2(len(seg) + n)))
    cc = np.fft.irfft(np.fft.rfft(seg, L) * np.conj(np.fft.rfft(np.where(ok, a, 0), L)), L)[:len(seg) - n + 1]
    k = int(np.argmax(np.abs(cc)))
    b = seg[k:k + n]
    g = np.dot(a[ok], b[ok]) / max(np.dot(b[ok], b[ok]), 1e-12)
    corr = np.corrcoef(a[ok], b[ok])[0, 1] if ok.sum() > 10 else float('nan')
    t_l = (lo + k - PAD) / RATE
    print(f' {a0 / RATE:6.3f} {1000 * (a1 - a0) / RATE:6.0f}  | {t_l:6.3f}  {corr:6.3f}  {g:7.2f}  {20 * np.log10(max(abs(g), 1e-9)):+6.1f}  | {np.abs(a).max():.3f}     {np.abs(b).max():.4f}')
