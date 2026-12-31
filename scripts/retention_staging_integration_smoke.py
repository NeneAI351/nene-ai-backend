"""End-to-end exact app storage adapter + disposable PostgreSQL smoke.

For the dedicated staging bucket and CI disposable localhost DB ONLY.
No generation calls, no actual user credentials, no payment calls.
"""
import asyncio, base64, hashlib, os, tempfile, uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse

def fence():
    endpoint=urlparse(os.environ.get("NENE_MEDIA_ENDPOINT",""))
    db=urlparse(os.environ.get("DATABASE_URL",""))
    checks=(os.getenv("NENE_ENV")=="staging",
        os.getenv("NENE_MEDIA_BUCKET")=="nene-media-staging",
        os.getenv("NENE_MEDIA_REGION")=="eu-west-2",
        endpoint.scheme=="https" and endpoint.hostname in {"agchmegopyktwofcupny.supabase.co","agchmegopyktwofcupny.storage.supabase.co"} and endpoint.path.rstrip("/") == "/storage/v1/s3" and not endpoint.username and not endpoint.password,
        db.hostname in {"localhost","127.0.0.1"} and db.path=="/nene_retention_verify",
        os.getenv("NENE_RETENTION_SMOKE_CONFIRM")=="STAGING-ONLY")
    if not all(checks):raise SystemExit("Refusing: exact staging and isolated DB verification required.")
    if not os.getenv("NENE_MEDIA_ACCESS_KEY_ID") or not os.getenv("NENE_MEDIA_SECRET_ACCESS_KEY"):
        raise SystemExit("Staging S3 credentials unavailable; no objects touched.")
fence()

import httpx
import database, media_storage, media_retention as m, story_store, photo_design, wallet_store
import app as server

VIDEO=base64.b64decode("AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAOxbW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAA+gAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAtx0cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAA+gAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAEAAAABAAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAAPoAAAIAAABAAAAAAJUbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAAAoAAAAKABVxAAAAAAALWhkbHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAAB/21pbmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAAb9zdGJsAAAAv3N0c2QAAAAAAAAAAQAAAK9hdmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAEAAQABIAAAASAAAAAAAAAABFUxhdmM2MS4xOS4xMDEgbGlieDI2NAAAAAAAAAAAAAAAGP//AAAANWF2Y0MBZAAK/+EAGGdkAAqs2UQmwEQAAAMABAAAAwBQPEiWWAEABmjr48siwP34+AAAAAAQcGFzcAAAAAEAAAABAAAAFGJ0cnQAAAAAAAAa6AAAAAAAAAAYc3R0cwAAAAAAAAABAAAACgAABAAAAAAUc3RzcwAAAAAAAAABAAAAAQAAAGBjdHRzAAAAAAAAAAoAAAABAAAIAAAAAAEAABQAAAAAAQAACAAAAAABAAAAAAAAAAEAAAQAAAAAAQAAFAAAAAABAAAIAAAAAAEAAAAAAAAAAQAABAAAAAABAAAIAAAAABxzdHNjAAAAAAAAAAEAAAABAAAACgAAAAEAAAA8c3RzegAAAAAAAAAAAAAACgAAAt0AAAAOAAAADAAAAAwAAAAMAAAAFAAAAA4AAAAMAAAADAAAABQAAAAUc3RjbwAAAAAAAAABAAAD4QAAAGF1ZHRhAAAAWW1ldGEAAAAAAAAAIWhkbHIAAAAAAAAAAG1kaXJhcHBsAAAAAAAAAAAAAAAALGlsc3QAAAAkqXRvbwAAABxkYXRhAAAAAQAAAABMYXZmNjEuNy4xMDMAAAAIZnJlZQAAA2VtZGF0AAACrgYF//+q3EXpvebZSLeWLNgg2SPu73gyNjQgLSBjb3JlIDE2NCByMzEwOCAzMWUxOWY5IC0gSC4yNjQvTVBFRy00IEFWQyBjb2RlYyAtIENvcHlsZWZ0IDIwMDMtMjAyMyAtIGh0dHA6Ly93d3cudmlkZW9sYW4ub3JnL3gyNjQuaHRtbCAtIG9wdGlvbnM6IGNhYmFjPTEgcmVmPTMgZGVibG9jaz0xOjA6MCBhbmFseXNlPTB4MzoweDExMyBtZT1oZXggc3VibWU9NyBwc3k9MSBwc3lfcmQ9MS4wMDowLjAwIG1peGVkX3JlZj0xIG1lX3JhbmdlPTE2IGNocm9tYV9tZT0xIHRyZWxsaXM9MSA4eDhkY3Q9MSBjcW09MCBkZWFkem9uZT0yMSwxMSBmYXN0X3Bza2lwPTEgY2hyb21hX3FwX29mZnNldD0tMiB0aHJlYWRzPTIgbG9va2FoZWFkX3RocmVhZHM9MSBzbGljZWRfdGhyZWFkcz0wIG5yPTAgZGVjaW1hdGU9MSBpbnRlcmxhY2VkPTAgYmx1cmF5X2NvbXBhdD0wIGNvbnN0cmFpbmVkX2ludHJhPTAgYmZyYW1lcz0zIGJfcHlyYW1pZD0yIGJfYWRhcHQ9MSBiX2JpYXM9MCBkaXJlY3Q9MSB3ZWlnaHRiPTEgb3Blbl9nb3A9MCB3ZWlnaHRwPTIga2V5aW50PTI1MCBrZXlpbnRfbWluPTEwIHNjZW5lY3V0PTQwIGludHJhX3JlZnJlc2g9MCByY19sb29rYWhlYWQ9NDAgcmM9Y3JmIG1idHJlZT0xIGNyZj0yMy4wIHFjb21wPTAuNjAgcXBtaW49MCBxcG1heD02OSBxcHN0ZXA9NCBpcF9yYXRpbz0xLjQwIGFxPTE6MS4wMACAAAAAJ2WIhAAR//7n4/wKbXzEcTp2GPr31tdyoujXHtijNqS8fduEPbEZ/QAAAApBmiRsQQ/+qlfeAAAACEGeQniHfwW9AAAACAGeYXRDfwd8AAAACAGeY2pDfwd9AAAAEEGaaEmoQWiZTAh3//6pnTUAAAAKQZ6GRREsO/8FvQAAAAgBnqV0Q38HfQAAAAgBnqdqQ38HfAAAABBBmqlJqEFsmUwIb//+p4+I")
PHOTO=base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jr0QAAAAASUVORK5CYII=")
def uid():return str(uuid.uuid4())
def check(x,msg):
    if not x:raise RuntimeError(msg)
def payload(kind,cid,data,**kw):
    return {"kind":kind,"creation_id":cid,"size":len(data),"sha256":hashlib.sha256(data).hexdigest(),"consent":True,
            "policy_version":m.POLICY,"download_receipt_id":uid(),"save_method":"android_verified_download"}|kw

async def main():
    os.environ["NENE_MEDIA_RETENTION_ENABLED"]="true"
    os.environ["NENE_MEDIA_RETENTION_CLEANUP_ENABLED"]="true"
    os.environ["NENE_MEDIA_RETENTION_CUTOVER_UTC"]=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()
    owner,other=uid(),uid();current=[owner];keys=[];phones={}
    async def synthetic_owner():return current[0]
    async def direct_owner(request):return current[0]
    async def no_limit(*args,**kwargs):pass
    server.app.dependency_overrides[m.get_authenticated_user_id]=synthetic_owner
    server.app.dependency_overrides[photo_design.get_authenticated_user_id]=synthetic_owner
    server.get_authenticated_user_id=direct_owner
    server.enforce_rate_limit=no_limit
    m.enforce_rate_limit=no_limit
    await database.start_database()
    try:
      await database.initialize_schema();await wallet_store.initialize_wallet_schema()
      await story_store.initialize_story_schema();await photo_design.initialize_schema();await m.initialize_schema()
      for user in (owner,other):await database.execute("INSERT INTO users(id) VALUES(%s)",(user,))
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url="http://synthetic.test") as http:
       async def create(kind="video",old=False,gen_type="text-to-video"):
        cid=uid()
        if kind=="photo":
          aid=uid();key=f"source-images/{owner}/{aid}.png";data=PHOTO
        else:key=f"generations/{cid}/video.mp4";data=VIDEO
        check(await asyncio.to_thread(m.metadata,key) is None,"Synthetic key already exists")
        keys.append(key)
        if kind=="photo":
          stored=await asyncio.to_thread(media_storage.upload_source_image,data,owner,aid)
          await database.execute("""INSERT INTO photo_design_quotes(id,user_id,source_key,prompt,credit_cost,result_key)
             VALUES(%s,%s,'synthetic-only','synthetic',30,%s)""",(cid,owner,key))
          await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,operation_key)
             VALUES(%s,%s,'photo_design_charge',-30,%s)""",(uid(),owner,"photo-design:"+cid))
        else:
          with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"fixture.mp4";p.write_bytes(data)
            stored=await asyncio.to_thread(media_storage.upload_video_file,str(p),cid)
          created=datetime.now(timezone.utc)-timedelta(days=3 if old else 0)
          await database.execute("""INSERT INTO generations(id,user_id,provider,generation_type,status,request,result,created_at,completed_at)
             VALUES(%s,%s,'mock',%s,'succeeded','{}',jsonb_build_object('object_key',%s::text),%s,now())""",(cid,owner,gen_type,key,created))
        check(stored["object_key"]==key,"Unexpected object key")
        meta=await asyncio.to_thread(m.metadata,key)
        check(meta and meta[:2]==(len(data),hashlib.sha256(data).hexdigest()),"Trusted actual S3 HEAD metadata mismatch")
        url=(media_storage.create_signed_source_image_url(key) if kind=="photo" else media_storage.create_signed_download_url(key))
        async with httpx.AsyncClient(timeout=20,follow_redirects=False,trust_env=False) as client:
            read=await client.get(url)
        check(read.status_code==200 and read.content==data,"Actual signed S3 transfer mismatch")
        phones[cid]=read.content
        return cid,key,data
       async def schedule(kind,cid,data,**kw):
        return await http.post("/api/storage/device-only",json=payload(kind,cid,data,**kw))
       async def due(kind,cid):
        # Disposable CI database only. Accelerate, without changing server clock.
        await database.execute("UPDATE media_retention_intents SET confirmed_at=now()-interval '96 hours',delete_after=now() WHERE user_id=%s AND kind=%s AND creation_id=%s",(owner,kind,cid))
       v,vkey,vd=await create();p,pkey,pd=await create("photo")
       old,oldkey,od=await create(old=True);partial,partialkey,part=await create(gen_type="ai-video-edit")
       dependent,dkey,dd=await create();cancelled,ckey,cd=await create("photo")
       print("PASS: exact app upload and signed readback of six synthetic private S3 objects")
       check((await http.get("/api/storage/status")).json()["device_retention_enabled"],"Staging status inactive")
       for kind,cid,data in [("video",v,vd),("photo",p,pd)]:
        check((await http.get(f"/api/storage/eligible/{kind}/{cid}")).json()["eligible"],"Eligibility denied")
        first=await schedule(kind,cid,data);check(first.status_code==200,"Schedule failed")
        again=await schedule(kind,cid,data);check(again.json()==first.json(),"Duplicate moved deadline")
        check(await m.process_one(owner,kind,cid,dry_run=False)=="not_due","Early removal")
       check((await schedule("video",old,od)).status_code==409,"Legacy not protected")
       check((await schedule("video",partial,part)).status_code==409,"Partial AI edit not protected")
       current[0]=other;check((await schedule("video",v,vd)).status_code==409,"Owner isolation")
       current[0]=owner
       check((await schedule("video",dependent,dd,size=len(dd)-1)).status_code==409,"Incomplete transfer accepted")
       check((await schedule("video",dependent,dd)).status_code==200,"Dependency fixture scheduling")
       await database.execute("""INSERT INTO generations(id,user_id,provider,generation_type,status,request)
          VALUES(%s,%s,'mock','lip-sync','queued',jsonb_build_object('source_video_id',%s::text))""",(uid(),owner,dependent))
       check((await schedule("photo",cancelled,cd)).status_code==200,"Cancel fixture scheduling")
       check((await http.post("/api/storage/cancel-expiry",json={"kind":"photo","creation_id":cancelled})).json()["state"]=="cancelled","Cancellation failed")
       await due("video",dependent);await due("photo",cancelled)
       check(await m.process_one(owner,"video",dependent,dry_run=False)=="protected","Dependent file not protected")
       check(await m.process_one(owner,"photo",cancelled,dry_run=False)=="not_due","Cancelled file not protected")
       check(all(await asyncio.gather(*(asyncio.to_thread(m.metadata,k) for k in (dkey,ckey,oldkey,partialkey)))),"Protected file missing")
       print("PASS: actual API blocks incomplete, wrong account, legacy and partial media; cancellation and dependency retained")
       for kind,cid,data,key in [("video",v,vd,vkey),("photo",p,pd,pkey)]:
        await due(kind,cid)
        check(await m.process_one(owner,kind,cid)=="would_purge","dry run failed")
        check(await asyncio.to_thread(m.metadata,key) is not None,"dry run removed file")
        check(await m.process_one(owner,kind,cid,dry_run=False)=="purged","Real S3 delete failed")
        check(await asyncio.to_thread(m.metadata,key) is None and phones[cid]==data,"Downloaded copy changed or cloud deletion absent")
       video_list=await http.get("/api/generations?include_expired=true")
       check(any(x["id"]==v and x.get("cloud_expired") for x in video_list.json()["videos"]),"Expired video guidance missing")
       check((await http.get(f"/api/generations/{v}/media-url")).status_code==410,"Expired playback not rejected")
       # Override uses a Request-free dependency; photos list is owner-scoped.
       photo_list=await http.get("/api/photo-design/edits?include_expired=true")
       check(any(x["id"]==p and x.get("cloud_expired") for x in photo_list.json()["edits"]),"Expired photo guidance missing")
       print("PASS: exact app removed verified photo/video after accelerated 96-hour boundary; phone copies intact; expired state visible")
    finally:
      for key in keys:
        try:
         if await asyncio.to_thread(m.metadata,key) is not None:
          check(await asyncio.to_thread(m.delete_exact,key),"Synthetic object cleanup failed")
        except Exception as e:
         print("Staging synthetic cleanup requires review:",type(e).__name__)
         raise
      await database.close_database()
      print("PASS: all synthetic S3 keys cleaned up")
if __name__=="__main__":asyncio.run(main())
