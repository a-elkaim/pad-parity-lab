"""Receives padcap's stream (PS5 TCP 9110) and saves it to captures/ at the repo root (or $PADCAP_CAPTURES).

    python padcap_receive.py <ps5-ip>

Shows padcap's messages and, every second, how many records of each kind arrived. Each sync
record from the PS5 is followed in the saved file by a PC-time record (type 200), so the decoder
can put PC clock times on everything. Ctrl+C stops receiving (the capture on the PS5 goes on; use
stop-capture.ps1 to stop it). Then: python padcap_decode.py <file>.
"""
import collections, datetime, os, socket, struct, sys, time

HDR = struct.Struct('<QIHHQQQ')  # stamp, len, type, extra, tsc, a0, a1
NAMES = {1: 'vibration', 2: 'trigger', 3: 'lightbar', 4: 'lightbar-reset', 5: 'audio'}


def recv_exact(s, n):
    b = bytearray()
    while len(b) < n:
        k = s.recv(n - len(b))
        if not k:
            raise ConnectionError('closed')
        b += k
    return bytes(b)


def main():
    host = sys.argv[1]
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 9110
    out_dir = os.environ.get('PADCAP_CAPTURES') or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'captures')
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, datetime.datetime.now().strftime('%Y%m%d-%H%M%S-ps5cap.bin'))
    print('saving to', path)
    while True:
        try:
            s = socket.create_connection((host, port), timeout=3)
            break
        except OSError:
            time.sleep(2)
    s.settimeout(None)
    counts = collections.Counter()
    audio = collections.Counter()
    with open(path, 'wb') as f:
        head = recv_exact(s, 32)
        if head[:7] != b'PADCAP1':
            sys.exit('not a padcap stream')
        f.write(head)
        tsc_freq = struct.unpack_from('<Q', head, 8)[0]
        print(f'connected; PS5 TSC {tsc_freq} Hz')
        try:
            while True:
                h = recv_exact(s, HDR.size)
                stamp, ln, typ, extra, tsc, a0, a1 = HDR.unpack(h)
                if ln < HDR.size or ln > 1 << 20:
                    sys.exit(f'bad record length {ln}')
                body = recv_exact(s, ln - HDR.size)
                f.write(h)
                f.write(body)
                if typ == 101:
                    print(time.strftime('%H:%M:%S'), 'PS5:', body.split(b'\0')[0].decode('latin1'))
                elif typ == 100:
                    f.write(HDR.pack(0, HDR.size, 200, 0, tsc, tsc, time.time_ns()))
                    f.flush()
                    if counts or audio:
                        parts = [f'{NAMES.get(k, k)} {v}' for k, v in sorted(counts.items())]
                        parts += [f'{"speaker" if k == 1 else "haptics"} blocks {v}'
                                  for k, v in sorted(audio.items())]
                        print(time.strftime('%H:%M:%S'), ', '.join(parts))
                    counts.clear()
                    audio.clear()
                elif typ == 5:
                    audio[extra & 0xff] += 1
                else:
                    counts[typ] += 1
        except (ConnectionError, KeyboardInterrupt) as e:
            print('stopped:', e or 'Ctrl+C')
    print('saved', path)


if __name__ == '__main__':
    main()
