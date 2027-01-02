"""Private long-form assembly candidate, never invokes a generation provider.

Existing Story/AI editor runtime is deliberately not changed. The next integration
can map 12 normal ten-scene story chapters to this validated assembly entry point.
All files are private worker-local, verified, and bounded. Checkpoints must be
persisted on a private durable worker volume before production enablement.
"""
from __future__ import annotations
import hashlib,json,math,os,re,shutil,subprocess,time,uuid
from dataclasses import dataclass
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl

SCENE_SECONDS=30
FPS=24
RATE=48000
CHANNELS=2
PCM_SCENE_BYTES=SCENE_SECONDS*RATE*CHANNELS*2
CHAPTER_SCENES=10
MAX_SCENES=120
MAX_SOURCE_BYTES=2*1024**3
MAX_CLIP_BYTES=64*1024**2
MAX_OUTPUT_BYTES=1024**3
MAX_SCRATCH_BYTES=6*1024**3
PROFILE_VERSION="nene-movie-480p-v1"
SAFE_FILENAME=re.compile(r"scene-[0-9]{3}\.mp4")
SAFE_SHA=re.compile(r"[a-f0-9]{64}")

def digest(path:Path)->str:
    with path.open("rb") as handle:return hashlib.file_digest(handle,"sha256").hexdigest()

def json_digest(value)->str:
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":")).encode()).hexdigest()

def canonical_uuid(value:str)->str:
    if not isinstance(value,str) or str(uuid.UUID(value))!=value:raise ValueError("invalid movie identity")
    return value

@dataclass(frozen=True)
class MovieScene:
    index:int
    generation_id:str
    filename:str
    sha256:str
    preserve_audio:bool=True

@dataclass(frozen=True)
class MoviePlan:
    owner_id:str
    movie_id:str
    scenes:tuple[MovieScene,...]
    aspect_ratio:str="16:9"

    def validate(self)->None:
        canonical_uuid(self.owner_id);canonical_uuid(self.movie_id)
        if self.aspect_ratio not in {"16:9","9:16"}:raise ValueError("invalid movie aspect ratio")
        if len(self.scenes) not in {10,20,30,60,120}:raise ValueError("movie must contain 10,20,30,60 or 120 thirty-second scenes")
        if [s.index for s in self.scenes]!=list(range(len(self.scenes))):raise ValueError("scene order is incomplete")
        seen=set()
        for scene in self.scenes:
            if type(scene.index) is not int or type(scene.preserve_audio) is not bool:raise ValueError("invalid scene field")
            canonical_uuid(scene.generation_id)
            if scene.generation_id in seen:raise ValueError("duplicate generation id")
            seen.add(scene.generation_id)
            if scene.filename!=f"scene-{scene.index:03}.mp4" or not SAFE_FILENAME.fullmatch(scene.filename):raise ValueError("invalid source filename")
            if not SAFE_SHA.fullmatch(scene.sha256):raise ValueError("invalid source checksum")

    @property
    def seconds(self):return len(self.scenes)*SCENE_SECONDS
    @property
    def dimensions(self):return (854,480) if self.aspect_ratio=="16:9" else (480,854)
    @property
    def fingerprint(self):
        return json_digest({"profile":PROFILE_VERSION,"owner":self.owner_id,"movie":self.movie_id,
                            "aspect":self.aspect_ratio,"scenes":[vars(s) for s in self.scenes]})
    def chapters(self):
        return [self.scenes[i:i+CHAPTER_SCENES] for i in range(0,len(self.scenes),CHAPTER_SCENES)]

def read_manifest(path:Path)->MoviePlan:
    raw=path.read_bytes()
    if len(raw)>128_000:raise ValueError("movie manifest too large")
    x=json.loads(raw)
    if set(x)!={"owner_id","movie_id","scenes","aspect_ratio"}:raise ValueError("unexpected manifest fields")
    plan=MoviePlan(x["owner_id"],x["movie_id"],tuple(MovieScene(**s) for s in x["scenes"]),x["aspect_ratio"])
    plan.validate()
    return plan

def _run(args,timeout=180):
    return subprocess.run(args,check=True,timeout=timeout,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)

def probe(path:Path):
    return json.loads(_run(["ffprobe","-v","error","-protocol_whitelist","file,pipe","-show_streams","-show_format","-of","json",str(path)],30).stdout)

def _vstream(data):
    return next((s for s in data.get("streams",[]) if s.get("codec_type")=="video"),None)

def _seconds(stream,data):
    d=float(stream.get("duration") or data.get("format",{}).get("duration") or 0)
    if not math.isfinite(d) or d<=0:raise ValueError("invalid duration")
    return d

def check_video_only(path:Path,seconds:int,dimensions:tuple[int,int]):
    data=probe(path);streams=data.get("streams",[])
    if len(streams)!=1:raise ValueError("normalised clip must contain exactly one video stream")
    v=streams[0]
    if v.get("codec_type")!="video" or v.get("codec_name")!="h264" or (v.get("width"),v.get("height"))!=dimensions or v.get("pix_fmt")!="yuv420p" or v.get("r_frame_rate")!="24/1":raise ValueError("invalid video profile")
    if int(v.get("nb_frames") or 0)!=seconds*FPS or abs(_seconds(v,data)-seconds)>0.045:raise ValueError("video frame/duration mismatch")

def check_final(path:Path,seconds:int,dimensions:tuple[int,int],max_output:int):
    size=path.stat().st_size
    if not 12<=size<=max_output:raise ValueError("movie exceeds configured delivery byte limit")
    d=probe(path);v=_vstream(d);a=[s for s in d.get("streams",[]) if s.get("codec_type")=="audio"]
    if len(d.get("streams",[]))!=2 or not v or len(a)!=1:raise ValueError("invalid final streams")
    if v.get("codec_name")!="h264" or (v.get("width"),v.get("height"))!=dimensions or v.get("pix_fmt")!="yuv420p" or v.get("r_frame_rate")!="24/1" or int(v.get("nb_frames") or 0)!=seconds*FPS:raise ValueError("final frame/profile mismatch")
    if a[0].get("codec_name")!="aac" or a[0].get("sample_rate")!=str(RATE) or a[0].get("channels")!=CHANNELS:raise ValueError("final audio profile mismatch")
    vd=_seconds(v,d);ad=_seconds(a[0],d);fd=float(d["format"]["duration"])
    if any(abs(t-seconds)>0.1 for t in [vd,ad,fd]):raise ValueError("final movie duration mismatch")
    return {"size_bytes":size,"duration_seconds":fd,"video_frames":int(v["nb_frames"]),"width":v["width"],"height":v["height"],"fps":FPS,"audio_duration_seconds":ad,"sha256":digest(path)}

def _validate_sources(plan,source_root:Path):
    root=source_root.resolve(strict=True);total=0;paths={}
    for s in plan.scenes:
        path=root/s.filename
        if path.is_symlink() or not path.is_file() or path.resolve().parent!=root:raise ValueError("source missing or outside private source directory")
        size=path.stat().st_size
        if not 12<=size<=MAX_CLIP_BYTES:raise ValueError("source bytes out of bounds")
        total+=size
        if total>MAX_SOURCE_BYTES:raise ValueError("movie source bytes exceed budget")
        with path.open("rb") as f:
            if f.read(8)[4:8]!=b"ftyp":raise ValueError("source is not MP4")
        if digest(path)!=s.sha256:raise ValueError("source checksum mismatch")
        paths[s.index]=path
    return paths,total

def _normalize(source:Path,vpath:Path,apath:Path,scene:MovieScene,dimensions):
    if digest(source)!=scene.sha256:raise ValueError("source changed before normalisation")
    d=probe(source);v=_vstream(d)
    if not v or not 29<=_seconds(v,d)<=32:raise ValueError("scene must be approximately 30 seconds")
    has_audio=scene.preserve_audio and any(s.get("codec_type")=="audio" for s in d.get("streams",[]))
    w,h=dimensions
    cmd=["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-y","-protocol_whitelist","file,pipe","-threads","1","-i",str(source)]
    if not has_audio:cmd+=["-f","lavfi","-i","anullsrc=channel_layout=stereo:sample_rate=48000"]
    # Two independent exact-duration outputs. Avoid accumulating per-scene AAC
    # padding across 120 clips; encode a single final audio stream at the end.
    cmd+=["-filter_threads","1","-map","0:v:0","-an","-vf",
          f"setpts=PTS-STARTPTS,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24,format=yuv420p,tpad=stop_mode=clone:stop_duration=2",
          "-frames:v",str(SCENE_SECONDS*FPS),"-c:v","libx264","-preset","veryfast","-threads","1","-crf","24","-maxrate","2200k","-bufsize","4400k","-video_track_timescale","24000","-movflags","+faststart",str(vpath),
          "-map","0:a:0" if has_audio else "1:a:0","-vn","-af","asetpts=PTS-STARTPTS,aresample=48000:async=1:first_pts=0,apad,atrim=duration=30",
          "-t","30","-ar",str(RATE),"-ac",str(CHANNELS),"-c:a","pcm_s16le","-f","s16le",str(apath)]
    _run(cmd,240)
    if digest(source)!=scene.sha256:raise ValueError("source changed during normalisation")
    check_video_only(vpath,SCENE_SECONDS,dimensions)
    if apath.stat().st_size!=PCM_SCENE_BYTES:raise ValueError("scene PCM sample count mismatch")

def _concat_video(parts:list[Path],target:Path,seconds:int,dimensions):
    listing=target.with_suffix(".txt")
    # Filenames generated by this module only; never concatenate user filenames.
    listing.write_text("".join(f"file '{p.name}'\n" for p in parts),encoding="utf8")
    # Inputs and list share a controlled directory; safe=1 rejects absolute paths.
    _run(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-y","-protocol_whitelist","file,pipe","-f","concat","-safe","1","-i",str(listing),"-map","0:v:0","-an","-c:v","copy","-movflags","+faststart",str(target)],240)
    listing.unlink()
    check_video_only(target,seconds,dimensions)

def _join_pcm(parts,target,expected):
    with target.open("wb") as out:
        for path in parts:
            with path.open("rb") as inp:shutil.copyfileobj(inp,out,1024*1024)
        out.flush();os.fsync(out.fileno())
    if target.stat().st_size!=expected:raise ValueError("joined audio sample count mismatch")

def _checkpoint_ok(root,index,plan,scenes):
    v=root/f"chapter-{index:03}.mp4";a=root/f"chapter-{index:03}.pcm";meta=root/f"chapter-{index:03}.json"
    try:
        m=json.loads(meta.read_text());seconds=len(scenes)*SCENE_SECONDS
        if m["plan"]!=plan.fingerprint or m["chapter"]!=index or m["sources"]!=[s.sha256 for s in scenes] or m["video_sha"]!=digest(v) or m["pcm_sha"]!=digest(a) or a.stat().st_size!=len(scenes)*PCM_SCENE_BYTES:return False
        check_video_only(v,seconds,plan.dimensions);return True
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):return False

def _atomic_json(path,data):
    tmp=path.with_suffix(".tmp")
    with tmp.open("w") as f:json.dump(data,f,sort_keys=True);f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)

@contextmanager
def _exclusive(root):
    with (root/"movie.lock").open("a") as lock:
        try:fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError("movie assembly already running")
        try:yield
        finally:fcntl.flock(lock.fileno(),fcntl.LOCK_UN)

def estimate_scratch_bytes(plan, max_output_bytes=MAX_OUTPUT_BYTES):
    # Chapter aggregate plus final video-only copy, two PCM copies and the
    # delivered MP4 plus bounded per-chapter staging and container overhead.
    # Source objects are separately bounded and already occupy disk at preflight.
    return plan.seconds*660_000+len(plan.scenes)*PCM_SCENE_BYTES*2+max_output_bytes+512*1024**2

def assemble_movie(plan:MoviePlan,source_root:Path,checkpoint_root:Path,*,workers:int=2,max_output_bytes:int=MAX_OUTPUT_BYTES,interrupt_after_chapters:int|None=None,progress=lambda event:None):
    """Strengthened private assembly entry point; returns a local verified output.

    No provider, network, payment or account code. A future durable movie job
    will supply owner-verified scene results and archive final output only after
    storage capacity and delivery are validated separately.
    """
    plan.validate()
    if type(workers) is not int or not 1<=workers<=4:raise ValueError("invalid bounded concurrency")
    if type(max_output_bytes) is not int or not 12<=max_output_bytes<=MAX_OUTPUT_BYTES:raise ValueError("invalid delivery byte limit")
    paths,total_sources=_validate_sources(plan,source_root)
    base=checkpoint_root.resolve();base.mkdir(parents=True,exist_ok=True)
    root=base/plan.fingerprint;root.mkdir(mode=0o700,exist_ok=True)
    if root.is_symlink() or root.resolve().parent!=base:raise ValueError("unsafe checkpoint root")
    # Worst-case intermediate video target ~2.2Mb/s, PCM exact and final output.
    # Explicit budget prevents running a long film on an undersized worker.
    reservation=estimate_scratch_bytes(plan,max_output_bytes)
    if reservation>MAX_SCRATCH_BYTES or shutil.disk_usage(root).free<reservation:raise ValueError("insufficient bounded worker scratch capacity")
    with _exclusive(root):
        return _assemble_locked(plan,root,paths,total_sources,workers,max_output_bytes,interrupt_after_chapters,progress)

def _assemble_locked(plan,root,paths,total_sources,workers,max_output_bytes,interrupt_after_chapters,progress):
    final=root/"movie.mp4";receipt=root/"complete.json"
    if receipt.exists() and final.exists():
        try:
            stored=json.loads(receipt.read_text());actual=check_final(final,plan.seconds,plan.dimensions,max_output_bytes)
            if stored["plan"]==plan.fingerprint and stored["sha256"]==actual["sha256"]:
                return {**actual,"movie_path":str(final),"chapters_reused":len(plan.chapters()),"chapters_rendered":0,"source_bytes":total_sources}
        except (OSError,ValueError,KeyError,subprocess.SubprocessError):pass
    reused=rendered=0
    for index,scenes in enumerate(plan.chapters()):
        if _checkpoint_ok(root,index,plan,scenes):
            reused+=1;progress({"chapter":index+1,"status":"reused"});continue
        # Per-chapter bounded workspace; an interrupted chapter never becomes
        # a checkpoint, while earlier completed chapters remain reusable.
        work=root/f"work-{index:03}"
        if work.exists():shutil.rmtree(work)
        work.mkdir()
        try:
            def task(s):
                v=work/f"video-{s.index:03}.mp4";a=work/f"audio-{s.index:03}.pcm"
                _normalize(paths[s.index],v,a,s,plan.dimensions);return v,a
            with ThreadPoolExecutor(max_workers=workers) as pool:parts=list(pool.map(task,scenes))
            vout=work/"joined.mp4";aout=work/"joined.pcm"
            _concat_video([v for v,a in parts],vout,len(scenes)*SCENE_SECONDS,plan.dimensions)
            _join_pcm([a for v,a in parts],aout,len(scenes)*PCM_SCENE_BYTES)
            v=root/f"chapter-{index:03}.mp4";a=root/f"chapter-{index:03}.pcm"
            os.replace(vout,v);os.replace(aout,a)
            _atomic_json(root/f"chapter-{index:03}.json",{"plan":plan.fingerprint,"chapter":index,"sources":[s.sha256 for s in scenes],"video_sha":digest(v),"pcm_sha":digest(a)})
            rendered+=1;progress({"chapter":index+1,"status":"complete"})
        finally:shutil.rmtree(work,ignore_errors=True)
        if interrupt_after_chapters is not None and rendered>=interrupt_after_chapters:
            raise InterruptedError("synthetic worker interruption after committed checkpoint")
    chapters=len(plan.chapters())
    videos=[root/f"chapter-{i:03}.mp4" for i in range(chapters)]
    audios=[root/f"chapter-{i:03}.pcm" for i in range(chapters)]
    audio=root/"final-audio.pcm";video=root/"final-video.mp4";tmp=root/"movie.partial.mp4"
    try:
        _concat_video(videos,video,plan.seconds,plan.dimensions)
        _join_pcm(audios,audio,len(plan.scenes)*PCM_SCENE_BYTES)
        _run(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-y","-protocol_whitelist","file,pipe","-i",str(video),"-f","s16le","-ar",str(RATE),"-ac",str(CHANNELS),"-i",str(audio),"-map","0:v:0","-map","1:a:0","-c:v","copy","-c:a","aac","-b:a","128k","-threads","1","-t",str(plan.seconds),"-fs",str(max_output_bytes+1),"-movflags","+faststart",str(tmp)],420)
        actual=check_final(tmp,plan.seconds,plan.dimensions,max_output_bytes)
        os.replace(tmp,final);_atomic_json(receipt,{**actual,"plan":plan.fingerprint})
        return {**actual,"movie_path":str(final),"chapters_reused":reused,"chapters_rendered":rendered,"source_bytes":total_sources}
    finally:
        for p in [audio,video,tmp]:p.unlink(missing_ok=True)
