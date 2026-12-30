"""Private candidate. Prompt editing uses a separate feature flag and existing durable jobs."""
import asyncio
import math
import os
import re
import subprocess
import tempfile
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

import database
import generation_service
import generation_store
import generation_outbox
import magic_hour_video
import media_storage
import pricing
from auth import get_authenticated_user_id
from rate_limits import enforce_rate_limit
from speech_assets import ffmpeg_executable

router = APIRouter(prefix='/api/ai-video-edit', tags=['ai-video-edit'])
MODEL = 'ltx-2.5'
RESOLUTION = '480p'
DURATIONS = tuple(range(1, 11))
MAX_BYTES = 32 * 1024 * 1024
PROVIDER_RATE = 24  # documented base rate at 480p; the worker verifies current estimate
# Bound local decoding work independently of the existing creation tools.
_decode_slot = asyncio.Semaphore(1)


def quote(duration):
    if type(duration) is not int or duration not in DURATIONS:
        raise ValueError('Choose a clip length from 1 to 10 seconds.')
    # Same 24 provider credits/second as the existing 480p H3 cost formula.
    # Use the configured account credit cost, never a client-supplied amount.
    q = pricing.quote('magic-hour', 'minimax-h3', RESOLUTION, duration)
    return {**q, 'model': MODEL, 'cost_basis': 'ai_video_editor_documented_24_credits_per_second'}


def provider_ready():
    return (os.getenv('NENE_AI_VIDEO_EDIT_ENABLED') == 'true'
            and magic_hour_video.enabled()
            and bool(database._pool) and bool(ffmpeg_executable()))


def enabled():
    # API reservation flag exists on the web service only. The separate
    # production worker has its own generation-worker enable flag.
    return provider_ready() and os.getenv('NENE_DURABLE_GENERATION_CREATE_ENABLED') == 'true'


def source_key(owner, asset):
    return f'source-videos/{uuid.UUID(str(owner))}/{uuid.UUID(str(asset))}.mp4'


def normalize(raw, duration):
    """Decode locally with bounded duration, threads and bytes. No remote input protocols."""
    if not 12 <= len(raw) <= MAX_BYTES or raw[4:8] != b'ftyp':
        raise ValueError('Choose a valid MP4 video up to 32 MB.')
    quote(duration)
    if not ffmpeg_executable():
        raise RuntimeError('Video validation unavailable')
    with tempfile.TemporaryDirectory(prefix='nene-ai-video-edit-') as temp:
        source, output = Path(temp)/'input.mp4', Path(temp)/'clip.mp4'
        source.write_bytes(raw)
        common = [ffmpeg_executable(), '-nostdin', '-hide_banner', '-protocol_whitelist', 'file,pipe','-max_alloc','67108864']
        # A real decoded video track is required, not an audio-only MP4 or fake header.
        proc = subprocess.run(common + ['-v','error','-threads','1','-max_pixels','8294400','-enable_drefs','0','-f','mov','-i',str(source),
             '-map','0:v:0','-map','0:a:0?','-t',str(duration),
             '-filter_threads','1','-vf',"scale='min(854,iw)':'min(854,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,fps=24",
             '-c:v','libx264','-threads','1','-preset','veryfast','-crf','24','-c:a','aac',
             '-movflags','+faststart','-fs',str(MAX_BYTES),str(output)],
            check=True,capture_output=True,timeout=35)
        # FFmpeg reports the duration of the actually written, decoded MP4.
        probe = subprocess.run(common+['-i',str(output),'-f','null','-'],capture_output=True,timeout=15)
        info = probe.stderr.decode('utf-8','replace')
        m = re.search(r'Duration: (\d+):(\d+):(\d+(?:\.\d+)?)',info)
        if probe.returncode != 0 or not m or 'Video:' not in info:
            raise ValueError('Video could not be decoded.')
        seconds = int(m[1])*3600+int(m[2])*60+float(m[3])
        if seconds < duration - 0.04 or seconds > duration + 0.12:
            raise ValueError('The video is shorter than the selected clip length.')
        data = output.read_bytes()
        if len(data) > MAX_BYTES or data[4:8] != b'ftyp':
            raise ValueError('Video could not be prepared.')
        return data


@router.get('/options')
async def options(request: Request, owner: str = Depends(get_authenticated_user_id)):
    await enforce_rate_limit(request,bucket='ai-video-edit-options',limit=20,window_seconds=60)
    if not enabled():
        return JSONResponse({'available':False},headers={'Cache-Control':'private, no-store'})
    try:
        prices = {str(d): quote(d)['recommended_credits'] for d in DURATIONS}
    except (ValueError, ArithmeticError, KeyError):
        return JSONResponse({'available':False},headers={'Cache-Control':'private, no-store'})
    return JSONResponse({'available':True,'durations':list(DURATIONS),'resolution':RESOLUTION,
                         'prices':prices,'max_bytes':MAX_BYTES},headers={'Cache-Control':'private, no-store'})


@router.post('/source',status_code=201)
async def upload(request: Request, file: UploadFile=File(...), duration: int=Form(...),
                 credit_limit: int=Form(...), owner: str=Depends(get_authenticated_user_id)):
    if not enabled():raise HTTPException(503,'AI Video Edit is temporarily unavailable.')
    await enforce_rate_limit(request,bucket='ai-video-edit-upload',limit=3,window_seconds=60)
    try:q=quote(duration)
    except (ValueError,KeyError):raise HTTPException(422,'Choose a supported clip length.') from None
    if q['recommended_credits']>credit_limit:raise HTTPException(409,'The price changed. Review again.')
    # Check actual edit eligibility before allocating CPU or uploading.
    from paid_access import ai_edit_available
    from account_agreement_store import require_account_agreement
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await require_account_agreement(conn,owner)
            wallet=await (await conn.execute('SELECT available_credits,reserved_credits,lifetime_consumed FROM wallets WHERE user_id=%s FOR UPDATE',(owner,))).fetchone()
            if not wallet or await ai_edit_available(conn,owner,wallet)<q['recommended_credits']:
                raise HTTPException(402,'Not enough eligible credits for this edit.')
    try:
        data=await file.read(MAX_BYTES+1)
        if len(data)>MAX_BYTES:raise ValueError('Choose a video up to 32 MB.')
        async with _decode_slot:
            clip=await asyncio.to_thread(normalize,data,duration)
    except (ValueError,subprocess.SubprocessError,OSError,RuntimeError):
        raise HTTPException(422,'Choose a valid MP4 up to 32 MB that is at least as long as your selected clip.') from None
    finally:await file.close()
    asset=str(uuid.uuid4());key=source_key(owner,asset)
    stored=False
    try:
        client=media_storage._client();bucket=media_storage._storage_config()['bucket']
        async with database._pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))",('account-lifecycle:'+owner,))
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",('video-source-upload:'+owner,))
                active=await (await conn.execute("SELECT status FROM users WHERE id=%s FOR SHARE",(owner,))).fetchone()
                if not active or active['status']!='active':raise HTTPException(403,'Account is not active.')
                count=await (await conn.execute("SELECT count(*) AS n FROM media_assets WHERE user_id=%s AND asset_type='source_video' AND deleted_at IS NULL AND created_at>NOW()-INTERVAL '1 day'",(owner,))).fetchone()
                if count['n']>=10:raise HTTPException(429,'Too many uploaded clips today. Try again later.')
                await asyncio.to_thread(client.put_object,Bucket=bucket,Key=key,Body=clip,ContentType='video/mp4',
                                        ContentLength=len(clip),CacheControl='private, no-store')
                stored=True
                await conn.execute("""INSERT INTO media_assets(id,user_id,asset_type,object_key,content_type,size_bytes,duration_seconds)
                                     VALUES (%s,%s,'source_video',%s,'video/mp4',%s,%s)""",(asset,owner,key,len(clip),duration))
    except HTTPException:raise
    except Exception:
        if stored:
            # An ambiguous DB commit is not safe to delete blindly; only clean
            # when a successful lookup confirms no committed asset.
            try:
                row=await database.fetch_one('SELECT id FROM media_assets WHERE id=%s AND user_id=%s',(asset,owner))
                if not row:await asyncio.to_thread(client.delete_object,Bucket=bucket,Key=key)
            except Exception:pass
        raise HTTPException(503,'Private video upload could not be confirmed. Try again.') from None
    return {'source_video_id':asset,'duration':duration,'private':True}


class Submit(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    source_video_id:uuid.UUID
    prompt:str=Field(min_length=1,max_length=2000)
    duration:int=Field(ge=1,le=10,strict=True)
    credit_limit:int=Field(ge=1,strict=True)


@router.post('/generations',status_code=202)
async def submit(body:Submit,request:Request,key:str=Header(alias='Idempotency-Key',max_length=200),
                 owner:str=Depends(get_authenticated_user_id)):
    # Existing idempotent requests can be recovered even after new work is disabled.
    await enforce_rate_limit(request,bucket='ai-video-edit-create',limit=5,window_seconds=60)
    try:
        return await generation_service.create_reserved_generation(owner,key,prompt=body.prompt,
           provider='magic-hour',model=MODEL,resolution=RESOLUTION,duration_seconds=body.duration,
           generation_type='ai-video-edit',source_video_id=str(body.source_video_id),
           credit_limit=Decimal(body.credit_limit))
    except generation_service.InsufficientCredits as exc:raise HTTPException(402,str(exc)) from None
    except (generation_service.GenerationRequestConflict,generation_service.GenerationPriceChanged) as exc:raise HTTPException(409,str(exc)) from None
    except LookupError:raise HTTPException(404,'Your uploaded video could not be found.') from None
    except ValueError as exc:raise HTTPException(422,str(exc)) from None
    except RuntimeError:raise HTTPException(503,'Video editing queue is unavailable. Retry the same request.') from None


async def dispatch(generation):
    owner,job=generation['user_id'],generation['id']
    req=magic_hour_video.request_data(generation)
    if not provider_ready():return await magic_hour_video.fail(generation,'ai_video_edit_unavailable')
    asset=await database.fetch_one("""SELECT object_key,duration_seconds FROM media_assets WHERE user_id=%s AND id=%s
       AND asset_type='source_video' AND deleted_at IS NULL""",(owner,req['source_video_id']))
    if not asset or asset['object_key']!=source_key(owner,req['source_video_id']) or asset['duration_seconds']!=req['duration']:
        return await magic_hour_video.fail(generation,'ai_video_edit_source_missing')
    headers=magic_hour_video.headers()
    async with httpx.AsyncClient(timeout=45,follow_redirects=False,trust_env=False) as c:
        try:
            # Read-only provider estimate checks cost before any paid submission.
            estimate=await c.get(magic_hour_video.BASE+'/v1/estimate/video',headers=headers,params={
                'tool':'ai-video-editor','model':MODEL,'resolution':RESOLUTION,'start_seconds':0,'end_seconds':req['duration']})
            if estimate.status_code!=200 or estimate.json().get('estimated_credits')!=PROVIDER_RATE*req['duration']:
                return await magic_hour_video.fail(generation,'ai_video_edit_price_unconfirmed')
            # Private source URL only shared with the same already-integrated engine.
            url=await asyncio.to_thread(media_storage._client().generate_presigned_url,'get_object',
                 Params={'Bucket':media_storage._storage_config()['bucket'],'Key':asset['object_key'],'ResponseContentType':'video/mp4'},ExpiresIn=600)
        except Exception:return await magic_hour_video.fail(generation,'ai_video_edit_preflight_failed')
        payload={'name':'NENE AI video edit '+job,'model':MODEL,'resolution':RESOLUTION,'start_seconds':0,
                 'end_seconds':req['duration'],'style':{'prompt':req['prompt']},'assets':{'video_file_path':url}}
        await generation_store.begin_submission(owner,job)
        try:
            reply=await c.post(magic_hour_video.BASE+'/v1/ai-video-editor',headers={**headers,'Idempotency-Key':job},json=payload)
        except httpx.HTTPError:return await magic_hour_video.unknown(owner,job)
    if reply.status_code>=500 or reply.status_code in {408,409} or reply.is_redirect:
        return await magic_hour_video.unknown(owner,job)
    if not reply.is_success:return await magic_hour_video.fail(generation,'ai_video_edit_provider_rejected')
    try:identifier=reply.json()['id']
    except (ValueError,TypeError,KeyError):return await magic_hour_video.unknown(owner,job)
    if not isinstance(identifier,str) or not magic_hour_video.JOB_ID.fullmatch(identifier):
        return await magic_hour_video.unknown(owner,job)
    await generation_store.attach_provider_job(owner,job,'magic-hour',identifier)
    await generation_outbox.enqueue_generation_event(job,'reconcile_generation',{})

async def cleanup_expired_sources(limit=5):
    """Only temporary AI-edit inputs, never original/device copies or finished media.
    Retain for four days and longer while any edit is pending or uncertain.
    Mark unavailable before object deletion; retry a failed deletion next scan.
    """
    rows=await database.fetch_all("""SELECT m.id::text,m.user_id::text,m.object_key FROM media_assets m
       WHERE m.asset_type='source_video' AND m.created_at < NOW()-INTERVAL '4 days'
       AND NOT EXISTS (SELECT 1 FROM generations g WHERE g.user_id=m.user_id AND g.generation_type='ai-video-edit'
          AND g.request->>'source_video_id'=m.id::text AND g.status NOT IN ('succeeded','failed','cancelled','canceled'))
       ORDER BY m.created_at LIMIT %s""",(limit,))
    for row in rows:
        owner,asset,key=row['user_id'],row['id'],row['object_key']
        if key!=source_key(owner,asset):continue
        async with database._pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))",('account-lifecycle:'+owner,))
                locked=await (await conn.execute("""SELECT id FROM media_assets WHERE id=%s AND user_id=%s AND asset_type='source_video'
                    AND created_at<NOW()-INTERVAL '4 days' FOR UPDATE SKIP LOCKED""",(asset,owner))).fetchone()
                if not locked:continue
                active=await (await conn.execute("""SELECT id FROM generations WHERE user_id=%s AND generation_type='ai-video-edit'
                      AND request->>'source_video_id'=%s AND status NOT IN ('succeeded','failed','cancelled','canceled') LIMIT 1""",(owner,asset))).fetchone()
                if active:continue
                await conn.execute("UPDATE media_assets SET deleted_at=COALESCE(deleted_at,NOW()) WHERE id=%s AND user_id=%s",(asset,owner))
        # Mark is committed: new reservations cannot reference the source.
        try:
            client=media_storage._client();bucket=media_storage._storage_config()['bucket']
            await asyncio.to_thread(client.delete_object,Bucket=bucket,Key=key)
            await database.execute("DELETE FROM media_assets WHERE id=%s AND user_id=%s AND asset_type='source_video' AND deleted_at IS NOT NULL",(asset,owner))
        except Exception:
            # Never delete existing finished videos or other source types.
            continue


async def cleanup_loop(stop):
    import logging
    while not stop.is_set():
        if os.getenv('NENE_AI_VIDEO_EDIT_ENABLED')=='true':
            try:await cleanup_expired_sources()
            except Exception:logging.getLogger('nene-ai.video-edit').warning('AI video edit source cleanup deferred')
        try:await asyncio.wait_for(stop.wait(),timeout=3600)
        except asyncio.TimeoutError:pass
