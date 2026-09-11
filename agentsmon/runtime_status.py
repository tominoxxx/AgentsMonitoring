"""Authenticated shared runtime projection. Cached observations are always marked stale."""
import json
from pathlib import Path
from urllib.parse import urlparse,urlunparse
from urllib.request import Request,build_opener,HTTPRedirectHandler
from datetime import datetime,timezone

FIELDS={'task_id','workflow_id','project','label','role','profile','runtime','requested_model','actual_model','status','attempt_id','instance_id','started_at','last_activity_at','supervisor_heartbeat_at','last_milestone','waiting_reason','updated_at'}
WORKFLOW_FIELDS={'workflow_id','status','project','stage','updated_at','waiting_reason'}
EXTERNAL_FIELDS={'run_id','project','label','role','profile','runtime','actual_model','status'}
_CACHE={}
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('Runtime redirects forbidden')

def read(cfg):
    settings=cfg.get('dashboard',{});url=settings.get('runtime_status_url') or settings.get('runtime_jobs_url')
    unknown={'jobs':[],'available':False,'stale':True,'observed_at':None,'slots':{},'workflows':[],'external_runs':[],'reason':'not_configured'}
    if not url:return unknown
    parsed=urlparse(url)
    if parsed.scheme!='http' or parsed.hostname not in {'127.0.0.1','localhost','::1'} or parsed.username or parsed.password:return {**unknown,'reason':'invalid_source'}
    if parsed.path=='/monitor/jobs':url=urlunparse(parsed._replace(path='/status',query=''))
    try:
        headers={};token=settings.get('runtime_token_file')
        if token:
            path=Path(token).expanduser()
            if path.stat().st_mode&0o077:raise ValueError('Token file permissions')
            headers['Authorization']='Bearer '+path.read_text().strip()
        with build_opener(NoRedirect()).open(Request(url,headers=headers),timeout=1) as response:
            raw=response.read(512001)
            if len(raw)>512000:raise ValueError('Oversized response')
            data=json.loads(raw)
        if data.get('schema_version')!=1 or not isinstance(data.get('jobs'),list):raise ValueError('Unknown status schema')
        observed=datetime.fromisoformat(data['observed_at'].replace('Z','+00:00'))
        age=(datetime.now(timezone.utc)-observed).total_seconds()
        stale=age>30 or age < -5
        raw_health=data.get('health') or {}
        ready=raw_health.get('ready') is True and raw_health.get('worker_alive') is True
        reason=raw_health.get('reason')
        if reason not in {'database_unavailable','worker_not_alive','worker_not_ready'}:reason='worker_health_unknown'
        health={'ready':ready,'worker_alive':raw_health.get('worker_alive') is True,'reason':None if ready else reason}
        value={'jobs':[{k:j.get(k) for k in FIELDS} for j in data['jobs'] if isinstance(j,dict)][:100],
               'available':not stale and ready,'health':health,'stale':stale,'observed_at':data['observed_at'],'slots':{k:data.get('slots',{}).get(k) for k in ('capacity','active','queued')},'reason':'stale' if stale else health['reason']}
        value['workflows']=[{k:item.get(k) for k in WORKFLOW_FIELDS} for item in data.get('workflows',[]) if isinstance(item,dict)][:100]
        value['external_runs']=[{'run_id':item.get('run_id'),'updated_at':item.get('updated_at'),'metadata':{k:(item.get('metadata') or {}).get(k) for k in EXTERNAL_FIELDS}} for item in data.get('external_runs',[]) if isinstance(item,dict) and isinstance(item.get('metadata'),dict)][:100]
        _CACHE[url]=value
        return value
    except Exception:
        return {**_CACHE.get(url,unknown),'available':False,'stale':True,'reason':'source_unavailable'}


def bridge_health(cfg):
    path=cfg.get('dashboard',{}).get('runtime_bridge_status_file')
    if not path:return {'available':False,'reason':'not_configured'}
    try:
        data=json.loads(Path(path).read_text())
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(data['observed_at'].replace('Z','+00:00'))).total_seconds()
        allowed={'observed_at','last_event_poll_at','runtime_available','event_poll_failures','uncertain_deliveries','pending_events'}
        return {**{k:data.get(k) for k in allowed},'available':0<=age<30,'reason':'stale' if age>=30 or age<0 else None}
    except Exception:return {'available':False,'reason':'unavailable'}
