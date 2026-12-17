"""Fetch real Delta India completed OHLCV candles in bounded pages. Public GET only."""
import argparse,csv,time
from pathlib import Path
import httpx
from ml_model import TIMEFRAMES,normalize
def download(symbol,timeframe,days,output):
    if not (1<=days<=365):raise ValueError("days must be between 1 and 365")
    if not symbol or not all(c.isalnum() or c in "-_" for c in symbol):raise ValueError("Invalid symbol")
    step=TIMEFRAMES[timeframe];end=int(time.time())//step*step-step;start=end-days*86400+step
    start=start//step*step
    rows=[]
    with httpx.Client(timeout=30,trust_env=False) as client:
        for a in range(start,end+1,1900*step):
            b=min(a+1899*step,end)
            for attempt in range(3):
                try:
                    r=client.get("https://api.india.delta.exchange/v2/history/candles",params={"symbol":symbol,"resolution":timeframe,"start":a,"end":b})
                    r.raise_for_status();d=r.json()
                    if d.get("success") is not True or not isinstance(d.get("result"),list):raise ValueError("Unexpected Delta response")
                    batch=[x for x in d["result"] if a<=int(x["time"])<=b];rows.extend(batch)
                    print(f"Page {a}: {len(batch)} candles",flush=True);break
                except (httpx.HTTPError,ValueError,KeyError):
                    if attempt==2:raise
                    time.sleep(2**attempt)
            time.sleep(.25)
    if not rows:raise RuntimeError("No candles downloaded")
    path=Path(output);path.parent.mkdir(parents=True,exist_ok=True)
    normalize(rows).to_csv(path,index=False)
    print(f"Saved real candle data to {path}")
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--symbol",required=True);p.add_argument("--timeframe",choices=TIMEFRAMES,required=True);p.add_argument("--days",type=int,default=60);p.add_argument("--output",required=True)
    a=p.parse_args();download(a.symbol.upper(),a.timeframe,a.days,a.output)
