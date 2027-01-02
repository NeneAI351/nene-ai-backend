"""Dedicated last-frame reference worker; no AI/provider calls, no wallet writes."""
from pathlib import Path
import hashlib,os,subprocess,tempfile,uuid,time,json,math
from io import BytesIO
import psycopg
from PIL import Image
import media_storage
MAX_SOURCE=64*1024*1024
MAX_IMAGE=7*1024*1024
LOCK=2041433843

def digest(b):return hashlib.sha256(b).hexdigest()
def uid(v):return str(uuid.UUID(str(v)))
def extract_reference(path,ratio,expected_sha):
    if ratio not in ('16:9','9:16') or not path.is_file() or path.is_symlink() or not 12<=path.stat().st_size<=MAX_SOURCE:raise ValueError('invalid scene source')
    with path.open('rb') as f:
        if f.read(8)[4:8]!=b'ftyp':raise ValueError('scene is not MP4')
        f.seek(0)
        if hashlib.file_digest(f,'sha256').hexdigest()!=expected_sha:raise ValueError('source integrity')
    cmd=['ffprobe','-v','error','-protocol_whitelist','file,pipe','-show_entries','format=duration:stream=codec_type,width,height','-of','json',str(path)]
    info=json.loads(subprocess.run(cmd,check=True,capture_output=True,timeout=20).stdout)
    secs=float(info.get('format',{}).get('duration',0))
    stream=next((v for v in info.get('streams',[]) if v.get('codec_type')=='video'),None)
    if not stream or not 29<=secs<=32 or not 1<=stream['width']<=4096 or not 1<=stream['height']<=4096:raise ValueError('invalid scene video')
    # Fixed exact 16:9 or 9:16 dimensions for provider image-to-video.
    w,h=(864,486) if ratio=='16:9' else (486,864)
    # Seek a little before the end; a frame must actually be decoded.
    cmd=['ffmpeg','-nostdin','-v','error','-protocol_whitelist','file,pipe','-threads','1','-ss',str(max(0,secs-.12)),'-i',str(path),'-frames:v','1','-an','-vf',f'scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1','-c:v','mjpeg','-q:v','2','-f','image2pipe','pipe:1']
    raw=subprocess.run(cmd,check=True,capture_output=True,timeout=45).stdout
    if not 12<=len(raw)<=MAX_IMAGE or raw[:3]!=b'\xff\xd8\xff':raise ValueError('reference output invalid')
    with Image.open(BytesIO(raw)) as im:
        if im.format!='JPEG' or im.size!=(w,h):raise ValueError('reference shape invalid')
        im.verify()
    return raw

def connection():
    url=os.getenv('DATABASE_URL','').strip()
    if not url:raise ValueError('continuity database missing')
    return psycopg.connect(url,autocommit=True,connect_timeout=8,options='-c statement_timeout=15000')
def claim(c):
    token=str(uuid.uuid4())
    with c.transaction(),c.cursor() as q:
        q.execute('SELECT pg_advisory_xact_lock(%s)',(LOCK,))
        q.execute("""UPDATE movie_scene_references SET state=CASE WHEN attempts>=3 THEN 'failed' ELSE 'queued' END,
             token=NULL,lease_until=NULL,updated_at=now() WHERE state='running' AND lease_until<=now()""")
        q.execute("SELECT 1 FROM movie_scene_references WHERE state='running' LIMIT 1")
        if q.fetchone():return None
        q.execute("""WITH next AS(SELECT r.movie_id,r.scene_index FROM movie_scene_references r
          JOIN movie_studio_movies m ON m.id=r.movie_id AND m.user_id=r.owner_id
          JOIN users u ON u.id=r.owner_id
          WHERE r.state='queued' AND r.attempts<3 AND m.status IN ('queued','generating') AND u.status='active'
          ORDER BY r.created_at LIMIT 1 FOR UPDATE OF r SKIP LOCKED)
          UPDATE movie_scene_references r SET state='running',token=%s,lease_until=now()+interval '120 seconds',attempts=attempts+1,updated_at=now()
          FROM next WHERE r.movie_id=next.movie_id AND r.scene_index=next.scene_index
          RETURNING r.movie_id::text,r.owner_id::text,r.scene_index,r.predecessor_id::text,r.asset_id::text,r.attempts""",(token,))
        row=q.fetchone()
        return dict(zip(('movie','owner','index','predecessor','asset','attempt'),row),token=token) if row else None
def renew(c,job):
    with c.transaction(),c.cursor() as q:
        q.execute("""UPDATE movie_scene_references r SET lease_until=now()+interval '120 seconds'
          FROM movie_studio_movies m,users u WHERE m.id=r.movie_id AND m.user_id=r.owner_id AND u.id=r.owner_id
          AND m.status IN ('queued','generating') AND u.status='active' AND r.movie_id=%s AND r.owner_id=%s AND r.scene_index=%s
          AND r.token=%s AND r.state='running' AND r.lease_until>now()""",(job['movie'],job['owner'],job['index'],job['token']))
        return q.rowcount==1
def source(c,job):
    # Predecessor must be the previous exact scene of this movie, not merely
    # an arbitrary successful generation belonging to this user.
    idx=job['index']-1
    with c.cursor() as q:
        q.execute("""SELECT m.input->>'aspect_ratio' AS aspect_ratio,g.result->>'object_key' AS object_key
          FROM movie_scene_references r JOIN movie_studio_movies m ON m.id=r.movie_id AND m.user_id=r.owner_id
          JOIN movie_studio_chapters c ON c.movie_id=m.id AND c.user_id=m.user_id AND c.chapter_index=%s
          JOIN story_scenes s ON s.story_id=c.story_id AND s.user_id=c.user_id AND s.scene_index=%s
          JOIN generations g ON g.id=s.generation_id AND g.user_id=s.user_id
          JOIN users u ON u.id=m.user_id
          WHERE r.movie_id=%s AND r.owner_id=%s AND r.scene_index=%s AND r.predecessor_id=g.id
          AND r.predecessor_id=%s AND r.state='running' AND r.token=%s AND r.lease_until>now()
          AND g.status='succeeded' AND m.status IN ('queued','generating') AND u.status='active'""",
          (idx//10,idx%10,job['movie'],job['owner'],job['index'],job['predecessor'],job['token']))
        row=q.fetchone()
    key=f"generations/{uid(job['predecessor'])}/video.mp4"
    if not row or row[0] not in ('16:9','9:16') or row[1]!=key:raise ValueError('predecessor ownership invalid')
    return row[0],key
def fetch_video(client,bucket,key,target,heartbeat):
    meta=client.head_object(Bucket=bucket,Key=key)
    size=meta['ContentLength'];expected=meta.get('Metadata',{}).get('sha256','')
    if type(size)is not int or not 12<=size<=MAX_SOURCE or len(expected)!=64 or meta.get('Metadata',{}).get('generation-id')!=key.split('/')[1]:raise ValueError('source metadata invalid')
    total=0;h=hashlib.sha256()
    r=client.get_object(Bucket=bucket,Key=key)
    if r['ContentLength']!=size:raise ValueError('source length changed')
    with r['Body'] as body,target.open('xb') as f:
        while True:
            if not heartbeat():raise InterruptedError('reference lease lost')
            b=body.read(256*1024)
            if not b:break
            total+=len(b)
            if total>size:raise ValueError('source exceeds verified bytes')
            h.update(b);f.write(b)
    if total!=size or h.hexdigest()!=expected:raise ValueError('source hash mismatch')
    return expected
def publish(c,job,data,source_sha,client,bucket):
    owner,asset=uid(job['owner']),uid(job['asset'])
    key=f'source-images/{owner}/{asset}.jpg';frame_sha=digest(data)
    with c.transaction(),c.cursor() as q:
        # Match existing account deletion lock: no write after owner erasure.
        q.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))",("account-lifecycle:"+owner,))
        q.execute("""SELECT 1 FROM movie_scene_references r JOIN movie_studio_movies m ON m.id=r.movie_id AND m.user_id=r.owner_id
          JOIN users u ON u.id=r.owner_id WHERE r.movie_id=%s AND r.owner_id=%s AND r.scene_index=%s AND r.asset_id=%s
          AND r.predecessor_id=%s AND r.state='running' AND r.token=%s AND r.lease_until>now()
          AND m.status IN ('queued','generating') AND u.status='active' FOR UPDATE OF r""",
          (job['movie'],owner,job['index'],asset,job['predecessor'],job['token']))
        if not q.fetchone():return False
        # Deterministic retry key. Existing identical bytes replay without overwrite.
        from botocore.exceptions import ClientError
        try:r=client.get_object(Bucket=bucket,Key=key)
        except ClientError as e:
            if str(e.response.get('Error',{}).get('Code')) not in ('404','NoSuchKey','NotFound'):raise
            client.put_object(Bucket=bucket,Key=key,Body=data,ContentLength=len(data),ContentType='image/jpeg',CacheControl='private, no-store',Metadata={'owner-id':owner,'asset-id':asset,'sha256':frame_sha})
            r=client.get_object(Bucket=bucket,Key=key)
        with r['Body'] as body:actual=body.read(MAX_IMAGE+1)
        if actual!=data:raise ValueError('reference stored bytes mismatch')
        q.execute("""INSERT INTO media_assets(id,user_id,asset_type,object_key,content_type,size_bytes)
          VALUES(%s,%s,'source_image',%s,'image/jpeg',%s) ON CONFLICT(id) DO NOTHING""",(asset,owner,key,len(data)))
        q.execute("SELECT object_key,size_bytes FROM media_assets WHERE id=%s AND user_id=%s AND deleted_at IS NULL",(asset,owner))
        if q.fetchone()!=(key,len(data)):raise ValueError('reference asset ownership mismatch')
        q.execute("""UPDATE movie_scene_references SET state='ready',token=NULL,lease_until=NULL,source_sha256=%s,frame_sha256=%s,updated_at=now()
          WHERE movie_id=%s AND owner_id=%s AND scene_index=%s AND token=%s AND state='running'""",
          (source_sha,frame_sha,job['movie'],owner,job['index'],job['token']))
        return q.rowcount==1
def fail(c,job):
    with c.transaction(),c.cursor() as q:
        q.execute("""UPDATE movie_scene_references SET state=CASE WHEN attempts>=3 THEN 'failed' ELSE 'queued' END,
          token=NULL,lease_until=NULL,updated_at=now() WHERE movie_id=%s AND owner_id=%s AND scene_index=%s AND token=%s AND state='running'""",
          (job['movie'],job['owner'],job['index'],job['token']))
def run_one():
    if os.getenv('NENE_MOVIE_CONTINUITY_REFERENCE_WORKER_ENABLED')!='1':return 'disabled'
    with connection() as c:job=claim(c)
    if not job:return 'idle'
    last=0;lost=False
    def heartbeat():
        nonlocal last,lost
        if lost:return False
        if time.monotonic()-last<10:return True
        with connection() as c:lost=not renew(c,job)
        last=time.monotonic();return not lost
    try:
        with connection() as c:ratio,key=source(c,job)
        cfg=media_storage._storage_config();client=media_storage._client()
        with tempfile.TemporaryDirectory(prefix='movie-ref-') as d:
            path=Path(d)/'source.mp4';sha=fetch_video(client,cfg['bucket'],key,path,heartbeat)
            raw=extract_reference(path,ratio,sha)
        if not heartbeat():return 'lost'
        with connection() as c:return 'ready' if publish(c,job,raw,sha,client,cfg['bucket']) else 'lost'
    except Exception:
        if not lost:
            with connection() as c:fail(c,job)
        return 'retry'
if __name__=='__main__':
    if os.getenv('NENE_MOVIE_CONTINUITY_REFERENCE_WORKER_ENABLED')!='1':raise SystemExit('Continuity worker disabled')
    while True:
        # Never emit user/credential/provider data in logs.
        print('Movie reference worker:',run_one(),flush=True)
        time.sleep(5)
