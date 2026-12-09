"""Decode padlog (PS5) and larp-effectlog (larp) trigger logs, and compare the effects.

    python -I compare_effects.py PS5_LOG [LARP_LOG]

PS5_LOG: a padlog file (captures\\padlog-*.txt, or /data/padlog/*.txt from the console).
LARP_LOG: larp's logs\\play-effectlog.log (lines "trigger effect: ...").

For each side it lists the distinct effects per trigger (Sony mode and params) with how often and
when first seen, and the 11 DualSense bytes larp's encoder (ps5_trigger.rs) makes of them; then
the effects seen on only one side. Run with --self-test to check the decoder.
"""
import re
import sys
from collections import OrderedDict

MODES = {0: 'OFF', 1: 'FEEDBACK', 2: 'WEAPON', 3: 'VIBRATION', 4: 'MULTI_FEEDBACK',
         5: 'SLOPE_FEEDBACK', 6: 'MULTI_VIBRATION'}
PARAM_LEN = {0: 0, 1: 2, 2: 3, 3: 3, 4: 10, 5: 4, 6: 11}
# The title's effect kinds (larp's log) and the Sony modes the PS5 apply turns them into.
KIND_TO_MODE = {2: 0, 3: 1, 4: 2, 5: 3, 7: 4, 8: 5, 9: 6}


def zones(mode, strengths):
    out = [0] * 11
    active = force = 0
    for i, s in enumerate(strengths):
        if s > 0:
            active |= 1 << i
            force |= ((min(s, 8) - 1) & 7) << (3 * i)
    if not active:
        out[0] = 0x05
        return out
    out[0] = mode
    out[1:3] = active.to_bytes(2, 'little')
    out[3:7] = force.to_bytes(4, 'little')
    return out


def larp_encode(mode, p):
    """Python port of larp's ps5_trigger::encode, from the Sony mode and its params."""
    if mode == 0:
        return [0x05] + [0] * 10
    if mode == 1:
        pos, strength = p[0], p[1]
        return zones(0x21, [strength if i >= min(pos, 9) else 0 for i in range(10)])
    if mode == 2:
        start = min(max(p[0], 2), 7)
        end = min(max(p[1], start + 1), 8)
        if p[2] == 0:
            return [0x05] + [0] * 10
        out = [0] * 11
        out[0] = 0x25
        out[1:3] = ((1 << start) | (1 << end)).to_bytes(2, 'little')
        out[3] = (min(p[2], 8) - 1) & 7
        return out
    if mode == 3:
        pos, amp, freq = p
        if freq == 0:
            return [0x05] + [0] * 10
        out = zones(0x26, [amp if i >= min(pos, 9) else 0 for i in range(10)])
        if out[0] == 0x26:
            out[9] = freq
        return out
    if mode == 4:
        return zones(0x21, p[:10])
    if mode == 5:
        start = min(p[0], 8)
        end = min(max(p[1], start + 1), 9)
        s0, s1 = p[2], p[3]
        slope = (s1 - s0) / (end - start)
        s = [0] * 10
        for i in range(10):
            if i >= start:
                s[i] = int(round_half_away(s0 + slope * (i - start))) if i <= end else s1
        return zones(0x21, s)
    if mode == 6:
        freq, amps = p[0], p[1:11]
        if freq == 0:
            return [0x05] + [0] * 10
        out = zones(0x26, amps)
        if out[0] == 0x26:
            out[9] = freq
        return out
    return None


def round_half_away(x):
    # Rust's f32::round rounds half away from zero.
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


def fmt(mode, params):
    return f"{MODES.get(mode, mode)}({' '.join(str(b) for b in params)})"


def hexs(b):
    return ' '.join(f'{x:02x}' for x in b) if b is not None else '?'


PS5_RE = re.compile(r'^(?:\S+ )?(\d\d:\d\d:\d\d) \+\d+ pad=(\d) trigger mask=\w+ '
                    r'L2 mode=(\d+) params=\[([0-9a-f ]*)\](?: rest=\[[0-9a-f ]*\])? '
                    r'R2 mode=(\d+) params=\[([0-9a-f ]*)\]')
LARP_RE = re.compile(r'(\d\d:\d\d:\d\d)\.\d+Z?.*trigger effect: (L2|R2) kind=(-?\d+) '
                     r'values=\[([0-9a-f ]*)\]')


def parse_hex(s):
    return [int(x, 16) for x in s.split()] if s.strip() else []


def ps5_effects(lines):
    """[(time, trigger, mode, params)] for each change of each trigger."""
    out, last = [], {}
    for line in lines:
        m = PS5_RE.search(line)
        if not m:
            continue
        t, pad = m.group(1), m.group(2)
        for trig, mode, params in (('L2', m.group(3), m.group(4)), ('R2', m.group(5), m.group(6))):
            eff = (int(mode), tuple(parse_hex(params)))
            if last.get((pad, trig)) != eff:
                last[(pad, trig)] = eff
                out.append((t, trig, eff[0], eff[1]))
    return out


def larp_effects(lines):
    out = []
    for line in lines:
        m = LARP_RE.search(line)
        if not m:
            continue
        kind = int(m.group(3))
        mode = KIND_TO_MODE.get(kind)
        if mode is None:
            continue
        values = parse_hex(m.group(4))
        out.append((m.group(1), m.group(2), mode, tuple(values[:PARAM_LEN[mode]])))
    return out


def summarize(name, effects):
    table = OrderedDict()
    for t, trig, mode, params in effects:
        key = (trig, mode, params)
        if key not in table:
            table[key] = [t, 0]
        table[key][1] += 1
    print(f'== {name}: {len(effects)} changes, {len(table)} distinct effects')
    for (trig, mode, params), (first, count) in table.items():
        print(f'  {trig} {fmt(mode, params):40s} x{count:<4d} first {first}  '
              f'larp bytes [{hexs(larp_encode(mode, list(params)))}]')
    return set(table)


def read(path):
    with open(path, encoding='utf-8', errors='replace') as f:
        return f.readlines()


def self_test():
    ps5 = ['23:10:01 +5 pad=0 trigger mask=03 L2 mode=4 params=[00 00 00 00 00 00 02 03 02 02] '
           'R2 mode=2 params=[02 06 08]',
           '23:10:02 +9 pad=0 trigger mask=03 L2 mode=4 params=[00 00 00 00 00 00 02 03 02 02] '
           'R2 mode=0 params=[]']
    e = ps5_effects(ps5)
    assert e[0] == ('23:10:01', 'L2', 4, (0, 0, 0, 0, 0, 0, 2, 3, 2, 2)), e
    assert e[1] == ('23:10:01', 'R2', 2, (2, 6, 8)), e
    assert e[2] == ('23:10:02', 'R2', 0, ()), e and len(e) == 3
    # The bytes larp's own unit tests pin down.
    assert larp_encode(2, [2, 6, 8]) == [0x25, 0x44, 0, 7, 0, 0, 0, 0, 0, 0, 0]
    assert larp_encode(6, [40, 0, 0, 0, 0, 0, 0, 0, 2, 8, 0])[:3] == [0x26, 0x80, 0x01]
    assert larp_encode(5, [0, 7, 1, 8])[1:3] == [0xff, 0x03]
    larp = ['2026-12-08T21:00:00.123Z  INFO x: trigger effect: R2 kind=4 values=[02 06 08 00 00 00 '
            '00 00 00 00 00 00 00 00 00 00] -> Weapon -> pad=[25 44 00 07 00 00 00 00 00 00 00]']
    assert larp_effects(larp) == [('21:00:00', 'R2', 2, (2, 6, 8))]
    print('self-test ok')


def main(argv):
    if argv[1:2] == ['--self-test']:
        self_test()
        return
    if len(argv) < 2:
        print(__doc__)
        sys.exit(2)
    ps5 = summarize('PS5 (padlog)', ps5_effects(read(argv[1])))
    if len(argv) > 2:
        larp = summarize('larp (effect log)', larp_effects(read(argv[2])))
        print('== only on the PS5:')
        for k in sorted(ps5 - larp):
            print(f'  {k[0]} {fmt(k[1], k[2])}')
        print('== only on larp:')
        for k in sorted(larp - ps5):
            print(f'  {k[0]} {fmt(k[1], k[2])}')


if __name__ == '__main__':
    main(sys.argv)
