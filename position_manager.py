"""Single-chat, manual-fill position tracker. No exchange trading access."""
import os, json, math, time
from pathlib import Path
import requests

TOKEN=os.environ['TELEGRAM_TOKEN']; CHAT=str(os.environ['TELEGRAM_CHAT_ID']).strip()
FILE=Path('position_state.json'); S=requests.Session()
state=json.loads(FILE.read_text()) if FILE.exists() else {'offset':0,'settings':None,'positions':{}}

def save():
    tmp=FILE.with_suffix('.tmp'); tmp.write_text(json.dumps(state,indent=2)); tmp.replace(FILE)
def tg(method, **data):
    r=S.post(f'https://api.telegram.org/bot{TOKEN}/{method}',json=data,timeout=20); r.raise_for_status(); j=r.json()
    if not j.get('ok'): raise RuntimeError('Telegram request failed')
    return j['result']
def send(t):
    tg('sendMessage',chat_id=CHAT,text=t)
def num(s):
    x=float(s.replace(',','.'))
    if not math.isfinite(x) or x<=0: raise ValueError('Pozitif sayı gerekli')
    return x
def sym(s):
    s=s.upper().replace('/','-'); s=s if s.endswith('-USDT-SWAP') else s.removesuffix('-USDT')+'-USDT-SWAP'
    if not s.split('-')[0].isalnum(): raise ValueError('Coin adı geçersiz')
    return s
def fmt(x): return f'{x:.8g}'
def api(path,**params):
    r=S.get('https://www.okx.com/api/v5/'+path,params=params,timeout=12); r.raise_for_status(); j=r.json()
    if j.get('code')!='0' or not j.get('data'): raise ValueError('OKX verisi yok')
    return j['data']
def candles(s,bar):
    rows=api('market/candles',instId=s,bar=bar,limit=120)
    a=[(int(r[0]),*map(float,r[1:6])) for r in reversed(rows) if r[8]=='1']
    if len(a)<20: raise ValueError('Mum verisi yetersiz')
    return a
def price(s): return float(api('market/ticker',instId=s)[0]['last'])
def totals(p):
    q=sum(f['margin']*p['lev']/f['price'] for f in p['fills']); n=sum(f['margin']*p['lev'] for f in p['fills']); return q,n,n/q

def risk(extra=None):
    # Conservative gross losses; no offset from profitable positions. Stress +300% from first entry OR current price, whichever higher.
    loss=0; margin=0
    for s,p in state['positions'].items():
        live=price(s); stress=4*max(live,p['fills'][0]['price']); q,n,_=totals(p)
        loss+=max(0,q*stress-n); margin+=n/p['lev']
        orders=([p['pending']] if p.get('pending') else [])+([extra[1]] if extra and extra[0]==s else [])
        for f in orders:
            loss+=max(0,f['margin']*p['lev']*(stress/f['price']-1)); margin+=f['margin']
    return loss,margin

def levels(a,k,high):
    j=2 if high else 3; out=[]
    for i in range(k,len(a)-k):
        v=a[i][j]; w=[r[j] for r in a[i-k:i+k+1]]
        if v==(max(w) if high else min(w)): out.append(v)
    return out

def analyze(s,p):
    live=price(s); a=candles(s,'15m'); h=candles(s,'1H'); f=candles(s,'4H'); d=candles(s,'1Dutc')
    if time.time()*1000-a[-1][0]>45*60*1000: raise ValueError('15M veri eski')
    q,n,avg=totals(p); target=avg*.97
    supports=sorted({v for v in levels(h,3,False)+levels(f,4,False) if v<min(live,target)},reverse=True)
    tp=supports[0]*1.001 if supports and supports[0]*1.001<min(live,target) else target
    resist=sorted({v for v in levels(f,4,True)+levels(d,5,True) if v>live})
    prev,last=a[-2:]; o,hi,lo,c=last[1:5]; wick=hi-max(o,c); body=abs(c-o)
    piv=levels(a[-24:],1,True); lh=len(piv)>=2 and piv[-1]<piv[-2]
    early=hi<prev[2] and c<prev[4]; reject=wick>max(body,.25*(hi-lo)) and c<hi
    loss,margin=risk(); cfg=state['settings']; cap=cfg['balance']*cfg['risk']/100
    text=f'{s}\nOKX fiyatı: {fmt(live)} | Ortalama: {fmt(avg)}\nBrüt PnL: {n-q*live:+.2f} USDT\n%3 TP: {fmt(target)} | Destek TP: {fmt(tp)}\nYakın 4H/1D direnç: '+(', '.join(map(fmt,resist[:3])) or 'yok')+f'\n15M: düşük tepe {"var" if lh else "yok"}, erken zayıflama {"var" if early else "yok"}, üst fitil {"var" if reject else "yok"}\nPortföy +%300 stres zararı: {loss:.2f}/{cap:.2f} USDT (tahmin, likidasyon hesabı değil)'
    if p.get('pending'): return text+'\nBekleyen plan var; /ekle veya /iptal ile güncelle.',None
    if live<=avg or not ((lh and early) or (early and reject)) or loss>=cap or margin>=cfg['balance']: return text+'\nYeni ekleme önerisi yok.',None
    # Use the smallest margin needed to reach a 3% gross target at nearest support; no add if already sufficient.
    nearby=sorted({v*1.001 for v in levels(h,3,False)+levels(f,4,False) if target<v*1.001<live},reverse=True)
    if not nearby: return text+'\nEkleme gerektiren yakın destek yok.',None
    t=nearby[0]; denom=.97-t/live
    if denom<=0: return text+'\nYakın destek %3 hedef için uygun değil.',None
    need=max(0,(t*q-.97*n)/denom/p['lev']); need=math.ceil(need*100)/100
    if need<=0 or need>cfg['initial']: return text+'\nGerekli ekleme tek ekleme sınırını aşıyor veya gereksiz.',None
    order={'price':live,'margin':need}; newloss,newmargin=risk((s,order))
    if newloss>cap or newmargin>cfg['balance']: return text+'\nRisk sınırı nedeniyle ekleme yok.',None
    nq=q+need*p['lev']/live; nn=n+need*p['lev']; return text+f'\nİZLEME PLANI (emir değil): {fmt(live)} fiyatında {need:.2f} USDT teminat\nYeni ortalama: {fmt(nn/nq)} | %3 TP: {fmt(.97*nn/nq)}\nGerçekleşirse /ekle {s} FIYAT TEMINAT; vazgeçersen /iptal {s}',order

HELP='Komutlar:\n/ayarlar BAKIYE ILK_TEMINAT KALDIRAC MAX_ISLEM RISK_YUZDE\n/pozisyon COIN FIYAT TEMINAT\n/ekle COIN FIYAT TEMINAT\n/iptal COIN (bekleyen planı sil)\n/kapat COIN (tam kapanış sonrası)\n/durum\nRisk yüzdesi +%300 stres zararı bütçesidir; gerçek maksimum kayıp değildir. Bakiye ve gerçekleşen emirleri elle güncelle.'
def command(t):
    a=t.split(); cmd=a[0].split('@')[0].lower(); cfg=state['settings']; ps=state['positions']
    if cmd in ('/start','/help','/yardim'): return HELP
    if cmd=='/ayarlar':
        if len(a)==1: return str(cfg)+'\n'+HELP
        b,m,l,k,r=map(num,a[1:]);
        if l>125 or k!=int(k) or k>20 or r>100 or m>b: raise ValueError('Ayar sınırları geçersiz')
        state['settings']={'balance':b,'initial':m,'lev':l,'max':int(k),'risk':r}; return 'Ayarlar kaydedildi. Açık işlemlerin kaldıraçları değişmedi.'
    if not cfg: return 'Önce /ayarlar kullan.\n'+HELP
    if cmd=='/durum':
        if not ps: return 'Açık pozisyon yok.'
        return '\n\n'.join(analyze(s,p)[0] for s,p in ps.items())
    if cmd in ('/pozisyon','/ekle'):
        if len(a)!=4: raise ValueError('COIN FIYAT TEMINAT gerekli')
        s=sym(a[1]); f={'price':num(a[2]),'margin':num(a[3])}
        if cmd=='/pozisyon':
            if s in ps: raise ValueError('Zaten kayıtlı; /ekle kullan')
            ps[s]={'lev':cfg['lev'],'fills':[f],'pending':None}
        else:
            ps[s]['fills'].append(f); ps[s]['pending']=None
        # Record actual fills even if they breach limits; never hide actual exposure.
        save(); msg='Gerçekleşen işlem kaydedildi.'
        if len(ps)>cfg['max']: msg+=' UYARI: maksimum işlem sayısı aşıldı.'
        try:
            loss,m=risk();
            if loss>cfg['balance']*cfg['risk']/100 or m>cfg['balance']: msg+=' UYARI: risk bütçesi aşıldı.'
        except Exception: msg+=' Risk verisi alınamadı.'
        return msg
    if cmd in ('/iptal','/kapat'):
        s=sym(a[1]);
        if cmd=='/iptal': ps[s]['pending']=None
        else: del ps[s]
        return 'Kayıt güncellendi. Borsada emir/pozisyon değiştirilmedi.'
    return HELP

def main():
    print('Pozisyon yoneticisi basladi', flush=True)
    info=tg('getWebhookInfo')
    print('Webhook aktif:', bool(info.get('url')), flush=True)
    if info.get('url'):
        raise SystemExit('Webhook aktif; getUpdates kullanilamaz. Webhook otomatik silinmedi.')
    chat=tg('getChat',chat_id=CHAT)
    print('Ayarlanan sohbet tipi:',chat.get('type'),flush=True)
    updates=tg('getUpdates',offset=state['offset'],timeout=0,allowed_updates=['message'])
    print('Alinan mesaj sayisi:',len(updates),flush=True)
    for u in updates:
        msg=u.get('message',{}); t=msg.get('text','')
        print('Mesaj: sohbet tipi=',msg.get('chat',{}).get('type'),' ID eslesiyor=',str(msg.get('chat',{}).get('id'))==CHAT,' komut=',t.startswith('/'),flush=True)
        if str(msg.get('chat',{}).get('id'))==CHAT and msg.get('chat',{}).get('type')=='private' and t.startswith('/'):
            try: reply=command(t)
            except Exception: reply='Komut işlenemedi. Biçimi ve coin kaydını kontrol et.\n'+HELP
            send(reply); state['offset']=u['update_id']+1; save(); print('Komut yaniti gonderildi',flush=True)
        else: state['offset']=u['update_id']+1; save()
    for s,p in state['positions'].items():
        try:
            text,order=analyze(s,p)
            if order:
                p['pending']=order; save(); send(text)
            elif not p.get('pending') and state['settings'] and 'risk bütçesi' in text.lower() and time.time()-p.get('warn',0)>3600:
                p['warn']=time.time(); save(); send(text)
        except Exception:
            print('Position data unavailable:',s)
    save()
if __name__=='__main__':
    try:
        main()
    except requests.RequestException as e:
        print('Baglanti/API hatasi:',type(e).__name__,'HTTP:',e.response.status_code if e.response is not None else 'yok',flush=True)
        raise SystemExit(1) from None
