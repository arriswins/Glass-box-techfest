"""Train diverse regressors on chronological, purged splits; keep the final test untouched during selection."""
from __future__ import annotations
import argparse,csv,hashlib,json,os,time
from datetime import datetime,timezone
from pathlib import Path
# Limit native thread pools before loading numerical libraries.
for key in ("OMP_NUM_THREADS","OPENBLAS_NUM_THREADS","MKL_NUM_THREADS"):
    os.environ[key]="2"
import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.dummy import DummyRegressor
from sklearn.ensemble import RandomForestRegressor,ExtraTreesRegressor,HistGradientBoostingRegressor,GradientBoostingRegressor
from sklearn.linear_model import Ridge,ElasticNet,HuberRegressor
from sklearn.metrics import r2_score,mean_absolute_error,mean_squared_error
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from ml_model import FEATURES,TARGET,HORIZON,TIMEFRAMES,artifact_dir,normalize,make_features,PersistenceRegressor

def utc(x):return datetime.fromtimestamp(int(x),timezone.utc).isoformat()
def score(y,p):
    p=np.clip(p,0,None)
    return {"r2":float(r2_score(y,p)),"mae":float(mean_absolute_error(y,p)),
            "rmse":float(mean_squared_error(y,p)**.5)}
def candidates():
    return {
      "Mean baseline":DummyRegressor(),
      "Persistence baseline":PersistenceRegressor(),
      "Ridge":make_pipeline(StandardScaler(),Ridge(alpha=10)),
      "Elastic Net":make_pipeline(StandardScaler(),ElasticNet(alpha=.002,l1_ratio=.3,max_iter=3000,random_state=42)),
      "Huber":make_pipeline(StandardScaler(),HuberRegressor(max_iter=300)),
      "Random Forest":RandomForestRegressor(n_estimators=100,max_depth=9,min_samples_leaf=10,max_features=.8,n_jobs=2,random_state=42),
      "Extra Trees":ExtraTreesRegressor(n_estimators=120,max_depth=12,min_samples_leaf=8,max_features=.9,n_jobs=2,random_state=42),
      "Gradient Boosting":GradientBoostingRegressor(n_estimators=100,max_depth=3,min_samples_leaf=15,learning_rate=.06,loss="huber",random_state=42),
      "Histogram Gradient Boosting":HistGradientBoostingRegressor(max_iter=130,max_leaf_nodes=15,min_samples_leaf=30,l2_regularization=1,early_stopping=False,random_state=42),
    }

def train(path,symbol,timeframe,source):
    d=normalize(pd.read_csv(path))
    step=TIMEFRAMES[timeframe]
    # Last candle must be complete by runtime, even if the CSV included a forming candle.
    d=d[d.time+step<=int(time.time())].reset_index(drop=True)
    f=make_features(d,step,labeled=True)
    if len(f)<1000:raise ValueError(f"Need >=1000 usable contiguous feature rows; got {len(f)}.")
    n=len(f);a=int(n*.6);b=int(n*.8)
    # Purge labels that cross the next split boundary (including timestamps with gaps).
    train=f.iloc[:a].loc[lambda x:x.target_end_time<f.iloc[a].time].copy()
    val=f.iloc[a:b].loc[lambda x:x.target_end_time<f.iloc[b].time].copy()
    test=f.iloc[b:].copy()
    def xy(z): return z[FEATURES].to_numpy(),z[TARGET].to_numpy()
    x,y=xy(train);vx,vy=xy(val);tx,ty=xy(test)
    models=candidates(); results=[]
    print(f"Rows: train={len(train)} validation={len(val)} test={len(test)}",flush=True)
    # All candidate selection happens without looking at test outcomes.
    for name,model in models.items():
        start=time.monotonic();model.fit(x,y)
        v=score(vy,model.predict(vx))
        results.append({"model":name,"validation_r2":v["r2"],"validation_mae":v["mae"],"validation_rmse":v["rmse"],"fit_seconds":round(time.monotonic()-start,3)})
        print(f"{name}: validation R²={v['r2']:.5f}",flush=True)
    results.sort(key=lambda r:r["validation_r2"],reverse=True)
    winner=results[0]["model"]
    print("Winner selected BEFORE evaluating test:",winner,flush=True)
    # All candidates are reported on test for transparency; none is re-selected on it.
    # Refit using train+validation labels only, still purged at test boundary.
    fit=pd.concat([train,val],ignore_index=True)
    fx,fy=xy(fit)
    predictions=pd.DataFrame({"time":test.time,"actual_future_excursion_pct":ty})
    for r in results:
        model=models[r["model"]];model.fit(fx,fy)
        p=np.clip(model.predict(tx),0,None);sc=score(ty,p)
        r.update({"test_"+k:v for k,v in sc.items()})
        predictions[r["model"]]=p
        print(f"{r['model']}: test R²={sc['r2']:.5f} MAE={sc['mae']:.5f} percentage points",flush=True)
    folder=artifact_dir(symbol,timeframe);folder.mkdir(parents=True,exist_ok=True)
    for name,df in (("train",train),("validation",val),("test",test),("test_predictions",predictions)):
        df.to_csv(folder/(name+".csv"),index=False,float_format="%.9g")
    pd.DataFrame(results).to_csv(folder/"benchmark.csv",index=False)
    r=results[0]
    meta={"symbol":symbol,"timeframe":timeframe,"horizon_bars":HORIZON,"features":FEATURES,
          "target":TARGET,"target_description":"Largest absolute high/low excursion from close over next 3 completed candles, percent.",
          "source":source,"source_file":Path(path).name,"source_sha256":hashlib.sha256(Path(path).read_bytes()).hexdigest(),
          "raw_candles":len(d),"usable_rows":len(f),"purged_rows":len(f)-len(train)-len(val)-len(test),
          "splits":{name:{"rows":len(z),"start_utc":utc(z.time.iloc[0]),"end_utc":utc(z.time.iloc[-1]),"label_end_utc":utc(z.target_end_time.iloc[-1])} for name,z in (("train",train),("validation",val),("test",test))},
          "fit_label_end_time":int(fit.target_end_time.max()),"fit_label_end_utc":utc(fit.target_end_time.max()),
          "selected_model":winner,"selection":"Highest validation R²; refit on train+validation; test evaluated after selection.",
          "selected_test":{k:r["test_"+k] for k in ("r2","mae","rmse")},
          "benchmarks":results,"sklearn_version":sklearn.__version__,"trained_at_utc":datetime.now(timezone.utc).isoformat(),
          "warning":"Advisory only. Historical metrics do not imply trading profits or future performance."}
    joblib.dump(models[winner],folder/"model.joblib",compress=3)
    (folder/"metadata.json").write_text(json.dumps(meta,indent=2,allow_nan=False),encoding="utf-8")
    print(f"Saved {folder} | Selected {winner}: held-out R²={r['test_r2']:.5f}",flush=True)
    return meta

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--csv",required=True)
    p.add_argument("--symbol",required=True)
    p.add_argument("--timeframe",choices=TIMEFRAMES,required=True)
    p.add_argument("--source",choices=["delta_india_api","user_provided_csv"],default="user_provided_csv")
    a=p.parse_args()
    train(a.csv,a.symbol.upper(),a.timeframe,a.source)
