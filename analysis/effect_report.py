"""One matching haptic effect from a PS5 and a larp capture, packaged for sharing.

    python -I effect_report.py <ps5 capture folder> <larp capture folder> <output folder>
                               [--event N] [--window S] [--pre S] [--thresh X]

Finds the haptic events (onsets above --thresh) in both captures, takes event N
(default 0, the first) on each side, aligns them to the sample by cross-correlation,
fits the gain PS5 = g x larp on the unclipped PS5 samples, and writes:

- ps5-effect.wav, larp-mix-effect.wav and larp-sent-effect.wav (if the capture has
  haptics-sent.wav): the raw samples of the effect, 48 kHz float32 stereo, unchanged;
- spectrum.csv and spectrum.svg: power spectrum of each (Welch, Hann), in dBFS, and
  larp's game mix scaled by the fitted gain;
- waveform.svg: the PS5 effect over larp's scaled mix (left actuator);
- report.json: alignment, gain, peak, RMS and energy above 1.3 / 1.5 / 3 kHz per
  channel, the capture settings (<capture>.settings.json beside each capture, as
  the web app saves them), and how it was measured;
- README.md: the same as a short summary to paste.

What it measures: the samples each game wrote to the pad's haptics, before the
console's or the PC's audio system and before the pad. It says nothing about what
the system or the DualSense do afterwards (use the web app's tone test for that).

Needs numpy only.
"""
import argparse
import datetime
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from compare_caps import load, RATE  # noqa: E402

BANDS = (1300, 1500, 3000)
SEARCH = 2000  # samples, each way, for the fine alignment
NPERSEG = 2048


def onsets(x, thresh, gap=0.2):
    m = np.abs(x).max(axis=1)
    out = []
    for i in np.flatnonzero(m > thresh):
        if not out or i - out[-1] > gap * RATE:
            out.append(int(i))
    return out


def db(v, floor=1e-12):
    return float(10 * np.log10(max(float(v), floor)))


def above(x, f):
    """Mean-square power of x above f (ideal high-pass by FFT), per channel."""
    X = np.fft.rfft(x, axis=0)
    fr = np.fft.rfftfreq(len(x), 1 / RATE)
    X[fr < f] = 0
    y = np.fft.irfft(X, len(x), axis=0)
    return np.mean(y ** 2, axis=0)


def welch(x):
    """Power spectrum in dBFS per bin (a full-scale sine reads about 0 dB), channels averaged."""
    n = min(NPERSEG, len(x))
    w = np.hanning(n)
    hop = n // 4
    acc, k = 0, 0
    for s in range(0, len(x) - n + 1, hop):
        seg = x[s:s + n] * w[:, None]
        acc = acc + (np.abs(np.fft.rfft(seg, axis=0)) ** 2).mean(axis=1)
        k += 1
    p = acc / max(k, 1) / (w.sum() / 2) ** 2 / 2
    return np.fft.rfftfreq(n, 1 / RATE), 10 * np.log10(np.maximum(p, 1e-14))


def stats(x):
    out = {}
    for c, name in enumerate(('left', 'right')):
        ch = x[:, c]
        ms = float(np.mean(ch ** 2))
        d = {'peak_dbfs': db(np.max(np.abs(ch)) ** 2), 'rms_dbfs': db(ms),
             'clipped_share': float(np.mean(np.abs(ch) >= 0.999))}
        for f in BANDS:
            p = above(x, f)[c]
            d[f'above_{f}_hz_dbfs'] = db(p)
            d[f'above_{f}_hz_share_db'] = db(p / ms) if ms > 0 else None
        out[name] = d
    return out


def write_wav(path, x):
    x = np.ascontiguousarray(x, dtype='<f4')
    ch = x.shape[1]
    data = x.tobytes()
    fmt = (3).to_bytes(2, 'little') + ch.to_bytes(2, 'little') + RATE.to_bytes(4, 'little') \
        + (RATE * 4 * ch).to_bytes(4, 'little') + (4 * ch).to_bytes(2, 'little') + (32).to_bytes(2, 'little')
    with open(path, 'wb') as f:
        f.write(b'RIFF' + (4 + 8 + len(fmt) + 8 + len(data)).to_bytes(4, 'little') + b'WAVE')
        f.write(b'fmt ' + len(fmt).to_bytes(4, 'little') + fmt)
        f.write(b'data' + len(data).to_bytes(4, 'little') + data)


COLORS = ['#2a78d6', '#e8743b', '#8a63c9', '#2f9e6b']


def svg_lines(path, series, xlog, xr, yr, xlabel, ylabel, marks=(), title=''):
    W, H, L, R, T, B = 900, 420, 64, 16, 34, 48
    pw, ph = W - L - R, H - T - B

    def X(v):
        if xlog:
            return L + (np.log10(v) - np.log10(xr[0])) / (np.log10(xr[1]) - np.log10(xr[0])) * pw
        return L + (v - xr[0]) / (xr[1] - xr[0]) * pw

    def Y(v):
        return T + (1 - (np.clip(v, yr[0], yr[1]) - yr[0]) / (yr[1] - yr[0])) * ph

    o = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" font-family="sans-serif" font-size="12">',
         f'<rect width="{W}" height="{H}" fill="#fff"/>',
         f'<text x="{L}" y="20" font-size="14" font-weight="600">{title}</text>']
    if xlog:
        ticks = [t for t in (20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000) if xr[0] <= t <= xr[1]]
    else:
        ticks = list(np.linspace(xr[0], xr[1], 7))
    for t in ticks:
        x = X(t)
        o.append(f'<line x1="{x:.1f}" y1="{T}" x2="{x:.1f}" y2="{T + ph}" stroke="#e6e6e6"/>')
        lab = (f'{t / 1000:g}k' if t >= 1000 else f'{t:g}') if xlog else f'{t:.3f}'
        o.append(f'<text x="{x:.1f}" y="{T + ph + 16}" text-anchor="middle" fill="#555">{lab}</text>')
    for v in np.linspace(yr[0], yr[1], 7):
        y = Y(v)
        o.append(f'<line x1="{L}" y1="{y:.1f}" x2="{L + pw}" y2="{y:.1f}" stroke="#e6e6e6"/>')
        o.append(f'<text x="{L - 6}" y="{y + 4:.1f}" text-anchor="end" fill="#555">{v:g}</text>')
    for f, lab in marks:
        x = X(f)
        o.append(f'<line x1="{x:.1f}" y1="{T}" x2="{x:.1f}" y2="{T + ph}" stroke="#999" stroke-dasharray="4 3"/>')
        o.append(f'<text x="{x + 3:.1f}" y="{T + 12}" fill="#777">{lab}</text>')
    for k, (name, xs, ys) in enumerate(series):
        pts = ' '.join(f'{X(a):.1f},{Y(b):.1f}' for a, b in zip(xs, ys) if xr[0] <= a <= xr[1])
        c = COLORS[k % len(COLORS)]
        o.append(f'<polyline fill="none" stroke="{c}" stroke-width="1.4" points="{pts}"/>')
        o.append(f'<rect x="{L + 10 + 230 * k}" y="{H - 14}" width="10" height="10" fill="{c}"/>'
                 f'<text x="{L + 24 + 230 * k}" y="{H - 5}">{name}</text>')
    o.append(f'<text x="{L + pw / 2}" y="{T + ph + 32}" text-anchor="middle" fill="#333">{xlabel}</text>')
    o.append(f'<text x="14" y="{T + ph / 2}" transform="rotate(-90 14 {T + ph / 2})" text-anchor="middle" fill="#333">{ylabel}</text>')
    o.append('</svg>')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(o))


def settings_of(folder):
    p = folder.rstrip('\\/') + '.settings.json'
    try:
        return json.load(open(p, encoding='utf-8'))
    except (OSError, ValueError):
        return None


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('ps5')
    ap.add_argument('larp')
    ap.add_argument('out')
    ap.add_argument('--event', type=int, default=0, help='which event on each side (0 = first)')
    ap.add_argument('--window', type=float, default=0.30, help='seconds kept after the onset')
    ap.add_argument('--pre', type=float, default=0.02, help='seconds kept before the onset')
    ap.add_argument('--thresh', type=float, default=0.05, help='onset level on the PS5 side (larp: /10)')
    a = ap.parse_args(argv)

    ps5 = load(os.path.join(a.ps5, 'haptics.wav'))
    mix = load(os.path.join(a.larp, 'haptics.wav'))
    sent_p = os.path.join(a.larp, 'haptics-sent.wav')
    sent = load(sent_p) if os.path.isfile(sent_p) else None
    # Room before the first event on both sides, so a window may start before the capture.
    PADN = int(a.pre * RATE) + SEARCH
    ps5, mix = (np.vstack([np.zeros((PADN, x.shape[1])), x]) for x in (ps5, mix))
    if sent is not None:
        sent = np.vstack([np.zeros((PADN, sent.shape[1])), sent])
    po = onsets(ps5, a.thresh)
    lo = onsets(mix, a.thresh / 10)  # larp's mix is the PS5 port / 10 (+20 dB)
    if a.event >= min(len(po), len(lo)):
        sys.exit(f'event {a.event}: the PS5 capture has {len(po)} events, larp {len(lo)}')
    pre, win = int(a.pre * RATE), int(a.window * RATE)
    p0 = po[a.event] - pre
    if p0 < 0 or p0 + pre + win > len(ps5):
        sys.exit('the PS5 window runs past the capture: lower --pre/--window')
    A = ps5[p0:p0 + pre + win]
    best = None
    for sh in range(-SEARCH, SEARCH + 1, 1):
        l0 = lo[a.event] - pre + sh
        if l0 < 0 or l0 + len(A) > len(mix):
            continue
        Bm = mix[l0:l0 + len(A)]
        ok = np.abs(A) < 0.999
        g = np.sum(A[ok] * Bm[ok]) / max(np.sum(Bm[ok] ** 2), 1e-12)
        err = float(np.sqrt(np.mean((A - np.clip(g * Bm, -1, 1)) ** 2)))
        if best is None or err < best[0]:
            best = (err, sh, float(g), l0)
    if best is None:
        sys.exit('no alignment found')
    err, sh, g, l0 = best
    Bm = mix[l0:l0 + len(A)]
    fitted = np.clip(g * Bm, -1, 1)
    corr = float(np.corrcoef(A[:, 0], fitted[:, 0])[0, 1]) if np.std(fitted[:, 0]) > 0 else None
    Bs = sent[l0:l0 + len(A)] if sent is not None and l0 + len(A) <= len(sent) else None

    os.makedirs(a.out, exist_ok=True)
    write_wav(os.path.join(a.out, 'ps5-effect.wav'), A)
    write_wav(os.path.join(a.out, 'larp-mix-effect.wav'), Bm)
    if Bs is not None:
        write_wav(os.path.join(a.out, 'larp-sent-effect.wav'), Bs)

    named = [('PS5 haptics port', A), (f'larp game mix x{g:.2f}', fitted), ('larp game mix', Bm)]
    if Bs is not None:
        named.append(('larp sent to pad', Bs))
    specs = [(n, *welch(x)) for n, x in named]
    with open(os.path.join(a.out, 'spectrum.csv'), 'w', encoding='utf-8') as f:
        f.write('freq_hz,' + ','.join(n.replace(',', ' ') + ' dBFS' for n, *_ in specs) + '\n')
        for i, fr in enumerate(specs[0][1]):
            f.write(f'{fr:.2f},' + ','.join(f'{s[2][i]:.2f}' for s in specs) + '\n')
    top = max(float(np.max(s[2][1:])) for s in specs)
    yr = (10 * np.floor((top - 100) / 10), 10 * np.ceil(top / 10))
    svg_lines(os.path.join(a.out, 'spectrum.svg'),
              [(n, fr[1:], p[1:]) for n, fr, p in specs if n != 'larp game mix'],
              True, (20, 24000), yr, 'Hz', 'dBFS per bin',
              marks=[(1300, '1.3k'), (1500, '1.5k'), (3000, '3k')],
              title='Haptics power spectrum of the matched effect')
    t = np.arange(len(A)) / RATE - a.pre
    svg_lines(os.path.join(a.out, 'waveform.svg'),
              [('PS5 haptics port (left)', t, A[:, 0]), (f'larp game mix x{g:.2f} (left)', t, fitted[:, 0])],
              False, (float(t[0]), float(t[-1])), (-1, 1), 'seconds from the onset', 'sample',
              title='Matched effect, left actuator')

    rep = {
        'tool': 'pad-parity-lab analysis/effect_report.py',
        'made': datetime.datetime.now().isoformat(timespec='seconds'),
        'captures': {'ps5': os.path.basename(a.ps5.rstrip('\\/')), 'larp': os.path.basename(a.larp.rstrip('\\/'))},
        'settings': {'ps5': settings_of(a.ps5), 'larp': settings_of(a.larp)},
        'effect': {'event': a.event, 'events_found': {'ps5': len(po), 'larp': len(lo)},
                   'ps5_start_s': (p0 - PADN) / RATE, 'larp_start_s': (l0 - PADN) / RATE, 'pre_s': a.pre, 'window_s': a.window},
        'alignment': {'shift_samples': sh, 'fitted_gain': g, 'fitted_gain_db': 20 * np.log10(abs(g)) if g else None,
                      'correlation_left': corr, 'rms_error': err},
        'levels': {'ps5_port': stats(A), 'larp_mix_fitted': stats(fitted), 'larp_mix': stats(Bm),
                   **({'larp_sent': stats(Bs)} if Bs is not None else {})},
        'method': {'rate_hz': RATE, 'spectrum': f'Welch, Hann {NPERSEG}, hop {NPERSEG // 4}, channels averaged, '
                   'dBFS per bin (full-scale sine about 0 dB)',
                   'above_f': 'mean-square power above f after an ideal FFT high-pass, per channel, dBFS; '
                   '_share_db is the same relative to the channel total',
                   'scope': 'digital samples the game wrote to the haptics output (PS5: the haptics audio port, '
                   'larp: the PadHaptics mix and what larp sent); not the console/PC audio system, not the pad'},
    }
    with open(os.path.join(a.out, 'report.json'), 'w', encoding='utf-8') as f:
        json.dump(rep, f, indent=1)

    def row(k, d):
        L = d['left']
        return (f"| {k} | {L['peak_dbfs']:.1f} | {L['rms_dbfs']:.1f} | {L['above_1500_hz_dbfs']:.1f} | "
                f"{L['above_1500_hz_share_db']:.1f} | {L['above_3000_hz_share_db']:.1f} |")

    md = [f"# Matched haptic effect: {rep['captures']['ps5']} vs {rep['captures']['larp']}", '',
          f"Event {a.event} on each side, {a.pre * 1000:.0f} ms before the onset to {a.window * 1000:.0f} ms after. "
          f"Aligned to {sh:+d} samples; PS5 = {g:.2f} x larp's game mix ({rep['alignment']['fitted_gain_db']:+.1f} dB)"
          + (f", correlation {corr:.4f} (left)." if corr is not None else '.'), '',
          '| Signal (left actuator) | Peak dBFS | RMS dBFS | Above 1.5 kHz dBFS | Above 1.5 kHz, dB of total | Above 3 kHz, dB of total |',
          '|---|---:|---:|---:|---:|---:|',
          row('PS5 haptics port', rep['levels']['ps5_port']),
          row(f'larp game mix x{g:.2f}', rep['levels']['larp_mix_fitted']),
          row('larp game mix', rep['levels']['larp_mix'])]
    if Bs is not None:
        md.append(row('larp sent to pad', rep['levels']['larp_sent']))
    md += ['', 'Files: `ps5-effect.wav`, `larp-mix-effect.wav`' + (', `larp-sent-effect.wav`' if Bs is not None else '') +
           ' (raw samples), `spectrum.svg` / `spectrum.csv`, `waveform.svg`, `report.json` (settings, method, both channels).', '',
           'Scope: these are the digital samples each game wrote to the haptics output, before the console or PC '
           'audio system and before the pad. They cannot show what the system or the DualSense do afterwards.']
    with open(os.path.join(a.out, 'README.md'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(md) + '\n')
    print('\n'.join(md))
    print(f'\nwritten to {a.out}')


if __name__ == '__main__':
    main(sys.argv[1:])
