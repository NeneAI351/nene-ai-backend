import hashlib,io,uuid,os
from pathlib import Path
from urllib.parse import urlencode
import pytest
from botocore.exceptions import ClientError
from movie_storage_s3 import PrivateMovieStorage,PART,sha,verify_manifest

class Store:
    def __init__(self):self.objects={};self.writes=0
    def get_object(self,Bucket,Key):
        if Key not in self.objects:raise ClientError({"Error":{"Code":"NoSuchKey"}},"GetObject")
        b=self.objects[Key]
        return {"Body":io.BytesIO(b),"ContentLength":len(b)}
    def put_object(self,Key,Body,**_):
        self.objects[Key]=bytes(Body);self.writes+=1
    def generate_presigned_url(self,_,Params,ExpiresIn):
        return "https://agchmegopyktwofcupny.storage.supabase.co/storage/v1/s3/"+Params["Bucket"]+"/"+Params["Key"]+"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires="+str(ExpiresIn)

def make():
    store=Store();return PrivateMovieStorage(store,"nene-media-staging","https://agchmegopyktwofcupny.storage.supabase.co/storage/v1/s3"),store
def job():
    return {"owner_id":str(uuid.uuid4()),"movie_id":str(uuid.uuid4()),"fingerprint":"a"*64,"token":str(uuid.uuid4())}
def test_checkpoint_integrity():
    adapter,store=make();j=job();b=b"abc"
    key=f"movie-checkpoints/{j['owner_id']}/{j['movie_id']}/{j['fingerprint']}/lowdisk-v2/chapter-000/video/000-{sha(b)}"
    adapter.put_chunk(key,b,sha(b));adapter.put_chunk(key,b,sha(b))
    assert store.writes==1 and adapter.get_chunk(key)==b
    store.objects[key]=b"x"
    with pytest.raises(ValueError):adapter.get_chunk(key)
    with pytest.raises(ValueError):adapter.put_chunk(key,b,sha(b))
    with pytest.raises(ValueError):adapter.get_chunk("generations/private/video.mp4")

def test_output_integrity_and_owner(tmp_path):
    adapter,store=make();j=job();path=tmp_path/"verified.mp4"
    data=b"\0\0\0\x18ftyp"+b"x"*(PART*2+97)
    path.write_bytes(data);m=adapter.publish(j,{"movie_path":str(path),"size_bytes":len(data),"sha256":sha(data),"duration_seconds":3600,"video_frames":86400},lambda:True)
    assert len(m["chunks"])==3 and store.writes==3
    public=adapter.public_manifest(m,j["owner_id"],j["movie_id"])
    assert "key" not in public["chunks"][0] and public["sha256"]==sha(data)
    assert adapter.presign(m,j["owner_id"],j["movie_id"],0)["expires_in"]==120
    with pytest.raises(PermissionError):adapter.public_manifest(m,str(uuid.uuid4()),j["movie_id"])
    with pytest.raises(ValueError):adapter.presign(m,j["owner_id"],j["movie_id"],3)
    replay=adapter.publish(j,{"movie_path":str(path),"size_bytes":len(data),"sha256":sha(data),"duration_seconds":3600,"video_frames":86400},lambda:True)
    assert m==replay and store.writes==3
    store.objects[m["chunks"][0]["key"]]=b"bad"
    with pytest.raises(ValueError):adapter.publish(j,{"movie_path":str(path),"size_bytes":len(data),"sha256":sha(data),"duration_seconds":3600,"video_frames":86400},lambda:True)
    with pytest.raises(InterruptedError):adapter.publish(j,{"movie_path":str(path),"size_bytes":len(data),"sha256":sha(data),"duration_seconds":3600,"video_frames":86400},lambda:False)

def test_source_adapter_checks_owner_db_and_digest(tmp_path):
    from movie_workflow_adapter import MovieWorkflowAdapter
    from movie_assembly_queue import fingerprint
    adapter,store=make();j=job();story=str(uuid.uuid4())
    source=[];rows=[]
    data=b"\x00\x00\x00\x18ftyp"+b"x"*500
    for i in range(10):
        gid=str(uuid.uuid4());key=f"generations/{gid}/video.mp4"
        source.append({"story_id":story,"scene_index":i,"generation_id":gid,"result_storage_key":key})
        rows.append((i+1,gid,key,key));store.objects[key]=data
    j["manifest"]=source;j["fingerprint"]=fingerprint(source)
    class Connection:
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def cursor(self):return self
        def execute(self,sql,params):
            assert j["owner_id"] in params and j["movie_id"] in params
            return self
        def fetchone(self):return ("16:9",5)
        def fetchall(self):return rows
    def head(Bucket,Key):
        return {"ContentLength":len(data),"Metadata":{"sha256":sha(data),"generation-id":Key.split("/")[1]}}
    store.head_object=head
    a=MovieWorkflowAdapter(adapter,Connection)
    plan=a.plan(j,lambda:True)
    target=tmp_path/plan.scenes[0].filename
    a.fetch_source(j,plan.scenes[0],target,1024,lambda:True)
    assert target.read_bytes()==data
    target.unlink()
    with pytest.raises(ValueError):a.fetch_source(dict(j,owner_id=str(uuid.uuid4())),plan.scenes[0],target,1024,lambda:True)
    store.objects[source[0]["result_storage_key"]]=data[:-1]+b"!"
    with pytest.raises(ValueError):a.fetch_source(j,plan.scenes[0],target,1024,lambda:True)
    assert not target.exists() and not target.with_suffix(".partial").exists()
