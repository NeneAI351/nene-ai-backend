"""FFmpeg movie assembly engineered for 2 GiB ephemeral scratch.

Do not import this into the ordinary generation worker. Source/data adapters
must provide verified clips one at a time and immutable chapter objects.
"""
from __future__ import annotations
import os,subprocess,shutil,threading,time,signal,json,math
from pathlib import Path
from dataclasses import dataclass
import movie_assembly as core

MiB=1024**2
VIDEO_SCENE_CAP=9*MiB
FLAC_SCENE_CAP=6*MiB
VIDEO_CHAPTER_CAP=90*MiB
FLAC_CHAPTER_CAP=60*MiB
CHAPTER_SOURCES_CAP=640*MiB
MAX_FINAL=1024*MiB
FINAL_STORAGE_BOUND=MAX_FINAL+VIDEO_CHAPTER_CAP+FLAC_CHAPTER_CAP+128*MiB
CHAPTER_STORAGE_BOUND=CHAPTER_SOURCES_CAP+2*VIDEO_CHAPTER_CAP+2*FLAC_CHAPTER_CAP+128*MiB
MIN_FREE=1536*MiB
PROFILE='nene-movie-480p-lowdisk-v2'
CHUNK=1024**2

def safe_free(root,need):
    if shutil.disk_usage(root).free<need:raise ValueError('insufficient bounded scratch space')

def verify_video(path,seconds,dimensions):
    if not 12<=path.stat().st_size<=VIDEO_CHAPTER_CAP:raise ValueError('video bytes out of bounds')
    core.check_video_only(path,seconds,dimensions)
    stream=core.probe(path)['streams'][0]
    if int(stream.get('has_b_frames') or 0)!=0:raise ValueError('video must have no B frames for lossless streaming concat')
    if stream.get('profile')!='High':raise ValueError('unexpected H264 profile')

def verify_flac(path,seconds):
    if not 12<=path.stat().st_size<=FLAC_CHAPTER_CAP:raise ValueError('FLAC bytes out of bounds')
    d=core.probe(path);s=d['streams']
    if len(s)!=1 or s[0]['codec_name']!='flac' or s[0]['sample_rate']!='48000' or s[0]['channels']!=2 or s[0].get('sample_fmt')!='s16':
        raise ValueError('invalid FLAC profile')
    if s[0].get('time_base')!='1/48000' or int(s[0].get('duration_ts') or 0)!=seconds*core.RATE:
        raise ValueError('FLAC sample count mismatch')

def _normalize(source,vpath,apath,scene,dimensions):
    if core.digest(source)!=scene.sha256:raise ValueError('source checksum mismatch')
    d=core.probe(source);v=core._vstream(d)
    if not v or not 29<=core._seconds(v,d)<=32:raise ValueError('scene duration mismatch')
    has_audio=scene.preserve_audio and any(s.get('codec_type')=='audio' for s in d.get('streams',[]))
    w,h=dimensions
    cmd=['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-protocol_whitelist','file,pipe','-threads','1','-i',str(source)]
    if not has_audio:cmd+=['-f','lavfi','-i','anullsrc=channel_layout=stereo:sample_rate=48000']
    cmd+=['-filter_threads','1','-map','0:v:0','-an','-vf',
          f'setpts=PTS-STARTPTS,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24,format=yuv420p,tpad=stop_mode=clone:stop_duration=2',
          '-frames:v',str(30*core.FPS),'-map_metadata','-1','-map_chapters','-1','-c:v','libx264','-profile:v','high','-preset','veryfast','-threads','1','-crf','24','-maxrate','2200k','-bufsize','4400k','-bf','0','-g','48','-video_track_timescale','24000','-movflags','+faststart','-fs',str(VIDEO_SCENE_CAP+1),str(vpath),
          '-map','0:a:0' if has_audio else '1:a:0','-vn','-af','asetpts=PTS-STARTPTS,aresample=48000:async=1:first_pts=0,apad,atrim=duration=30',
          '-t','30','-ar','48000','-ac','2','-map_metadata','-1','-map_chapters','-1','-c:a','flac','-compression_level','0','-sample_fmt','s16','-threads','1','-fs',str(FLAC_SCENE_CAP+1),str(apath)]
    core._run(cmd,240)
    if core.digest(source)!=scene.sha256:raise ValueError('source altered')
    verify_video(vpath,30,dimensions)
    if vpath.stat().st_size>VIDEO_SCENE_CAP:raise ValueError('scene video bytes exceeded')
    verify_flac(apath,30)
    if apath.stat().st_size>FLAC_SCENE_CAP:raise ValueError('scene FLAC bytes exceeded')

def render_chapter(plan,index,root,fetch_source,heartbeat=lambda:True):
    """Fetch and discard individual source, not all 120 clips. Return local checkpoint."""
    if not heartbeat():raise InterruptedError('lease lost')
    root.mkdir(mode=0o700,parents=True,exist_ok=False)
    safe_free(root,CHAPTER_STORAGE_BOUND)
    parts=[];source_bytes=0
    for scene in plan.chapters()[index]:
        if not heartbeat():raise InterruptedError('lease lost')
        src=root/scene.filename
        fetch_source(scene,src,core.MAX_CLIP_BYTES,heartbeat)
        if not src.is_file() or src.is_symlink() or not 12<=src.stat().st_size<=core.MAX_CLIP_BYTES:raise ValueError('invalid source file')
        source_bytes+=src.stat().st_size
        if source_bytes>CHAPTER_SOURCES_CAP:raise ValueError('chapter sources exceeded')
        with src.open('rb') as f:
            if f.read(8)[4:8]!=b'ftyp':raise ValueError('source is not MP4')
        v=root/f'v-{scene.index:03}.mp4';a=root/f'a-{scene.index:03}.flac'
        _normalize(src,v,a,scene,plan.dimensions)
        src.unlink();parts.append((v,a))
    secs=len(parts)*30
    video=root/'chapter.mp4';audio=root/'chapter.flac';receipt=root/'chapter.json'
    core._concat_video([v for v,a in parts],video,secs,plan.dimensions)
    verify_video(video,secs,plan.dimensions)
    # Lossless per scene FLAC concat re-encodes exact decoded samples without AAC priming.
    audio_list=root/'audio-list.txt';audio_list.write_text(''.join(f"file '{a.name}'\n" for v,a in parts))
    core._run(['ffmpeg','-nostdin','-v','error','-y','-f','concat','-safe','1','-i',str(audio_list),'-vn','-c:a','flac','-compression_level','0','-sample_fmt','s16','-threads','1',str(audio)],240)
    verify_flac(audio,secs)
    for v,a in parts:v.unlink();a.unlink()
    audio_list.unlink()
    manifest={'profile':PROFILE,'plan':plan.fingerprint,'chapter':index,'source_sha256':[s.sha256 for s in plan.chapters()[index]],'source_bytes':source_bytes,'seconds':secs,
              'video':{'bytes':video.stat().st_size,'sha256':core.digest(video)},'audio':{'bytes':audio.stat().st_size,'sha256':core.digest(audio)}}
    core._atomic_json(receipt,manifest)
    return manifest

def validate_receipt(plan,index,receipt):
    if receipt['profile']!=PROFILE or receipt['plan']!=plan.fingerprint or receipt['chapter']!=index or receipt['source_sha256']!=[s.sha256 for s in plan.chapters()[index]]:raise ValueError('chapter identity mismatch')
    if receipt['seconds']!=len(plan.chapters()[index])*30 or not 0<receipt['source_bytes']<=CHAPTER_SOURCES_CAP:raise ValueError('chapter duration or source size')
    for k,cap in [('video',VIDEO_CHAPTER_CAP),('audio',FLAC_CHAPTER_CAP)]:
        if type(receipt[k]['bytes']) is not int or not 12<=receipt[k]['bytes']<=cap or not core.SAFE_SHA.fullmatch(receipt[k]['sha256']):raise ValueError('bad checkpoint file metadata')

def aggregate_check(plan,receipts):
    if len(receipts)!=len(plan.chapters()):raise ValueError('missing checkpoints')
    for i,receipt in enumerate(receipts):validate_receipt(plan,i,receipt)
    if sum(x['source_bytes'] for x in receipts)>core.MAX_SOURCE_BYTES:raise ValueError('source aggregate exceeded')
    # Conservative AAC 128 kbit/s + 3% overhead; permit no oversized final.
    video_bytes=sum(x['video']['bytes'] for x in receipts)
    audio_allowance=math.ceil(plan.seconds*16000*1.05)
    if video_bytes+audio_allowance+32*MiB>MAX_FINAL:raise ValueError('final aggregate would exceed delivery limit')
    return video_bytes+audio_allowance+32*MiB

def _kill(proc):
    if proc.poll() is None:
        try:os.killpg(proc.pid,signal.SIGTERM)
        except ProcessLookupError:pass
        try:proc.wait(3)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid,signal.SIGKILL);proc.wait(3)

def final_stream(plan,receipts,root,fetch_checkpoint,heartbeat=lambda:True,timeout=1200):
    """Read remote chapter video/audio through two bounded pipes. Only one
    chapter video and one chapter FLAC present locally; output MP4 is normal seekable."""
    aggregate_check(plan,receipts)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    safe_free(root,FINAL_STORAGE_BOUND)
    final=root/'movie.mp4';errors=[];stop=threading.Event();threads=[];procs=[];lock=threading.Lock();deadline=time.monotonic()+timeout
    vread,vwrite=os.pipe();aread,awrite=os.pipe()
    # No B frames: raw H264 stream with input rate and generated timestamps.
    cmd=['ffmpeg','-nostdin','-v','error','-y','-fflags','+genpts','-r','24','-f','h264','-i',f'pipe:{vread}',
         '-f','s16le','-ar','48000','-ac','2','-i',f'pipe:{aread}',
         '-map','0:v:0','-map','1:a:0','-c:v','copy','-c:a','aac','-b:a','128k','-threads','1',
         '-video_track_timescale','24000','-fs',str(MAX_FINAL+1),'-movflags','+faststart',str(final)]
    def feed(kind,fd):
        try:
            for index,receipt in enumerate(receipts):
                if stop.is_set():raise InterruptedError('other stream stopped')
                ext='mp4' if kind=='video' else 'flac';path=root/f'input-{kind}.{ext}'
                fetch_checkpoint(index,kind,path,receipt[kind]['bytes'],receipt[kind]['sha256'],lambda:not stop.is_set() and heartbeat())
                if path.is_symlink() or path.stat().st_size!=receipt[kind]['bytes'] or core.digest(path)!=receipt[kind]['sha256']:raise ValueError('restored checkpoint mismatch')
                if kind=='video':
                    verify_video(path,receipt['seconds'],plan.dimensions)
                    args=['ffmpeg','-nostdin','-v','error','-i',str(path),'-map','0:v:0','-an','-c:v','copy','-bsf:v','h264_mp4toannexb','-f','h264','pipe:1']
                else:
                    verify_flac(path,receipt['seconds'])
                    args=['ffmpeg','-nostdin','-v','error','-i',str(path),'-map','0:a:0','-vn','-c:a','pcm_s16le','-f','s16le','pipe:1']
                p=subprocess.Popen(args,stdout=fd,stderr=subprocess.DEVNULL,start_new_session=True)
                with lock:procs.append(p)
                try:
                    while p.poll() is None:
                        if stop.is_set() or time.monotonic()>=deadline:raise InterruptedError('stream deadline')
                        try:p.wait(.5)
                        except subprocess.TimeoutExpired:continue
                    if p.returncode:raise RuntimeError('chapter stream failed')
                finally:_kill(p)
                path.unlink()
        except BaseException as exc:errors.append(exc);stop.set()
        finally:os.close(fd)
    proc=None
    try:
        proc=subprocess.Popen(cmd,pass_fds=(vread,aread),stdin=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        os.close(vread);os.close(aread)
        for kind,fd in [('video',vwrite),('audio',awrite)]:
            t=threading.Thread(target=feed,args=(kind,fd),daemon=True);threads.append(t);t.start()
        while proc.poll() is None:
            if errors or not heartbeat() or time.monotonic()>=deadline:raise InterruptedError('movie stream interrupted')
            if final.exists() and final.stat().st_size>MAX_FINAL:raise ValueError('final size cap exceeded')
            try:proc.wait(.5)
            except subprocess.TimeoutExpired:continue
        for t in threads:t.join(5)
        if errors:raise errors[0]
        if proc.returncode or any(t.is_alive() for t in threads):raise RuntimeError('movie streaming failed')
        result=core.check_final(final,plan.seconds,plan.dimensions,MAX_FINAL)
        # AAC stream timeline in exact sample units; MP4 edit list must expose exact intended PCM timeline.
        data=core.probe(final);a=next(s for s in data['streams'] if s['codec_type']=='audio')
        if a.get('time_base')!='1/48000' or int(a.get('duration_ts',0))!=plan.seconds*core.RATE:
            raise ValueError('final AAC timeline mismatch')
        return {**result,'movie_path':str(final),'source_bytes':sum(x['source_bytes'] for x in receipts)}
    except BaseException:
        final.unlink(missing_ok=True)
        raise
    finally:
        stop.set()
        if proc is not None:_kill(proc)
        with lock:
            for p in procs:_kill(p)
        for t in threads:t.join(5)
        for p in root.glob('input-*'):p.unlink(missing_ok=True)
