"""On-demand worker runtime for a 2 GiB Render ephemeral disk."""
import os,tempfile,time,uuid,shutil,subprocess,threading
from pathlib import Path
import movie_assembly_queue as queue
import movie_assembly_2g as low
from movie_remote_checkpoints_2g import commit_chapter,restore_file
from movie_workflow_runtime import guarded_ffmpeg,WORK_BUDGET,HEARTBEAT_SECONDS

def execute_2g(movie_id,adapter,*,scratch=None,dispatch_id=None):
    if os.environ.get('MOVIE_WORKFLOW_ENABLED')!='1':return {'state':'disabled'}
    movie_id=str(uuid.UUID(movie_id));scratch=scratch or tempfile.gettempdir()
    if shutil.disk_usage(scratch).free<low.MIN_FREE:return {'state':'insufficient_scratch'}
    with adapter.connection() as conn:job=queue.claim(conn,movie_id,dispatch_id=dispatch_id)
    if not job:return {'state':'not_claimed'}
    deadline=time.monotonic()+WORK_BUDGET;last=0;lost=False;lease_lock=threading.Lock()
    def heartbeat():
        nonlocal lost,last
        with lease_lock:
            if lost or time.monotonic()>=deadline:return False
            if time.monotonic()-last<HEARTBEAT_SECONDS:return True
            try:
                with adapter.connection() as conn:ok=queue.renew(conn,job)
            except Exception:ok=False
            lost=not ok;last=time.monotonic();return ok
    def commit(index,m):
        if not heartbeat():return False
        with adapter.connection() as conn:return queue.checkpoint_commit(conn,job,index,m)
    def finish(**kw):
        with adapter.connection() as conn:return queue.finish(conn,job,**kw)
    def fetch(scene,target,max_bytes,hb):return adapter.fetch_source(job,scene,target,max_bytes,hb)
    try:
        plan=adapter.plan(job,heartbeat);plan.validate()
        if plan.owner_id!=str(job['owner_id']) or plan.movie_id!=str(job['movie_id']) or [x.generation_id for x in plan.scenes]!=[x['generation_id'] for x in job['manifest']]:raise ValueError('invalid plan owner/order')
        with adapter.connection() as conn:checkpoints=queue.checkpoint_list(conn,job)
        if any(type(i) is not int or not 0<=i<len(plan.chapters()) for i in checkpoints):raise ValueError('invalid checkpoint index')
        with tempfile.TemporaryDirectory(prefix='movie-2g-',dir=scratch) as folder,guarded_ffmpeg(heartbeat):
            root=Path(folder)
            # Each completed chapter is committed before deleting local files.
            total_sources=0;total_video=0
            import math
            final_audio_allowance=math.ceil(plan.seconds*16000*1.05)+32*low.MiB
            for i in range(len(plan.chapters())):
                if not heartbeat():raise InterruptedError('lease lost')
                if i in checkpoints:
                    low.validate_receipt(plan,i,checkpoints[i]['receipt'])
                    total_sources+=checkpoints[i]['receipt']['source_bytes'];total_video+=checkpoints[i]['receipt']['video']['bytes']
                    if total_sources>low.core.MAX_SOURCE_BYTES or total_video+final_audio_allowance>low.MAX_FINAL:raise ValueError('aggregate budget exceeded')
                    continue
                path=root/f'chapter-{i}'
                receipt=low.render_chapter(plan,i,path,fetch,heartbeat)
                total_sources+=receipt['source_bytes'];total_video+=receipt['video']['bytes']
                if total_sources>low.core.MAX_SOURCE_BYTES or total_video+final_audio_allowance>low.MAX_FINAL:raise ValueError('aggregate budget exceeded')
                checkpoints[i]=commit_chapter(job,plan,i,receipt,path,adapter.blobs,commit,heartbeat)
                shutil.rmtree(path)
            receipts=[checkpoints[i]['receipt'] for i in range(len(plan.chapters()))]
            def fetch_checkpoint(i,kind,path,n,h,check):
                return restore_file(job,i,kind,path,checkpoints[i],adapter.blobs,n,h,check)
            # Main heartbeat controls both feed threads. Remaining work deadline
            # never extends beyond platform attempt timeout.
            metadata=low.final_stream(plan,receipts,root/'output',fetch_checkpoint,heartbeat,timeout=max(1,min(1200,deadline-time.monotonic())))
            if not heartbeat():raise InterruptedError('lease lost')
            output=adapter.publish(job,metadata,heartbeat)
            if not heartbeat():raise InterruptedError('lease lost')
            return {'state':finish(result=output) or 'lease_lost'}
    except (InterruptedError,TimeoutError,subprocess.TimeoutExpired,OSError,subprocess.CalledProcessError):
        return {'state':'lease_lost' if lost else finish(retry=True) or 'lease_lost'}
    except ValueError:return {'state':finish(retry=False) or 'lease_lost'}
