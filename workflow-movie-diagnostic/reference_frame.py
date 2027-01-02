from pathlib import Path
from io import BytesIO
import hashlib,json,subprocess
from PIL import Image
MAX_SOURCE=64*1024*1024
MAX_IMAGE=7*1024*1024
def extract_reference(path,ratio,expected_sha):
    if ratio not in ('16:9','9:16') or not path.is_file() or path.is_symlink() or not 12<=path.stat().st_size<=MAX_SOURCE:raise ValueError('invalid scene source')
    with path.open('rb') as f:
        if f.read(8)[4:8]!=b'ftyp':raise ValueError('scene is not MP4')
        f.seek(0)
        if hashlib.file_digest(f,'sha256').hexdigest()!=expected_sha:raise ValueError('source integrity')
    cmd=['ffprobe','-v','error','-protocol_whitelist','file,pipe','-show_entries','format=duration:stream=codec_type,width,height','-of','json',str(path)]
    info=json.loads(subprocess.run(cmd,check=True,capture_output=True,timeout=20).stdout)
    secs=float(info.get('format',{}).get('duration',0))
    stream=next((v for v in info.get('streams',[]) if v.get('codec_type')=='video'),None)
    if not stream or not 29<=secs<=32 or not 1<=stream['width']<=4096 or not 1<=stream['height']<=4096:raise ValueError('invalid scene video')
    # Fixed exact 16:9 or 9:16 dimensions for provider image-to-video.
    w,h=(864,486) if ratio=='16:9' else (486,864)
    # Seek a little before the end; a frame must actually be decoded.
    cmd=['ffmpeg','-nostdin','-v','error','-protocol_whitelist','file,pipe','-threads','1','-ss',str(max(0,secs-.12)),'-i',str(path),'-frames:v','1','-an','-vf',f'scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1','-c:v','mjpeg','-q:v','2','-f','image2pipe','pipe:1']
    raw=subprocess.run(cmd,check=True,capture_output=True,timeout=45).stdout
    if not 12<=len(raw)<=MAX_IMAGE or raw[:3]!=b'\xff\xd8\xff':raise ValueError('reference output invalid')
    with Image.open(BytesIO(raw)) as im:
        if im.format!='JPEG' or im.size!=(w,h):raise ValueError('reference shape invalid')
        im.verify()
    return raw
