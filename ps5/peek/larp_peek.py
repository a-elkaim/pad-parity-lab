"""Read-only snapshot of the Xbox title inside larp: the same blocks as peek.elf.
Finds the title image by its PE header (TimeDateStamp + SizeOfImage), reads with ReadProcessMemory.
  set XBOX_EXE=<path to the Xbox exe>; python -I larp_peek.py OUTDIR"""
import ctypes, ctypes.wintypes as W, os, struct, subprocess, sys

EXE = os.environ.get('XBOX_EXE', 'game_scarlett_master.exe')  # the title's exe (header match)
k32 = ctypes.WinDLL('kernel32', use_last_error=True)
k32.OpenProcess.restype = W.HANDLE
k32.ReadProcessMemory.argtypes = [W.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]

class MBI(ctypes.Structure):
    _fields_ = [('BaseAddress', ctypes.c_void_p), ('AllocationBase', ctypes.c_void_p), ('AllocationProtect', W.DWORD),
                ('PartitionId', W.WORD), ('RegionSize', ctypes.c_size_t), ('State', W.DWORD), ('Protect', W.DWORD), ('Type', W.DWORD)]
k32.VirtualQueryEx.argtypes = [W.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]

def pid_of(name):
    out = subprocess.run(['tasklist', '/FI', f'IMAGENAME eq {name}', '/FO', 'CSV', '/NH'], capture_output=True, text=True).stdout
    for line in out.splitlines():
        f = line.strip('"').split('","')
        if f and f[0].lower() == name.lower(): return int(f[1])

def main(out):
    LARP = os.environ.get('LARP_EXE', 'larp.exe')
    pid = pid_of(LARP)
    if not pid: sys.exit(LARP + ' is not running')
    h = k32.OpenProcess(0x0410, False, pid)  # QUERY_INFORMATION | VM_READ
    if not h: sys.exit('OpenProcess failed %d' % ctypes.get_last_error())
    def rd(addr, n):
        buf = ctypes.create_string_buffer(n); got = ctypes.c_size_t()
        ok = k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(got))
        return buf.raw[:got.value] if ok else None
    X = open(EXE, 'rb').read(0x1000)
    pe = struct.unpack_from('<I', X, 0x3c)[0]
    stamp = struct.unpack_from('<I', X, pe + 8)[0]; size = struct.unpack_from('<I', X, pe + 24 + 56)[0]
    base = None; a = 0; mbi = MBI()
    while k32.VirtualQueryEx(h, ctypes.c_void_p(a), ctypes.byref(mbi), ctypes.sizeof(mbi)):
        if mbi.State == 0x1000 and mbi.BaseAddress == mbi.AllocationBase:
            hd = rd(mbi.BaseAddress, 0x400)
            if hd and hd[:2] == b'MZ':
                p = struct.unpack_from('<I', hd, 0x3c)[0]
                if p < 0x380 and struct.unpack_from('<I', hd, p + 8)[0] == stamp and struct.unpack_from('<I', hd, p + 80)[0] == size:
                    base = mbi.BaseAddress; break
        a = (mbi.BaseAddress or 0) + mbi.RegionSize
        if a >= 1 << 47: break
    if base is None: sys.exit('title image not found in larp')
    print(f'larp pid {pid} title base {base:#x}')
    q = lambda rva: struct.unpack('<Q', rd(base + rva, 8) or b'\0' * 8)[0]
    os.makedirs(out, exist_ok=True)
    blocks = [('categories', q(0x9f144e8), 168 * 0x70), ('categories2', q(0x9f148e8), 168 * 0x70),
              ('vars', q(0xaa31be8) - 0x2000 if q(0xaa31be8) else 0, 0x4000), ('varptrs', base + 0xaa31b80, 0x100)]
    hap = rd(base + 0xaa31d00 + 0xdf88, 16)
    print('Haptics_XBOX_Gain table', struct.unpack('<3f', hap[:12]), 'index', hap[12])
    for name, addr, n in blocks:
        b = bytearray(n)
        for o in range(0, n, 0x1000):
            c = rd(addr + o, min(0x1000, n - o)) if addr else None
            if c: b[o:o + len(c)] = c
        open(os.path.join(out, name + '.bin'), 'wb').write(b)
        print(f'saved {name} {addr:#x} {n}')

if __name__ == '__main__':
    main(sys.argv[1])
