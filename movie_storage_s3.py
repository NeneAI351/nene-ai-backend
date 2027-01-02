"""Private bounded Movie Studio storage; no changes to existing media paths."""
from __future__ import annotations
import hashlib, re, uuid, math
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlparse
from botocore.exceptions import ClientError

PART=8*1024*1024
CAP=1024**3
HASH=re.compile(r"^[a-f0-9]{64}$")
UUID=r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CHECKPOINT=re.compile(rf"^movie-checkpoints/{UUID}/{UUID}/[0-9a-f]{{64}}/(?:lowdisk-v2/)?chapter-\d{{3}}/(?:video|audio|mp4|pcm|json)/\d{{3}}-([0-9a-f]{{64}})$")
OUTPUT=re.compile(rf"^movie-studio/{UUID}/{UUID}/[0-9a-f]{{64}}/{UUID}/[0-9a-f]{{64}}/chunk-\d{{3}}\.bin$")

def sha(data):return hashlib.sha256(data).hexdigest()
def uid(v):
    s=str(v)
    if str(uuid.UUID(s))!=s:raise ValueError("Noncanonical ID")
    return s
def hexhash(value):
    if not isinstance(value,str) or not HASH.fullmatch(value):raise ValueError("Invalid checksum")
    return value
def output_prefix(owner,movie,fingerprint,attempt,full_sha):
    return f"movie-studio/{uid(owner)}/{uid(movie)}/{hexhash(fingerprint)}/{uid(attempt)}/{hexhash(full_sha)}"
def verify_manifest(m,owner,movie):
    if not isinstance(m,dict) or m.get("version")!=1 or m.get("owner_id")!=uid(owner) or m.get("movie_id")!=uid(movie):
        raise PermissionError("Movie not available")
    prefix=output_prefix(owner,movie,m["source_fingerprint"],m["attempt"],m["sha256"])
    size=m["size_bytes"]; parts=m["chunks"]
    if type(size) is not int or not 12<=size<=CAP or not isinstance(parts,list) or not 1<=len(parts)<=128:
        raise ValueError("Invalid movie size")
    offset=0
    for i,p in enumerate(parts):
        n=p["length"]
        if p["index"]!=i or p["offset"]!=offset or type(n) is not int or n!=min(PART,size-offset) or p["key"]!=f"{prefix}/chunk-{i:03}.bin":
            raise ValueError("Invalid movie chunk")
        hexhash(p["sha256"]);offset+=n
    if offset!=size:raise ValueError("Incomplete movie")
    seconds=m.get("duration_seconds");frames=m.get("video_frames")
    if not isinstance(seconds,(int,float)) or not math.isfinite(seconds) or seconds not in (300,600,900,1800,3600) or frames!=int(seconds)*24:
        raise ValueError("Invalid movie profile")
    return m

class PrivateMovieStorage:
    def __init__(self,client,bucket,endpoint):
        self.client=client;self.bucket=bucket;self.endpoint=endpoint.rstrip("/");self.write_guard=None
        p=urlparse(self.endpoint)
        if p.scheme!="https" or not p.hostname or p.username or p.password or p.query or p.fragment or p.path!="/storage/v1/s3" or not re.fullmatch(r"[a-z0-9-]+\.storage\.supabase\.co|[a-z0-9-]+\.supabase\.co",p.hostname):
            raise ValueError("Expected private Supabase S3 endpoint")
        project=p.hostname.split(".")[0]
        if (project,bucket) not in {("agchmegopyktwofcupny","nene-media-staging"),("ofsfhxtpaudxhrgceoiz","nene-media-production")}:raise ValueError("Unexpected movie bucket")
    def _read(self,key,limit=PART):
        r=self.client.get_object(Bucket=self.bucket,Key=key)
        with r["Body"] as body:
            value=body.read(limit+1)
        if not value or len(value)>limit:raise ValueError("Part outside size limit")
        return value
    def _put(self,key,data,expected):
        if not (CHECKPOINT.fullmatch(key) or OUTPUT.fullmatch(key)):raise ValueError("Invalid private object path")
        guard=self.write_guard(key.split("/")[1]) if self.write_guard else nullcontext()
        with guard:return self._put_guarded(key,data,expected)
    def _put_guarded(self,key,data,expected):
        if not isinstance(data,bytes) or not 1<=len(data)<=PART or sha(data)!=hexhash(expected):raise ValueError("Part integrity mismatch")
        try:
            # Exact-address immutable replay; mismatch never overwritten.
            old=self._read(key)
        except ClientError as e:
            if str(e.response.get("Error",{}).get("Code")) not in ("404","NoSuchKey","NotFound"):raise
        else:
            if old!=data:raise ValueError("Immutable part collision")
            return
        self.client.put_object(Bucket=self.bucket,Key=key,Body=data,ContentLength=len(data),ContentType="application/octet-stream",CacheControl="private, no-store",Metadata={"sha256":expected})
        if self._read(key)!=data:raise ValueError("Stored part verification failed")
    def put_chunk(self,key,data,expected):
        match=CHECKPOINT.fullmatch(key)
        if not match or match.group(1)!=expected:raise ValueError("Invalid checkpoint key")
        self._put(key,data,expected)
    def get_chunk(self,key):
        match=CHECKPOINT.fullmatch(key)
        if not match:raise ValueError("Invalid checkpoint key")
        data=self._read(key)
        if sha(data)!=match.group(1):raise ValueError("Checkpoint integrity failed")
        return data
    def publish(self,job,metadata,heartbeat):
        owner,movie=uid(job["owner_id"]),uid(job["movie_id"])
        path=Path(metadata["movie_path"]);length=path.stat().st_size
        if path.is_symlink() or not path.is_file() or length!=metadata["size_bytes"] or not 12<=length<=CAP:
            raise ValueError("Invalid verified output")
        fullsha=hexhash(metadata["sha256"]);prefix=output_prefix(owner,movie,job["fingerprint"],job["token"],fullsha)
        manifest={"version":1,"owner_id":owner,"movie_id":movie,"source_fingerprint":job["fingerprint"],"attempt":uid(job["token"]),"sha256":fullsha,"size_bytes":length,"duration_seconds":metadata["duration_seconds"],"video_frames":metadata["video_frames"],"chunks":[]}
        whole=hashlib.sha256();offset=0
        with path.open("rb") as f:
            if f.read(8)[4:8]!=b"ftyp":raise ValueError("Not MP4")
            f.seek(0)
            for i in range((length+PART-1)//PART):
                if not heartbeat():raise InterruptedError("Lost assembly lease")
                data=f.read(PART);digest=sha(data);key=f"{prefix}/chunk-{i:03}.bin"
                self._put(key,data,digest);whole.update(data)
                manifest["chunks"].append({"index":i,"offset":offset,"length":len(data),"sha256":digest,"key":key})
                offset+=len(data)
            if f.read(1):raise ValueError("Output changed")
        if offset!=length or whole.hexdigest()!=fullsha:raise ValueError("Output changed during upload")
        verify_manifest(manifest,owner,movie)
        # Verify remote entire logical stream a second time before publish.
        whole=hashlib.sha256()
        for p in manifest["chunks"]:
            if not heartbeat():raise InterruptedError("Lost assembly lease")
            data=self._read(p["key"])
            if len(data)!=p["length"] or sha(data)!=p["sha256"]:raise ValueError("Remote output failed integrity")
            whole.update(data)
        if whole.hexdigest()!=fullsha:raise ValueError("Remote file checksum mismatch")
        if not heartbeat():raise InterruptedError("Lost assembly lease")
        return manifest
    def public_manifest(self,m,owner,movie):
        verify_manifest(m,owner,movie)
        return {k:m[k] for k in ("owner_id","movie_id","size_bytes","sha256")}|{"chunks":[{k:p[k] for k in ("index","offset","length","sha256")} for p in m["chunks"]]}
    def presign(self,m,owner,movie,i):
        verify_manifest(m,owner,movie)
        if type(i) is not int or not 0<=i<len(m["chunks"]):raise ValueError("Invalid movie chunk")
        p=m["chunks"][i]
        url=self.client.generate_presigned_url("get_object",Params={"Bucket":self.bucket,"Key":p["key"]},ExpiresIn=120)
        u=urlparse(url); e=urlparse(self.endpoint)
        if u.scheme!="https" or u.netloc!=e.netloc or u.path!=f"{e.path}/{self.bucket}/{p['key']}" or u.fragment or u.username or u.password:
            raise ValueError("Unexpected signed delivery address")
        return {"index":i,"length":p["length"],"sha256":p["sha256"],"expires_in":120,"url":url}

def private_storage():
    # Uses same authorized private configuration but explicit path-style S3
    # URL. Never include credentials/URLs in errors or logs.
    from media_storage import _storage_config
    import boto3
    from botocore.config import Config
    cfg=_storage_config()
    client=boto3.client("s3",endpoint_url=cfg["endpoint"],region_name=cfg["region"],aws_access_key_id=cfg["access_key"],aws_secret_access_key=cfg["secret_key"],config=Config(signature_version="s3v4",s3={"addressing_style":"path"},connect_timeout=8,read_timeout=30,retries={"mode":"standard","total_max_attempts":2}))
    return PrivateMovieStorage(client,cfg["bucket"],cfg["endpoint"])
