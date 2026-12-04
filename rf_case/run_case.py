"""Standalone synthetic benchmark; no ResearchFlow backend, no model calls.
Python 3, numpy, scipy, matplotlib. Run from any directory.
"""
from pathlib import Path
import csv,json,hashlib,time
import numpy as np
from scipy.optimize import least_squares
from scipy.special import ndtr,log_ndtr
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
P=Path(__file__).resolve().parent
L=10.; truth=np.array([0.5,0.35]); rng=np.random.default_rng(42)
def btc(t,v,D):
    z=np.sqrt(2*D*t)
    return ndtr((v*t-L)/z)+np.exp(v*L/D+log_ndtr(-(v*t+L)/z))
def validate(t,c):
    if not (np.isfinite(t).all() and np.isfinite(c).all()): raise ValueError('non-finite observation')
    if not (np.all(t>0) and np.all(np.diff(t)>0) and np.all((c>=0)&(c<=1))): raise ValueError('invalid BTC range/time')
def fit(t,c):
    validate(t,c)
    return least_squares(lambda p:btc(t,*p)-c,[.4,.6],bounds=([.05,.01],[2,5]))
def savecsv(path,header,rows):
    with (P/path).open('w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(header);w.writerows(rows)
def sha(p): return hashlib.sha256((P/p).read_bytes()).hexdigest()
start=time.perf_counter()
t=np.linspace(1,60,81); c=np.clip(btc(t,*truth)+rng.normal(0,.01,len(t)),0,1)
savecsv('btc_input.csv',['time_d','c_over_c0'],zip(t,c))
r=fit(t,c); v,D=r.x; pred=btc(t,v,D); rmse=float(np.sqrt(np.mean((pred-c)**2))); r2=float(1-np.sum((pred-c)**2)/np.sum((c-c.mean())**2))
assert r.success
metrics={'velocity':{'value':float(v),'unit':'m/d'},'dispersion':{'value':float(D),'unit':'m2/d'},'rmse':{'value':rmse,'unit':'1'},'r2':{'value':r2,'unit':'1'}}
savecsv('fit_metrics.csv',['metric','value','unit'],[(k,a['value'],a['unit']) for k,a in metrics.items()]);savecsv('fit_curve.csv',['time_d','observed','predicted','residual'],zip(t,c,pred,c-pred))
def claim(cid,key,value,unit):
    with (P/'fit_metrics.csv').open(encoding='utf-8') as f:
        rows={r['metric']:{'value':float(r['value']),'unit':r['unit']} for r in csv.DictReader(f)}
    a=rows.get(key); status='unverified' if a is None or a['unit']!=unit else ('grounded' if abs(value-a['value'])<=.00005 else 'contradicted_in_grounding')
    return dict(claim_id=cid,metric=key,value=value,unit=unit,status=status,source_locator=f'fit_metrics.csv#{key}' if a else None,reference_value=a['value'] if a else None)
claims=[claim('C01','velocity',round(v,4),'m/d'),claim('C02','dispersion',round(D,4),'m2/d'),claim('C03','rmse',round(rmse,4),'1')]
assert all(x['status']=='grounded' for x in claims)
# Fault injection tests, not observed production incidents.
bad=c.copy();bad[10]=np.nan
try: fit(t,bad); bad1='unexpected pass'
except ValueError as e: bad1=str(e)
assert bad1=='non-finite observation'; mask=np.isfinite(bad); fix1=fit(t[mask],bad[mask]);assert fix1.success
bad2=claim('F02','velocity',round(v,4)+.1,'m/d');fix2=claim('F02-fixed','velocity',round(v,4),'m/d');missing=claim('F03','porosity',.4,'1');assert bad2['status']=='contradicted_in_grounding' and fix2['status']=='grounded' and missing['status']=='unverified'
fig,ax=plt.subplots(figsize=(7.4,3.7));ax.scatter(t,c,s=13,color='#6E8CB6',alpha=.8,label='Synthetic observations');ax.plot(t,pred,color='#2359C4',lw=2.5,label='Fitted ADE');ax.set(xlabel='Time (d)',ylabel='C/C0',ylim=(-.035,1.055));ax.spines[['top','right']].set_visible(False);ax.grid(alpha=.18);ax.legend(loc='lower right',frameon=False);fig.tight_layout();fig.savefig(P/'btc_fit.png',dpi=200);plt.close(fig)
result={'data_type':'synthetic','seed':42,'n':len(t),'L_m':L,'truth':{'v_m_per_d':truth[0],'D_m2_per_d':truth[1]},'metrics':metrics,'relative_error_pct':{'v':float(abs(v-truth[0])/truth[0]*100),'D':float(abs(D-truth[1])/truth[1]*100)},'claims':claims,'fault_tests':[{'test':'nonfinite input','before':bad1,'after':'fit succeeds after explicit omission','n_after':int(mask.sum()),'v_after':float(fix1.x[0])},{'test':'wrong reported value','before':bad2,'after':fix2},{'test':'missing metric','before':missing}], 'files':{x:sha(x) for x in ['btc_input.csv','fit_metrics.csv','fit_curve.csv','btc_fit.png','run_case.py']},'llm_calls':0,'elapsed_seconds':time.perf_counter()-start}
(P/'evidence.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
(P/'report.md').write_text(f'''# BTC parameter fitting — standalone synthetic benchmark\n\n81 points, 10 m travel distance; seed 42, Gaussian noise SD 0.01 clipped to [0,1]. Step inlet semi-infinite ADE analytical solution; constrained nonlinear least squares.\n\n| Metric | Estimated | Unit |\n|---|---:|---|\n| Velocity | {v:.4f} | m/d |\n| Dispersion | {D:.4f} | m²/d |\n| RMSE | {rmse:.4f} | dimensionless |\n| R² | {r2:.4f} | dimensionless |\n\nEvidence is keyed to fit_metrics.csv by metric and unit; absolute tolerance 0.00005 for four-decimal claims. Evidence matching checks consistency, not scientific validity.\n\nFault injection: nonfinite observation rejected, then explicitly omitted and refit (80 points); wrong velocity claim blocked and corrected; absent porosity claim remains unverified.\n\nThis is a standalone Python benchmark, not a live ResearchFlow run. No private data, LLM calls, or actual Agent comparison.\n''',encoding='utf-8')
print(json.dumps(result,indent=2))
