"""GlassBox V7. Paper automation, scoped ML, manual exchange bridge and automated India Demo sessions."""
from __future__ import annotations
import csv, io, json, os, sqlite3, threading, time, hmac, hashlib
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import quote
import httpx
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core import (INTERVALS, STRATEGIES, DEFAULT_RISK, validate_strategy, finite_num,
                  signals, market_regime, proposed_entry, price_inputs, fill_price, pnl_usd, backtest,
                  is_v5, slip_pct, fee_rate_from_product, entry_stop_target)
from rule_engine import evaluate_rules, describe
from ml_model import predict_risk, artifact_dir, metadata as ml_metadata
import nemotron
import host_security
import exchange

ROOT=Path(__file__).resolve().parent
IST=ZoneInfo('Asia/Kolkata')
POLL_SECONDS=15
# Windows OneDrive Desktop may sync/lock SQLite WAL files. Keep volatile state in local AppData.
DATA=(Path(os.environ['LOCALAPPDATA'])/'GlassBoxPaperV3' if os.name=='nt' and os.environ.get('LOCALAPPDATA') else ROOT/'storage')
DATA.mkdir(parents=True,exist_ok=True)
DB_PATH=Path(os.environ.get('GLASSBOX_DB',str(DATA/'glassbox.sqlite3')))
# Delta credentials are accepted only through the user-scoped Exchange Connection.
def load_local_env():
    """Load allowed deployment variables and optional NVIDIA configuration only."""
    env_file=ROOT/'.env'
    if env_file.exists():
        for line in env_file.read_text(encoding='utf-8-sig').splitlines():
            line=line.strip()
            if not line or line.startswith('#') or '=' not in line: continue
            k,v=line.split('=',1)
            if k.strip() in ('NVIDIA_API_KEY','NVIDIA_MODEL','GLASSBOX_HOSTED','GLASSBOX_JUDGE_MODE','GLASSBOX_ACCESS_PASSWORD','GLASSBOX_ALLOW_LIVE_TRADING'):
                os.environ.setdefault(k.strip(),v.strip().strip('"').strip("'"))
load_local_env()
DEMO_HOST='https://cdn-ind.testnet.deltaex.org'
PUBLIC_HOST='https://api.india.delta.exchange'
DELTA_HOST=PUBLIC_HOST

class MarketError(RuntimeError):pass

class DeltaMarket:
    def __init__(self,host=DELTA_HOST):
        if host not in ('https://api.india.delta.exchange',DEMO_HOST):raise RuntimeError('Invalid Delta market host.')
        self.host=host
        self.http=httpx.Client(timeout=httpx.Timeout(12),trust_env=False,headers={'Accept':'application/json','User-Agent':'GlassBoxTechfestPaper/1.0'})
        self.cache={};self.cache_lock=threading.RLock()
    def get(self,path:str,params:dict|None=None,ttl:float=0):
        key=(path,tuple(sorted((params or {}).items())))
        with self.cache_lock:
            found=self.cache.get(key)
            if found and time.time()-found[0]<ttl:return found[1]
        try:
            r=self.http.get(self.host+path,params=params)
            r.raise_for_status();body=r.json()
            if not isinstance(body,dict) or body.get('success') is not True:
                raise MarketError('Delta returned an unsuccessful or unexpected response.')
            result=body.get('result')
            with self.cache_lock:
                if ttl:self.cache[key]=(time.time(),(result,body.get('meta') or {}))
            return result,body.get('meta') or {}
        except (httpx.HTTPError,ValueError) as e:
            raise MarketError(f'Delta public API unavailable for {path}: {str(e)[:160]}') from None
    def product(self,symbol:str)->dict:
        if not isinstance(symbol,str) or not symbol or len(symbol)>80 or not all(x.isalnum() or x in '-_' for x in symbol):raise ValueError('Invalid Delta symbol.')
        data,_=self.get('/v2/products/'+quote(symbol,safe=''),ttl=600)
        if not isinstance(data,dict):raise MarketError('Product response has no product details.')
        return data
    def ticker(self,symbol:str)->dict:
        if not isinstance(symbol,str) or not symbol or len(symbol)>80 or not all(x.isalnum() or x in '-_' for x in symbol):raise ValueError('Invalid Delta symbol.')
        data,_=self.get('/v2/tickers/'+quote(symbol,safe=''),ttl=5)
        if not isinstance(data,dict):raise MarketError('No Delta ticker available for this contract.')
        return data
    def candles(self,symbol:str,tf:str,count=350)->list[dict]:
        if tf not in INTERVALS:raise ValueError('Invalid timeframe.')
        count=max(80,min(1200,int(count)));now=int(time.time());step=INTERVALS[tf]
        data,_=self.get('/v2/history/candles',params={'symbol':symbol,'resolution':tf,
                     'start':now-(count+12)*step,'end':now},ttl=max(8,min(45,step/5)))
        if not isinstance(data,list):raise MarketError('Delta did not return candle records.')
        bars=[]
        for row in data:
            try:
                b={k:float(row[k]) for k in ('open','high','low','close')};b['volume']=float(row.get('volume') or 0);b['time']=int(row['time'])
                if b['close']<=0 or b['open']<=0 or b['high']<=0 or b['low']<=0:continue
                bars.append(b)
            except (TypeError,KeyError,ValueError):continue
        # Only finished candles are used for trading/model/backtesting.
        bars=sorted({b['time']:b for b in bars if b['time']+step<=now-2}.values(),key=lambda b:b['time'])
        return bars[-count:]
    def catalog(self,kind:str,underlying:str)->list[dict]:
        if kind not in ('futures','options'):raise ValueError('Select futures or options.')
        if not isinstance(underlying,str) or not 2<=len(underlying)<=12 or not underlying.isalnum() or underlying!=underlying.upper():raise ValueError('Enter a valid uppercase underlying such as BTC or ETH.')
        if kind=='options':
            # Prefer dedicated live option chain, already filtered by the underlying.
            try:
                opts,_=self.get('/v2/tickers',{'contract_types':'call_options,put_options',
                                   'underlying_asset_symbols':underlying},ttl=90)
                if isinstance(opts,list) and opts:
                    out=[]
                    for t in opts:
                        symbol=t.get('symbol','');ct=t.get('contract_type','')
                        if ct not in ('call_options','put_options') or not symbol.startswith(('C-'+underlying+'-','P-'+underlying+'-')):continue
                        if t.get('product_trading_status') not in ('operational',None):continue
                        out.append({'symbol':symbol,'name':str(t.get('description') or symbol)[:130],
                                    'contract_type':ct,'strike':None,'expiry':None,
                                    'contract_value':t.get('contract_value'),'product_id':t.get('product_id'),'tick_size':t.get('tick_size')})
                    if out:return self._sort_option_contracts(out,underlying)
            except MarketError:
                pass  # Fall back to paginated products.
        types='perpetual_futures,futures' if kind=='futures' else 'call_options,put_options'
        found=[];cursor=None;used=set()
        for page in range(20):
            pars={'contract_types':types,'states':'live','page_size':100}
            if cursor:pars['after']=cursor
            rows,meta=self.get('/v2/products',pars,ttl=180)
            if not isinstance(rows,list):break
            for p in rows:
                symbol=p.get('symbol') or ''
                under=p.get('underlying_asset') or {}
                u=under.get('symbol','') if isinstance(under,dict) else ''
                if u!=underlying and not (kind=='options' and symbol.startswith(('C-'+underlying+'-','P-'+underlying+'-'))):continue
                ct=p.get('contract_type','')
                if (kind=='futures' and ct not in ('perpetual_futures','futures')) or (kind=='options' and ct not in ('call_options','put_options')):continue
                state=p.get('state')
                if state not in ('live',None):continue
                found.append({'symbol':symbol,'name':str(p.get('description') or symbol)[:130],
                              'contract_type':ct,'strike':p.get('strike_price'),
                              'expiry':p.get('settlement_time'),'contract_value':p.get('contract_value'),
                              'product_id':p.get('id'),'tick_size':p.get('tick_size')})
            nxt=meta.get('after')
            if not nxt or nxt in used or not rows:break
            used.add(nxt);cursor=nxt
        if kind=='options':return self._sort_option_contracts(found,underlying)
        found.sort(key=lambda p:(p['contract_type']!='perpetual_futures',p['symbol']))
        return found[:300]
    def _sort_option_contracts(self,rows,underlying):
        import re
        from datetime import datetime as dt
        spot=None
        try:spot=float(self.ticker(underlying+'USD').get('spot_price') or 0)
        except (MarketError,ValueError,TypeError):pass
        def key(p):
            m=re.match(r'^[CP]-[A-Z]+-(\d+(?:\.\d+)?)-(\d{6})$',p['symbol'])
            if not m:return ('99999999',999999999,p['symbol'])
            try:date=dt.strptime(m.group(2),'%d%m%y').strftime('%Y%m%d')
            except ValueError:date='99999999'
            strike=float(m.group(1))
            return (date,abs(strike-spot) if spot else strike,p['symbol'])
        return sorted(rows,key=key)[:300]

market=DeltaMarket()

class Store:
    def __init__(self):
        self.lock=threading.RLock()
        DB_PATH.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(str(DB_PATH),check_same_thread=False,timeout=15)
        self.db.row_factory=sqlite3.Row
        with self.lock:
            self.db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS strategies(id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL, created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY AUTOINCREMENT,strategy_id INTEGER NOT NULL, principal_usd REAL NOT NULL,
                    principal_display REAL NOT NULL,currency TEXT NOT NULL,fx REAL NOT NULL,cash_usd REAL NOT NULL,
                    state TEXT NOT NULL, requested_lots INTEGER NOT NULL,last_bar INTEGER NOT NULL DEFAULT 0,position TEXT,
                    created TEXT NOT NULL,error TEXT DEFAULT '',last_regime TEXT DEFAULT '{}',last_quote TEXT DEFAULT '{}');
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,session_id INTEGER NOT NULL,
                    when_utc TEXT NOT NULL,category TEXT NOT NULL,detail TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS preferences(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_trades(id INTEGER PRIMARY KEY AUTOINCREMENT,session_id INTEGER NOT NULL,
                    when_utc TEXT NOT NULL,direction TEXT NOT NULL,qty INTEGER NOT NULL,entry REAL NOT NULL,exit REAL NOT NULL,
                    gross REAL NOT NULL,fee REAL NOT NULL,net REAL NOT NULL,reason TEXT NOT NULL);''')
            self.db.commit()
    def fetch(self,sql,params=()):
        with self.lock:return [dict(x) for x in self.db.execute(sql,params).fetchall()]
    def strategy(self,sid):
        x=self.fetch('SELECT * FROM strategies WHERE id=?',(sid,))
        if not x:raise ValueError('Strategy not found.')
        return dict(json.loads(x[0]['data']),id=sid)
    def all_strategies(self):return [dict(json.loads(r['data']),id=r['id']) for r in self.fetch('SELECT * FROM strategies ORDER BY id DESC')]
    def session(self,sid):
        x=self.fetch('SELECT * FROM sessions WHERE id=?',(sid,))
        if not x:raise ValueError('Paper session not found.')
        r=x[0]
        for key in ('position','last_regime','last_quote'):
            r[key]=json.loads(r[key]) if r[key] else (None if key=='position' else {})
        return r
    def sessions(self):return [self.session(x['id']) for x in self.fetch('SELECT id FROM sessions ORDER BY id DESC')]
    def event(self,sid,category,details):
        self.db.execute('INSERT INTO events(session_id,when_utc,category,detail) VALUES(?,?,?,?)',
                        (sid,datetime.now(timezone.utc).isoformat(timespec='seconds'),category,json.dumps(details,allow_nan=False,default=str)))
    def trades(self,sid):return self.fetch('SELECT * FROM paper_trades WHERE session_id=? ORDER BY id DESC LIMIT 200',(sid,))

GLOBAL_FIELDS={'max_risk_usd':(0.01,1e9),'max_leverage':(1,200),'max_daily_loss_usd':(0.01,1e9),'max_margin_pct':(.1,100),
               'max_risk_pct':(.01,25),'max_daily_loss_pct':(.1,75)}  # legacy V4 compatibility

def global_risk():
    rows=store.fetch('SELECT value FROM preferences WHERE key=?',('global_risk',))
    return json.loads(rows[0]['value']) if rows else {}

def effective_strategy(st):
    caps=global_risk()
    if not caps:return st
    result=dict(st,risk=dict(st['risk']))
    if is_v5(st['risk']):
        for g,k in [('max_risk_usd','risk_usd'),('max_leverage','leverage'),('max_daily_loss_usd','daily_loss_usd')]:
            if g in caps:result['risk'][k]=min(result['risk'][k],caps[g])
        # Legacy global percent caps remain enforceable on old V4 strategies.
    else:
        for g,k in [('max_risk_pct','risk_pct'),('max_leverage','leverage'),('max_daily_loss_pct','daily_loss_pct')]:
            if g in caps:result['risk'][k]=min(result['risk'][k],caps[g])
    if st['kind']=='options':result['risk']['leverage']=1
    return result

store=Store()

def is_valid_for_strategy(strategy:dict,product:dict):
    ct=product.get('contract_type')
    valid=(ct in ('perpetual_futures','futures') if strategy['kind']=='futures' else ct in ('call_options','put_options'))
    if not valid:raise ValueError(f'Contract type {ct} does not match your selected market {strategy["kind"]}.')
    if product.get('trading_status') not in ('operational',None):raise ValueError('This contract is not currently trading.')
    return True

def user_currency(body:dict):
    currency=body.get('currency','USD')
    if currency not in ('USD','INR'):raise ValueError('Currency must be USD or INR.')
    principal=finite_num(body.get('principal'),'Principal amount',1,1e10)
    fx=1.0
    if currency=='INR':fx=finite_num(body.get('usd_inr'),'Manually entered INR per USD',1,1000)
    return principal/currency_rate(currency,fx),principal,currency,fx

def currency_rate(currency,fx):return fx if currency=='INR' else 1.0

def ist_text(timestamp):
    if timestamp is None:return ''
    value=datetime.fromisoformat(str(timestamp).replace('Z','+00:00'))
    if value.tzinfo is None:value=value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime('%d %b %Y, %I:%M:%S %p IST')


def day_loss(sid):
    today=datetime.now(IST).date()
    trades=store.fetch('SELECT net,when_utc FROM paper_trades WHERE session_id=?',(sid,))
    return sum(min(0,float(t['net'])) for t in trades
               if datetime.fromisoformat(t['when_utc'].replace('Z','+00:00')).astimezone(IST).date()==today)

def public_session(s):
    try:
        q=s.get('last_quote') or {};mark=q.get('mark');pos=s['position'];unreal=pnl_usd(pos,mark) if pos and mark else 0
    except (TypeError,ValueError):unreal=0
    strategy=store.strategy(s['strategy_id'])
    last_checks=store.fetch("SELECT when_utc,detail FROM events WHERE session_id=? AND category='SIGNAL_CHECK' ORDER BY id DESC LIMIT 1",(s['id'],))
    last_check={'when_utc':last_checks[0]['when_utc'],'detail':json.loads(last_checks[0]['detail'])} if last_checks else None
    last_decisions=store.fetch("SELECT when_utc,category,detail FROM events WHERE session_id=? AND category IN ('BLOCK','APPROVE','RESIZE') ORDER BY id DESC LIMIT 1",(s['id'],))
    last_decision={'when_utc':last_decisions[0]['when_utc'],'category':last_decisions[0]['category'],'detail':json.loads(last_decisions[0]['detail'])} if last_decisions else None
    equity=s['cash_usd']+unreal
    margin=0
    if s['position']:
        p=s['position'];margin=p['qty']*p['entry_price']*p['contract_value']/(1 if strategy['kind']=='options' else p.get('entry_leverage',strategy['risk']['leverage']))
    return dict(s, strategy_name=strategy['name'],symbol=strategy['symbol'],kind=strategy['kind'],
                equity_usd=round(equity,4),unrealized_usd=round(unreal,4),
                available_virtual_margin_usd=round(max(0,equity-margin),4),
                realized_pnl_usd=round(s['cash_usd']-s['principal_usd'],4),
                total_pnl_usd=round(equity-s['principal_usd'],4),
                currency_factor=currency_rate(s['currency'],s['fx']),
                paper_only=True,last_signal_check=last_check,last_order_decision=last_decision,
                signal_frequency_seconds=INTERVALS[strategy['timeframe']],
                quote_poll_seconds=POLL_SECONDS,ai_model='Local IsolationForest + scoped supervised risk advisory',
                timezone='Asia/Kolkata')

_regime_cache={}
_regime_lock=threading.Lock()
def evaluate_market(bars,st):
    if not bars:
        return {'state':'INSUFFICIENT_DATA','reason':'No completed candles.'}
    # Closed-candle inference only; quote/stop checks remain every poll.
    r=st['risk']; ai_on=not is_v5(r) or r['ai_enabled']; vol_on=not is_v5(r) or r['volatility_enabled']
    key=(st['symbol'],st['timeframe'],bars[-1]['time'],len(bars),ai_on,vol_on)
    with _regime_lock:
        if key not in _regime_cache:
            regime=market_regime(bars,use_model=ai_on) if ai_on or vol_on else {'state':'DISABLED','reason':'Anomaly/volatility protection switched off.'}
            regime['supervised']=(predict_risk(bars,st['symbol'],st['timeframe']) if DELTA_HOST=='https://api.india.delta.exchange' else {'state':'NOT_TRAINED','reason':'This model is scoped to Delta India market data.'})
            if len(_regime_cache)>=32:_regime_cache.pop(next(iter(_regime_cache)))
            _regime_cache[key]=regime
        return _regime_cache[key]

class PaperEngine:
    def __init__(self):self.running=True;self.lock=threading.RLock();self.thread=None
    def start(self):
        self.thread=threading.Thread(target=self.loop,daemon=True,name='paper-trader');self.thread.start()
    def stop(self):self.running=False
    def loop(self):
        while self.running:
            for s in store.sessions():
                if not self.running:break
                try:
                    if s['state'] in ('RUNNING','PAUSED') or s['position']:
                        self.cycle(s['id'])
                except Exception as e:
                    with store.lock:
                        store.db.execute('UPDATE sessions SET error=? WHERE id=?',(str(e)[:240],s['id']));store.db.commit()
            for _ in range(POLL_SECONDS):
                if not self.running:break
                time.sleep(1)
    def cycle(self,sid):
        s=store.session(sid);st=store.strategy(s['strategy_id'])
        ticker=market.ticker(st['symbol']);bars=market.candles(st['symbol'],st['timeframe'],count=235)
        p=price_inputs(ticker);p['checked_utc']=datetime.now(timezone.utc).isoformat(timespec='seconds');nowbar=bars[-1]['time'] if bars else 0
        regime=evaluate_market(bars,st)
        with store.lock:
            s=store.session(sid);pos=s['position']
            store.db.execute('UPDATE sessions SET last_quote=?,last_regime=?,error=? WHERE id=?',
                (json.dumps(p),json.dumps(regime),'',sid))
            if pos:
                # Enforce stopped positions during PAUSED state. Stop always precedes target.
                mark=p.get('mark')
                if mark:
                    reason=None
                    if (pos['direction']=='LONG' and mark<=pos['stop']) or (pos['direction']=='SHORT' and mark>=pos['stop']):reason='Stop-loss touched (polled mark)'
                    elif (pos['direction']=='LONG' and mark>=pos['target']) or (pos['direction']=='SHORT' and mark<=pos['target']):reason='Take-profit touched (polled mark)'
                    elif regime.get('state')=='ALERT' and (not is_v5(st['risk']) or st['risk']['ai_enabled']):
                        reason='Local AI anomaly protection: '+str(regime.get('reason','Unusual market conditions detected.'))
                    if reason:self._close_locked(s,st,ticker,reason,regime)
            if s['state']=='RUNNING' and nowbar and nowbar>s['last_bar']:
                store.db.execute('UPDATE sessions SET last_bar=? WHERE id=?',(nowbar,sid))
                evaluated=signals(bars,st)
                held=store.session(sid)['position']
                newest,why=(evaluate_rules(evaluated['indicators'],bars,st['rules'],len(bars)-1,held['direction'] if held else None) if st.get('rules') else (evaluated['signals'][-1] if len(bars)>1 else None,'Built-in strategy conditions did not trigger on this completed candle.'))
                store.event(sid,'SIGNAL_CHECK',{'candle_utc':datetime.fromtimestamp(nowbar,timezone.utc).isoformat(),
                            'result':newest or ('HOLD' if held else 'NO_SIGNAL'),'details':why,'timeframe':st['timeframe'],
                            'symbol':st['symbol'],'regime':regime,
                            'explanation':('Entry/exit conditions checked on the most recent completed '+st['timeframe']+' candle. '+str(why))})
                if newest in ('LONG','SHORT') and not store.session(sid)['position']:
                    self._open_locked(store.session(sid),st,ticker,regime,newest,s['requested_lots'],'AUTOMATED_CANDLE_SIGNAL')
                elif newest in ('EXIT_LONG','EXIT_SHORT','LONG','SHORT') and store.session(sid)['position']:
                    pos=store.session(sid)['position']
                    if (newest in ('EXIT_LONG','SHORT') and pos['direction']=='LONG') or (newest in ('EXIT_SHORT','LONG') and pos['direction']=='SHORT'):
                        self._close_locked(store.session(sid),st,ticker,'Strategy exit: '+str(newest)+' — '+str(why),regime)
            store.db.commit()
    def _open_locked(self,s,st,ticker,regime,direction,lots,source):
        if s['position']:raise ValueError('An open paper position already exists.')
        if s['state']!='RUNNING':raise ValueError('New entries are paused.')
        prod=market.product(st['symbol'])
        gate=proposed_entry(effective_strategy(st),prod,ticker,s['principal_usd'],s['cash_usd'],day_loss(s['id']),lots,direction,regime, max_margin_pct=global_risk().get('max_margin_pct'))
        if gate['status']=='BLOCK':
            store.event(s['id'],'BLOCK',{'source':source,'direction':direction,'reason':gate['reasons'],'lots':lots,
                 'symbol':st['symbol'],'timeframe':st['timeframe'],'regime':regime,
                 **{k:gate[k] for k in ('risk_budget_usd','estimated_margin_usd','max_lots_by_risk','max_lots_by_margin') if k in gate}})
            return gate
        qty=gate['approved_lots']
        risk=effective_strategy(st)['risk']
        entry=fill_price(ticker,'buy' if direction=='LONG' else 'sell',slippage_pct=slip_pct(risk) if is_v5(risk) else .015)
        fee=gate['fee_rate']*qty*entry*gate['contract_value']
        # Fixed gross USD targets apply to the approved filled quantity.
        stop,target=entry_stop_target(risk,entry,qty,gate['contract_value'],direction)
        pos={'direction':direction,'qty':qty,'entry_price':entry,'contract_value':gate['contract_value'],
             'stop':stop,'target':target,
             'entry_fee':fee,'entry_leverage':risk['leverage'],
             'opened_at':datetime.now(timezone.utc).isoformat(timespec='seconds'),
             'source':source,'fee_rate':gate['fee_rate'],'fee_source':gate['fee_source'],
             'modeled_slippage_pct':slip_pct(risk) if is_v5(risk) else .015}
        entry_quote=dict(price_inputs(ticker),checked_utc=datetime.now(timezone.utc).isoformat(timespec='seconds'))
        store.db.execute('UPDATE sessions SET position=?,cash_usd=cash_usd-?,last_quote=? WHERE id=?',(json.dumps(pos),fee,json.dumps(entry_quote),s['id']))
        store.event(s['id'],gate['status'],{'source':source,'direction':direction,'requested_lots':lots,
                     'approved_lots':qty,'entry_price':entry,'initial_fee_usd':round(fee,4),'reason':gate['reasons'],
                     'stop':pos['stop'],'target':pos['target'],'paper_only':True,
                     'fee_source':gate['fee_source'],'fee_rate':gate['fee_rate'],
                     'symbol':st['symbol'],'timeframe':st['timeframe'],'regime':regime,
                     'risk_budget_usd':gate['risk_budget_usd'],'estimated_margin_usd':gate['estimated_margin_usd'],
                     'estimated_round_trip_fees_usd':gate['estimated_round_trip_fees_usd'],
                     'explanation':f"{source}: {direction} request passed the risk gate. "
                      +f"Approved {qty} lots with ${gate['risk_budget_usd']:.2f} available risk budget, "
                      +f"${gate['estimated_margin_usd']:.2f} estimated margin and "
                      +f"${gate['estimated_round_trip_fees_usd']:.4f} estimated round-trip fees."})
        return gate
    def _close_locked(self,s,st,ticker,reason,regime=None):
        pos=s['position']
        if not pos:raise ValueError('There is no paper position to close.')
        side='sell' if pos['direction']=='LONG' else 'buy'
        risk=effective_strategy(st)['risk']
        exit_price=fill_price(ticker,side,slippage_pct=slip_pct(risk) if is_v5(risk) else .015)
        gross=pnl_usd(pos,exit_price)
        exit_fee=exit_price*pos['qty']*pos['contract_value']*pos['fee_rate']
        net=gross-pos['entry_fee']-exit_fee
        store.db.execute('UPDATE sessions SET position=NULL,cash_usd=cash_usd+? WHERE id=?',(gross-exit_fee,s['id']))
        store.db.execute('''INSERT INTO paper_trades(session_id,when_utc,direction,qty,entry,exit,gross,fee,net,reason)
                             VALUES(?,?,?,?,?,?,?,?,?,?)''',(s['id'],datetime.now(timezone.utc).isoformat(timespec='seconds'),
                             pos['direction'],pos['qty'],pos['entry_price'],exit_price,gross,pos['entry_fee']+exit_fee,net,reason))
        store.event(s['id'],'EXIT',{'reason':reason,'direction':pos['direction'],'qty':pos['qty'],
                    'symbol':st['symbol'],'timeframe':st['timeframe'],'regime':regime or s.get('last_regime',{}),
                    'exit_price':exit_price,'gross_usd':round(gross,5),'fees_usd':round(pos['entry_fee']+exit_fee,5),
                    'net_usd':round(net,5),'paper_only':True,
                    'fee_rate':pos['fee_rate'],'fee_source':pos.get('fee_source','unknown'),
                    'entry_fee_usd':round(pos['entry_fee'],6),'exit_fee_usd':round(exit_fee,6),
                    'explanation':f"Closed {pos['direction']} ({pos['qty']} lots). {reason}. "
                     +f"Gross P&L ${gross:+.4f}; entry fee ${pos['entry_fee']:.4f}, "
                     +f"exit fee ${exit_fee:.4f}; net ${net:+.4f}. Paper execution only."})
        return {'reason':reason,'exit_price':exit_price,'net_usd':round(net,5)}
    def action(self,sid,action,body=None):
        body=body or {}
        s=store.session(sid);st=store.strategy(s['strategy_id'])
        if action=='pause':
            if s['state']!='RUNNING':raise ValueError('Only running sessions can be paused.')
            with store.lock:
                store.db.execute('UPDATE sessions SET state="PAUSED" WHERE id=?',(sid,))
                store.event(sid,'PAUSE',{'message':'New entries paused; exits continue.'});store.db.commit()
            return {'state':'PAUSED'}
        if action=='resume':
            if s['state']!='PAUSED':raise ValueError('Only paused sessions can be resumed.')
            with store.lock:
                store.db.execute('UPDATE sessions SET state="RUNNING" WHERE id=?',(sid,))
                store.event(sid,'RESUME',{'message':'Entries enabled.'});store.db.commit()
            return {'state':'RUNNING'}
        if action=='end':
            if s['state']=='ENDED':raise ValueError('Session already ended.')
            if s['position']:raise ValueError('Manual exit the position before ending this session.')
            with store.lock:
                store.db.execute('UPDATE sessions SET state="ENDED" WHERE id=?',(sid,))
                store.event(sid,'END',{'message':'Paper session ended.'});store.db.commit()
            return {'state':'ENDED'}
        # Fetch actual live Delta quote for manual entry/exit. Never simulate offline.
        ticker=market.ticker(st['symbol'])
        with store.lock:
            s=store.session(sid)
            if action=='exit':
                result=self._close_locked(s,st,ticker,'Manual EXIT button');store.db.commit();return result
            if action=='manual':
                direction=str(body.get('direction','')).upper()
                lots=int(finite_num(body.get('requested_lots',s['requested_lots']),'requested lots',1,100000))
                bars=market.candles(st['symbol'],st['timeframe'],230);regime=evaluate_market(bars,st)
                result=self._open_locked(s,st,ticker,regime,direction,lots,'MANUAL_JUDGE_INTENT')
                store.db.commit();return result
        raise ValueError('Unknown action.')

engine=PaperEngine()

@asynccontextmanager
async def lifespan(app):
    engine.start()
    app.state.demo_bot.launch()
    try:
        yield
    finally:
        app.state.demo_bot.shutdown()
        engine.stop()

app=FastAPI(title='Glass-Box | Delta Live Market + Paper & Guarded Exchange Trading',lifespan=lifespan,docs_url='/api/docs')
host_security.install(app)
exchange.setup(app,store,DeltaMarket,lambda sid:effective_strategy(store.strategy(sid)),global_risk)
app.mount('/static',StaticFiles(directory=str(ROOT/'static')),name='static')

@app.get('/')
def home():return FileResponse(ROOT/'static'/'index.html')

@app.get('/api/health')
def health():return {'ok':True,'version':'6.1','release':'7.0','mode':'PAPER_PLUS_CONFIRMED_EXCHANGE_AND_DEMO_AUTOMATION',
                       'real_trading_enabled':host_security.live_allowed(),'exchange_host':DELTA_HOST,'demo_host':DEMO_HOST,
                       'timezone':'Asia/Kolkata','quote_poll_seconds':POLL_SECONDS,
                       'public_market_data_requires_key':False}

@app.get('/api/global-risk')
def global_risk_get():return {'caps':global_risk(),'note':'Blank fields mean no additional global cap; per-strategy limits still apply.'}

@app.put('/api/global-risk')
def global_risk_put(body:dict):
    try:
        caps={}
        for k,(lo,hi) in GLOBAL_FIELDS.items():
            val=body.get(k)
            if val is not None and val!='':caps[k]=finite_num(val,k,lo,hi)
        if set(body)-set(GLOBAL_FIELDS):raise ValueError('Unknown global-risk field.')
        with store.lock:
            store.db.execute('INSERT INTO preferences(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',('global_risk',json.dumps(caps)))
            store.db.commit()
        return {'caps':caps,'applies_to':'future paper decisions'}
    except (ValueError,TypeError) as exc:raise HTTPException(400,str(exc))

@app.get('/api/templates')
def templates():return {'templates':{k:{'label':v['label'],'param_fields':list(v['params'])} for k,v in STRATEGIES.items()},'timeframes':list(INTERVALS)}

@app.get('/api/products')
def products(kind:str='futures',underlying:str='BTC'):
    try:return {'products':market.catalog(kind,underlying),'source':'DELTA_LIVE_PUBLIC_API'}
    except (MarketError,ValueError) as e:raise HTTPException(503,str(e))

@app.get('/api/quote')
def quote_(symbol:str):
    try:return {'ticker':market.ticker(symbol),'quote':price_inputs(market.ticker(symbol)),'source':'DELTA_LIVE_PUBLIC_API'}
    except (MarketError,ValueError) as e:raise HTTPException(503,str(e))

@app.get('/api/chart')
def chart(symbol:str,tf:str='5m',count:int=180):
    try:return {'bars':market.candles(symbol,tf,count),'source':'DELTA_HISTORICAL_PUBLIC_API'}
    except (MarketError,ValueError) as e:raise HTTPException(503,str(e))

@app.get('/api/strategies')
def list_strategies():return {'strategies':store.all_strategies()}

@app.post('/api/strategies')
def save_strategy(body:dict):
    try:
        s=validate_strategy(body);p=market.product(s['symbol']);is_valid_for_strategy(s,p)
        with store.lock:
            cur=store.db.execute('INSERT INTO strategies(data,created) VALUES(?,?)',(json.dumps(s),datetime.now(timezone.utc).isoformat()))
            store.db.commit()
        return {'id':cur.lastrowid,'strategy':s,'verified_contract':True}
    except (ValueError,MarketError) as e:raise HTTPException(400,str(e))

@app.put('/api/strategies/{sid}')
def update_strategy(sid:int,body:dict):
    try:
        old=store.strategy(sid)
        active=store.fetch('SELECT id FROM sessions WHERE strategy_id=? AND state!="ENDED"',(sid,))
        if active:raise ValueError('Cannot edit a strategy with an active paper session; make a new strategy instead.')
        s=validate_strategy(body);is_valid_for_strategy(s,market.product(s['symbol']))
        with store.lock:
            store.db.execute('UPDATE strategies SET data=? WHERE id=?',(json.dumps(s),sid));store.db.commit()
        return {'id':sid,'strategy':s}
    except (ValueError,MarketError) as e:raise HTTPException(400,str(e))

@app.delete('/api/strategies/{sid}')
def delete_strategy(sid:int):
    try:
        store.strategy(sid)
        if store.fetch('SELECT id FROM sessions WHERE strategy_id=? LIMIT 1',(sid,)):
            raise ValueError('This strategy has paper session history. Keep it for audit; create a new strategy instead.')
        with store.lock:
            store.db.execute('DELETE FROM strategies WHERE id=?',(sid,));store.db.commit()
        return {'deleted':True,'id':sid}
    except ValueError as exc:raise HTTPException(400,str(exc))

@app.put('/api/sessions/{sid}/risk')
def edit_session_risk(sid:int,body:dict):
    """Changes prospective risk rules for a RUNNING or PAUSED paper session.
    Existing open position retains its entry-defined stop, target and leverage.
    Active session's saved strategy is updated, so another audit doesn't silently
    revert to old risk; only that same strategy is active by design.
    """
    try:
        with store.lock:
            sess=store.session(sid)
            if sess['state'] not in ('RUNNING','PAUSED'):raise ValueError('Risk can be edited only for an active paper session.')
            st=store.strategy(sess['strategy_id'])
            if not isinstance(body,dict) or not isinstance(body.get('risk'),dict):
                raise ValueError('Supply the complete risk settings.')
            updated=validate_strategy(dict(st,risk=body['risk']))
            store.db.execute('UPDATE strategies SET data=? WHERE id=?',(json.dumps(updated),st['id']))
            store.event(sid,'RISK_UPDATED',{'previous':st['risk'],'new':updated['risk'],
                        'note':'Applies to future entries only. Existing position stop/target/margin are unchanged.'})
            store.db.commit()
            return {'updated':True,'strategy_id':st['id'],'risk':updated['risk'],
                'note':'Future orders use these rules. Existing positions keep their entry-time stop, target and leverage.'}
    except ValueError as exc:raise HTTPException(400,str(exc))

@app.post('/api/backtest')
def backtest_(body:dict):
    try:
        s=store.strategy(int(body['strategy_id']))
        p=market.product(s['symbol']);bars=market.candles(s['symbol'],s['timeframe'],int(body.get('candles',450)))
        if len(bars)<75:raise ValueError(f'Delta returned only {len(bars)} complete candles; need 75+.')
        principal,display,cur,fx=user_currency(body)
        r=backtest(bars,s,p,principal,int(body.get('requested_lots',s['risk']['max_lots'])))
        r['display_currency']=cur;r['fx_usdinr_manual']=fx if cur=='INR' else None
        r['symbol']=s['symbol'];r['candle_count']=len(bars)
        return r
    except (ValueError,KeyError,TypeError,MarketError) as e:raise HTTPException(400,str(e))

@app.post('/api/preview')
def preview(body:dict):
    try:
        s=store.strategy(int(body['strategy_id']))
        if not is_v5(s['risk']) and ('risk_pct' in body or 'stop_pct' in body):
            # Preview-only changes: validate against the same constraints as saved strategies.
            revised=dict(s,risk=dict(s['risk']))
            for field in ('risk_pct','stop_pct'):
                if field in body:revised['risk'][field]=body[field]
            s=validate_strategy(revised)
        p=market.product(s['symbol']);t=market.ticker(s['symbol'])
        bars=market.candles(s['symbol'],s['timeframe'],230)
        principal,_,cur,fx=user_currency(body)
        equity=finite_num(body.get('equity_usd',principal),'Virtual equity',0,1e10)
        direction=str(body.get('direction','LONG')).upper()
        lots=int(finite_num(body.get('requested_lots',10),'Requested lots',1,100000))
        gate=proposed_entry(effective_strategy(s),p,t,principal,equity,float(body.get('day_loss_usd',0)),lots,direction,evaluate_market(bars,s),max_margin_pct=global_risk().get('max_margin_pct'))
        return {'decision':gate,'symbol':s['symbol'],'currency':cur,'fx':fx,'source':'LIVE_DELTA_PRICES__NO_ORDER_SENT'}
    except (ValueError,KeyError,TypeError,MarketError) as e:raise HTTPException(400,str(e))

@app.get('/api/sessions')
def sessions():return {'sessions':[public_session(s) for s in store.sessions()]}

@app.post('/api/sessions')
def create_session(body:dict):
    try:
        st=store.strategy(int(body['strategy_id']));p=market.product(st['symbol']);is_valid_for_strategy(st,p)
        t=market.ticker(st['symbol']);price=price_inputs(t)
        if not price['mark'] or price['bid'] is None or price['ask'] is None:raise ValueError('Live Delta bid/ask unavailable. Cannot start paper execution.')
        bars=market.candles(st['symbol'],st['timeframe'],235)
        r=st['risk']
        needed=90 if (not is_v5(r) or r['ai_enabled'] or r['volatility_enabled']) else 75
        if len(bars)<needed:raise ValueError(f'Only {len(bars)} completed candles available. Need {needed}+ for this strategy.')
        principal,display,cur,fx=user_currency(body)
        lots=int(finite_num(body.get('requested_lots',10),'Requested lots',1,100000))
        with store.lock:
            active=store.db.execute("SELECT id FROM sessions WHERE state IN ('RUNNING','PAUSED') LIMIT 1").fetchone()
            if active:raise ValueError(f'Paper session #{active[0]} is already active. End it before starting another strategy. Close its position first if necessary.')
            cursor=store.db.execute('''INSERT INTO sessions(strategy_id,principal_usd,principal_display,currency,fx,cash_usd,state,requested_lots,last_bar,created)
                      VALUES(?,?,?,?,?,?,?,?,?,?)''',(st['id'],principal,display,cur,fx,principal,'RUNNING',lots,bars[-1]['time'],
                      datetime.now(timezone.utc).isoformat(timespec='seconds')))
            sid=cursor.lastrowid
            store.event(sid,'PAPER_START',{'principal':display,'currency':cur,'fx':fx,'symbol':st['symbol'],
                'strategy':st['name'],'requested_lots':lots,'real_order':False,
            'signal_interval_seconds':INTERVALS[st['timeframe']],'price_poll_seconds':POLL_SECONDS,'note':'Waiting for next completed candle; no trades occur until user-defined entry condition matches.'})
            store.db.commit()
        return {'session':public_session(store.session(sid))}
    except (ValueError,KeyError,TypeError,MarketError) as e:raise HTTPException(400,str(e))

@app.post('/api/sessions/{sid}/{action}')
def session_action(sid:int,action:str,body:dict|None=None):
    if action not in ('pause','resume','end','manual','exit'):raise HTTPException(404,'Unknown paper action.')
    try:return {'result':engine.action(sid,action,body)}
    except (ValueError,MarketError) as e:raise HTTPException(400,str(e))

@app.get('/api/sessions/{sid}/events')
def session_events(sid:int):
    store.session(sid)
    rows=store.fetch('SELECT * FROM events WHERE session_id=? ORDER BY id DESC LIMIT 100',(sid,))
    for row in rows:row['detail']=json.loads(row['detail'])
    return {'events':rows,'trades':store.trades(sid)}

@app.get('/api/sessions/{sid}/export.csv')
def export_csv(sid:int):
    store.session(sid);rows=store.trades(sid);buf=io.StringIO();writer=csv.writer(buf)
    writer.writerow(['when_ist','when_utc','direction','qty','entry_USD','exit_USD','gross_USD','fees_USD','net_USD','reason','execution'])
    for t in rows:writer.writerow([ist_text(t['when_utc']),t['when_utc'],t['direction'],t['qty'],t['entry'],t['exit'],t['gross'],t['fee'],t['net'],t['reason'],'LOCAL_PAPER_ONLY'])
    return Response(buf.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment;filename=glassbox_paper_journal.csv'})

@app.get('/api/ai/status')
def ai_status():return nemotron.status()

@app.post('/api/ai/test')
def ai_test():return nemotron.connection_test()

@app.post('/api/ai/explain/{sid}/{event_id}')
def ai_explain(sid:int,event_id:int):
    rows=store.fetch('SELECT category,detail FROM events WHERE session_id=? AND id=?',(sid,event_id))
    if not rows:raise HTTPException(404,'Event not found')
    event=rows[0];event['detail']=json.loads(event['detail'])
    try:return nemotron.explain(event)
    except ValueError as e:raise HTTPException(400,str(e))

@app.get('/api/ml/report')
def ml_report(symbol:str='BTCUSD',timeframe:str='5m'):
    try:
        report=ml_metadata(symbol,timeframe)
        return {'report':report,'available':report is not None}
    except (ValueError,OSError):raise HTTPException(400,'Invalid model scope or corrupt report')

@app.get('/api/ml/download/{name}')
def ml_download(name:str,symbol:str='BTCUSD',timeframe:str='5m'):
    if name not in ('train.csv','validation.csv','test.csv','test_predictions.csv','benchmark.csv','metadata.json'):
        raise HTTPException(404,'Unknown file')
    try:path=artifact_dir(symbol,timeframe)/name
    except ValueError:raise HTTPException(400,'Invalid model scope')
    if not path.is_file():raise HTTPException(404,'Model data not found')
    return FileResponse(path,filename=f'{symbol}_{timeframe}_{name}')
