import json
import sqlite3
import threading
from contextlib import closing
from http.client import HTTPConnection

import pytest

from scripts.inspector import read_traces, server


def test_trace_drill_down_includes_only_selected_round(tmp_path):
    rid, trace = 'a'*32, 'c'*32
    with closing(sqlite3.connect(tmp_path / 'llm-traces.sqlite3')) as db:
        db.executescript('CREATE TABLE traces(id,created,metadata); CREATE TABLE payloads(id,messages);')
        for i, key in enumerate([rid, 'b'*32, rid]):
            tid = trace if i == 0 else str(i)*32
            m = dict(round_id=key, trace_id=tid, component='chat_agent', created_at=str(i),
                     current_user_message='history\n当前用户消息：[QQ:111 昵称:test] 查下蓝星',
                     reasoning_content='sample'+str(i), usage={'total_tokens':3},
                     raw_response={'choices':[{'message':{'tool_calls':[{'function':{
                         'name':'mcp__qq__image_search', 'arguments':'{}'}}]}}]})
            db.execute("insert into traces values(?,?,?)",(tid, i, json.dumps(m)))
        db.execute("insert into payloads values(?,?)",(trace, '[{"role":"user","content":"context-only"}]'))
        db.commit()
    with closing(sqlite3.connect(tmp_path / 'observability.sqlite3')) as db:
        db.executescript("create table events(id,t,event,data,bad,round_id); create table rounds(round_id,kind,revision,sent,bad,ms);")
        db.execute("insert into events values(1,10,'image_sent',?,0,?)",('{"event":"image_sent"}',rid))
        db.commit()
    summary = read_traces.read(tmp_path, 'list','')
    assert len(summary['rounds'])==2
    assert not any(x in str(summary) for x in ['sample', 'history', 'context-only', 'QQ:111'])
    item = next(x for x in summary['rounds'] if x['id']==rid)
    assert item['tools']==['image_search'] and item['tokens']==6 and item['question']=='查下蓝星'
    data = read_traces.read(tmp_path,'round',rid)
    assert [x['reasoning_content'] for x in data['calls']]==['sample0','sample2']
    assert data['events'][0]['event']=='image_sent'
    assert read_traces.read(tmp_path,'context',trace)[0]['content']=='context-only'
    assert read_traces.read(tmp_path,'round','missing') is None
    with closing(read_traces.connect(tmp_path/'llm-traces.sqlite3')) as db:
        with pytest.raises(sqlite3.OperationalError):
            db.execute("delete from traces")


def test_credentials_and_invalid_routes(monkeypatch):
    assert 'sample' not in str(read_traces.safe({'password':'sample','nested':['Bearer sample']}))
    monkeypatch.setattr(server.subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected SSH'))
    for endpoint in ['/api/list/clear','/api/context/../logs','/api/round/'+'f'*32+'&echo','/api/list?x=1']:
        with pytest.raises(ValueError):
            server.query(endpoint)


def test_requires_local_host_and_same_origin(monkeypatch):
    monkeypatch.setattr(server,'query',lambda _: {'ok':True})
    with server.LocalServer(('127.0.0.1',0),server.Handler) as http:
        thread=threading.Thread(target=http.serve_forever,daemon=True)
        thread.start()
        try:
            def get(headers,method='GET'):
                with closing(HTTPConnection(*http.server_address,timeout=3)) as c:
                    c.request(method,'/api/list',headers=headers)
                    return c.getresponse()
            auth={'Host':server.HOST,'X-Shennai-Read':'1'}
            res=get(auth)
            assert res.status==200 and res.getheader('Cache-Control')=='no-store'
            assert get({'Host':server.HOST}).status==403
            for k,v in [('Host','external.example'),('Origin','http://external.example'),('Sec-Fetch-Site','cross-site')]:
                assert get({**auth,k:v}).status==403
            assert get(auth,'POST').status==501
        finally:
            http.shutdown()
            thread.join()
