"""Per-second timeline of a PS5 and a larp capture (larp rumble tones notched out), and optionally a matched segment.

    python -I session_pair.py PS5_DIR LARP_DIR [p0 p1 l0 l1]

p0 p1 / l0 l1: the same moment in each capture (seconds); prints the level and per-band difference.
"""
import re,sys,os,numpy as np
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
from session_summary import rf, db
BANDS=[(20,60),(60,120),(120,250),(250,500),(500,1000),(1000,4000)]
def load(d):
    w=os.path.join(d,'haptics-sent.wav'); w=w if os.path.exists(w) else os.path.join(d,'haptics.wav')
    a,r=rf(w); x=a[:,:2].mean(1)
    X=np.fft.rfft(x); f=np.fft.rfftfreq(len(x),1/r)
    for hz in (70,160): X[(f>hz-3)&(f<hz+3)]=0
    return np.fft.irfft(X,len(x)), r, a[:,:2]
def timeline(d):
    trig=[];rum=[];prev=None;run=None
    for l in open(os.path.join(d,'events.txt'),encoding='utf-8',errors='replace'):
        m=re.search(r't=\s*(-?[\d.]+)\s+(.*)',l)
        if not m: continue
        t=float(m[1]); e=m[2]
        if e.startswith('trigger'): trig.append((t,re.sub(r' rest=\[[^]]*\]','',e)[13:]))
        v=re.search(r'vibration large=(\d+) small=(\d+)',e)
        if v:
            cur=(int(v[1]),int(v[2]))
            if cur!=(0,0) and prev in (None,(0,0)): run=[t,cur]
            elif cur!=(0,0) and run: run[1]=(max(run[1][0],cur[0]),max(run[1][1],cur[1]))
            if cur==(0,0) and run:
                if max(run[1])>=20: rum.append((run[0],t,run[1]))
                run=None
            prev=cur
    return trig,rum
def bands(y,r):
    F=np.abs(np.fft.rfft(y))**2/len(y)**2*2; f=np.fft.rfftfreq(len(y),1/r)
    return [10*np.log10(F[(f>=lo)&(f<hi)].sum()+1e-20) for lo,hi in BANDS]
def main():
    P,L=sys.argv[1],sys.argv[2]
    for d in (P,L):
        y,r,a=load(d); trig,rum=timeline(d); n=len(y)//r
        per=[db(np.sqrt((y[i*r:(i+1)*r]**2).mean())) for i in range(n)]
        act=[p for p in per if p>-60]
        print(f'===== {os.path.basename(d)}  {len(y)/r:.1f}s  overall {db(np.sqrt((y**2).mean())):.1f} dB  median/s {np.median(act):.1f}  L-R {db(np.sqrt((a[:,0]**2).mean()))-db(np.sqrt((a[:,1]**2).mean())):+.1f}')
        for t,e in trig: print(f'  {t:6.2f} trig {e}')
        for t0,t1,mx in rum: print(f'  {t0:6.2f} rumble {t1-t0:4.2f}s max {mx}')
        print('  rms/s:',' '.join(f'{p:.0f}' for p in per))
    if len(sys.argv)>3:
        p0,p1,l0,l1=map(float,sys.argv[3:7])
        yp,rp,_=load(P); yl,rl,_=load(L)
        a=yp[int(p0*rp):int(p1*rp)]; b=yl[int(l0*rl):int(l1*rl)]
        print(f'segment PS5 {p0}-{p1} {db(np.sqrt((a**2).mean())):.1f} dB, larp {l0}-{l1} {db(np.sqrt((b**2).mean())):.1f} dB, diff {db(np.sqrt((b**2).mean()))-db(np.sqrt((a**2).mean())):+.1f}')
        print('  per band larp-PS5 (20-60/60-120/120-250/250-500/500-1k/1-4k):',' '.join(f'{y-x:+.1f}' for x,y in zip(bands(a,rp),bands(b,rl))))
if __name__=='__main__': main()
