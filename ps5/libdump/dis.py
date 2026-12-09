"""Disassembles a function of a dumped library image (receive_dump.py output).
    python -I dis.py HEXOFFSET [HEXLEN] [all]   with LIBIMG=<lib>.img (needs capstone)"""
import os, sys
from capstone import Cs, CS_ARCH_X86, CS_MODE_64
md=Cs(CS_ARCH_X86, CS_MODE_64)
B=open(os.environ.get('LIBIMG', 'libScePad.sprx.img'),'rb').read()
a=int(sys.argv[1],16); n=int(sys.argv[2],16) if len(sys.argv)>2 else 0x200
for x in md.disasm(B[a:a+n],a):
    t=''
    if 'rip +' in x.op_str:
        try: t=hex(x.address+x.size+int(x.op_str.split('rip + ')[1].split(']')[0],16))
        except: pass
    print(f'{x.address:#7x}: {x.mnemonic} {x.op_str} {t}')
    if x.mnemonic in('ret',) and len(sys.argv)<4: break
