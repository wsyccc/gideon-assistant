"""Public-ingress check for Ubuntu4 (1.4): TCP 8443 -> Tesla fleet-telemetry.

Read-only: pipes a fixed sh script to 1.4 over ssh (no sudo: systemctl is-active, docker inspect/logs and ss need no root).
Does not read firewall rule contents (1.4 has no passwordless sudo); only checks that ufw / fail2ban are active.
"""
import collections
import json
import re
import urllib.request

REMOTE_SCRIPT = r"""
echo "ufw=$(systemctl is-active ufw)"
echo "fail2ban=$(systemctl is-active fail2ban)"
echo "image=$(docker inspect tesla-fleet-telemetry --format '{{.Config.Image}}')"
echo "running=$(docker inspect tesla-fleet-telemetry --format '{{.State.Running}}')"
echo "established=$(ss -Htn state established '( sport = :8443 )' | wc -l)"
echo "--logs"
docker logs --since {since}s tesla-fleet-telemetry 2>&1 | tail -n 3000
"""
HANDSHAKE = re.compile(r'TLS handshake error from (\[[0-9a-fA-F:]+\]|[0-9.]+):\d+: ([^"\\]+)')
LATEST_URL = 'https://api.github.com/repos/teslamotors/fleet-telemetry/releases/latest'


def parse(text):
    head, _, logs = text.partition('--logs\n')
    kv = dict(line.split('=', 1) for line in head.splitlines() if '=' in line)
    sources = collections.Counter()
    reasons = collections.Counter()
    for m in HANDSHAKE.finditer(logs):
        sources[m.group(1)] += 1
        reasons[m.group(2).strip()] += 1
    return {'services': {k: kv.get(k, 'unavailable') for k in ('ufw', 'fail2ban')},
            'image': kv.get('image', ''), 'running': kv.get('running') == 'true',
            'established': int(kv['established']) if kv.get('established', '').isdigit() else None,
            'handshake_failures': sum(sources.values()),
            'handshake_sources': len(sources),
            'handshake_top': dict(sources.most_common(3)),
            'handshake_reasons': dict(reasons.most_common(3))}


def version(tag):
    m = re.search(r'v?(\d+)\.(\d+)\.(\d+)', tag or '')
    return tuple(int(x) for x in m.groups()) if m else None


def latest_release(cache, now, fetch=urllib.request.urlopen, max_age=86400):
    """Latest GitHub release tag; checked once a day, returns None on failure (no alert, no noise)."""
    try:
        data = json.loads(cache.read_text())
        if now - data['at'] < max_age:
            return data['tag']
    except (OSError, ValueError, KeyError):
        pass
    try:
        with fetch(urllib.request.Request(LATEST_URL, headers={'User-Agent': 'gideon-netsec'}), timeout=8) as r:
            tag = json.load(r)['tag_name']
        cache.write_text(json.dumps({'at': now, 'tag': tag}))
        return tag
    except (OSError, ValueError, KeyError):
        return None


def collect(cfg, command, now, cache_dir=None, fetch=urllib.request.urlopen):
    window = int(cfg.get('window_seconds', 360))
    rc, out, err = command(list(cfg['ssh_argv']) + ['sh', '-s'], timeout=25,
                           stdin=REMOTE_SCRIPT.replace('{since}', str(window)))
    if rc:
        return {'ok': False, 'error': err or 'exit ' + str(rc)}
    sample = {'ok': True, **parse(out)}
    if cache_dir is not None:
        tag = latest_release(cache_dir / 'fleet-telemetry-latest.json', now, fetch)
        sample['latest_release'] = tag
    return sample


def review(sample, cfg):
    alerts = []
    if not sample.get('ok'):
        return [{'level': 'WARNING', 'kind': 'ubuntu4_collection_incomplete', 'details': {'error': sample.get('error')}}]
    for name in cfg.get('require_active', ['ufw']):
        if sample['services'].get(name) != 'active':
            alerts.append({'level': 'WARNING', 'kind': 'ubuntu4_security_service_not_active',
                           'details': {'service': name, 'status': sample['services'].get(name, 'unavailable')}})
    if not sample['running']:
        alerts.append({'level': 'WARNING', 'kind': 'fleet_telemetry_container_not_running', 'details': {}})
    limit = cfg.get('handshake_failure_threshold', 60)
    if sample['handshake_failures'] >= limit:
        alerts.append({'level': 'WARNING', 'kind': 'fleet_telemetry_handshake_failures_surge',
                       'details': {k: sample[k] for k in ('handshake_failures', 'handshake_sources',
                                                          'handshake_top', 'handshake_reasons')}
                                  | {'threshold': limit, 'window_seconds': cfg.get('window_seconds', 360)}})
    want = cfg.get('expected_image')
    if want and sample['image'] != want:
        alerts.append({'level': 'REVIEW', 'kind': 'fleet_telemetry_image_changed',
                       'details': {'running': sample['image'], 'expected': want}})
    run_v, new_v = version(sample['image']), version(sample.get('latest_release'))
    if run_v and new_v and new_v > run_v:
        alerts.append({'level': 'REVIEW', 'kind': 'fleet_telemetry_upgrade_available',
                       'details': {'running': sample['image'], 'latest': sample['latest_release']}})
    return alerts
