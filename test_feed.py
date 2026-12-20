import json,pytest
from plaid_feed import put,read,sync,sync_item
from leak_watch import prepare,dedupe
def resp(added=(),modified=(),removed=(),cursor='end',more=False):return dict(added=list(added),modified=list(modified),removed=list(removed),next_cursor=cursor,has_more=more)
def row(id):return dict(account_id='acct',transaction_id=id,date='2026-01-02',amount=32,name='Test tool',iso_currency_code='USD')
def test_replay_and_removal():
    results=iter([resp([row('a'),row('b')],more=True,cursor='p2'),resp(modified=[dict(row('b'),amount=88)],removed=[{'transaction_id':'a'}])])
    out=sync_item({},dict(access_token='demo'),lambda *a:next(results))
    assert list(out['rows'])==['b'] and out['rows']['b']['amount']==88
def test_network_failure(tmp_path):
    put(tmp_path/'plaid/client.json',dict(environment='sandbox',currency='USD'))
    p=tmp_path/'plaid/sandbox.json';put(p,{'item':dict(access_token='test',cursor='start')})
    def fail(*a):raise TimeoutError
    with pytest.raises(TimeoutError):sync(tmp_path,fail)
    assert read(p)['item']['cursor']=='start'
def test_late_posting():
    a,b=prepare([dict(row('a'),pending=True),dict(row('b'),pending_transaction_id='a')])
    assert len(dedupe(a)[0])==1
def test_mixed_currency(tmp_path):
    put(tmp_path/'plaid/client.json',dict(environment='sandbox',currency='CAD'))
    put(tmp_path/'plaid/sandbox.json',{'item':dict(access_token='test')})
    with pytest.raises(ValueError):sync(tmp_path,lambda *a:resp([row('c')]))
    assert not (tmp_path/'transactions/plaid.json').exists()
