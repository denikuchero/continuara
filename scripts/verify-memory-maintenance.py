#!/usr/bin/env python3
"""Isolated HTTP/MCP acceptance; no credentials or response bodies are printed."""
import argparse
import hashlib
import json
from pathlib import Path
import secrets

import httpx


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url',required=True)
    parser.add_argument('--operator-token-file',type=Path)
    parser.add_argument('--register',action='store_true',help='Only on an isolated disposable server')
    args=parser.parse_args()
    if not args.register and not args.operator_token_file:
        parser.error('provide operator token file or --register for a disposable server')
    projects,tokens=[],[]
    with httpx.Client(base_url=args.url,trust_env=False,timeout=30) as http:
        if args.register:
            response=http.post('/api/v1/auth/register',json={'username':'review-'+secrets.token_hex(5),'password':secrets.token_urlsafe(24),'display_name':'Memory acceptance','organization_name':'Isolated acceptance','project_name':'Fixture'})
            assert response.status_code==201,('registration',response.status_code)
            owner={'X-CSRF-Token':response.json()['csrf_token']}
        else:
            owner={'Authorization':'Bearer '+args.operator_token_file.read_text().strip()}

        def call(method,path,auth=None,expected=200,**kw):
            response=http.request(method,path,headers=owner if auth is None else auth,**kw)
            assert response.status_code==expected,(method,path,response.status_code,expected)
            return response.json() if response.content else None

        version=call('GET','/version')
        assert version['release_version']=='2.9.0rc54' and version['schema']['version']==45
        assert call('GET','/health')['status']=='ok'
        assert httpx.get(args.url+'/api/v1/projects',trust_env=False).status_code==401
        for artifact in version['artifacts'].values():
            response=http.get(artifact['path']);assert response.is_success
            assert hashlib.sha256(response.content).hexdigest()==artifact['sha256']
        for asset in ('/','/static/app.js','/static/styles.css'):
            assert http.get(asset).is_success
        try:
            for role in ('source','other'):
                projects.append(call('POST','/api/v1/projects',expected=201,json={'slug':'memory54-'+role+'-'+secrets.token_hex(5),'name':'Memory acceptance '+role}))
            base='/api/v1/projects/'+projects[0]['id']
            for scopes in (['memory:read','memory:write','tasks:read','tasks:write'],['memory:read']):
                tokens.append(call('POST','/api/v1/auth/tokens',expected=201,json={'project':projects[0]['id'],'name':'Memory acceptance agent','scopes':scopes}))
            agent={'Authorization':'Bearer '+tokens[0]['token']}
            reader={'Authorization':'Bearer '+tokens[1]['token']}

            def rpc(name,arguments,auth=agent):
                result=call('POST','/mcp',auth,json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':arguments}})
                assert 'error' not in result,(name,'MCP error')
                assert not result['result'].get('isError'),name
                return result['result']['structuredContent']

            initialized=call('POST','/mcp',agent,json={'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'memory-acceptance','version':'1'}}})
            assert initialized['result']['serverInfo']['version']=='2.9.0rc54'
            old=rpc('memory_save',{'title':'Canary old topology','body':'Synthetic old topology','status':'confirmed'})
            rpc('memory_supersede',{'memory_id':old['id'],'title':'Canary new topology','body':'Synthetic current topology','reason':'Test replacement','expected_version':old['version']})
            call('PATCH',base+'/memories/'+old['id'],agent,expected=409,json={'status':'unverified'})
            cold=rpc('memory_save',{'title':'coldmarker','body':'Cold but valid','context_tier':'cold'})
            startup=rpc('context_packet_get',{})
            assert cold['id'] not in {row['id'] for row in startup['relevant_knowledge']}
            assert cold['id'] in {row['id'] for row in rpc('memory_recall',{'query':'coldmarker'})['memories']}
            rpc('memory_save',{'title':'expiredmarker','body':'Expired','valid_until':'2000-01-01T00:00:00Z'})
            assert not rpc('memory_recall',{'query':'expiredmarker'})['memories']
            long=rpc('memory_save',{'title':'largemarker','body':'largemarker '*4000})
            recall=rpc('memory_recall',{'query':'largemarker'})
            assert len(json.dumps(recall,ensure_ascii=False,separators=(',',':')))<=12000
            assert recall['memories'][0]['truncated']
            page=rpc('memory_get',{'memory_id':long['id'],'limit':100})
            assert page['next_offset']==100 and page['truncated']
            rpc('memory_get',{'memory_id':long['id'],'offset':100,'limit':100,'expected_version':page['version']})
            source=call('POST',base+'/resources',agent,expected=201,json={'title':'Synthetic source','locator':'repo:fixture.md','l0_abstract':'Synthetic evidence','fingerprint':'a'*64})
            fragment=rpc('memory_save',{'title':'fragmentmarker','body':'Synthetic source claim','source_ref':'repo:fixture.md#section','status':'confirmed'})
            summary=rpc('memory_save',{'title':'summarymarker','body':'Synthetic derived claim','status':'confirmed'})
            call('POST',base+'/memory-edges',agent,expected=201,json={'from_memory_id':summary['id'],'to_memory_id':fragment['id'],'relation':'depends_on'})
            updated=call('PATCH',base+'/resources/'+source['id'],agent,json={'fingerprint':'b'*64,'expected_version':source['version']})
            assert not rpc('memory_recall',{'query':'fragmentmarker'})['memories']
            assert not rpc('memory_recall',{'query':'summarymarker'})['memories']
            current=rpc('memory_get',{'memory_id':fragment['id']})
            action={'memory_id':fragment['id'],'expected_version':current['version'],'action':'verify','source_version':updated['version'],'reason':'Synthetic source checked','evidence':'repo:fixture.md#section','idempotency_key':'canary-check-0001'}
            verified=rpc('memory_maintenance_apply',action)
            assert rpc('memory_maintenance_apply',action)==verified
            assert rpc('memory_recall',{'query':'fragmentmarker'})['memories']
            derived=rpc('memory_get',{'memory_id':summary['id']})
            assert not derived['eligibility']['eligible']
            rpc('memory_maintenance_apply',{'memory_id':summary['id'],'expected_version':derived['version'],'action':'verify','reason':'Derived claim checked after parent','evidence':'repo:fixture.md#section'})
            assert rpc('memory_recall',{'query':'summarymarker'})['memories']
            assert rpc('memory_maintenance_get',{'limit':2})['scanned']==2
            call('POST',base+'/memory-maintenance',reader,expected=403,json=action)
            call('GET','/api/v1/projects/'+projects[1]['id']+'/memory-maintenance',agent,expected=404)
            task=rpc('task_create',{'title':'Memory acceptance handoff','status':'ready','next_step':'Read the checkpoint'})
            run=rpc('run_start',{'harness':'acceptance','task':task['key']})
            rpc('checkpoint_create',{'task':task['key'],'run_id':run['id'],'sequence':1,'current_goal':'Verify fresh session','next_action':'Read current knowledge'})
            packet=rpc('context_packet_get',{'focus_task':task['key'],'max_chars':4000})
            assert packet['active_work']['focus']['key']==task['key']
            rpc('run_finish',{'run_id':run['id'],'status':'completed'})
            call('DELETE','/api/v1/auth/tokens/'+tokens[1]['id'],expected=204)
            call('GET',base+'/memory-maintenance',reader,expected=401)
            print('PASS: rc54/schema45, health/assets, lifecycle, cold/expiry, bounded reads, fragment review, idempotency, MCP, handoff and denied/cross-project/revoked auth.')
        finally:
            for token in tokens:
                http.delete('/api/v1/auth/tokens/'+token['id'],headers=owner)
            for project in projects:
                http.patch('/api/v1/projects/'+project['id'],headers=owner,json={'status':'archived','change_reason':'Synthetic acceptance complete'})


if __name__=='__main__':
    main()
