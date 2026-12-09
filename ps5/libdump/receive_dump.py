"""Receives libdump's stream (port 9112) and writes <out>/<lib>.img (flat image from the map base,
zeros where unreadable), <lib>.pages.txt and <lib>.syms.txt.
  python -I receive_dump.py <ps5-ip> OUTDIR"""
import os, socket, struct, sys, time

def main(host, out):
    os.makedirs(out, exist_ok=True)
    for _ in range(40):
        try:
            s = socket.create_connection((host, 9112), timeout=5); break
        except OSError:
            time.sleep(0.5)
    else:
        sys.exit('could not connect to port 9112')
    s.settimeout(60)
    f = s.makefile('rb')
    def rd(n):
        b = f.read(n)
        if len(b) != n: raise EOFError
        return b
    while True:
        try: magic = rd(8)
        except EOFError: break
        assert magic == b'LIBDUMP1', magic
        name = rd(struct.unpack('<I', rd(4))[0]).decode()
        pid, base, ns = struct.unpack('<QQQ', rd(24))
        syms = []
        for _ in range(ns):
            addr = struct.unpack('<Q', rd(8))[0]; syms.append((rd(48).rstrip(b'\0').decode(), addr))
        img = bytearray(); pages = []
        while True:
            off, ln, ok = struct.unpack('<QII', rd(16))
            if ln == 0: break
            data = rd(ln) if ok else bytes(ln)
            img[off:off + ln] = data; pages.append((off, ok))
        last = max((o for o, k in pages if k), default=-1)
        img = img[:last + 0x4000]
        open(os.path.join(out, name + '.img'), 'wb').write(img)
        with open(os.path.join(out, name + '.pages.txt'), 'w') as p:
            p.write(f'pid {pid} base {base:#x}\n')
            p.writelines(f'{o:#08x} {"r" if k else "-"}\n' for o, k in pages)
        with open(os.path.join(out, name + '.syms.txt'), 'w') as p:
            p.writelines(f'{n} {a:#x} {"+%#x" % (a - base) if a else "-"}\n' for n, a in syms)
        print(f'{name}: pid {pid} base {base:#x}, {len(img)} bytes, '
              f'{sum(k for _, k in pages)} readable pages')
        for n, a in syms: print(f'  {n} {a:#x}' + (f' (+{a - base:#x})' if a else ''))

if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
