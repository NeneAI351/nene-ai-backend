"""Workflow-only adapter. Never given user paths or arbitrary URLs."""
from pathlib import Path
import json, hashlib, os
from contextlib import contextmanager
import psycopg
from movie_assembly import MoviePlan,MovieScene,MAX_SOURCE_BYTES,MAX_CLIP_BYTES
from movie_storage_s3 import private_storage, uid, hexhash
from movie_assembly_queue import fingerprint

class MovieWorkflowAdapter:
    def __init__(self,blobs=None,connection_factory=None):
        self.blobs=blobs if blobs is not None else private_storage()
        self._connection_factory=connection_factory
        self.sources={}
        self.source_job=None
        if blobs is None:self.blobs.write_guard=self.owner_write_guard
    def connection(self):
        if self._connection_factory:return self._connection_factory()
        url=os.getenv("DATABASE_URL","").strip()
        if not url:raise ValueError("Movie DB unavailable")
        return psycopg.connect(url,autocommit=True,connect_timeout=8,options="-c statement_timeout=15000")
    @contextmanager
    def owner_write_guard(self,owner):
        owner=uid(owner)
        # Match the existing account deletion exclusive lifecycle lock. Each
        # bounded chunk write completes or is refused before deletion can purge it.
        with self.connection() as conn, conn.transaction(),conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))",("account-lifecycle:"+owner,))
            cur.execute("SELECT status FROM users WHERE id=%s",(owner,))
            row=cur.fetchone()
            if not row or row[0]!="active":raise InterruptedError("Account is being deleted")
            if not self.source_job or self.source_job[0]!=owner:raise PermissionError("Invalid writer owner")
            cur.execute("SELECT 1 FROM movie_assembly_jobs WHERE movie_id=%s AND owner_id=%s AND source_fingerprint=%s AND token=%s AND state='running' AND NOT cancelled AND lease_until>now()", (self.source_job[1],owner,self.source_job[2],self.source_job[3]))
            if not cur.fetchone():raise InterruptedError("Lost movie lease")
            yield
    def plan(self,job,heartbeat):
        owner,movie=uid(job["owner_id"]),uid(job["movie_id"])
        source=job["manifest"]
        if fingerprint(source)!=hexhash(job["fingerprint"]):raise ValueError("Invalid input manifest")
        with self.connection() as conn,conn.cursor() as cur:
            cur.execute("""SELECT m.input->>'aspect_ratio',m.minutes
            FROM movie_studio_movies m JOIN users u ON u.id=m.user_id
            JOIN movie_assembly_jobs j ON j.movie_id=m.id AND j.owner_id=m.user_id
            WHERE m.id=%s AND m.user_id=%s AND u.status='active' AND m.status IN ('ready_for_assembly','assembling')
            AND j.state='running' AND NOT j.cancelled AND j.token=%s AND j.lease_until>now()
            AND j.source_fingerprint=%s AND j.source_manifest=m.source_manifest""",(movie,owner,uid(job["token"]),job["fingerprint"]))
            row=cur.fetchone()
            if not row or row[1]*2!=len(source) or row[0] not in ("16:9","9:16"):raise ValueError("Movie is not active")
            ratio=row[0]
            # Revalidate each source in one bounded DB statement. Exact story,
            # scene and generation ownership plus successful private output.
            cur.execute("""SELECT a.ord, x.generation_id::text, g.result->>'object_key',
             COALESCE(s.result_object_key,g.result->>'object_key')
             FROM jsonb_array_elements(%s::jsonb) WITH ORDINALITY AS a(value,ord) CROSS JOIN LATERAL jsonb_to_record(a.value) AS x(story_id uuid,scene_index int,generation_id uuid,result_storage_key text)
             JOIN story_scenes s ON s.story_id=x.story_id AND s.scene_index=x.scene_index AND s.user_id=%s AND s.generation_id=x.generation_id AND s.duration_seconds=30
             JOIN story_projects st ON st.id=s.story_id AND st.user_id=s.user_id
             JOIN movie_studio_chapters c ON c.story_id=st.id AND c.movie_id=%s AND c.user_id=s.user_id
             JOIN generations g ON g.id=s.generation_id AND g.user_id=s.user_id AND g.status='succeeded'
             ORDER BY a.ord""",(json.dumps(source),owner,movie))
            rows=cur.fetchall()
        if len(rows)!=len(source):raise ValueError("Unverified source")
        self.sources={};self.source_job=(owner,movie,job["fingerprint"],uid(job["token"]))
        total=0;scenes=[]
        for i,(ordinal,gid,key,scene_key) in enumerate(rows):
            if not heartbeat():raise InterruptedError("Lost movie lease")
            expected=f"generations/{uid(gid)}/video.mp4"
            if ordinal!=i+1 or gid!=source[i]["generation_id"] or key!=expected or scene_key!=expected or source[i]["result_storage_key"]!=expected:raise ValueError("Invalid source ownership")
            head=self.blobs.client.head_object(Bucket=self.blobs.bucket,Key=key)
            size=head["ContentLength"]
            if type(size) is not int or not 12<=size<=MAX_CLIP_BYTES:raise ValueError("Invalid source size")
            total+=size
            if total>MAX_SOURCE_BYTES:raise ValueError("Total source size exceeded")
            h=hexhash(head.get("Metadata",{}).get("sha256"))
            if head.get("Metadata",{}).get("generation-id")!=gid:raise ValueError("Invalid source metadata")
            self.sources[gid]=(key,size,h)
            scenes.append(MovieScene(i,gid,f"scene-{i:03}.mp4",h,preserve_audio=True))
        plan=MoviePlan(owner,movie,tuple(scenes),ratio);plan.validate();return plan
    def fetch_source(self,job,scene,target,max_bytes,heartbeat):
        if self.source_job!=(uid(job["owner_id"]),uid(job["movie_id"]),job["fingerprint"],uid(job["token"])):raise ValueError("Movie source not authorized")
        key,size,h=self.sources[scene.generation_id]
        if target.name!=scene.filename or target.exists() or target.is_symlink() or size>max_bytes or scene.sha256!=h:raise ValueError("Invalid source target")
        temp=target.with_suffix(".partial")
        try:
            r=self.blobs.client.get_object(Bucket=self.blobs.bucket,Key=key)
            if r["ContentLength"]!=size:raise ValueError("Source size changed")
            total=0;digest=hashlib.sha256()
            with r["Body"] as body,temp.open("xb") as f:
                while True:
                    if not heartbeat():raise InterruptedError("Lost movie lease")
                    data=body.read(256*1024)
                    if not data:break
                    total+=len(data)
                    if total>size or total>max_bytes:raise ValueError("Source exceeds verified size")
                    digest.update(data);f.write(data)
                f.flush();os.fsync(f.fileno())
            if total!=size or digest.hexdigest()!=h:raise ValueError("Source content mismatch")
            with temp.open("rb") as f:
                if f.read(8)[4:8]!=b"ftyp":raise ValueError("Source is not MP4")
            if not heartbeat():raise InterruptedError("Lost movie lease")
            os.replace(temp,target)
        finally:temp.unlink(missing_ok=True)
    def publish(self,job,metadata,heartbeat):
        return self.blobs.publish(job,metadata,heartbeat)

def make_adapter():return MovieWorkflowAdapter()
