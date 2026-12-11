#!/usr/bin/env python3
"""Owner's unprivileged host and service monitor. No blocking or notifications."""
import argparse
import collections
import concurrent.futures
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import time
import bark_notify
import log_retention
import threat_feed


def stamp(ts=None):
    return datetime.datetime.fromtimestamp(ts or time.time(), datetime.timezone.utc).isoformat()


def atomic_json(path, value):
    tmp = path.with_name(path.name + '.new')
    with tmp.open('w') as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write('\n')
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def command(args, timeout=8, stdin=None):
    try:
        p = subprocess.run(args, text=True, capture_output=True, timeout=timeout, input=stdin)
        return p.returncode, p.stdout, p.stderr[:300]
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, '', type(e).__name__


def endpoint(text):
    address, port = text.rsplit(':', 1)
    address = address.split('%', 1)[0].strip('[]')
    return address, int(port) if port.isdigit() else None


TAILNET_NETS = [ipaddress.ip_network('100.' '64.0.0/10'), ipaddress.ip_network('fd7a:115c:a1e0::/48')]


def tailnet_internal(local, address, users):
    # Bound to tailscale0 on a tailnet address: kernel-enforced, port changes on every tailscaled restart.
    # ss only shows the owner process to root; when it is visible it must be tailscaled.
    if local.partition('%')[2] != 'tailscale0':
        return False
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if not any(ip in net for net in TAILNET_NETS):
        return False
    return not users or 'tailscaled' in users


def loopback(address):
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def listeners(text):
    found = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 6:
            continue
        try:
            address, port = endpoint(fields[4])
        except (ValueError, IndexError):
            continue
        if tailnet_internal(fields[4].rsplit(':', 1)[0], address, ' '.join(fields[6:])):
            continue
        # Ignore local-only services and random high UDP discovery sockets.
        if loopback(address) or port is None or (fields[0] == 'udp' and port >= 32768):
            continue
        found.append({'protocol': fields[0], 'address': address, 'port': port})
    return sorted(found, key=lambda x: (x['protocol'], x['port'], x['address']))


def connections(text):
    found = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        try:
            local, local_port = endpoint(fields[3])
            remote, remote_port = endpoint(fields[4])
        except (ValueError, IndexError):
            continue
        if not loopback(remote) and remote_port is not None:
            found.append({'state': fields[0], 'local': local, 'local_port': local_port,
                          'remote': remote, 'remote_port': remote_port})
    return found


def adaptive_timeout(base=10):
    try:
        load = os.getloadavg()[0] / (os.cpu_count() or 1)
    except OSError:
        load = 1
    return int(min(60, max(base, base * (1 + load))))


def messages(args, begin, end, cap, run=None):
    run = run or command
    argv = ['journalctl'] + args + ['--since', '@' + str(int(begin)),
        '--until', '@' + str(int(end)), '-n', str(cap), '--reverse', '-o', 'json', '--no-pager']
    rc, out, err = run(argv, timeout=10)
    retried = False
    if rc == -1 and err == 'TimeoutExpired':
        retried = True
        rc, out, err = run(argv, timeout=adaptive_timeout(20))
    records = []
    for line in out.splitlines():
        try:
            row = json.loads(line)
            msg = row.get('MESSAGE', '')
            if isinstance(msg, str):
                records.append({'cursor': row.get('__CURSOR', ''), 'message': msg, 'pid':row.get('_PID')})
        except (ValueError, TypeError):
            pass
    return records, {'rc': rc, 'records': len(records), 'cap_reached': len(records) >= cap,
                     'error': err if rc else None, 'retried': retried}


def memory_snapshot(top=5):
    try:
        info = {}
        for line in Path('/proc/meminfo').read_text().splitlines():
            k, _, v = line.partition(':')
            info[k] = int(v.split()[0]) // 1024
        snap = {'available_mb': info.get('MemAvailable'), 'total_mb': info.get('MemTotal'),
                'swap_used_mb': info.get('SwapTotal', 0) - info.get('SwapFree', 0),
                'load1': round(os.getloadavg()[0], 2)}
    except (OSError, ValueError, IndexError):
        return {}
    rc, out, _ = command(['ps', '-eo', 'rss,comm', '--sort=-rss', '--no-headers'], timeout=5)
    rows = [l.split(None, 1) for l in out.splitlines()[:top]] if not rc else []
    snap['top'] = [{'proc': r[1].strip()[:30], 'rss_mb': int(r[0]) // 1024} for r in rows if len(r) == 2 and r[0].isdigit()]
    return snap


def file_hashes(paths):
    result = {}
    for name in paths:
        p = Path(name).expanduser()
        try:
            result[name] = {'sha256': hashlib.sha256(p.read_bytes()).hexdigest(), 'readable': True}
        except OSError:
            result[name] = {'readable': False, 'exists': p.exists()}
    return result


def counters():
    result = {}
    for interface in Path('/sys/class/net').iterdir():
        if interface.name == 'lo':
            continue
        try:
            result[interface.name] = {k: int((interface/'statistics'/k).read_text())
                                     for k in ['rx_bytes', 'tx_bytes']}
        except (OSError, ValueError):
            pass
    return result


def probe(item):
    started = time.monotonic()
    result = {'name': item['name'], 'host': item['host'], 'port': item['port']}
    try:
        with socket.create_connection((item['host'], item['port']), timeout=2.5) as sock:
            sock.settimeout(2.5)
            if item.get('sni'):
                with ssl.create_default_context().wrap_socket(sock, server_hostname=item['sni']) as tls:
                    request = ('GET ' + item.get('path', '/') + ' HTTP/1.1\r\nHost: ' + item['sni'] +
                               '\r\nConnection: close\r\n\r\n').encode()
                    tls.sendall(request)
                    head = tls.recv(256).split(b'\r\n', 1)[0].decode('ascii', 'replace')
                    status = int(head.split()[1])
                    result['http_status'] = status
                    expected = item.get('expect_status')
                    if (status != expected) if expected else not 200 <= status < 400:
                        raise ValueError('unexpected HTTP status')
                    result['certificate_valid'] = True
        result['ok'] = not item.get('expect_blocked', False)
        if item.get('expect_blocked'):
            result['error'] = 'UnexpectedReachablePort'
            result['expected'] = 'not reachable from this server'
    except (OSError, ValueError, ssl.SSLError) as exc:
        if item.get('expect_blocked') and isinstance(exc, (TimeoutError, ConnectionRefusedError)):
            result.update(ok=True, expected='not reachable from this server', observation=type(exc).__name__)
        else:
            result.update(ok=False, error=type(exc).__name__)
    result['seconds'] = round(time.monotonic() - started, 3)
    return result


def collect(cfg, previous, now):
    commands = {'listen': ['ss', '-H', '-lntup'], 'connections': ['ss', '-H', '-ant'],
                'neighbors': ['ip', '-j', 'neigh'],
                'services': ['systemctl', 'is-active', 'ufw', 'fail2ban', 'unattended-upgrades', 'cron']}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        pending = {key: pool.submit(command, args) for key, args in commands.items()}
        outputs = {key: job.result() for key, job in pending.items()}
    sample = {'listeners': listeners(outputs['listen'][1]),
              'connections': connections(outputs['connections'][1]),
              'files': file_hashes(cfg['watch_files']), 'counters': counters(),
              'services': dict(zip(['ufw', 'fail2ban', 'unattended-upgrades', 'cron'],
                                   outputs['services'][1].splitlines())),
              'collection_errors': {key: value[2] or 'exit ' + str(value[0])
                                    for key, value in outputs.items() if value[0] and key != 'services'}}
    try:
        sample['neighbors'] = json.loads(outputs['neighbors'][1])
    except ValueError:
        sample['neighbors'] = []
    # Catch up after missed jobs, but bound the query; expose truncation rather than say clean.
    begin = max(now - 3600, previous.get('checked_at_epoch', now - 300) - 2)
    sample['missed_window'] = previous.get('checked_at_epoch', now) < now - 3600
    sample['memory'] = memory_snapshot()
    sample['journal'] = {}
    for label, args, cap in [('ssh', ['-u', 'ssh'], 4000), ('kernel', ['-k'], 2000),
                             ('fail2ban', ['-u', 'fail2ban'], 1000)]:
        records, coverage = messages(args, begin, now, cap)
        seen = set(previous.get('journal_cursors', {}).get(label, []))
        fresh = [row for row in records if not row['cursor'] or row['cursor'] not in seen]
        sample['journal'][label] = {'records': fresh, 'coverage': coverage,
                                    'cursors': [row['cursor'] for row in records if row['cursor']]}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        router_job = None
        if cfg.get('router',{}).get('enabled'):
            import router_monitor
            router_job = pool.submit(router_monitor.collect, cfg['router'], command)
        sample['probes'] = list(pool.map(probe, cfg['probes']))
        if cfg.get('ubuntu4', {}).get('enabled'):
            import ubuntu4_monitor
            sample['ubuntu4'] = ubuntu4_monitor.collect(cfg['ubuntu4'], command, now,
                                                        Path(cfg.get('threat_feed', {}).get('cache_directory', '/tmp')))
        sample['router_connections'] = router_job.result() if router_job else {'enabled':False}
    if cfg.get('threat_feed',{}).get('enabled'):
        nets,feed=threat_feed.load(cfg['threat_feed'],now)
        peers=sample.get('router_connections',{}).pop('_outbound_peers',[])
        peers += [{'client_ip':'10.0.1.6','target_ip':x['remote'],'port':x['remote_port'],'state':x.get('state'),
                   'proto':'tcp','sport':x['local_port']} for x in sample['connections'] if x['local_port'] not in cfg['local_inbound_service_ports']]
        sample['threat_feed']=feed
        sample['threat_hits']=threat_feed.match(peers,nets,cfg['threat_feed'].get('exceptions',[]))
    else:
        sample.get('router_connections',{}).pop('_outbound_peers',None)
    return sample


def analyse(sample, baseline, previous, cfg, now):
    alerts = []
    def alert(level, kind, details):
        alerts.append({'level': level, 'kind': kind, 'details': details})
    # Expected listeners registered in the repo (config.json expected_listeners, each with a note) count the same as
    # baseline.json: e.g. the public MCP gateway on 10.0.1.6:18765 must not raise new_non_loopback_listener.
    old_listeners = {(x['protocol'], x['address'], x['port']) for x in baseline['listeners'] + cfg.get('expected_listeners', [])}
    for item in sample['listeners']:
        if (item['protocol'], item['address'], item['port']) not in old_listeners:
            alert('REVIEW', 'new_non_loopback_listener', item)
    for name, old in baseline['files'].items():
        new = sample['files'].get(name, {})
        if old.get('readable') and (not new.get('readable') or old.get('sha256') != new.get('sha256')):
            alert('WARNING', 'watched_file_changed_or_unreadable', {'path': name})
    for service in ['ufw', 'fail2ban', 'unattended-upgrades', 'cron']:
        if sample['services'].get(service) != 'active':
            alert('WARNING', 'security_service_not_active', {'service': service,
                  'status': sample['services'].get(service, 'unavailable')})
    if sample['collection_errors']:
        alert('WARNING', 'collection_incomplete', sample['collection_errors'])
    if sample['missed_window']:
        alert('WARNING', 'monitoring_gap_over_one_hour', {'previous_check': previous.get('checked_at_epoch')})
    for label, data in sample['journal'].items():
        c = data['coverage']
        if c['rc'] or c['cap_reached']:
            alert('WARNING', 'journal_coverage_incomplete', {'source': label, **c})
    mem = sample.get('memory') or {}
    mcfg = cfg.get('memory', {})
    if mem and (mem.get('swap_used_mb', 0) >= mcfg.get('swap_used_mb', 2048)
                or (mem.get('available_mb') is not None and mem['available_mb'] <= mcfg.get('available_mb_min', 200))):
        alert('WARNING', 'server_memory_pressure', {'host': 'server', **mem})
    success = collections.Counter()
    failures = collections.Counter()
    failure_sessions=collections.defaultdict(set)
    suspicious_ssh_errors=[]
    successful_ips = set(previous.get('successful_ssh_ips', []))
    for row in sample['journal']['ssh']['records']:
        msg = row['message']
        patterns=['corrupted mac on input','incorrect signature','invalid elliptic curve value','unexpected bytes remain after decoding','fatal: buffer_get_string: bad string','error in libcrypto']
        matched=next((x for x in patterns if x in msg.lower()),None)
        if matched:
            suspicious_ssh_errors.append(matched)
        accepted = re.search(r'Accepted (\S+) for (\S+) from (\S+)', msg)
        if accepted:
            method, user, ip = accepted.groups()
            fp = re.search(r'SHA256:[A-Za-z0-9+/=]+', msg)
            success[method + ' ' + user + ' ' + ip] += 1
            if method != 'publickey' or user != cfg['ssh_user'] or not fp or fp.group() not in baseline['ssh_key_fingerprints']:
                alert('WARNING', 'ssh_success_outside_baseline', {'method': method, 'user': user,
                      'source': ip, 'fingerprint': fp.group() if fp else None})
            elif ip not in successful_ips and not ipaddress.ip_address(ip).is_private:
                alert('INFO', 'known_key_login_from_new_public_ip', {'source': ip, 'fingerprint': fp.group()})
            successful_ips.add(ip)
        if re.search(r'Failed (?:password|publickey)|Invalid user|authentication failure', msg):
            match = re.search(r' from (\S+)|rhost=(\S+)', msg)
            if match:
                source=next(x for x in match.groups() if x);failures[source]+=1
                port=re.search(r'\bport (\d+)',msg)
                session=port.group(1) if port else row.get('pid') or row.get('cursor') or hashlib.sha256(msg.encode()).hexdigest()
                failure_sessions[source].add(session)
    if suspicious_ssh_errors:
        alert('WARNING','suspicious_ssh_protocol_errors',{'matched_patterns':sorted(set(suspicious_ssh_errors)),'note':'Sigma-inspired SSH protocol anomalies; could also be software/network errors'})
    for ip, sessions in failure_sessions.items():
        count=len(sessions)
        if count >= cfg['ssh_failure_log_threshold']:
            alert('WARNING', 'repeated_ssh_failure_logs', {'source':ip,'distinct_failed_connections':count,'log_events':failures[ip],
                  'note':'Connection-based deduplication; no arbitrary PAM/log double-counting'})
    blocked = collections.defaultdict(lambda: {'ports': set(), 'count': 0})
    ignored_multicast = 0
    for row in sample['journal']['kernel']['records']:
        if '[UFW BLOCK]' not in row['message']:
            continue
        f = dict(re.findall(r'\b([A-Z]+)=([^\s]*)', row['message']))
        try:
            multicast = ipaddress.ip_address(f.get('DST', '')).is_multicast
        except ValueError:
            multicast = False
        if multicast or f.get('DST') == cfg['lan_broadcast'] or f.get('PROTO') == '2':
            ignored_multicast += 1
            continue
        if f.get('SRC') and f.get('DPT', '').isdigit():
            b = blocked[f['SRC']];b['count'] += 1;b['ports'].add(int(f['DPT']))
    for ip, data in blocked.items():
        if len(data['ports']) >= cfg['blocked_port_threshold'] or data['count'] >= cfg['blocked_log_threshold']:
            alert('REVIEW', 'possible_probe_of_this_host', {'source': ip, 'log_events': data['count'],
                  'destination_ports': sorted(data['ports']), 'note': 'UFW logs are rate limited; counts are lower bounds'})
    known_neighbor_macs = set(cfg['inventory_macs']) | set(baseline['neighbor_macs'])
    observed_macs = set()
    for n in sample['neighbors']:
        ip, mac = n.get('dst'), n.get('lladdr', '').lower()
        if not mac:
            continue
        observed_macs.add(mac)
        expected = baseline['infrastructure_macs'].get(ip)
        if expected and mac != expected:
            alert('REVIEW', 'infrastructure_neighbor_mac_changed', {'ip': ip, 'previous': expected, 'observed': mac,
                  'note': 'ARP cache observation; not proof of impersonation'})
        elif mac not in known_neighbor_macs and mac not in previous.get('observed_neighbor_macs', []):
            alert('INFO', 'new_observed_neighbor_interface', {'ip': ip, 'mac': mac,
                  'note': 'Could be a normal new or randomized MAC; not a whole-LAN discovery'})
    peers = collections.Counter((x['remote'], x['remote_port']) for x in sample['connections'])
    outbound_lan = collections.defaultdict(set)
    for x in sample['connections']:
        try:
            local_dest = ipaddress.ip_address(x['remote']) in ipaddress.ip_network(cfg['lan_subnet'])
        except ValueError:
            local_dest = False
        # Do not classify inbound HTTP/SSH client source ephemeral ports as outbound scans.
        if local_dest and x['local_port'] not in cfg['local_inbound_service_ports']:
            outbound_lan[x['remote']].add(x['remote_port'])
    for ip, ports in outbound_lan.items():
        if len(ports) >= cfg['outbound_lan_port_threshold']:
            alert('REVIEW', 'many_lan_destination_ports_from_server', {'destination': ip, 'ports': sorted(ports)})
    rates = {}
    elapsed = now - previous.get('checked_at_epoch', now)
    if elapsed > 0:
        for interface, count in sample['counters'].items():
            old = previous.get('counters', {}).get(interface)
            if old and all(count[k] >= old[k] for k in count):
                rates[interface] = {k.replace('_bytes', '_mbps'): round((count[k]-old[k])*8/elapsed/1000000, 3)
                                    for k in count}
                if max(rates[interface].values()) >= cfg['average_bandwidth_review_mbps']:
                    alert('REVIEW', 'high_host_interface_average_bandwidth', {'interface': interface, **rates[interface],
                          'note': 'Could be backups; byte counts cover this interface, not whole LAN'})
    fail2ban_events = collections.Counter()
    for row in sample['journal']['fail2ban']['records']:
        m = re.search(r'\b(Ban|Unban) (\S+)', row['message'])
        if m:
            fail2ban_events[m.group(1)+' '+m.group(2)] += 1
    probe_failures = {}
    for p in sample['probes']:
        previous_failures = previous.get('probe_failures', {}).get(p['name'], 0)
        probe_failures[p['name']] = 0 if p['ok'] else previous_failures + 1
        if not p['ok'] and probe_failures[p['name']] >= 2:
            alert('WARNING', 'critical_service_probe_failed_twice', p)
    if cfg.get('router',{}).get('enabled'):
        import router_monitor
        alerts.extend(router_monitor.review(sample.get('router_connections',{'ok':False}),cfg['router']))
    if cfg.get('ubuntu4', {}).get('enabled'):
        import ubuntu4_monitor
        alerts.extend(ubuntu4_monitor.review(sample.get('ubuntu4', {'ok': False, 'error': 'missing'}), cfg['ubuntu4']))
    if cfg.get('threat_feed',{}).get('enabled'):
        if not sample.get('threat_feed',{}).get('ok'):
            tf=sample.get('threat_feed',{})
            # Upstream publishing late (our download worked, upstream timestamp is old) is only an ops notice; download / parse failures are ours
            alert('WARNING','threat_feed_upstream_late' if tf.get('stale_reason')=='upstream_late' else 'threat_feed_unavailable_or_stale',tf)
        # Aggregate into one event per device + remote port (not per target IP); SYN-only stays INFO
        for level, kind, details in threat_feed.aggregate(sample.get('threat_hits',[])):
            alert(level, kind, details)
    return {'alerts': alerts, 'ssh_success_counts': dict(success), 'ssh_failure_log_counts':dict(failures),'ssh_failed_connection_counts':{k:len(v) for k,v in failure_sessions.items()},
            'ufw_blocked_unicast': {ip: {'log_events': v['count'], 'ports': sorted(v['ports'])} for ip,v in blocked.items()},
            'ignored_multicast_log_events': ignored_multicast, 'observed_fail2ban_journal_events': dict(fail2ban_events),
            'tcp_connection_count': len(sample['connections']),
            'top_tcp_peers': [{'remote': ip, 'port': port, 'connections': count} for (ip,port), count in peers.most_common(40)],
            'interface_average_mbps': rates, 'next_successful_ssh_ips': sorted(successful_ips),
            'next_observed_neighbor_macs': sorted(observed_macs), 'next_probe_failures': probe_failures}


def mark_devices(alerts, home, cfg, run, now):
    """Add details.client_mac to dispatched alerts that carry client_ip. Events dedupe by IP; with the MAC, dispatch can
    tell when DHCP handed the IP to another device. Reads the router device table only when such alerts exist
    (falls back to state/devices.json if it is <=6h old)."""
    if not bark_notify.needs_mac(alerts):
        return alerts
    import devices
    return bark_notify.annotate_macs(alerts, devices.load(home, cfg, run, now).get('by_ip') or {})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--home', default=str(Path(__file__).resolve().parent))
    parser.add_argument('--init-baseline', action='store_true')
    parser.add_argument('--test-bark',action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    home = Path(args.home).expanduser().resolve()
    state_dir = home/'state';state_dir.mkdir(mode=0o700, exist_ok=True)
    with (state_dir/'monitor.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Another check is running; skipped.');return
        for path in home.glob('cron.log*'):
            if path.name == 'cron.log' and path.stat().st_size > 2000000:
                path.replace(home/'cron.log.previous')
        cfg = json.loads((home/'config.json').read_text())
        if args.test_bark:
            sender=bark_notify.gideon_sender(cfg['bark'])
            # Test push read by the owner on the phone (Chinese by design).
            result=sender('[测试] 家庭网络巡检 Bark 已接通','server-remote：这是一条接通测试，不是异常告警。每5分钟检查主机及路由器连接；异常去重推送，恢复通知。日报30天/120MiB自动清理。','active')
            print(json.dumps({'bark_test_accepted':bool(result.get('ok')),'reason':result.get('reason')},ensure_ascii=False))
            if not result.get('ok'):raise SystemExit(1)
            atomic_json(home/'bark-test-result.json',{'accepted':True,'tested_utc':stamp(),'phone_receipt_confirmed':False})
            return
        previous = json.loads((state_dir/'last-state.json').read_text()) if (state_dir/'last-state.json').exists() else {}
        now = time.time();started = time.monotonic()
        sample = collect(cfg, previous, now)
        baseline_path = home/'baseline.json'
        if args.init_baseline:
            if baseline_path.exists():
                raise SystemExit('Baseline already exists; refusing automatic replacement.')
            rc, out, err = command(['ssh-keygen', '-lf', str(Path.home()/'.ssh/authorized_keys')])
            fps = re.findall(r'SHA256:[A-Za-z0-9+/=]+', out)
            if rc or not fps or sample['collection_errors']:
                raise SystemExit('Cannot establish a complete host baseline.')
            baseline = {'created_utc': stamp(now), 'listeners': sample['listeners'], 'files': sample['files'],
                        'ssh_key_fingerprints': sorted(set(fps)),
                        'neighbor_macs': sorted({n.get('lladdr','').lower() for n in sample['neighbors'] if n.get('lladdr')}),
                        'infrastructure_macs': {n['dst']: n['lladdr'].lower() for n in sample['neighbors']
                                                if n.get('dst') in cfg['fixed_infrastructure_ips'] and n.get('lladdr')}}
            atomic_json(baseline_path, baseline)
        if not baseline_path.exists():
            raise SystemExit('No baseline; explicitly initialize once before scheduling.')
        baseline = json.loads(baseline_path.read_text())
        analysis = analyse(sample, baseline, previous, cfg, now)
        report = {'checked_utc': stamp(now), 'host_scope': 'server-remote, fixed service probes, router-routed IPv4 connection metadata',
                  'visibility': {'whole_lan_packets': False, 'packet_mirror_configured': False,
                                 'router_routed_ipv4_connections': cfg.get('router',{}).get('enabled',False),
                                 'firewall_rule_contents_accessible': False, 'live_fail2ban_ban_list_accessible': False,
                                 'only_rate_limited_ufw_logs': True, 'five_minute_connections_are_snapshots': True},
                  'seconds': round(time.monotonic()-started,3), 'services': sample['services'],
                  'non_loopback_listeners': sample['listeners'], 'health_probes': sample['probes'],
                  'journal_coverage': {k: v['coverage'] for k,v in sample['journal'].items()},
                  'router_connections':sample.get('router_connections',{'enabled':False}),
                  'ubuntu4':sample.get('ubuntu4',{'enabled':False}),
                  'threat_feed':sample.get('threat_feed',{'enabled':False}),'threat_hits':sample.get('threat_hits',[]),
                  **{k:v for k,v in analysis.items() if not k.startswith('next_')}}
        report['status'] = 'WARNING' if any(a['level']=='WARNING' for a in analysis['alerts']) else (
                           'REVIEW' if any(a['level']=='REVIEW' for a in analysis['alerts']) else 'NO_NEW_ALERT_IN_OBSERVED_SCOPE')
        if cfg.get('bark',{}).get('enabled'):
            nf=state_dir/'notification-state.json'
            try:ns=json.loads(nf.read_text())
            except (OSError,ValueError):ns={}
            bark_cfg=dict(cfg['bark'])
            if cfg.get('triage',{}).get('enabled'):
                bark_cfg['triage']={'enabled':True,'queue_dir':str(state_dir/'triage-queue'),
                                    'decisions_file':str(state_dir/'triage-decisions.json')}
            mark_devices(report['alerts'], home, cfg, command, now)
            delivery,ns=bark_notify.dispatch(report['alerts'],ns,bark_cfg,now)
            atomic_json(nf,ns);report['bark_notification']=delivery
            if delivery['delivery_failed']:
                report['status']='WARNING';report['alerts'].append({'level':'WARNING','kind':'bark_delivery_failed','details':{'events':delivery['events']}})
        atomic_json(home/'latest.json', report)
        text = ['Home network check: '+report['status'], 'UTC: '+report['checked_utc'],
                'Observed: server, fixed services, router IPv4 connection metadata; NOT all LAN packets.',
                'Runtime: '+str(report['seconds'])+' seconds',
                'Security services: '+json.dumps(report['services']),
                'Alerts: '+str(len(report['alerts']))]
        text += [a['level']+' '+a['kind']+' '+json.dumps(a['details'],ensure_ascii=False) for a in report['alerts']]
        text += ['Service probes: '+str(sum(p['ok'] for p in report['health_probes']))+'/'+str(len(report['health_probes']))+' pass',
                 'Router tracked rows / client IPs: '+str(report.get('router_connections',{}).get('table_rows','unavailable'))+' / '+str(report.get('router_connections',{}).get('client_ip_count','unavailable')),
                 'Full details: '+str(home/'latest.json')]
        router = report.get('router_connections',{})
        if router.get('ok'):
            text.append('Top routed client IPs (flow counts, NOT traffic bytes):')
            for client in router['clients'][:12]:
                ports = ','.join(str(x['port']) for x in client['top_external_ports'][:4])
                text.append(client['client_ip']+' external='+str(client['external_flows'])+' unique_ips='+str(client['unique_external_ips'])+' ports='+ports)
        tmp = home/'latest.txt.new';tmp.write_text('\n'.join(text)+'\n');os.chmod(tmp,0o600);tmp.replace(home/'latest.txt')
        logs = home/'reports';logs.mkdir(mode=0o700,exist_ok=True)
        daily = logs/(datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')+'.jsonl')
        with daily.open('a') as f:
            f.write(json.dumps(report,ensure_ascii=False,separators=(',',':'))+'\n')
        cleanup=log_retention.cleanup(logs,now,days=cfg['retention_days'],total_bytes=cfg.get('max_report_bytes',120*1024*1024),daily_bytes=cfg.get('max_daily_bytes',10*1024*1024))
        atomic_json(home/'log-cleanup.json',cleanup)
        atomic_json(state_dir/'last-state.json', {'checked_at_epoch': now, 'counters': sample['counters'],
                    'journal_cursors': {k:v['cursors'] for k,v in sample['journal'].items()},
                    'successful_ssh_ips': analysis['next_successful_ssh_ips'],
                    'observed_neighbor_macs': analysis['next_observed_neighbor_macs'],
                    'probe_failures': analysis['next_probe_failures']})
        print(stamp(now)+' '+report['status']+' '+str(len(report['alerts']))+' alerts '+str(report['seconds'])+'s')


if __name__ == '__main__':
    main()
