"""Decodes a padcap capture (.bin from padcap_receive.py, or /data/padcap/*.bin from the PS5).

    python padcap_decode.py captures/20261208-190500-ps5cap-name.bin

Writes, next to it, a folder <name>/ with:
  haptics.wav    pad haptics port, 2 ch float32 48 kHz (what drives the actuators)
  speaker.wav    pad speaker port, 1 ch float32 48 kHz
  events.txt     vibration, trigger effects and light bar calls, with PC and capture times
  events.jsonl   the same, one JSON object per line (for replay tools)
  audio-blocks.csv  each audio block: time, port, attributes, peak level
  larp captures (larpcap-*.bin) also: haptics-sent.wav / speaker-sent.wav (what larp handed WASAPI:
  channels 3-4 and 1-2, after gain and rumble, 2 ch each) and hid.txt (HID output reports)
Times: "t" is seconds since the first record (PS5 TSC); "pc" is the PC clock, from the receiver's
PC-time records (absent for files copied from the PS5). Gaps between audio blocks longer than a
block are filled with silence, so the WAVs keep real time.
"""
import array, bisect, datetime, json, os, struct, sys

HDR = struct.Struct('<QIHHQQQ')
BLOCK_FRAMES = 256
RATE = 48000
MODES = {0: 'OFF', 1: 'FEEDBACK', 2: 'WEAPON', 3: 'VIBRATION', 4: 'MULTI_POSITION_FEEDBACK',
         5: 'SLOPE_FEEDBACK', 6: 'MULTI_POSITION_VIBRATION'}
MODE_LEN = {0: 0, 1: 2, 2: 3, 3: 3, 4: 10, 5: 4, 6: 11}


def records(data):
    pos = 32
    while pos + HDR.size <= len(data):
        stamp, ln, typ, extra, tsc, a0, a1 = HDR.unpack_from(data, pos)
        if ln < HDR.size or pos + ln > len(data):
            break
        yield typ, extra, tsc, a0, a1, data[pos + HDR.size:pos + ln]
        pos += ln


def trigger_text(b):
    parts = [f'mask={b[0]:02x}']
    for i, name in enumerate(('L2', 'R2')):
        c = b[8 + 0x38 * i:8 + 0x38 * (i + 1)]
        mode = struct.unpack_from('<I', c, 0)[0]
        n = MODE_LEN.get(mode, 48)
        params = c[8:8 + n].hex(' ')
        rest = c[8 + n:].rstrip(b'\0')
        parts.append(f'{name} {MODES.get(mode, mode)} [{params}]' + (f' rest=[{rest.hex(" ")}]' if rest else ''))
    return ' '.join(parts)


def write_wav(path, samples, channels):
    raw = samples.tobytes()
    with open(path, 'wb') as f:
        f.write(b'RIFF' + struct.pack('<I', 36 + len(raw)) + b'WAVE')
        f.write(b'fmt ' + struct.pack('<IHHIIHH', 16, 3, channels, RATE, RATE * channels * 4, channels * 4, 32))
        f.write(b'data' + struct.pack('<I', len(raw)) + raw)


def main():
    path = sys.argv[1]
    data = open(path, 'rb').read()
    if data[:7] != b'PADCAP1':
        sys.exit('not a padcap file')
    tsc_freq = struct.unpack_from('<Q', data, 8)[0]
    out = os.path.splitext(path)[0]
    os.makedirs(out, exist_ok=True)
    recs = list(records(data))
    if not recs:
        sys.exit('no records')
    t0 = min(r[2] for r in recs if r[0] < 100) if any(r[0] < 100 for r in recs) else recs[0][2]
    # TSC -> PC time, from the PC-time records (nearest earlier one).
    pc_marks = sorted((r[3], r[4]) for r in recs if r[0] == 200)

    mark_tsc = [m[0] for m in pc_marks]

    def pc(tsc):
        if not pc_marks:
            return ''
        i = max(bisect.bisect_right(mark_tsc, tsc) - 1, 0)
        best = pc_marks[i]
        ns = best[1] + (tsc - best[0]) * 1e9 / tsc_freq
        return datetime.datetime.fromtimestamp(ns / 1e9).strftime('%H:%M:%S.%f')[:-3]

    def t(tsc):
        return (tsc - t0) / tsc_freq

    # kind -> (wav name, channels). 1-2: the PS5 ports / larp's groups (256-frame blocks);
    # 3-4: larp only, the buffers handed to WASAPI (channels 3-4 and 1-2, any length).
    kinds = {1: ('speaker', 1), 2: ('haptics', 2), 3: ('haptics-sent', 2), 4: ('speaker-sent', 2)}
    wav = {k: array.array('f') for k in kinds}
    chans = {k: v[1] for k, v in kinds.items()}
    end_t = {}  # kind -> time where its audio so far ends
    hid_out = None
    sends_out = None
    last_hid = None
    last_attrs = {}
    blocks = open(os.path.join(out, 'audio-blocks.csv'), 'w')
    blocks.write('t,pc,port,kind,attrs,peak\n')
    ev_txt = open(os.path.join(out, 'events.txt'), 'w')
    ev_json = open(os.path.join(out, 'events.jsonl'), 'w')
    counts = {}
    last_light = {}
    for typ, extra, tsc, a0, a1, body in recs:
        counts[typ] = counts.get(typ, 0) + 1
        ev = None
        if typ == 1:
            ev = {'type': 'vibration', 'handle': a0, 'large': body[0], 'small': body[1]}
            text = f'vibration large={body[0]} small={body[1]}'
        elif typ == 2:
            ev = {'type': 'trigger', 'handle': a0, 'param': body[:0x78].hex()}
            text = 'trigger ' + trigger_text(body)
        elif typ == 3:
            rgb = tuple(body[:3])
            if last_light.get(a0) == rgb:
                continue
            last_light[a0] = rgb
            ev = {'type': 'lightbar', 'handle': a0, 'rgb': list(rgb)}
            text = f'lightbar {rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}'
        elif typ == 4:
            ev = {'type': 'lightbar-reset', 'handle': a0}
            text = 'lightbar reset'
        elif typ == 5:
            kind = extra & 0xff
            m = extra >> 8
            attrs = []
            for i in range(m):
                idsz, val = struct.unpack_from('<QQ', body, 16 * i)
                attrs.append((idsz & 0xffffffff, idsz >> 32, val))
            if kind not in kinds:
                continue
            pcm = body[16 * m:]
            if kind in (1, 2):
                n = chans[kind] * BLOCK_FRAMES
                pcm = pcm[:4 * n]
                if len(pcm) < 4 * n:
                    continue
            else:
                pcm = pcm[:4 * chans[kind] * int(a1)]
                if not pcm:
                    continue
            frames = len(pcm) // (4 * chans[kind])
            # Keep real time: silence before the first block and in gaps (missed blocks, or
            # times larp's player had nothing to play).
            start = t(tsc)
            prev_end = end_t.get(kind, 0.0)
            gap = start - prev_end
            if gap > max(2 * frames / RATE, 0.010) or (kind not in end_t and gap > 0):
                wav[kind].extend([0.0] * int(round(gap * RATE)) * chans[kind])
                prev_end = start
            end_t[kind] = prev_end + frames / RATE
            samples = array.array('f', pcm)
            wav[kind].extend(samples)
            peak = max(max(samples), -min(samples))
            a_txt = ' '.join(f'{i}:{s}={v:#x}' for i, s, v in attrs if i != 0)
            blocks.write(f'{t(tsc):.4f},{pc(tsc)},{a0:#x},{kinds[kind][0]},{a_txt},{peak:.4f}\n')
            if kind in (1, 2) and last_attrs.get(kind) != a_txt:
                last_attrs[kind] = a_txt
                ev = {'type': 'audio-attrs', 'port': 'speaker' if kind == 1 else 'haptics', 'attrs': a_txt}
                text = f'{"speaker" if kind == 1 else "haptics"} port attributes {a_txt}'
        elif typ == 6:  # larp: an HID output report as written to the pad
            if hid_out is None:
                hid_out = open(os.path.join(out, 'hid.txt'), 'w')
            rep_bytes = body[:int(a1)]
            if rep_bytes != last_hid:
                last_hid = rep_bytes
                hid_out.write(f'{pc(tsc) or "-":12} t={t(tsc):9.3f}  {rep_bytes.hex(" ")}\n')
            continue
        elif typ == 7:  # a voice sent to PadHaptics (PS5 payload and larp)
            if sends_out is None:
                sends_out = open(os.path.join(out, 'sends.csv'), 'w')
                sends_out.write('t,category,route,voice,level,g0,g1,g2,g3,voice_level,site\n')
            lv, g0, g1, g2, g3, vl = struct.unpack_from('<6f', body, 0)
            route = struct.unpack_from('<I', body, 24)[0]
            cat = extra if extra < 0x8000 else extra - 0x10000
            sends_out.write(f'{t(tsc):.4f},{cat},{route},{a0:#x},{lv:.6g},{g0:.4g},{g1:.4g},{g2:.4g},{g3:.4g},{vl:.6g},{a1:#x}\n')
            continue
        elif typ == 101:
            text = 'msg: ' + body.split(b'\0')[0].decode('latin1')
            ev = {'type': 'text', 'text': text[5:]}
        if ev is None:
            continue
        ev['t'] = round(t(tsc), 4)
        p = pc(tsc)
        if p:
            ev['pc'] = p
        ev_txt.write(f'{p or "-":12} t={t(tsc):9.3f}  {text}\n')
        ev_json.write(json.dumps(ev) + '\n')
    for kind, (name, _) in kinds.items():
        if wav[kind]:
            write_wav(os.path.join(out, f'{name}.wav'), wav[kind], chans[kind])
            secs = len(wav[kind]) / chans[kind] / RATE
            peak = max(max(wav[kind]), -min(wav[kind]))
            print(f'{name}.wav: {secs:.1f} s, peak {peak:.3f}')
    if hid_out:
        hid_out.close()
        print('hid.txt: the HID output reports (consecutive repeats left out)')
    names = {1: 'vibration', 2: 'trigger', 3: 'lightbar', 4: 'lightbar reset', 5: 'audio blocks', 6: 'hid reports',
             100: 'sync', 101: 'text', 200: 'pc time'}
    print('records:', ', '.join(f'{names.get(k, k)} {v}' for k, v in sorted(counts.items())))
    print('output in', out)


if __name__ == '__main__':
    main()
