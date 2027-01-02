"""One synthetic full-hour low-scratch verification. No private users, DB, or providers."""
from pathlib import Path
from render import Workflows,Retry,TaskContext
from movie_assembly import MoviePlan,MovieScene,digest
from movie_assembly_2g import render_chapter,final_stream,MIN_FREE,aggregate_check
from movie_remote_checkpoints_2g import commit_chapter,restore_file
import json,shutil,subprocess,tempfile,time,hashlib,uuid

app=Workflows(default_retry=Retry(max_retries=0,wait_duration_ms=1000),default_plan="2c-4g",default_timeout=1800)
class SyntheticBlobStore:
    """Only a diagnostic stand-in; no remote creds or user data."""
    def __init__(self,root):self.root=root;root.mkdir()
    def put_chunk(self,key,data,h):
        if hashlib.sha256(data).hexdigest()!=h:raise ValueError("Bad checkpoint")
        path=self.root/h
        if path.exists():
            if path.read_bytes()!=data:raise ValueError("Mismatch")
        else:path.write_bytes(data)
    def get_chunk(self,key):return (self.root/key[-64:]).read_bytes()

def run_trial(count=120):
    if count not in (10,120):raise ValueError("Bad diagnostic count")
    start=time.monotonic()
    with tempfile.TemporaryDirectory(prefix="nene-lowdisk-test-") as tmp:
        root=Path(tmp);start_free=shutil.disk_usage(root).free
        if start_free<MIN_FREE:raise ValueError("Too little scratch")
        print(json.dumps({"scratch_initial_bytes":start_free,"scenes":count}),flush=True)
        templates=[]
        for i in range(3):
            p=root/f"source-{i}.mp4"
            # Moving diagnostic patterns, not AI generation or user media.
            subprocess.run(["ffmpeg","-nostdin","-v","error","-y","-f","lavfi","-i",f"testsrc2=s=320x180:r=12:d=30","-f","lavfi","-i",f"sine=frequency={420+i*90}:sample_rate=48000:duration=30","-vf",f"hue=h={i*45}","-map","0:v:0","-map","1:a:0","-c:v","libx264","-preset","ultrafast","-threads","1","-c:a","aac","-ac","2","-movflags","+faststart",str(p)],check=True,timeout=90,capture_output=True)
            templates.append(p)
        scenes=tuple(MovieScene(i,str(uuid.uuid5(uuid.NAMESPACE_DNS,f"nene-lowdisk-{i}")),f"scene-{i:03}.mp4",digest(templates[i%3])) for i in range(count))
        owner=str(uuid.uuid4());movie=str(uuid.uuid4());plan=MoviePlan(owner,movie,scenes)
        job={"owner_id":owner,"movie_id":movie,"fingerprint":plan.fingerprint}
        store=SyntheticBlobStore(root/"checkpoint-blobs")
        committed={};lowest=start_free
        def live():return time.monotonic()-start<1700
        def fetch(scene,target,max_bytes,hb):
            if not hb():raise InterruptedError("Timed out")
            src=templates[scene.index%3]
            if src.stat().st_size>max_bytes:raise ValueError("Source too large")
            shutil.copyfile(src,target)
        def record(index,manifest):
            if index in committed and committed[index]!=manifest:return False
            committed[index]=manifest;return True
        for i in range(len(plan.chapters())):
            d=root/f"chapter-{i}"
            receipt=render_chapter(plan,i,d,fetch,live)
            commit_chapter(job,plan,i,receipt,d,store,record,live)
            shutil.rmtree(d)
            lowest=min(lowest,shutil.disk_usage(root).free)
            print(json.dumps({"chapters_committed":i+1,"total":len(plan.chapters()),"elapsed_seconds":round(time.monotonic()-start,2),"scratch_free":lowest}),flush=True)
        receipts=[committed[i]["receipt"] for i in range(len(committed))]
        def restore(i,kind,path,expected_bytes,expected_sha,hb):
            return restore_file(job,i,kind,path,committed[i],store,expected_bytes,expected_sha,hb)
        estimated=aggregate_check(plan,receipts)
        final=final_stream(plan,receipts,root/"final",restore,live,timeout=max(1,min(1200,1700-(time.monotonic()-start))))
        assert abs(final["duration_seconds"]-count*30)<.1 and final["video_frames"]==count*720
        assert len(committed)==count//10
        result={k:v for k,v in final.items() if k!="movie_path"}
        result.update({"elapsed_seconds":round(time.monotonic()-start,2),"source_count":count,"chapters":len(committed),"scratch_initial_bytes":start_free,"scratch_free_after_chapters_min":lowest,"aggregate_cap_estimate":estimated,"checkpoint_integrity_verified":True,"diagnostic_simulated_remote_storage":True,"provider_calls":0,"user_credits_spent":0})
        print(json.dumps(result),flush=True);return result

@app.task(name="movie_hour_diagnostic",retry=Retry(max_retries=0,wait_duration_ms=1000),timeout_seconds=1800,plan="2c-4g")
def movie_hour_diagnostic(ctx:TaskContext)->dict:return run_trial(120)

from reference_frame import extract_reference
def run_reference_trial():
    start=time.monotonic()
    with tempfile.TemporaryDirectory(prefix="movie-continuity-check-") as d:
        root=Path(d);srcs=[];digests=[]
        for i,c in enumerate(("red","blue","green")):
            src=root/f"synthetic-{i}.mp4"
            subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i",f"color=c={c}:s=320x180:r=24:d=30","-c:v","libx264","-threads","1","-an","-y",str(src)],check=True,timeout=60,capture_output=True)
            srcs.append(src);digests.append(digest(src))
        refs={}
        for i in range(119):
            if time.monotonic()-start>500:raise TimeoutError("Reference diagnostic time bound")
            j=i%3;ratio="16:9" if i%2==0 else "9:16"
            raw=extract_reference(srcs[j],ratio,digests[j]);h=hashlib.sha256(raw).hexdigest()
            key=(j,ratio)
            if key in refs and refs[key]!=h:raise ValueError("Reference replay not deterministic")
            refs[key]=h
        return {"scene_references_verified":119,"unique_fixture_profiles":len(refs),"deterministic_replay":True,"elapsed_seconds":round(time.monotonic()-start,2),"provider_calls":0,"user_credits_spent":0,"synthetic_only":True}

@app.task(name="movie_continuity_diagnostic",retry=Retry(max_retries=0,wait_duration_ms=1000),timeout_seconds=600,plan="2c-4g")
def movie_continuity_diagnostic(ctx:TaskContext)->dict:return run_reference_trial()

if __name__=="__main__":app.start()
