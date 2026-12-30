"""Private fast path: same authenticated user and wallet lock; avoid redundant writes and zero-credit work."""
from decimal import Decimal
from fastapi import APIRouter,Depends,HTTPException,Response
import database
from auth import get_authenticated_user_id
from paid_access import spendable_balances
router=APIRouter(prefix="/api/account")
READ="""
 SELECT w.available_credits,w.reserved_credits,w.lifetime_consumed,a.terms_version,a.accepted_at
 FROM wallets w LEFT JOIN account_agreements a ON a.user_id=w.user_id
 WHERE w.user_id=%s FOR UPDATE OF w
"""
@router.get('/startup')
async def snapshot(response:Response,user_id:str=Depends(get_authenticated_user_id)):
 response.headers['Cache-Control']='private, no-store';response.headers['Vary']='Authorization'
 if not database.database_configured() or database._pool is None:
    raise HTTPException(503,'Account setup storage is unavailable.')
 async with database._pool.connection() as conn:
  async with conn.transaction():
   row=await (await conn.execute(READ,(user_id,))).fetchone()
   if not row:
    await conn.execute("INSERT INTO wallets(user_id) VALUES(%s) ON CONFLICT(user_id) DO NOTHING",(user_id,))
    row=await (await conn.execute(READ,(user_id,))).fetchone()
   if not row:raise HTTPException(503,'Account storage is temporarily unavailable.')
   # Exact algebraic equivalence: paid_access caps BOTH answers at
   # nonnegative available_credits. Under the existing wallet lock,
   # a zero cap always means both results are zero.
   if Decimal(row['available_credits'])==0:paid=video=Decimal('0')
   else:paid,video=await spendable_balances(conn,user_id,row)
 return {'agreement':{'accepted':row['terms_version'] is not None,'agreement':{'terms_version':row['terms_version'],'accepted_at':row['accepted_at']} if row['terms_version'] is not None else None},
         'paid_wallet':{'ok':True,'paid_available_credits':str(paid),'video_available_credits':str(video),'free_generation':False}}
