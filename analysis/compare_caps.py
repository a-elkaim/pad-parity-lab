"""Compares the haptics of two decoded padcap captures (PS5 and larp).

    python -I compare_caps.py <ps5 capture folder> <larp capture folder>

Splits each haptics.wav into bursts (blocks of 256 frames above a threshold, gaps
under 30 ms merged) and prints, per burst: start, length, peak and RMS per side,
clipped share, dominant frequency; then totals and the larp gain (sent / mix).
"""
import os
import sys


import numpy as np

RATE = 48000
BLOCK = 256
THRESH = 0.02
GAP = 0.030


def load(path):
    """A float32 WAV (format 3, as padcap_decode writes)."""
    b = open(path, 'rb').read()
    fmt = b.index(b'fmt ')
    ch = int.from_bytes(b[fmt + 10:fmt + 12], 'little')
    data = b.index(b'data')
    n = int.from_bytes(b[data + 4:data + 8], 'little')
    x = np.frombuffer(b[data + 8:data + 8 + n], '<f4').astype(np.float64)
    return x[:len(x) // ch * ch].reshape(-1, ch)


def bursts(x):
    nb = len(x) // BLOCK
    pk = np.abs(x[:nb * BLOCK]).reshape(nb, BLOCK, -1).max(axis=(1, 2))
    on = np.flatnonzero(pk > THRESH)
    out = []
    for b in on:
        if out and (b - out[-1][1]) * BLOCK / RATE <= GAP:
            out[-1][1] = b + 1
        else:
            out.append([b, b + 1])
    return [(a * BLOCK, e * BLOCK) for a, e in out]


def describe(seg):
    d = {}
    for i, side in enumerate('LR'):
        s = seg[:, i]
        d['peak' + side] = np.abs(s).max()
        d['rms' + side] = np.sqrt(np.mean(s ** 2))
    m = seg.mean(axis=1)
    spec = np.abs(np.fft.rfft(m * np.hanning(len(m)), n=max(len(m), 8192)))
    f = np.fft.rfftfreq(max(len(m), 8192), 1 / RATE)
    band = (f > 20) & (f < 2000)
    d['f0'] = f[band][np.argmax(spec[band])]
    c = np.cumsum(spec[band] ** 2)
    d['f_med'] = f[band][np.searchsorted(c, c[-1] / 2)]
    d['clip'] = np.mean(np.abs(seg) >= 0.999)
    return d


def report(name, x):
    print(f'\n== {name}: {len(x) / RATE:.2f} s of haptics audio')
    bs = bursts(x)
    rows = []
    print('  #   start   ms   peakL  peakR   rmsL   rmsR  clip%   f0Hz  fmedHz')
    for k, (a, e) in enumerate(bs):
        d = describe(x[a:e])
        rows.append((a / RATE, (e - a) / RATE, d))
        print(f'  {k:2d} {a / RATE:7.3f} {1000 * (e - a) / RATE:4.0f}  {d["peakL"]:.3f}  {d["peakR"]:.3f}  '
              f'{d["rmsL"]:.3f}  {d["rmsR"]:.3f}  {100 * d["clip"]:5.1f}  {d["f0"]:5.0f}  {d["f_med"]:6.0f}')
    return rows


def main():
    ps5, larp = sys.argv[1], sys.argv[2]
    a = report('PS5 haptics port (what the game hands the system)', load(os.path.join(ps5, 'haptics.wav')))
    b = report('larp PadHaptics group (the game mix, before larp gain)', load(os.path.join(larp, 'haptics.wav')))
    sent_path = os.path.join(larp, 'haptics-sent.wav')
    c = report('larp sent to the pad (after gain + clamp)', load(sent_path)) if os.path.isfile(sent_path) else []

    def summary(rows):
        if not rows:
            return 'none'
        pk = np.median([max(r[2]['peakL'], r[2]['peakR']) for r in rows])
        rms = np.median([max(r[2]['rmsL'], r[2]['rmsR']) for r in rows])
        dur = np.median([r[1] for r in rows]) * 1000
        clip = np.median([r[2]['clip'] for r in rows]) * 100
        lr = np.median([r[2]['rmsL'] / max(r[2]['rmsR'], 1e-9) for r in rows])
        return f'{len(rows)} bursts, median peak {pk:.3f}, rms {rms:.3f} ({20 * np.log10(max(rms, 1e-9)):.1f} dBFS), length {dur:.0f} ms, clipped {clip:.1f}%, L/R rms {lr:.2f}'
    print('\n== summary')
    print('  PS5      :', summary(a))
    print('  larp mix :', summary(b))
    print('  larp sent:', summary(c))
    if a and b:
        ra = np.median([max(r[2]['rmsL'], r[2]['rmsR']) for r in a])
        rb = np.median([max(r[2]['rmsL'], r[2]['rmsR']) for r in b])
        print(f'  PS5 vs larp mix level: {20 * np.log10(ra / rb):+.1f} dB')
        if c:
            rc = np.median([max(r[2]['rmsL'], r[2]['rmsR']) for r in c])
            print(f'  larp gain (sent vs mix): {20 * np.log10(rc / rb):+.1f} dB;  PS5 vs larp sent: {20 * np.log10(ra / rc):+.1f} dB')


if __name__ == '__main__':
    main()
