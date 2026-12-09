"""Auditable, idempotent official settlement for simulated ledgers (never orders).

No weather observation or last-trade quote can finalize a payout here.
Historical manual exits at non-terminal prices are deliberately left alone.
"""
import json
from decimal import Decimal, ROUND_HALF_UP

import aiohttp
from db.database import get_pool
from services.official_outcomes import final_binary_outcome
from services.official_real_reconciler import fetch_gamma_markets, HTTP_TIMEOUT
from services.rules_parser import parse_market_rules

def cents(value):
    return Decimal(str(value)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)

def result_values(side, stake, price, outcome):
    stake, price = Decimal(str(stake)), Decimal(str(price))
    if side not in ('YES', 'NO') or outcome not in ('YES', 'NO') or not 0 < price < 1:
        raise ValueError('Invalid binary trade')
    pnl = cents(stake / price - stake if side == outcome else -stake)
    return pnl, (pnl / stake * 100 if stake else Decimal(0)), int(side == outcome)

async def audit(conn, table, key, before, after, reason):
    await conn.execute('''INSERT INTO resolution_correction_audit
        (table_name,row_key,before_row,after_row,reason)
        VALUES ($1,$2,$3::jsonb,$4::jsonb,$5)''', table, str(key),
        json.dumps(dict(before) if before else {}, default=str),
        json.dumps(after, default=str), reason)

async def apply_market(conn, market_id, payload):
    outcome = final_binary_outcome(payload)
    counts = {'markets':0,'resolutions':0,'calibration':0,'shadow':0,'paper':0,'invalid_trades':0}
    rules = parse_market_rules({}, payload)
    m = await conn.fetchrow('SELECT * FROM markets WHERE market_id=$1 FOR UPDATE', market_id)
    fields = ('station_code','station_name','resolution_source','resolution_url','timezone',
              'market_type','parse_confidence','is_tradeable','raw_rules')
    if m and any(m.get(k) != rules.get(k) for k in fields):
        after = {k:rules.get(k) for k in fields}
        await audit(conn,'markets',market_id,m,after,'official market rules')
        await conn.execute('UPDATE markets SET '+','.join(f'{k}=${i+2}' for i,k in enumerate(fields))+
                           ',updated_at=NOW() WHERE market_id=$1',market_id,*[after[k] for k in fields])
        counts['markets'] += 1
    if not outcome:
        return counts
    old = await conn.fetchrow('SELECT * FROM resolutions WHERE market_id=$1 FOR UPDATE',market_id)
    if not old or old['actual_outcome'] != outcome or old['source'] != 'polymarket_gamma' or old['actual_temp_c'] is not None:
        await audit(conn,'resolutions',market_id,old,{'outcome':outcome,'source':'polymarket_gamma'},'official final outcome; proxy temperature cleared')
        await conn.execute('''INSERT INTO resolutions (market_id,actual_temp_c,actual_outcome,source)
            VALUES ($1,NULL,$2,'polymarket_gamma') ON CONFLICT (market_id) DO UPDATE SET
            actual_temp_c=NULL, actual_outcome=$2, source='polymarket_gamma' ''',market_id,outcome)
        counts['resolutions'] += 1

    for table, kind in [('calibration_trades','calibration'),('near_miss_shadow_trades','shadow'),('paper_trades','paper')]:
        rows = await conn.fetch(f'SELECT * FROM {table} WHERE market_id=$1 FOR UPDATE',market_id)
        for row in rows:
            if kind=='paper' and row['status']!='open' and row['exit_price'] not in (Decimal(0),Decimal(1)):
                continue
            stake = row['size_usd'] if kind=='paper' else row['stake_usd']
            try:
                pnl,roi,exit_price = result_values(row['side'],stake,row['entry_price'],outcome)
            except (ValueError, ArithmeticError):
                counts['invalid_trades'] += 1
                continue
            status = ('resolved_win' if exit_price else 'resolved_loss') if kind=='shadow' else 'closed'
            pnl_key = 'pnl_usd' if kind=='shadow' else 'pnl'
            same = row['status']==status and row[pnl_key]==pnl
            if kind=='calibration':
                same = same and row['actual_outcome']==outcome and row['source']=='polymarket_gamma' and row['actual_temp_c'] is None
            elif kind=='shadow':
                same = same and row['outcome']==outcome
            else:
                same = same and row['exit_price']==exit_price
            if same:
                continue
            await audit(conn,table,row['id'],row,{'status':status,'pnl':str(pnl),'outcome':outcome},'official outcome reconciliation')
            if kind=='calibration':
                await conn.execute('''UPDATE calibration_trades SET status=$2,actual_temp_c=NULL,
                    actual_outcome=$3,exit_price=$4,pnl=$5,roi_pct=$6,source='polymarket_gamma',
                    resolved_at=COALESCE(resolved_at,NOW()) WHERE id=$1''',row['id'],status,outcome,exit_price,pnl,roi)
            elif kind=='shadow':
                await conn.execute('''UPDATE near_miss_shadow_trades SET status=$2,outcome=$3,
                    pnl_usd=$4,roi_pct=$5,resolved_at=COALESCE(resolved_at,NOW()) WHERE id=$1''',row['id'],status,outcome,pnl,roi)
            else:
                old_pnl = row['pnl'] or Decimal(0)
                was_open = row['status']=='open'
                old_win = 0 if was_open else int(old_pnl>0)
                old_loss = 0 if was_open else int(old_pnl<=0)
                await conn.execute('''UPDATE paper_trades SET status='closed',exit_price=$2,pnl=$3,
                    closed_at=COALESCE(closed_at,NOW()) WHERE id=$1''',row['id'],exit_price,pnl)
                # Delta preserves original seed capital and unrelated/manual cash changes.
                await conn.execute('''UPDATE portfolio SET bankroll=bankroll+$1,total_pnl=total_pnl+$1,
                    invested=invested-$2,win_count=win_count+$3,loss_count=loss_count+$4,
                    updated_at=NOW() WHERE user_id=$5 AND strategy_id=$6''',
                    pnl-old_pnl,stake if was_open else Decimal(0),int(pnl>0)-old_win,
                    int(pnl<=0)-old_loss,row['user_id'],row.get('strategy_id') or 1)
            counts[kind] += 1
    return counts

async def reconcile_official_paper(*, include_history=False, apply=True, market_ids=None):
    pool = await get_pool()
    async with pool.acquire() as conn:
        if market_ids is None:
            rows = await conn.fetch('''SELECT m.market_id FROM markets m
                LEFT JOIN official_resolution_checks ck ON ck.market_id=m.market_id
                WHERE m.end_date<NOW() AND (
                    EXISTS(SELECT 1 FROM resolutions r WHERE r.market_id=m.market_id) OR
                    EXISTS(SELECT 1 FROM calibration_trades c WHERE c.market_id=m.market_id) OR
                    EXISTS(SELECT 1 FROM near_miss_shadow_trades n WHERE n.market_id=m.market_id) OR
                    EXISTS(SELECT 1 FROM paper_trades p WHERE p.market_id=m.market_id))
                AND ($1 OR ck.checked_at IS NULL OR (NOT ck.final AND ck.checked_at<NOW()-INTERVAL '30 minutes'))
                ORDER BY ck.checked_at NULLS FIRST,m.end_date DESC LIMIT $2''',include_history,100000 if include_history else 100)
            market_ids = [r['market_id'] for r in rows]
    totals = dict(checked=len(market_ids),final=0,unavailable=0,markets=0,resolutions=0,calibration=0,shadow=0,paper=0,invalid_trades=0)
    async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
        for offset in range(0,len(market_ids),100):
            batch=market_ids[offset:offset+100]
            payloads = await fetch_gamma_markets(session,batch)
            for mid in batch:
                payload=payloads.get(str(mid))
                if not payload:
                    totals['unavailable']+=1
                    if apply:
                        # A missing endpoint must not monopolize every future batch.
                        async with pool.acquire() as conn:
                            await conn.execute('''INSERT INTO official_resolution_checks (market_id,final)
                                VALUES ($1,FALSE) ON CONFLICT(market_id) DO UPDATE SET checked_at=NOW()''',str(mid))
                    continue
                final=final_binary_outcome(payload) is not None
                totals['final']+=int(final)
                async with pool.acquire() as conn:
                    transaction=conn.transaction()
                    await transaction.start()
                    try:
                        # Same exact computation for preview and apply; preview rolls back all writes.
                        counts=await apply_market(conn,str(mid),payload)
                        for k,v in counts.items(): totals[k]+=v
                        await conn.execute('''INSERT INTO official_resolution_checks (market_id,final)
                            VALUES ($1,$2) ON CONFLICT(market_id) DO UPDATE SET final=$2,checked_at=NOW()''',str(mid),final)
                        if apply: await transaction.commit()
                        else: await transaction.rollback()
                    except BaseException:
                        await transaction.rollback()
                        raise
    return totals
