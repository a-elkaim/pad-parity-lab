"""Finds strong haptic events (impacts, shots) and describes each: length, peak, RMS, clipping, energy per band.

    python -I impact_spectrum.py CAPTURE_DIR [CAPTURE_DIR ...]
"""
import sys, struct, numpy as np, os
def rf(p):
    b=open(p,'rb').read(); i=12; fmt=ch=rate=None; data=None
    while i+8<=len(b):
        cid=b[i:i+4]; n=struct.unpack_from('<I',b,i+4)[0]
        if cid==b'fmt ': fmt,ch,rate=struct.unpack_from('<HHI',b,i+8); bits=struct.unpack_from('<H',b,i+22)[0]
        if cid==b'data': data=b[i+8:i+8+n]
        i+=8+n+(n&1)
    a=np.frombuffer(data,dtype=np.float32 if fmt==3 else np.int16).astype(np.float64)
    if fmt!=3: a/=32768
    return a.reshape(-1,ch), rate
for d in sys.argv[1:]:
    for f in ('haptics.wav','haptics-sent.wav'):
        p=os.path.join(d,f)
        if not os.path.exists(p): continue
        a,r=rf(p); x=np.abs(a).max(1)
        # find events: 50ms windows with peak > 0.3*max
        w=r//20; pk=np.array([x[i:i+w].max() for i in range(0,len(x)-w,w)])
        thr=0.3*pk.max(); ev=[]
        for k,v in enumerate(pk):
            if v>thr and (not ev or k-ev[-1][-1]>4): ev.append([k])
            elif v>thr: ev[-1].append(k)
        print(f'{os.path.basename(d)}/{f}: ch {a.shape[1]} rate {r} len {len(x)/r:.1f}s max {pk.max():.2f}, rms {np.sqrt((a**2).mean()):.3f}')
        for e in ev[:4]:
            s=e[0]*w; seg=a[s:s+int(0.4*r)]
            mono=seg[:,-2:].mean(1) if a.shape[1]>=2 else seg[:,0]
            sp=np.abs(np.fft.rfft(mono*np.hanning(len(mono)))); fr=np.fft.rfftfreq(len(mono),1/r)
            bands=[(0,40),(40,80),(80,150),(150,300),(300,600),(600,2000)]
            tot=(sp**2).sum()+1e-12
            dist=' '.join(f'{lo}-{hi}Hz:{(sp[(fr>=lo)&(fr<hi)]**2).sum()/tot*100:.0f}%' for lo,hi in bands)
            clip=(np.abs(seg)>=0.999).mean()*100
            print(f'   event t={s/r:.2f}s dur {len(e)*0.05:.2f}s peak {np.abs(seg).max():.2f} rms {np.sqrt((seg**2).mean()):.3f} clipped {clip:.1f}% | {dist}')
