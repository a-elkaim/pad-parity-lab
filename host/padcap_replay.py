"""Replay a padcap capture on a wired DualSense: haptics, adaptive triggers, optionally the motors.

Used by padcap_web.py (Replay in each capture view); also on its own:

    python -I padcap_replay.py --devices                 list the audio devices SDL sees, find the pad
    python -I padcap_replay.py --selftest                check the trigger conversion against larp's own reports
    python -I padcap_replay.py <capture folder> [from] [to]

No install: it drives larp's own SDL3.dll through ctypes (PADCAP_SDL3 overrides the path).
- Haptics: a stereo track played on channels 3/4 of the pad's 4-channel USB audio (its actuators).
  PS5 captures: haptics.wav, what the game wrote to the haptics port (the console plays it as is).
  larp captures: haptics-sent.wav (what larp sent, after its gain and rumble wave), or haptics.wav
  (the game's mix before larp's gain) with the gain you give.
- Triggers: output report 0x02 with both trigger effects. PS5 captures: the ScePadTriggerEffectParam
  records, converted the way larp (PR #3116, encode_multi_position) does. larp captures: the trigger
  bytes of larp's own HID reports (hid.txt).
- Motors (off by default): the captured rumble values as DualSense rumble emulation. On a PC the pad
  switches its audio haptics off while those run (SDL: "Disable audio haptics"), the PS5 does not.
"""
import ctypes, json, os, re, struct, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
SDL_PATH = os.environ.get('PADCAP_SDL3') or 'SDL3.dll'  # e.g. larp's bin\SDL3.dll
RATE = 48000
SONY = 0x054C
DUALSENSE_PIDS = (0x0CE6, 0x0DF2)  # DualSense, DualSense Edge
REPORT_LEN = 48  # USB output report 0x02


# ---------------------------------------------------------------- tone test
# Does the pad (or the path to it) alias? The claim to test: the DualSense takes 48 kHz on its
# haptic channels and keeps 3 kHz of it without filtering, so a tone at f above 1.5 kHz comes
# out at 3000 - f. Each pair below plays a reference tone, then its mirror about 1.5 kHz:
# - the mirror feels and sounds like the reference: aliasing (a band limit is needed);
# - the mirror is a faint high whine or nothing: no aliasing at that frequency.
# The sweep rises from 100 Hz to 3 kHz: with aliasing, its pitch turns back down after 1.5 kHz.
TONE_PAIRS = ((500, 2500), (1000, 2000), (250, 2750))
TONE_SEG, TONE_GAP, TONE_FADE = 2.0, 1.0, 0.03


def tone_program(program, level_db=-12.0, freq=None):
    """(interleaved stereo samples, segments [(start s, end s, label)]) for a tone test."""
    import array
    import math
    amp = 10 ** (float(level_db) / 20)
    if not 0 < amp <= 1:
        raise ValueError('level is in dBFS, at most 0')
    parts = []  # (seconds, label, f(t) phase function or None)
    if program == 'alias':
        for ref, mirror in TONE_PAIRS:
            parts += [(TONE_SEG, f'{ref} Hz (reference)', ref), (TONE_GAP, 'silence', None),
                      (TONE_SEG, f'{mirror} Hz (aliases to {3000 - mirror} Hz if unfiltered)', mirror),
                      (TONE_GAP, 'silence', None)]
    elif program == 'sweep':
        parts = [(20.0, 'sweep 100 Hz to 3 kHz (pitch turns back after 1.5 kHz if it aliases)', 'sweep')]
    elif program == 'single':
        f = float(freq or 0)
        if not 20 <= f <= 20000:
            raise ValueError('frequency is 20 to 20000 Hz')
        parts = [(5.0, f'{f:g} Hz', f)]
    else:
        raise ValueError('program is alias, sweep or single')
    out, segs, t0 = array.array('f'), [], 0.0
    for secs, label, f in parts:
        n = int(secs * RATE)
        fade = int(TONE_FADE * RATE)
        seg = array.array('f', bytes(8 * n))
        if f is not None:
            phase = 0.0
            for i in range(n):
                if f == 'sweep':
                    hz = 100 * (30 ** (i / n))  # 100 Hz -> 3 kHz, logarithmic
                else:
                    hz = f
                phase += 2 * math.pi * hz / RATE
                g = amp * min(1.0, i / fade, (n - 1 - i) / fade)
                v = g * math.sin(phase)
                seg[2 * i] = seg[2 * i + 1] = v
        out.extend(seg)
        segs.append((t0, t0 + secs, label))
        t0 += secs
    return out, segs


# ---------------------------------------------------------------- capture data
def load_wav(path):
    """Interleaved float samples and channel count of a PCM16 or float32 WAV."""
    with open(path, 'rb') as f:
        data = f.read()
    if data[:4] != b'RIFF' or data[8:12] != b'WAVE':
        raise ValueError(f'{path}: not a WAV file')
    pos, fmt, body = 12, None, None
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack_from('<I', data, pos + 4)[0]
        chunk = data[pos + 8:pos + 8 + size]
        if cid == b'fmt ':
            fmt = struct.unpack_from('<HHIIHH', chunk)
        elif cid == b'data':
            body = chunk
        pos += 8 + size + (size & 1)
    if not fmt or body is None:
        raise ValueError(f'{path}: no fmt/data chunk')
    tag, ch, rate, _, _, bits = fmt
    if rate != RATE:
        raise ValueError(f'{path}: {rate} Hz, expected {RATE}')
    import array
    if tag == 3 and bits == 32:
        a = array.array('f'); a.frombytes(body[:len(body) // 4 * 4])
    elif tag == 1 and bits == 16:
        a = array.array('h'); a.frombytes(body[:len(body) // 2 * 2]); a = array.array('f', (v / 32768 for v in a))
    else:
        raise ValueError(f'{path}: format {tag}/{bits} bits not handled')
    return a, ch


def effect_off():
    return bytes([0x05] + [0] * 10)


def encode_multi(mode, strengths, freq=0):
    """larp's encode_multi_position: zone mask, 3-bit (strength - 1) per zone, frequency at byte 9."""
    mask = packed = 0
    for zone, s in enumerate(strengths[:10]):
        if s:
            mask |= 1 << zone
            packed |= (min(s, 8) - 1) << (3 * zone)
    if not mask:
        return effect_off()
    e = bytearray(11)
    e[0], e[1], e[2] = mode, mask & 0xFF, (mask >> 8) & 0x03
    e[3:7] = packed.to_bytes(4, 'little')
    e[9] = freq
    return bytes(e)


def ps5_command(mode, d):
    """One ScePadTriggerEffectCommand (mode, its data bytes) as an 11-byte DualSense effect."""
    if mode == 0:  # OFF
        return effect_off()
    if mode == 1:  # FEEDBACK {position, strength}
        return encode_multi(0x21, [d[1] if z >= d[0] else 0 for z in range(10)])
    if mode == 2:  # WEAPON {startPosition, endPosition, strength}
        if not d[2]:
            return effect_off()
        mask = (1 << d[0]) | (1 << d[1])
        return bytes([0x25, mask & 0xFF, (mask >> 8) & 0xFF, min(d[2], 8) - 1] + [0] * 7)
    if mode == 3:  # VIBRATION {position, amplitude, frequency}
        return encode_multi(0x26, [d[1] if z >= d[0] else 0 for z in range(10)], d[2])
    if mode == 4:  # MULTIPLE_POSITION_FEEDBACK {strength[10]}
        return encode_multi(0x21, list(d[:10]))
    if mode == 5:  # SLOPE_FEEDBACK {startPosition, endPosition, startStrength, endStrength}
        a, b, sa, sb = d[:4]
        z = [0] * 10
        for i in range(10):
            if a <= i <= b and b > a:
                z[i] = round(sa + (sb - sa) * (i - a) / (b - a))
            elif i > b:
                z[i] = sb
        return encode_multi(0x21, z)
    if mode == 6:  # MULTIPLE_POSITION_VIBRATION {frequency, strength[10]}
        return encode_multi(0x26, list(d[1:11]), d[0])
    return None


def boost(effect, k):
    """An 11-byte DualSense effect with k more force steps (0-7) in every active zone,
    to find by feel the PS5's force for a strength (feedback 0x21, vibration 0x26, weapon 0x25)."""
    if not effect or not k or effect[0] not in (0x21, 0x25, 0x26):
        return effect
    e = bytearray(effect)
    if e[0] == 0x25:
        e[3] = min(e[3] + k, 7)
        return bytes(e)
    mask = e[1] | (e[2] & 0x03) << 8
    packed = int.from_bytes(e[3:7], 'little')
    for z in range(10):
        if mask >> z & 1:
            f = min((packed >> (3 * z) & 7) + k, 7)
            packed = packed & ~(7 << (3 * z)) | f << (3 * z)
    e[3:7] = packed.to_bytes(4, 'little')
    return bytes(e)


def ps5_triggers(param_hex):
    """(L2, R2) effects of a ScePadTriggerEffectParam; None for a trigger its mask leaves alone."""
    b = bytes.fromhex(param_hex)
    out = []
    for k in range(2):  # command[0] = L2, command[1] = R2 (56 bytes each, after mask + 7 padding)
        o = 8 + 56 * k
        if not b[0] & (1 << k):
            out.append(None)
            continue
        out.append(ps5_command(int.from_bytes(b[o:o + 4], 'little'), b[o + 8:o + 56]))
    return tuple(out)


HID_LINE = re.compile(r'^\S+\s+t=\s*([\d.]+)\s+((?:[0-9a-f]{2} ?)+)$')


def larp_reports(folder):
    """(t, report bytes) of larp's own HID writes (hid.txt)."""
    p = os.path.join(folder, 'hid.txt')
    out = []
    if os.path.isfile(p):
        for line in open(p):
            m = HID_LINE.match(line.strip())
            if m:
                out.append((float(m.group(1)), bytes.fromhex(m.group(2))))
    return out


def timeline(folder, triggers=True, motors=False):
    """Sorted (t, L2|None, R2|None, (large, small)|None) changes of the capture."""
    larp = os.path.basename(folder.rstrip('\\/')).find('larpcap') >= 0
    ev = []
    for line in open(os.path.join(folder, 'events.jsonl')):
        e = json.loads(line)
        if e['type'] == 'trigger' and triggers and not larp:
            l2, r2 = ps5_triggers(e['param'])
            ev.append((e['t'], l2, r2, None))
        elif e['type'] == 'vibration' and motors:
            ev.append((e['t'], None, None, (int(e['large']), int(e['small']))))
    if larp and triggers:
        for t, r in larp_reports(folder):
            if len(r) >= 33 and r[0] == 0x02:
                ev.append((t, bytes(r[22:33]) if r[1] & 0x08 else None, bytes(r[11:22]) if r[1] & 0x04 else None, None))
    ev.sort(key=lambda e: e[0])
    return ev


# Trigger motor power reduction for the running replay (0-7, 12.5 % steps; 0 = full power).
TRIG_REDUCE = 0


def report(l2, r2, motors, rumble_bits):
    """USB output report 0x02: both trigger effects, and the motors with rumble emulation when asked.
    Always sets the motor power level (flag byte 2 bit 0x40; byte 37 low nibble = trigger reduction,
    high nibble = rumble reduction, left at 0)."""
    r = bytearray(REPORT_LEN)
    r[0] = 0x02
    r[1] = 0x04 | 0x08 | (0x03 if rumble_bits else 0)
    r[2] = 0x40
    r[37] = TRIG_REDUCE & 7
    r[3], r[4] = motors[1], motors[0]  # right (light, small), left (heavy, large)
    r[11:22] = r2
    r[22:33] = l2
    return bytes(r)


# ---------------------------------------------------------------- SDL3
class SDLAudioSpec(ctypes.Structure):
    _fields_ = [('format', ctypes.c_int), ('channels', ctypes.c_int), ('freq', ctypes.c_int)]


_sdl = None


def sdl():
    global _sdl
    if _sdl is None:
        if not os.path.isfile(SDL_PATH):
            raise RuntimeError(f'SDL3.dll not found at {SDL_PATH} (set PADCAP_SDL3)')
        d = ctypes.CDLL(SDL_PATH)
        P, I, U, B = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32, ctypes.c_bool
        for name, res, args in [
            ('SDL_Init', B, [U]), ('SDL_QuitSubSystem', None, [U]), ('SDL_GetError', ctypes.c_char_p, []),
            ('SDL_free', None, [P]), ('SDL_SetHint', B, [ctypes.c_char_p, ctypes.c_char_p]),
            ('SDL_GetAudioPlaybackDevices', ctypes.POINTER(U), [ctypes.POINTER(I)]),
            ('SDL_GetAudioDeviceName', ctypes.c_char_p, [U]),
            ('SDL_GetAudioDeviceFormat', B, [U, ctypes.POINTER(SDLAudioSpec), ctypes.POINTER(I)]),
            ('SDL_OpenAudioDeviceStream', P, [U, ctypes.POINTER(SDLAudioSpec), P, P]),
            ('SDL_ResumeAudioStreamDevice', B, [P]), ('SDL_PauseAudioStreamDevice', B, [P]), ('SDL_PutAudioStreamData', B, [P, P, I]),
            ('SDL_GetAudioStreamQueued', I, [P]), ('SDL_ClearAudioStream', B, [P]),
            ('SDL_DestroyAudioStream', None, [P]),
            ('SDL_hid_init', I, []), ('SDL_hid_exit', I, []),
            ('SDL_hid_open', P, [ctypes.c_ushort, ctypes.c_ushort, P]),
            ('SDL_hid_write', I, [P, ctypes.c_char_p, ctypes.c_size_t]), ('SDL_hid_close', I, [P]),
        ]:
            f = getattr(d, name)
            f.restype, f.argtypes = res, args
        _sdl = d
    return _sdl


SDL_INIT_AUDIO = 0x10
SDL_AUDIO_F32 = 0x8120


def err():
    return (sdl().SDL_GetError() or b'').decode(errors='replace')


def audio_devices():
    """[(id, name, channels)] of the playback devices SDL sees (SDL audio must be up)."""
    s = sdl()
    n = ctypes.c_int()
    ids = s.SDL_GetAudioPlaybackDevices(ctypes.byref(n))
    out = []
    for i in range(n.value):
        dev = ids[i]
        spec, frames = SDLAudioSpec(), ctypes.c_int()
        ch = spec.channels if s.SDL_GetAudioDeviceFormat(dev, ctypes.byref(spec), ctypes.byref(frames)) else 0
        out.append((dev, (s.SDL_GetAudioDeviceName(dev) or b'').decode(errors='replace'), ch))
    if ids:
        s.SDL_free(ids)
    return out


# ---------------------------------------------------------------- replay
class Replay:
    """One replay at a time, on its own thread. state: idle | playing | paused | done | error.
    Paused: the haptics and the motors stop, the trigger effects stay applied."""

    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.stop_ev = threading.Event()
        self.pause_ev = threading.Event()
        self.status = {'state': 'idle'}

    def info(self):
        with self.lock:
            return dict(self.status)

    def _set(self, **kw):
        with self.lock:
            self.status.update(kw)

    def start(self, folder, opts):
        if self.thread and self.thread.is_alive():
            raise RuntimeError('a replay is running: stop it first')
        self.stop_ev = threading.Event()
        self.pause_ev = threading.Event()
        name = os.path.basename(folder.rstrip('\\/'))
        self.status = {'state': 'starting', 'name': name, 't': opts.get('from', 0.0)}
        self.thread = threading.Thread(target=self._run, args=(folder, opts), daemon=True)
        self.thread.start()
        return f'replaying {name}'

    def start_tone(self, opts):
        """A tone test on the haptic channels (see tone_program); no triggers, no motors."""
        if self.thread and self.thread.is_alive():
            raise RuntimeError('a replay is running: stop it first')
        program = str(opts.get('program', 'alias'))
        pcm, segs = tone_program(program, float(opts.get('levelDb', -12)), opts.get('freq'))
        self.stop_ev = threading.Event()
        self.pause_ev = threading.Event()
        self.status = {'state': 'starting', 'name': 'tone', 't': 0.0}
        o = {'tone': (pcm, 2, segs), 'triggers': False, 'motors': False, 'haptics': True}
        self.thread = threading.Thread(target=self._run, args=(None, o), daemon=True)
        self.thread.start()
        return f'tone test: {program}'

    def pause(self):
        """Toggles pause; returns the new state."""
        if not (self.thread and self.thread.is_alive()):
            raise RuntimeError('no replay is running')
        if self.pause_ev.is_set():
            self.pause_ev.clear()
            return 'replay resumed'
        self.pause_ev.set()
        return 'replay paused (trigger effects kept)'

    def stop(self):
        self.stop_ev.set()
        if self.thread:
            self.thread.join(3)
        return 'replay stopped'

    def _run(self, folder, o):
        global TRIG_REDUCE
        s = sdl()
        audio_up = hid_up = False
        stream = dev = None
        motors_used = False
        try:
            t0, t1 = float(o.get('from', 0)), o.get('to')
            gain = 10 ** (float(o.get('gainDb', 0)) / 20)
            haptics = o.get('haptics', True)
            segs = []
            if folder is None:  # tone test
                pcm, ch, segs = o['tone']
                track = 'tone'
            else:
                larp = 'larpcap' in os.path.basename(folder)
                track = o.get('track') or ('haptics-sent.wav' if larp else 'haptics.wav')
                if track not in ('haptics.wav', 'haptics-sent.wav'):
                    raise ValueError('bad track')
                pcm, ch = load_wav(os.path.join(folder, track))
            frames = len(pcm) // ch
            t1 = frames / RATE if t1 in (None, '') else min(float(t1), frames / RATE)
            if t1 <= t0:
                raise ValueError('empty range')
            # 4-channel buffer: speaker channels silent, the haptics track on 3/4.
            import array
            a, b = int(t0 * RATE), int(t1 * RATE)
            buf = array.array('f', bytes(16 * (b - a)))
            if haptics:
                for i in range(a, b):
                    j = 4 * (i - a)
                    for k in range(2):
                        v = pcm[i * ch + min(k, ch - 1)] * gain
                        buf[j + 2 + k] = 1.0 if v > 1 else (-1.0 if v < -1 else v)
            ev = [] if folder is None else \
                [e for e in timeline(folder, o.get('triggers', True), o.get('motors', False)) if e[0] < t1]
            fl, fr = int(o.get('forceL2', 0) or 0), int(o.get('forceR2', 0) or 0)
            if not (0 <= fl <= 7 and 0 <= fr <= 7):
                raise ValueError('force steps are 0-7')
            ev = [(t, boost(a, fl), boost(b, fr), m) for t, a, b, m in ev]
            red = int(o.get('triggerReduce', 0) or 0)
            if not 0 <= red <= 7:
                raise ValueError('trigger power reduction is 0-7')
            TRIG_REDUCE = red
            # The state at t0, then the changes inside the range.
            l2, r2, mot = effect_off(), effect_off(), (0, 0)
            later = []
            for e in ev:
                if e[0] <= t0:
                    l2, r2, mot = e[1] or l2, e[2] or r2, e[3] or mot
                else:
                    later.append(e)

            if not s.SDL_Init(SDL_INIT_AUDIO):
                raise RuntimeError('SDL audio: ' + err())
            audio_up = True
            pads = [d for d in audio_devices() if 'dualsense' in d[1].lower()]
            if haptics and not pads:
                raise RuntimeError('no DualSense audio device: plug the pad in with USB')
            if haptics:
                spec = SDLAudioSpec(SDL_AUDIO_F32, 4, RATE)
                stream = s.SDL_OpenAudioDeviceStream(pads[0][0], ctypes.byref(spec), None, None)
                if not stream:
                    raise RuntimeError('open the pad audio: ' + err())
            if s.SDL_hid_init() != 0:
                raise RuntimeError('SDL hid: ' + err())
            hid_up = True
            for pid in DUALSENSE_PIDS:
                dev = s.SDL_hid_open(SONY, pid, None)
                if dev:
                    break
            if not dev and (o.get('triggers', True) or o.get('motors')):
                raise RuntimeError('cannot open the DualSense HID device: ' + err())

            def write(rep):
                if dev and s.SDL_hid_write(dev, rep, len(rep)) < 0:
                    raise RuntimeError('HID write: ' + err())

            write(report(l2, r2, mot, mot != (0, 0)))
            motors_used = mot != (0, 0)
            self._set(state='playing', track=track if haptics else None, dur=t1 - t0)
            raw = buf.tobytes()
            put, step = 0, 16 * RATE // 100  # 10 ms
            if stream:
                s.SDL_ResumeAudioStreamDevice(stream)
            start = time.perf_counter()
            k = 0
            while not self.stop_ev.is_set():
                if self.pause_ev.is_set():
                    # Hold: silence the haptics and the motors, keep the trigger effects.
                    if stream:
                        s.SDL_PauseAudioStreamDevice(stream)
                    if mot != (0, 0):
                        write(report(l2, r2, (0, 0), True))
                    write(report(l2, r2, (0, 0), False))
                    self._set(state='paused')
                    held = time.perf_counter()
                    while self.pause_ev.is_set() and not self.stop_ev.is_set():
                        time.sleep(0.02)
                    if self.stop_ev.is_set():
                        break
                    start += time.perf_counter() - held
                    if mot != (0, 0):
                        write(report(l2, r2, mot, True))
                    if stream:
                        s.SDL_ResumeAudioStreamDevice(stream)
                    self._set(state='playing')
                if stream:
                    # keep ~80 ms queued; the position heard is what went in minus what waits
                    while put < len(raw) and s.SDL_GetAudioStreamQueued(stream) < 16 * RATE * 8 // 100:
                        chunk = raw[put:put + step]
                        s.SDL_PutAudioStreamData(stream, chunk, len(chunk))
                        put += len(chunk)
                    pos = (put - s.SDL_GetAudioStreamQueued(stream)) / 16 / RATE
                    finished = put >= len(raw) and s.SDL_GetAudioStreamQueued(stream) == 0
                else:
                    pos = time.perf_counter() - start
                    finished = pos >= t1 - t0
                now = t0 + pos
                changed = False
                while k < len(later) and later[k][0] <= now:
                    _, nl2, nr2, nm = later[k]
                    l2, r2 = nl2 or l2, nr2 or r2
                    if nm is not None:
                        if mot != (0, 0) and nm == (0, 0):
                            write(report(l2, r2, (0, 0), True))  # stop the motors...
                        mot = nm
                    changed = True
                    k += 1
                if changed:
                    write(report(l2, r2, mot, mot != (0, 0)))  # ...then leave the haptics on
                    motors_used |= mot != (0, 0)
                if segs:
                    self._set(t=round(now, 3), label=next((s[2] for s in segs if s[0] <= now < s[1]), ''))
                else:
                    self._set(t=round(now, 3))
                if finished:
                    break
                time.sleep(0.004)
            self._set(state='done' if not self.stop_ev.is_set() else 'stopped')
        except Exception as e:
            self._set(state='error', error=str(e))
        finally:
            try:
                if dev:
                    TRIG_REDUCE = 0
                    off = effect_off()
                    if motors_used:
                        s.SDL_hid_write(dev, report(off, off, (0, 0), True), REPORT_LEN)
                    rel = report(off, off, (0, 0), False)
                    s.SDL_hid_write(dev, rel, REPORT_LEN)
                    s.SDL_hid_close(dev)
                if stream:
                    s.SDL_ClearAudioStream(stream)
                    s.SDL_DestroyAudioStream(stream)
                if hid_up:
                    s.SDL_hid_exit()
                if audio_up:
                    s.SDL_QuitSubSystem(SDL_INIT_AUDIO)
            except Exception as e:
                self._set(cleanup_error=str(e))


REPLAY = Replay()


# ---------------------------------------------------------------- command line
def selftest():
    logs = os.environ.get('PADCAP_CAPTURES') or os.path.join(os.path.dirname(HERE), 'captures')
    # The PS5 records and larp's reports of the same effects: L2 [..2 1 1] / R2 [..1].
    ps5 = '0300000000000000' + '04000000' + '00000000' + '00000000000000020101' + '00' * 38 + \
          '04000000' + '00000000' + '00000000000000010000' + '00' * 38
    l2, r2 = ps5_triggers(ps5)
    want_l2 = bytes.fromhex('2180030000200000000000')
    want_r2 = bytes.fromhex('2180000000000000000000')
    assert len(bytes.fromhex(ps5)) == 120
    assert l2 == want_l2, l2.hex()
    assert r2 == want_r2, r2.hex()
    assert ps5_command(0, bytes(48)) == effect_off()
    assert ps5_command(4, bytes([1] * 10) + bytes(38)) == bytes([0x21, 0xFF, 0x03] + [0] * 8)
    rep = report(l2, r2, (0, 0), False)
    assert rep[2] == 0x40 and rep[37] == 0
    assert rep[1] == 0x0C and len(rep) == REPORT_LEN
    assert report(l2, r2, (50, 60), True)[1:5] == bytes([0x0F, 0x40, 60, 50])
    # Every PS5 trigger record in the captures converts, and matches a report larp sent.
    seen_larp = set()
    for d in os.listdir(logs):
        p = os.path.join(logs, d)
        if 'larpcap' in d and os.path.isdir(p):
            for _, r in larp_reports(p):
                seen_larp.update({r[11:22], r[22:33]})
    conv = set()
    for d in os.listdir(logs):
        p = os.path.join(logs, d, 'events.jsonl')
        if 'ps5cap' in d and os.path.isfile(p):
            for line in open(p):
                e = json.loads(line)
                if e['type'] == 'trigger':
                    conv.update(x for x in ps5_triggers(e['param']) if x)
    unmatched = conv - seen_larp - {effect_off()}
    print(f'selftest ok: {len(conv)} distinct PS5 effects converted, {len(conv) - len(unmatched)} also in larp reports'
          + (f'; not in larp: {[u.hex() for u in unmatched]}' if unmatched else ''))


def main(argv):
    if argv[:1] == ['--selftest']:
        return selftest()
    if argv[:1] == ['--devices']:
        if not sdl().SDL_Init(SDL_INIT_AUDIO):
            raise SystemExit(err())
        for d in audio_devices():
            print(d)
        sdl().SDL_QuitSubSystem(SDL_INIT_AUDIO)
        return
    if argv[:1] == ['--tone']:
        prog = argv[1] if len(argv) > 1 else 'alias'
        opts = {'program': 'single', 'freq': float(prog)} if prog.replace('.', '').isdigit() else {'program': prog}
        if len(argv) > 2:
            opts['levelDb'] = float(argv[2])
        print(REPLAY.start_tone(opts))
        try:
            while REPLAY.thread.is_alive():
                time.sleep(0.25)
                i = REPLAY.info()
                print('\r', f"{i.get('state')} {i.get('t', 0):6.2f} s  {i.get('label', '')}".ljust(100), end='')
        except KeyboardInterrupt:
            REPLAY.stop()
        print('\n', REPLAY.info())
        return
    folder = argv[0]
    opts = {'from': float(argv[1]) if len(argv) > 1 else 0.0, 'to': float(argv[2]) if len(argv) > 2 else None}
    REPLAY.start(folder, opts)
    try:
        while REPLAY.thread.is_alive():
            time.sleep(0.25)
            print('\r', REPLAY.info(), end='   ')
    except KeyboardInterrupt:
        REPLAY.stop()
    print('\n', REPLAY.info())


if __name__ == '__main__':
    main(sys.argv[1:])
