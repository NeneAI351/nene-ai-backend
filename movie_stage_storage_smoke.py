"""Temporary isolated staging transport test. No production, users or provider calls."""
import os,hmac,hashlib
from urllib.parse import urlparse
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import APIRouter,Request,HTTPException
import media_storage
router=APIRouter(prefix="/api/_movie-stage-smoke")
TOKEN_SHA="087d6447c650857dfd281a3c62792764e3f24c6f0600a6b62b17e4a6359e1c71"
KEY="movie-uploads/ff603b46-928b-4baa-ad48-1483070c5e92/e2f78817-0f59-41a6-817e-14afb68d4694/000-7d212b9c884f5c77896de960ae17cc341cda43b14d6a971f34ca29ebd4badf7f.bin"
SIZE=8388608
SHA="7d212b9c884f5c77896de960ae17cc341cda43b14d6a971f34ca29ebd4badf7f"
def authorize(request):
    token=request.headers.get("authorization","")
    if os.getenv("NENE_ENV","").lower()!="staging" or not token.startswith("Bearer ") or not hmac.compare_digest(hashlib.sha256(token[7:].encode()).hexdigest(),TOKEN_SHA):
        raise HTTPException(404,"Not found")
def storage():
    cfg=media_storage._storage_config()
    p=urlparse(cfg["endpoint"])
    if cfg["bucket"]!="nene-media-staging" or p.scheme!="https" or p.hostname not in ("agchmegopyktwofcupny.storage.supabase.co","agchmegopyktwofcupny.supabase.co") or p.path.rstrip("/")!="/storage/v1/s3" or p.username or p.password or p.query or p.fragment:
        raise ValueError("Not isolated stage")
    client=boto3.client("s3",endpoint_url=cfg["endpoint"].rstrip("/"),region_name=cfg["region"],aws_access_key_id=cfg["access_key"],aws_secret_access_key=cfg["secret_key"],config=Config(signature_version="s3v4",s3={"addressing_style":"path"},connect_timeout=8,read_timeout=30,retries={"total_max_attempts":2}))
    return client,cfg["bucket"]
@router.post("/{operation}")
def run(operation:str,request:Request):
    authorize(request)
    if operation not in ("ticket","verify","cleanup"):raise HTTPException(404,"Not found")
    try:
        c,bucket=storage()
        if operation=="ticket":
            url=c.generate_presigned_url("put_object",Params={"Bucket":bucket,"Key":KEY,"ContentLength":SIZE,"ContentType":"application/octet-stream"},ExpiresIn=120)
            return {"url":url,"bytes":SIZE}
        if operation=="verify":
            r=c.get_object(Bucket=bucket,Key=KEY)
            if r["ContentLength"]!=SIZE:raise ValueError("Size mismatch")
            with r["Body"] as body:raw=body.read(SIZE+1)
            if len(raw)!=SIZE or hashlib.sha256(raw).hexdigest()!=SHA:raise ValueError("Checksum mismatch")
            return {"verified":True,"bytes":SIZE,"sha256":SHA,"url":c.generate_presigned_url("get_object",Params={"Bucket":bucket,"Key":KEY},ExpiresIn=120)}
        c.delete_object(Bucket=bucket,Key=KEY)
        try:c.head_object(Bucket=bucket,Key=KEY)
        except ClientError as e:
            if str(e.response.get("Error",{}).get("Code")) in ("404","NoSuchKey","NotFound"):return {"removed":True}
            raise
        raise ValueError("Object remains")
    except Exception:
        raise HTTPException(503,"Isolated smoke check failed") from None
