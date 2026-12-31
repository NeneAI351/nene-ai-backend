import base64
import io
import time
import uuid
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from PIL import Image
from pydantic import ValidationError
import support_feedback as feedback

def jpeg_data():
    im=Image.new("RGB",(300,200),"gold")
    b=io.BytesIO();exif=im.getexif();exif[270]="PRIVATE_METADATA"
    im.save(b,format="JPEG",exif=exif)
    return "data:image/jpeg;base64,"+base64.b64encode(b.getvalue()).decode()

@pytest.mark.parametrize("value",[{"category":"not-a-category","message":"a"},{"category":"problem","message":""},
    {"category":"rating","message":"a"},{"category":"general","message":"x","rating":True},
    {"category":"problem","message":"x","admin":True}])
def test_feedback_validation(value):
    with pytest.raises(ValidationError):feedback.Feedback(request_id=uuid.uuid4(),**value)

def test_screenshot_is_safe_fresh_jpeg_and_metadata_removed():
    out=feedback.clean_screenshot(jpeg_data())
    with Image.open(io.BytesIO(out)) as im:
        assert im.format=="JPEG" and im.size==(300,200)
        assert not im.getexif() and "PRIVATE_METADATA" not in str(out)
    assert len(out)<=feedback.MAX_IMAGE
    for invalid in ["data:image/svg+xml;base64,AAAA","data:image/png;base64,aaaa","https://evil.invalid/location"]:
        with pytest.raises(HTTPException) as e:feedback.clean_screenshot(invalid)
        assert e.value.status_code==422

def test_recent_signed_totp_required_not_email_otp_or_fresh_token():
    now=10000
    assert feedback.recent_totp_seconds({"aal":"aal2","amr":[{"method":"totp","timestamp":now-30}]},now)==570
    for claims in [
        {"aal":"aal1","amr":[{"method":"totp","timestamp":now}]},
        {"aal":"aal2","amr":[{"method":"otp","timestamp":now}]},
        {"aal":"aal2","iat":now,"amr":[{"method":"totp","timestamp":now-601}]},
        {"aal":"aal2","amr":[{"method":"totp","timestamp":now+1}]},
        {"aal":"aal2","amr":[{"method":"totp","timestamp":"10000"}]},
        {"aal":"aal2","amr":None},
    ]:assert feedback.recent_totp_seconds(claims,now)==0

@pytest.mark.asyncio
async def test_all_feedback_and_admin_routes_require_real_authenticated_identity():
    app=FastAPI();app.include_router(feedback.router)
    rid=str(uuid.uuid4())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as c:
        for method,path,body in [
            ("GET","support-admin/access",None),("GET","support-admin/analytics",None),("POST","support-admin/reports/search",{}),
            ("GET","support-admin/reports/"+rid,None),("GET","support-admin/reports/"+rid+"/screenshot",None),
            ("PATCH","support-admin/reports/"+rid,{"status":"closed"}),("GET","feedback/"+rid+"/screenshot",None),
            ("POST","feedback",{"request_id":rid,"message":"test","category":"problem"})]:
            r=await c.request(method,"/api/account/"+path,headers={"X-User-ID":feedback.OWNER_ID},**({"json":body} if body is not None else {}))
            assert r.status_code==401
