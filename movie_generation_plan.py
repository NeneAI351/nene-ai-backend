"""Immutable deterministic Story batches for the private Movie Studio candidate."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json, uuid
SCENE_SECONDS=30
CHAPTER_SCENES=10
ALLOWED_MINUTES=(5,10,15,30,60)

def _decimal(value):
    try:d=Decimal(str(value))
    except (InvalidOperation,TypeError,ValueError):raise ValueError("invalid confirmed amount") from None
    if not d.is_finite() or d<=0 or d.as_tuple().exponent<-2 or d>Decimal("1000000000"):raise ValueError("invalid confirmed amount")
    return d.quantize(Decimal('.01'))
def _id(value):
    if not isinstance(value,str) or str(uuid.UUID(value))!=value:raise ValueError("invalid owner/project identity")
    return value
@dataclass(frozen=True)
class SceneRequest:
    global_index:int
    chapter_index:int
    chapter_scene_index:int
    prompt:str
    credit_limit:Decimal
    request_key:str
@dataclass(frozen=True)
class ChapterRequest:
    index:int
    story_id:str
    request_key:str
    scenes:tuple[SceneRequest,...]
@dataclass(frozen=True)
class GenerationPlan:
    owner_id:str
    movie_id:str
    minutes:int
    aspect_ratio:str
    total_approved:Decimal
    chapters:tuple[ChapterRequest,...]
    fingerprint:str
    def ready_batch(self,completed:frozenset[str]):
        valid={s.request_key for c in self.chapters for s in c.scenes}
        if not completed<=valid:raise ValueError("completion belongs to another movie")
        for c in self.chapters:
            remaining=tuple(s for s in c.scenes if s.request_key not in completed)
            if remaining:return c.index,remaining
        return None
    def assert_reprice(self,latest_prices):
        values=tuple(_decimal(x) for x in latest_prices)
        scenes=tuple(s for c in self.chapters for s in c.scenes)
        if len(values)!=len(scenes):raise ValueError("incomplete price review")
        if any(n>s.credit_limit for n,s in zip(values,scenes)):raise ValueError("price changed; review before queueing")
        return sum(values,Decimal(0))
def build_generation_plan(owner_id,movie_id,minutes,scene_prompts,quoted_caps,total_approved,aspect_ratio="16:9",*,continuity_strategy=None):
    _id(owner_id);_id(movie_id)
    if type(minutes) is not int or minutes not in ALLOWED_MINUTES:raise ValueError("unsupported movie duration")
    if aspect_ratio not in {"16:9","9:16"}:raise ValueError("unsupported movie format")
    prompts=tuple(scene_prompts);caps=tuple(_decimal(v) for v in quoted_caps)
    count=minutes*60//SCENE_SECONDS
    approved=_decimal(total_approved)
    if len(prompts)!=count or len(caps)!=count:raise ValueError("incomplete movie plan")
    if any(not isinstance(p,str) or not p.strip() or len(p)>12000 for p in prompts):raise ValueError("invalid scene prompt")
    if sum(caps,Decimal(0))>approved:raise ValueError("movie exceeds approved amount")
    payload={"owner":owner_id,"movie":movie_id,"minutes":minutes,"aspect":aspect_ratio,"prompts":prompts,"caps":tuple(str(x) for x in caps),"approved":str(approved)}
    if continuity_strategy is not None:
        if continuity_strategy!="previous_scene_frame_v1":raise ValueError("invalid movie continuity strategy")
        payload["continuity_strategy"]=continuity_strategy
    fingerprint=sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    chapters=[]
    for start in range(0,count,CHAPTER_SCENES):
        i=start//CHAPTER_SCENES
        story_id=str(uuid.uuid5(uuid.UUID(movie_id),f"{owner_id}:{fingerprint}:chapter:{i}"))
        scenes=tuple(SceneRequest(j,i,j-start,prompts[j],caps[j],f"movie:{movie_id}:{fingerprint[:24]}:scene:{j}") for j in range(start,start+CHAPTER_SCENES))
        chapters.append(ChapterRequest(i,story_id,f"movie:{movie_id}:{fingerprint[:24]}:chapter:{i}",scenes))
    return GenerationPlan(owner_id,movie_id,minutes,aspect_ratio,approved,tuple(chapters),fingerprint)
