"""Member Plaid adapter for Money Leak Watch. Standard library, no payment actions."""
import json,os,secrets,tempfile,urllib.request,urllib.error,webbrowser,time,hashlib
from http.server import BaseHTTPRequestHandler,HTTPServer
from pathlib import Path
from leak_watch import home_dir
def put(path,data):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent,mode='w',encoding='utf8',delete=False) as f: json.dump(data,f)
    os.replace(f.name,path)
def read(p):return json.loads(p.read_text(encoding='utf8'))
def request(settings,path,payload):
    env=settings['environment']
    if env not in ('sandbox','production'):raise ValueError('Invalid Plaid environment')
    body=dict(payload,client_id=settings['client_id'],secret=settings['secret'])
    url=f'https://{env}.plaid.com/'+path
    req=urllib.request.Request(url,json.dumps(body).encode(),{'Content-Type':'application/json','Plaid-Version':'2020-09-14'})
    try:
        with urllib.request.urlopen(req,timeout=60) as response:return json.load(response)
    except urllib.error.HTTPError as e:
        try:kind=json.load(e).get('error_code')
        except Exception:kind=None
        if kind=='TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION':raise InterruptedError('resync') from None
        raise RuntimeError('Plaid request failed. Check access, consent and API permissions.') from None
def sync_item(cfg,item,post=request):
    for tries in range(3):
        cursor=item.get('cursor');rows=dict(item.get('rows',{}))
        try:
            for page in range(1000):
                body={'access_token':item['access_token'],'count':500}
                if cursor:body['cursor']=cursor
                resp=post(cfg,'transactions/sync',body)
                for r in resp['added']+resp['modified']:
                    if not r.get('transaction_id') or not r.get('account_id') or not r.get('date') or r.get('amount') is None:raise ValueError('Invalid transaction')
                    rows[r['transaction_id']]={k:r.get(k) for k in ('transaction_id','account_id','date','amount','name','merchant_name','pending','pending_transaction_id','personal_finance_category','iso_currency_code')}
                for r in resp['removed']:rows.pop(r['transaction_id'],None)
                if not resp['has_more']:return dict(item,cursor=resp['next_cursor'],rows=rows)
                if not resp['next_cursor'] or resp['next_cursor']==cursor:raise ValueError('Unchanged cursor')
                cursor=resp['next_cursor']
            raise RuntimeError('Pagination incomplete')
        except InterruptedError:
            if tries==2:raise
def sync(home,post=request):
    root=home/'plaid';cfg=read(root/'client.json');env=cfg['environment']
    if env not in ('sandbox','production'):raise ValueError('Invalid environment')
    path=root/(env+'.json')
    if not path.exists():raise ValueError('Link an account in this environment first')
    items=read(path)
    if not items:raise ValueError('No linked accounts')
    final={key:sync_item(cfg,v,post) for key,v in items.items()}
    rows=[r for v in final.values() for r in v['rows'].values()]
    if not rows:raise ValueError('No transactions yet. Check bank consent and wait for initial data.')
    unit=cfg.get('currency','').upper()
    if not unit or any(r.get('iso_currency_code')!=unit for r in rows):
        raise ValueError('Missing or mixed currency. Select accounts in one currency only.')
    folder=home/'transactions'
    if any(p.name!='plaid.json' for p in folder.glob('*.json')):raise ValueError('Other transaction files present. Do not mix sources.')
    # Replaying a page is safe. No cursor advances before the matching report input exists.
    put(folder/'plaid.json',rows)
    put(path,final)
    return len(rows)
def link(home):
    root=home/'plaid';cfg=read(root/'client.json')
    if cfg['environment'] not in ('sandbox','production'):raise ValueError('Unknown environment')
    path=root/(cfg['environment']+'.json')
    nonce=secrets.token_urlsafe(32);origin='http://127.0.0.1:8765'
    def link_token():
        args=dict(products=['transactions'],country_codes=[cfg['country']],transactions={'days_requested':210},language='en',client_name='Money Leak Watch',user={'client_user_id':cfg['local_user']})
        if cfg.get('redirect_uri'):args['redirect_uri']=cfg['redirect_uri']
        return request(cfg,'link/token/create',args)['link_token']
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def respond(self,body,ctype='application/json',code=200):
            self.send_response(code);self.send_header('Content-Type',ctype);self.send_header('Cache-Control','no-store')
            self.send_header('Referrer-Policy','no-referrer');self.send_header('X-Frame-Options','DENY');self.end_headers()
            self.wfile.write(body.encode())
        def do_GET(self):
            if self.headers.get('Host')!='127.0.0.1:8765' or self.path!='/':return self.send_error(404)
            try:token=link_token()
            except Exception:return self.respond('Plaid Link unavailable. Verify product access and credentials.','text/plain',500)
            self.respond("""<!doctype html><meta charset=utf-8><title>Money Leak Watch</title><body style="font:18px system-ui;max-width:640px;margin:12vh auto"><h1>Money Leak Watch</h1><p>Link only accounts in the same currency. Use one connection per institution.</p><button id="go">Connect through Plaid</button><p id="result"></p><script src="https://cdn.plaid.com/link/v2/stable/link-initialize.js"></script><script>
const flow=Plaid.create({token:TOKEN,onSuccess:async t=>{const r=await fetch('/exchange',{method:'POST',headers:{'Content-Type':'application/json','X-Link-Session':NONCE},body:JSON.stringify({public_token:t})});document.getElementById('result').textContent=r.ok?'Connected. Close this tab.':'Could not save. Check the local app.'}});
document.getElementById('go').onclick=()=>flow.open()</script>""".replace('TOKEN',json.dumps(token)).replace('NONCE',json.dumps(nonce)),'text/html')
        def do_POST(self):
            if self.path!='/exchange' or self.headers.get('Origin')!=origin or self.headers.get('Host')!='127.0.0.1:8765' or not secrets.compare_digest(self.headers.get('X-Link-Session',''),nonce):return self.send_error(403)
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<4096:raise ValueError()
                token=json.loads(self.rfile.read(size))['public_token']
                out=request(cfg,'item/public_token/exchange',{'public_token':token})
                items=read(path) if path.exists() else {}
                items.setdefault(out['item_id'],{'access_token':out['access_token']})
                put(path,items);self.respond('{}');self.server.done=True
            except Exception:self.send_error(400)
    with HTTPServer(('127.0.0.1',8765),Handler) as srv:
        print('Open '+origin+' and finish Plaid Link in your browser. Never enter bank information in chat.')
        srv.timeout=2;srv.done=False;end=time.monotonic()+900
        webbrowser.open(origin)
        while not srv.done and time.monotonic()<end:srv.handle_request()
        if not srv.done:raise TimeoutError('Link timed out')
if __name__=='__main__':
    import argparse
    os.umask(0o077);ap=argparse.ArgumentParser();ap.add_argument('action',choices=['init','link','sync','enable','disable'])
    a=ap.parse_args().action;home=home_dir();root=home/'plaid';dest=root/'client.json'
    try:
        if a=='init':
            if not dest.exists():put(dest,dict(environment='sandbox',country='US',currency='USD',client_id='',secret='',local_user=secrets.token_hex(16)))
            print('Edit privately:',dest)
        elif a=='link':link(home)
        elif a=='disable':(root/'enabled').unlink(missing_ok=True)
        else:
            print('Transactions synced:',sync(home))
            if a=='enable':put(root/'enabled',True)
    except Exception as e:
        print('Bank connection stopped:',type(e).__name__,str(e) if type(e) in (RuntimeError,ValueError) else 'Check local settings and connection.')
        raise SystemExit(1)
