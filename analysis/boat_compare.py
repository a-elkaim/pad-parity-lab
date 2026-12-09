"""Compares two decoded gameplay captures (PS5, larp) where the play is not the same
sample for sample: motors, trigger effects, haptics and speaker levels over time.

    python -I boat_compare.py <ps5 folder> <larp folder> [out.png]
"""
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from compare_caps import load, RATE  # noqa: E402

BIN = 0.25  # s


def events(folder):
    return [json.loads(l) for l in open(os.path.join(folder, 'events.jsonl'))]


def motors(ev):
    v = [(e['t'], e['large'], e['small']) for e in ev if e['type'] == 'vibration' and e['t'] >= 0]
    return np.array(v, dtype=float).reshape(-1, 3)


def held(v, t_end):
    """Motor levels held between calls, sampled every 10 ms."""
    t = np.arange(0, t_end, 0.01)
    if not len(v):
        return t, np.zeros((len(t), 2))
    i = np.searchsorted(v[:, 0], t, side='right') - 1
    out = np.where(i[:, None] >= 0, v[np.maximum(i, 0), 1:], 0)
    return t, out


def env(x, bin_s=BIN):
    n = int(bin_s * RATE)
    m = len(x) // n
    seg = x[:m * n].reshape(m, n, -1)
    return np.sqrt((seg ** 2).mean(axis=(1, 2))), np.abs(seg).max(axis=(1, 2))


def spectrum_stats(x):
    m = x.mean(axis=1)
    active = np.abs(m) > 0.005
    if active.sum() < 1000:
        return None
    f = np.fft.rfftfreq(8192, 1 / RATE)
    acc = np.zeros(len(f))
    for i in range(0, len(m) - 8192, 4096):
        s = m[i:i + 8192]
        if np.abs(s).max() > 0.01:
            acc += np.abs(np.fft.rfft(s * np.hanning(8192))) ** 2
    band = (f > 10) & (f < 3000)
    c = np.cumsum(acc[band])
    return {'f_peak': f[band][np.argmax(acc[band])], 'f_median': f[band][np.searchsorted(c, c[-1] / 2)],
            'below_100': c[np.searchsorted(f[band], 100)] / c[-1], 'f': f, 'p': acc}


def level_stats(name, x):
    r, p = env(x)
    act = r > 0.003
    dur = len(x) / RATE
    s = spectrum_stats(x)
    db = lambda v: 20 * np.log10(max(v, 1e-9))
    out = {'dur': dur, 'active': act.mean() if len(act) else 0,
           'rms_active': np.sqrt((r[act] ** 2).mean()) if act.any() else 0,
           'p95': np.percentile(np.abs(x), 99.5) if len(x) else 0,
           'clip': np.mean(np.abs(x) >= 0.999) if len(x) else 0,
           'lr': np.sqrt((x[:, 0] ** 2).mean() / max((x[:, 1] ** 2).mean(), 1e-12)) if x.shape[1] > 1 else 1}
    print(f'  {name:34s} {dur:5.1f}s  active {100 * out["active"]:4.0f}%  rms(active) {out["rms_active"]:.3f} '
          f'({db(out["rms_active"]):6.1f} dBFS)  |x| p99.5 {out["p95"]:.3f}  clipped {100 * out["clip"]:5.2f}%  L/R {out["lr"]:.2f}'
          + (f'  peak {s["f_peak"]:.0f} Hz, median {s["f_median"]:.0f} Hz, <100 Hz {100 * s["below_100"]:.0f}%' if s else ''))
    return out, r, s


def main():
    ps5, larp = sys.argv[1], sys.argv[2]
    png = sys.argv[3] if len(sys.argv) > 3 else None
    pe, le = events(ps5), events(larp)

    print('== motors (PS5 scePadSetVibration bytes; larp SetRumble as the same bytes)')
    data = {}
    for name, ev in (('PS5', pe), ('larp', le)):
        v = motors(ev)
        t_end = max(e['t'] for e in ev)
        t, h = held(v, t_end)
        data[name] = (t, h)
        rate = len(v) / t_end if t_end else 0
        on = (h > 0).any(axis=1)
        print(f'  {name:5s} {len(v)} calls ({rate:.0f}/s); motors on {100 * on.mean():.0f}% of the time; '
              f'large: mean {h[:, 0].mean():.0f} max {h[:, 0].max():.0f} (on: mean {h[h[:, 0] > 0, 0].mean() if (h[:, 0] > 0).any() else 0:.0f}); '
              f'small: mean {h[:, 1].mean():.0f} max {h[:, 1].max():.0f} (on: mean {h[h[:, 1] > 0, 1].mean() if (h[:, 1] > 0).any() else 0:.0f})')
        vals = sorted(set(map(tuple, v[:, 1:].astype(int).tolist())))
        print(f'        distinct (large, small): {len(vals)}; e.g. {vals[:6]} ... {vals[-6:]}')

    print('\n== trigger effects')
    for name, ev in (('PS5', pe), ('larp', le)):
        tr = [e for e in ev if e['type'] == 'trigger']
        print(f'  {name}: {len(tr)}')
    for line in open(os.path.join(ps5, 'events.txt'), encoding='utf-8', errors='replace'):
        if ' trigger ' in line:
            print('   PS5', line.strip()[13:230])

    print('\n== haptics and speaker audio')
    res = {}
    res['ps5_h'] = level_stats('PS5 haptics port', load(os.path.join(ps5, 'haptics.wav')))
    res['larp_h'] = level_stats('larp PadHaptics mix (before gain)', load(os.path.join(larp, 'haptics.wav')))
    if os.path.isfile(os.path.join(larp, 'haptics-sent.wav')):
        res['larp_s'] = level_stats('larp haptics sent to the pad', load(os.path.join(larp, 'haptics-sent.wav')))
    for n, label, f in (('ps5_sp', 'PS5 speaker port', os.path.join(ps5, 'speaker.wav')),
                        ('larp_sp', 'larp Pad group (speaker, mix)', os.path.join(larp, 'speaker.wav')),
                        ('larp_sps', 'larp speaker sent', os.path.join(larp, 'speaker-sent.wav'))):
        if os.path.isfile(f):
            res[n] = level_stats(label, load(f))
    a, b = res['ps5_h'][0]['rms_active'], res['larp_h'][0]['rms_active']
    if a and b:
        print(f'  PS5 haptics vs larp mix (active rms): {20 * np.log10(a / b):+.1f} dB'
              + (f';  vs larp sent: {20 * np.log10(a / res["larp_s"][0]["rms_active"]):+.1f} dB' if 'larp_s' in res else ''))

    if png:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(4, 1, figsize=(12, 10), sharex=False)
        for name, col in (('PS5', '#257de0'), ('larp', '#e8720c')):
            t, h = data[name]
            ax[0].plot(t, h[:, 0], color=col, lw=1, label=f'{name} large (low freq)')
            ax[1].plot(t, h[:, 1], color=col, lw=1, label=f'{name} small (high freq)')
        ax[0].set_ylabel('large motor byte'); ax[1].set_ylabel('small motor byte')
        for key, name, col in (('ps5_h', 'PS5 port', '#257de0'), ('larp_h', 'larp mix x10', '#e8720c'), ('larp_s', 'larp sent', '#1baa8a')):
            if key in res:
                r = res[key][1] * (10 if key == 'larp_h' else 1)
                ax[2].plot(np.arange(len(r)) * BIN, r, color=col, lw=1, label=name)
                s = res[key][2]
                if s:
                    band = (s['f'] > 10) & (s['f'] < 1500)
                    ax[3].semilogy(s['f'][band], s['p'][band] / s['p'][band].max(), color=col, lw=1, label=name)
        ax[2].set_ylabel(f'haptics rms per {BIN}s'); ax[2].set_xlabel('s')
        ax[3].set_ylabel('haptics spectrum (norm.)'); ax[3].set_xlabel('Hz')
        for a_ in ax:
            a_.legend(fontsize=8, loc='upper right'); a_.grid(alpha=.3)
        fig.tight_layout()
        fig.savefig(png, dpi=110)
        print('\nplot:', png)


if __name__ == '__main__':
    main()
