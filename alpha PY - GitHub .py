#!/usr/bin/env python3
"""Project Alpha: public market-data research and paper trading. No order execution."""
import argparse, csv, datetime as dt, html, json, math, pathlib, sqlite3, time, urllib.request

ROOT=pathlib.Path(__file__).resolve().parent
GT='https://api.geckoterminal.com/api/v2/networks/solana/new_pools'
DEX='https://api.dexscreener.com/latest/dex/pairs/solana/'
VERSION='v1.0'

def get(url):
    req=urllib.request.Request(url,headers={'Accept':'application/json','User-Agent':'ProjectAlphaResearch/1.0'})
    with urllib.request.urlopen(req,timeout=20) as r: return json.load(r)

def num(x):
    try:
        v=float(x); return v if math.isfinite(v) else None
    except (ValueError,TypeError): return None

def at(d,*keys):
    for k in keys:
        if not isinstance(d,dict): return None
        d=d.get(k)
    return d

def chunks(seq,n):
    for i in range(0,len(seq),n): yield seq[i:i+n]

def normal(p,now):
    if p.get('chainId')!='solana': return None
    pair=p.get('pairAddress'); mint=at(p,'baseToken','address'); price=num(p.get('priceUsd'))
    if not pair or not mint or price is None or price<=0: return None
    created=num(p.get('pairCreatedAt'))
    return dict(pair=pair,mint=mint,symbol=str(at(p,'baseToken','symbol') or '?'),ts=now,price=price,
        liquidity=num(at(p,'liquidity','usd')),volume=num(at(p,'volume','m5')),
        buys=num(at(p,'txns','m5','buys')),sells=num(at(p,'txns','m5','sells')),
        change=num(at(p,'priceChange','m5')),age=(now-created/1000)/60 if created else None,
        cap=num(p.get('marketCap')),url=p.get('url') or '')

def score(s,prev):
    # These are unvalidated heuristic research filters, not a security audit.
    reasons=[]
    for k in ('liquidity','volume','buys','sells','change','age'):
        if s[k] is None: reasons.append('missing '+k)
    if reasons: return 0,reasons
    l,v,b,z,c,a=(s[k] for k in ('liquidity','volume','buys','sells','change','age'))
    if l<20000: reasons.append('liquidity below $20k')
    if not 5<=a<=180: reasons.append('pool age outside 5–180 min')
    if b+z<30: reasons.append('fewer than 30 transactions/5m')
    if b+z<=0 or b/(b+z)<.55: reasons.append('buy-count share below 55%')
    if not 0<c<=60: reasons.append('5m price change outside 0–60%')
    if v<2000: reasons.append('5m volume below $2k')
    if prev is None or s['ts']-prev['ts']>180: reasons.append('no recent prior observation')
    if prev and prev['liquidity'] and l<.85*prev['liquidity']: reasons.append('liquidity fell >15%')
    clip=lambda x:max(0,min(1,x))
    points=25*clip(l/80000)+25*clip((b/(b+z)-.5)/.25 if b+z else 0)+20*clip(v/15000)+15*clip(c/25)
    if prev and prev['liquidity'] and prev['price']:
        # Reserve USD growth can be price-driven, not proof of capital inflow.
        points+=15*clip((l/prev['liquidity']-1)/.15)
    return round(points),reasons

def connect(path):
    db=sqlite3.connect(path); db.row_factory=sqlite3.Row
    db.executescript('''CREATE TABLE IF NOT EXISTS snapshots(ts INTEGER,pair TEXT,mint TEXT,symbol TEXT,price REAL,liquidity REAL,volume REAL,buys REAL,sells REAL,change REAL,age REAL,cap REAL,url TEXT,score INTEGER,flags TEXT,PRIMARY KEY(ts,pair));
    CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY,mint TEXT UNIQUE,pair TEXT,symbol TEXT,signal_ts INTEGER,entry_ts INTEGER,entry REAL,stake REAL,status TEXT,exit_ts INTEGER,exit REAL,pnl REAL,reason TEXT,entry_liq REAL);
    CREATE TABLE IF NOT EXISTS scans(ts INTEGER PRIMARY KEY,discovered INTEGER,observed INTEGER,error TEXT);'''); return db

def rows(db,q,args=()): return [dict(x) for x in db.execute(q,args)]

def fetch(db,now):
    errors=[]
    try: discovered=get(GT+'?page=1').get('data',[])
    except Exception as e: discovered=[]; errors.append('discovery: '+str(e))
    ids=[at(x,'attributes','address') for x in discovered]; ids=[x for x in ids if x]
    tracked=[x['pair'] for x in rows(db,"SELECT pair FROM trades WHERE status IN ('pending','open','unpriced') UNION SELECT pair FROM snapshots WHERE ts>=? AND age<=180",(now-600,))]
    pairs=list(dict.fromkeys(tracked+ids)); result=[]
    for batch in chunks(pairs,30):
        try:
            data=get(DEX+','.join(batch))
            if not isinstance(data.get('pairs'),list): raise ValueError('missing pairs response')
            result.extend(data['pairs'])
        except Exception as e: errors.append(str(e))
    return len(ids),result,'; '.join(errors)

def process(db,raw,now,capital=1000,stake=20):
    ss={}
    for p in raw:
        s=normal(p,now)
        if not s: continue
        prev=db.execute('SELECT * FROM snapshots WHERE pair=? AND ts<? ORDER BY ts DESC LIMIT 1',(s['pair'],now)).fetchone()
        sc,flags=score(s,dict(prev) if prev else None); s.update(score=sc,flags=json.dumps(flags)); ss[s['pair']]=s
        db.execute('INSERT OR IGNORE INTO snapshots VALUES ('+','.join('?'*15)+')',tuple(s[k] for k in ('ts','pair','mint','symbol','price','liquidity','volume','buys','sells','change','age','cap','url','score','flags')))
    # Fixed 2% adverse execution assumption per side plus liquidity penalty.
    def haircut(s): return .02+min(.15,2*stake/max(1,s['liquidity'] or 1))
    for t in rows(db,"SELECT * FROM trades WHERE status IN ('pending','open','unpriced')"):
        s=ss.get(t['pair']); age=now-(t['entry_ts'] or t['signal_ts'])
        if t['status']=='pending':
            if age<=0: continue
            if age>180 or (s and (json.loads(s['flags']) or s['score']<70)):
                db.execute("UPDATE trades SET status='cancelled',reason='entry no longer eligible' WHERE id=?",(t['id'],)); continue
            if s:
                db.execute("UPDATE trades SET status='open',entry_ts=?,entry=?,entry_liq=? WHERE id=?",(now,s['price']*(1+haircut(s)),s['liquidity'],t['id']))
            continue
        if not s or s['liquidity'] is None:
            if age>=3600: db.execute("UPDATE trades SET status='unpriced',reason='missing data; reserved at zero until resolved' WHERE id=?",(t['id'],))
            continue
        if s['liquidity']<max(1000,.1*t['entry_liq']): exitp=0; why='liquidity collapse (conservative zero recovery)'
        else:
            exitp=s['price']*(1-haircut(s)); ret=exitp/t['entry']-1
            why='target' if ret>=.50 else 'stop' if ret<=-.20 else 'time exit' if age>=3600 or t['status']=='unpriced' else ''
        if why:
            pnl=t['stake']*(exitp/t['entry']-1)
            db.execute("UPDATE trades SET status='closed',exit_ts=?,exit=?,pnl=?,reason=? WHERE id=?",(now,exitp,pnl,why,t['id']))
    active=db.execute("SELECT COUNT(*),COALESCE(SUM(stake),0) FROM trades WHERE status IN ('pending','open','unpriced')").fetchone()
    realized=db.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE status='closed'").fetchone()[0]
    count,locked=active
    for s in sorted(ss.values(),key=lambda x:-x['score']):
        if count>=5 or capital+realized-locked<stake: break
        if s['score']<70 or json.loads(s['flags']): continue
        cur=db.execute("INSERT OR IGNORE INTO trades(mint,pair,symbol,signal_ts,stake,status) VALUES(?,?,?,?,?,'pending')",(s['mint'],s['pair'],s['symbol'],now,stake))
        if cur.rowcount: count+=1; locked+=stake
    db.commit(); return ss

def report(db,path,capital,mode):
    last=db.execute('SELECT MAX(ts) FROM snapshots').fetchone()[0]
    candidates=rows(db,'SELECT * FROM snapshots WHERE ts=? ORDER BY score DESC',(last,))
    trades=rows(db,'SELECT * FROM trades ORDER BY id DESC'); scans=rows(db,'SELECT * FROM scans ORDER BY ts DESC LIMIT 10')
    closed=[t for t in trades if t['status']=='closed']; net=sum(t['pnl'] for t in closed); unpriced=sum(t['stake'] for t in trades if t['status']=='unpriced'); active=[t for t in trades if t['status'] in ('open','pending','unpriced')]
    e=lambda x:html.escape(str(x if x is not None else '—'))
    def table(headers,data): return '<table><thead><tr>'+''.join('<th>'+e(h)+'</th>' for h in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+e(v)+'</td>' for v in r)+'</tr>' for r in data)+'</tbody></table>'
    stamp=dt.datetime.fromtimestamp(last,dt.timezone.utc).isoformat() if last else 'No data'
    out=f'''<!doctype html><html><meta charset="utf-8"><meta http-equiv="refresh" content="60"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Project Alpha</title><style>body{{font:15px system-ui;background:#101719;color:#e8efed;max-width:1200px;margin:auto;padding:24px}}h1{{letter-spacing:.12em}}small,p{{color:#b0c0ba}}.grid{{display:flex;flex-wrap:wrap;gap:12px}}.k{{background:#1c2829;padding:18px;min-width:140px;border-radius:8px}}b{{display:block;font-size:26px}}.scroll{{overflow:auto}}table{{border-collapse:collapse;width:100%;font-size:13px}}td,th{{padding:10px;text-align:left;border-bottom:1px solid #394746}}th{{color:#a7c5bc}}a{{color:#bde5d5}}</style><h1>PROJECT ALPHA / V1</h1><p>{e(mode)} · PAPER TRADING ONLY · latest snapshot {e(stamp)}</p><div class="grid"><div class="k">Realised P&amp;L<b>${net:,.2f}</b></div><div class="k">Closed trades<b>{len(closed)}</b></div><div class="k">Win rate<b>{sum(t['pnl']>0 for t in closed)/len(closed)*100 if closed else 0:.1f}%</b></div><div class="k">Active / pending<b>{len(active)}</b></div><div class="k">Unpriced exposure<b>${unpriced:,.2f}</b></div><div class="k">Starting paper capital<b>${capital:,.0f}</b></div></div><p>Scores are experimental. No contract, ownership, wallet independence or sellability verification. Realised P&amp;L excludes open positions; unpriced exposure may be lost in full. Simulated fills are not executable quotes.</p><h2>Latest observations</h2><div class="scroll">'''
    out+=table(['Token','Mint','Score','Liquidity $','5m volume $','Buys / sells','5m change %','Research flags'],[(s['symbol'],s['mint'],s['score'],s['liquidity'],s['volume'],f"{s['buys']} / {s['sells']}",s['change'],', '.join(json.loads(s['flags'])) or 'Heuristic eligible; security unverified') for s in candidates])+'</div><h2>Paper trade ledger</h2><div class="scroll">'
    out+=table(['Token','Status','Stake $','Entry','Exit','P&L $','Reason'],[(t['symbol'],t['status'],t['stake'],t['entry'],t['exit'],round(t['pnl'],2) if t['pnl'] is not None else None,t['reason']) for t in trades])+'</div><h2>Feed health</h2><div class="scroll">'+table(['UTC epoch','Discovered','Observed','Errors'],[(s['ts'],s['discovered'],s['observed'],s['error']) for s in scans])+'</div></html>'
    tmp=path.with_suffix('.tmp'); tmp.write_text(out,encoding='utf-8'); tmp.replace(path)
    with path.with_name('trades.csv').open('w',newline='',encoding='utf-8') as f:
        fields=[x[1] for x in db.execute('PRAGMA table_info(trades)')]; w=csv.DictWriter(f,fields); w.writeheader(); w.writerows(trades)

def fixture(now,price=1,liq=80000):
    return {'chainId':'solana','pairAddress':'DEMO_PAIR','baseToken':{'address':'DEMO_MINT','symbol':'DEMO'},'priceUsd':str(price),'pairCreatedAt':(now-900)*1000,'liquidity':{'usd':liq},'volume':{'m5':15000},'txns':{'m5':{'buys':80,'sells':20}},'priceChange':{'m5':25}}

def main():
    p=argparse.ArgumentParser(); p.add_argument('--demo',action='store_true'); p.add_argument('--once',action='store_true'); p.add_argument('--interval',type=int,default=60); args=p.parse_args()
    folder=ROOT/('demo_output' if args.demo else 'live_output'); folder.mkdir(exist_ok=True)
    if args.demo:
        db=connect(':memory:'); n=int(time.time());
        for i,(price,liq) in enumerate([(1,60000),(1,80000),(1,82000),(1.7,82000)]): process(db,[fixture(n+i*60,price,liq)],n+i*60)
        t=rows(db,'SELECT * FROM trades'); assert len(t)==1 and t[0]['status']=='closed' and t[0]['pnl']>0,t
        report(db,folder/'dashboard.html',1000,'SYNTHETIC DEMO — NOT LIVE DATA'); print('Demo passed:',folder/'dashboard.html'); return
    db=connect(folder/'alpha.sqlite'); print('Paper scanner running; dashboard:',folder/'dashboard.html',flush=True)
    while True:
        now=int(time.time()); err=''; discovered=0; observed=0
        try:
            discovered,raw,err=fetch(db,now); observed=len(process(db,raw,now))
        except Exception as ex: err=str(ex); db.rollback()
        db.execute('INSERT OR REPLACE INTO scans VALUES(?,?,?,?)',(now,discovered,observed,err)); db.commit(); report(db,folder/'dashboard.html',1000,'LIVE FEED / SIMULATED EXECUTION'); print(dt.datetime.now(dt.timezone.utc).isoformat(),observed,'observed',err,flush=True)
        if args.once: break
        time.sleep(max(60,args.interval))

if __name__=='__main__': main()
