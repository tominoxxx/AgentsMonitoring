import io,json
from datetime import datetime,timezone,timedelta
from unittest.mock import patch,Mock
from agentsmon import runtime_status,detect

CFG={'dashboard':{'runtime_status_url':'http://127.0.0.1:8780/status'}}

def test_fresh_and_failed_source_preserves_timestamp_not_green():
    runtime_status._CACHE.clear()
    observed=datetime.now(timezone.utc).isoformat()
    body={'health':{'ready':True,'worker_alive':True},'schema_version':1,'observed_at':observed,'slots':{'active':1},'jobs':[{'task_id':'abc','status':'running','goal':'PRIVATE','result':'PRIVATE','requested_model':'claude','actual_model':None}]}
    with patch.object(runtime_status,'build_opener') as opener:
        opener.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
        value=runtime_status.read(CFG)
        assert value['available'] and not value['stale']
        assert 'goal' not in value['jobs'][0] and 'result' not in value['jobs'][0]
        opener.return_value.open.side_effect=TimeoutError
        stale=runtime_status.read(CFG)
        assert not stale['available'] and stale['stale']
        assert stale['observed_at']==observed
        assert stale['jobs'][0]['actual_model'] is None

def test_old_http200_is_stale():
    body={'schema_version':1,'observed_at':(datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat(),'jobs':[]}
    with patch.object(runtime_status,'build_opener') as opener:
        opener.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
        assert runtime_status.read(CFG)['reason']=='stale'


def test_schema_v2_projects_jobs_and_configured_roles_are_safely_projected():
    body={
        'schema_version':2, 'observed_at':datetime.now(timezone.utc).isoformat(),
        'health':{'ready':True,'worker_alive':True}, 'slots':{'active':1},
        'roles':[{'id':'developer','project':'agentsmon','secret':'PRIVATE'}, 'content-reviewer'],
        'jobs':[{'task_id':'abc','project':'agentsmon','role':'developer','status':'running','goal':'PRIVATE'}],
    }
    with patch.object(runtime_status,'build_opener') as opener:
        opener.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
        result=runtime_status.read(CFG)
    assert result['available']
    assert result['roles']==[{'role':'developer','project':'agentsmon'}, {'role':'content-reviewer','project':None}]
    assert result['jobs'][0]['role']=='developer'
    assert 'PRIVATE' not in json.dumps(result)


def test_runtime_measurements_are_normalized_without_task_payload():
    body={
        'schema_version':2, 'observed_at':datetime.now(timezone.utc).isoformat(),
        'health':{'ready':True,'worker_alive':True}, 'jobs':[{
            'task_id':'abc', 'status':'completed', 'started_at':'2026-09-11T10:00:00Z',
            'finished_at':'2026-09-11T10:02:30Z', 'duration_seconds':150,
            'token_usage':{'input_tokens':1200, 'output_tokens':300, 'total_tokens':1500,
                           'provider_detail':'PRIVATE'},
            'goal':'PRIVATE', 'result':'PRIVATE', 'usage_detail':{'secret':'PRIVATE'},
        }],
    }
    with patch.object(runtime_status,'build_opener') as opener:
        opener.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
        result=runtime_status.read(CFG)
    job=result['jobs'][0]
    assert {key:job[key] for key in ('started_at','finished_at','duration_seconds','token_usage')} == {
        'started_at':'2026-09-11T10:00:00Z', 'finished_at':'2026-09-11T10:02:30Z',
        'duration_seconds':150, 'token_usage':{'input_tokens':1200, 'output_tokens':300, 'total_tokens':1500},
    }
    assert 'PRIVATE' not in json.dumps(result)


def test_invalid_measurements_are_withheld_instead_of_rendered_as_data():
    body={
        'schema_version':1, 'observed_at':datetime.now(timezone.utc).isoformat(),
        'health':{'ready':True,'worker_alive':True}, 'jobs':[{
            'task_id':'abc', 'status':'completed', 'started_at':42,
            'finished_at':None, 'duration_seconds':-1,
            'token_usage':{'input_tokens':'PRIVATE', 'output_tokens':True, 'total_tokens':1.5},
        }],
    }
    with patch.object(runtime_status,'build_opener') as opener:
        opener.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
        result=runtime_status.read(CFG)
    job=result['jobs'][0]
    assert all(job[field] is None for field in ('started_at','finished_at','duration_seconds'))
    assert job['token_usage'] is None
    assert 'PRIVATE' not in json.dumps(result)


def test_token_usage_only_retains_explicit_non_negative_integer_counters():
    body={
        'schema_version':2, 'observed_at':datetime.now(timezone.utc).isoformat(),
        'health':{'ready':True,'worker_alive':True}, 'jobs':[{
            'task_id':'abc', 'status':'completed', 'duration_seconds':0,
            'token_usage':{'input_tokens':0, 'output_tokens':2, 'total_tokens':-1,
                           'cached_tokens':99, 'reasoning_tokens':3.0},
        }],
    }
    with patch.object(runtime_status,'build_opener') as opener:
        opener.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
        result=runtime_status.read(CFG)
    assert result['jobs'][0]['duration_seconds']==0
    assert result['jobs'][0]['token_usage']=={'input_tokens':0, 'output_tokens':2}


def test_schema_v2_rejects_an_invalid_role_registry():
    body={'schema_version':2,'observed_at':datetime.now(timezone.utc).isoformat(),
          'health':{'ready':True,'worker_alive':True},'jobs':[],'roles':{'developer':'wrong shape'}}
    with patch.object(runtime_status,'build_opener') as opener:
        opener.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
        assert runtime_status.read(CFG)['reason']=='source_unavailable'

def test_live_process_with_failed_http_is_degraded():
    with patch.object(detect,'_run',return_value=Mock(returncode=0)),patch.object(detect,'_http_ok',return_value=False):
        value=detect.daemon_status([{'name':'runtime','pattern':'runtime','health_url':'http://127.0.0.1/ready'}])[0]
    assert value['process_up'] and value['degraded'] and not value['up']

def test_keepalive_requires_threshold_and_backs_off():
    from agentsmon import keepalive
    attempts={}
    cfg={'agents':[],'daemons':[{'name':'runtime','restart':'safe-stub','failure_threshold':3}]}
    with patch.object(keepalive,'_load_attempts',return_value=attempts),patch.object(keepalive,'_save_attempts'),patch.object(keepalive,'_log'),patch.object(detect,'tmux_sessions',return_value=[]),patch.object(detect,'_proc_table',return_value=({},{})),patch.object(detect,'daemon_status',return_value=[{'name':'runtime','up':False}]),patch.object(keepalive.subprocess,'run') as run:
        for _ in range(2):assert keepalive.tick(cfg)==0
        assert keepalive.tick(cfg)==1
        for _ in range(2):assert keepalive.tick(cfg)==0
        assert keepalive.tick(cfg)==1
        for _ in range(5):assert keepalive.tick(cfg)==0
        assert keepalive.tick(cfg)==1
        assert run.call_count==3

def test_workflow_and_external_projection_allowlist():
    data={'schema_version':1,'observed_at':datetime.now(timezone.utc).isoformat(),'jobs':[],
          'workflows':[{'workflow_id':'wf1','status':'needs_approval','project':'demo','waiting_reason':'Exact approval','goal':'PRIVATE','request':{'secret':'PRIVATE'}}],
          'external_runs':[{'run_id':'external1','metadata':{'role':'developer','runtime':'codex-cli','status':'running','goal':'PRIVATE'}}]}
    with patch.object(runtime_status,'build_opener') as opener:
        opener.return_value.open.return_value=io.BytesIO(json.dumps(data).encode())
        result=runtime_status.read(CFG)
    assert result['workflows'][0]['status']=='needs_approval'
    assert result['workflows'][0]['waiting_reason']=='Exact approval'
    assert 'PRIVATE' not in json.dumps(result)
    assert result['external_runs'][0]['metadata']['runtime']=='codex-cli'


def test_fresh_http200_with_dead_or_unknown_worker_is_not_available():
    for health in ({'ready':False,'worker_alive':False,'reason':'worker_not_alive','error':'PRIVATE'}, {}, {'ready':True,'worker_alive':False}):
        body={'schema_version':1,'observed_at':datetime.now(timezone.utc).isoformat(),'jobs':[{'task_id':'a','status':'running'}],'health':health}
        with patch.object(runtime_status,'build_opener') as opener:
            opener.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
            result=runtime_status.read(CFG)
        assert not result['available'] and not result['stale']
        assert result['reason'] in {'worker_not_alive','worker_health_unknown'}
        assert 'PRIVATE' not in json.dumps(result)
