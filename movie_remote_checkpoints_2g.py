"""Remote checkpoint format, two media objects per chapter, immutable chunks."""
import hashlib,uuid,json,os
from pathlib import Path
from movie_assembly_2g import VIDEO_CHAPTER_CAP,FLAC_CHAPTER_CAP,PROFILE,validate_receipt
from movie_assembly import digest,SAFE_SHA
PART=8*1024**2
MAX_PARTS=12

def sha(data):return hashlib.sha256(data).hexdigest()
def prefix(job,i,kind):
    movie,owner=(str(uuid.UUID(str(job[k]))) for k in ('movie_id','owner_id'))
    fp=job['fingerprint']
    if not SAFE_SHA.fullmatch(fp) or not 0<=i<12 or kind not in ('video','audio'):raise ValueError('invalid remote checkpoint identity')
    return f'movie-checkpoints/{owner}/{movie}/{fp}/lowdisk-v2/chapter-{i:03}/{kind}'

def commit_chapter(job,plan,index,receipt,folder,blobs,commit,heartbeat):
    validate_receipt(plan,index,receipt)
    manifest={'receipt':receipt,'parts':{}}
    for kind,ext in (('video','mp4'),('audio','flac')):
        path=folder/f'chapter.{ext}'
        if path.stat().st_size!=receipt[kind]['bytes'] or digest(path)!=receipt[kind]['sha256']:raise ValueError('local chapter changed')
        parts=[];total=0
        with path.open('rb') as f:
            for i in range(MAX_PARTS):
                data=f.read(PART)
                if not data:break
                if not heartbeat():raise InterruptedError('lease lost')
                h=sha(data);key=f'{prefix(job,index,kind)}/{i:03}-{h}'
                blobs.put_chunk(key,data,h)
                total+=len(data);parts.append({'bytes':len(data),'sha256':h})
            if f.read(1) or total!=receipt[kind]['bytes']:raise ValueError('checkpoint chunk cap exceeded')
        manifest['parts'][kind]=parts
    if not heartbeat() or not commit(index,manifest):raise InterruptedError('checkpoint commit lease lost')
    return manifest

def restore_file(job,index,kind,path,manifest,blobs,expected_bytes,expected_sha,heartbeat):
    receipt=manifest['receipt']
    if receipt['profile']!=PROFILE or receipt['chapter']!=index or receipt[kind]!=dict(bytes=expected_bytes,sha256=expected_sha):raise ValueError('checkpoint manifest identity mismatch')
    limit=VIDEO_CHAPTER_CAP if kind=='video' else FLAC_CHAPTER_CAP
    parts=manifest['parts'][kind]
    if type(expected_bytes) is not int or not 12<=expected_bytes<=limit or not 1<=len(parts)<=MAX_PARTS:raise ValueError('remote file bounds')
    partial=path.with_suffix(path.suffix+'.partial');total=0
    try:
        with partial.open('wb') as out:
            for i,part in enumerate(parts):
                h,n=part['sha256'],part['bytes']
                if not SAFE_SHA.fullmatch(h) or type(n) is not int or not 1<=n<=PART or total+n>expected_bytes:raise ValueError('remote chunk bounds')
                if not heartbeat():raise InterruptedError('lease lost')
                data=blobs.get_chunk(f'{prefix(job,index,kind)}/{i:03}-{h}')
                if len(data)!=n or sha(data)!=h:raise ValueError('remote chunk checksum mismatch')
                out.write(data);total+=n
            out.flush();os.fsync(out.fileno())
        if total!=expected_bytes or digest(partial)!=expected_sha:raise ValueError('remote file integrity failure')
        os.replace(partial,path)
    finally:partial.unlink(missing_ok=True)
