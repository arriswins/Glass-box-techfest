"""Glass-Box paper risk, causal indicators, and backtester.

This code NEVER sends exchange orders. Prices come from Delta public APIs.
All monetary values are USD unless explicitly converted at a user-supplied FX rate.
"""
from __future__ import annotations
from math import floor, isfinite, sqrt
from typing import Any
import numpy as np
from rule_engine import validate_rules, evaluate_rules, describe

INTERVALS = {'1m':60,'3m':180,'5m':300,'15m':900,'30m':1800,'1h':3600,'2h':7200,'4h':14400,'1d':86400}
STRATEGIES = {
    'macd_rsi': {'label':'MACD crossover + RSI filter','params':{'fast':12,'slow':26,'signal':9,'rsi_period':14,'rsi_long':50,'rsi_short':50}},
    'ema_cross': {'label':'EMA crossover','params':{'fast':9,'slow':21}},
    'rsi_reversal': {'label':'RSI mean reversion','params':{'rsi_period':14,'oversold':30,'overbought':70}},
    'bb_breakout': {'label':'Bollinger breakout','params':{'period':20,'stddev':2.0}},
}
DEFAULT_RISK = {'risk_pct':1.0,'daily_loss_pct':3.0,'stop_pct':2.0,'target_pct':4.0,'leverage':3.0,'max_lots':40,'max_spread_pct':1.0,'max_volatility_pct':12.0,'min_rr':1.5,'allow_resize':True,'allow_short':True,'fee_buffer_pct':0.05}


def finite_num(v:Any, field:str, lo:float, hi:float)->float:
    try:
        if isinstance(v,bool):raise ValueError()
        n=float(v)
        if not isfinite(n) or not lo<=n<=hi:raise ValueError()
        return n
    except (ValueError,TypeError,OverflowError):raise ValueError(f'{field} must be between {lo} and {hi}.') from None


def validate_strategy(d:dict)->dict:
    if not isinstance(d,dict): raise ValueError('Strategy must be an object.')
    kind=d.get('kind')
    if kind not in ('futures','options'):raise ValueError('Choose futures or options.')
    code=d.get('code')
    if code not in STRATEGIES:raise ValueError('Unsupported strategy template.')
    name=str(d.get('name') or '').strip()[:65]
    if not name:raise ValueError('Strategy name required.')
    symbol=str(d.get('symbol','')).strip().upper()
    if not symbol or len(symbol)>80 or not all(c.isalnum() or c in '-_' for c in symbol):raise ValueError('Select a valid Delta contract symbol.')
    tf=d.get('timeframe')
    if tf not in INTERVALS:raise ValueError('Unsupported timeframe.')
    provided=d.get('params')
    if not isinstance(provided,dict):raise ValueError('Enter all strategy parameters; none are filled automatically.')
    params={}
    for field,default in STRATEGIES[code]['params'].items():
        v=finite_num(provided.get(field),field,0.01,1000)
        if field not in ('stddev','rsi_long','rsi_short','oversold','overbought'):
            if v != int(v):raise ValueError(f'{field} must be a whole number.')
            v=int(v)
        params[field]=v
    if code in ('macd_rsi','ema_cross') and params['fast']>=params['slow']:raise ValueError('Fast period must be below slow period.')
    for field in ('rsi_long','rsi_short','oversold','overbought'):
        if field in params and not 0<params[field]<100:raise ValueError(f'{field} must be between 0 and 100.')
    if code=='rsi_reversal' and params['oversold']>=params['overbought']:raise ValueError('Oversold must be less than overbought.')
    risk_in=d.get('risk')
    if not isinstance(risk_in,dict):raise ValueError('Enter all risk parameters; none are filled automatically.')
    # New strategies use USD amounts. Old V4 strategies stored as percent remain
    # readable; do not silently reinterpret their historical risk settings.
    v5=('risk_usd' in risk_in or risk_in.get('risk_schema')==2)
    risk={}
    if v5:
        for key,lo,hi in [('risk_usd',0.01,1e9),('daily_loss_usd',0.01,1e9),
                          ('stop_usd',0.01,1e9),('target_usd',0.01,1e9),
                          ('leverage',1,200),('max_lots',1,100000),('min_rr',0.1,30)]:
            risk[key]=finite_num(risk_in.get(key),key,lo,hi)
        risk['risk_schema']=2
        for key in ('spread_enabled','volatility_enabled','slippage_enabled','ai_enabled',
                    'allow_resize','allow_short'):
            if key not in risk_in or not isinstance(risk_in[key],bool):
                raise ValueError(f'Set the {key.replace("_", " ")} toggle explicitly.')
            risk[key]=risk_in[key]
        for enabled,key,lo,hi in [('spread_enabled','max_spread_pct',0.0001,50),
                                  ('volatility_enabled','max_volatility_pct',0.001,200),
                                  ('slippage_enabled','fee_buffer_pct',0,5)]:
            risk[key]=finite_num(risk_in.get(key),key,lo,hi) if risk[enabled] else None
        if risk['target_usd']/risk['stop_usd']+1e-10<risk['min_rr']:
            raise ValueError('Target USD / stop USD is below minimum risk:reward ratio.')
        if risk['stop_usd']>risk['risk_usd']:
            raise ValueError('Stop-loss USD must be no higher than risk per trade USD. Leave room for fees and slippage.')
    else:
        specs={'risk_pct':(.01,25),'daily_loss_pct':(.1,75),'stop_pct':(.01,80),'target_pct':(.01,500),
               'leverage':(1,200),'max_lots':(1,100000),'max_spread_pct':(.001,50),
               'max_volatility_pct':(.01,200),'min_rr':(.1,30),'fee_buffer_pct':(0,5)}
        for key,(lo,hi) in specs.items():risk[key]=finite_num(risk_in.get(key),key,lo,hi)
        for key in ('allow_resize','allow_short'):
            if key not in risk_in or not isinstance(risk_in[key],bool):
                raise ValueError(f'Please set {key.replace(chr(95), chr(32))}.')
            risk[key]=risk_in[key]
        if risk['target_pct']/risk['stop_pct'] < risk['min_rr']:
            raise ValueError('Target/stop ratio is below the configured minimum risk:reward ratio.')
    if risk['max_lots'] != int(risk['max_lots']): raise ValueError('Max contracts must be a whole number.')
    risk['max_lots']=int(risk['max_lots'])
    if kind=='options':
        if risk['leverage']!=1: raise ValueError('Long-premium options require 1x (premium paid in full).')
        risk['allow_short']=False
    result={'name':name,'kind':kind,'symbol':symbol,'timeframe':tf,'code':code,'params':params,'risk':risk}
    if 'rules' in d:
        result['rules']=validate_rules(d['rules'],code,kind)
    return result


def ema(values:list[float],period:int)->list[float|None]:
    out=[None]*len(values)
    if len(values)<period:return out
    x=sum(values[:period])/period
    out[period-1]=x
    alpha=2/(period+1)
    for i in range(period,len(values)):
        x=alpha*values[i]+(1-alpha)*x;out[i]=x
    return out


def rsi(values:list[float],period:int)->list[float|None]:
    out=[None]*len(values)
    if len(values)<=period:return out
    gains=[max(0,values[i]-values[i-1]) for i in range(1,len(values))]
    losses=[max(0,values[i-1]-values[i]) for i in range(1,len(values))]
    avg_gain=sum(gains[:period])/period;avg_loss=sum(losses[:period])/period
    out[period]=100 if avg_loss==0 else 100-(100/(1+avg_gain/avg_loss))
    for i in range(period+1,len(values)):
        avg_gain=(avg_gain*(period-1)+gains[i-1])/period
        avg_loss=(avg_loss*(period-1)+losses[i-1])/period
        out[i]=100 if avg_loss==0 else 100-(100/(1+avg_gain/avg_loss))
    return out


def signals(bars:list[dict],cfg:dict)->dict:
    """Reconstruct signals using COMPLETED bars only; outputs indexed signals."""
    if not bars:return {'signals':[],'indicators':{}}
    c=[float(b['close']) for b in bars];p=cfg['params'];code=cfg['code']
    out=[None]*len(bars);ind={}
    if code=='macd_rsi':
        e1,e2=ema(c,p['fast']),ema(c,p['slow'])
        m=[None if a is None or b is None else a-b for a,b in zip(e1,e2)]
        first=next((i for i,x in enumerate(m) if x is not None),len(m))
        sig=[None]*len(m)
        if first<len(m):sig[first:]=ema(m[first:],p['signal'])
        rs=rsi(c,p['rsi_period']);ind={'macd':m,'macd_signal':sig,'rsi':rs}
        for i in range(1,len(c)):
            if None in (m[i-1],sig[i-1],m[i],sig[i],rs[i]):continue
            if m[i-1]<=sig[i-1] and m[i]>sig[i] and rs[i]>p['rsi_long']:out[i]='LONG'
            elif m[i-1]>=sig[i-1] and m[i]<sig[i] and rs[i]<p['rsi_short']:out[i]='SHORT'
            elif m[i-1]<=sig[i-1] and m[i]>sig[i]:out[i]='EXIT_SHORT'
            elif m[i-1]>=sig[i-1] and m[i]<sig[i]:out[i]='EXIT_LONG'
    elif code=='ema_cross':
        e1,e2=ema(c,p['fast']),ema(c,p['slow']);ind={'fast_ema':e1,'slow_ema':e2}
        for i in range(1,len(c)):
            if None in (e1[i-1],e2[i-1],e1[i],e2[i]):continue
            if e1[i-1]<=e2[i-1] and e1[i]>e2[i]:out[i]='LONG'
            if e1[i-1]>=e2[i-1] and e1[i]<e2[i]:out[i]='SHORT'
    elif code=='rsi_reversal':
        rs=rsi(c,p['rsi_period']);ind={'rsi':rs}
        for i in range(1,len(c)):
            if rs[i] is None or rs[i-1] is None:continue
            if rs[i-1]<=p['oversold'] and rs[i]>p['oversold']:out[i]='LONG'
            elif rs[i-1]>=p['overbought'] and rs[i]<p['overbought']:out[i]='SHORT'
    else:
        mid=[None]*len(c);upper=[None]*len(c);lower=[None]*len(c);n=p['period']
        for i in range(n-1,len(c)):
            win=np.array(c[i-n+1:i+1]);mid[i]=float(np.mean(win));sd=float(np.std(win))
            upper[i]=mid[i]+p['stddev']*sd;lower[i]=mid[i]-p['stddev']*sd
        ind={'bb_upper':upper,'bb_lower':lower,'bb_mid':mid}
        for i in range(1,len(c)):
            if upper[i-1] is None or lower[i-1] is None:continue
            if c[i-1]<=upper[i-1] and c[i]>upper[i]:out[i]='LONG'
            elif c[i-1]>=lower[i-1] and c[i]<lower[i]:out[i]='SHORT'
    if cfg.get('rules') is not None:
        out=[evaluate_rules(ind,bars,cfg['rules'],i)[0] for i in range(len(bars))]
    return {'signals':out,'indicators':ind}


def market_regime(bars:list[dict],use_model:bool=True)->dict:
    """Local unsupervised Isolation Forest; not GPT/Gemini and not a reversal probability.
    Train only on past completed candle features; score latest completed candle.
    """
    base={'model':'IsolationForest (local, unsupervised)','threshold':0.0,
          'score_kind':'signed anomaly decision margin; negative means unusual'}
    if len(bars)<90:return dict(base,state='INSUFFICIENT_DATA',score=None,reason='At least 90 completed candles are needed to learn a baseline.')
    closes=np.array([float(x['close']) for x in bars],dtype=float)
    highs=np.array([float(x['high']) for x in bars],dtype=float)
    lows=np.array([float(x['low']) for x in bars],dtype=float)
    if np.any(closes<=0):return dict(base,state='INSUFFICIENT_DATA',score=None,reason='Invalid market prices.')
    returns=np.diff(np.log(closes))
    X=[]
    for i in range(21,len(closes)):
        r=returns[i-20:i];rng=(highs[i]-lows[i])/closes[i]
        X.append([float(np.std(r)*sqrt(20)*100),float(abs(np.sum(r))*100),float(rng*100)])
    X=np.array(X)
    if len(X)<65:return dict(base,state='INSUFFICIENT_DATA',score=None,reason='Not enough baseline samples.')
    if not use_model:
        latest=X[-1]
        return {'state':'FILTER_ONLY','model':None,'score':None,
                'reason':'Numeric volatility check only; anomaly model is switched off.',
                'features':{'realized_volatility_pct':round(float(latest[0]),4),
                            'trend_strength_pct':round(float(latest[1]),4),
                            'bar_range_pct':round(float(latest[2]),4)}}
    from sklearn.ensemble import IsolationForest
    model=IsolationForest(n_estimators=60,contamination=.08,random_state=42,n_jobs=1)
    model.fit(X[:-1])
    score=float(model.decision_function(X[-1:])[0]);pred=int(model.predict(X[-1:])[0])
    names=['20-candle realized volatility','20-candle net trend','latest candle range']
    latest=X[-1];baseline=np.median(X[:-1],axis=0)
    ratios=latest/np.maximum(baseline,1e-9)
    standout=int(np.argmax(np.abs(np.log(np.maximum(ratios,1e-8)))))
    movement=('higher' if latest[standout]>=baseline[standout] else 'lower')
    feature_sentence=(f'{names[standout].capitalize()} is {latest[standout]:.3f}% vs '
                      f'{baseline[standout]:.3f}% historically ({movement} than usual).')
    state='ALERT' if pred<0 else 'NORMAL'
    explanation=(f'Unusual combination of market features detected. {feature_sentence} '
                 f'The model score is {score:+.4f}; a value below 0 triggers protection. '
                 'This is anomaly detection, not a forecast of the next price move.' if pred<0 else
                 f'Market features resemble the historical baseline. {feature_sentence} '
                 f'The model score is {score:+.4f} (alert threshold: below 0).')
    return dict(base,state=state,score=round(score,5),reason=explanation,
                baseline_candles=len(X)-1,
                features={'realized_volatility_pct':round(float(latest[0]),4),
                          'trend_strength_pct':round(float(latest[1]),4),
                          'bar_range_pct':round(float(latest[2]),4)},
                baseline={'realized_volatility_pct':round(float(baseline[0]),4),
                          'trend_strength_pct':round(float(baseline[1]),4),
                          'bar_range_pct':round(float(baseline[2]),4)})


def is_v5(risk:dict)->bool:
    return risk.get('risk_schema')==2 or 'risk_usd' in risk


def slip_pct(risk:dict)->float:
    if is_v5(risk) and not risk['slippage_enabled']:return 0.0
    return float(risk.get('fee_buffer_pct') or 0.0)


def fee_rate_from_product(product:dict)->tuple[float,str]:
    raw=product.get('taker_commission_rate')
    if raw is None or raw=='':
        return 0.0005,'ILLUSTRATIVE_FALLBACK_0.05_PCT'
    rate=float(raw)
    if not isfinite(rate) or rate<0 or rate>0.1:raise ValueError('Unexpected Delta product taker fee; cannot simulate safely.')
    return rate,'DELTA_PRODUCT_TAKER_RATE'


def entry_stop_target(risk:dict,entry:float,requested_lots:int,contract:float,direction:str)->tuple[float,float]:
    if is_v5(risk):
        # Dollar stop/target are total gross amounts for the quantity passed in.
        # The caller must pass final approved lots, not the original request.
        stopdist=risk['stop_usd']/requested_lots/contract
        targetdist=risk['target_usd']/requested_lots/contract
    else:
        stopdist=entry*risk['stop_pct']/100
        targetdist=entry*risk['target_pct']/100
    sign=1 if direction=='LONG' else -1
    stop=entry-sign*stopdist
    target=entry+sign*targetdist
    if stop<=0 or target<=0:
        raise ValueError('USD stop/target distance exceeds feasible contract prices; reduce amounts or change lots.')
    return stop,target

def price_inputs(ticker:dict)->dict:
    q=ticker.get('quotes') or {}
    def getpos(v):
        try:
            n=float(v);return n if isfinite(n) and n>0 else None
        except (TypeError,ValueError):return None
    bid=getpos(q.get('best_bid'));ask=getpos(q.get('best_ask'))
    mark=getpos(ticker.get('mark_price')) or getpos(ticker.get('close'))
    if bid is not None and ask is not None and ask<bid:bid=ask=None
    spread=100*(ask-bid)/((ask+bid)/2) if bid is not None and ask is not None else None
    return {'mark':mark,'bid':bid,'ask':ask,'spread_pct':spread}


def proposed_entry(cfg:dict,product:dict,ticker:dict,principal_usd:float,equity_usd:float,
                   day_loss_usd:float,requested_lots:int,direction:str,regime:dict|None=None,
                   max_margin_pct:float|None=None)->dict:
    """Risk gate on real quotes. The execution remains internal paper-only."""
    risk=cfg['risk'];p=price_inputs(ticker);usd=is_v5(risk)
    base={'status':'BLOCK','approved_lots':0,'requested_lots':requested_lots,
          'reasons':[],'quote':p,'regime':regime or {}}
    if direction not in ('LONG','SHORT'):raise ValueError('Invalid direction.')
    if requested_lots<1:raise ValueError('Requested lots must be positive.')
    if cfg['kind']=='options' and direction=='SHORT':
        base['reasons'].append('Short options are not supported; only long premium positions can be paper traded.');return base
    if direction=='SHORT' and not risk['allow_short']:
        base['reasons'].append('Short entries are switched OFF in this strategy.');return base
    contract=float(product.get('contract_value') or ticker.get('contract_value') or 0)
    fee,fee_source=fee_rate_from_product(product)
    if not isfinite(contract) or contract<=0:
        base['reasons'].append('Delta contract multiplier unavailable.');return base
    if p['bid'] is None or p['ask'] is None:
        base['reasons'].append('No current Delta bid/ask quote: cannot estimate a fill.');return base
    if (not usd or risk['spread_enabled']) and p['spread_pct']>risk['max_spread_pct']:
        base['reasons'].append(f'Bid-ask spread {p["spread_pct"]:.4f}% exceeds the {risk["max_spread_pct"]:.4f}% limit.');return base
    if (not usd or risk['ai_enabled']) and (regime or {}).get('state')=='ALERT':
        base['reasons'].append('Local anomaly detector flagged unusual market features; AI protection is ON. '+str((regime or {}).get('reason','')));return base
    observed_vol=(regime or {}).get('features',{}).get('realized_volatility_pct')
    if (not usd or risk['volatility_enabled']) and observed_vol is not None and float(observed_vol)>risk['max_volatility_pct']:
        base['reasons'].append(f'Observed 20-candle volatility {float(observed_vol):.4f}% exceeds {risk["max_volatility_pct"]:.4f}% cap.');return base
    if (not usd or risk['ai_enabled'] or risk['volatility_enabled']) and (regime or {}).get('state')=='INSUFFICIENT_DATA':
        base['reasons'].append('Protection filter requires at least 90 completed candles.');return base
    entry=fill_price(ticker,'buy' if direction=='LONG' else 'sell',slippage_pct=slip_pct(risk) if usd else .015)
    slip=slip_pct(risk)/100
    if usd:
        budget=max(0,min(risk['risk_usd'],risk['daily_loss_usd']+day_loss_usd))
    else:
        budget=max(0,min(equity_usd*risk['risk_pct']/100,principal_usd*risk['daily_loss_pct']/100+day_loss_usd))
    notional=entry*contract
    leverage=1 if cfg['kind']=='options' else risk['leverage']
    max_margin_fraction=(max_margin_pct if max_margin_pct is not None else 100)/100
    affordable=floor(max(0,equity_usd)*max_margin_fraction*leverage/notional)
    # Entry fee also needs available cash/margin.
    affordable=min(affordable,floor(max(0,equity_usd)/(notional/leverage+notional*fee)))
    limit=max(0,min(affordable,risk['max_lots'],requested_lots))
    lots=0;stop=target=entry;total_loss=fees=reserve=0
    for candidate in range(limit,0,-1):
        try:cs,ct=entry_stop_target(risk,entry,candidate,contract,direction)
        except ValueError:continue
        gross_loss=(entry*contract*candidate if cfg['kind']=='options' else abs(entry-cs)*contract*candidate)
        cf=(entry+max(entry,cs))*contract*candidate*fee
        cr=2*max(entry,cs)*contract*candidate*slip
        if gross_loss+cf+cr<=budget+1e-9:
            lots=candidate;stop,target=cs,ct;fees,reserve=cf,cr;total_loss=gross_loss+cf+cr;break
    base.update(entry_price=entry,stop_price=stop,target_price=target,
                contract_value=contract,fee_rate=fee,fee_source=fee_source,
                estimated_entry_fee_usd=round(entry*contract*lots*fee,6),
                estimated_round_trip_fees_usd=round(fees,6),
                estimated_slippage_reserve_usd=round(reserve,6),
                estimated_risk_per_lot_usd=round(total_loss/lots,6) if lots else 0,
                estimated_total_risk_usd=round(total_loss,6),
                planned_gross_stop_usd=round(abs(entry-stop)*contract*lots,6) if lots else None,
                planned_gross_target_usd=round(abs(target-entry)*contract*lots,6) if lots else None,
                risk_budget_usd=round(budget,5),max_lots_by_risk=lots,
                max_lots_by_margin=affordable,
                estimated_margin_usd=round(lots*notional/leverage,5),
                slippage_enabled=(risk.get('slippage_enabled',True) if usd else True),
                risk_units='USD' if usd else 'LEGACY_PERCENTAGE')
    if equity_usd<=0:base['reasons'].append('No virtual equity.');return base
    if lots<1:
        base['reasons'].append(f'No whole contract fits available risk ${budget:.2f} and margin; including expected exit loss, fees and slippage.');return base
    if lots<requested_lots:
        if not risk['allow_resize']:
            base['reasons'].append(f'{requested_lots} lots exceeds safe maximum {lots}. Auto-resize is OFF.');return base
        base.update(status='RESIZE',approved_lots=lots)
        base['reasons'].append(f'Approved {lots}/{requested_lots} lots after dollar-risk, fee and margin checks. Gross USD stop and target remain fixed for the approved quantity.')
    else:
        base.update(status='APPROVE',approved_lots=lots)
        base['reasons'].append(f'Approved {lots} lots: estimated stop loss, two-side fees and slippage fit ${budget:.2f} available risk budget.')
    return base

def fill_price(ticker:dict,side:str,slippage_pct:float=.015)->float:
    p=price_inputs(ticker)
    if side=='buy':
        if p['ask'] is None:raise ValueError('No ask quote; paper fill refused.')
        return p['ask']*(1+slippage_pct/100)
    if p['bid'] is None:raise ValueError('No bid quote; paper fill refused.')
    return p['bid']*(1-slippage_pct/100)


def pnl_usd(position:dict,exit_price:float)->float:
    sign=1 if position['direction']=='LONG' else -1
    return (exit_price-position['entry_price'])*sign*position['qty']*position['contract_value']


def backtest(bars:list[dict],cfg:dict,product:dict,initial_usd:float,requested_lots:int)->dict:
    """Causal bar-close signals, next-bar-open fills; conservative stop-before-target.
    Historical fees & spread are APPROXIMATIONS, not recorded bid/ask fills.
    """
    if is_v5(cfg['risk']):
        return backtest_usd(bars,cfg,product,initial_usd,requested_lots)
    initial_usd=finite_num(initial_usd,'principal',1,1e9)
    requested_lots=int(finite_num(requested_lots,'requested lots',1,1e6))
    if len(bars)<75:raise ValueError('At least 75 historical candles required for backtest.')
    evaluated=signals(bars,cfg);sigs=evaluated['signals'];risk=cfg['risk'];contract=float(product.get('contract_value') or 0)
    if contract<=0:raise ValueError('Contract multiplier unavailable.')
    fee=float(product.get('taker_commission_rate') or 0)
    slip=risk['fee_buffer_pct']/100
    cash=initial_usd;position=None;trades=[];curve=[];wins=0;daily_losses={}
    for i in range(1,len(bars)):
        today=int(bars[i]['time']//86400)
        b=bars[i];prev=(evaluate_rules(evaluated['indicators'],bars,cfg['rules'],i-1,position['direction'] if position else None)[0] if cfg.get('rules') else sigs[i-1]);op=float(b['open']);high=float(b['high']);low=float(b['low'])
        if position:
            exit_px=None;reason=''
            if position['direction']=='LONG':
                if low<=position['stop']:exit_px=min(op,position['stop']);reason='Stop-loss (conservative same-bar assumption)'
                elif high>=position['target']:exit_px=position['target'];reason='Take-profit'
                elif prev in ('SHORT','EXIT_LONG'):exit_px=op;reason='Strategy exit'
            else:
                if high>=position['stop']:exit_px=max(op,position['stop']);reason='Stop-loss (conservative same-bar assumption)'
                elif low<=position['target']:exit_px=position['target'];reason='Take-profit'
                elif prev in ('LONG','EXIT_SHORT'):exit_px=op;reason='Strategy exit'
            if exit_px is not None:
                exit_px*=1-slip if position['direction']=='LONG' else 1+slip
                gross=pnl_usd(position,exit_px)
                fees=(position['entry_price']+exit_px)*position['qty']*contract*fee
                net=gross-fees;cash+=net
                if net>0:wins+=1
                daily_losses[today]=daily_losses.get(today,0)+min(0,net)
                trades.append({'time':b['time'],'side':position['direction'],'qty':position['qty'],
                               'entry':round(position['entry_price'],5),'exit':round(exit_px,5),
                               'net':round(net,5),'reason':reason})
                position=None
        if position is None and prev in ('LONG','SHORT'):
            direction=prev
            if cfg['kind']=='options' and direction=='SHORT':continue
            if direction=='SHORT' and not risk['allow_short']:continue
            remaining=max(0,min(cash*risk['risk_pct']/100,initial_usd*risk['daily_loss_pct']/100+daily_losses.get(today,0)))
            if remaining<=0:continue
            entry=op*(1+slip if direction=='LONG' else 1-slip)
            dist=entry*risk['stop_pct']/100
            per_lot=contract*((entry if cfg['kind']=='options' else dist)+2*entry*(fee+slip))
            max_by_margin=floor(cash*(1 if cfg['kind']=='options' else risk['leverage'])/(entry*contract))
            qty=min(requested_lots,risk['max_lots'],floor(remaining/per_lot) if per_lot else 0,max_by_margin)
            if qty<requested_lots and not risk['allow_resize']:continue
            if qty>=1:
                position={'entry_price':entry,'direction':direction,'qty':qty,'contract_value':contract,
                          'stop':entry+(dist if direction=='SHORT' else -dist),
                          'target':entry+(entry*risk['target_pct']/100)*(-1 if direction=='SHORT' else 1)}
        unreal=pnl_usd(position,float(b['close'])) if position else 0
        curve.append({'time':b['time'],'equity':round(cash+unreal,4)})
    equity=curve[-1]['equity'] if curve else cash
    peak=initial_usd;maxdd=0
    for point in curve:
        peak=max(peak,point['equity'])
        maxdd=max(maxdd,100*(peak-point['equity'])/peak)
    return {'starting_capital_usd':round(initial_usd,4),'ending_equity_usd':round(equity,4),
            'return_pct':round(100*(equity/initial_usd-1),3),'trade_count':len(trades),
            'win_rate_pct':round(100*wins/len(trades),2) if trades else 0,
            'max_drawdown_pct':round(maxdd,3),'trades':trades[-75:],'equity_curve':curve[::max(1,len(curve)//250)],
            'notes':['Signals use completed candles and fills on the next bar.','Historical spread, slippage and fees are estimated, not actual historical executions.',
                     'Stop is checked before target when both occur in a candle; intrabar ordering is unknown.',
                     'Historical results do not predict future returns.','No real or Delta testnet orders are placed.']}


def backtest_usd(bars:list[dict],cfg:dict,product:dict,initial_usd:float,requested_lots:int)->dict:
    """Causal candle backtest for the USD risk schema; approximates fill costs.
    Live AI, spread and volatility gates are NOT backtested, due to absent historical L2 quotes.
    """
    initial_usd=finite_num(initial_usd,'principal',1,1e9)
    requested_lots=int(finite_num(requested_lots,'requested lots',1,1e6))
    if len(bars)<75:raise ValueError('At least 75 completed candles are required.')
    risk=cfg['risk'];contract=float(product.get('contract_value') or 0)
    if not contract>0:raise ValueError('Contract multiplier missing.')
    fee,fee_src=fee_rate_from_product(product)
    slip=slip_pct(risk)/100
    sig=signals(bars,cfg);cash=initial_usd;position=None;trades=[];curve=[];wins=0;daily_losses={}
    for i in range(1,len(bars)):
        b=bars[i];op=float(b['open']);high=float(b['high']);low=float(b['low'])
        # IST calendar day, not midnight UTC.
        from datetime import datetime,timezone
        from zoneinfo import ZoneInfo
        today=datetime.fromtimestamp(b['time'],timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).date().isoformat()
        prev=(evaluate_rules(sig['indicators'],bars,cfg['rules'],i-1,position['direction'] if position else None)[0]
              if cfg.get('rules') else sig['signals'][i-1])
        if position:
            direction=position['direction'];exit_px=None;reason=''
            if direction=='LONG':
                if low<=position['stop']:exit_px=min(op,position['stop']);reason='Stop-loss (stop first if both hit)'
                elif high>=position['target']:exit_px=position['target'];reason='Take-profit'
                elif prev in ('SHORT','EXIT_LONG'):exit_px=op;reason='Strategy exit condition'
            else:
                if high>=position['stop']:exit_px=max(op,position['stop']);reason='Stop-loss (stop first if both hit)'
                elif low<=position['target']:exit_px=position['target'];reason='Take-profit'
                elif prev in ('LONG','EXIT_SHORT'):exit_px=op;reason='Strategy exit condition'
            if exit_px is not None:
                exit_px*=1-slip if direction=='LONG' else 1+slip
                gross=pnl_usd(position,exit_px)
                fees=(position['entry_price']+exit_px)*position['qty']*contract*fee
                net=gross-fees;cash+=net;wins+=int(net>0)
                daily_losses[today]=daily_losses.get(today,0)+min(net,0)
                trades.append({'time':b['time'],'side':direction,'qty':position['qty'],
                               'entry':round(position['entry_price'],5),'exit':round(exit_px,5),
                               'net':round(net,5),'fee':round(fees,5),'reason':reason})
                position=None
        if position is None and prev in ('LONG','SHORT'):
            direction=prev
            if cfg['kind']=='options' and direction=='SHORT':continue
            if direction=='SHORT' and not risk['allow_short']:continue
            entry=op*(1+slip if direction=='LONG' else 1-slip)
            available=max(0,min(risk['risk_usd'],risk['daily_loss_usd']+daily_losses.get(today,0)))
            # Synthetic equal bid/ask at historical open only; no historical L2 data.
            fake_quote={'mark_price':op,'quotes':{'best_bid':op,'best_ask':op}}
            historical_cfg=dict(cfg,risk=dict(risk,ai_enabled=False,spread_enabled=False,volatility_enabled=False))
            gate=proposed_entry(historical_cfg,product,fake_quote,initial_usd,cash,
                                daily_losses.get(today,0),requested_lots,direction)
            qty=gate['approved_lots']
            if qty:
                position={'entry_price':gate['entry_price'],'qty':qty,'contract_value':contract,
                          'stop':gate['stop_price'],'target':gate['target_price'],'direction':direction}
        unreal=pnl_usd(position,float(b['close'])) if position else 0
        curve.append({'time':b['time'],'equity':round(cash+unreal,4)})
    equity=curve[-1]['equity'] if curve else cash
    peak=initial_usd;maxdd=0
    for item in curve:
        peak=max(peak,item['equity']);maxdd=max(maxdd,100*(peak-item['equity'])/peak)
    return {'starting_capital_usd':round(initial_usd,4),'ending_equity_usd':round(equity,4),
            'return_pct':round((equity/initial_usd-1)*100,3),'trade_count':len(trades),
            'win_rate_pct':round(wins*100/len(trades),2) if trades else 0,
            'max_drawdown_pct':round(maxdd,3),'trades':trades[-75:],
            'equity_curve':curve[::max(1,len(curve)//250)],
            'notes':['Signals evaluated on completed candles; next bar open is the entry.',
                     'Backtest assumes historical spread is unavailable; AI/spread/volatility gates are NOT included.',
                     'Fee rate is from Delta product when provided, else illustrative 0.05% taker/side ('+fee_src+').',
                     'Chosen slippage percentage is applied on both entry and exit if enabled.',
                     'When both stop and target occur inside a bar, stop takes priority.',
                     'Stops can be exceeded in real trading; historical performance is not predictive.',
                     'No real or Delta demo orders were placed.']}
