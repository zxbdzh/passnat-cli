import copy
import http.client
import io
import json
import os
import socket
import ssl
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from passnat import failover as fo, shared
from passnat.cli import main
from passnat.core import Failure, load_state, mutation_lock, save_state


def candidate(number, **overrides):
    return dict(dict(nodeID=number, name=f'node-{number}', status=1, plan_level='Pro',
                     net_type='三线BGP', tun_max=100, online_count=70), **overrides)


class Platform:
    def __init__(self):
        self.posts = []
        self.commit = True
        self.timeout = False
        self.detail = dict(name='dev', tunnel_id='T', status=1, proxy_info=[], node_info=dict(
            node_id=40, name='node-40', remote_ip='8.8.8.8', remote_host='n40.ae86.me', status=3))
        self.groups = [dict(area_id=1, node_detail=[candidate(40, status=3), candidate(41, online_count=0)]),
                       dict(area_id=2, node_detail=[candidate(30), candidate(31, online_count=92)])]

    def tunnel(self, tid):
        assert tid == 'T'
        return copy.deepcopy(self.detail)

    def request(self, path, method='GET', data=None):
        if path == '/user/node/able' and method == 'GET':
            return copy.deepcopy(self.groups)
        if path != '/user/tunnel/trans' or method != 'POST':
            raise AssertionError((method, path))
        self.posts.append(data)
        if self.commit:
            self.switch()
        if self.timeout:
            raise Failure('network_error', 'unknown response')

    def switch(self):
        self.detail.update(status=2, node_info=dict(node_id=30, name='node-30', remote_ip='1.1.1.1',
                                                    remote_host='n30.ae86.me', status=1))
        self.detail['proxy_info'].reverse()
        for row in self.detail['proxy_info']:
            row.update(id=row['id'] + 100, proxy_name='new-' + row['proxy_name'], status=2)

    def config(self, tid):
        return f'serverAddr = "{self.detail["node_info"]["remote_host"]}"\nserverPort = 7000\n' + ''.join(
            f'[[proxies]]\nname = "{row["proxy_name"]}"\ntype = "https"\nlocalIP = "127.0.0.1"\n'
            f'localPort = 18446\ncustomDomains = ["{row["domain"]}"]\n' for row in self.detail['proxy_info'])


class FailoverTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, PASSNAT_HOME=self.home))
        self.api = Platform()
        self.node = self.api.detail['node_info']
        self.state = dict(name='dev', tunnel_id='T', tunnel_name='dev', tls_port=18446, admin_port=54010,
                          sites={}, frpc='frpc', caddy='caddy', frpc_admin_password='private-example')
        self.add_mapping('a', 1)
        self.add_mapping('b', 2)
        save_state('dev', self.state, 'shared-')
        save_state('dev', dict(name='dev', status='active', tunnel_id='T', node_id=40), 'create-')
        self.caddy, self.frpc = shared.config_paths('dev')
        self.caddy.write_text('unchanged', encoding='utf-8')
        self.frpc.write_text(self.managed_config(), encoding='utf-8')
        self.factory = self.enterContext(patch('passnat.failover.Client', return_value=self.api))
        self.checked = self.enterContext(patch('passnat.shared.checked'))
        self.start = self.enterContext(patch('passnat.shared.start_child'))
        self.start.return_value.poll.return_value = None
        self.local = self.enterContext(patch('passnat.failover.check_local_client'))
        self.probe = self.enterContext(patch('passnat.failover.connection', return_value='unreachable'))
        self.check_candidate = self.enterContext(patch('passnat.failover.candidate_reachable', return_value=True))
        self.clock = self.enterContext(patch('passnat.failover.time.monotonic', return_value=0))
        self.watch = fo.Monitor('dev', self.api)

    def managed_config(self):
        names = {row['proxy_name'] for row in self.api.detail['proxy_info']}
        return shared.frpc_config(self.api, self.state, names)

    def add_mapping(self, name, number, site=True):
        domain = name + '.example.com'
        spec = dict(local_ip='127.0.0.1', local_port=18446, remote_port=443, protocol='https',
                    remark='pn:' + name, sub_domain=name, domain_id=3)
        self.api.detail['proxy_info'].append(dict(spec, id=number, proxy_name=name, domain=domain,
                                                  status=1, is_system_domain=True, force_https=False))
        save_state(name, dict(status='active', tunnel_id='T', port_id=number, proxy_name=name, spec=spec, before_ids=[]))
        if site:
            self.state['sites'][name] = dict(domain=domain, status='active', port_name=name, upstream_port=8001)

    def cli(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out):
            actual = main(['shared', 'failover', 'dev', *args])
        self.assertEqual(code, actual, out.getvalue())
        self.assertNotIn('private-example', out.getvalue())
        result = json.loads(out.getvalue())
        return result['error' if code else 'data']

    def enable(self):
        self.cli('--enable', '--exclusive', '--apply')

    def sample(self, t):
        self.clock.return_value = t
        return self.watch.poll()

    def confirm(self):
        self.enable()
        for t in (0, 30, 60, 90, 119):
            self.assertEqual(self.sample(t), 'confirming_failure')
        self.assertEqual(self.api.posts, [])
        return self.sample(120)

    def test_explicit_local_policy_no_credentials_for_query_or_disable(self):
        self.assertFalse(self.cli()['enabled'])
        self.assertEqual(self.cli('--enable', '--apply', code=3)['code'], 'exclusive_required')
        self.assertEqual(self.cli('--apply', code=3)['code'], 'invalid_arguments')
        self.factory.assert_not_called()
        self.assertTrue(self.cli('--enable', '--exclusive')['dry_run'])
        self.assertFalse(self.cli()['enabled'])
        self.enable()
        self.assertFalse(self.cli()['monitoring'])
        with patch('socket.gethostname', return_value='not-this-device'):
            self.assertEqual(self.sample(0), 'device_mismatch')
        self.factory.reset_mock()
        self.cli('--disable')
        self.assertTrue(self.cli()['enabled'])
        self.cli('--disable', '--apply')
        self.assertEqual(self.sample(0), 'disabled')
        self.factory.assert_not_called()
        self.assertFalse(self.api.posts)

    def test_stale_online_switches_once_rebinds_all_ports_and_keeps_caddy(self):
        for i in range(3, 21):
            self.add_mapping('app' + str(i), i)
        save_state('dev', self.state, 'shared-')
        self.frpc.write_text(self.managed_config(), encoding='utf-8')
        original = self.frpc.read_bytes()
        self.assertEqual(self.confirm(), 'connecting')
        self.assertEqual(self.api.posts, [dict(tun_id='T', node_id=30)])
        self.assertEqual(load_state('dev', 'create-')['node_id'], 30)
        self.assertEqual(len(shared.owned_records(self.api.detail)), 20)
        self.assertEqual(load_state('a')['port_id'], 101)
        self.assertEqual(load_state('b')['proxy_name'], 'new-b')
        self.assertIn('n30.ae86.me', self.frpc.read_text('utf-8'))
        self.assertEqual(Path(str(self.frpc) + '.previous').read_bytes(), original)
        self.assertEqual(self.caddy.read_text('utf-8'), 'unchanged')
        self.checked.assert_called_once()
        self.start.assert_called_once()
        self.assertEqual(self.cli()['last_change']['stage'], 'recovering')

    def test_first_mapping_may_be_separate_from_the_sites(self):
        self.add_mapping('base', 3, site=False)
        rec = load_state('dev', 'create-')
        save_state('dev', dict(rec, port_name='base', spec=load_state('base')['spec']), 'create-')
        self.frpc.write_text(self.managed_config(), encoding='utf-8')
        self.assertEqual(self.confirm(), 'connecting')
        self.assertEqual(load_state('base')['port_id'], 103)

    def test_recovery_or_interrupted_observation_restarts_timer(self):
        self.enable()
        for t in (0, 30, 60, 90):
            self.sample(t)
        self.probe.return_value = 'reachable'
        self.sample(120)
        self.probe.return_value = 'unreachable'
        self.sample(150)
        self.sample(270)
        self.sample(300)
        self.probe.side_effect = TimeoutError()
        self.assertEqual(self.sample(330), 'check_failed')
        self.probe.side_effect = None
        for t in (360, 390, 420):
            self.sample(t)
        self.node['status'] = 1
        for t in range(450, 601, 30):
            self.sample(t)
        self.assertFalse(self.api.posts)
        self.start.assert_not_called()

    def test_owned_client_reconnects_and_only_that_child_is_stopped(self):
        self.enable()
        self.node['status'] = 1
        self.api.detail['status'] = 2
        child = Mock()
        child.poll.return_value = None
        self.start.side_effect = [child, self.start.return_value]
        self.assertEqual(self.sample(0), 'connecting')
        self.assertFalse(self.api.posts)
        self.api.detail['status'] = 1
        self.node['status'] = 3
        for t in range(30, 151, 30):
            result = self.sample(t)
        self.assertEqual(result, 'connecting')
        child.terminate.assert_called_once()
        self.assertEqual(self.start.call_count, 2)

    def test_conflict_or_lost_ownership_never_submits(self):
        self.enable()
        for t in range(0, 120, 30):
            self.sample(t)
        with mutation_lock():
            self.assertEqual(self.sample(120), 'operation_in_progress')
        self.local.side_effect = Failure('process_conflict', 'busy')
        self.assertEqual(self.sample(150), 'process_conflict')
        self.local.side_effect = None
        self.api.detail['proxy_info'][0]['domain'] = 'a.other.example.com'
        for t in range(180, 301, 30):
            result = self.sample(t)
        self.assertEqual(result, 'ownership_conflict')
        self.assertFalse(self.api.posts)

    def test_region_name_without_numeric_id_still_prefers_other_region(self):
        for group, area in zip(self.api.groups, ('浙江宁波', '江苏宿迁')):
            del group['area_id']
            group['area'] = area
        self.assertEqual(fo.choose_node(self.api, self.node)['node_id'], 30)

    def test_no_wrong_plan_or_full_nodes_and_no_unknown_source(self):
        self.api.groups[1]['node_detail'] = [candidate(20, plan_level='Ultra'), candidate(21, online_count=100),
                                               candidate(22, status=3), candidate(23, net_type='single')]
        self.assertEqual(fo.choose_node(self.api, self.node)['node_id'], 23)
        self.check_candidate.return_value = False
        self.assertEqual(self.confirm(), 'no_candidate')
        self.assertFalse(self.api.posts)
        self.api.groups.pop(0)
        with self.assertRaises(Failure) as error:
            fo.choose_node(self.api, self.node)
        self.assertEqual(error.exception.code, 'unknown_plan')

    def test_disable_during_unknown_result_still_reconciles_after_restart(self):
        self.api.commit = False
        self.api.timeout = True
        self.assertEqual(self.confirm(), 'reconciliation_required')
        self.cli('--disable', '--apply')
        self.api.switch()
        output = io.StringIO()
        with (patch('passnat.shared.Client', return_value=self.api), redirect_stderr(output),
              patch('passnat.failover.time.sleep', side_effect=[None, KeyboardInterrupt])):
            self.assertTrue(shared.run('dev', 'frpc')['stopped'])
        self.assertEqual(len(self.api.posts), 1)
        self.assertFalse(self.cli()['enabled'])
        self.assertEqual(load_state('a')['port_id'], 101)
        self.start.assert_called_once()
        self.start.return_value.wait.assert_called()
        first = json.loads(output.getvalue().splitlines()[0])
        self.assertEqual(first['last_change']['source']['node_id'], 40)
        self.assertEqual(first['last_change']['target']['node_id'], 30)
        self.assertNotIn('before', first['last_change'])

    def test_late_disable_and_recovered_node_both_cancel_before_submit(self):
        self.enable()
        for t in range(0, 120, 30):
            self.sample(t)
        self.probe.side_effect = ['unreachable', 'reachable']
        self.assertEqual(self.sample(120), 'recheck_failed')
        self.probe.side_effect = None
        for t in range(150, 270, 30):
            self.sample(t)
        self.check_candidate.side_effect = lambda _: self.cli('--disable', '--apply')
        self.assertEqual(self.sample(270), 'settings_changed')
        self.assertFalse(self.api.posts)
        self.assertFalse(self.cli()['enabled'])

    def test_ready_client_start_rechecks_platform_occupancy(self):
        self.enable()
        self.node['status'] = 1
        first = self.api.tunnel('T')
        first['status'] = 2
        with patch.object(self.api, 'tunnel', side_effect=[first, self.api.detail]):
            self.assertEqual(self.sample(0), 'tunnel_in_use')
        self.start.assert_not_called()

    def test_incomplete_platform_response_keeps_live_client_and_never_reposts(self):
        self.enable()
        self.watch.child = self.start.return_value
        with patch.object(self.api, 'tunnel', side_effect=http.client.IncompleteRead(b'')):
            self.assertEqual(self.sample(0), 'check_failed')
        replies = [self.api.groups, http.client.IncompleteRead(b'')]
        with patch.object(self.api, 'request', side_effect=replies) as request:
            for t in range(30, 211, 30):
                result = self.sample(t)
            self.assertEqual(result, 'reconciliation_required')
            self.assertEqual([call.args[0] for call in request.call_args_list], ['/user/node/able', '/user/tunnel/trans'])
        self.watch.child.terminate.assert_not_called()

    def test_timeout_readback_and_restart_never_repost(self):
        self.api.timeout = True
        self.api.commit = False
        self.assertEqual(self.confirm(), 'reconciliation_required')
        self.watch = fo.Monitor('dev', self.api)
        for t in range(150, 451, 30):
            self.assertEqual(self.sample(t), 'reconciliation_required')
        self.api.switch()
        self.api.detail['status'] = 1
        self.assertEqual(self.sample(480), 'tunnel_in_use')
        self.start.assert_not_called()
        self.api.detail['status'] = 2
        self.assertEqual(self.sample(510), 'connecting')
        self.assertEqual(len(self.api.posts), 1)

    def test_rejects_changed_missing_extra_or_duplicate_mapping_before_local_write(self):
        self.enable()
        before = fo.snapshot(self.state, self.api.detail)
        self.api.switch()
        change = dict(before=before, target=self.api.detail['node_info'])
        unchanged = self.frpc.read_bytes()
        for mutate in (lambda rows: rows.pop(), lambda rows: rows.append(rows[0]),
                       lambda rows: rows[1].update(id=rows[0]['id']), lambda rows: rows[1].update(force_https=True),
                       lambda rows: rows[1].update(remark='foreign'), lambda rows: rows[0].update(domain='other.example.com')):
            tunnel = self.api.tunnel('T')
            mutate(tunnel['proxy_info'])
            with self.assertRaises(Failure):
                fo.reconcile(self.api, self.state, tunnel, change)
            self.assertEqual(load_state('a')['port_id'], 1)
            self.assertEqual(self.frpc.read_bytes(), unchanged)
        self.checked.assert_not_called()

    def test_bad_new_config_never_overwrites_working_files_or_spawns(self):
        old = self.frpc.read_bytes()
        self.checked.side_effect = Failure('runtime_command_failed', 'verify')
        self.assertEqual(self.confirm(), 'runtime_command_failed')
        self.assertEqual(self.frpc.read_bytes(), old)
        self.assertEqual(load_state('a')['port_id'], 1)
        self.start.assert_not_called()
        self.assertEqual(self.cli()['last_change']['stage'], 'submitted')
        self.checked.side_effect = None
        self.assertEqual(self.sample(150), 'connecting')
        self.assertEqual(len(self.api.posts), 1)

    def test_partial_registry_commit_reconciles_without_second_transfer(self):
        def interrupt(name, *args):
            if name == 'b':
                raise PermissionError()
            save_state(name, *args)
        with patch('passnat.failover.save_state', side_effect=interrupt):
            self.assertEqual(self.confirm(), 'check_failed')
        self.assertEqual(load_state('a')['port_id'], 101)
        self.assertEqual(load_state('b')['port_id'], 2)
        self.watch = fo.Monitor('dev', self.api)
        self.assertEqual(self.sample(150), 'connecting')
        self.assertEqual(load_state('b')['port_id'], 102)
        self.assertEqual(len(self.api.posts), 1)

    def test_dns_wait_and_ten_minutes_stable_before_rearming(self):
        self.assertEqual(self.confirm(), 'connecting')
        self.api.detail['status'] = 1
        self.probe.return_value = 'waiting_dns'
        for t in range(150, 931, 30):
            self.assertEqual(self.sample(t), 'waiting_dns')
        self.probe.return_value = 'reachable'
        for t in range(960, 1560, 30):
            self.assertEqual(self.sample(t), 'stabilizing')
        self.assertEqual(self.sample(1560), 'recovered')
        self.assertEqual(self.cli()['last_change']['stage'], 'recovered')
        self.assertEqual(len(self.api.posts), 1)

    def test_failure_on_target_survives_restart_without_another_switch(self):
        self.assertEqual(self.confirm(), 'connecting')
        self.watch = fo.Monitor('dev', self.api)
        self.api.detail['node_info']['status'] = 3
        self.probe.return_value = 'target_unreachable'
        for t in range(150, 370, 30):
            self.assertEqual(self.sample(t), 'target_unreachable')
        self.assertEqual(len(self.api.posts), 1)

    def test_reject_non_platform_domain_or_stale_config_at_enable(self):
        self.api.detail['proxy_info'][0]['is_system_domain'] = False
        self.assertEqual(self.cli('--enable', '--exclusive', code=3)['code'], 'unsupported_mapping')
        self.api.detail['proxy_info'][0]['is_system_domain'] = True
        self.frpc.write_text(self.managed_config().replace('18446', '18445'), encoding='utf-8')
        self.assertEqual(self.cli('--enable', '--exclusive', code=3)['code'], 'not_synced')
        self.assertFalse(self.cli()['enabled'])

    def test_ownership_check_requires_the_managed_admin_endpoint(self):
        self.enable()
        self.frpc.write_text(self.managed_config().replace('port = 54011', 'port = 54012'), encoding='utf-8')
        self.assertEqual(self.sample(0), 'not_synced')
        self.start.assert_not_called()
        self.probe.assert_not_called()
        self.assertFalse(self.api.posts)

    def test_local_config_absent_or_indirect_is_not_eligible(self):
        self.frpc.unlink()
        self.assertEqual(self.cli('--enable', '--exclusive', code=3)['code'], 'not_synced')
        self.frpc.write_text('includes = ["extra.toml"]\n' + self.managed_config(), encoding='utf-8')
        self.assertEqual(self.cli('--enable', '--exclusive', code=3)['code'], 'not_synced')
        self.assertFalse(self.cli()['enabled'])

    def test_stale_heartbeat_and_report_error_do_not_stop_owned_child(self):
        self.enable()
        self.watch.child = self.start.return_value
        output = io.StringIO()
        with redirect_stderr(output):
            with patch('passnat.failover.time.time', return_value=20):
                self.watch.report('reachable', True)
                self.assertTrue(self.cli()['monitoring'])
            with patch('passnat.failover.time.time', return_value=120):
                self.assertFalse(self.cli()['monitoring'])
            with patch('passnat.failover.save_state', side_effect=PermissionError('unwritable')):
                self.watch.report('reachable', True)
        self.watch.child.terminate.assert_not_called()
        self.assertIn('status_unavailable', output.getvalue())

    def test_no_remote_write_if_intent_cannot_be_saved(self):
        self.enable()
        for t in range(0, 120, 30):
            self.sample(t)
        with patch('passnat.failover.save_state', side_effect=PermissionError()):
            self.assertEqual(self.sample(120), 'check_failed')
        self.assertFalse(self.api.posts)
        self.assertIsNone(self.cli()['last_change'])

    def test_run_reports_locally_and_stops_on_interrupt(self):
        self.enable()
        output = io.StringIO()
        with patch('passnat.shared.Client', return_value=self.api), redirect_stderr(output), \
                patch('passnat.failover.time.sleep', side_effect=KeyboardInterrupt):
            self.assertTrue(shared.run('dev', 'frpc')['stopped'])
        self.assertIn('confirming_failure', output.getvalue())
        self.assertNotIn('private-example', output.getvalue())
        self.assertFalse(self.cli()['monitoring'])


class ProbeTests(unittest.TestCase):
    def test_local_admin_port_must_be_free_even_if_not_listening(self):
        with socket.socket() as owner:
            owner.bind(('127.0.0.1', 0))
            state = dict(admin_port=owner.getsockname()[1] - 1)
            with self.assertRaises(Failure) as error:
                fo.check_local_client(state)
            self.assertEqual(error.exception.code, 'process_conflict')
        fo.check_local_client(state)

    def test_tls_not_http_and_dns_separate(self):
        state = dict(tls_port=18446, sites={'a': dict(domain='a.example.com'), 'b': dict(domain='b.example.com')})
        node = dict(remote_ip='8.8.8.8')
        with patch.object(fo, 'handshake') as tls, patch.object(socket, 'getaddrinfo') as dns:
            self.assertEqual(fo.connection(state, node), 'reachable')
            tls.side_effect = [None, TimeoutError(), None, None]
            self.assertEqual(fo.connection(state, node), 'reachable')
            tls.side_effect = [None, TimeoutError(), None, ConnectionRefusedError()]
            self.assertEqual(fo.connection(state, node), 'unreachable')
            tls.side_effect = [None, ssl.SSLCertVerificationError()]
            self.assertEqual(fo.connection(state, node), 'certificate_error')
            tls.side_effect = [TimeoutError()]
            self.assertEqual(fo.connection(state, node), 'local_tls_failed')
            tls.side_effect = None
            tls.return_value = '8.8.8.8'
            dns.return_value = [(0, 0, 0, '', ('1.1.1.1', 443))]
            self.assertEqual(fo.connection(state, node, True), 'waiting_dns')
            dns.return_value = [(0, 0, 0, '', ('8.8.8.8', 443))]
            self.assertEqual(fo.connection(state, node, True), 'reachable')
            self.assertEqual(dns.call_count, 3)
            self.assertEqual([c.args for c in tls.call_args_list[-2:]],
                             [(d, 443, d) for d in ('a.example.com', 'b.example.com')])
            tls.side_effect = [None, None, None, None, TimeoutError()]
            self.assertEqual(fo.connection(state, node, True), 'domain_unreachable')
            tls.side_effect = [None, None, None, None, '1.1.1.1']
            self.assertEqual(fo.connection(state, node, True), 'waiting_dns')
