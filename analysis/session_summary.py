"""Summary of decoded captures: haptics activity, levels, L-R balance, spectrum share, rumble and trigger stats.

    python -I session_summary.py CAPTURE_DIR [CAPTURE_DIR ...]

Also a small library for the other scripts: rf() reads a WAV (float32 or int16), db().
"""
import sys, os, re, struct, collections, numpy as np
def rf(p):
    b=open(p,'rb').read(); i=12; data=None
    while i+8<=len(b):
        cid=b[i:i+4]; n=struct.unpack_from('<I',b,i+4)[0]
        if cid==b'fmt ': fmt,ch,rate=struct.unpack_from('<HHI',b,i+8)
        if cid==b'data': data=b[i+8:i+8+n]
        i+=8+n+(n&1)
    a=np.frombuffer(data,dtype=np.float32 if fmt==3 else np.int16).astype(np.float64)
    if fmt!=3: a/=32768
    return a.reshape(-1,ch), rate
def db(x): return 20*np.log10(np.maximum(x,1e-9))
def hap(d):
    a,r=rf(os.path.join(d,'haptics.wav')); a=a[:,:2]
    w=r//10; n=len(a)//w; seg=a[:n*w].reshape(n,w,2)
    rms=np.sqrt((seg**2).mean(1)); tot=db(np.sqrt((rms**2).mean(1)))
    act=tot>-60
    out=dict(dur=len(a)/r, act=act.mean()*100)
    if act.any():
        t=tot[act]; out.update(med=np.median(t),p90=np.percentile(t,90),p99=np.percentile(t,99),peak=db(np.abs(a).max()))
        L,R=db(rms[act,0]).mean(),db(rms[act,1]).mean(); out['LR']=L-R
        x=a.mean(1); F=np.abs(np.fft.rfft(x*np.hanning(len(x))))**2; f=np.fft.rfftfreq(len(x),1/r)
        bands=[(0,60),(60,120),(120,250),(250,500),(500,1000),(1000,4000)]
        tp=F.sum(); out['bands']=[10*np.log10(F[(f>=lo)&(f<hi)].sum()/tp+1e-12) for lo,hi in bands]
    return out
def events(d):
    vib=[];trig=collections.Counter()
    for l in open(os.path.join(d,'events.txt'),encoding='utf-8',errors='replace'):
        m=re.search(r'vibration large=(\d+) small=(\d+)',l)
        if m: vib.append((int(m[1]),int(m[2])))
        m=re.search(r'trigger mask=\w+ (.*)',l)
        if m: trig[re.sub(r'rest=\[[^\]]*\]','',m[1]).strip()]+=1
    v=np.array(vib) if vib else np.zeros((1,2))
    nz=v[(v>0).any(1)] if (v>0).any() else np.zeros((1,2))
    return dict(nvib=len(vib),nz=len(nz),Lmean=nz[:,0].mean(),Smean=nz[:,1].mean(),Lmax=v[:,0].max(),Smax=v[:,1].max(),
                L203=(v[:,0]>=200).sum(),trig=trig)
if __name__=='__main__':
  for d in sys.argv[1:]:
    h=hap(d); e=events(d)
    print(f'== {os.path.basename(d)}')
    if 'med' in h:
        print(f'  haptics {h["dur"]:.1f}s active {h["act"]:.0f}%  median {h["med"]:.1f} p90 {h["p90"]:.1f} p99 {h["p99"]:.1f} peak {h["peak"]:.1f} dBFS  L-R {h["LR"]:+.1f} dB')
        print('  spectrum share (dB) <60 / 60-120 / 120-250 / 250-500 / 500-1k / 1-4k: '+' / '.join(f'{b:.1f}' for b in h['bands']))
    else: print(f'  haptics {h["dur"]:.1f}s silent')
    print(f'  rumble updates {e["nvib"]} (non-zero {e["nz"]}), mean large {e["Lmean"]:.0f} small {e["Smean"]:.0f}, max large {e["Lmax"]} small {e["Smax"]}, large>=200: {e["L203"]}')
    for k,c in e['trig'].most_common(6): print(f'  trigger x{c}: {k[:150]}')
