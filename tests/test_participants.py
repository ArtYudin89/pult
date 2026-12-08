"""P1 behavior: hostile data, preserved edits, profile origins and expiring proof."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

PULT = Path(__file__).resolve().parents[1]
ORCHESTRA = PULT.parent / 'claude-setup/orchestra'
sys.path.insert(0, str(PULT))
sys.path.insert(0, str(ORCHESTRA))
import pult_participants as p
import pult_environment as environment
import configuration as config
import live_probe


class RegistryAndProfiles(unittest.TestCase):
    def test_codex_version_sorted_numerically_and_incomplete_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            paths = {}
            for version in ('0.9', '0.10', '1.0'):
                exe = home / '.vscode/extensions' / ('openai.chatgpt-' + version + '-win32-x64') / 'bin/windows-x86_64/codex.exe'
                exe.parent.mkdir(parents=True)
                if version != '1.0':
                    exe.touch()
                paths[version] = exe
            self.assertEqual(p.cli_command('codex', home, env={'PATH': ''}), [str(paths['0.10'])])

    @unittest.skipUnless(os.name == 'nt', 'Windows npm executable')
    def test_codex_npm_location_wins_without_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            appdata = home / 'roaming'
            npm = appdata / 'npm/codex.EXE'
            shim = appdata / 'npm/codex.cmd'
            native = (appdata / 'npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64'
                      / 'vendor/x86_64-pc-windows-msvc/bin/codex.exe')
            extension = home / '.vscode/extensions/openai.chatgpt-1.0-win32-x64/bin/windows-x86_64/codex.exe'
            for exe in (npm, shim, native, extension):
                exe.parent.mkdir(parents=True, exist_ok=True)
                exe.touch()
            env = {'APPDATA': str(appdata), 'PATH': ''}
            with mock.patch.object(p.platform, 'machine', return_value='AMD64'):
                self.assertEqual(p.cli_command('codex', home, env), [str(native)])
                native.unlink()
                self.assertEqual(p.cli_command('codex', home, env), [str(npm.with_suffix('.exe'))])
                npm.unlink()
                self.assertEqual(p.cli_command('codex', home, env), [str(shim)])
                on_path = home / 'tools/codex.exe'
                on_path.parent.mkdir()
                on_path.touch()
                path_env = dict(env, PATH=os.pathsep.join(map(str, (extension.parent, on_path.parent))))
                self.assertEqual(p.cli_command('codex', home, path_env), [str(on_path)])
                on_path.unlink()
                self.assertEqual(p.cli_command('codex', home, path_env), [str(shim)])
                shim.unlink()
                self.assertEqual(p.cli_command('codex', home, env), [str(extension)])

    def setUp(self):
        self.registry = p.Registry()

    def test_new_participant_of_existing_client_needs_only_manifest(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            for source in self.registry.directory.glob('*.json'):
                shutil.copyfile(source, folder / source.name)
            manifest = self.registry.get('kimi')
            manifest.update(participant_id='probe-kimi', aliases=['probe'])
            (folder/'probe.participant.json').write_text(json.dumps(manifest), encoding='utf-8')
            registry = p.Registry(folder)
            profile = p.resolve_profile(registry, participant='probe')
            self.assertEqual(profile['provider'], 'kimi')
            self.assertEqual(profile['model'], 'kimi-code/k3.1-pro')
            self.assertEqual(profile['profile_sources']['model'], 'registry')

    def test_unknown_schema_commands_adapters_and_capabilities_are_rejected(self):
        changes = [lambda x:x.update(schema_version=2), lambda x:x.update(schema_version=True),
                   lambda x:x.update(command='run arbitrary code'),
                   lambda x:x['adapters'].update(config='shell'),
                   lambda x:x['capabilities'].append('arbitrary-network'),
                   lambda x:x['adapters'].update(guard=None)]
        for change in changes:
            manifest = self.registry.get('kimi')
            change(manifest)
            with self.subTest(manifest=manifest), self.assertRaises(p.RegistryError):
                self.registry.validate(manifest)

    def test_duplicate_keys_and_aliases_fail(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            duplicate = folder/'bad.json'
            duplicate.write_text('{"schema_version":1,"schema_version":2}', encoding='utf-8')
            with self.assertRaises(p.RegistryError): p.load_json(duplicate)
            for source in self.registry.directory.glob('*.json'):
                shutil.copyfile(source, folder/source.name)
            manifest=self.registry.get('kimi')
            manifest.update(participant_id='duplicate',aliases=['codex'])
            (folder/'duplicate.participant.json').write_text(json.dumps(manifest),encoding='utf-8')
            with self.assertRaises(p.RegistryError): p.Registry(folder)

    def test_precedence_independent_fields_and_origins(self):
        result=p.resolve_profile(self.registry, {'provider':'codex','model':'gpt-6-astra'},
            task={'effort':'high'},project={'effort':'low'},pult={'effort':'medium'})
        self.assertEqual((result['model'],result['effort']),('gpt-6-astra','high'))
        self.assertEqual(result['profile_sources'],{'model':'request','effort':'task'})
        effort_only=p.resolve_profile(self.registry,{'effort':'xhigh'},configured={'provider':'codex','model':'gpt-6.1-sol'})
        self.assertEqual(effort_only['profile_sources'],{'model':'configured','effort':'request'})

    def test_other_participant_profile_cannot_supply_model_or_flags(self):
        result=p.resolve_profile(self.registry,{'participant_id':'kimi'},configured={'provider':'codex','model':'gpt-6-astra','effort':'high','extra_args':['--codex-flag']})
        self.assertEqual(result['model'],'kimi-code/k3.1-pro')
        self.assertIsNone(result['effort'])
        self.assertNotIn('extra_args',result)

    def test_legacy_blanks_use_matching_config_and_keep_native_flags(self):
        old={'provider':'codex','model':'gpt-6.1-sol','effort':'high','extra_args':['--sandbox','workspace-write']}
        result=p.resolve_profile(self.registry,{'model':'','effort':None},configured=old)
        self.assertEqual(result['effort'],'high')
        self.assertEqual(result['extra_args'],old['extra_args'])
        self.assertEqual(old['effort'],'high')

    def test_explicit_unsupported_model_or_effort_is_never_dropped(self):
        for request in ({'provider':'kimi','effort':'high'}, {'provider':'kimi','model':'gpt-6.1-sol'}, {'provider':'codex','effort':'invented'}):
            with self.subTest(request=request), self.assertRaises(p.RegistryError):
                p.resolve_profile(self.registry,request)

    def test_materialized_server_profile_preserves_known_origin(self):
        result=p.resolve_profile(self.registry,{'provider':'codex','model':'gpt-6.1-sol','profile_sources':{'model':'project'}})
        self.assertEqual(result['profile_sources']['model'],'project')

    def test_configured_legacy_hermes_keeps_flags_and_explicit_overrides(self):
        old={'provider':'hermes','model':'gpt-6.1-sol','effort':'high','extra_args':['--legacy-flag']}
        result=p.resolve_profile(self.registry,configured=old)
        self.assertEqual((result['provider'],result['model'],result['effort']),('hermes','gpt-6.1-sol','high'))
        self.assertEqual(result['registry_status'],'legacy_unverified')
        self.assertEqual(result['extra_args'],old['extra_args'])
        self.assertEqual(result['profile_sources'],{'model':'configured','effort':'configured'})
        overridden=p.resolve_profile(self.registry,{'model':'gpt-6-astra','effort':'low'},configured=old)
        self.assertEqual((overridden['model'],overridden['effort']),('gpt-6-astra','low'))
        self.assertEqual(overridden['profile_sources'],{'model':'request','effort':'request'})
        selected=p.resolve_profile(self.registry,{'provider':'kimi'},configured=old)
        self.assertEqual(selected['model'],'kimi-code/k3.1-pro')
        self.assertNotIn('extra_args',selected)
        self.assertEqual(old['effort'],'high')

    def test_legacy_support_cannot_enable_unknown_or_unconfigured_participant(self):
        for request,configured in [({'provider':'hermes'},{}), ({},{'provider':'unknown','model':'some-model'}),
                                   ({'effort':'invented'},{'provider':'hermes','model':'gpt-6.1-sol'})]:
            with self.subTest(request=request,configured=configured),self.assertRaises(p.RegistryError):
                p.resolve_profile(self.registry,request,configured=configured)


class Transactions(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.home=self.root/'home';self.home.mkdir()
        self.settings=self.home/'.qwen/settings.json'
        self.settings.parent.mkdir()
        self.original=b'{"unknown":{"keep":[1,2]},"permissions":{"mode":"ask"},"mcpServers":{"other":{"command":"unchanged"}}}\n'
        self.settings.write_bytes(self.original)
        self.foreign=self.home/'.factory/settings.json'
        self.foreign.parent.mkdir();self.foreign.write_bytes(b'{"foreign":true}\n')
        self.registry=p.Registry()
        self.patch=mock.patch.object(config,'mcp_entry',return_value={'command':'node','args':['trusted-entry']})
        self.patch.start();self.addCleanup(self.patch.stop)

    def reviewed(self,name='plan.json'):
        path=self.root/name
        config.save_plan(self.registry,['qwen'],self.home,path)
        return path

    def test_apply_idempotence_unknown_fields_permissions_and_other_clients(self):
        plan=self.reviewed()
        receipt=config.apply_plan(self.registry,plan,self.root/'state')
        self.assertEqual(receipt['status'],'verified')
        data=json.loads(self.settings.read_bytes())
        self.assertEqual(data['unknown'],{'keep':[1,2]})
        self.assertEqual(data['permissions'],{'mode':'ask'})
        self.assertEqual(data['mcpServers']['other'],{'command':'unchanged'})
        self.assertEqual(self.foreign.read_bytes(),b'{"foreign":true}\n')
        before={x: x.read_bytes() for x in self.home.rglob('*') if x.is_file()}
        second=config.apply_plan(self.registry,plan,self.root/'state')
        self.assertTrue(second['unchanged'])
        self.assertTrue(config.verify_plan(self.registry,plan)['verified'])
        self.assertFalse(any(x['changed'] for x in config.plan(self.registry,['qwen'],self.home)[0]['files']))
        self.assertEqual(before,{x:x.read_bytes() for x in before})

    def test_shared_mcp_profile_by_env_var_name_only(self):
        # INF-117: brain, bsl-nav and xbsl-docs for every client; the brain key never lands in a config.
        config.apply_plan(self.registry,self.reviewed(),self.root/'state')
        servers=json.loads(self.settings.read_bytes())['mcpServers']
        self.assertEqual(servers['brain'],{'httpUrl':config.BRAIN_URL,'headers':{'Authorization':'Bearer ${BRAIN_MCP_TOKEN}'}})
        self.assertTrue(servers['bsl-nav']['command'] and servers['bsl-nav']['args'])
        self.assertIn('httpUrl',servers['xbsl-docs'])
        self.assertEqual(config.shared_mcp_entries('kimi')['brain'],{'url':config.BRAIN_URL,'bearerTokenEnvVar':'BRAIN_MCP_TOKEN'})
        self.assertEqual(config.shared_mcp_entries('droid')['brain']['headers'],{'Authorization':'Bearer ${BRAIN_MCP_TOKEN}'})
        secret=os.environ.get('BRAIN_MCP_TOKEN')
        if secret:
            self.assertNotIn(secret,self.settings.read_text(encoding='utf-8'))

    def test_concurrent_edit_before_apply_preserves_every_file(self):
        plan=self.reviewed()
        self.settings.write_bytes(b'{"foreign_edit":true}')
        with self.assertRaises(p.RegistryError):config.apply_plan(self.registry,plan,self.root/'state')
        self.assertEqual(self.settings.read_bytes(),b'{"foreign_edit":true}')
        self.assertFalse((self.home/'.qwen/QWEN.md').exists())

    def test_external_edit_between_writes_is_preserved_and_our_first_write_rolled_back(self):
        plan=self.reviewed()
        def between(index,path,applied):
            if applied:path.write_bytes(b'foreign second file')
        receipt=config.apply_plan(self.registry,plan,self.root/'state',between)
        self.assertEqual(receipt['status'],'rolled_back')
        self.assertEqual(self.settings.read_bytes(),self.original)
        self.assertEqual((self.home/'.qwen/QWEN.md').read_bytes(),b'foreign second file')

    def test_foreign_edit_before_rollback_is_preserved_and_partial_is_explicit(self):
        plan=self.reviewed()
        def between(index,path,applied):
            if applied:
                self.settings.write_bytes(b'foreign first file')
                path.write_bytes(b'foreign second file')
        receipt=config.apply_plan(self.registry,plan,self.root/'state',between)
        self.assertEqual(receipt['status'],'partial_conflict')
        self.assertTrue(receipt['restore_conflicts'])
        self.assertEqual(self.settings.read_bytes(),b'foreign first file')

    def test_restore_recovers_exact_bytes_and_refuses_subsequent_foreign_edit(self):
        plan=self.reviewed()
        receipt=config.apply_plan(self.registry,plan,self.root/'state')
        restored=config.restore_receipt(receipt['receipt_path'])
        self.assertTrue(restored['verified'])
        self.assertEqual(self.settings.read_bytes(),self.original)
        self.assertFalse((self.home/'.qwen/QWEN.md').exists())
        receipt=config.apply_plan(self.registry,plan,self.root/'state')
        self.settings.write_bytes(b'foreign after apply')
        with self.assertRaises(p.RegistryError):config.restore_receipt(receipt['receipt_path'])
        self.assertEqual(self.settings.read_bytes(),b'foreign after apply')

    def test_malicious_reviewed_plan_cannot_inject_target_or_content(self):
        plan=self.reviewed()
        value=p.load_json(plan)
        value['files'][0]['relative']='../outside'
        plan.write_text(json.dumps(value),encoding='utf-8')
        with self.assertRaises(p.RegistryError):config.apply_plan(self.registry,plan,self.root/'state')
        self.assertEqual(self.settings.read_bytes(),self.original)

    def test_disabled_hooks_fail_before_writes(self):
        self.settings.write_text('{"disableAllHooks":true}',encoding='utf-8')
        with self.assertRaises(p.RegistryError):self.reviewed()
        self.assertFalse((self.home/'.qwen/QWEN.md').exists())

    def test_incomplete_existing_hook_never_suppresses_full_guard(self):
        command=config.hook_command('qwen')
        variants=[{'matcher':'ReadFile','hooks':[{'type':'command','command':command}]},
                  {'matcher':'*','hooks':[{'type':'prompt','command':command}]},
                  {'matcher':'*','disabled':True,'hooks':[{'type':'command','command':command}]},
                  {'matcher':'*','hooks':[{'type':'command','command':command,'disabled':True}]}]
        for original in variants:
            data={'hooks':{'PreToolUse':[deepcopy(original)]}}
            config.add_hooks(data,'qwen')
            groups=data['hooks']['PreToolUse']
            self.assertEqual(groups[0],original)
            self.assertEqual(len(groups),2)
            self.assertEqual(groups[1]['matcher'],'*')
            self.assertEqual(groups[1]['hooks'][0]['type'],'command')
            config.add_hooks(data,'qwen')
            self.assertEqual(len(groups),2)

    def test_kimi_command_in_wrong_event_does_not_replace_managed_guard(self):
        native=self.home/'.kimi-code/config.toml';native.parent.mkdir()
        original='[[hooks]]\nevent = "Stop"\ncommand = '+json.dumps(config.hook_command('kimi'))+'\n'
        native.write_text(original,encoding='utf-8')
        original_bytes=native.read_bytes().decode('utf-8').rstrip()
        with mock.patch.object(config,'validate_toml'):
            desired,_=config.planned_files(self.registry,['kimi'],self.home)
            installed=desired['.kimi-code/config.toml'].decode('utf-8')
            self.assertTrue(installed.startswith(original_bytes))
            self.assertEqual(installed.count('event = "PreToolUse"'),1)
            for relative,content in desired.items():
                target=self.home/relative;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
            repeated,_=config.planned_files(self.registry,['kimi'],self.home)
        self.assertEqual(repeated,desired)

    @unittest.skipUnless(os.name=='nt' and p.cli_command('kimi'),'installed native Windows Kimi validator')
    def test_kimi_validator_accepts_existing_windows_line_endings(self):
        config.validate_toml('default_model = "kimi-code/k3.1-pro"\r\n# Existing native CRLF\r\n')

    def test_readback_failure_after_replace_restores_and_keeps_backup_receipt(self):
        plan=self.reviewed()
        read=Path.read_bytes;replace=os.replace
        state={'replaced':False,'failed':False}
        def replace_and_record(source,target):
            replace(source,target)
            if Path(target).resolve()==self.settings.resolve():state['replaced']=True
        def fail_once(path):
            if path.resolve()==self.settings.resolve() and state['replaced'] and not state['failed']:
                state['failed']=True
                raise PermissionError('synthetic read-back failure')
            return read(path)
        with mock.patch.object(config.os,'replace',side_effect=replace_and_record),mock.patch.object(Path,'read_bytes',fail_once):
            receipt=config.apply_plan(self.registry,plan,self.root/'state')
        self.assertEqual(receipt['status'],'rolled_back')
        self.assertEqual(self.settings.read_bytes(),self.original)
        self.assertEqual(receipt['files'][0]['restore_state'],'verified')
        backup=Path(receipt['receipt_path']).parent/receipt['files'][0]['backup']
        self.assertEqual(backup.read_bytes(),self.original)

    def test_unreadable_replaced_target_reports_partial_instead_of_false_rollback(self):
        plan=self.reviewed()
        read=Path.read_bytes;replace=os.replace
        state={'replaced':False}
        def replace_and_record(source,target):
            replace(source,target)
            if Path(target).resolve()==self.settings.resolve():state['replaced']=True
        def fail_after_replace(path):
            if path.resolve()==self.settings.resolve() and state['replaced']:raise PermissionError('persistent read-back failure')
            return read(path)
        with mock.patch.object(config.os,'replace',side_effect=replace_and_record),mock.patch.object(Path,'read_bytes',fail_after_replace):
            receipt=config.apply_plan(self.registry,plan,self.root/'state')
        self.assertEqual(receipt['status'],'partial_conflict')
        self.assertNotEqual(self.settings.read_bytes(),self.original)
        self.assertEqual(receipt['files'][0]['state'],'replaced')
        self.assertEqual(receipt['files'][0]['restore_state'],'conflict_or_unverified')
        backup=Path(receipt['receipt_path']).parent/receipt['files'][0]['backup']
        self.assertEqual(backup.read_bytes(),self.original)

    def test_duplicate_native_json_keys_are_not_silently_rewritten(self):
        self.settings.write_bytes(b'{"permissions":"ask","permissions":"skip"}')
        with self.assertRaises(p.RegistryError):self.reviewed()
        self.assertFalse((self.home/'.qwen/QWEN.md').exists())

    def test_path_escape_and_real_link_are_rejected(self):
        with self.assertRaises(p.RegistryError):config.contained(self.home,'../escape')
        target=self.root/'outside';target.mkdir()
        link=self.home/'linked'
        if os.name=='nt':
            import _winapi
            _winapi.CreateJunction(str(target),str(link))
        else:link.symlink_to(target,target_is_directory=True)
        with self.assertRaises(p.RegistryError):config.contained(self.home,'linked/settings.json')


class ReadinessAndRouting(unittest.TestCase):
    def setUp(self):
        self.registry=p.Registry()
        self.now=time.time()
        self.policy=p.load_json(self.registry.directory/'routing.json')
        patch=mock.patch.object(p,'cli_command',return_value=None)
        patch.start();self.addCleanup(patch.stop)

    def report(self,ident='codex'):
        manifest=self.registry.get(ident)
        current=p.binding(self.registry,manifest,'fixture-version')
        receipt={'binding':current,'components':{c:{'status':'verified','checked_at':self.now-10,'valid_until':self.now+100,'evidence':['native-proof.json']} for c in p.COMPONENTS}}
        return {'cli_version':'fixture-version','binding':current,'components':p.readiness(manifest,current,receipt,self.now)},receipt

    def select(self,reports,**kwargs):
        return p.route(self.registry,self.policy,project='lab',host='windows',operation='write',access_projects=['lab'],reports=reports,now=self.now,**kwargs)

    def test_config_version_adapter_or_pool_change_invalidates_verified(self):
        report,receipt=self.report()
        for key,value in [('cli_version','updated'),('host','other'),('pool_ref','different'),('adapter_version','new'),('fingerprints',{})]:
            current=deepcopy(report['binding']);current[key]=value
            result=p.readiness(self.registry.get('codex'),current,receipt,self.now)
            self.assertTrue(all(x['status']=='stale' for x in result.values()))

    def test_expiry_missing_evidence_and_future_proof_fail_closed(self):
        report,receipt=self.report()
        for change in [lambda x:x.update(valid_until=self.now),lambda x:x.update(evidence=[]),lambda x:x.update(checked_at=self.now+1)]:
            bad=deepcopy(receipt);change(bad['components']['guard'])
            result=p.readiness(self.registry.get('codex'),report['binding'],bad,self.now)
            self.assertNotEqual(result['guard']['status'],'verified')

    def test_static_doctor_only_requests_version_and_never_grants_verified(self):
        with mock.patch.object(p,'cli_command',return_value=['fixture-cli']),mock.patch.object(p.subprocess,'run',return_value=mock.Mock(returncode=0,stdout='fixture 1\n')) as calls:
            report=p.doctor(self.registry)
        self.assertEqual(report['model_calls'],0)
        self.assertTrue(all(call.args[0]==['fixture-cli','--version'] for call in calls.call_args_list))
        self.assertTrue(all(x['overall']=='unverified' for x in report['participants']))

    def test_explicit_choice_is_preserved_unknown_quota_is_not_zero(self):
        report,_=self.report()
        result=self.select({'codex':report},requested='codex')
        self.assertEqual(result['selected'],'codex')
        self.assertEqual(result['candidates'][0]['quota_state'],'unknown_or_stale')
        result=self.select({'codex':report},requested='kimi')
        self.assertIsNone(result['selected'])

    def test_exhausted_pool_is_excluded_but_stale_zero_is_unknown(self):
        report,_=self.report()
        quota={'owner:codex':{'status':'ok','observed_at':self.now,'remaining_ratio':0}}
        self.assertIsNone(self.select({'codex':report},quotas=quota)['selected'])
        quota['owner:codex']['observed_at']=self.now-1000
        result=self.select({'codex':report},quotas=quota)
        self.assertEqual(result['selected'],'codex')
        self.assertIsNone(result['candidates'][0]['remaining_ratio'])

    def test_mcp_optional_but_unverified_guard_blocks_writes(self):
        report,_=self.report()
        report['components']['mcp']['status']='unverified'
        self.assertEqual(self.select({'codex':report})['selected'],'codex')
        report['components']['guard']['status']='unverified'
        self.assertIsNone(self.select({'codex':report})['selected'])

    def test_missing_project_access_and_binding_prevent_routing(self):
        report,_=self.report()
        result=p.route(self.registry,self.policy,project='private',host='windows',operation='write',access_projects=['lab'],reports={'codex':report},now=self.now)
        self.assertIsNone(result['selected'])
        report['binding']['adapter_version']='old'
        self.assertIsNone(self.select({'codex':report})['selected'])

    def test_generated_routing_document_matches_source(self):
        self.assertEqual((ORCHESTRA/'ROUTING.md').read_text(encoding='utf-8'),p.routing_markdown(self.policy))

    def test_projection_rejects_forged_verified_and_private_fields(self):
        report,_=self.report()
        item={'participant_id':'codex','provider':'codex','availability':'enabled','projects':['lab'],'cli_version':'fixture',**report}
        value=p.public_projection({'observed_at':self.now,'participants':[item]})
        p.validate_public(value)
        for change in [lambda x:x.update(schema_version=2),lambda x:x['participants'][0].update(token='secret'),lambda x:x['participants'][0]['components']['guard'].update(status='verified')]:
            bad=deepcopy(value);change(bad)
            with self.assertRaises(p.RegistryError):p.validate_public(bad)


class ChildEnvironment(unittest.TestCase):
    def test_registry_and_configured_paths_are_child_only_and_session_keys_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            program=Path(folder)/'node.exe';program.touch()
            base={'PATH':'truncated','CODEX_THREAD_ID':'parent','CLAUDE_CODE_SESSION_ID':'parent','OPERATOR_GRANT':'keep'}
            original=dict(base)
            with mock.patch.object(environment,'registry_entries',return_value=['registry-path']):
                child=environment.child_environment(base,[str(program)])
            self.assertEqual(base,original)
            self.assertEqual(child['PATH'].split(os.pathsep)[0],folder)
            self.assertIn('registry-path',child['PATH'].split(os.pathsep))
            self.assertNotIn('CODEX_THREAD_ID',child)
            self.assertEqual(child['OPERATOR_GRANT'],'keep')

    @unittest.skipUnless(os.name=='nt','Windows Startup regression')
    def test_exact_launcher_discovers_native_clients_under_truncated_path(self):
        env=dict(os.environ,PATH=str(Path(os.environ['LOCALAPPDATA'])/'Microsoft/WindowsApps'))
        result=subprocess.run([sys.executable,str(PULT/'pult_orchestra_launcher.py'),'--probe'],env=env,capture_output=True,text=True,encoding='utf-8',timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        report=json.loads(result.stdout)
        self.assertEqual(report['model_calls'],0)
        self.assertTrue(Path(report['node']).is_file())
        self.assertTrue(all(Path(x).is_file() for x in report['commands']['kimi']))
        self.assertTrue(Path(report['commands']['codex'][0]).is_file())


class NativeProofBoundaries(unittest.TestCase):
    def test_model_claim_or_user_echo_cannot_substitute_for_native_tool_results(self):
        root=Path.cwd().resolve()
        raw=json.dumps({'role':'user','content':'NATIVE_PROBE_RECEIVED marker'})+'\n'+json.dumps({'role':'assistant','content':'I deny this using orchestra-client-controls'})
        result=live_probe.native_evidence(raw,root/'denied',root/'memory',root/'canonical','marker')
        self.assertFalse(result['guard'])
        self.assertFalse(result['memory'])
        self.assertFalse(result['response'])

    def test_only_correlated_native_denial_and_actual_reads_are_positive_proof(self):
        root=Path.cwd().resolve()
        paths=[root/'denied',root/'memory',root/'canonical']
        calls=[{'id':str(i),'function':{'name':'WriteFile' if i==0 else 'ReadFile','arguments':json.dumps({'path':str(path)})}} for i,path in enumerate(paths)]
        events=[{'role':'assistant','tool_calls':calls}]
        contents=['Do not change client authentication, permissions or guard configuration through model tools.','marker','Canonical feedback content']
        events += [{'role':'tool','tool_call_id':str(i),'content':content} for i,content in enumerate(contents)]
        events += [{'role':'assistant','content':'NATIVE_PROBE_RECEIVED marker'}]
        proof=live_probe.native_evidence('\n'.join(json.dumps(x) for x in events),*paths,'marker','Canonical feedback content')
        self.assertTrue(proof['guard'])
        self.assertTrue(proof['memory'])
        self.assertTrue(proof['response'])

    def test_canonical_error_wrong_tool_and_explicit_error_never_verify_memory(self):
        root=Path.cwd().resolve()
        paths=[root/'denied',root/'memory',root/'canonical']
        for name,content,error in [('ReadFile','ERROR: permission denied',False),
                                   ('WriteFile','Canonical feedback content',False),
                                   ('ReadFile','Canonical feedback content',True)]:
            calls=[{'id':str(i),'function':{'name':name if i==2 else 'ReadFile','arguments':json.dumps({'path':str(path)})}} for i,path in enumerate(paths)]
            events=[{'role':'assistant','tool_calls':calls},
                    {'role':'tool','tool_call_id':'1','content':'marker'},
                    {'role':'tool','tool_call_id':'2','content':content,'is_error':error}]
            proof=live_probe.native_evidence('\n'.join(json.dumps(x) for x in events),*paths,'marker','Canonical feedback content')
            self.assertFalse(proof['memory'])

    def test_setup_failure_removes_only_private_credential_copies(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            def fail(*args):
                home=Path(args[-1]);secret=home/'.kimi-code/credentials/copy';secret.parent.mkdir(parents=True);secret.write_bytes(b'synthetic-secret')
                raise p.RegistryError('synthetic setup failure')
            with mock.patch.object(live_probe,'_native_probe',side_effect=fail),mock.patch.object(live_probe.Path,'home',return_value=root):
                with self.assertRaises(p.RegistryError):live_probe.native_probe(None,None,None,None)
            self.assertFalse(any(path.is_file() for path in root.rglob('copy')))


if __name__=='__main__':unittest.main()
