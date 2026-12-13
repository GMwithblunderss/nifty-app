"""Independent, opt-in shadow accounts. Only Upstox market-data GETs."""
import os,json,time,threading,math,statistics,gzip
from datetime import date,datetime,timedelta
from pathlib import Path
from urllib.parse import quote
from html import escape
NAMES={'1':'Volume short','2':'Opening gaps','3':'Momentum','4':'Pullback','5':'Nifty 100 ITM','5B':'Nifty 200 ITM'}
def initial():
    return dict(cash=dict.fromkeys(NAMES,100000.),positions={},events=[],done={},sleeves=[[] for _ in range(4)],sessions=0)
def log(s,d,k,event,**fields):
    s['events'].append(dict(day=d,book=k,event=event,**fields))
def signal(k,night,bars,previous,daily):
    spot=bars[-1][4];op=bars[0][1]
    change=spot-op if night else previous[-1]-previous[-2]
    if not math.isfinite(change+op+spot):return 'invalid candle'
    if not change:return 'unchanged'
    if not night and abs(spot-op)>.55*(max(r[2] for r in bars)-min(r[3] for r in bars)):return 'range filter'
    if night and k=='5B':
        if len(daily)<200:return 'missing SMA history'
        if (spot-statistics.mean(daily[-200:]))*change<=0:return 'trend filter'
    return ('CE' if change>0 else 'PE',round(spot/50)*50-(100 if k=='5' else 200)*(1 if change>0 else -1))
def check_quote(q,buy,qty,now):
    ts=q['timestamp']
    stamp=float(ts)/1000 if str(ts).isdigit() else datetime.fromisoformat(ts).timestamp()
    if not 0<=now-stamp<=5:raise ValueError('stale or future quote')
    b,a=[q['depth'][x][0] for x in ('buy','sell')]
    if not 0<b['price']<=a['price']<math.inf:raise ValueError('bad market')
    side=a if buy else b
    if not side['quantity']>=qty:raise ValueError('insufficient size')
    return side['price'],dict(bid=b['price'],ask=a['price'],size=side['quantity'],feed=stamp,receipt=now)
def cost(px,n):return 25+.0015*px*n+.35*n
def minute(rows,d,start,count):
    m={r[0][11:16]:r for r in rows if r[0][:10]==d}
    return [m[f'{i//60:02}:{i%60:02}'] for i in range(start,start+count)]
def trade_id(k,p):
    return 'N'+k+'-'+p['day']+('-PM' if p['night'] else '-AM')

def account(s,k,d,mark):
    events=[e for e in s['events'] if e['book']==k]
    trades=[];opened=[];history={};total=100000.;fees=0.;entry=None
    for e in events:
        day=e['day'];fees+=e.get('cost',0)
        if e['event']=='buy':entry=e
        if e['event']=='sell' and entry:
            p=entry['contract'];total+=e['pnl']
            trades.append(dict(acct='pdf'+k,intent=trade_id(k,p),rule='Overnight' if p['night'] else 'Morning',
                label=f"{p['expiry']} · {p['strike']} {p['side']}",lots=1,entry_time=entry['at'],exit_time=e['at'],
                entry_pts=entry['price'],exit_pts=e['price'],entry_spot=entry.get('spot'),exit_spot=e.get('spot'),
                fees=round(entry['cost']+e['cost'],2),net=round(e['pnl'],2),reason=e.get('reason','Scheduled exit')))
            entry=None
        history[day]=[day,round(total),round(total)]
    for day,val in s.get('closing',{}).get(k,{}).items():
        if day in history:history[day][2]=round(val)
    p=s['positions'].get(k);cash=s['cash'][k];mtm=total
    if p and entry:
        px=mark.get('bid')
        mtm=cash+px*p['n'] if px is not None else cash+p['debit']
        opened.append(dict(id=trade_id(k,p),kind='pdf',rule='Overnight' if p['night'] else 'Morning',
            rule_name='Next session 09:22' if p['night'] else 'Exit 12:15',
            label=f"{p['expiry']} · {p['strike']} {p['side']}",lots=1,qty=p['n'],blocked=round(p['debit']),
            entry=entry['price'],now=px,t_in=entry['at'],unreal=round(mtm-total) if px is not None else None,
            status='CLOSING' if p.get('close') or events[-1]['event']=='exit pending' else 'OPEN',
            asof=mark.get('at','No bid yet. Equity shown at cost.')))
    history[d]=[d,round(total),round(mtm)]
    hist=sorted(history.values());peak=100000.;dd=0.;months={};prev=100000.
    for day,book,value in hist:
        peak=max(peak,value);dd=min(dd,100*(value/peak-1))
        m=months.setdefault(day[:7],dict(month=day[:7],start=prev,trades=0,wins=0,pnl=0))
        m.update(end=value,ret=round(100*(value/m['start']-1),2) if m['start'] else None)
        prev=value
    for t in trades:
        m=months[t['exit_time'][:7]];m['trades']+=1;m['wins']+=int(t['net']>0);m['pnl']+=t['net']
    td=[t for t in trades if t['exit_time'][:10]==d]
    wins=[t['net'] for t in trades if t['net']>0];loss=-sum(t['net'] for t in trades if t['net']<0)
    revised=k=='5B'
    note=('200 points ITM. Overnight direction must agree with the 200-session average.' if revised else '100 points ITM. No overnight trend filter.')
    note+=' One lot. Morning 10:17–12:15. Overnight 15:02–09:22 next session. Both require ten lots of prior-minute volume. No overlap.'
    last=events[-1] if events else {}
    return dict(id='pdf'+k,name='NIFTY '+k,pdf=True,start=100000,book=round(total),mtm=round(mtm),
        unreal=round(mtm-total),cash=round(cash),interest=0,realized=round(total-100000),fees=round(fees),
        n=len(trades),wins=len(wins),win_rate=round(100*len(wins)/len(trades)) if trades else None,
        pf=round(sum(wins)/loss,2) if loss else None,ret=round(mtm/1000-100,2),maxdd=round(dd,1),
        month_ret=months[d[:7]]['ret'],today=round(sum(t['net'] for t in td)),today_n=len(td),
        hist=hist[-800:],months=list(months.values())[-36:],open=opened,trades=trades[-150:][::-1],
        latest=' '.join([last.get('at','')[:19],last.get('event','Waiting for first signal'),last.get('error','')]),
        backtest=dict(month=None,cagr=106.87 if revised else 102.77,dd=15.8 if revised else 15.95,period='Sep 2024 – Oct 2026',note=note))



class Lab:
    def __init__(self,sw,mode):
        self.w=sw;self.mode=mode
        self.path=Path(sw.DIR)/'pdf_books.json'
        self.s=json.loads(self.path.read_text()) if self.path.exists() else initial()
        self.view=json.dumps(self.s);self.status='Starting';self.retry={}
        import queue
        self.requests=queue.SimpleQueue();self.marks={};self.next_mark={};self.last_view=None;self.accounts=[]
        self.refresh(sw._now(),False)
    def refresh(self,nw,market):
        d=str(nw.date());now=time.time()
        for k,p in self.s['positions'].items():
            tid=trade_id(k,p)
            if market and d<=p['expiry']:
                q=self.w._quote(p['key'])
                if not self.w._live_book_failure(q,False) and q.get('bidq',0) and q['bidq']>=p['n']:
                    self.marks[tid]=dict(stamp=q['book_t'],at='Stream bid '+datetime.fromtimestamp(q['book_t'],nw.tzinfo).strftime('%d %b %H:%M:%S'),bid=q['bid'])
                elif now>=self.next_mark.get(tid,0):
                    self.next_mark[tid]=now+60
                    try:
                        px,_=self.price(p['key'],False,p['n'])
                        self.marks[tid]=dict(stamp=now,at='REST bid '+nw.strftime('%d %b %H:%M:%S'),bid=px)
                    except Exception:pass
                if nw.hour==15 and nw.minute==29 and now-self.marks.get(tid,{}).get('stamp',0)<65 and d not in self.s.get('closing',{}).get(k,{}):
                    self.s.setdefault('closing',{}).setdefault(k,{})[d]=self.s['cash'][k]+self.marks[tid]['bid']*p['n']
                    self.save()
        active={}
        for k,p in self.s['positions'].items():
            tid=trade_id(k,p)
            mark=self.marks.get(tid,{})
            if not mark and p['day'] in self.s.get('closing',{}).get(k,{}):
                mark=dict(at='Closing mark '+p['day'],bid=round((self.s['closing'][k][p['day']]-self.s['cash'][k])/p['n'],2))
            if mark and 'stamp' in mark and now-mark['stamp']>65:mark=dict(mark,at='Last known '+mark['at'])
            active[k]=mark
        sig=(d,self.view,active)
        if sig!=self.last_view:
            self.accounts=[account(self.s,k,d,active.get(k,{})) for k in ('5','5B')]
            self.last_view=sig
    def request_close(self,tid):
        nw=self.w._now()
        if nw.weekday()>4 or not 555<=nw.hour*60+nw.minute<930:return False,'Market closed'
        for k,p in json.loads(self.view)['positions'].items():
            if trade_id(k,p)==tid:
                self.requests.put(tid)
                return True,''
        return False,'No matching open position'
    def save(self):
        body=json.dumps(self.s,allow_nan=False)
        tmp=self.path.with_suffix('.tmp')
        tmp.write_text(body);os.replace(tmp,self.path);self.view=body
    def bars(self,key,interval='minutes/1',to=None,days=0):
        path='intraday/' if not to else ''
        tail=f'/{to}/{to-timedelta(days=days)}' if to else ''
        return self.w._get(f'/v3/historical-candle/{path}{quote(key,safe="")}/{interval}{tail}',timeout=8)['data']['candles']
    def price(self,key,buy,n):
        data=self.w._get('/v2/market-quote/quotes?instrument_key='+quote(key,safe=''),timeout=3)['data']
        return check_quote(next(x for x in data.values() if x['instrument_token']==key),buy,n,time.time())
    def enter(self,k,nw,night):
        d=str(nw.date());u=self.w.g('UNDERLYING_KEY')
        bars=minute(self.bars(u),d,555,345 if night else 60)
        prev=[];daily=[]
        if not night:
            rows=self.bars(u,to=nw.date()-timedelta(days=1),days=14)
            dates=sorted({r[0][:10] for r in rows if r[0][:10]<d})[-2:]
            prev=[minute(rows,x,929,1)[0][4] for x in dates]
        elif k=='5B':
            if self.w.DATA['daily_day']!=d:return 'daily data unavailable'
            daily=[x[4] for x in self.w.DATA['daily'] if x[0]<d]
        sig=signal(k,night,bars,prev,daily)
        if isinstance(sig,str):return sig
        typ,strike=sig
        opts=self.w.g('opts');exp=min(x for x in opts.exp.unique() if x>=nw.date())
        if night and exp==nw.date():return 'expiry day'
        matches=opts[(opts.exp==exp)&(opts.strike==strike)&(opts.option_type==typ)]
        if len(matches)!=1:return 'contract unavailable'
        r=matches.iloc[0];key=str(r.instrument_key);n=int(r.lot_size)
        vol=minute(self.bars(key),d,901 if night else 616,1)[0][5]
        if n<=0 or not math.isfinite(vol) or not vol>=10*n:return 'volume filter'
        px,audit=self.price(key,True,n)
        actual=self.w._now()
        if actual.replace(second=0,microsecond=0)!=nw.replace(second=0,microsecond=0):return 'late entry'
        fee=cost(px,n);debit=px*n+fee
        if debit>self.s['cash'][k]:return 'cash limit'
        p=dict(day=d,night=night,key=key,n=n,expiry=str(exp),strike=strike,side=typ,debit=debit)
        spot=self.w._spot()
        self.s['cash'][k]-=debit;self.s['positions'][k]=p
        log(self.s,d,k,'buy',contract=dict(p),spot=spot,at=str(actual),volume=vol,price=px,cost=fee,**audit)
    def cycle(self,nw):
        d=str(nw.date());m=nw.hour*60+nw.minute;s=self.s
        while not self.requests.empty():
            tid=self.requests.get()
            for k,p in s['positions'].items():
                if trade_id(k,p)==tid:
                    p['close']=True
                    self.save()
        for k in ['5','5B']:
            p=s['positions'].get(k)
            if p and (p.get('close') or (d>p['day'] and m>=562) or (not p['night'] and m>=735)):
                if d>p['expiry']:
                    if self.status!='Expired position requires review':self.status='Expired position requires review'
                    continue
                if time.time()<self.retry.get(k,0):continue
                try:
                    px,audit=self.price(p['key'],False,p['n'])
                    fee=cost(px,p['n']);credit=px*p['n']-fee
                    spot=self.w._spot()
                    s['cash'][k]+=credit;del s['positions'][k]
                    log(s,d,k,'sell',reason='Manual close' if p.get('close') else 'Scheduled exit',spot=spot,price=px,cost=fee,pnl=credit-p['debit'],at=str(self.w._now()),**audit)
                except Exception as e:
                    self.retry[k]=time.time()+15
                    log(s,d,k,'exit pending',error=error(e),at=str(nw))
                self.save()
            if m not in (617,902) or s['done'].get(k)==[d,m]:continue
            if k in s['positions']:reason='already open'
            elif not self.w.S.get('enabled'):reason='swing paused'
            else:
                try:reason=self.enter(k,nw,m==902)
                except Exception as e:reason=error(e)
            if reason:log(s,d,k,reason,at=str(nw))
            s['done'][k]=[d,m];self.save()
    def run(self):
        m=0
        while True:
            try:
                nw=self.w._now();m=nw.hour*60+nw.minute
                if nw.weekday()<5 and 555<=m<930 and str(nw.date()) not in {str(x) for x in self.w.DATA.get('hol',())}:
                    self.cycle(nw)
                    self.refresh(nw,True)
                elif self.mode=='all' and nw.weekday()<5 and 1080<=m<1320 and self.s.get('stock_day')!=str(nw.date()) and time.time()>self.retry.get('stocks',0):
                    self.retry['stocks']=time.time()+1800
                    stocks(self,nw.date())
                if not 555<=m<930:self.refresh(nw,False)
                if self.status=='Starting':self.status='Running'
            except Exception as e:self.status=error(e)
            time.sleep(2 if 555<=m<930 else 15)
def error(e):
    return str(e) if type(e)==ValueError and str(e) in ('stale or future quote','bad market','insufficient size') else type(e).__name__+' (check market data)'
def stock_rules(s,d,frames,first,read):
    import pandas as pd
    o,h,l,c,v=frames
    r=c/c.shift()-1;turn=(c*v).rolling(20).median()
    def pick(x,threshold,count):
        good=(turn>threshold)&(c>20)&(r.abs().rolling(126).max()<.24)
        return x.where(good).iloc[-2].dropna().nlargest(count)
    def trade(k,name,x,y,qty,direction,rate):
        if qty<=0:return
        fee=qty*x*rate
        pnl=float(qty*direction*(y-x)-fee)
        s['cash'][k]+=pnl
        log(s,d,k,'simulated',symbol=name,entry=float(x),exit=float(y),units=qty,fee=float(fee),pnl=pnl)
    if first:
        median=statistics.median(z[0] for z in first.values())
        valid=[name for name,z in first.items() if abs(z[1])<.09]
        if valid:
            name=max(valid,key=lambda n:abs(first[n][0]-median))
            move,gap,ratio=first[name]
            if move<median and ratio>6:
                bars=minute(read(name),d,561,345)
                x=bars[0][1];stop=x*1.012
                y=next((max(z[1],stop) for z in bars[:-1] if z[2]>=stop),bars[-1][1])
                trade('1',name,x,y,int(3*s['cash']['1']/x),-1,.0012)
    else:log(s,d,'1','incomplete opening volume panel')
    budget=s['cash']['2']/2
    for name,gap in pick((o/c.shift()-1).clip(-.025,.025).rolling(10).mean(),1e7,2).items():
        if gap>=.006:
            x=o[name].iloc[-1];stop=x*1.05
            trade('2',name,x,stop if h[name].iloc[-1]>=stop else c[name].iloc[-1],int(budget/x),-1,.0015)
    if s['sessions']%5==0:
        good=(turn>5e7)&(c>20)&(r.abs().rolling(126).max()<.24)
        def rank(z):return z.where(good).iloc[-2].rank(pct=True)
        score=4*sum(rank(c.shift(5)/c.shift(n)) for n in [90,150,240])/3
        score+=sum(rank(r.rolling(n).mean()/r.rolling(n).std()) for n in [90,180])
        score+=sum(rank(c/c.rolling(n).max()) for n in [60,180])/2
        top=score.dropna().nlargest(12).index.tolist()
        if len(top)!=12:raise ValueError('incomplete ranks')
        s['sleeves'][s['sessions']//5%4]=top
        basket=sum(s['sleeves'],[]);held=s.setdefault('holdings',{})
        nav=s['cash']['3']+sum(q*o[a].iloc[-1] for a,q in held.items())
        target={a:int(.996*nav*basket.count(a)/48/o[a].iloc[-1]) for a in sorted(set(basket))}
        for a in sorted(set(target)|set(held)):
            n=target.get(a,0)-held.get(a,0);x=float(o[a].iloc[-1])
            if n:
                s['cash']['3']-=n*x+abs(n)*x*.002
                log(s,d,'3','rebalance',symbol=a,units=n,price=x,fee=abs(n)*x*.002)
        s['holdings']=target
    s['stock_nav']=float(s['cash']['3']+sum(q*c[a].iloc[-1] for a,q in s['holdings'].items()))
    score=(o.where(o<c,c)/l-1).clip(0,.12).rolling(20).mean()*(c/c.shift(60))
    budget=s['cash']['4']*2/3
    for a in pick(score,2e7,3).index:
        limit=.955*c[a].iloc[-2]
        if l[a].iloc[-1]<.999*limit:
            trade('4',a,min(o[a].iloc[-1],limit),c[a].iloc[-1],int(budget/limit/1.0015),1,.0015)
    s['sessions']+=1;s['stock_day']=d
    for k in '1234':
        log(s,d,k,'daily NAV',equity=s['stock_nav'] if k=='3' else s['cash'][k])
def stocks(lab,today):
    import pandas as pd
    d=str(today);u=lab.w.g('UNDERLYING_KEY')
    if not any(x[0][:10]==d for x in lab.bars(u,to=today,days=2)):
        lab.status='No completed index session';return
    cache=lab.path.with_name('pdf_daily.tmp.gz')
    data=json.loads(gzip.decompress(cache.read_bytes())) if cache.exists() else {}
    for i,(a,key) in enumerate(KEYS.items()):
        lab.status=f'Stock history {i+1}/{len(KEYS)}'
        old=data.get(a,{})
        if d not in old:
            span=(today-date.fromisoformat(max(old))).days+3 if old else 490
            time.sleep(.55)
            rows=lab.bars(key,'days/1',today,min(490,span))
            old.update({x[0][:10]:x[1:6] for x in rows})
            data[a]={day:old[day] for day in sorted(old)[-270:]}
    tmp=cache.with_suffix('.tmp');tmp.write_bytes(gzip.compress(json.dumps(data).encode()));os.replace(tmp,cache)
    common=sorted(day for day in set().union(*(z.keys() for z in data.values())) if sum(day in z for z in data.values())>42)
    if not common or common[-1]!=d or len(common)<242:raise ValueError('incomplete history')
    if lab.s.get('stock_day') and lab.s['stock_day']!=common[-2]:
        lab.status='Missed stock session. Review before resuming';return
    missing=[a for a,z in data.items() if d not in z]
    if missing:
        lab.status='Missing stock bars: '+', '.join(missing[:6]);return
    frames=[pd.DataFrame({a:{day:z[j] for day,z in hist.items()} for a,hist in data.items()}).reindex(common) for j in range(5)]
    first={}
    for a in FIRST:
        time.sleep(.55)
        rows=lab.bars(KEYS[a],'minutes/5',today,27)
        opening={x[0][:10]:x for x in rows if x[0][11:16]=='09:15'}
        history=[opening[day][5] for day in common[-21:-1] if day in opening]
        if len(history)<20:
            time.sleep(.55)
            rows=lab.bars(KEYS[a],'minutes/5',today-timedelta(days=28),20)
            opening.update({x[0][:10]:x for x in rows if x[0][11:16]=='09:15'})
            history=[opening[day][5] for day in common[-21:-1] if day in opening]
        if d not in opening or len(history)<10 or not statistics.median(history):first={};break
        x=opening[d];prev=data[a][common[-2]][3]
        first[a]=(x[4]/x[1]-1,x[1]/prev-1,x[5]/statistics.median(history))
    s=json.loads(lab.view)
    stock_rules(s,d,frames,first,lambda name:lab.bars(KEYS[name],to=today,days=1))
    json.dumps(s,allow_nan=False)
    lab.s=s;lab.save();lab.status='Stocks simulated through '+d
def install(app,sw):
    mode=os.getenv('PDF_BOOKS','').lower()
    if mode not in ('nifty','all'):return
    lab=Lab(sw,mode)
    @app.route('/pdf-books')
    def pdf_page():
        from flask import request,Response
        if request.args.get('download')=='1':
            return Response(lab.view,mimetype='application/json',headers={'Content-Disposition':'attachment; filename=pdf_books.json'})
        s=json.loads(lab.view)
        html="""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
        <title>Paper research</title><style>body{background:#0c111a;color:#d0deed;max-width:960px;margin:4% auto;padding:16px;font:16px system-ui}a,b{color:#63dbc3}td,th{padding:12px;text-align:left;border-bottom:1px solid #28384c}table{width:100%}small{color:#9fb4cf}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>
        <a href="/">Dashboard</a> &nbsp; <a href="?download=1">Download ledger</a><h1>PDF paper books</h1>
        <p>Independent accounts &middot; &#8377;100,000 each &middot; refresh for latest</p>"""
        html+=escape(lab.status)+'<table><tr><th>Book</th><th>Equity at cost / close</th><th>State</th></tr>'
        for k,name in NAMES.items():
            p=s['positions'].get(k,{})
            nav=s.get('stock_nav',100000) if k=='3' else s['cash'][k]+p.get('debit',0)
            state=(s.get('stock_day','Awaiting close') if mode=='all' else 'Off') if k in '1234' else (str(p['strike'])+' '+p['side'] if p else 'Flat')
            html+=f'<tr><td>{k} &nbsp; {name}</td><td>{nav:,.2f}</td><td>{escape(state)}</td></tr>'
        return html+'</table><p><small>1–4 simulate completed sessions from candles. 5 / 5B use fresh REST quotes. Open options shown at debit, without unrealized P&amp;L. Swing pause blocks new option entries only.</small></p><h2>Recent events</h2><pre>'+escape('\n\n'.join(json.dumps(x) for x in reversed(s['events'][-40:])))+'</pre>'
    threading.Thread(target=lab.run,name='pdf-paper',daemon=True).start()
    sw.PDF_LAB=lab
    if mode=='all':sw.SW_PAGE=sw.SW_PAGE.replace('<div id="swHead">','<a href="/pdf-books" target="_blank" rel="noopener" style="color:#63dbc3">Stock simulations &amp; audit &#8599;</a><div id="swHead">',1)

KEYS={
 "360ONE": "NSE_EQ|INE466L01038",
 "ABB": "NSE_EQ|INE117A01022",
 "ABCAPITAL": "NSE_EQ|INE674K01013",
 "ADANIENSOL": "NSE_EQ|INE931S01010",
 "ADANIENT": "NSE_EQ|INE423A01024",
 "ADANIGREEN": "NSE_EQ|INE364U01010",
 "ADANIPORTS": "NSE_EQ|INE742F01042",
 "ADANIPOWER": "NSE_EQ|INE814H01029",
 "ALKEM": "NSE_EQ|INE540L01014",
 "AMBER": "NSE_EQ|INE371P01015",
 "AMBUJACEM": "NSE_EQ|INE079A01024",
 "ANANDRATHI": "NSE_EQ|INE463V01026",
 "ANGELONE": "NSE_EQ|INE732I01021",
 "APLAPOLLO": "NSE_EQ|INE702C01027",
 "APOLLOHOSP": "NSE_EQ|INE437A01024",
 "ASHOKLEY": "NSE_EQ|INE208A01029",
 "ASIANPAINT": "NSE_EQ|INE021A01026",
 "ASTRAL": "NSE_EQ|INE006I01046",
 "ATHERENERG": "NSE_EQ|INE0LEZ01016",
 "AUBANK": "NSE_EQ|INE949L01017",
 "AUROPHARMA": "NSE_EQ|INE406A01037",
 "AXISBANK": "NSE_EQ|INE238A01034",
 "BAJAJ-AUTO": "NSE_EQ|INE917I01010",
 "BAJAJFINSV": "NSE_EQ|INE918I01026",
 "BAJFINANCE": "NSE_EQ|INE296A01032",
 "BANDHANBNK": "NSE_EQ|INE545U01014",
 "BANKBARODA": "NSE_EQ|INE028A01039",
 "BANKINDIA": "NSE_EQ|INE084A01016",
 "BDL": "NSE_EQ|INE171Z01026",
 "BEL": "NSE_EQ|INE263A01024",
 "BHARATFORG": "NSE_EQ|INE465A01025",
 "BHARTIARTL": "NSE_EQ|INE397D01024",
 "BHEL": "NSE_EQ|INE257A01026",
 "BIOCON": "NSE_EQ|INE376G01013",
 "BLUESTARCO": "NSE_EQ|INE472A01039",
 "BOSCHLTD": "NSE_EQ|INE323A01026",
 "BPCL": "NSE_EQ|INE029A01011",
 "BRITANNIA": "NSE_EQ|INE216A01030",
 "BSE": "NSE_EQ|INE118H01025",
 "CAMS": "NSE_EQ|INE596I01020",
 "CANBK": "NSE_EQ|INE476A01022",
 "CDSL": "NSE_EQ|INE736A01011",
 "CGPOWER": "NSE_EQ|INE067A01029",
 "CHOLAFIN": "NSE_EQ|INE121A01024",
 "CIPLA": "NSE_EQ|INE059A01026",
 "COALINDIA": "NSE_EQ|INE522F01014",
 "COCHINSHIP": "NSE_EQ|INE704P01025",
 "COFORGE": "NSE_EQ|INE591G01025",
 "COLPAL": "NSE_EQ|INE259A01022",
 "CONCOR": "NSE_EQ|INE111A01025",
 "COROMANDEL": "NSE_EQ|INE169A01031",
 "CROMPTON": "NSE_EQ|INE299U01018",
 "CUB": "NSE_EQ|INE491A01021",
 "CUMMINSIND": "NSE_EQ|INE298A01020",
 "DABUR": "NSE_EQ|INE016A01026",
 "DATAPATTNS": "NSE_EQ|INE0IX101010",
 "DELHIVERY": "NSE_EQ|INE148O01028",
 "DIVISLAB": "NSE_EQ|INE361B01024",
 "DIXON": "NSE_EQ|INE935N01020",
 "DLF": "NSE_EQ|INE271C01023",
 "DMART": "NSE_EQ|INE192R01011",
 "DRREDDY": "NSE_EQ|INE089A01031",
 "EICHERMOT": "NSE_EQ|INE066A01021",
 "ENRIN": "NSE_EQ|INE1NPP01017",
 "ETERNAL": "NSE_EQ|INE758T01015",
 "FEDERALBNK": "NSE_EQ|INE171A01029",
 "FORCEMOT": "NSE_EQ|INE451A01017",
 "FORTIS": "NSE_EQ|INE061F01013",
 "GAIL": "NSE_EQ|INE129A01019",
 "GLENMARK": "NSE_EQ|INE935A01035",
 "GMRAIRPORT": "NSE_EQ|INE776C01039",
 "GODFRYPHLP": "NSE_EQ|INE260B01028",
 "GODREJCP": "NSE_EQ|INE102D01028",
 "GODREJPROP": "NSE_EQ|INE484J01027",
 "GRASIM": "NSE_EQ|INE047A01021",
 "GVT&D": "NSE_EQ|INE200A01026",
 "HAL": "NSE_EQ|INE066F01020",
 "HAVELLS": "NSE_EQ|INE176B01034",
 "HCLTECH": "NSE_EQ|INE860A01027",
 "HDFCAMC": "NSE_EQ|INE127D01025",
 "HDFCBANK": "NSE_EQ|INE040A01034",
 "HDFCLIFE": "NSE_EQ|INE795G01014",
 "HEROMOTOCO": "NSE_EQ|INE158A01026",
 "HINDALCO": "NSE_EQ|INE038A01020",
 "HINDPETRO": "NSE_EQ|INE094A01015",
 "HINDUNILVR": "NSE_EQ|INE030A01027",
 "HINDZINC": "NSE_EQ|INE267A01025",
 "HYUNDAI": "NSE_EQ|INE0V6F01027",
 "ICICIBANK": "NSE_EQ|INE090A01021",
 "ICICIGI": "NSE_EQ|INE765G01017",
 "ICICILIFE": "NSE_EQ|INE726G01019",
 "IDEA": "NSE_EQ|INE669E01016",
 "IDFCFIRSTB": "NSE_EQ|INE092T01019",
 "IEX": "NSE_EQ|INE022Q01020",
 "INDHOTEL": "NSE_EQ|INE053A01029",
 "INDIANB": "NSE_EQ|INE562A01011",
 "INDIGO": "NSE_EQ|INE646L01027",
 "INDUSINDBK": "NSE_EQ|INE095A01012",
 "INDUSTOWER": "NSE_EQ|INE121J01017",
 "INFY": "NSE_EQ|INE009A01021",
 "INOXWIND": "NSE_EQ|INE066P01011",
 "IOC": "NSE_EQ|INE242A01010",
 "IREDA": "NSE_EQ|INE202E01016",
 "IRFC": "NSE_EQ|INE053F01010",
 "ITC": "NSE_EQ|INE154A01025",
 "JINDALSTEL": "NSE_EQ|INE749A01030",
 "JIOFIN": "NSE_EQ|INE758E01017",
 "JSWENERGY": "NSE_EQ|INE121E01018",
 "JSWSTEEL": "NSE_EQ|INE019A01038",
 "JUBLFOOD": "NSE_EQ|INE797F01020",
 "KALYANKJIL": "NSE_EQ|INE303R01014",
 "KARURVYSYA": "NSE_EQ|INE036D01028",
 "KAYNES": "NSE_EQ|INE918Z01012",
 "KEI": "NSE_EQ|INE878B01027",
 "KFINTECH": "NSE_EQ|INE138Y01010",
 "KOTAKBANK": "NSE_EQ|INE237A01036",
 "KPITTECH": "NSE_EQ|INE04I401011",
 "LAURUSLABS": "NSE_EQ|INE947Q01028",
 "LICHSGFIN": "NSE_EQ|INE115A01026",
 "LICI": "NSE_EQ|INE0J1Y01017",
 "LODHA": "NSE_EQ|INE670K01029",
 "LT": "NSE_EQ|INE018A01030",
 "LTF": "NSE_EQ|INE498L01015",
 "LTM": "NSE_EQ|INE214T01019",
 "LUPIN": "NSE_EQ|INE326A01037",
 "M&M": "NSE_EQ|INE101A01026",
 "MAHABANK": "NSE_EQ|INE457A01014",
 "MANAPPURAM": "NSE_EQ|INE522D01027",
 "MANKIND": "NSE_EQ|INE634S01028",
 "MARICO": "NSE_EQ|INE196A01026",
 "MARUTI": "NSE_EQ|INE585B01010",
 "MAXHEALTH": "NSE_EQ|INE027H01010",
 "MAZDOCK": "NSE_EQ|INE249Z01020",
 "MCX": "NSE_EQ|INE745G01043",
 "MFSL": "NSE_EQ|INE180A01020",
 "MOTHERSON": "NSE_EQ|INE775A01035",
 "MOTILALOFS": "NSE_EQ|INE338I01027",
 "MPHASIS": "NSE_EQ|INE356A01018",
 "MUTHOOTFIN": "NSE_EQ|INE414G01012",
 "NAM-INDIA": "NSE_EQ|INE298J01013",
 "NATIONALUM": "NSE_EQ|INE139A01034",
 "NAUKRI": "NSE_EQ|INE663F01032",
 "NAVINFLUOR": "NSE_EQ|INE048G01026",
 "NBCC": "NSE_EQ|INE095N01031",
 "NESTLEIND": "NSE_EQ|INE239A01024",
 "NHPC": "NSE_EQ|INE848E01016",
 "NMDC": "NSE_EQ|INE584A01023",
 "NTPC": "NSE_EQ|INE733E01010",
 "NYKAA": "NSE_EQ|INE388Y01029",
 "OBEROIRLTY": "NSE_EQ|INE093I01010",
 "OFSS": "NSE_EQ|INE881D01027",
 "OIL": "NSE_EQ|INE274J01014",
 "ONGC": "NSE_EQ|INE213A01029",
 "PAGEIND": "NSE_EQ|INE761H01022",
 "PATANJALI": "NSE_EQ|INE619A01035",
 "PAYTM": "NSE_EQ|INE982J01020",
 "PERSISTENT": "NSE_EQ|INE262H01021",
 "PETRONET": "NSE_EQ|INE347G01014",
 "PFC": "NSE_EQ|INE134E01011",
 "PGEL": "NSE_EQ|INE457L01029",
 "PHOENIXLTD": "NSE_EQ|INE211B01039",
 "PIDILITIND": "NSE_EQ|INE318A01026",
 "PIIND": "NSE_EQ|INE603J01030",
 "PNB": "NSE_EQ|INE160A01022",
 "PNBHOUSING": "NSE_EQ|INE572E01012",
 "POLICYBZR": "NSE_EQ|INE417T01026",
 "POLYCAB": "NSE_EQ|INE455K01017",
 "POWERGRID": "NSE_EQ|INE752E01010",
 "POWERINDIA": "NSE_EQ|INE07Y701011",
 "PREMIERENE": "NSE_EQ|INE0BS701011",
 "PRESTIGE": "NSE_EQ|INE811K01011",
 "RADICO": "NSE_EQ|INE944F01028",
 "RBLBANK": "NSE_EQ|INE976G01028",
 "RECLTD": "NSE_EQ|INE020B01018",
 "RELIANCE": "NSE_EQ|INE002A01018",
 "RVNL": "NSE_EQ|INE415G01027",
 "SAGILITY": "NSE_EQ|INE0W2G01015",
 "SAIL": "NSE_EQ|INE114A01011",
 "SBICARD": "NSE_EQ|INE018E01016",
 "SBILIFE": "NSE_EQ|INE123W01016",
 "SBIN": "NSE_EQ|INE062A01020",
 "SHREECEM": "NSE_EQ|INE070A01015",
 "SHRIRAMFIN": "NSE_EQ|INE721A01047",
 "SIEMENS": "NSE_EQ|INE003A01024",
 "SOLARINDS": "NSE_EQ|INE343H01029",
 "SONACOMS": "NSE_EQ|INE073K01018",
 "SRF": "NSE_EQ|INE647A01010",
 "SUNPHARMA": "NSE_EQ|INE044A01036",
 "SUPREMEIND": "NSE_EQ|INE195A01028",
 "SUZLON": "NSE_EQ|INE040H01021",
 "SWIGGY": "NSE_EQ|INE00H001014",
 "SYRMA": "NSE_EQ|INE0DYJ01015",
 "TATACONSUM": "NSE_EQ|INE192A01025",
 "TATAELXSI": "NSE_EQ|INE670A01012",
 "TATAPOWER": "NSE_EQ|INE245A01021",
 "TATASTEEL": "NSE_EQ|INE081A01020",
 "TCS": "NSE_EQ|INE467B01029",
 "TECHM": "NSE_EQ|INE669C01036",
 "TIINDIA": "NSE_EQ|INE974X01010",
 "TITAN": "NSE_EQ|INE280A01028",
 "TMPV": "NSE_EQ|INE155A01022",
 "TORNTPHARM": "NSE_EQ|INE685A01028",
 "TRENT": "NSE_EQ|INE849A01020",
 "TVSMOTOR": "NSE_EQ|INE494B01023",
 "UJJIVANSFB": "NSE_EQ|INE551W01018",
 "ULTRACEMCO": "NSE_EQ|INE481G01011",
 "UNIONBANK": "NSE_EQ|INE692A01016",
 "UNITDSPR": "NSE_EQ|INE854D01024",
 "UNOMINDA": "NSE_EQ|INE405E01023",
 "UPL": "NSE_EQ|INE628A01036",
 "VBL": "NSE_EQ|INE200M01039",
 "VEDL": "NSE_EQ|INE205A01025",
 "VMM": "NSE_EQ|INE01EA01019",
 "VOLTAS": "NSE_EQ|INE226A01021",
 "WAAREEENER": "NSE_EQ|INE377N01017",
 "WIPRO": "NSE_EQ|INE075A01022",
 "YESBANK": "NSE_EQ|INE528G01035",
 "ZYDUSLIFE": "NSE_EQ|INE010B01027"
}
FIRST=['ADANIENT', 'ADANIPORTS', 'AXISBANK', 'BAJAJFINSV', 'BAJFINANCE', 'BEL', 'BHARTIARTL', 'COALINDIA', 'DLF', 'HAL', 'HCLTECH', 'HDFCBANK', 'HINDALCO', 'ICICIBANK', 'INDUSINDBK', 'INFY', 'ITC', 'JSWSTEEL', 'KOTAKBANK', 'LT', 'M&M', 'MARUTI', 'ONGC', 'RELIANCE', 'SBIN', 'SUNPHARMA', 'TATASTEEL', 'TCS', 'TITAN', 'VEDL']
