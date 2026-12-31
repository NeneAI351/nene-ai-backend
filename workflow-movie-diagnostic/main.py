"""Isolated synthetic Movie Studio assembly benchmark, no user data/network/provider."""
from pathlib import Path
import concurrent.futures, hashlib, json, shutil, subprocess, tempfile, time, uuid
from render import Workflows, Retry, TaskContext
from movie_assembly import MoviePlan, MovieScene, assemble_movie, digest, estimate_scratch_bytes

app = Workflows(default_retry=Retry(max_retries=0, wait_duration_ms=1000, backoff_scaling=1.0), default_timeout=1800, default_plan="2c-4g")

def run_diagnostic(scene_count=120):
    if scene_count not in (10,120): raise ValueError("invalid diagnostic size")
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="nene-movie-diagnostic-") as tmp:
        base = Path(tmp)
        sources = base / "sources"; sources.mkdir()
        checkpoints = base / "checkpoints"
        initial_free = shutil.disk_usage(base).free
        def make(i):
            r,g,b=40+(i%5)*43,40+(i//5%5)*43,40+(i//25%5)*43
            path=sources/f"scene-{i:03}.mp4"
            duration=29.75 if i%20==0 else 30.25 if i%20==1 else 30
            cmd=["ffmpeg","-v","error","-nostdin","-y","-f","lavfi","-i",f"color=c=0x{r:02x}{g:02x}{b:02x}:s=320x180:r=12:d={duration}"]
            if i%10==0: cmd += ["-f","lavfi","-i","sine=frequency=700:sample_rate=48000:duration=2","-map","0:v:0","-map","1:a:0","-c:a","aac","-ac","2"]
            else: cmd += ["-map","0:v:0","-an"]
            cmd += ["-c:v","libx264","-preset","ultrafast","-threads","1","-pix_fmt","yuv420p","-movflags","+faststart",str(path)]
            subprocess.run(cmd,check=True,timeout=90,capture_output=True)
            return MovieScene(i,str(uuid.uuid5(uuid.NAMESPACE_URL,f"nene-smoke-scene-{i}")),path.name,digest(path),preserve_audio=i!=0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            scenes=tuple(pool.map(make,range(scene_count)))
        plan=MoviePlan(str(uuid.uuid4()),str(uuid.uuid4()),scenes)
        print(json.dumps({"source_clips":scene_count,"scratch_required":estimate_scratch_bytes(plan,1024**3),"scratch_available":initial_free}),flush=True)
        def progress(event): print(json.dumps(event),flush=True)
        try:
            assemble_movie(plan,sources,checkpoints,workers=2,interrupt_after_chapters=1,progress=progress)
        except InterruptedError: pass
        else: raise AssertionError("checkpoint interruption not exercised")
        result=assemble_movie(plan,sources,checkpoints,workers=2,progress=progress)
        replay=assemble_movie(plan,sources,checkpoints,workers=1)
        assert result["chapters_reused"]==1 and result["chapters_rendered"]==scene_count//10-1
        assert result["duration_seconds"]==scene_count*30 and result["video_frames"]==scene_count*720
        assert replay["chapters_rendered"]==0 and replay["sha256"]==result["sha256"]
        out={k:v for k,v in result.items() if k!="movie_path"}
        out.update({"elapsed_seconds":round(time.monotonic()-started,2),"source_count":scene_count,"scratch_initial_bytes":initial_free,"checkpoint_resume":True,"replay_no_render":True,"provider_calls":0,"user_credits_spent":0})
        print(json.dumps(out),flush=True)
        return out

@app.task(name="movie_hour_diagnostic",timeout_seconds=1800,plan="2c-4g",retry=Retry(max_retries=0,wait_duration_ms=1000,backoff_scaling=1.0))
def movie_hour_diagnostic(ctx:TaskContext)->dict:
    return run_diagnostic(120)

if __name__=="__main__":
    app.start()
