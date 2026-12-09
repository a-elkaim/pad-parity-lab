"""Share of the haptics energy at larp's rumble wave tones (70 Hz left, 160 Hz right).

    python -I rumble_share.py CAPTURE_DIR [CAPTURE_DIR ...]
"""
import sys,os,numpy as np
sys.path.insert(0,os.path.dirname(__file__))
from session_summary import rf, db
for d in sys.argv[1:]:
    out=[os.path.basename(d)[16:]]
    for f in ('haptics.wav','haptics-sent.wav'):
        p=os.path.join(d,f)
        if not os.path.exists(p): continue
        a,r=rf(p); a=a[:,:2]
        tot=(a**2).sum()
        res=[]
        for ch,hz in ((0,70),(1,160)):
            x=a[:,ch]; F=np.abs(np.fft.rfft(x))**2; fr=np.fft.rfftfreq(len(x),1/r)
            band=F[(fr>hz-1.5)&(fr<hz+1.5)].sum(); res.append(band/(F.sum()+1e-20))
        out.append(f'{f}: rms {db(np.sqrt((a**2).mean())):.1f} dB, L {db(np.sqrt((a[:,0]**2).mean())):.1f} R {db(np.sqrt((a[:,1]**2).mean())):.1f}, 70Hz share of L {100*res[0]:.0f}%, 160Hz share of R {100*res[1]:.0f}%')
    print('\n   '.join(out))
