"""Deterministic indicator rule evaluation. No free-text/NLP execution.

Rules are user-defined structured operands and comparisons on completed candles.
Groups (LONG, SHORT, EXIT_LONG, EXIT_SHORT) use AND within a group.
"""
from __future__ import annotations
from math import isfinite

GROUPS = ('LONG', 'SHORT', 'EXIT_LONG', 'EXIT_SHORT')
OPERATORS = ('gt', 'lt', 'gte', 'lte', 'cross_above', 'cross_below')
INDICATORS = {
    'macd_rsi': ('macd', 'macd_signal', 'rsi', 'close'),
    'ema_cross': ('fast_ema', 'slow_ema', 'close'),
    'rsi_reversal': ('rsi', 'close'),
    'bb_breakout': ('bb_upper', 'bb_lower', 'bb_mid', 'close'),
}
LABELS = {'macd':'MACD line','macd_signal':'MACD signal','rsi':'RSI','close':'Close price',
          'fast_ema':'Fast EMA','slow_ema':'Slow EMA','bb_upper':'Upper Bollinger Band',
          'bb_lower':'Lower Bollinger Band','bb_mid':'Middle Bollinger Band'}
VERBS = {'gt':'is above','lt':'is below','gte':'is at least','lte':'is at most',
         'cross_above':'crosses above','cross_below':'crosses below'}

def validate_rules(raw, code, kind):
    if not isinstance(raw, dict):
        raise ValueError('Configure the entry and exit rules for this strategy.')
    if set(raw) - set(GROUPS):
        raise ValueError('Unknown strategy rule group.')
    valid = INDICATORS[code]
    out = {}
    for group in GROUPS:
        rows = raw.get(group, [])
        if not isinstance(rows,list) or len(rows)>8:
            raise ValueError(f'{group} requires a list with at most 8 conditions.')
        if group=='LONG' and not rows:
            raise ValueError('Add at least one LONG entry condition.')
        if kind=='options' and group in ('SHORT','EXIT_SHORT') and rows:
            raise ValueError('Options are long-premium only; remove short entry/exit conditions.')
        cleaned = []
        for row in rows:
            if not isinstance(row,dict):raise ValueError(f'Invalid condition in {group}.')
            left=row.get('left');op=row.get('op');right=row.get('right')
            if left not in valid or op not in OPERATORS:
                raise ValueError(f'Choose a valid indicator and comparator in {group}.')
            if right=='number':
                try:
                    n=float(row.get('value'))
                    if not isfinite(n) or abs(n)>1e12:raise ValueError()
                except (TypeError, ValueError):
                    raise ValueError(f'Enter a numeric threshold for {group}.') from None
                cleaned.append({'left':left,'op':op,'right':'number','value':n})
            elif right in valid:
                cleaned.append({'left':left,'op':op,'right':right})
            else:raise ValueError(f'Choose a valid comparison target in {group}.')
        out[group] = cleaned
    return out

def describe(group, rows):
    if not rows:return f'{group}: disabled (no conditions)'
    def one(row):
        rhs=str(row['value']) if row['right']=='number' else LABELS[row['right']]
        return f"{LABELS[row['left']]} {VERBS[row['op']]} {rhs}"
    return f"{group.replace('_',' ')} when " + ' AND '.join(one(r) for r in rows)

def evaluate_rules(indicators, bars, rules, i, position=None):
    """Return (action|None, explanation); only previous/current completed bars used."""
    if i<1:return None,'Waiting for at least 2 completed candles.'
    def operand(row, key, index):
        name=row[key]
        if name=='number':return row['value']
        if name=='close':return float(bars[index]['close'])
        arr=indicators.get(name,[])
        return arr[index] if index < len(arr) else None
    details=[]
    results={}
    for group in GROUPS:
        rows=rules.get(group,[])
        if not rows:continue
        checks=[]
        for row in rows:
            a=operand(row,'left',i);b=operand(row,'right',i)
            if a is None or b is None:
                checks.append((False,'indicator warming up'));continue
            op=row['op']
            if op in ('cross_above','cross_below'):
                pa=operand(row,'left',i-1);pb=operand(row,'right',i-1)
                if pa is None or pb is None:checks.append((False,'previous candle unavailable'));continue
                ok=(pa<=pb and a>b) if op=='cross_above' else (pa>=pb and a<b)
            else:ok={'gt':lambda:a>b,'lt':lambda:a<b,'gte':lambda:a>=b,'lte':lambda:a<=b}[op]()
            rhs=str(row['value']) if row['right']=='number' else LABELS[row['right']]
            checks.append((ok,f"{LABELS[row['left']]} {VERBS[op]} {rhs}: {'YES' if ok else 'NO'}"))
        results[group]=all(ok for ok,_ in checks)
        details.append(group+': '+'; '.join(t for _,t in checks))
    # Evaluate entries when flat and exits when holding a position.
    # This avoids an always-true exit condition swallowing valid entry signals.
    order = ('EXIT_LONG','SHORT') if position=='LONG' else (('EXIT_SHORT','LONG') if position=='SHORT' else ('LONG','SHORT'))
    for group in order:
        if results.get(group):return group,' | '.join(details)
    return None,' | '.join(details) or 'No rules configured.'
