"""Exchange order bridge. Demo by default; production requires private operator opt-in.
Never starts a live order automatically. User credentials are memory-only, scoped
to a random browser cookie, and never forwarded to the AI or public market APIs.
"""
import hashlib,hmac,json,os,re,secrets,threading,time
from datetime import datetime,timezone
from decimal import Decimal,ROUND_CEILING,ROUND_FLOOR
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
import httpx
from fastapi import APIRouter,HTTPException,Request,Response
from core import finite_num,market_regime,proposed_entry,price_inputs,is_v5
from host_security import hosted,live_allowed
from demo_bot import DemoBot

HOSTS={'demo':'https://cdn-ind.testnet.deltaex.org','live':'https://api.india.delta.exchange'}
COOKIE='glassbox_exchange_session'
TTL=30*60
PREVIEW_TTL=45
router=APIRouter(prefix='/api/exchange')
_lock=threading.RLock()
_sessions={}
class ExchangeError(ValueError):pass
class UnknownSubmission(ExchangeError):pass

def request_delta(env,key,secret,method,path,params=None,body=None):
    if env not in HOSTS or not path.startswith('/v2/') or '?' in path:raise ExchangeError('Invalid exchange route.')
    if method not in ('GET','POST') or (method=='POST' and path!='/v2/orders'):
        raise ExchangeError('Unsupported signed exchange action.')
    query='?'+urlencode(params) if params else ''
    content=json.dumps(body,separators=(',',':'),allow_nan=False) if body is not None else ''
    ts=str(int(time.time()))
    sig=hmac.new(secret.encode(),(method+ts+path+query+content).encode(),hashlib.sha256).hexdigest()
    try:
        r=httpx.request(method,HOSTS[env]+path+query,headers={'api-key':key,'signature':sig,'timestamp':ts,'Accept':'application/json','Content-Type':'application/json','User-Agent':'GlassBox-Techfest/6.1'},content=content if body is not None else None,timeout=12,follow_redirects=False,trust_env=False)
    except httpx.HTTPError:
        if method=='POST':raise UnknownSubmission('Order outcome unknown: Delta did not return a response. Reconcile by client order ID; do not retry.') from None
        raise ExchangeError('Delta connection failed. Check connectivity and the selected environment.') from None
    try:data=r.json()
    except ValueError:
        if method=='POST':raise UnknownSubmission('Order outcome unknown: non-JSON exchange response. Reconcile before retrying.') from None
        raise ExchangeError('Delta returned an unexpected response.') from None
    if r.status_code>=500 and method=='POST':raise UnknownSubmission('Order outcome unknown after exchange server error. Reconcile before retrying.')
    if not isinstance(data,dict) or data.get('success') is not True or r.status_code>=400:
        err=data.get('error') if isinstance(data,dict) else {}
        code=err.get('code','exchange_error') if isinstance(err,dict) else 'exchange_error'
        code=re.sub(r'[^a-zA-Z0-9_ -]','',str(code))[:100] or 'exchange_error'
        msg=f'Delta {env} HTTP {r.status_code}: {code}.'
        if 'whitelisted' in code:msg+=' Whitelist the hosting machine’s actual permitted outbound IP on this key.'
        elif code=='invalid_api_key':msg+=' Use a key created in the matching Demo or India production account.'
        elif 'signature' in code.lower():msg+=' Check secret and machine clock.'
        elif 'permission' in code.lower():msg+=' Check API Read Data/Trading permissions.'
        raise ExchangeError(msg)
    return data

def signed(session,method,path,params=None,body=None):
    return request_delta(session['env'],session['key'],session['secret'],method,path,params,body)

def expire():
    now=time.monotonic()
    for sid,s in list(_sessions.items()):
        if now-s['last']>TTL:_sessions.pop(sid,None)

def session_for(request,required=True):
    with _lock:
        expire()
        s=_sessions.get(request.cookies.get(COOKIE,''))
        if s:
            if s['env']=='live' and not live_allowed():raise ExchangeError('Live-funds mode is locked.')
            s['last']=time.monotonic()
            return s
    if required:raise ExchangeError('Connect your own Delta API credentials first.')
    return None

def failure(fn):
    try:return fn()
    except HTTPException:raise
    except (ValueError,KeyError,TypeError,RuntimeError) as e:
        # No raw exchange responses, credentials or request headers.
        raise HTTPException(400,str(e)[:500]) from None

def setup(app,store,market_factory,strategy_loader,global_risk):
    # Shared SQLite account commitment ledger: no secrets, just an account
    # key digest, client ID, risk reservation, and exchange outcome.
    with store.lock:
        store.db.execute('''CREATE TABLE IF NOT EXISTS exchange_attempts(
           client_id TEXT PRIMARY KEY, account_tag TEXT NOT NULL, env TEXT NOT NULL,
           day_ist TEXT NOT NULL, status TEXT NOT NULL, risk_usd REAL NOT NULL,
           detail TEXT NOT NULL, created TEXT NOT NULL)''')
        store.db.commit()
    markets={e:market_factory(h) for e,h in HOSTS.items()}
    def tag(s):return hashlib.sha256((s['env']+'\0'+s['key']).encode()).hexdigest()
    def today():return datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat()
    def history(s):return store.fetch('SELECT client_id,status,env,risk_usd,day_ist,detail,created FROM exchange_attempts WHERE account_tag=? ORDER BY created DESC LIMIT 100',(tag(s),))
    def committed(s):
        row=store.fetch("SELECT COALESCE(SUM(risk_usd),0) AS total FROM exchange_attempts WHERE account_tag=? AND day_ist=? AND status IN ('PENDING','ACKNOWLEDGED','UNKNOWN')",(tag(s),today()))
        return float(row[0]['total'])
    def update(oid,status,detail):
        with store.lock:
            store.db.execute('UPDATE exchange_attempts SET status=?,detail=? WHERE client_id=?',(status,json.dumps(detail,allow_nan=False),oid))
            store.db.commit()
    def status_payload(s):
        return {'connected':bool(s),'environment':s['env'] if s else None,'live_enabled':live_allowed(),'credential_source':'browser-scoped server memory' if s else 'none','host':HOSTS[s['env']] if s else None,'automatic_exchange_orders':bool(s and bot.owns(s))}
    @router.get('/status')
    def status(request:Request):return failure(lambda:status_payload(session_for(request,False)))
    @router.post('/connect')
    def connect(request:Request,response:Response,body:dict):
        def run():
            env=body.get('environment')
            if env not in HOSTS:raise ExchangeError('Choose Demo or India production.')
            if env=='live' and not live_allowed():raise ExchangeError('Live-funds mode is locked on this deployment.')
            k=str(body.get('api_key','')).strip();secret=str(body.get('api_secret','')).strip()
            if not 8<=len(k)<=240 or not 8<=len(secret)<=240:raise ExchangeError('Enter matching API key and secret.')
            candidate={'env':env,'key':k,'secret':secret,'last':time.monotonic(),'preview':None}
            balances=signed(candidate,'GET','/v2/wallet/balances')
            if not isinstance(balances.get('result'),list):raise ExchangeError('Unexpected wallet response; account not connected.')
            with _lock:
                expire()
                if len(_sessions)>=100:raise ExchangeError('Too many connected sessions; try later.')
                if bot.owns(_sessions.get(request.cookies.get(COOKIE,''))):
                    raise ExchangeError('Stop Automated Delta Demo before changing the connection.')
                _sessions.pop(request.cookies.get(COOKIE,''),None)
                token=secrets.token_urlsafe(32);_sessions[token]=candidate
            response.set_cookie(COOKIE,token,httponly=True,secure=hosted() or request.url.scheme=='https',samesite='strict',max_age=TTL,path='/')
            return dict(status_payload(candidate),balance_count=len(balances['result']),message='Authenticated wallet read successful. Trading permission is only confirmed by exchange submission.')
        return failure(run)
    @router.post('/disconnect')
    def disconnect(request:Request,response:Response):
        with _lock:
            if bot.owns(_sessions.get(request.cookies.get(COOKIE,''))):
                raise HTTPException(409,'Stop Automated Delta Demo and confirm the position is flat before disconnecting.')
            _sessions.pop(request.cookies.get(COOKIE,''),None)
        response.delete_cookie(COOKIE,path='/')
        return {'disconnected':True}
    @router.get('/account/{resource}')
    def account(request:Request,resource:str):
        paths={'balances':('/v2/wallet/balances',None),'positions':('/v2/positions/margined',None),'orders':('/v2/orders',{'states':'open,pending'})}
        def run():
            if resource not in paths:raise ExchangeError('Unknown account read.')
            s=session_for(request);p,q=paths[resource]
            r=signed(s,'GET',p,q)
            return {'environment':s['env'],'result':r.get('result'),'meta':r.get('meta')}
        return failure(run)
    @router.get('/journal')
    def journal(request:Request):
        def run():
            rows=history(session_for(request))
            for r in rows:r['detail']=json.loads(r['detail'])
            return {'attempts':rows}
        return failure(run)
    def positive(v,name):return finite_num(v,name,.000000001,1e15)
    def whole_lots(v,name):
        n=finite_num(v,name,1,100000)
        if isinstance(v,bool) or not n.is_integer():raise ExchangeError(f'{name} must be a whole number of contracts.')
        return int(n)
    def tick_price(v,tick,up):
        d=Decimal(str(v));step=Decimal(str(tick))
        return format((d/step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*step,'f')
    def calculate(s,body,*,automatic=None):
        # automatic is private server context, never an HTTP body field.
        if automatic is not None:
            if s['env']!='demo':raise ExchangeError('Automation is testnet only.')
            st=automatic['strategy']
        else:
            st=strategy_loader(int(body['strategy_id']))
        if st['kind']!='futures' or not is_v5(st['risk']):raise ExchangeError('Exchange entry/exit currently supports USD-risk linear futures only. Options stay in paper mode.')
        direction=str(body.get('direction','')).upper()
        if direction not in ('LONG','SHORT','CLOSE'):raise ExchangeError('Select Long, Short or Close.')
        m=markets[s['env']]
        symbol=st['symbol'];p=m.product(symbol)
        if p.get('symbol')!=symbol or p.get('contract_type') not in ('perpetual_futures','futures') or p.get('is_quanto') is not False or (p.get('quoting_asset') or {}).get('symbol')!='USD' or (p.get('settling_asset') or {}).get('symbol')!='USD':
            raise ExchangeError('Cannot verify this is a linear USD-quoted, USD-settled futures contract. No order sent.')
        if p.get('trading_status') not in ('operational',None) or p.get('state') not in ('live',None):
            raise ExchangeError('Contract unavailable for trading.')
        pid=int(p['id']);tick=positive(p.get('tick_size'),'Tick size')
        quote_data,_=m.get('/v2/tickers/'+symbol,ttl=0)
        if automatic is not None and direction!='CLOSE':
            bot.check_quote(quote_data)
        q=price_inputs(quote_data)
        if not q['bid'] or not q['ask'] or not q['mark']:raise ExchangeError('No current executable quote.')
        pos=signed(s,'GET','/v2/positions',{'product_id':pid}).get('result')
        if not isinstance(pos,dict) or 'size' not in pos:raise ExchangeError('Position could not be verified.')
        size=int(pos['size'])
        if automatic is not None:
            if pid!=automatic['pid'] or float(pos['size'])!=size:
                raise ExchangeError('Contract ID or position units changed. Verify Delta.')
            if (direction=='CLOSE' and automatic.get('owned_entry') is not None and pos.get('entry_price') is not None and float(pos['entry_price'])!=automatic['owned_entry']):
                raise ExchangeError('Position basis changed. Check Delta before closing.')
            if direction=='CLOSE' and size!=automatic['owned']:
                raise ExchangeError('Delta position changed during exit. Check Delta directly.')
        if direction=='CLOSE':
            if not size:raise ExchangeError('No exchange position in selected contract.')
            requested=whole_lots(body.get('requested_lots'),'Lots to close')
            qty=min(abs(size),requested)
            side='sell' if size>0 else 'buy'
            px=tick_price(q['bid'] if side=='sell' else q['ask'],tick,side=='buy')
            decision={'status':'RESIZE' if qty<requested else 'APPROVE','requested_lots':requested,'approved_lots':qty,'reasons':['Reduce-only exit; cannot open or reverse a position.'], 'quote':q,'estimated_total_risk_usd':0}
            order={'product_id':pid,'size':qty,'side':side,'order_type':'limit_order','limit_price':px,'time_in_force':'ioc','reduce_only':True}
            return {'decision':decision,'order':order,'symbol':symbol,'mode':s['env'],'account_position_lots':size,'risk_reservation_usd':0}
        if size:raise ExchangeError('An exchange position already exists for this contract. Use reduce-only close before a new entry.')
        pending=signed(s,'GET','/v2/orders',{'product_ids':str(pid),'states':'open,pending'}).get('result')
        if not isinstance(pending,list) or pending:raise ExchangeError('Cannot verify a clean order book for this account/contract. Cancel existing orders on Delta first.')
        if store.fetch("SELECT client_id FROM exchange_attempts WHERE account_tag=? AND status IN ('PENDING','UNKNOWN') LIMIT 1",(tag(s),)):
            raise ExchangeError('An earlier submission has an unresolved outcome. Reconcile its client ID before another entry.')
        wallet=signed(s,'GET','/v2/wallet/balances').get('result')
        if not isinstance(wallet,list):raise ExchangeError('Wallet balance unavailable.')
        usd=next((w for w in wallet if w.get('asset_symbol')=='USD'),None)
        if usd is None:raise ExchangeError('USD settlement wallet not confirmed. No conversion assumptions are made.')
        avail=finite_num(usd.get('available_balance'),'Available USD margin',0,1e15)
        lev=signed(s,'GET',f'/v2/products/{pid}/orders/leverage').get('result')
        if not isinstance(lev,dict):raise ExchangeError('Exchange leverage cannot be verified.')
        actual=finite_num(lev.get('leverage'),'Exchange leverage',1,200)
        if actual>st['risk']['leverage']:raise ExchangeError(f'Actual exchange leverage {actual:g}× exceeds your selected cap {st["risk"]["leverage"]:g}×. Reduce leverage directly on Delta first.')
        risk=dict(st['risk'],leverage=actual);st=dict(st,risk=risk)
        # Fees must come from the live product; do not use an illustrative rate for real orders.
        finite_num(p.get('taker_commission_rate'),'Delta taker fee rate',0,.1)
        # Checks use the same exchange environment for quote, product and candles.
        bars=m.candles(symbol,st['timeframe'],235)
        regime=market_regime(bars,use_model=risk['ai_enabled']) if risk['ai_enabled'] or risk['volatility_enabled'] else {'state':'DISABLED','reason':'Protection switches off.'}
        requested=whole_lots(body.get('requested_lots'),'Requested lots')
        reserved=committed(s)
        if automatic is not None:
            if not bars or bars[-1]['time']!=automatic['bar']:
                raise ExchangeError('Candle changed during preparation. Wait for the next signal.')
            avail=min(avail,automatic['allocation'])
            risk['risk_usd']=min(risk['risk_usd'],avail)
        gate=proposed_entry(st,p,quote_data,avail,avail,-reserved,requested,direction,regime,max_margin_pct=global_risk().get('max_margin_pct'))
        if gate['status']=='BLOCK':return {'decision':gate,'order':None,'symbol':symbol,'mode':s['env'],'available_margin_usd':avail,'planned_risk_committed_today_usd':reserved}
        qty=gate['approved_lots'];side='buy' if direction=='LONG' else 'sell'
        # IOC entry has an explicit worst permitted price. Bracket exits are
        # requested in the same order, not added in a separate vulnerable step.
        limit=tick_price(gate['entry_price'],tick,side=='sell')
        # Round stop TOWARD the entry so tick rounding does not increase gross risk.
        stop=tick_price(gate['stop_price'],tick,side=='buy')
        target=tick_price(gate['target_price'],tick,side=='buy')
        fstop,flimit,ftarget=map(float,(stop,limit,target))
        if side=='buy':
            valid=fstop<min(q['mark'],flimit) and max(q['mark'],flimit)<ftarget
        else:valid=ftarget<min(q['mark'],flimit) and max(q['mark'],flimit)<fstop
        if not valid:raise ExchangeError('Tick-rounded protection levels are not valid against the current mark. Change lot size or risk limits.')
        order={'product_id':pid,'size':qty,'side':side,'order_type':'limit_order','limit_price':limit,'time_in_force':'ioc','reduce_only':False,
               'bracket_stop_loss_price':stop,'bracket_take_profit_price':target,'bracket_stop_trigger_method':'mark_price'}
        return {'decision':gate,'order':order,'symbol':symbol,'mode':s['env'],'available_margin_usd':avail,'exchange_leverage':actual,'planned_risk_committed_today_usd':reserved,'risk_reservation_usd':gate['estimated_total_risk_usd']}
    @router.post('/preview')
    def preview(request:Request,body:dict):
        def run():
            s=session_for(request)
            with _lock:
                s['preview']=None
                data=calculate(s,body)
                token=secrets.token_urlsafe(24) if data.get('order') else None
                if token:s['preview']={'token':token,'expires':time.monotonic()+PREVIEW_TTL,'inputs':dict(body),'data':data}
            return dict(data,confirmation_token=token,expires_in_seconds=PREVIEW_TTL if token else 0,
                        confirmation_phrase='SEND REAL ORDER' if s['env']=='live' else 'SEND DEMO ORDER')
        return failure(run)
    @router.post('/submit')
    def submit(request:Request,body:dict):
        def run():
            s=session_for(request)
            with _lock:
                if bot.active and s['env']=='demo':
                    raise ExchangeError('Stop the Demo bot before submitting a manual Demo order.')
                prev=s.get('preview');s['preview']=None
                expected='SEND REAL ORDER' if s['env']=='live' else 'SEND DEMO ORDER'
                if not prev or prev['expires']<time.monotonic() or not hmac.compare_digest(str(body.get('token','')),prev['token']) or body.get('confirmation')!=expected:
                    raise ExchangeError('Preview expired, already used, or confirmation incorrect. Prepare a new order.')
                if s['env']=='live' and not live_allowed():raise ExchangeError('Live-funds mode is locked.')
                fresh=calculate(s,prev['inputs'])
                if fresh.get('order')!=prev['data'].get('order') or fresh.get('risk_reservation_usd',0)>prev['data'].get('risk_reservation_usd',0)+1e-6:
                    raise ExchangeError('Market/account/risk changed since preview; no order sent. Prepare a fresh preview.')
                order=dict(fresh['order'],client_order_id='gb'+secrets.token_hex(14))
                oid=order['client_order_id'];detail={'symbol':fresh['symbol'],'order':order,'decision':fresh['decision']}
                with store.lock:
                    store.db.execute('INSERT INTO exchange_attempts VALUES(?,?,?,?,?,?,?,?)',(oid,tag(s),s['env'],today(),'PENDING',fresh.get('risk_reservation_usd',0),json.dumps(detail,allow_nan=False),datetime.now(timezone.utc).isoformat()))
                    store.db.commit()
                try:
                    result=signed(s,'POST','/v2/orders',body=order).get('result')
                    if not isinstance(result,dict) or not result.get('id'):raise UnknownSubmission('Exchange response lacks confirmed order ID.')
                    detail['exchange']={k:result.get(k) for k in ('id','client_order_id','state','size','unfilled_size','average_fill_price','product_id','product_symbol','bracket_stop_loss_price','bracket_take_profit_price')}
                    update(oid,'ACKNOWLEDGED',detail)
                    return {'status':'ACKNOWLEDGED','environment':s['env'],'client_order_id':oid,'exchange':detail['exchange'],'note':'Acknowledged is not necessarily filled. Check the exchange order and protective exits.'}
                except UnknownSubmission as e:
                    detail['error']=str(e);update(oid,'UNKNOWN',detail)
                    return {'status':'UNKNOWN','client_order_id':oid,'note':str(e)}
                except ExchangeError as e:
                    detail['error']=str(e);update(oid,'REJECTED',detail)
                    return {'status':'REJECTED','client_order_id':oid,'note':str(e)}
        return failure(run)
    @router.get('/reconcile/{oid}')
    def reconcile(request:Request,oid:str):
        def run():
            s=session_for(request)
            if not re.fullmatch('gb[0-9a-f]{28}',oid):raise ExchangeError('Invalid client order ID.')
            with _lock:
                row=store.fetch('SELECT * FROM exchange_attempts WHERE client_id=? AND account_tag=?',(oid,tag(s)))
                if not row:raise ExchangeError('Order does not belong to your connected API key.')
                result=signed(s,'GET','/v2/orders/client_order_id/'+oid).get('result')
                if not isinstance(result,dict) or not result.get('id'):raise ExchangeError('Exchange order not found or status unavailable. Check Delta directly; do not repeat blindly.')
                detail=json.loads(row[0]['detail']);detail['exchange']={k:result.get(k) for k in ('id','client_order_id','state','size','unfilled_size','average_fill_price','bracket_stop_loss_price','bracket_take_profit_price')}
                update(oid,'ACKNOWLEDGED',detail)
                return {'client_order_id':oid,'exchange':detail['exchange']}
        return failure(run)
    bot=DemoBot(store=store, market=markets['demo'], loader=strategy_loader, caps=global_risk,
                calculate=calculate, signed=signed, tag=tag, today=today, committed=committed,
                update=update, session_for=session_for, registry=_sessions, lock=_lock, cookie=COOKIE,
                hosted=hosted, ttl=TTL, unknown_error=UnknownSubmission, exchange_error=ExchangeError)
    bot.attach(router)
    app.state.demo_bot=bot
    app.include_router(router)
