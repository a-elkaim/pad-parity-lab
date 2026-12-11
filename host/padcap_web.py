"""padcap web app: send the payload, capture live, browse and play captures.

    python padcap_web.py            then open http://127.0.0.1:8765

Python standard library only; listens on 127.0.0.1 (this PC) only. It does the same as
send-payload.ps1, padcap_receive.py, stop-capture.ps1 and padcap_decode.py (which it runs).
Captures go to captures/ at the repo root (or $PADCAP_CAPTURES); the payload is
ps5/padcap/padcap.elf (or $PADCAP_ELF).
"""
import array, collections, datetime, http.server, json, os, queue, re, shutil, socket, struct, subprocess
import sys, threading, time, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python -I leaves the script's folder out
from padcap_replay import REPLAY  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
LOGS = os.environ.get('PADCAP_CAPTURES') or os.path.join(os.path.dirname(HERE), 'captures')
ELF = os.environ.get('PADCAP_ELF') or os.path.join(os.path.dirname(HERE), 'ps5', 'padcap', 'padcap.elf')
DECODER = os.path.join(HERE, 'padcap_decode.py')
HDR = struct.Struct('<QIHHQQQ')
PORT = 8765
# Capture names: <yyyymmdd-hhmmss>-ps5cap|larpcap[-<name>] (older files: padcap|larpcap-<time>).
NAME_RE = re.compile(r'^(\d{8}-\d{6}-(ps5cap|larpcap)(-[A-Za-z0-9_-]{1,80})?|(padcap|larpcap)-\d{8}-\d{6}b?)$')


def slug(text):
    """The name part of a file name: letters, digits, '-' and '_' (other characters become '_')."""
    return re.sub(r'[^A-Za-z0-9_-]+', '_', str(text or '').strip()).strip('_-')[:80]


def is_larp(name):
    return '-larpcap' in name or name.startswith('larpcap-')


def capture_name(kind, when=None, text=''):
    """A new, unused capture name: <time>-<kind>[-<name>]."""
    base = (when or datetime.datetime.now()).strftime('%Y%m%d-%H%M%S') + '-' + kind
    if slug(text):
        base += '-' + slug(text)
    name, n = base, 1
    while os.path.exists(os.path.join(LOGS, name + '.bin')) or os.path.exists(os.path.join(LOGS, name)):
        n += 1
        name = f'{base}-{n}'
    return name


def stamp_of(name):
    m = re.search(r'\d{8}-\d{6}', name)
    return m.group(0) if m else ''
FILE_RE = re.compile(r'^(haptics|speaker)(-sent)?\.wav$')


# ---------------------------------------------------------------- live receiver
class Live:
    def __init__(self):
        self.lock = threading.Lock()
        self.subs = []
        self.sock = None
        self.thread = None
        self.file = None
        self.messages = collections.deque(maxlen=300)

    def publish(self, kind, data):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait((kind, data))
            except queue.Full:
                pass

    def msg(self, text):
        line = f'{time.strftime("%H:%M:%S")} {text}'
        self.messages.append(line)
        self.publish('msg', line)

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self, host, label=''):
        if self.running():
            return 'already receiving'
        self.thread = threading.Thread(target=self.run, args=(host, label), daemon=True)
        self.thread.start()
        return 'receiving'

    def stop(self):
        s = self.sock
        self.sock = None
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        return 'stopped receiving'

    def run(self, host, label=''):
        os.makedirs(LOGS, exist_ok=True)
        path = os.path.join(LOGS, capture_name('ps5cap', text=label) + '.bin')
        self.msg(f'connecting to {host}:9110 ...')
        s = None
        for _ in range(60):
            try:
                s = socket.create_connection((host, 9110), timeout=3)
                break
            except OSError:
                time.sleep(2)
        if s is None:
            self.msg('no connection to padcap (is it running?)')
            return
        s.settimeout(None)
        self.sock = s
        self.file = os.path.basename(path)
        counts = collections.Counter()
        peaks = []  # (kind, peakL, peakR) per audio block since the last push
        last_push = time.time()

        def recv_exact(n):
            b = bytearray()
            while len(b) < n:
                k = s.recv(n - len(b))
                if not k:
                    raise ConnectionError('closed by the PS5')
                b += k
            return bytes(b)

        try:
            with open(path, 'wb') as f:
                head = recv_exact(32)
                if head[:7] != b'PADCAP1':
                    self.msg('not a padcap stream')
                    return
                f.write(head)
                self.msg(f'connected, saving {self.file}')
                while True:
                    h = recv_exact(HDR.size)
                    stamp, ln, typ, extra, tsc, a0, a1 = HDR.unpack(h)
                    if ln < HDR.size or ln > 1 << 20:
                        self.msg(f'bad record length {ln}; stopping')
                        break
                    body = recv_exact(ln - HDR.size)
                    f.write(h)
                    f.write(body)
                    if typ == 101:
                        self.msg('PS5: ' + body.split(b'\0')[0].decode('latin1'))
                    elif typ == 100:
                        f.write(HDR.pack(0, HDR.size, 200, 0, tsc, tsc, time.time_ns()))
                        f.flush()
                        self.publish('stats', dict(counts, file=self.file, bytes=f.tell()))
                        counts.clear()
                    elif typ == 5:
                        kind = extra & 0xff
                        m = extra >> 8
                        pcm = array.array('f', body[16 * m:16 * m + (0x800 if kind == 2 else 0x400)])
                        if kind == 2:
                            l, r = pcm[0::2], pcm[1::2]
                            peaks.append((kind, max(max(l), -min(l)), max(max(r), -min(r))))
                            counts['haptics'] += 1
                        else:
                            p = max(max(pcm), -min(pcm)) if pcm else 0.0
                            peaks.append((kind, p, p))
                            counts['speaker'] += 1
                    else:
                        name = {1: 'vibration', 2: 'trigger', 3: 'lightbar', 4: 'lightbar reset'}.get(typ, str(typ))
                        counts[name] += 1
                        if typ == 1 and (body[0] or body[1]):
                            self.publish('event', {'type': 'vibration', 'large': body[0], 'small': body[1]})
                        elif typ == 2:
                            self.publish('event', {'type': 'trigger'})
                    if time.time() - last_push > 0.1 and peaks:
                        self.publish('peaks', [[k, round(a, 4), round(b, 4)] for k, a, b in peaks])
                        peaks = []
                        last_push = time.time()
        except (ConnectionError, OSError) as e:
            self.msg(f'receiving ended: {e}')
        finally:
            self.sock = None
            try:
                s.close()
            except OSError:
                pass
            self.msg(f'saved {os.path.basename(path)}')
            self.publish('captures', None)


def follow_larp(live, stop, from_end=False):
    """Feeds the live view from the newest larpcap file while larp writes it (larp saves its
    capture itself; nothing is copied). Switches to a newer file when one appears."""
    def newest():
        names = [n for n in os.listdir(LOGS) if is_larp(n) and n.endswith('.bin')] if os.path.isdir(LOGS) else []
        return max(names, key=lambda n: (stamp_of(n), n), default=None)
    name = newest()
    if not name:
        live.msg('no larpcap file yet: start larp with LARP_PADCAP=1')
        return
    while not stop.is_set():
        path = os.path.join(LOGS, name)
        live.follow_file = name
        live.msg(f'following {name}')
        counts = collections.Counter()
        peaks = []
        last_push = last_stats = time.time()
        with open(path, 'rb') as f:
            buf = b''
            if from_end:
                f.seek(scan_records(path)[0])
                from_end = False
            while not stop.is_set():
                chunk = f.read(1 << 20)
                if chunk:
                    buf += chunk
                else:
                    newer = newest()
                    if newer and newer != name and stamp_of(newer) >= stamp_of(name) and os.path.getsize(os.path.join(LOGS, newer)) > 32:
                        name = newer
                        break
                    time.sleep(0.05)
                if f.tell() <= 32 + len(chunk) and buf.startswith(b'PADCAP1'):
                    buf = buf[32:]
                pos = 0
                while len(buf) - pos >= HDR.size:
                    stamp, ln, typ, extra, tsc, a0, a1 = HDR.unpack_from(buf, pos)
                    if ln < HDR.size or ln > 1 << 20:
                        live.msg(f'bad record in {name}; stopped following')
                        return
                    if len(buf) - pos < ln:
                        break
                    body = buf[pos + HDR.size:pos + ln]
                    pos += ln
                    if typ == 5 and extra in (1, 2):
                        pcm = array.array('f', body[:0x800 if extra == 2 else 0x400])
                        if extra == 2:
                            l, r = pcm[0::2], pcm[1::2]
                            peaks.append((2, max(max(l), -min(l)), max(max(r), -min(r))))
                            counts['haptics'] += 1
                        elif pcm:
                            pk = max(max(pcm), -min(pcm))
                            peaks.append((1, pk, pk))
                            counts['speaker'] += 1
                    elif typ == 5:
                        counts['sent buffers'] += 1
                    elif typ == 101:
                        live.msg('larp: ' + body.split(b'\0')[0].decode('latin1'))
                    elif typ == 6:
                        counts['hid reports'] += 1
                    elif typ in (1, 2, 3, 4):
                        nm = {1: 'vibration', 2: 'trigger', 3: 'lightbar', 4: 'lightbar reset'}[typ]
                        counts[nm] += 1
                        if typ == 1 and (body[0] or body[1]):
                            live.publish('event', {'type': 'vibration', 'large': body[0], 'small': body[1]})
                        elif typ == 2:
                            live.publish('event', {'type': 'trigger'})
                buf = buf[pos:]
                now = time.time()
                if peaks and now - last_push > 0.1:
                    live.publish('peaks', [[k, round(a, 4), round(b, 4)] for k, a, b in peaks])
                    peaks = []
                    last_push = now
                if now - last_stats >= 1:
                    live.publish('stats', dict(counts, file=name, bytes=os.path.getsize(path)))
                    counts.clear()
                    last_stats = now
    live.follow_file = None
    live.msg('stopped following the larp capture')


def larp_running_file():
    """The larpcap file larp is writing: the most recently modified one."""
    if not os.path.isdir(LOGS):
        return None
    names = [n for n in os.listdir(LOGS) if is_larp(n) and n.endswith('.bin')]
    if not names:
        return None
    return max(names, key=lambda n: os.path.getmtime(os.path.join(LOGS, n)))


def scan_records(path, start=32):
    """Walks the record headers from `start`; returns (end of the last complete record,
    the bytes of the last PC-time record seen, or None)."""
    size = os.path.getsize(path)
    pos, last_pc = start, None
    with open(path, 'rb') as f:
        while pos + HDR.size <= size:
            f.seek(pos)
            h = f.read(HDR.size)
            stamp, ln, typ, extra, tsc, a0, a1 = HDR.unpack(h)
            if ln < HDR.size or ln > 1 << 20 or pos + ln > size:
                break
            if typ == 200:
                last_pc = h
            pos += ln
    return pos, last_pc


SEGMENT = {}

def rename_capture(name, text):
    """Renames a capture's .bin and decoded folder to <time>-<kind>[-<text>]; returns the new name."""
    path = os.path.join(LOGS, name + '.bin')
    if not os.path.isfile(path):
        raise RuntimeError(f'{name} not found')
    busy(name, 'rename')
    stamp = stamp_of(name)
    kind = 'larpcap' if is_larp(name) else 'ps5cap'
    want = f'{stamp}-{kind}' + ('-' + slug(text) if slug(text) else '')
    if want == name:
        return name
    new = capture_name(kind, datetime.datetime.strptime(stamp, '%Y%m%d-%H%M%S'), text)
    os.rename(path, os.path.join(LOGS, new + '.bin'))
    folder = os.path.join(LOGS, name)
    if os.path.isdir(folder):
        os.rename(folder, os.path.join(LOGS, new))
    if os.path.isfile(settings_path(name)):
        os.rename(settings_path(name), settings_path(new))
    return new


def busy(name, what):
    if LIVE.running() and LIVE.file == name + '.bin':
        raise RuntimeError(f'cannot {what} {name}: it is being received from the PS5, stop the capture first')
    st = larp_status()
    if st['running'] and st['capturing'] == name:
        raise RuntimeError(f'cannot {what} {name}: larp is capturing it, stop the larp capture first')
    if SEGMENT.get('source') == name + '.bin':
        raise RuntimeError(f'cannot {what} {name}: it is the source of the larp capture in progress')
    path = os.path.join(LOGS, name + '.bin')
    if is_larp(name) and not st['running'] and time.time() - os.path.getmtime(path) < 5:
        raise RuntimeError(f'cannot {what} {name}: an older larp build is writing it, quit the game first')


def migrate_names():
    """Old names (padcap-<time>, larpcap-<time>) to <time>-ps5cap / <time>-larpcap, with the
    names given in labels.json if any. Files in use stay as they are."""
    if not os.path.isdir(LOGS):
        return
    old = {}
    lp = os.path.join(LOGS, 'labels.json')
    try:
        old = json.load(open(lp, encoding='utf-8'))
    except (OSError, ValueError):
        pass
    left = {}
    for n in sorted(os.listdir(LOGS)):
        m = re.match(r'^(padcap|larpcap)-(\d{8}-\d{6})b?\.bin$', n)
        if not m:
            continue
        name = n[:-4]
        kind = 'ps5cap' if m.group(1) == 'padcap' else 'larpcap'
        new = capture_name(kind, datetime.datetime.strptime(m.group(2), '%Y%m%d-%H%M%S'), old.get(name, ''))
        try:
            os.rename(os.path.join(LOGS, n), os.path.join(LOGS, new + '.bin'))
        except OSError:
            if name in old:
                left[name] = old[name]
            continue
        if os.path.isdir(os.path.join(LOGS, name)):
            os.rename(os.path.join(LOGS, name), os.path.join(LOGS, new))
        print(f'renamed {name} -> {new}')
    if old and not left:
        os.remove(lp)


def delete_capture(name):
    """Deletes a capture (.bin and its decoded folder), unless it is still being written."""
    path = os.path.join(LOGS, name + '.bin')
    if not os.path.isfile(path):
        raise RuntimeError(f'{name} not found')
    busy(name, 'delete')
    os.remove(path)
    folder = os.path.join(LOGS, name)
    if os.path.isdir(folder):
        shutil.rmtree(folder)
    if os.path.isfile(settings_path(name)):
        os.remove(settings_path(name))
    return f'deleted {name}'


LARP_CTL = os.path.join(LOGS, 'larpcap.ctl')
LARP_STATE = os.path.join(LOGS, 'larpcap.state')


def larp_status():
    """larp's answer in larpcap.state: '<seq> <unix seconds> idle|capturing <name>|error <text>',
    rewritten every second while larp runs with LARP_PADCAP=1."""
    st = {'running': False, 'seq': 0, 'state': 'not running', 'capturing': None}
    try:
        seq, when, state = open(LARP_STATE, encoding='utf-8').read().strip().split(' ', 2)
        st['seq'] = int(seq)
        st['running'] = abs(time.time() - int(when)) < 4
    except (OSError, ValueError):
        return st
    if st['running']:
        st['state'] = state
        if state.startswith('capturing '):
            st['capturing'] = state.split(' ', 1)[1]
    return st


def larp_command(cmd, want):
    """Writes the next command to larpcap.ctl and waits until larp answers it."""
    seq = larp_status()['seq']
    try:
        seq = max(seq, int(open(LARP_CTL, encoding='utf-8').read().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    seq += 1
    tmp = LARP_CTL + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(f'{seq} {cmd}\n')
    os.replace(tmp, LARP_CTL)
    deadline = time.time() + 4
    while time.time() < deadline:
        st = larp_status()
        if st['seq'] >= seq:
            if st['state'].startswith('error'):
                raise RuntimeError('larp: ' + st['state'])
            if want(st):
                return st
        time.sleep(0.1)
    raise RuntimeError(f'larp did not answer "{cmd}" (is larp running with LARP_PADCAP=1?)')


def ensure_follow():
    if not (FOLLOW['thread'] and FOLLOW['thread'].is_alive()):
        FOLLOW['stop'] = threading.Event()
        FOLLOW['thread'] = threading.Thread(target=follow_larp, args=(LIVE, FOLLOW['stop']), daemon=True)
        FOLLOW['thread'].start()


def larp_start(label=''):
    st = larp_status()
    if st['running']:
        if st['capturing']:
            raise RuntimeError(f'larp is already capturing {st["capturing"]}')
        name = capture_name('larpcap', text=label)
        larp_command('start ' + name, lambda s: s['capturing'] == name)
        ensure_follow()
        return f'larp capture started: {name}'
    return larp_start_segment(label)


def larp_stop():
    st = larp_status()
    if st['running'] and not SEGMENT:
        if not st['capturing']:
            raise RuntimeError('larp is not capturing')
        name = st['capturing']
        larp_command('stop', lambda s: not s['capturing'])
        size = os.path.getsize(os.path.join(LOGS, name + '.bin'))
        return name, f'larp capture saved: {name} ({size // 1024} KB)'
    return larp_stop_segment()


def larp_start_segment(label=''):
    """Older larp builds (one file per run): cut what it writes between Start and Stop."""
    name = larp_running_file()
    if not name:
        raise RuntimeError('larp is not running with the capture armed: start it with LARP_PADCAP=1')
    path = os.path.join(LOGS, name)
    if time.time() - os.path.getmtime(path) > 5:
        raise RuntimeError(f'{name} is not growing: is larp (LARP_PADCAP=1) running?')
    pos, last_pc = scan_records(path)
    SEGMENT.clear()
    SEGMENT.update(source=name, start=pos, pc=last_pc, when=datetime.datetime.now(), label=label)
    return f'larp capture started (from {name}, offset {pos})'


def larp_stop_segment():
    if not SEGMENT:
        raise RuntimeError('larp is not capturing (is larp running with LARP_PADCAP=1?)')
    src = os.path.join(LOGS, SEGMENT['source'])
    end, _ = scan_records(src, SEGMENT['start'])
    name = capture_name('larpcap', SEGMENT['when'], SEGMENT.get('label', ''))
    out = os.path.join(LOGS, name + '.bin')
    with open(src, 'rb') as f, open(out, 'wb') as o:
        o.write(f.read(32))
        if SEGMENT['pc']:
            o.write(SEGMENT['pc'])
        f.seek(SEGMENT['start'])
        o.write(f.read(end - SEGMENT['start']))
    seconds = (datetime.datetime.now() - SEGMENT['when']).total_seconds()
    SEGMENT.clear()
    return name, f'larp capture saved: {name} ({seconds:.1f} s, {(end - 0) and os.path.getsize(out) // 1024} KB)'


LIVE = Live()
LIVE.follow_file = None
FOLLOW = {'thread': None, 'stop': None}


def send_payload(host):
    data = open(ELF, 'rb').read()
    with socket.create_connection((host, 9021), timeout=5) as s:
        s.sendall(data)
    return f'sent padcap.elf ({len(data)} bytes) to {host}:9021'


def stop_capture(host):
    with socket.create_connection((host, 9111), timeout=5):
        pass
    return f'stop sent to {host}:9111 (padcap restores the game and ends the capture)'


# ---------------------------------------------------------------- capture settings
# Each capture can have <name>.settings.json beside its .bin: what the capture was made
# with, for anyone comparing it later (analysis/effect_report.py copies it into its report).
# larp's part is read from the header of its play.log ($PADCAP_LARP_LOG, else play.log in
# the captures folder's parent or the captures folder), with paths replaced by <path>.
SETTINGS_DEFAULTS = os.path.join(LOGS, 'settings-defaults.json')
FIELDS = {
    'PS5': ['console_firmware', 'game_version', 'controller', 'controller_firmware', 'vibration_intensity',
            'trigger_effect_intensity', 'notes'],
    'larp': ['controller', 'controller_firmware', 'connection', 'notes'],
}
PATH_RE = re.compile(r'(?:[A-Za-z]:[\\/]|\\\\)[^\s"\',;=]*(?:[ ][^\s"\',;=:]+)*')


def settings_path(name):
    return os.path.join(LOGS, name + '.settings.json')


def larp_log():
    for p in (os.environ.get('PADCAP_LARP_LOG'), os.path.join(os.path.dirname(LOGS), 'play.log'),
              os.path.join(LOGS, 'play.log')):
        if p and os.path.isfile(p):
            return p
    return None


REDACT = ('LARP_OWNED',)
STAMP_RE = re.compile(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z')


def larp_header(name=None):
    """larp's commit, build, launch and settings lines from the top of play.log, paths redacted.
    With a capture name: only if the capture was made during that run of larp."""
    p = larp_log()
    if not p:
        return None
    modified = datetime.datetime.fromtimestamp(os.path.getmtime(p)).astimezone()
    out = {'log_modified': modified.isoformat(timespec='seconds'), 'lines': []}
    started = None
    with open(p, encoding='utf-8', errors='replace') as f:
        for i, line in enumerate(f):
            m = STAMP_RE.search(line[:60])
            if m:
                started = datetime.datetime.fromisoformat(m.group(1)).replace(tzinfo=datetime.timezone.utc)
                break
            if i > 60:
                break
            key = line[:15].strip()
            if key in ('larp', 'build', 'launch', 'settings'):
                text = PATH_RE.sub('<path>', line.rstrip())
                for k in REDACT:
                    text = re.sub(k + r'=\S+', k + '=<set>', text)
                out['lines'].append(text)
                if key == 'larp':
                    m = re.search(r'commit ([0-9a-f]{7,40})', line)
                    if m:
                        out['commit'] = m.group(1)
                for m in re.finditer(r'(LARP_[A-Z0-9_]+)=(\S+)', text):
                    out.setdefault('env', {})[m.group(1)] = m.group(2)
    if started:
        out['run_started'] = started.astimezone().isoformat(timespec='seconds')
    if name:
        when = datetime.datetime.strptime(stamp_of(name), '%Y%m%d-%H%M%S').astimezone()
        slack = datetime.timedelta(seconds=5)
        if not started or not started - slack <= when <= modified + slack:
            return {'note': 'play.log is from another run of larp than this capture: fill the fields by hand'}
    return out


def load_settings(name):
    """The saved settings, else the remembered defaults for this source with larp's header."""
    src = 'larp' if is_larp(name) else 'PS5'
    try:
        saved = json.load(open(settings_path(name), encoding='utf-8'))
        return {'saved': True, 'fields': FIELDS[src], 'settings': saved}
    except (OSError, ValueError):
        pass
    try:
        defaults = json.load(open(SETTINGS_DEFAULTS, encoding='utf-8')).get(src, {})
    except (OSError, ValueError):
        defaults = {}
    st = {'source': src, 'capture': name, **{k: defaults.get(k, '') for k in FIELDS[src] if k != 'notes'}}
    if src == 'larp':
        st['larp'] = larp_header(name)
    return {'saved': False, 'fields': FIELDS[src], 'settings': st}


def save_settings(name, values):
    src = 'larp' if is_larp(name) else 'PS5'
    cur = load_settings(name)['settings']
    for k in FIELDS[src]:
        if k in values:
            cur[k] = str(values[k])[:500]
    cur['source'], cur['capture'] = src, name
    cur['saved_at'] = datetime.datetime.now().isoformat(timespec='seconds')
    with open(settings_path(name), 'w', encoding='utf-8') as f:
        json.dump(cur, f, indent=1)
    try:
        defaults = json.load(open(SETTINGS_DEFAULTS, encoding='utf-8'))
    except (OSError, ValueError):
        defaults = {}
    defaults[src] = {k: cur.get(k, '') for k in FIELDS[src] if k != 'notes'}
    with open(SETTINGS_DEFAULTS, 'w', encoding='utf-8') as f:
        json.dump(defaults, f, indent=1)
    return f'settings saved for {name}'


# ---------------------------------------------------------------- captures
def captures():
    out = []
    larp_now = larp_status()['capturing']
    if os.path.isdir(LOGS):
        for n in sorted(os.listdir(LOGS), key=lambda n: (stamp_of(n), n), reverse=True):
            if n.endswith('.bin') and NAME_RE.match(n[:-4]):
                p = os.path.join(LOGS, n)
                out.append({'name': n[:-4], 'source': 'larp' if is_larp(n) else 'PS5', 'bytes': os.path.getsize(p),
                            'decoded': os.path.isfile(os.path.join(LOGS, n[:-4], 'events.jsonl')),
                            'receiving': (LIVE.running() and LIVE.file == n) or larp_now == n[:-4]})
    return out


def decode(name):
    p = os.path.join(LOGS, name + '.bin')
    r = subprocess.run([sys.executable, '-I', DECODER, p], capture_output=True, text=True, timeout=600)
    return (r.stdout + r.stderr).strip()


def wav_peaks(path, channels):
    """Peak per 256-frame block, per channel."""
    if not os.path.isfile(path):
        return []
    raw = open(path, 'rb').read()
    x = array.array('f')
    x.frombytes(raw[raw.index(b'data') + 8:])
    step = 256 * channels
    out = []
    for i in range(0, len(x) - step + 1, step):
        blk = x[i:i + step]
        if channels == 2:
            l, r = blk[0::2], blk[1::2]
            out.append([round(max(max(l), -min(l)), 4), round(max(max(r), -min(r)), 4)])
        else:
            out.append(round(max(max(blk), -min(blk)), 4))
    return out


def capture_detail(name):
    d = os.path.join(LOGS, name)
    events, last_vib, msgs = [], None, []
    with open(os.path.join(d, 'events.jsonl')) as f:
        for line in f:
            e = json.loads(line)
            if e['type'] == 'vibration':
                key = (e['large'], e['small'])
                if key == last_vib:
                    continue
                last_vib = key
            if e['type'] == 'text':
                msgs.append(e['text'])
                continue
            if e['type'] == 'audio-attrs':
                continue
            events.append(e)
    return {'name': name, 'blockSeconds': 256 / 48000,
            'haptics': wav_peaks(os.path.join(d, 'haptics.wav'), 2),
            'speaker': wav_peaks(os.path.join(d, 'speaker.wav'), 1),
            'hapticsSent': wav_peaks(os.path.join(d, 'haptics-sent.wav'), 2),
            'source': 'larp' if is_larp(name) else 'PS5',
            'events': events, 'messages': msgs,
            'files': [n for n in ('haptics.wav', 'haptics-sent.wav', 'speaker.wav', 'speaker-sent.wav')
                      if os.path.isfile(os.path.join(d, n))]}


# ---------------------------------------------------------------- HTTP
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype='application/json'):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        parts = [urllib.parse.unquote(p) for p in u.path.split('/') if p]
        try:
            if not parts:
                return self.send(200, PAGE.encode(), 'text/html; charset=utf-8')
            if parts == ['api', 'state']:
                return self.send(200, {'receiving': LIVE.running(), 'file': LIVE.file, 'following': LIVE.follow_file,
                                       'messages': list(LIVE.messages), 'captures': captures(), 'larp': larp_status(),
                                       'replay': REPLAY.info()})
            if parts == ['api', 'replay']:
                return self.send(200, REPLAY.info())
            if parts == ['api', 'stream']:
                return self.stream()
            if len(parts) == 3 and parts[:2] == ['api', 'settings'] and NAME_RE.match(parts[2]):
                return self.send(200, load_settings(parts[2]))
            if len(parts) == 3 and parts[:2] == ['api', 'capture'] and NAME_RE.match(parts[2]):
                return self.send(200, capture_detail(parts[2]))
            if len(parts) == 3 and parts[0] == 'files' and NAME_RE.match(parts[1]) and FILE_RE.match(parts[2]):
                p = os.path.join(LOGS, parts[1], parts[2])
                if os.path.isfile(p):
                    return self.send(200, open(p, 'rb').read(), 'audio/wav')
            self.send(404, {'error': 'not found'})
        except Exception as e:  # report, don't kill the server
            self.send(500, {'error': str(e)})

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        try:
            req = json.loads(self.rfile.read(n) or b'{}')
            host = str(req.get('ps5', '')).strip()
            path = urllib.parse.urlparse(self.path).path
            if path == '/api/decode':
                name = str(req.get('name', ''))
                if not NAME_RE.match(name):
                    return self.send(400, {'error': 'bad name'})
                return self.send(200, {'result': decode(name)})
            if path == '/api/delete':
                name = str(req.get('name', ''))
                if not NAME_RE.match(name):
                    return self.send(400, {'error': 'bad name'})
                r = delete_capture(name)
                LIVE.msg(r)
                return self.send(200, {'result': r})
            if path == '/api/settings':
                name = str(req.get('name', ''))
                if not NAME_RE.match(name) or not os.path.isfile(os.path.join(LOGS, name + '.bin')):
                    return self.send(400, {'error': 'bad name'})
                r = save_settings(name, req.get('settings') or {})
                LIVE.msg(r)
                return self.send(200, {'result': r})
            if path == '/api/rename':
                name = str(req.get('name', ''))
                if not NAME_RE.match(name):
                    return self.send(400, {'error': 'bad name'})
                new = rename_capture(name, req.get('label', ''))
                LIVE.msg(f'renamed {name} -> {new}')
                return self.send(200, {'result': new})
            if path == '/api/larp/start':
                r = larp_start(str(req.get('label', '')))
                LIVE.msg(r)
                if SEGMENT and not (FOLLOW['thread'] and FOLLOW['thread'].is_alive()):
                    FOLLOW['stop'] = threading.Event()
                    FOLLOW['thread'] = threading.Thread(target=follow_larp, args=(LIVE, FOLLOW['stop'], True), daemon=True)
                    FOLLOW['thread'].start()
                LIVE.publish('captures', None)
                return self.send(200, {'result': r})
            if path == '/api/larp/stop':
                name, r = larp_stop()
                LIVE.msg(r)
                LIVE.msg(decode(name))
                if name and not os.path.isfile(settings_path(name)):
                    LIVE.msg(save_settings(name, {}))
                return self.send(200, {'result': r, 'name': name})
            if path == '/api/follow/start':
                if FOLLOW['thread'] and FOLLOW['thread'].is_alive():
                    return self.send(200, {'result': 'already following'})
                FOLLOW['stop'] = threading.Event()
                FOLLOW['thread'] = threading.Thread(target=follow_larp, args=(LIVE, FOLLOW['stop']), daemon=True)
                FOLLOW['thread'].start()
                return self.send(200, {'result': 'following'})
            if path == '/api/follow/stop':
                if FOLLOW['stop']:
                    FOLLOW['stop'].set()
                return self.send(200, {'result': 'stopping'})
            if path == '/api/replay/start':
                name = str(req.get('name', ''))
                if not NAME_RE.match(name) or not os.path.isdir(os.path.join(LOGS, name)):
                    return self.send(400, {'error': 'decode the capture first'})
                opts = {k: req.get(k) for k in ('from', 'to', 'haptics', 'triggers', 'motors', 'track', 'gainDb', 'forceL2', 'forceR2', 'triggerReduce')
                        if req.get(k) is not None}
                r = REPLAY.start(os.path.join(LOGS, name), opts)
                if larp_status()['running']:
                    r += ' (larp is running: it drives the pad too, quit the game for a clean replay)'
                LIVE.msg(r)
                return self.send(200, {'result': r})
            if path == '/api/tone/start':
                opts = {k: req.get(k) for k in ('program', 'levelDb', 'freq') if req.get(k) not in (None, '')}
                r = REPLAY.start_tone(opts)
                if larp_status()['running']:
                    r += ' (larp is running: it drives the pad too, quit the game first)'
                LIVE.msg(r)
                return self.send(200, {'result': r})
            if path == '/api/replay/pause':
                try:
                    return self.send(200, {'result': REPLAY.pause()})
                except RuntimeError as e:
                    return self.send(400, {'error': str(e)})
            if path == '/api/replay/stop':
                return self.send(200, {'result': REPLAY.stop()})
            if path == '/api/receive/stop':
                return self.send(200, {'result': LIVE.stop()})
            if not re.match(r'^[0-9A-Za-z.\-]+$', host):
                return self.send(400, {'error': 'give the PS5 address'})
            if path == '/api/send':
                r = send_payload(host)
            elif path == '/api/receive/start':
                r = LIVE.start(host, str(req.get('label', '')))
            elif path == '/api/stop':
                r = stop_capture(host)
            else:
                return self.send(404, {'error': 'not found'})
            LIVE.msg(r)
            self.send(200, {'result': r})
        except Exception as e:
            LIVE.msg(f'error: {e}')
            self.send(500, {'error': str(e)})

    def stream(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        q = queue.Queue(maxsize=2000)
        with LIVE.lock:
            LIVE.subs.append(q)
        try:
            while True:
                try:
                    kind, data = q.get(timeout=15)
                    self.wfile.write(f'event: {kind}\ndata: {json.dumps(data)}\n\n'.encode())
                except queue.Empty:
                    self.wfile.write(b': ping\n\n')
                self.wfile.flush()
        except OSError:
            pass
        finally:
            with LIVE.lock:
                LIVE.subs.remove(q)


PAGE = r'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>padcap</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
.viz-root{color-scheme:light;--surface-0:#f6f6f4;--surface-1:#fff;--border:#e2e2e0;--grid:#ececea;
 --text-primary:#191919;--text-secondary:#666;--series-1:#257de0;--series-2:#f47230;--series-3:#00b894;
 --accent:#257de0;--bad:#d03b3b}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;
 --surface-0:#111;--surface-1:#191919;--border:#2c2c2c;--grid:#262626;--text-primary:#efefef;
 --text-secondary:#9c9c9c;--series-1:#338ced;--series-2:#e76624;--series-3:#00a888;--accent:#338ced;--bad:#eb6263}}
*{box-sizing:border-box}
body{margin:0;font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
.viz-root{background:var(--surface-0);color:var(--text-primary);min-height:100vh;padding:20px 24px 40px}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:0 0 10px}
.sub{color:var(--text-secondary);margin:0 0 18px}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:16px;margin-bottom:16px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
input{font:inherit;padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--surface-1);color:var(--text-primary);width:150px}
button{font:inherit;padding:6px 12px;border:1px solid var(--border);border-radius:6px;background:var(--surface-1);color:var(--text-primary);cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button:disabled{opacity:.5;cursor:default}
.pill{font-size:12px;padding:2px 8px;border-radius:99px;border:1px solid var(--border);color:var(--text-secondary)}
.pill.on{color:var(--text-primary);border-color:var(--series-3)}
.grid2{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:16px}
@media (max-width:900px){.grid2{grid-template-columns:1fr}}
.log{font:12px/1.5 ui-monospace,Consolas,monospace;height:180px;overflow:auto;white-space:pre-wrap;color:var(--text-secondary)}
.stats{display:flex;gap:18px;flex-wrap:wrap;margin:8px 0 0}
.stat b{display:block;font-size:18px;font-variant-numeric:tabular-nums}.stat span{font-size:12px;color:var(--text-secondary)}
.legend{display:flex;gap:14px;font-size:12px;color:var(--text-secondary);margin:6px 0}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.chart{position:relative}
canvas{display:block;width:100%;height:200px;border-radius:6px}
.tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--border);border-radius:6px;padding:6px 8px;font-size:12px;white-space:nowrap;box-shadow:0 2px 8px rgba(0,0,0,.12);display:none;z-index:2}
table{border-collapse:collapse;width:100%;font-size:12px}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--grid);font-variant-numeric:tabular-nums}
th{color:var(--text-secondary);font-weight:500}
tr.cap{cursor:pointer}tr.cap:hover,tr.cap.sel{background:var(--grid)}
.tablewrap{max-height:260px;overflow:auto}
.muted{color:var(--text-secondary)}
audio{width:100%;margin-top:8px}
</style></head>
<body><div class="viz-root">
<h1>padcap</h1>
<p class="sub">Captures what GTA VI sends to the DualSense on the PS5: haptics, speaker, rumble, adaptive triggers, light bar. Play offline: padcap writes into the game.</p>

<div class="card">
 <h2>Capture</h2>
 <div class="row" style="margin-bottom:10px">
  <label>Name for the next capture <input id="capName" style="width:340px" placeholder="e.g. menu-start-updown-select"></label>
  <span class="muted" style="font-size:12px">used by both Start buttons: files are named &lt;time&gt;-ps5cap-&lt;name&gt; / &lt;time&gt;-larpcap-&lt;name&gt;</span>
 </div>
 <div class="row">
  <span style="min-width:70px">PS5</span>
  <label>Address <input id="ps5" value="" placeholder="PS5 IP"></label>
  <button class="primary" id="bStart">Start capture</button>
  <button id="bStop">Stop capture</button>
  <span id="recv" class="pill">not receiving</span>
 </div>
 <div class="row" style="margin-top:10px">
  <span style="min-width:70px">larp (PC)</span>
  <button class="primary" id="bLarpStart">Start larp capture</button>
  <button id="bLarpStop">Stop larp capture</button>
  <span id="larpState" class="pill">idle</span>
  <button id="bFollow">Follow live</button><button id="bUnfollow">Stop following</button>
 </div>
 <p class="muted" style="margin:8px 0 0;font-size:12px">Start capture = start receiving, then send padcap.elf to the ELF loader (9021). Stop capture = padcap restores the game's functions and closes the capture. larp: start larp with LARP_PADCAP=1 and LARP_PADCAP_DIR = this captures folder; the capture waits, idle; Start larp capture opens a new capture file in larp, Stop larp capture closes it, decodes it and opens it under the PS5 one for comparison.
 <a href="#" id="advToggle">More</a></p>
 <div class="row" id="adv" style="display:none;margin-top:8px">
  <button id="bRecv">Receive only</button><button id="bSend">Send payload only</button><button id="bRecvStop">Stop receiving</button>
 </div>
</div>

<div class="card">
 <h2>Haptics tone test</h2>
 <div class="row">
  <label>Test <select id="toneProg"><option value="alias">aliasing pairs (500/2500, 1000/2000, 250/2750 Hz)</option><option value="sweep">sweep 100 Hz to 3 kHz (20 s)</option><option value="single">one tone</option></select></label>
  <label>frequency <input id="toneFreq" value="2500" style="width:70px"> Hz</label>
  <label>level <input id="toneLevel" value="-12" style="width:50px"> dBFS</label>
  <button class="primary" id="bTone">Play on the DualSense</button><button id="bToneStop">Stop</button>
  <span id="toneState" class="pill">idle</span>
 </div>
 <p class="muted" style="margin:8px 0 0;font-size:12px">Plays pure tones on the pad's haptic channels (3/4), wired USB, game closed. It checks the claim that the DualSense keeps only 3 kHz of the 48 kHz it gets, unfiltered: then a tone at f above 1.5 kHz comes out at 3000 − f. In the pairs, if the second tone feels and sounds like the reference before it (2500 Hz like 500 Hz), the pad aliases and a band limit is justified; if it is a faint high whine or nothing, it doesn't alias there. The sweep's pitch turns back down after 1.5 kHz if it aliases. Feel the grips and listen close to the pad.</p>
</div>

<div class="grid2">
 <div class="card">
  <h2>Live, last 10 s</h2>
  <div class="legend"><span><i style="background:var(--series-1)"></i>Haptics L</span><span><i style="background:var(--series-2)"></i>Haptics R</span><span><i style="background:var(--series-3)"></i>Speaker</span><span>▲ rumble · ◆ trigger effect</span></div>
  <div class="chart" id="liveWrap"><canvas id="live" height="200"></canvas><div class="tip" id="liveTip"></div></div>
  <div class="stats" id="stats"></div>
 </div>
 <div class="card"><h2>Messages</h2><div class="log" id="log"></div></div>
</div>

<div class="card">
 <h2>Captures</h2>
 <div class="tablewrap"><table><thead><tr><th>Capture</th><th>Size</th><th>State</th><th>Click a row or Open: top capture · Compare: drawn over it, in orange</th></tr></thead><tbody id="caps"></tbody></table></div>
</div>

<div class="card" id="cmpCard" style="display:none">
 <div class="row" style="justify-content:space-between">
  <div class="legend"><span><i style="background:var(--series-1)"></i><span id="legTop">–</span></span><span id="legCmpWrap" style="display:none"><i style="background:var(--series-2)"></i><span id="legCmp">–</span></span><span>dashed: speaker · ◆ trigger effect · ▲ rumble</span></div>
  <div class="row" style="font-size:12px">
   <label class="muted">haptics <select id="chSel"><option value="max">L/R max</option><option value="hl">left</option><option value="hr">right</option></select></label>
   <span id="shiftBox" style="display:none"><label class="muted" title="The compare capture is drawn this many seconds later (negative: earlier)">compare shift <input id="shift" style="width:70px" value="0"> s</label> <button id="bAlign">Align</button> <button id="bCloseCmp">Close compare</button></span>
  </div>
 </div>
 <div class="chart"><canvas id="cmp" height="300" style="cursor:text;height:300px"></canvas><div class="tip" id="cmpTip"></div></div>
 <div class="row" style="margin-top:6px;font-size:12px">
  <span class="muted" id="selInfo">No selection: Replay plays the whole capture.</span>
  <button id="bZoomSel">Zoom to selection</button><button id="bZoomOut">Zoom out</button><button id="bSelClear">Clear selection</button>
  <label class="muted">click plays <select id="clickPlays"><option value="0">top capture</option><option value="1">compare</option></select></label>
 </div>
 <div class="muted" style="font-size:12px;margin-top:4px">Peak level per 5.3 ms block. Drag to select the part to replay (shift+click extends it); click to play from there; mouse wheel zooms around the pointer, shift+wheel pans, double-click shows everything. Playhead: coloured = audio player, white "pad" = replay on the DualSense.</div>
 <div id="views"></div>
</div>
</div>
<script>
const $=id=>document.getElementById(id);
const css=n=>getComputedStyle(document.querySelector('.viz-root')).getPropertyValue(n).trim();
const ps5=()=>$('ps5').value.trim();
$('ps5').value=localStorage.getItem('ps5')||$('ps5').value;
$('ps5').onchange=()=>localStorage.setItem('ps5',ps5());
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
function log(line){const l=$('log');l.textContent+=line+'\n';l.scrollTop=l.scrollHeight}
async function act(fn){try{await fn()}catch(e){log('error: '+e.message)}}
const capName=()=>$('capName').value.trim();
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
$('bStart').onclick=()=>act(async()=>{await post('/api/receive/start',{ps5:ps5(),label:capName()});await new Promise(r=>setTimeout(r,500));await post('/api/send',{ps5:ps5()})});
$('bStop').onclick=()=>act(()=>post('/api/stop',{ps5:ps5()}));
$('bFollow').onclick=()=>act(()=>post('/api/follow/start'));
function larpPill(l){if(!l)return;const p=$('larpState');p.textContent=!l.running?'larp not running (LARP_PADCAP=1)':l.capturing?'capturing '+l.capturing:l.state.startsWith('error')?l.state:'larp ready';p.classList.toggle('on',!!l.capturing)}
$('bLarpStart').onclick=()=>act(async()=>{await post('/api/larp/start',{label:capName()});await refresh()});
$('bLarpStop').onclick=()=>act(async()=>{$('larpState').textContent='saving…';try{const r=await post('/api/larp/stop');await refresh();
 if(!views[0]||!views[0].data){const ps=(await (await fetch('/api/state')).json()).captures.find(c=>c.source=='PS5'&&c.decoded);if(ps)await openCapture(ps.name,0)}
 await openCapture(r.name,1)}finally{await refresh()}});
$('bUnfollow').onclick=()=>act(()=>post('/api/follow/stop'));
$('bRecv').onclick=()=>act(()=>post('/api/receive/start',{ps5:ps5(),label:capName()}));
$('bSend').onclick=()=>act(()=>post('/api/send',{ps5:ps5()}));
$('bRecvStop').onclick=()=>act(()=>post('/api/receive/stop'));
$('advToggle').onclick=e=>{e.preventDefault();const a=$('adv');a.style.display=a.style.display=='none'?'flex':'none'};

// ---- chart drawing (shared): blocks = [{t, hl, hr, sp}], events=[{t,type}]
function setupCanvas(c){const dpr=devicePixelRatio||1;const w=c.clientWidth,h=c.clientHeight||+c.getAttribute('height');
 if(c.width!=w*dpr||c.height!=h*dpr){c.width=w*dpr;c.height=h*dpr}const g=c.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);return [g,w,h]}
const PAD={l:44,r:8,t:8,b:22};
function drawChart(c,blocks,events,t0,t1,cursor){
 const [g,w,h]=setupCanvas(c);g.clearRect(0,0,w,h);
 const pw=w-PAD.l-PAD.r,ph=h-PAD.t-PAD.b,X=t=>PAD.l+(t-t0)/(t1-t0)*pw,Y=v=>PAD.t+ph-Math.min(v,1)*ph;
 g.font='11px system-ui,sans-serif';g.fillStyle=css('--text-secondary');g.strokeStyle=css('--grid');g.lineWidth=1;
 for(const v of [0,.25,.5,.75,1]){const y=Math.round(Y(v))+.5;g.beginPath();g.moveTo(PAD.l,y);g.lineTo(w-PAD.r,y);g.stroke();g.textAlign='right';g.fillText(v.toFixed(2),PAD.l-6,y+4)}
 const span=t1-t0,stepCands=[.01,.02,.05,.1,.2,.5,1,2,5,10,20,30,60,120,300];const step=stepCands.find(s=>span/s<=8)||600;
 g.textAlign='center';for(let t=Math.ceil(t0/step)*step;t<=t1;t+=step){g.fillText((span<2?t.toFixed(2):t<100?t.toFixed(step<1?1:0):t.toFixed(0))+'s',X(t),h-6)}
 // series: per-pixel max, as thin bars
 const series=[['hl','--series-1',0],['hr','--series-2',0],['sp','--series-3',0]];
 const lo=bsearch(blocks,t0),hi=bsearch(blocks,t1)+1;
 for(const [k,col] of series){g.strokeStyle=css(col);g.lineWidth=1.5;g.beginPath();let px=-1,mx=0,started=false;
  for(let i=lo;i<Math.min(hi,blocks.length);i++){const b=blocks[i];if(b[k]==null)continue;const x=Math.round(X(b.t));
   if(x!=px){if(px>=0){started?g.lineTo(px,Y(mx)):g.moveTo(px,Y(mx));started=true}px=x;mx=b[k]}else mx=Math.max(mx,b[k])}
  if(px>=0)started?g.lineTo(px,Y(mx)):g.moveTo(px,Y(mx));g.stroke()}
 // events
 g.fillStyle=css('--text-primary');
 for(const e of events){if(e.t<t0||e.t>t1)continue;const x=X(e.t);g.beginPath();
  if(e.type=='trigger'){g.moveTo(x,PAD.t);g.lineTo(x+4,PAD.t+4);g.lineTo(x,PAD.t+8);g.lineTo(x-4,PAD.t+4)}else{g.moveTo(x,PAD.t+ph-8);g.lineTo(x+4,PAD.t+ph);g.lineTo(x-4,PAD.t+ph)}g.fill()}
 if(cursor!=null&&cursor>=t0&&cursor<=t1){g.strokeStyle=css('--text-primary');g.lineWidth=1;g.beginPath();g.moveTo(X(cursor)+.5,PAD.t);g.lineTo(X(cursor)+.5,PAD.t+ph);g.stroke()}
 return {X,inv:x=>t0+(x-PAD.l)/pw*(t1-t0),pw};
}
function bsearch(a,t){let lo=0,hi=a.length;while(lo<hi){const m=(lo+hi)>>1;if(a[m].t<t)lo=m+1;else hi=m}return Math.max(0,lo-1)}
function hoverTip(wrap,tip,canvas,getState){
 canvas.addEventListener('mousemove',ev=>{const st=getState();if(!st||!st.map)return;const r=canvas.getBoundingClientRect();const x=ev.clientX-r.left;
  if(x<PAD.l){tip.style.display='none';return}const t=st.map.inv(x);const b=st.blocks[bsearch(st.blocks,t)];if(!b){tip.style.display='none';return}
  const f=v=>v==null?'–':v.toFixed(3);
  tip.innerHTML=`<b>${t.toFixed(3)} s</b>${st.pc?` · ${st.pc(t)}`:''}<br>Haptics L ${f(b.hl)} · R ${f(b.hr)}<br>Speaker ${f(b.sp)}`;
  tip.style.display='block';const tw=tip.offsetWidth;tip.style.left=Math.min(x+12,r.width-tw-4)+'px';tip.style.top='8px';st.hover=t;st.redraw&&st.redraw()});
 canvas.addEventListener('mouseleave',()=>{tip.style.display='none';const st=getState();if(st){st.hover=null;st.redraw&&st.redraw()}});
}

// ---- live
const live={blocks:[],events:[],tNow:0,map:null,base:0};const cnt={2:0,1:0};const BS=256/48000;
function blockAt(i){ // absolute block index -> block object (created in order)
 while(live.base+live.blocks.length<=i)live.blocks.push({t:(live.base+live.blocks.length)*BS,hl:null,hr:null,sp:null});
 return i>=live.base?live.blocks[i-live.base]:null}
function pushPeaks(arr){ // [kind,l,r]: kind 2 haptics, 1 speaker; each port counts its own blocks
 for(const [k,l,r] of arr){const b=blockAt(cnt[k]);cnt[k]++;if(!b)continue;if(k==2){b.hl=l;b.hr=r}else b.sp=l}
 live.tNow=Math.max(cnt[1],cnt[2])*BS;const cut=live.tNow-10;
 while(live.blocks.length&&live.blocks[0].t<cut){live.blocks.shift();live.base++}
 while(live.events.length&&live.events[0].t<cut)live.events.shift();}
function drawLive(){const t1=Math.max(10,live.tNow);live.map=drawChart($('live'),live.blocks,live.events,t1-10,t1,live.hover);}
live.redraw=drawLive;hoverTip($('liveWrap'),$('liveTip'),$('live'),()=>live);
setInterval(drawLive,100);
const es=new EventSource('/api/stream');
es.addEventListener('msg',e=>log(JSON.parse(e.data)));
es.addEventListener('peaks',e=>pushPeaks(JSON.parse(e.data)));
es.addEventListener('event',e=>{const d=JSON.parse(e.data);live.events.push({t:live.tNow,type:d.type})});
es.addEventListener('stats',e=>{const d=JSON.parse(e.data);const keys=['haptics','speaker','vibration','trigger','lightbar'];
 $('stats').innerHTML=keys.map(k=>`<div class="stat"><b>${d[k]||0}</b><span>${k=='haptics'||k=='speaker'?k+' blocks/s':k+' calls/s'}</span></div>`).join('')+
 `<div class="stat"><b>${(d.bytes/1048576).toFixed(1)} MB</b><span>${d.file}</span></div>`});
es.addEventListener('captures',()=>refresh());

// ---- captures
async function refresh(){const s=await (await fetch('/api/state')).json();larpPill(s.larp);
 $('recv').textContent=s.receiving?'receiving '+s.file:'not receiving';$('recv').classList.toggle('on',s.receiving);
 if(!$('log').textContent)s.messages.forEach(log);
 $('caps').innerHTML=s.captures.map(c=>`<tr class="cap" data-n="${c.name}"><td>${c.name}</td><td>${(c.bytes/1048576).toFixed(1)} MB</td><td>${c.receiving?'receiving':c.decoded?'decoded':'raw'}</td><td><button data-d="${c.name}" ${c.receiving?'disabled':''}>${c.decoded?'Re-decode':'Decode'}</button> <button data-o="0" data-n="${c.name}" ${c.decoded?'':'disabled'}>Open</button> <button data-o="1" data-n="${c.name}" ${c.decoded?'':'disabled'}>Compare</button> <button data-r="${c.name}">Rename</button> <button data-x="${c.name}" ${c.receiving?'disabled':''}>Delete</button></td></tr>`).join('');
 document.querySelectorAll('button[data-r]').forEach(b=>b.onclick=()=>act(async()=>{const n=b.dataset.r,c=s.captures.find(c=>c.name==n);
  const cur=(n.match(/^[0-9]{8}-[0-9]{6}-(?:ps5cap|larpcap)-(.*)$/)||[])[1]||'';
  const label=prompt('Name for '+n+' (empty: no name; the time stays at the start)',cur);if(label===null)return;
  const r=await post('/api/rename',{name:n,label});await refresh();
  for(const [i,v] of views.entries())if(v.data&&v.data.name==n)await openCapture(r.result,i)}));
 document.querySelectorAll('button[data-x]').forEach(b=>b.onclick=()=>act(async()=>{const n=b.dataset.x;if(!confirm('Delete '+n+' and its decoded files?'))return;
  await post('/api/delete',{name:n});views.forEach(v=>{if(v.data&&v.data.name==n){v.data=null;v.player.removeAttribute('src');v.el.style.display='none'}});drawCmp();await refresh()}));
 document.querySelectorAll('button[data-o]').forEach(b=>b.onclick=()=>openCapture(b.dataset.n,+b.dataset.o));
 document.querySelectorAll('tr.cap').forEach(tr=>tr.onclick=e=>{if(e.target.tagName=='BUTTON')return;const c=s.captures.find(c=>c.name==tr.dataset.n);if(c.decoded)openCapture(c.name,0);else log('decode '+c.name+' first')});
 document.querySelectorAll('button[data-d]').forEach(b=>b.onclick=()=>act(async()=>{b.disabled=true;b.textContent='Decoding…';const r=await post('/api/decode',{name:b.dataset.d});log(r.result);await refresh();openCapture(b.dataset.d,0)}));}
setInterval(()=>{if($('recv').classList.contains('on'))refresh()},3000);
refresh().then(()=>{const q=new URLSearchParams(location.search);if(q.get('open'))openCapture(q.get('open'),0);if(q.get('compare'))openCapture(q.get('compare'),1)});setInterval(async()=>{const s=await (await fetch('/api/state')).json();$('recv').textContent=s.receiving?'receiving '+s.file:'not receiving';$('recv').classList.toggle('on',s.receiving);larpPill(s.larp);replayPill(s.replay)},2000);
setInterval(async()=>{if(!views.some(v=>v.data&&v.q('.rstate').classList.contains('on')))return;const r=await (await fetch('/api/replay')).json();replayPill(r);if(r.state=='error')log('replay error: '+r.error)},250);

const views=[];const COLORS=['--series-1','--series-2'];
const zoom={t0:0,t1:1};let sel=null,cmpMap=null,cmpHover=null,selDrag=null;
// The pad replay's playhead: a local clock (base at 'at') nudged by each status, never moving back.
const rp={name:null,base:0,at:0,state:'idle',shown:-1};
const rpLive=()=>rp.state=='playing'||rp.state=='starting';
function rpTime(){if(rp.state!='playing')return rp.base;const t=Math.max(rp.shown,rp.base+(performance.now()-rp.at)/1000);rp.shown=t;return t}
function rpUpdate(r){if(!r)return;const same=rpLive()&&rp.name==r.name;
 if(!same||r.state!=rp.state){rp.name=r.name;rp.shown=-1;if(r.t!=null){rp.base=r.t;rp.at=performance.now()}}
 else if(r.state=='playing'&&r.t!=null){const now=performance.now(),err=r.t-(rp.base+(now-rp.at)/1000);
  if(Math.abs(err)>0.3){rp.base=r.t;rp.at=now;rp.shown=-1}else rp.base+=err*0.25}
 rp.state=r.state;drawCmp()}
const offsetOf=v=>v.slot==1?(+$('shift').value||0):0;
const shown=()=>views.filter(v=>v.data);
function fullSpan(){const ls=shown();return [Math.min(0,...ls.map(offsetOf)),Math.max(1,...ls.map(v=>v.full+offsetOf(v)))]}
function zoomFull(){[zoom.t0,zoom.t1]=fullSpan();drawCmp()}
// haptics value of a block as shown: channel choice, display gain, clamped to full scale
function valFn(v){const ch=$('chSel').value,gain=Math.pow(10,(+v.q('.dgain').value||0)/20);
 return b=>{if(b.hl==null&&b.hr==null)return null;const x=ch=='max'?Math.max(b.hl??0,b.hr??0):(b[ch]??0);return Math.min(1,x*gain)}}
function series(g,blocks,off,val,X,Y,t0,t1){let px=-1,mx=0,started=false;g.beginPath();
 for(let i=bsearch(blocks,t0-off);i<blocks.length;i++){const b=blocks[i];if(b.t+off>t1)break;const y=val(b);if(y==null)continue;const x=Math.round(X(b.t+off));
  if(x!=px){if(px>=0){started?g.lineTo(px,Y(mx)):g.moveTo(px,Y(mx));started=true}px=x;mx=y}else mx=Math.max(mx,y)}
 if(px>=0)started?g.lineTo(px,Y(mx)):g.moveTo(px,Y(mx));g.stroke()}
function drawCmp(){
 const card=$('cmpCard');if(!shown().length){card.style.display='none';return}card.style.display='block';
 const c=$('cmp'),[g,w,h]=setupCanvas(c);g.clearRect(0,0,w,h);const t0=zoom.t0,t1=zoom.t1;
 const pw=w-PAD.l-PAD.r,ph=h-PAD.t-PAD.b,X=t=>PAD.l+(t-t0)/(t1-t0)*pw,Y=v=>PAD.t+ph-Math.min(v,1)*ph;
 if(sel){const xa=Math.max(PAD.l,X(sel.a)),xb=Math.min(w-PAD.r,X(sel.b));if(xb>xa){g.fillStyle=css('--accent');g.globalAlpha=.16;g.fillRect(xa,PAD.t,xb-xa,ph);g.globalAlpha=.7;g.fillRect(xa,PAD.t,1,ph);g.fillRect(xb-1,PAD.t,1,ph);g.globalAlpha=1}}
 g.font='11px system-ui,sans-serif';g.fillStyle=css('--text-secondary');g.strokeStyle=css('--grid');g.lineWidth=1;
 for(const v of [0,.25,.5,.75,1]){const y=Math.round(Y(v))+.5;g.beginPath();g.moveTo(PAD.l,y);g.lineTo(w-PAD.r,y);g.stroke();g.textAlign='right';g.fillText(v.toFixed(2),PAD.l-6,y+4)}
 const span=t1-t0,step=[.01,.02,.05,.1,.2,.5,1,2,5,10,20,30,60,120,300].find(s=>span/s<=8)||600;
 g.textAlign='center';for(let t=Math.ceil(t0/step)*step;t<=t1;t+=step){g.fillText((span<2?t.toFixed(2):t<100?t.toFixed(step<1?1:0):t.toFixed(0))+'s',X(t),h-6)}
 for(const v of shown()){const off=offsetOf(v),col=css(COLORS[v.slot]);
  g.strokeStyle=col;g.lineWidth=1.5;g.globalAlpha=v.slot?.85:1;series(g,v.blocks,off,valFn(v),X,Y,t0,t1);
  if(v.hasSpeaker){g.setLineDash([4,3]);g.lineWidth=1;series(g,v.blocks,off,b=>b.sp,X,Y,t0,t1);g.setLineDash([])}
  g.globalAlpha=1;g.fillStyle=col;
  for(const e of v.events){const t=e.t+off;if(t<t0||t>t1)continue;const x=X(t),yt=PAD.t+v.slot*10;g.beginPath();
   if(e.type=='trigger'){g.moveTo(x,yt);g.lineTo(x+4,yt+4);g.lineTo(x,yt+8);g.lineTo(x-4,yt+4)}else{const yb=PAD.t+ph-v.slot*10;g.moveTo(x,yb-8);g.lineTo(x+4,yb);g.lineTo(x-4,yb)}g.fill()}
  if(v.player.src&&(!v.player.paused||v.player.currentTime>0))playhead(g,X,PAD.t,ph,v.player.currentTime+off,t0,t1,col,'');
  if(rpLive()&&rp.name==v.data.name)playhead(g,X,PAD.t,ph,rpTime()+off,t0,t1,css('--text-primary'),'pad')}
 if(cmpHover!=null&&cmpHover>=t0&&cmpHover<=t1){g.strokeStyle=css('--text-secondary');g.lineWidth=1;g.setLineDash([2,3]);g.beginPath();g.moveTo(X(cmpHover)+.5,PAD.t);g.lineTo(X(cmpHover)+.5,PAD.t+ph);g.stroke();g.setLineDash([])}
 cmpMap={X,inv:x=>t0+(x-PAD.l)/pw*(t1-t0),pw};
}
function playhead(g,X,top,ph,t,t0,t1,col,label){if(t<t0||t>t1)return;const x=Math.round(X(t))+.5;g.strokeStyle=col;g.fillStyle=col;g.lineWidth=2;
 g.beginPath();g.moveTo(x,top);g.lineTo(x,top+ph);g.stroke();g.beginPath();g.moveTo(x-6,top-1);g.lineTo(x+6,top-1);g.lineTo(x,top+7);g.fill();
 if(label){g.font='bold 11px system-ui,sans-serif';g.textAlign='left';g.fillText(label,x+8,top+10)}}
function drawAll(){drawCmp()}
// selection -> each capture's replay range (in its own time)
function syncRange(){const info=$('selInfo');
 if(!sel)info.textContent='No selection: Replay plays the whole capture.';else info.textContent=`Selection ${sel.a.toFixed(3)} – ${sel.b.toFixed(3)} s (${(sel.b-sel.a).toFixed(3)} s)`;
 for(const v of shown()){const off=offsetOf(v);if(!sel){v.q('.rfrom').value='';v.q('.rto').value='';continue}
  v.q('.rfrom').value=Math.max(0,sel.a-off).toFixed(3);v.q('.rto').value=Math.min(v.full,Math.max(0,sel.b-off)).toFixed(3)}}
function setSel(a,b){sel=b-a>0.002?{a:Math.min(a,b),b:Math.max(a,b)}:null;syncRange();drawCmp()}
// best shift of the compare capture onto the top one: cross-correlation of the shown haptics, block by block, within ±10 s
function align(){const A=views[0],B=views[1];if(!A||!A.data||!B||!B.data)return;
 const env=v=>{const f=valFn(v),a=v.blocks.map(b=>Math.sqrt(f(b)??0)),m=a.reduce((s,x)=>s+x,0)/(a.length||1);return a.map(x=>x-m)};
 const a=env(A),b=env(B),bs=A.data.blockSeconds,maxLag=Math.min(Math.round(10/bs),a.length+b.length);let best=-Infinity,lag=0;
 for(let L=-maxLag;L<=maxLag;L++){let s=0;const i0=Math.max(0,L),i1=Math.min(a.length,b.length+L);for(let i=i0;i<i1;i++)s+=a[i]*b[i-L];if(s>best){best=s;lag=L}}
 $('shift').value=(lag*bs).toFixed(3);log(`compare shifted by ${(lag*bs).toFixed(3)} s (best match of the haptics)`);syncRange();drawCmp()}
(function wireCmp(){const c=$('cmp'),tip=$('cmpTip');const tAt=e=>cmpMap?cmpMap.inv(e.clientX-c.getBoundingClientRect().left):0;
 c.addEventListener('mousedown',e=>{if(!cmpMap||e.button!=0)return;const t=tAt(e);
  if(e.shiftKey&&sel){if(Math.abs(t-sel.a)<Math.abs(t-sel.b))setSel(t,sel.b);else setSel(sel.a,t);selDrag={anchor:Math.abs(t-sel.a)<Math.abs(t-sel.b)?sel.b:sel.a,x0:-1e9,moved:true};return}
  selDrag={anchor:t,x0:e.clientX,moved:false};e.preventDefault()});
 addEventListener('mousemove',e=>{if(!selDrag)return;if(!selDrag.moved&&Math.abs(e.clientX-selDrag.x0)<4)return;selDrag.moved=true;setSel(selDrag.anchor,tAt(e))});
 addEventListener('mouseup',e=>{if(!selDrag)return;const d=selDrag;selDrag=null;if(d.moved)return;
  // a click: drop the selection, play the chosen capture from there
  setSel(0,0);const v=views[+$('clickPlays').value];if(v&&v.data&&v.player.src){v.player.currentTime=Math.max(0,d.anchor-offsetOf(v));v.player.play()}});
 c.addEventListener('dblclick',()=>{zoomFull()});
 c.addEventListener('wheel',e=>{if(!cmpMap)return;e.preventDefault();const [f0,f1]=fullSpan(),span=zoom.t1-zoom.t0;
  if(e.shiftKey){const d=(e.deltaY||e.deltaX)*span*0.0015;zoom.t0+=d;zoom.t1+=d}
  else{const t=tAt(e),k=Math.exp(e.deltaY*0.0015),ns=Math.min(f1-f0,Math.max(0.005,span*k));zoom.t0=t-(t-zoom.t0)*ns/span;zoom.t1=zoom.t0+ns}
  if(zoom.t0<f0){zoom.t1+=f0-zoom.t0;zoom.t0=f0}if(zoom.t1>f1){zoom.t0-=zoom.t1-f1;zoom.t1=f1}zoom.t0=Math.max(f0,zoom.t0);drawCmp()},{passive:false});
 c.addEventListener('mousemove',e=>{if(!cmpMap)return;const r=c.getBoundingClientRect(),x=e.clientX-r.left;if(x<PAD.l){tip.style.display='none';return}
  const t=cmpMap.inv(x),f=v=>v==null?'–':v.toFixed(3);cmpHover=t;
  tip.innerHTML=`<b>${t.toFixed(3)} s</b>`+shown().map(v=>{const off=offsetOf(v),b=v.blocks[bsearch(v.blocks,t-off)];
   return `<br><span style="color:${css(COLORS[v.slot])}">■</span> ${v.slot?'compare':'top'} (${(t-off).toFixed(3)} s): L ${f(b&&b.hl)} · R ${f(b&&b.hr)}${v.hasSpeaker?' · speaker '+f(b&&b.sp):''}`}).join('');
  tip.style.display='block';tip.style.left=Math.min(x+12,r.width-tip.offsetWidth-4)+'px';tip.style.top='8px';drawCmp()});
 c.addEventListener('mouseleave',()=>{tip.style.display='none';cmpHover=null;drawCmp()});
 $('bZoomSel').onclick=()=>{if(sel){zoom.t0=sel.a;zoom.t1=sel.b;drawCmp()}};$('bZoomOut').onclick=zoomFull;$('bSelClear').onclick=()=>setSel(0,0);
 $('bAlign').onclick=align;$('shift').oninput=()=>{syncRange();drawCmp()};$('chSel').onchange=drawCmp;
 $('bCloseCmp').onclick=()=>{const v=views[1];if(!v)return;v.data=null;v.player.pause();v.player.removeAttribute('src');v.el.style.display='none';$('shiftBox').style.display='none';zoomFull();syncRange()};
})();
function makeView(slot){
 const el=document.createElement('div');el.style.cssText='display:none;margin-top:14px;padding-top:12px;border-top:1px solid var(--border)';
 el.innerHTML=`<h2 style="font-size:14px"><span style="color:var(${COLORS[slot]})">■</span> <span class="vt"></span></h2>
 <div class="row" style="gap:16px;font-size:12px">
  <label class="muted hs" style="display:none">Haptics shown <select class="src"><option value="mix">game mix (as on the PS5 port)</option><option value="sent">sent to the pad (after gain + rumble)</option></select></label>
  <label class="muted" title="Scales this capture's haptics on the chart only (e.g. +20 dB on larp's game mix to lay it over the PS5 port)">display gain <input class="dgain" value="0" style="width:50px"> dB</label>
 </div>
 <audio controls></audio>
 <div class="row" style="margin-top:6px"><span class="muted" style="font-size:12px">Play:</span><span class="files"></span></div>
 <div class="row rp" style="margin-top:10px;padding-top:10px;border-top:1px solid var(--grid)">
  <b style="font-size:13px">Replay on the DualSense</b>
  <label class="muted" style="font-size:12px">from <input class="rfrom" style="width:70px"> to <input class="rto" style="width:70px"> s</label>
  <label style="font-size:12px"><input type="checkbox" class="rh" checked style="width:auto"> haptics</label>
  <select class="rtrack" style="display:none"><option value="haptics-sent.wav">as larp sent it</option><option value="haptics.wav">game mix + gain</option></select>
  <label style="font-size:12px">gain <input class="rgain" value="0" style="width:50px"> dB</label>
  <label style="font-size:12px"><input type="checkbox" class="rt" checked style="width:auto"> triggers</label>
  <label style="font-size:12px" title="Force steps (0-7) added to every active zone of the trigger effects: find the PS5's stiffness by feel">force + L2 <input class="rfl" value="0" style="width:28px"> R2 <input class="rfr" value="0" style="width:28px"></label>
  <label style="font-size:12px" title="Trigger motor power reduction, 0-7 (12.5 % steps, both triggers): with force +1, finds strengths between two force steps">power - <input class="rred" value="0" style="width:28px"></label>
  <label style="font-size:12px" title="DualSense rumble emulation: on a PC the pad mutes its audio haptics while the motors run"><input type="checkbox" class="rm" style="width:auto"> motors (mutes haptics)</label>
  <button class="primary rgo">Replay</button><button class="rpause" title="Pause: the haptics stop, the trigger effects stay on so you can feel them; again to resume">Pause</button><button class="rstop">Stop</button><span class="pill rstate">idle</span>
 </div>
 <div class="muted" style="font-size:12px;margin-top:4px">Wired DualSense only (USB audio). The range is the selection on the chart, in this capture's own time (empty: all). Quit the game first: it drives the pad too.</div>
 <details class="setd" style="margin-top:10px"><summary>Capture settings <span class="muted setst"></span></summary>
  <div class="setf row" style="margin-top:6px;font-size:12px"></div>
  <pre class="setl muted" style="font-size:11px;white-space:pre-wrap;margin:6px 0"></pre>
  <button class="setsave">Save settings</button> <span class="muted" style="font-size:12px">Saved as &lt;capture&gt;.settings.json beside the capture; analysis/effect_report.py puts it in its report. The fields you fill are remembered for the next capture of the same source.</span>
 </details>
 <details style="margin-top:10px"><summary>Events (rumble, triggers, light bar)</summary><div class="tablewrap"><table><thead><tr><th>PC time</th><th>t (s)</th><th>Event</th><th>Detail</th></tr></thead><tbody class="ev"></tbody></table></div></details>`;
 $('views').appendChild(el);
 const q=c=>el.querySelector(c),player=q('audio');
 const v={slot,el,blocks:[],events:[],full:1,data:null,player,q};
 player.addEventListener('timeupdate',drawCmp);
 q('.src').onchange=()=>{fill(v);drawCmp()};q('.dgain').oninput=drawCmp;
 q('.rgo').onclick=()=>act(async()=>{if(!v.data)return;const r=await post('/api/replay/start',{name:v.data.name,from:+q('.rfrom').value||0,to:q('.rto').value===''?null:+q('.rto').value,
  haptics:q('.rh').checked,triggers:q('.rt').checked,motors:q('.rm').checked,gainDb:+q('.rgain').value||0,forceL2:+q('.rfl').value||0,forceR2:+q('.rfr').value||0,triggerReduce:+q('.rred').value||0,track:v.data.source=='larp'?q('.rtrack').value:'haptics.wav'});log(r.result);replayPill(await (await fetch('/api/replay')).json())});
 q('.rstop').onclick=()=>act(async()=>log((await post('/api/replay/stop')).result));
 q('.rpause').onclick=()=>act(async()=>log((await post('/api/replay/pause')).result));
 q('.setsave').onclick=()=>act(async()=>{if(!v.data)return;const vals={};q('.setf').querySelectorAll('[data-k]').forEach(i=>vals[i.dataset.k]=i.value);
  log((await post('/api/settings',{name:v.data.name,settings:vals})).result);await loadSettings(v)});
 return v}
async function loadSettings(v){const r=await (await fetch('/api/settings/'+encodeURIComponent(v.data.name))).json(),st=r.settings,q=v.q;
 const esc=t=>String(t??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
 q('.setst').textContent=r.saved?'(saved)':'(not saved yet)';
 q('.setf').innerHTML=r.fields.map(k=>`<label class="muted">${k.replace(/_/g,' ')} <input data-k="${k}" value="${esc(st[k])}" style="width:${k=='notes'?360:150}px"></label>`).join(' ');
 const L=st.larp;q('.setl').textContent=L?(L.note||('larp, from play.log (run started '+L.run_started+'):\n'+L.lines.join('\n'))):(st.source=='larp'?'play.log not found: set PADCAP_LARP_LOG to larp\'s logs\\play.log':'')}
$('bTone').onclick=()=>act(async()=>{const r=await post('/api/tone/start',{program:$('toneProg').value,freq:+$('toneFreq').value||null,levelDb:+$('toneLevel').value});log(r.result);toneWatch()});
$('bToneStop').onclick=()=>act(async()=>log((await post('/api/replay/stop')).result));
function tonePill(r){const p=$('toneState'),mine=r&&r.name=='tone';
 p.textContent=!mine?'idle':r.state=='playing'?r.t.toFixed(1)+' s · '+(r.label||''):r.state=='error'?'error: '+r.error:r.state;
 p.classList.toggle('on',mine&&(r.state=='playing'||r.state=='starting'))}
async function toneWatch(){for(;;){const r=await (await fetch('/api/replay')).json();tonePill(r);if(r.name!='tone'||!['starting','playing'].includes(r.state))return;await new Promise(f=>setTimeout(f,250))}}
function replayPill(r){rpUpdate(r);tonePill(r);views.forEach(v=>{if(!v.data||!r)return;const p=v.q('.rstate'),mine=r.name==v.data.name;
 p.textContent=!mine?'idle':r.state=='playing'?'playing '+r.t.toFixed(2)+' s':r.state=='paused'?'paused at '+r.t.toFixed(2)+' s (triggers held)':r.state=='error'?'error: '+r.error:r.state;p.classList.toggle('on',mine&&(r.state=='playing'||r.state=='starting'||r.state=='paused'))})}
function fill(v){const d=v.data,bs=d.blockSeconds,sent=v.q('.src').value=='sent'&&d.hapticsSent.length;
 const hap=sent?d.hapticsSent:d.haptics,n=Math.max(hap.length,d.speaker.length);v.blocks=[];
 for(let i=0;i<n;i++){const h=hap[i];v.blocks.push({t:i*bs,hl:h?h[0]:null,hr:h?h[1]:null,sp:d.speaker[i]??null})}
 v.hasSpeaker=d.speaker.some(x=>x>0.001);v.full=Math.max(1,n*bs)}
async function openCapture(name,slot){
 while(views.length<=slot)views.push(makeView(views.length));
 const v=views[slot],q=v.q;const d=await (await fetch('/api/capture/'+encodeURIComponent(name))).json();
 v.data=d;q('.hs').style.display=d.hapticsSent.length?'':'none';fill(v);q('.rtrack').style.display=d.source=='larp'?'':'none';
 v.events=d.events.map(e=>({t:e.t,type:e.type=='vibration'?'rumble':e.type,raw:e}));
 q('.vt').textContent=(slot?'Compare: ':'')+name+' ('+d.source+')';v.el.style.display='block';
 q('.files').innerHTML=d.files.map(f=>`<button data-f="${f}">${f.replace('.wav','')}</button>`).join(' ');
 q('.files').querySelectorAll('button').forEach(b=>b.onclick=()=>{v.player.src='/files/'+name+'/'+b.dataset.f;v.player.play()});
 if(d.files.length)v.player.src='/files/'+name+'/'+d.files[0];
 const desc=e=>{const r=e.raw;if(r.type=='vibration')return `large ${r.large}, small ${r.small}`;if(r.type=='trigger')return trig(r.param);if(r.type=='lightbar')return 'rgb '+r.rgb.join(', ');return ''};
 q('.ev').innerHTML=v.events.map(e=>`<tr><td>${e.raw.pc||'–'}</td><td>${e.t.toFixed(3)}</td><td>${e.raw.type}</td><td>${desc(e)}</td></tr>`).join('')||'<tr><td colspan=4 class="muted">No rumble, trigger or light-bar changes.</td></tr>';
 $('legTop').textContent=views[0]&&views[0].data?views[0].data.name:'–';$('legCmp').textContent=views[1]&&views[1].data?views[1].data.name:'–';
 $('legCmpWrap').style.display=views[1]&&views[1].data?'':'none';
 if(slot==1){$('shiftBox').style.display='';$('shift').value='0';if(views[0]&&views[0].data)align()}
 loadSettings(v);
 sel=null;$('cmpCard').style.display='block';zoomFull();syncRange();$('cmpCard').scrollIntoView({behavior:'smooth'});}
const MODES=['OFF','FEEDBACK','WEAPON','VIBRATION','MULTI_POSITION_FEEDBACK','SLOPE_FEEDBACK','MULTI_POSITION_VIBRATION'],MLEN=[0,2,3,3,10,4,11];
function trig(hex){const b=hex.match(/../g).map(x=>parseInt(x,16));return ['L2','R2'].map((n,i)=>{const o=8+0x38*i,m=b[o]|(b[o+1]<<8);return `${n} ${MODES[m]??m} [${b.slice(o+8,o+8+(MLEN[m]??0)).join(' ')}]`}).join(' · ')}
(function tick(){if(views.some(v=>v.data&&!v.player.paused)||rpLive())drawCmp();requestAnimationFrame(tick)})();
addEventListener('resize',()=>{drawLive();drawCmp()});
</script></body></html>'''


def main():
    migrate_names()
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    srv.daemon_threads = True
    print(f'padcap web app on http://127.0.0.1:{PORT}  (Ctrl+C to quit)')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
