import subprocess,sys
V,out=sys.argv[1],sys.argv[2]
segs=[]
for line in open('segs.tsv'):
    n,at,_=line.rstrip('\n').split('\t')
    d=float(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0',f'{n}.mp3']))
    segs.append((n,float(at),d))
total=float(subprocess.check_output(['ffprobe','-v','error','-show_entries','format=duration','-of','csv=p=0',V]))
GAP=0.35
holds=[]  # (orig_time, hold_seconds)
for (n,a,d),(_,b,_) in zip(segs,segs[1:]):
    deficit=a+d+GAP-b
    if deficit>0: holds.append((b-0.05,round(deficit,2)))
last=segs[-1]; tail=max(0,last[1]+last[2]+1.0-total)
cuts=[0]+[h[0] for h in holds]+[total]
holdd=[h[1] for h in holds]+[tail]
fc=[];labels=[]
for i in range(len(cuts)-1):
    fc.append(f"[0:v]trim={cuts[i]}:{cuts[i+1]},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={holdd[i]}[v{i}]")
    labels.append(f"[v{i}]")
fc.append(''.join(labels)+f"concat=n={len(labels)}:v=1:a=0[v]")
def shift(t): return t+sum(h for c,h in holds if c<=t)
inputs=['-i',V]; alabels=[]
for j,(n,a,d) in enumerate(segs):
    inputs+=['-i',f'{n}.mp3']; ms=int(shift(a)*1000)
    fc.append(f"[{j+1}:a]aresample=44100,adelay={ms}|{ms}[a{j}]"); alabels.append(f"[a{j}]")
    print(f"seg {n}: {a:5.1f}s -> {shift(a):5.2f}s ({d:.1f}s)")
fc.append(''.join(alabels)+f"amix=inputs={len(segs)}:normalize=0,apad[a]")
newlen=total+sum(holdd)
subprocess.check_call(['ffmpeg','-loglevel','error','-y',*inputs,'-filter_complex',';'.join(fc),'-map','[v]','-map','[a]','-t',f'{newlen:.2f}','-c:v','libx264','-pix_fmt','yuv420p','-crf','20','-c:a','aac','-b:a','128k','-ac','1','-movflags','+faststart',out])
print('holds',holds,'tail',tail,'len',round(newlen,2))
