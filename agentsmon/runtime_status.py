"""Authenticated shared runtime projection. Cached observations are always marked stale."""
import json
import math
from pathlib import Path
from urllib.parse import urlparse,urlunparse
from urllib.request import Request,build_opener,HTTPRedirectHandler
from datetime import datetime,timezone

# These values are measurements reported by the runtime for an individual job.  Keep them
# explicitly listed: this feed is intentionally not a mirror of the task record, whose
# payload may contain private instructions or results.  In particular, the dashboard must
# never try to estimate tokens from either of those payloads.
FIELDS={'task_id','workflow_id','project','label','role','profile','runtime','requested_model','actual_model','status','attempt_id','instance_id','started_at','finished_at','duration_seconds','token_usage','last_activity_at','supervisor_heartbeat_at','last_milestone','waiting_reason','updated_at'}
WORKFLOW_FIELDS={'workflow_id','status','project','stage','updated_at','waiting_reason'}
EXTERNAL_FIELDS={'run_id','project','label','role','profile','runtime','actual_model','status'}
# Token usage is deliberately a small, typed sub-projection.  It is not safe to pass through
# provider-specific usage metadata because that could grow into a task/result payload.
TOKEN_USAGE_FIELDS=frozenset({'input_tokens','output_tokens','total_tokens'})
# These are Context OS role identifiers, deliberately kept separate from runtime/profile names.
# A stable local list means an idle role does not disappear simply because it has no job today.
ROLE_LABELS={
    'codex-master':'Hlavní koordinátor',
    'critical-analyst':'Kritický analytik',
    'developer':'Vývojář',
    'seo-opportunity-analyst':'SEO analytik příležitostí',
    'editorial-writer':'Redaktor',
    'content-reviewer':'Kontrolor obsahu',
    'knowledge-curator':'Správce znalostí',
    'personal-task-manager':'Osobní koordinátor',
    'portfolio-project-manager':'Portfolio manažer projektů',
    'ui-designer':'UI designér',
    'ux-designer':'UX designér',
    'ux-writer':'UX writer',
    'webflow-webmaster':'Webflow správce',
}
_CACHE={}
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('Runtime redirects forbidden')


def _safe_job(job: dict) -> dict:
    """Project a job while keeping measurement fields typed and non-sensitive."""
    projected={k:job.get(k) for k in FIELDS}
    for field in ('started_at','finished_at'):
        if not isinstance(projected[field],str):
            projected[field]=None
    value=projected['duration_seconds']
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value < 0:
        projected['duration_seconds']=None
    usage=projected['token_usage']
    if not isinstance(usage,dict):
        projected['token_usage']=None
    else:
        # Token counters are counters, not estimates: only explicit, non-negative integers
        # from the runtime are retained.  In particular, bool is an int subclass in Python.
        counters={field:value for field in TOKEN_USAGE_FIELDS
                  if type(value:=usage.get(field)) is int and value >= 0}
        projected['token_usage']=counters or None
    return projected

def read(cfg):
    settings=cfg.get('dashboard',{});url=settings.get('runtime_status_url') or settings.get('runtime_jobs_url')
    unknown={'jobs':[],'roles':[],'available':False,'stale':True,'observed_at':None,'slots':{},'workflows':[],'external_runs':[],'reason':'not_configured'}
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
        if data.get('schema_version') not in {1,2} or not isinstance(data.get('jobs'),list):raise ValueError('Unknown status schema')
        observed=datetime.fromisoformat(data['observed_at'].replace('Z','+00:00'))
        age=(datetime.now(timezone.utc)-observed).total_seconds()
        stale=age>30 or age < -5
        raw_health=data.get('health') or {}
        ready=raw_health.get('ready') is True and raw_health.get('worker_alive') is True
        reason=raw_health.get('reason')
        if reason not in {'database_unavailable','worker_not_alive','worker_not_ready'}:reason='worker_health_unknown'
        health={'ready':ready,'worker_alive':raw_health.get('worker_alive') is True,'reason':None if ready else reason}
        # v2 may announce configured roles.  Only role/project identifiers are useful to this
        # display and accepting no other fields prevents the dashboard becoming a second source
        # for task payloads.  v1 has no role registry, so its roles are derived from jobs below.
        raw_roles=data.get('roles', data.get('configured_roles', []))
        if raw_roles is None: raw_roles=[]
        if not isinstance(raw_roles,list):raise ValueError('Invalid role registry')
        roles=[]
        for item in raw_roles:
            if isinstance(item,str):
                role={'role':item,'project':None}
            elif isinstance(item,dict):
                role={'role':item.get('role',item.get('id')),'project':item.get('project')}
            else:
                raise ValueError('Invalid role registry entry')
            if not isinstance(role['role'],str) or not role['role'] or (role['project'] is not None and not isinstance(role['project'],str)):
                raise ValueError('Invalid role registry entry')
            roles.append(role)
        jobs=[_safe_job(j) for j in data['jobs'] if isinstance(j,dict)][:100]
        for job in jobs:
            role=job.get('role')
            if isinstance(role,str) and role and not any(r['role']==role and r['project']==job.get('project') for r in roles):
                roles.append({'role':role,'project':job.get('project')})
        value={'jobs':jobs,'roles':roles[:100],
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
