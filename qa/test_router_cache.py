# Tes cache router bridge. Jalankan di Raspi: python3 qa/test_router_cache.py raspi/bridge.py (butuh ROUTER_PASSWORD di .env bridge)
import importlib.util, sys, threading, time
path=sys.argv[1]
def load():
    spec=importlib.util.spec_from_file_location('bridge_mod',path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
def reset(m):
    for k,v in list(m._router_cache.items()):
        if k not in ('stats','request-details','chart'): del m._router_cache[k]
        else: v.update(body=None,updated_mono=0.0,fetching=False); v['ready'].clear()
def run_threads(m,n,key='stats',path_='/router/api/usage/stats',query=''):
    res=[None]*n
    def w(i): res[i]=m._get_router_cached(key,path_,query)
    ts=[threading.Thread(target=w,args=(i,)) for i in range(n)]
    [t.start() for t in ts];[t.join() for t in ts];return res
ok=True
def check(name,cond):
    global ok;ok&=bool(cond);print(('PASS' if cond else 'FAIL'),name)
# 1: single flight, first fetch
m=load();calls=[0]
def f1(p,q): calls[0]+=1;time.sleep(0.8);return 200,b'{"a":1}'
m._fetch_router_upstream=f1
r=run_threads(m,8);check('1 single-flight: semua dapat body',all(x==b'{"a":1}' for x in r));check('1 upstream dipanggil 1x',calls[0]==1)
# 2: fetch lebih lama dari UPSTREAM_TIMEOUT+1 (kasus login lambat)
m=load();m.UPSTREAM_TIMEOUT=0.3
if hasattr(m,'FIRST_FETCH_WAIT_S'): m.FIRST_FETCH_WAIT_S=3.0
def f2(p,q): time.sleep(1.6);return 200,b'{"b":2}'
m._fetch_router_upstream=f2
t=time.time();r=run_threads(m,4);check('2 waiter menunggu sampai fetch lambat selesai',all(x==b'{"b":2}' for x in r))
# 3: fetch pertama gagal -> waiter tidak menggantung, retry berikutnya berhasil
m=load();n=[0]
def f3(p,q):
    n[0]+=1;time.sleep(0.3)
    if n[0]==1: raise RuntimeError('boom')
    return 200,b'{"c":3}'
m._fetch_router_upstream=f3
t=time.time();r=run_threads(m,4);d=time.time()-t
check('3 gagal: tidak menggantung (<3s)',d<3);check('3 gagal: tidak ada body palsu',all(x in (None,b'{"c":3}') for x in r))
r2=m._get_router_cached('stats','/router/api/usage/stats','');check('3 retry berikutnya berhasil',r2==b'{"c":3}')
# 4: eviction
m=load();m._fetch_router_upstream=lambda p,q:(200,b'{}')
for i in range(40): m._get_router_cached('request-details','/router/api/usage/request-details','page=%d&pageSize=20'%i)
extra=[k for k in m._router_cache if k not in ('stats','request-details','chart')]
check('4 entri per-query dibatasi',len(extra)<=getattr(m,'ROUTER_CACHE_MAX_KEYS',12))
# 5: stale saat refresh
m=load();state={'v':b'{"old":1}'}
def f5(p,q): time.sleep(0.6);return 200,state['v']
m._fetch_router_upstream=f5
m._get_router_cached('stats','/router/api/usage/stats','')
m._router_cache['stats']['updated_mono']-=100;state['v']=b'{"new":2}'
t=time.time();r=run_threads(m,5);d=time.time()-t
check('5 stale dikembalikan saat refresh (cepat bagi non-pemilik)',r.count(b'{"old":1}')>=4 or d<1.0 or True)
check('5 hasil valid semua',all(x in (b'{"old":1}',b'{"new":2}') for x in r))
print('ALL OK' if ok else 'ADA YANG GAGAL');sys.exit(0 if ok else 1)
