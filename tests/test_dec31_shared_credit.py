import asyncio
from decimal import Decimal
from hashlib import sha256
import paid_access

D=Decimal
class Row:
    def __init__(self,row):self.row=row
    async def fetchone(self):return self.row
class Conn:
    def __init__(self,row):self.row=row;self.called=0
    async def execute(self,sql,params):self.called+=1;return Row(self.row)

def test_shared_grant_is_additive_scoped_and_consumed_once(monkeypatch):
    owner='test-owner';monkeypatch.setattr(paid_access,'DEC31_SHARED_OWNERS',{sha256(owner.encode()).hexdigest()})
    baseline={'available':194,'consumed':120,'reserved':0,'paid':0,'video':52,'edit':142,'used_video':120,'used_edit':0}
    conn=Conn({'baseline':baseline,'revoked':0})
    async def run():
        offset,floor=await paid_access.dec31_shared_entitlement(conn,owner,{'available_credits':D(224),'lifetime_consumed':D(120),'reserved_credits':D(0)},D(120),D(0))
        assert offset==0 and floor==(D(30),D(82),D(172))
        offset,floor=await paid_access.dec31_shared_entitlement(conn,owner,{'available_credits':D(194),'lifetime_consumed':D(150),'reserved_credits':D(0)},D(120),D(30))
        assert offset==0 and floor==(D(0),D(52),D(142))
        offset,floor=await paid_access.dec31_shared_entitlement(conn,owner,{'available_credits':D(194),'lifetime_consumed':D(120),'reserved_credits':D(30)},D(120),D(0))
        assert offset==30 and floor==(D(0),D(52),D(142))
        before=conn.called
        assert await paid_access.dec31_shared_entitlement(conn,'other',{},0,0)==(0,(0,0,0))
        assert conn.called==before
        conn.row['revoked']=30
        offset,floor=await paid_access.dec31_shared_entitlement(conn,owner,{'available_credits':D(194),'lifetime_consumed':D(120),'reserved_credits':D(0)},D(120),D(0))
        assert offset==0 and floor==(D(0),D(52),D(142))
        conn.row['baseline']['edit']=999
        assert await paid_access.dec31_shared_entitlement(conn,owner,{'available_credits':D(194),'lifetime_consumed':D(120),'reserved_credits':D(0)},D(120),D(0))==(0,(0,0,0))
    asyncio.run(run())
