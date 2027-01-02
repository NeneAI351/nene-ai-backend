"""Single on-demand Render task, no production wiring by default.

Trusted adapter contract: connection() -> DB context manager (sync autocommit),
blobs (put_chunk/get_chunk), stage(job, source_directory, heartbeat)->MoviePlan,
publish(job, plan, final_metadata, heartbeat)->private final result manifest.
Each adapter operation must be bounded and co-operatively honor heartbeat.
"""
from contextlib import contextmanager
from pathlib import Path
import os,shutil,subprocess,tempfile,time,uuid,threading,signal
import movie_assembly as engine
import movie_assembly_queue as queue
from movie_remote_checkpoints import upload_checkpoint,restore_checkpoint

TIMEOUT_SECONDS=3600
WORK_BUDGET=3450
MIN_DISK_BYTES=8*1024**3
HEARTBEAT_SECONDS=15

class LeaseLost(InterruptedError):pass
class TaskDeadline(TimeoutError):pass

@contextmanager
def guarded_ffmpeg(check):
    """Guard subprocesses on lease and task deadline, without touching existing engine/worker source."""
    original=engine._run
    def run(args,timeout=180):
        with subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True) as proc:
            deadline=time.monotonic()+timeout
            try:
                while True:
                    if not check():raise LeaseLost('job lease lost')
                    if time.monotonic()>=deadline:raise subprocess.TimeoutExpired(args,timeout)
                    try:out,err=proc.communicate(timeout=min(2,max(.01,deadline-time.monotonic())))
                    except subprocess.TimeoutExpired:continue
                    if proc.returncode:raise subprocess.CalledProcessError(proc.returncode,args,out,err)
                    return subprocess.CompletedProcess(args,proc.returncode,out,err)
            finally:
                if proc.poll() is None:
                    try:os.killpg(proc.pid,signal.SIGTERM)
                    except ProcessLookupError:pass
                    try:proc.wait(3)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid,signal.SIGKILL);proc.wait(3)
    engine._run=run
    try:yield
    finally:engine._run=original

def execute(movie_id,adapter,*,scratch=None):
    if os.environ.get('MOVIE_WORKFLOW_ENABLED')!='1':
        return {'state':'disabled'}
    movie_id=str(uuid.UUID(movie_id))
    if shutil.disk_usage(scratch or tempfile.gettempdir()).free<MIN_DISK_BYTES:
        return {'state':'insufficient_scratch'}
    with adapter.connection() as conn:job=queue.claim(conn,movie_id)
    if not job:return {'state':'not_claimed'}
    started=time.monotonic();deadline=started+WORK_BUDGET;last=0
    failed=False
    def heartbeat():
        nonlocal last,failed
        if failed or time.monotonic()>=deadline:return False
        if time.monotonic()-last<HEARTBEAT_SECONDS:return True
        try:
            with adapter.connection() as conn:ok=queue.renew(conn,job)
        except Exception:ok=False
        last=time.monotonic();failed=not ok
        return ok
    def commit(index,manifest):
        if not heartbeat():return False
        with adapter.connection() as conn:return queue.checkpoint_commit(conn,job,index,manifest)
    def finish(**kwargs):
        with adapter.connection() as conn:return queue.finish(conn,job,**kwargs)
    try:
        with tempfile.TemporaryDirectory(prefix='nene-movie-',dir=scratch) as folder:
            root=Path(folder);src=root/'sources';src.mkdir(mode=0o700)
            if not heartbeat():raise LeaseLost()
            plan=adapter.stage(job,src,heartbeat)
            plan.validate()
            if plan.owner_id!=str(job['owner_id']) or plan.movie_id!=str(job['movie_id']) or len(plan.scenes)!=len(job['manifest']):raise ValueError('invalid staged plan identity')
            for scene,spec in zip(plan.scenes,job['manifest']):
                if scene.generation_id!=spec['generation_id']:raise ValueError('incorrect staged source order')
            if engine.estimate_scratch_bytes(plan)>shutil.disk_usage(root).free:raise ValueError('insufficient scratch')
            base=root/'checkpoints';base.mkdir(mode=0o700)
            chapter_root=base/plan.fingerprint
            with adapter.connection() as conn:committed=queue.checkpoint_list(conn,job)
            with guarded_ffmpeg(heartbeat):
                for i,manifest in committed.items():
                    if not 0<=i<len(plan.chapters()):raise ValueError('invalid persisted chapter index')
                    restore_checkpoint(job,plan,i,chapter_root,adapter.blobs,manifest,heartbeat)
                def progress(event):
                    if not heartbeat():raise LeaseLost()
                    if event['status']=='complete':
                        upload_checkpoint(job,plan,event['chapter']-1,chapter_root,adapter.blobs,commit,heartbeat)
                final=engine.assemble_movie(plan,src,base,workers=1,progress=progress)
                if not heartbeat():raise LeaseLost()
                output=adapter.publish(job,plan,final,heartbeat)
                if not heartbeat():raise LeaseLost()
            status=finish(result=output)
            return {'state':status or 'lease_lost'}
    except (InterruptedError,subprocess.TimeoutExpired,TimeoutError):
        if failed:return {'state':'lease_lost'}
        # Deadline/cancellation/backoff: fenced finish may return cancelled.
        return {'state':finish(retry=True) or 'lease_lost'}
    except (OSError,subprocess.CalledProcessError):
        return {'state':finish(retry=True) or 'lease_lost'}
    except ValueError:
        return {'state':finish(retry=False) or 'lease_lost'}
