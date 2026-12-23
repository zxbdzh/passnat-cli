"""共享 HTTPS 隧道：逐条授权、节点选择与一次可恢复的原地转移。"""
from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import subprocess
import sys
import time
import tomllib

from . import shared
from .core import Client, Failure, load_state, matches, mutation_lock, save_state, write_private

INTERVAL = 30
FAIL_SECONDS = 120
STABLE_SECONDS = 600


def last_change(name):
    change = load_state(name, 'change-') or {}
    return {key: change[key] for key in ('source', 'target', 'started_at', 'stage') if key in change} or None


def status(state):
    name = state['name']
    watch = load_state(name, 'watch-') or {}
    policy = state.get('failover', {})
    return dict(name=name, enabled=bool(policy), exclusive=bool(policy.get('exclusive')),
                monitoring=bool(watch.get('running') and 0 <= time.time() - watch['checked_at'] < 3 * INTERVAL),
                reason=watch.get('reason'), checked_at=watch.get('checked_at'),
                last_change=last_change(name))


def configure(name, enable, disable, exclusive, apply):
    if (exclusive and not enable) or (apply and not (enable or disable)):
        raise Failure('invalid_arguments', '请选择 --enable --exclusive 或 --disable。', 3)
    state = shared.state_for(name)
    if not enable and not disable:
        return status(state)
    if enable:
        if not exclusive:
            raise Failure('exclusive_required', '仅当本机独占该隧道时才可用 --enable --exclusive。', 3)
        # 启用前确认覆盖的是整条自管 HTTPS 隧道，而不是任意一组映射。
        tunnel = Client().tunnel(state['tunnel_id'])
        snapshot(state, tunnel)
        local_config(state, tunnel)
        state['failover'] = dict(exclusive=True, device=socket.gethostname(), tunnel_id=state['tunnel_id'])
    else:
        state.pop('failover', None)
    if apply:
        save_state(name, state, 'shared-')
    return dict(dry_run=not apply, name=name, enabled=enable, site_count=len(state['sites']),
                starts_on_next_run=enable, automatic_node_change=enable, temporary_interruption=enable)


def authorized(state):
    policy = state.get('failover', {})
    return (policy.get('exclusive') is True and policy.get('tunnel_id') == state['tunnel_id']
            and policy.get('device') == socket.gethostname())


def require_owned(condition):
    if not condition:
        raise Failure('ownership_conflict', '无法逐条确认隧道、站点与映射归属，已暂停自动转移。', 3)


def mapping_table(state, tunnel):
    require_owned(tunnel['tunnel_id'] == state['tunnel_id'] and tunnel['name'] == state['tunnel_name'])
    rows = tunnel['proxy_info']
    for key in ('id', 'remark', 'domain', 'proxy_name'):
        require_owned(rows and all(row.get(key) for row in rows) and len({row[key] for row in rows}) == len(rows))
    for row in rows:
        # 自有域名的 DNS 不由平台迁移，不能假定切换后仍可访问。
        if not (row.get('is_system_domain') == 1 and row['protocol'] == 'https' and row['remote_port'] == 443
                and row['local_ip'] == '127.0.0.1' and row['local_port'] == state['tls_port']):
            raise Failure('unsupported_mapping', '自动切换仅支持全部使用平台域名并指向共享 TLS 端口的 HTTPS 映射。', 3)
    return {row['remark']: row for row in rows}


def snapshot(state, tunnel):
    rows = mapping_table(state, tunnel)
    creation = load_state(state['tunnel_name'], 'create-')
    require_owned(creation and creation['tunnel_id'] == state['tunnel_id'] and creation['status'] == 'active')
    ports = shared.registered_ports(state['tunnel_id'])
    require_owned(len(ports) == len(rows) and {p['spec']['remark'] for p in ports.values()} == rows.keys())
    sites = state['sites'].values()
    domains = {s['port_name']: s['domain'] for s in sites if s.get('status') == 'active'}
    require_owned(domains and len(domains) == len(sites) and domains.keys() <= ports.keys())
    for name, port in ports.items():
        row = rows[port['spec']['remark']]
        require_owned(matches(row, port['spec']) and row['id'] == port['port_id'] and row['proxy_name'] == port['proxy_name'])
        # 初始化映射可独立于站点存在，也可能早已被合法回收。
        if name in domains:
            require_owned(domains[name] == row['domain'])
        else:
            require_owned(name == creation.get('port_name') and port['spec'] == creation.get('spec'))
    return dict(ports=ports, creation=creation, rows=stable_rows(rows), sites=domains)


def stable_rows(rows):
    # 平台只允许重新分配编号和代理名；按归属标记比对，不依赖返回顺序。
    return {key: {k: v for k, v in row.items() if k not in ('status', 'id', 'proxy_name')}
            for key, row in rows.items()}


def local_config(state, tunnel):
    path = shared.config_paths(state['name'])[1]
    try:
        config = tomllib.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        raise Failure('not_synced', '本机配置缺失或无法读取，请先核对 shared sync。', 3) from None
    check_config(state, tunnel, config)
    return path, config


def check_config(state, tunnel, config):
    node = tunnel['node_info']
    expected = {row['proxy_name']: row['domain'] for row in tunnel['proxy_info']}
    proxies = config.get('proxies', [])
    # 防重入依赖本机管理端口。若配置改过，探测空闲端口也无法证明没有竞争实例。
    admin = dict(addr='127.0.0.1', port=state['admin_port'] + 1, user='shared', password=state['frpc_admin_password'])
    if (not config.get('serverAddr') or config['serverAddr'] not in (node['remote_ip'], node.get('remote_host'))
            or config.get('webServer') != admin
            or config.get('includes') or config.get('visitors') or config.get('start')
            or len(proxies) != len(expected) or {p.get('name') for p in proxies} != expected.keys()
            or any(p.get('type') != 'https' or p.get('localIP') != '127.0.0.1' or p.get('plugin')
                   or p.get('localPort') != state['tls_port'] or p.get('customDomains') != [expected[p['name']]]
                   for p in proxies)):
        raise Failure('not_synced', '客户端配置与节点或站点不匹配，请核对并同步。', 3)


def choose_node(client, source):
    groups = client.request('/user/node/able')
    nodes = [(g.get('area') or g['area_id'], n) for g in groups for n in g['node_detail']]
    current = [(area, n) for area, n in nodes if n['nodeID'] == source['node_id']]
    if len(current) != 1 or not current[0][1].get('plan_level'):
        raise Failure('unknown_plan', '无法从可用节点列表确认当前套餐。')
    area, old = current[0]
    if old['status'] != 3 or old['name'] != source['name']:
        raise Failure('node_unconfirmed', '节点列表与隧道没有同时确认异常。')
    ranked = []
    for region, node in nodes:
        free = node['tun_max'] - node['online_count']
        if (node['nodeID'] != source['node_id'] and node['status'] == 1 and free > 0
                and node['plan_level'] == old['plan_level']):
            lines = str(node['net_type'])
            multi = any(label in lines for label in ('BGP', '三线', '双线', '多线'))
            ranked.append(((region != area, multi, free), node))
    for _, node in sorted(ranked, key=lambda item: item[0], reverse=True):
        if candidate_reachable(node):
            return dict(node_id=node['nodeID'], name=node['name'])
    raise Failure('no_candidate', '没有同套餐、有余量且 HTTPS 入口可连的候选节点。')


def candidate_reachable(node):
    # 可选列表不提供 IP；只使用平台的节点域名，且只连接解析出的公有地址。
    node_id = node['nodeID']
    if type(node_id) is not int or node_id <= 0:
        return False
    try:
        address = socket.gethostbyname(f'n{node_id}.ae86.me')
        if ipaddress.ip_address(address).is_global:
            with socket.create_connection((address, 443), timeout=3):
                return True
    except OSError:
        pass
    return False


def submit(client, state, tunnel, target, before):
    node = tunnel['node_info']
    change = dict(stage='submitted', started_at=int(time.time()), before=before, device=socket.gethostname(),
                  source=dict(node_id=node['node_id'], name=node['name']), target=target)
    # 回执超时或进程退出后只读回平台结果；不能再提交一次，也不自动反向迁移。
    save_state(state['name'], change, 'change-')
    client.request('/user/tunnel/trans', 'POST', dict(tun_id=state['tunnel_id'], node_id=target['node_id']))
    return change


def reconcile(client, state, tunnel, change):
    before = change['before']
    node = tunnel['node_info']
    if node['node_id'] != change['target']['node_id'] or node['name'] != change['target']['name']:
        raise Failure('reconciliation_required', '平台尚未确认已转到目标节点，请核对，不会重发。')
    rows = mapping_table(state, tunnel)
    require_owned(stable_rows(rows) == before['rows'])
    sites = state['sites'].values()
    require_owned(len(sites) == len(before['sites']) and all(s.get('status') == 'active' for s in sites)
                  and {s['port_name']: s['domain'] for s in sites} == before['sites'])
    old = before['creation']
    new = dict(old, node_id=node['node_id'])
    require_owned(load_state(state['tunnel_name'], 'create-') in (old, new))
    current = shared.registered_ports(state['tunnel_id'])
    require_owned(current.keys() == before['ports'].keys())
    updates = {}
    for name, port in before['ports'].items():
        row = rows[port['spec']['remark']]
        updated = dict(port, port_id=row['id'], proxy_name=row['proxy_name'])
        # 进程可能在写某一条登记时退出；只接受快照或这次切换的确定结果。
        require_owned(row['id'] not in port.get('before_ids', []) and current[name] in (port, updated))
        updates[name] = updated
    config = shared.frpc_config(client, state, {row['proxy_name'] for row in rows.values()})
    check_config(state, tunnel, tomllib.loads(config))
    shared.validate_config([state['frpc'], 'verify', '-c'], '.frpc.toml', config)
    # 切节点无需重写 Caddy、证书或站点配置。重复恢复不覆盖原配置备份。
    path = shared.config_paths(state['name'])[1]
    if path.read_bytes() != config.encode('utf-8'):
        write_private(path.with_suffix('.toml.previous'), path.read_bytes())
        write_private(path, config)
    for name, record in updates.items():
        save_state(name, record)
    save_state(state['tunnel_name'], new, 'create-')
    change['stage'] = 'recovering'
    save_state(state['name'], change, 'change-')


def check_local_client(state):
    # Windows 连接空闲端口也可能超时。短暂试绑管理端口，不能独占就不启动或接管。
    try:
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', state['admin_port'] + 1))
    except OSError:
        raise Failure('process_conflict', '无法独占本机客户端管理端口。', 3) from None


def handshake(address, port, domain):
    with socket.create_connection((address, port), timeout=3) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=domain) as stream:
            return stream.getpeername()[0]


def connection(state, node, recovering=False):
    address = node['remote_ip']
    if not ipaddress.ip_address(address).is_global:
        raise Failure('invalid_public_address', '不能用非公网地址验证节点。', 3)
    domains = sorted(site['domain'] for site in state['sites'].values())
    if not domains:
        raise Failure('empty_gateway', '没有可核对的共享站点。', 3)
    # 所有域名共用同一节点的 443。握手成功即能连通，应用返回 404/502 不构成节点故障。
    for domain in domains[:2]:
        try:
            handshake('127.0.0.1', state['tls_port'], domain)
        except OSError:
            return 'local_tls_failed'
        try:
            handshake(address, 443, domain)
        except ssl.SSLCertVerificationError:
            return 'certificate_error'
        except (TimeoutError, ConnectionError, ssl.SSLEOFError):
            if recovering:
                return 'target_unreachable'
            continue
        if not recovering:
            return 'reachable'
    if not recovering:
        return 'unreachable'
    for domain in domains:
        resolved = {item[4][0] for item in socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)}
        if resolved != {address}:
            return 'waiting_dns'
        # DNS 结果正确还不够：正常按域名建连并核对实际落点，防止过早解除切换限制。
        try:
            if handshake(domain, 443, domain) != address:
                return 'waiting_dns'
        except OSError:
            return 'domain_unreachable'
    return 'reachable'


class Monitor:
    def __init__(self, name, client):
        self.name = name
        self.client = client
        self.child = None
        self.window = None
        self.reason = None

    def sustained(self, kind, node, seconds):
        # 只计算同一节点连续采样的时间。睡眠、挂起、重启都不算有效观测。
        now = time.monotonic()
        key = (kind, node['node_id'], node['remote_ip'])
        if not self.window or self.window[0] != key or now - self.window[2] > INTERVAL * 1.5:
            self.window = (key, now, now)
        self.window = (key, self.window[1], now)
        return now - self.window[1] >= seconds

    def running(self):
        return self.child is not None and self.child.poll() is None

    def start(self, state, tunnel):
        check_local_client(state)
        path, config = local_config(state, tunnel)
        self.child = shared.start_child(state, 'frpc', [state['frpc'], '-c', str(path)], config)

    def transfer(self, state, tunnel):
        target = choose_node(self.client, tunnel['node_info'])
        with mutation_lock():
            # 等待和挑选候选时不占全局写锁。提交前重新读取，不沿用旧授权或故障证据。
            fresh = shared.state_for(self.name)
            if fresh != state or not authorized(fresh):
                return 'settings_changed'
            live = self.client.tunnel(state['tunnel_id'])
            if (live['node_info'] != tunnel['node_info'] or live['status'] not in (1, 2)
                    or connection(state, live['node_info']) != 'unreachable'):
                return 'recheck_failed'
            before = snapshot(state, live)
            local_config(state, live)
            if not self.running():
                check_local_client(state)
            try:
                change = submit(self.client, state, live, target, before)
            except Failure:
                change = load_state(self.name, 'change-')
                if not change or change['stage'] != 'submitted':
                    raise
            return self.finish_change(state, change)

    def finish_change(self, state, change):
        if not self.running():
            check_local_client(state)
        tunnel = self.client.tunnel(state['tunnel_id'])
        reconcile(self.client, state, tunnel, change)
        shared.stop_child(self.child)
        self.child = None
        return self.reconnect(state, self.client.tunnel(state['tunnel_id']))

    def reconnect(self, state, tunnel):
        if tunnel['status'] != 2:
            return 'tunnel_in_use'
        if tunnel['node_info']['status'] != 1:
            return 'node_unavailable'
        snapshot(state, tunnel)
        self.start(state, tunnel)
        return 'connecting'

    def tick(self):
        state = shared.state_for(self.name)
        change = load_state(self.name, 'change-') or {}
        if change.get('stage') == 'submitted':
            # 关闭保护只撤销未来换节点的许可；已发请求仍须在原设备核对，不能重发。
            if change.get('device') != socket.gethostname():
                return 'device_mismatch'
            with mutation_lock():
                if shared.state_for(self.name) != state or load_state(self.name, 'change-') != change:
                    return 'settings_changed'
                return self.finish_change(state, change)
        if not authorized(state):
            return 'disabled' if not state.get('failover') else 'device_mismatch'
        tunnel = self.client.tunnel(state['tunnel_id'])
        node = tunnel['node_info']
        recovering = change.get('stage') == 'recovering'
        if recovering and node['node_id'] != change['target']['node_id']:
            return 'reconciliation_required'
        if not self.running():
            check_local_client(state)
            if tunnel['status'] == 2 and node['status'] == 1:
                with mutation_lock():
                    if shared.state_for(self.name) != state:
                        return 'settings_changed'
                    return self.reconnect(state, self.client.tunnel(state['tunnel_id']))
        if tunnel['status'] not in (1, 2):
            return 'unknown_tunnel_status'
        if not self.running():
            # 冷启动遇到平台残留的在线标志，必须确定仍是本机完整登记的隧道。
            snapshot(state, tunnel)
            local_config(state, tunnel)
        result = connection(state, node, recovering)
        if recovering:
            if result != 'reachable':
                return result
            if not self.running() or tunnel['status'] != 1 or node['status'] != 1:
                return 'waiting_connection'
            if not self.sustained('stable', node, STABLE_SECONDS):
                return 'stabilizing'
            with mutation_lock():
                if shared.state_for(self.name) != state or load_state(self.name, 'change-') != change:
                    return 'settings_changed'
                snapshot(state, tunnel)
                change['stage'] = 'recovered'
                save_state(self.name, change, 'change-')
            return 'recovered'
        if result == 'unreachable' and node['status'] == 3:
            if not self.sustained('failed', node, FAIL_SECONDS):
                return 'confirming_failure'
            return self.transfer(state, tunnel)
        if result == 'unreachable':
            return 'node_unconfirmed'
        if result == 'reachable' and not self.running():
            return 'tunnel_in_use'
        return result

    def poll(self):
        try:
            reason = self.tick()
        except Failure as exc:
            reason = exc.code
        except (OSError, http.client.HTTPException, subprocess.SubprocessError,
                KeyError, TypeError, ValueError, AttributeError):
            reason = 'check_failed'
        if reason not in ('confirming_failure', 'stabilizing'):
            self.window = None
        return reason

    def report(self, reason, running):
        watch = dict(running=running, reason=reason, checked_at=int(time.time()))
        try:
            save_state(self.name, watch, 'watch-')
            if self.reason == reason and running:
                return
            watch['last_change'] = last_change(self.name)
        except (OSError, ValueError, Failure):
            # 心跳写入失败不能关掉仍可用的隧道。切换意图另行保存，失败时不会提交。
            watch['reason'] = 'status_unavailable'
        print(json.dumps(dict(event='failover', name=self.name, **watch), ensure_ascii=False),
              file=sys.stderr, flush=True)
        self.reason = reason

    def run(self):
        try:
            while True:
                started = time.monotonic()
                reason = self.poll()
                if reason in ('disabled', 'device_mismatch'):
                    self.report(reason, False)
                    # 关闭保护不等于关闭原有隧道。
                    if self.running():
                        self.child.wait()
                    break
                self.report(reason, True)
                time.sleep(max(0, started + INTERVAL - time.monotonic()))
        except KeyboardInterrupt:
            pass
        finally:
            shared.stop_child(self.child)
            self.report(self.reason or 'stopped', False)
        return dict(stopped=True, component='frpc')
