"""Single-worker, browser-authorized Delta India testnet automation.

No trading secrets or session cookies are written to the audit database.
This engine never imports the paper engine, shares paper cash or accepts URLs.
"""
import json
import secrets
import threading
import time
from datetime import datetime, timezone

from fastapi import Request, Response, HTTPException
from core import INTERVALS, finite_num, signals, market_regime, is_v5, price_inputs
from rule_engine import evaluate_rules
import nemotron

DEMO = 'https://cdn-ind.testnet.deltaex.org'
PHRASE = 'START DELTA DEMO'
DURATION = 25 * 60
POLL = 10


def instant(t=None):
    return datetime.fromtimestamp(time.time() if t is None else t, timezone.utc).isoformat(timespec='seconds')


def lots(value, minimum=1):
    n = finite_num(value, 'Whole contracts', minimum, 100000)
    if not n.is_integer():
        raise ValueError('Enter a whole number of contracts.')
    return int(n)


def pick(obj, fields):
    return {k: obj[k] for k in fields.split() if k in obj}


def tick_id(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


class DemoBot:
    def __init__(self, *, store, market, loader, caps, calculate, signed, tag, today, committed,
                 update, session_for, registry, lock, cookie, hosted, ttl, unknown_error, exchange_error):
        self.store, self.market, self.loader, self.caps = store, market, loader, caps
        self.calculate, self.signed, self.tag, self.today = calculate, signed, tag, today
        self.committed, self.update, self.session_for = committed, update, session_for
        self.registry, self.lock, self.cookie, self.hosted, self.ttl = registry, lock, cookie, hosted, ttl
        self.unknown_error, self.exchange_error = unknown_error, exchange_error
        self.owner = None
        self.job = None
        self.cancel = threading.Event()
        self.stopping = threading.Event()
        self.thread = None
        with store.lock:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS demo_log (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, account_tag TEXT NOT NULL,
                  run TEXT NOT NULL, created TEXT NOT NULL, category TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS demo_log_by_account ON demo_log(account_tag,id);
                CREATE TABLE IF NOT EXISTS demo_entries (
                  account_tag TEXT NOT NULL, product INTEGER NOT NULL, candle INTEGER NOT NULL,
                  client_id TEXT NOT NULL, PRIMARY KEY(account_tag,product,candle));
            """)
            store.db.commit()

    @property
    def active(self):
        return self.owner is not None

    def owns(self, s):
        return s is not None and s is self.owner

    def launch(self):
        if self.thread and self.thread.is_alive():
            return
        self.stopping.clear()
        self.thread = threading.Thread(target=self.loop, name='glassbox-delta-demo', daemon=True)
        self.thread.start()

    def shutdown(self):
        self.stopping.set()
        self.cancel.set()
        if self.thread:
            self.thread.join(timeout=3)
        with self.lock:
            if self.active:
                self.finish('Server stopped. Check outstanding positions and protective orders directly on Delta Demo.')

    def loop(self):
        while not self.stopping.wait(POLL):
            if self.active:
                self.step()

    def ensure_demo(self, s):
        if not s or s.get('env') != 'demo' or self.market.host != DEMO:
            raise ValueError('Connect a Delta India Demo key first. Automated orders are testnet only.')

    def valid(self, s):
        return any(v is s for v in self.registry.values()) and time.monotonic()-s['last'] < self.ttl

    def get(self, s, path, params=None):
        self.ensure_demo(s)
        return self.signed(s, 'GET', path, params).get('result')

    def wallet(self, s):
        rows = self.get(s, '/v2/wallet/balances')
        if not isinstance(rows, list):
            raise ValueError('Delta Demo wallet response unavailable.')
        usd = next((r for r in rows if r.get('asset_symbol') == 'USD'), None)
        if not usd:
            raise ValueError('A USD settlement wallet is required. No currency conversion was assumed.')
        data = pick(usd, 'balance available_balance blocked_margin position_margin order_margin asset_symbol')
        data['available_balance'] = finite_num(usd.get('available_balance'), 'Available USD margin', 0, 1e15)
        return data

    def position(self, s, pid):
        p = self.get(s, '/v2/positions', {'product_id': pid})
        if not isinstance(p, dict) or 'size' not in p:
            raise ValueError('Delta could not verify this position.')
        size = finite_num(p['size'], 'Position size', -1e9, 1e9)
        if size != int(size):
            raise ValueError('Fractional position size requires manual review on Delta.')
        return dict(pick(p, 'entry_price realized_pnl unrealized_pnl realized_funding margin'), size=int(size))

    def orders(self, s, pid):
        rows = self.get(s, '/v2/orders', {'product_ids': str(pid), 'states': 'open,pending'})
        if not isinstance(rows, list):
            raise ValueError('Delta could not verify existing orders.')
        return [pick(x, 'id product_id side order_type stop_order_type size unfilled_size state limit_price stop_price reduce_only bracket_order') for x in rows]

    def account(self, s, st):
        self.ensure_demo(s)
        if st.get('kind') != 'futures' or not is_v5(st['risk']):
            raise ValueError('Choose a saved futures strategy with USD risk limits.')
        p = self.market.product(st['symbol'])
        if (p.get('symbol') != st['symbol'] or p.get('contract_type') not in ('perpetual_futures','futures')
            or p.get('is_quanto') is not False or (p.get('settling_asset') or {}).get('symbol') != 'USD'
            or (p.get('quoting_asset') or {}).get('symbol') != 'USD'
            or p.get('trading_status') not in ('operational', None) or p.get('state') not in ('live', None)):
            raise ValueError('Select a tradable linear USD futures product listed on Delta Demo.')
        pid = int(p['id'])
        lev = self.get(s, f'/v2/products/{pid}/orders/leverage')
        if not isinstance(lev, dict):
            raise ValueError('Could not verify Delta leverage.')
        return dict(wallet=self.wallet(s), product_id=pid, symbol=st['symbol'],
                    position=self.position(s,pid), open_orders=self.orders(s,pid),
                    leverage=finite_num(lev.get('leverage'), 'Exchange leverage', 1, 200),
                    multiplier=p.get('contract_value'), tick=p.get('tick_size'),
                    reserved=self.committed(s), checked=instant())

    def clean_book(self, s, st, account, allocation):
        if account['position']['size'] or account['open_orders']:
            raise ValueError('Existing position or orders on this contract. Resolve them on Delta Demo first.')
        if account['leverage'] > st['risk']['leverage']:
            raise ValueError('Demo leverage exceeds the saved cap. Lower it on Delta Demo or review the strategy.')
        if allocation > account['wallet']['available_balance']:
            raise ValueError('Allocation exceeds available Demo margin.')
        if account['reserved'] >= st['risk']['daily_loss_usd']:
            raise ValueError('Today’s planned risk allowance for this API key is exhausted.')
        if self.store.fetch("SELECT client_id FROM exchange_attempts WHERE account_tag=? AND status IN ('UNKNOWN','PENDING') LIMIT 1",(self.tag(s),)):
            raise ValueError('Reconcile the earlier unknown submission in Exchange order audit first.')

    def log(self, category, message, **fields):
        detail = dict(explanation=message, **fields)
        job = self.job
        with self.store.lock:
            self.store.db.execute('INSERT INTO demo_log(account_tag,run,created,category,detail) VALUES(?,?,?,?,?)',
                (job['account_tag'], job['run'], instant(), category, json.dumps(detail, allow_nan=False)))
            self.store.db.commit()
        job['message'] = message

    def events(self, s, before=None):
        query = 'SELECT id,run,created,category,detail FROM demo_log WHERE account_tag=?'
        args = [self.tag(s)]
        if before:
            query += ' AND id<?'
            args.append(int(before))
        rows = self.store.fetch(query+' ORDER BY id DESC LIMIT 51', tuple(args))
        for row in rows:
            row['detail'] = json.loads(row['detail'])
        return {'events':rows[:50], 'more':len(rows)>50}

    def public(self, s):
        if not s or s.get('env') != 'demo':
            return {'connected':False, 'session':None, 'events':[], 'busy':self.active}
        own = self.owns(s)
        j = self.job if own or (not self.active and self.job and self.job['account_tag']==self.tag(s)) else None
        view = None
        if j:
            view = pick(j,'run strategy_id state started ends strategy allocation requested account bar mark owned pending message checked stop target error exit_incomplete')
            view['next_close']=instant(j['bar']+2*INTERVALS[j['strategy']['timeframe']])
            view['stopping']=self.cancel.is_set()
        return dict(connected=True, busy=self.active and not own, session=view, active=own, **self.events(s))

    @staticmethod
    def check_quote(ticker):
        stamp = ticker.get('timestamp')
        if stamp is not None:
            stamp = finite_num(stamp,'Quote timestamp',1,1e18)
            while stamp > 1e11:
                stamp /= 1000
            if not -10 <= time.time()-stamp <= 90:
                raise ValueError('Demo quote timestamp is stale or in the future. Check the feed and clock.')

    def bars(self, st):
        step = INTERVALS[st['timeframe']]
        params = st['params']
        count = max(235, int(max(params.values()))+int(params.get('signal',0))+3)
        if count > 1200:
            raise ValueError('This indicator requires more than 1,200 candles to initialize.')
        bars = self.market.candles(st['symbol'], st['timeframe'], count)
        now = time.time()
        if len(bars)<2 or not 0 <= now-bars[-1]['time']-step <= step+20:
            raise ValueError('Waiting for current completed Demo candles. Check the feed, interval and system clock.')
        if bars[-1]['time'] - bars[-2]['time'] != step:
            raise ValueError('The latest Demo candles have a gap. Entries are suspended.')
        return bars

    def review(self, s, body):
        self.ensure_demo(s)
        if self.active:
            raise ValueError('A Demo bot is already running on this server.')
        s.pop('demo_review',None)
        sid = int(finite_num(body.get('strategy_id'),'Strategy ID',1,1e12))
        st = self.loader(sid)
        acct = self.account(s,st)
        amount = finite_num(body.get('allocation'),'Allocation USD',0.01,1e12)
        qty = lots(body.get('lots'))
        self.clean_book(s,st,acct,amount)
        bars = self.bars(st)
        reviewed = dict(strategy_id=sid,strategy=st,caps=self.caps(),allocation=amount,requested=qty,
                        pid=acct['product_id'],leverage=acct['leverage'])
        token = secrets.token_urlsafe(24)
        s['demo_review'] = (token,time.monotonic()+120,reviewed)
        interval=INTERVALS[st['timeframe']]
        now=time.time()
        next_close=(int(now//interval)+1)*interval
        return dict(next_close=instant(next_close),window_short=next_close-now>=DURATION-20,
                    **reviewed,account=acct,token=token,phrase=PHRASE,minutes=DURATION//60,
                    last_bar=bars[-1]['time'])

    def start(self, s, body):
        self.ensure_demo(s)
        review = s.pop('demo_review',None)
        if self.active or self.stopping.is_set():
            raise ValueError('Another bot is active or the server is stopping.')
        if (not review or time.monotonic()>=review[1] or body.get('confirmation')!=PHRASE
            or not secrets.compare_digest(str(body.get('token','')).encode(),review[0].encode())):
            raise ValueError('Review expired, consumed or incorrect. Review the session again.')
        cfg = review[2]
        st = self.loader(cfg['strategy_id'])
        if st != cfg['strategy'] or self.caps()!=cfg['caps']:
            raise ValueError('Strategy or global limits changed. Review again.')
        acct = self.account(s,st)
        self.clean_book(s,st,acct,cfg['allocation'])
        if acct['product_id']!=cfg['pid'] or acct['leverage']!=cfg['leverage']:
            raise ValueError('Contract or leverage changed. Review again.')
        bars = self.bars(st)
        if not self.valid(s):
            raise ValueError('Reconnect Demo and review again.')
        # Skip every candle that finished before this explicit authorization.
        step = INTERVALS[st['timeframe']]
        start = time.time()
        since = max(int(start//step)*step-step, bars[-1]['time'])
        self.job = dict(**cfg,run=secrets.token_hex(6),account_tag=self.tag(s),
                        started=instant(start), ends=instant(start+DURATION), deadline=time.monotonic()+DURATION,
                        account=acct, state='RUNNING', bar=since, owned=0, pending=None, error='',
                        stop=None,target=None,mark=None,checked=instant(), exit_incomplete=False)
        self.log('START', 'Authorized on Delta Demo. Waiting for the next completed candle.',
                 symbol=st['symbol'],timeframe=st['timeframe'],requested_lots=cfg['requested'],allocation=cfg['allocation'])
        s['last']=time.monotonic()
        s['preview']=None
        self.cancel.clear()
        self.owner=s
        return self.public(s)

    def finish(self, message):
        self.job['state']='STOPPED'
        self.owner=None
        self.log('STOP',message)

    def send(self, s, fresh, reason):
        j=self.job
        self.ensure_demo(s)
        if not self.owns(s) or not self.valid(s) or self.stopping.is_set() or fresh.get('mode')!='demo':
            raise ValueError('Demo authorization ended before submission.')
        order=dict(fresh['order'],client_order_id='gb'+secrets.token_hex(14))
        oid=order['client_order_id']
        closing=order['reduce_only']
        if int(order['product_id'])!=j['pid'] or j['pending']:
            raise ValueError('Order does not match this session or is already pending.')
        if closing:
            if (not j['owned'] or order['size']!=abs(j['owned'])
                or order['side']!=('sell' if j['owned']>0 else 'buy')):
                raise ValueError('Exit no longer matches the verified bot position.')
        else:
            if (self.cancel.is_set() or j['state']!='RUNNING' or j['owned'] or
                time.monotonic()>=j['deadline']-20):
                return
            if self.loader(j['strategy_id'])!=j['strategy'] or self.caps()!=j['caps']:
                raise ValueError('Strategy changed during approval. Stop and review again.')
            if int(order['size'])>j['requested'] or not order.get('bracket_stop_loss_price') or not order.get('bracket_take_profit_price'):
                raise ValueError('Unverified quantity or protection prices.')
        detail={'symbol':j['strategy']['symbol'],'order':order,'decision':fresh['decision'],'run':j['run'],'reason':reason}
        # Reserve before the POST. The unique account/product/candle index survives restarts.
        with self.store.lock:
            with self.store.db:
                if not closing:
                    cur=self.store.db.execute('INSERT OR IGNORE INTO demo_entries VALUES(?,?,?,?)',
                                             (self.tag(s),j['pid'],j['bar'],oid))
                    if cur.rowcount!=1:
                        raise ValueError('An entry was already attempted on this candle.')
                self.store.db.execute('INSERT INTO exchange_attempts VALUES(?,?,?,?,?,?,?,?)',
                    (oid,self.tag(s),'demo',self.today(),'PENDING',fresh.get('risk_reservation_usd',0),
                     json.dumps(detail,allow_nan=False),instant()))
        j['pending']=dict(client_id=oid, order=order, before=j['owned'],detail=detail)
        try:
            if (not closing and self.cancel.is_set()) or self.stopping.is_set():
                self.update(oid,'CANCELLED',detail)
                j['pending']=None
                self.log('CANCELLED','Stopped before submission.',client_id=oid)
                return
            result=self.signed(s,'POST','/v2/orders',body=order).get('result')
            if not isinstance(result,dict) or not result.get('id'):
                raise self.unknown_error('No confirmed exchange order ID.')
        except self.unknown_error as e:
            self.unknown(str(e))
            return
        except self.exchange_error as e:
            self.update(oid,'REJECTED',dict(detail,error=str(e)))
            j['pending']=None
            j['state']='PAUSED'
            self.log('REJECTED',str(e),client_id=oid,order=order)
            return
        except Exception:
            self.unknown('No reliable order response. Check Delta Demo before continuing.')
            return
        self.record_order(result)

    def unknown(self, message):
        j=self.job
        pending=j['pending']
        j['state']='REVIEW'
        self.update(pending['client_id'],'UNKNOWN',dict(pending['detail'],error=message))
        if pending.get('last_unknown')!=message:
            self.log('UNKNOWN',message,client_id=pending['client_id'])
            pending['last_unknown']=message

    def reconcile(self):
        p=self.job['pending']
        result=self.get(self.owner,'/v2/orders/client_order_id/'+p['client_id'])
        self.record_order(result)

    def record_order(self, result):
        j=self.job
        p=j['pending']
        order,oid=p['order'],p['client_id']
        if (not isinstance(result,dict) or not result.get('id')
            or (result.get('client_order_id') and result['client_order_id']!=oid)
            or (result.get('product_id') is not None and str(result['product_id'])!=str(j['pid']))
            or result.get('side',order['side'])!=order['side']):
            self.unknown('Order identity could not be verified. No retry will be sent.')
            return
        info=pick(result,'id client_order_id product_id state size side unfilled_size average_fill_price bracket_stop_loss_price bracket_take_profit_price')
        # Keep Delta's order ID even if the next positions request times out.
        detail=dict(p['detail'],exchange=info)
        if detail!=p['detail']:
            self.update(oid,'PENDING',detail)
            p['detail']=detail
        if result.get('state') not in ('closed','cancelled','canceled') or result.get('unfilled_size') is None:
            if not p.get('reported'):
                self.log('PENDING','Waiting for a terminal exchange order state.',exchange=info,client_id=oid)
                p['reported']=True
            return
        size=lots(result.get('size'))
        filled=size-lots(result['unfilled_size'],0)
        if size!=order['size'] or not 0<=filled<=size:
            self.unknown('Delta reported an unexpected quantity. Check the order on Delta Demo.')
            return
        expected=p['before']+(filled if order['side']=='buy' else -filled)
        pos=self.position(self.owner,j['pid'])
        if pos['size']!=expected:
            self.unknown('Order fills and position disagree. Automatic entries suspended until reconciliation.')
            return
        self.update(oid,'ACKNOWLEDGED' if filled else 'UNFILLED',detail)
        j['account']['position']=pos
        j['owned']=expected
        j['pending']=None
        if filled and not order['reduce_only']:
            j['owned_entry']=float(pos['entry_price']) if pos.get('entry_price') else None
            j['stop']=float(order['bracket_stop_loss_price'])
            j['target']=float(order['bracket_take_profit_price'])
        if not expected:
            j['stop']=j['target']=None
        j['error']=''
        if j['state']=='REVIEW':
            j['state']='PAUSED'
        if order['reduce_only'] and expected:
            j['state']='PAUSED'
            j['exit_incomplete']=True
        else:
            j['exit_incomplete']=False
        category='UNFILLED' if not filled else 'PARTIAL' if filled<size else 'EXIT' if order['reduce_only'] else 'FILLED'
        self.log(category,f"Delta Demo {order['side']} filled {filled} of {size} lots. Signed position {expected}.",
                 client_id=oid,exchange=info,order=order,qty=filled,reason=p['detail']['reason'])

    def match_position(self):
        j=self.job
        pos=self.position(self.owner,j['pid'])
        j['account']['position']=pos
        if pos['size']==j['owned']:
            if (j['owned'] and j.get('owned_entry') is not None and
                    pos.get('entry_price') is not None and
                    float(pos['entry_price']) != j['owned_entry']):
                j['state']='REVIEW'
                raise ValueError('Position entry price changed outside this bot. No exit submitted.')
            return True
        if not pos['size'] and j['owned']:
            j['owned']=0
            j['stop']=j['target']=None
            j['exit_incomplete']=False
            self.log('EXIT','Delta reports the position is flat. Check the Demo fills for the execution price.')
            step=INTERVALS[j['strategy']['timeframe']]
            j['bar']=max(j['bar'],int(time.time()//step)*step-step)
            return False
        j['state']='REVIEW'
        raise ValueError('Delta position differs from the bot record. No order sent. Resolve it directly on Delta Demo.')

    def close(self, reason):
        j=self.job
        if j['pending']:
            raise ValueError('Order outcome pending. Reconcile before closing.')
        if not self.match_position() or not j['owned']:
            return
        data=self.calculate(self.owner,{'strategy_id':j['strategy_id'],'direction':'CLOSE',
                                       'requested_lots':abs(j['owned'])},automatic=j)
        self.send(self.owner,data,reason)

    def stop_now(self, reason):
        j=self.job
        j['state']='PAUSED'
        self.cancel.set()
        if j['pending']:
            self.reconcile()
            if j['pending']:
                raise ValueError('Entries stopped. Pending order still unresolved. Inspect Delta Demo directly.')
        if j['owned']:
            self.close(reason)
        if j['owned'] or j['pending']:
            raise ValueError('Entries stopped. Close is incomplete. Check Delta Demo and reconcile.')
        self.finish(reason+' Entries stopped. Check Delta for any remaining orders.')

    def step(self):
        with self.lock:
            if not self.active:
                return
            j,s=self.job,self.owner
            try:
                self.ensure_demo(s)
                if not self.valid(s):
                    return self.finish('Authorization expired. Inspect orders and positions on Delta Demo.')
                if time.monotonic()>=j['deadline']:
                    try:
                        self.stop_now('Session time limit reached.')
                    except Exception:
                        self.finish('Time limit reached. Close unverified. Inspect and manage any exposure on Delta Demo now.')
                    return
                if self.cancel.is_set():
                    return
                if j['pending']:
                    self.reconcile()
                    return
                if j['state']=='REVIEW':
                    return
                self.cycle()
                j['error']=''
            except Exception as e:
                if not self.active:
                    return
                if j['pending']:
                    j['state']='REVIEW'
                elif j['state']!='REVIEW':
                    j['state']='PAUSED'
                msg=str(e) if isinstance(e,(ValueError,RuntimeError)) else 'Unexpected exchange or data error. Check Delta Demo.'
                if j['error']!=msg:
                    j['error']=msg
                    self.log('ERROR',msg)
            finally:
                j['checked']=instant()

    def cycle(self):
        j,s=self.job,self.owner
        st=j['strategy']
        risk=st['risk']
        if not self.match_position():
            return
        if j.get('exit_incomplete'):
            return
        held='LONG' if j['owned']>0 else 'SHORT' if j['owned']<0 else None
        if held:
            ticker=self.market.ticker(st['symbol'])
            self.check_quote(ticker)
            mark=price_inputs(ticker)['mark']
            if not mark:
                raise ValueError('No mark price for Demo protection checks.')
            j['mark']=mark
            if (mark<=j['stop'] if held=='LONG' else mark>=j['stop']):
                return self.close('Stop-loss touched (polled mark)')
            if (mark>=j['target'] if held=='LONG' else mark<=j['target']):
                return self.close('Take-profit touched (polled mark)')
        bars=self.bars(st)
        current=bars[-1]['time']
        if current<=j['bar']:
            return
        j['bar']=current
        evaluated=signals(bars,st)
        if st.get('rules'):
            signal,why=evaluate_rules(evaluated['indicators'],bars,st['rules'],len(bars)-1,held)
        else:
            signal=evaluated['signals'][-1]
            why='Built-in '+st['code']+' on completed Demo candles.'
        result=signal or ('HOLD' if held else 'NO_SIGNAL')
        self.log('SIGNAL_CHECK',why,candle_utc=tick_id(current),symbol=st['symbol'],
                 timeframe=st['timeframe'],result=result,details=why)
        if held:
            if risk['ai_enabled']:
                regime=market_regime(bars)
                if regime.get('state')=='ALERT':
                    return self.close('Local AI anomaly protection: '+regime['reason'])
            if (held=='LONG' and signal in ('EXIT_LONG','SHORT')) or (held=='SHORT' and signal in ('EXIT_SHORT','LONG')):
                self.close('Strategy exit: '+signal+' — '+why)
            return
        if j['state']!='RUNNING' or signal not in ('LONG','SHORT'):
            return
        if self.loader(j['strategy_id'])!=st or self.caps()!=j['caps']:
            raise ValueError('Saved rules or global limits changed. Stop and review a new Demo session.')
        fresh=self.calculate(s,{'strategy_id':j['strategy_id'],'direction':signal,
                                'requested_lots':j['requested']},automatic=j)
        g=fresh['decision']
        j['mark']=g.get('quote',{}).get('mark')
        self.log(g['status'],' '.join(g['reasons']),direction=signal,reason=g['reasons'],
                 symbol=st['symbol'],timeframe=st['timeframe'],candle_utc=tick_id(current),
                 **{k:v for k,v in g.items() if k!='reasons'})
        if not fresh.get('order') or g['status'] not in ('APPROVE','RESIZE'):
            return
        if fresh['exchange_leverage']!=j['leverage']:
            raise ValueError('Leverage changed. Review the session again.')
        if time.time()-current >= 2*INTERVALS[st['timeframe']]:
            raise ValueError('Signal expired before order submission.')
        self.send(s,fresh,'Completed candle: '+signal+' — '+why)

    def action(self, s, action, run):
        if not self.owns(s) or self.job['run']!=run:
            raise ValueError('Active session does not belong to this browser or the session has changed.')
        j=self.job
        if action in ('stop','emergency'):
            self.stop_now('Emergency stop.' if action=='emergency' else 'User requested stop.')
        elif action=='reconcile':
            if j['pending']:
                self.reconcile()
            else:
                self.match_position()
                if j['state']=='REVIEW':
                    j['state']='PAUSED'
            j['account']=self.account(s,j['strategy'])
            if not j['pending']:
                j['error']=''
        elif action=='close':
            if not j['owned']:
                raise ValueError('No confirmed bot position to close.')
            j['state']='PAUSED'
            self.close('Manual close and pause')
        elif action=='pause':
            if j['state']!='RUNNING':
                raise ValueError('Only a running session can be paused.')
            j['state']='PAUSED'
            self.log('PAUSE','New entries paused. Verified positions are still monitored.')
        elif action=='resume':
            if (j['state']!='PAUSED' or j['pending'] or self.cancel.is_set() or
                j.get('exit_incomplete') or time.monotonic()>=j['deadline']-20):
                raise ValueError('Resolve pending orders or stop and review a new session first.')
            if self.loader(j['strategy_id'])!=j['strategy'] or self.caps()!=j['caps']:
                raise ValueError('Rules changed. Stop the session and review again.')
            self.match_position()
            if not j['owned']:
                j['account']=self.account(s,j['strategy'])
                self.clean_book(s,j['strategy'],j['account'],j['allocation'])
                j['bar']=self.bars(j['strategy'])[-1]['time']
            j['state']='RUNNING'
            j['error']=''
            self.log('RESUME','Waiting for a new completed candle.')
        else:
            raise ValueError('Unknown Demo bot control.')
        return self.public(s)

    def attach(self, router):
        from fastapi import APIRouter
        api=APIRouter(prefix='/auto')

        def guard(fn):
            try:
                return fn()
            except HTTPException:
                raise
            except (ValueError,RuntimeError) as exc:
                raise HTTPException(400,str(exc)[:500]) from None
            except (KeyError,TypeError,ArithmeticError):
                raise HTTPException(400,'Invalid Demo input or unexpected Delta response. Check the selected account.') from None

        def auth(request):
            s=self.session_for(request)
            self.ensure_demo(s)
            return s

        @api.get('/status')
        def status(request:Request):
            with self.lock:
                return guard(lambda:self.public(self.session_for(request,False)))

        @api.get('/wallet')
        def wallet(request:Request):
            s=guard(lambda:auth(request))
            return guard(lambda:dict(wallet=self.wallet(s),reserved=self.committed(s),checked=instant()))

        @api.get('/account/{strategy_id}')
        def account(request:Request,strategy_id:int):
            s=guard(lambda:auth(request))
            def read():
                snapshot=self.job
                st=snapshot['strategy'] if self.owns(s) and snapshot['strategy_id']==strategy_id else self.loader(strategy_id)
                return self.account(s,st)
            return guard(read)

        @api.get('/fills/{strategy_id}')
        def fills(request:Request,strategy_id:int):
            def read():
                s=auth(request)
                st=self.job['strategy'] if self.owns(s) and self.job['strategy_id']==strategy_id else self.loader(strategy_id)
                p=self.market.product(st['symbol'])
                rows=self.get(s,'/v2/fills',{'product_ids':str(int(p['id'])),'page_size':50})
                if not isinstance(rows,list):
                    raise ValueError('Demo fills unavailable.')
                return {'symbol':st['symbol'],'fills':[pick(f,'id created_at product_id product_symbol order_id side size price commission settling_asset_symbol') for f in rows]}
            return guard(read)

        @api.post('/review')
        def review(request:Request,body:dict):
            with self.lock:
                return guard(lambda:self.review(auth(request),body))

        @api.post('/start')
        def start(request:Request,response:Response,body:dict):
            with self.lock:
                result=guard(lambda:self.start(auth(request),body))
                response.set_cookie(self.cookie,request.cookies[self.cookie],httponly=True,
                    secure=self.hosted() or request.url.scheme=='https',samesite='strict',max_age=self.ttl,path='/')
                return result

        @api.post('/control/{action}')
        def control(request:Request,action:str,body:dict):
            run=body.get('run')
            # Latch stop even if a background read is still in progress.
            if action in ('emergency','stop') and self.owns(self.registry.get(request.cookies.get(self.cookie,''))) and self.job['run']==run:
                self.cancel.set()
            with self.lock:
                return guard(lambda:self.action(auth(request),action,run))

        @api.get('/events')
        def events(request:Request,before:int=0):
            return guard(lambda:self.events(auth(request),before))

        @api.post('/explain/{event_id}')
        def explain(request:Request,event_id:int):
            def run():
                s=auth(request)
                rows=self.store.fetch('SELECT category,detail FROM demo_log WHERE id=? AND account_tag=?',(event_id,self.tag(s)))
                if not rows:
                    raise ValueError('Demo event unavailable for this account.')
                event=rows[0]
                event['detail']=json.loads(event['detail'])
                return nemotron.explain(event)
            return guard(run)
        router.include_router(api)
