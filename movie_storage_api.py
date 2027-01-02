"""Unregistered private Movie Studio delivery endpoints. Disabled by default."""
from __future__ import annotations
import os,json
from fastapi import APIRouter,Depends,HTTPException,Request
from starlette.concurrency import run_in_threadpool
import database,movie_studio
from auth import get_authenticated_user_id
from rate_limits import enforce_rate_limit
from movie_storage_s3 import private_storage, verify_manifest, uid

router=APIRouter(prefix="/api/movie-studio",tags=["movie-studio-download"])
def download_enabled():
    return os.getenv("NENE_MOVIE_STUDIO_DOWNLOAD_ENABLED","").strip().lower()=="true" and movie_studio.available()

def downloadable_snapshot(row):
    if not download_enabled() or row["status"]!="completed":return {"download_available":False}
    try:
        raw=row["output_manifest"];m=json.loads(raw) if isinstance(raw,str) else raw
        verify_manifest(m,str(row["user_id"]),str(row["id"]))
        if m["duration_seconds"]!=int(row["minutes"])*60:raise ValueError("Wrong duration")
        return {"download_available":True,"size_bytes":m["size_bytes"],"output_ready":True}
    except (ValueError,PermissionError,KeyError,TypeError):return {"download_available":False}

async def load_published(movie,owner):
    if not download_enabled():raise HTTPException(503,"Movie downloads are not available yet.")
    try:movie=uid(movie);owner=uid(owner)
    except (ValueError,TypeError):raise HTTPException(404,"Movie not found.") from None
    row=await database.fetch_one("""SELECT m.id,m.user_id,m.minutes,m.status,m.output_manifest
         FROM movie_studio_movies m JOIN users u ON u.id=m.user_id
         JOIN movie_assembly_jobs j ON j.movie_id=m.id AND j.owner_id=m.user_id
         WHERE m.id=%s AND m.user_id=%s AND u.status='active' AND m.status='completed'
         AND j.state='succeeded' AND NOT j.cancelled AND j.result_manifest=m.output_manifest""",(movie,owner))
    if not row or not downloadable_snapshot(row)["download_available"]:raise HTTPException(404,"Movie not found.")
    raw=row["output_manifest"];return json.loads(raw) if isinstance(raw,str) else raw

@router.get("/movies/{movie}/download-manifest")
async def get_manifest(request:Request,movie:str,owner:str=Depends(get_authenticated_user_id)):
    await enforce_rate_limit(request,bucket="movie-download-manifest",limit=12,window_seconds=60,authenticated_user_id=owner)
    m=await load_published(movie,owner)
    try:return await run_in_threadpool(lambda:private_storage().public_manifest(m,owner,movie))
    except Exception:raise HTTPException(503,"Movie download is temporarily unavailable.") from None

@router.get("/movies/{movie}/download-chunk/{index}")
async def get_chunk(request:Request,movie:str,index:int,owner:str=Depends(get_authenticated_user_id)):
    await enforce_rate_limit(request,bucket="movie-download-chunk",limit=180,window_seconds=60,authenticated_user_id=owner)
    m=await load_published(movie,owner)
    if not 0<=index<len(m["chunks"]):raise HTTPException(404,"Movie part not found.")
    try:return await run_in_threadpool(lambda:private_storage().presign(m,owner,movie,index))
    except Exception:raise HTTPException(503,"Movie download is temporarily unavailable.") from None
