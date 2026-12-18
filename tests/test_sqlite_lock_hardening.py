import concurrent.futures as cf,os,sqlite3 as sq,tempfile as tf,threading as th,unittest as ut
from pathlib import Path
from unittest.mock import patch as P
import scripts.chatgpt_send as cs
from src.session_ops import authority as A,mcp_event_dispatcher as D,mcp_events as M,sqlite_security as ss,work_items_store as W
from src.session_ops.direct_client_pkg import reconciliation_engine as R
E,L,O=sq.OperationalError,"database is locked",P.object
tw=lambda e:(_ for _ in()).throw(e)
class T(ut.TestCase):
 def test_all(self):
  eq,ok,ar,al,bt,ek=self.assertEqual,self.assertTrue,self.assertRaises,self.assertLogs,ss.sqlite_busy_timeout_ms,ss.SQLITE_BUSY_TIMEOUT_ENV
  with P.dict(os.environ,{},clear=False):os.environ.pop(ek,None);eq((bt(),ss.sqlite_connect_timeout_seconds()),(30000,30.0))
  for v,x in(("45000",45000),("bad",30000),("50",1000),("9999999",300000)):
   with P.dict(os.environ,{ek:v}):eq(bt(),x)
  with tf.TemporaryDirectory()as t:
   d=Path(t)/"p";d.mkdir(0o700);os.chmod(d,0o700);db,cd=d/"w",d/"c"
   Wi,Ev=W.WorkItemStore,M.MCPEventsStore;wi,au=Wi(db),A.SecureWorkItemStore(db)
   for k,C,m,go in((3,Wi,"_initialize_once",wi.initialize),(2,Ev,"_initialize_events_schema",lambda:setattr(self,"e",Ev(str(db),encryption_key=b"k"*32)))):
    c,o=[0],getattr(C,m)
    with O(C,m,lambda*a,**w:(c.__setitem__(0,c[0]+1),tw(E(L))if c[0]<k else o(*a,**w))[1]),O(ss.time,"sleep")as s:go()
    eq((c[0],s.call_count),(k,k-1))
   au.initialize();ev=self.e;pr=lambda c,*ks:[str(c.execute("PRAGMA "+q).fetchone()[0]).lower()for q in ks]
   for st in(wi,au,ev):
    with st._connect()as c:eq(pr(c,"busy_timeout","temp_store","synchronous","journal_mode"),["30000","2","1","wal"])
   with ev._readonly_db()as c:eq(pr(c,"busy_timeout","temp_store","query_only"),["30000","2","1"])
   qs,to,rl,ct=[],[],sq.connect,"CREATE TABLE"
   def spy(p,*a,**k):to.append(k.get("timeout"));c=rl(p,*a,**k);c.set_trace_callback(qs.append);return c
   fn="apply_sqlite_connection_pragmas"
   with O(cs.sqlite3,"connect",side_effect=spy),O(ss,fn,wraps=getattr(ss,fn))as ap:
    ok(cs._persist_cli_submit_cooldown(cd,"a",60)and to[-1]==30.0 and ap.call_count==1)
    ok(all(any(k in q for q in qs)for k in("busy_timeout = 30000","temp_store = MEMORY","synchronous = NORMAL",ct)))
    qs.clear();ok(cs._persist_cli_submit_cooldown(cd,"a",120)and not any(ct in q for q in qs))
  sl,n=[],[0];r=lambda f,m,mx=0.5:ss.run_with_sqlite_lock_retry(f,max_attempts=m,base_delay_seconds=0.1,max_delay_seconds=mx,sleep_fn=sl.append)
  eq((r(lambda:(n.__setitem__(0,n[0]+1),"ok"if n[0]>=3 else tw(E(L if n[0]==1 else"busy")))[1],4),sl),("ok",[0.1,0.2]));sl.clear()
  with ar(E):r(lambda:tw(E(L)),3,0.15)
  eq(sl,[0.1,0.15])
  for e in(E("no such table"),sq.IntegrityError("d"),ValueError("b")):
   sl.clear();ok(not ss.is_sqlite_lock_error(e))
   with ar(type(e)):r(lambda:tw(e),5)
   eq(sl,[])
  mk=lambda c,m:(lambda e:(setattr(e,"sqlite_errorcode",c),setattr(e,"sqlite_errorname",m),e)[2])(E("f"))
  with cf.ThreadPoolExecutor(1)as ex,al(level="ERROR")as g:eq(D.MCPEventDispatcher(type("B",(),{"deliver_pending":lambda s,**k:tw(mk(14,"SQLITE_CANTOPEN"))})(),delivery_batch_size=1)._deliver_batch(ex,th.Event()),(0,True))
  ok(any("sqlite_errorcode=14"in x and"SQLITE_CANTOPEN"in x for x in g.output))
  with al(level="WARNING")as g:eq(type("R",(R.ReconciliationEngineMixin,),{"_db_lock":th.Lock(),"_connect":lambda s:tw(mk(5,"SQLITE_BUSY"))})()._prune_terminal_reconciliations(),0)
  ok(any("sqlite_errorcode=5"in x and"SQLITE_BUSY"in x for x in g.output))
