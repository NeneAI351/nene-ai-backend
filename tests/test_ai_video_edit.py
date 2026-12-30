"""Local-only contract tests; no actual provider, storage or credit activity."""
import json, os, subprocess, tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock
import httpx, pytest
import ai_video_edit as edit, magic_hour_video as backup, generation_worker as worker

OWNER='11111111-1111-4111-8111-111111111111'
JOB='22222222-2222-4222-8222-222222222222'
ASSET='33333333-3333-4333-8333-333333333333'
OTHER='44444444-4444-4444-8444-444444444444'

@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv('NENE_MAGIC_HOUR_CREDIT_USD','0.0025')
    monkeypatch.setenv('MAGIC_HOUR_API_KEY','private-test-key')
    monkeypatch.setenv('NENE_MAGIC_HOUR_VIDEO_ENABLED','true')
    monkeypatch.setenv('ALLOWED_MEDIA_HOSTS','videos.magichour.ai')
    monkeypatch.setattr(edit,'enabled',lambda: True)
    monkeypatch.setattr(edit,'provider_ready',lambda: True)
    monkeypatch.setattr(edit.database,'fetch_one',AsyncMock(return_value={'object_key':edit.source_key(OWNER,ASSET),'duration_seconds':6}))
    monkeypatch.setattr(edit.generation_store,'begin_submission',AsyncMock())
    monkeypatch.setattr(edit.generation_store,'attach_provider_job',AsyncMock())
    monkeypatch.setattr(edit.generation_store,'mark_submission_unknown',AsyncMock())
    monkeypatch.setattr(edit.generation_store,'transition_generation',AsyncMock())
    monkeypatch.setattr(edit.generation_outbox,'enqueue_generation_event',AsyncMock())
    monkeypatch.setattr(worker,'_load_generation',AsyncMock(return_value={'id':JOB,'user_id':OWNER,'status':'failed'}))
    monkeypatch.setattr(worker,'_settle_terminal',AsyncMock())
    monkeypatch.setattr(worker,'_download_and_store_video',AsyncMock(return_value={'object_key':'generations/'+JOB+'/video.mp4','content_type':'video/mp4','size_bytes':100}))
    monkeypatch.setattr(backup.provider_costs,'record_generation_cost_estimate',AsyncMock())
    client=Mock();client.generate_presigned_url.return_value='https://private.example/clip.mp4?signature=test'
    monkeypatch.setattr(edit.media_storage,'_client',lambda:client)
    monkeypatch.setattr(edit.media_storage,'_storage_config',lambda:{'bucket':'test-bucket'})

def job(status='queued'):
    return {'id':JOB,'user_id':OWNER,'status':status,'provider':'magic-hour','generation_type':'ai-video-edit','provider_job_id':'provider-job',
      'request':{'prompt':'Change car color to blue','model':edit.MODEL,'resolution':edit.RESOLUTION,'duration':6,'source_video_id':ASSET}}

def transport(monkeypatch,estimate=144,code=200,error=False):
    calls=[]
    class Client:
        def __init__(self,**kwargs):assert kwargs['follow_redirects'] is False and kwargs['trust_env'] is False
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def get(self,url,**kwargs):
            calls.append(('GET',url,kwargs))
            if '/estimate/' in url:return httpx.Response(200,json={'estimated_credits':estimate})
            return httpx.Response(200,json={'id':'provider-job','status':'complete','credits_charged':144,'downloads':[{'url':'https://videos.magichour.ai/test.mp4'}]})
        async def post(self,url,**kwargs):
            calls.append(('POST',url,kwargs))
            if error:raise httpx.ReadTimeout('test-only')
            return httpx.Response(code,json={'id':'provider-job','credits_charged':144})
    monkeypatch.setattr(edit.httpx,'AsyncClient',Client)
    return calls

def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv('NENE_AI_VIDEO_EDIT_ENABLED',raising=False)
    assert edit.enabled() is False

def test_worker_does_not_require_web_reservation_flag(monkeypatch):
    monkeypatch.setenv('NENE_AI_VIDEO_EDIT_ENABLED','true')
    monkeypatch.delenv('NENE_DURABLE_GENERATION_CREATE_ENABLED',raising=False)
    monkeypatch.setattr(edit.magic_hour_video,'enabled',lambda: True)
    monkeypatch.setattr(edit.database,'_pool',object())
    monkeypatch.setattr(edit,'ffmpeg_executable',lambda: 'ffmpeg')
    assert edit.provider_ready() is True
    assert edit.enabled() is False

def test_price_and_clip_validation(monkeypatch):
    monkeypatch.setenv('NENE_MAGIC_HOUR_CREDIT_USD','0.0025')
    assert edit.quote(6)['recommended_credits']>0
    assert edit.quote(6)['model']=='ltx-2.5'
    assert edit.quote(6)['provider_cost_usd']==.36
    for v in (0,11,True,6.5):
        with pytest.raises(ValueError):edit.quote(v)
    with pytest.raises(ValueError):edit.normalize(b'not video',6)

def test_actual_mp4_normalization_and_short_clip_rejected(monkeypatch,tmp_path):
    monkeypatch.setenv('NENE_MAGIC_HOUR_CREDIT_USD','0.0025')
    src=tmp_path/'sample.mp4'
    subprocess.run([edit.ffmpeg_executable(),'-nostdin','-v','error','-f','lavfi','-i','color=c=red:s=320x240:r=24','-t','6','-c:v','libx264','-threads','1',str(src)],check=True,timeout=15)
    original=src.read_bytes()
    result=edit.normalize(original,6)
    assert result[4:8]==b'ftyp' and src.read_bytes()==original
    with pytest.raises(ValueError):edit.normalize(original,8)

@pytest.mark.asyncio
async def test_dispatch_correct_endpoint_prompt_owner_price_idempotency(configured,monkeypatch):
    calls=transport(monkeypatch)
    await worker._dispatch(job())
    assert [x[0] for x in calls]==['GET','POST']
    assert calls[0][2]['params']['tool']=='ai-video-editor'
    req=calls[1][2]
    assert calls[1][1].endswith('/v1/ai-video-editor') and req['headers']['Idempotency-Key']==JOB
    assert req['json']['style']['prompt']=='Change car color to blue'
    assert req['json']['assets']['video_file_path'].startswith('https://private.example/')
    assert req['json']['resolution']=='480p' and req['json']['end_seconds']==6
    edit.generation_store.attach_provider_job.assert_awaited_once_with(OWNER,JOB,'magic-hour','provider-job')
    assert 'signature' not in repr(edit.generation_outbox.enqueue_generation_event.call_args)

@pytest.mark.asyncio
async def test_source_owner_mismatch_never_calls_provider(configured,monkeypatch):
    edit.database.fetch_one.return_value={'object_key':edit.source_key(OTHER,ASSET),'duration_seconds':6}
    calls=transport(monkeypatch)
    await worker._dispatch(job())
    assert not calls
    edit.generation_store.transition_generation.assert_awaited_once()
    worker._settle_terminal.assert_awaited_once()

@pytest.mark.asyncio
async def test_price_changed_no_paid_submission(configured,monkeypatch):
    calls=transport(monkeypatch,estimate=145)
    await worker._dispatch(job())
    assert [x[0] for x in calls]==['GET']
    edit.generation_store.begin_submission.assert_not_awaited()
    worker._settle_terminal.assert_awaited_once()

@pytest.mark.asyncio
@pytest.mark.parametrize('code',[400,402,422])
async def test_definite_rejection_releases_reservation(configured,monkeypatch,code):
    calls=transport(monkeypatch,code=code)
    await worker._dispatch(job())
    assert [x[0] for x in calls]==['GET','POST']
    worker._settle_terminal.assert_awaited_once()

@pytest.mark.asyncio
@pytest.mark.parametrize('code',[408,409,500,503,302])
async def test_uncertain_submission_does_not_retry_or_release(configured,monkeypatch,code):
    calls=transport(monkeypatch,code=code)
    await worker._dispatch(job())
    assert [x[0] for x in calls]==['GET','POST']
    edit.generation_store.mark_submission_unknown.assert_awaited_once()
    worker._settle_terminal.assert_not_awaited()

@pytest.mark.asyncio
async def test_timeout_and_restart_no_duplicate(configured,monkeypatch):
    calls=transport(monkeypatch,error=True)
    await worker._dispatch(job())
    await worker._dispatch(job('submitting'))
    assert [x[0] for x in calls]==['GET','POST']
    assert edit.generation_store.mark_submission_unknown.await_count==2

@pytest.mark.asyncio
async def test_completed_result_stored_privately_and_settled(configured,monkeypatch):
    calls=transport(monkeypatch)
    await backup.reconcile(job('submitted'))
    worker._download_and_store_video.assert_awaited_once_with('https://videos.magichour.ai/test.mp4',JOB)
    worker._settle_terminal.assert_awaited_once()
    record=backup.provider_costs.record_generation_cost_estimate.call_args.args[0]
    assert record['model']=='ltx-2.5' and record['metadata']['provider_credits_charged']==144
