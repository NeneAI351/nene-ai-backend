import hashlib,subprocess,uuid
from pathlib import Path
from io import BytesIO
from PIL import Image
import pytest
from movie_continuity import asset_id
from movie_continuity_worker import extract_reference
def test_last_frame_reference_is_actual_last_scene_frame(tmp_path):
    src=tmp_path/'synthetic.mp4'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=red:s=320x180:r=24:d=29',
                    '-f','lavfi','-i','color=c=blue:s=320x180:r=24:d=1','-filter_complex','[0:v][1:v]concat=n=2:v=1:a=0',
                    '-c:v','libx264','-threads','1','-an','-y',str(src)],check=True,timeout=30)
    h=hashlib.sha256(src.read_bytes()).hexdigest()
    for ratio,shape in [('16:9',(864,486)),('9:16',(486,864))]:
        img=Image.open(BytesIO(extract_reference(src,ratio,h)))
        assert img.size==shape
        r,g,b=img.getpixel((shape[0]//2,shape[1]//2))
        assert b>190 and r<35 and g<35
    with pytest.raises(ValueError):extract_reference(src,'16:9','f'*64)
def test_asset_id_is_stable_but_scoped_to_movie_scene_predecessor():
    movie,other,pred,pred2=[str(uuid.uuid4()) for _ in range(4)]
    first=asset_id(movie,1,pred)
    assert first==asset_id(movie,1,pred)
    assert len({first,asset_id(other,1,pred),asset_id(movie,2,pred),asset_id(movie,1,pred2)})==4

def test_continuity_strategy_is_bound_to_approved_plan_fingerprint():
    from movie_generation_plan import build_generation_plan
    owner,movie=str(uuid.uuid4()),str(uuid.uuid4())
    args=(owner,movie,5,['scene']*10,[1]*10,10,'16:9')
    old=build_generation_plan(*args)
    new=build_generation_plan(*args,continuity_strategy='previous_scene_frame_v1')
    assert old.fingerprint!=new.fingerprint
    with pytest.raises(ValueError):build_generation_plan(*args,continuity_strategy='unknown')
