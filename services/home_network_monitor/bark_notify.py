"""Network-monitor notification deduplication; delivery goes through the executor capability notify.owner_push."""
import hashlib
import json
from pathlib import Path
import sys

# Runs on the server from inside the Gideon repo (services/home_network_monitor -> repo-root src/).
# Never import / call anything from the dev harness; never touch a push client directly - always via gideon.notifyclient.
REPO_SRC = Path(__file__).resolve().parents[2] / 'src'


# Alert labels shown in pushes to the family (Chinese by design).
LABELS = {
 'ssh_success_outside_baseline':'SSH出现陌生密钥、账号或登录方式',
 'repeated_ssh_failure_logs':'SSH连续登录失败',
 'suspicious_ssh_protocol_errors':'SSH协议或密码学异常',
 'watched_file_changed_or_unreadable':'SSH/防火墙关键配置变化',
 'new_non_loopback_listener':'出现新的对外监听端口',
 'security_service_not_active':'防火墙或防护服务停止',
 'critical_service_probe_failed_twice':'关键服务连续两轮检查失败',
 'outbound_contact_with_spamhaus_drop_network':'设备访问公开高风险网段',
 'router_client_connection_pattern_to_review':'设备外连数量或模式异常',
 'router_incomplete_tcp_scan_pattern':'设备出现多端口/多目标握手试探',
 'possible_probe_of_this_host':'有来源反复试探server端口',
 'infrastructure_neighbor_mac_changed':'基础设施IP对应的MAC发生变化',
 'high_host_interface_average_bandwidth':'server网卡流量明显增高',
 'router_connection_collection_incomplete':'路由器连接数据采集失败',
 'threat_feed_unavailable_or_stale':'威胁名单缺失或过期(我们拉取 / 解析失败)',
 'threat_feed_upstream_late':'威胁名单上游晚发布(我们下载正常)',
 'journal_coverage_incomplete':'安全日志覆盖不完整',
 'collection_incomplete':'巡检数据采集不完整',
 'monitoring_gap_over_one_hour':'巡检中断超过一小时',
 'server_memory_pressure':'server内存/swap吃紧',
 'many_lan_destination_ports_from_server':'server连接同一内网设备的多个端口',
}


#: Collection / ops problems of the patrol itself (not security risks): pushed only after N consecutive rounds, merged into one, via netsec.minor; never triaged or marked as real risk.
OPS_KINDS = {'collection_incomplete', 'journal_coverage_incomplete', 'router_connection_collection_incomplete',
             'monitoring_gap_over_one_hour', 'server_memory_pressure', 'threat_feed_upstream_late'}


IDENTITY_KEYS = ('source','client_ip','ip','destination','service','name','host','port','path',
                 'target_ip','cidr','fingerprint','rule_id')

#: Per-kind incident identity: a DROP hit is one incident per "device + remote port" - the same device hitting a new
#: batch of target IPs must not become a new incident (otherwise a laptop produced "new alert + recovered" every 10
#: minutes). New targets or ranges are the same incident; a new port = pattern changed = new incident. Protocol counts
#: too: UDP 8900 and TCP 8900 are different (old data without proto keeps its key).
KIND_IDENTITY = {
    'outbound_contact_with_spamhaus_drop_network': ('client_ip', 'port', 'proto'),
    'outbound_syn_only_contact_with_spamhaus_drop_network': ('client_ip', 'port', 'proto'),
}

#: Device identity: before dispatch the monitor adds details.client_mac to alerts with a client_ip (read live from the
#: router device table, else state/devices.json if <= 6h old). The incident key stays IP-based (an unreadable MAC must
#: not flip keys), but if the recorded MAC under a key changes (DHCP gave the IP to another device, including
#: known <-> unknown) it is a new incident: notified / pattern_seen are reset; a new device never inherits the old
#: one's "already investigated". Old state without a MAC: record it the first time, no reset (no re-push on deploy).
MAC_FIELD = 'client_mac'

#: Fields outside the incident key whose change means "pattern changed, investigate again": a DROP range not seen
#: before for the same device + port is re-queued immediately instead of waiting 6h (registered known patterns only
#: cover their registered ranges).
PATTERN_FIELDS = {
    'outbound_contact_with_spamhaus_drop_network': 'cidrs',
}

#: Shape: the DROP key excludes source-port / target counts, but "single source port fan-out" turning into a few
#: connections / many source ports changes the premise of a registered exemption -> re-investigate immediately like a
#: new range. Buckets match the registered laptop sweep (config.json): source ports 0 / 1 / 2 / more; targets below
#: SHAPE_MANY_TARGETS count as few.
SHAPE_MANY_TARGETS = 8


def shape_key(alert):
    """-> combined shape-bucket string (e.g. udp|sp1|many, compared as a whole: having seen sp1|many and spN|few is
    not having seen sp1|few); no source_ports (old data / non-DROP) -> None (not considered)."""
    d = alert.get('details') or {}
    if alert.get('kind') not in PATTERN_FIELDS or 'source_ports' not in d:
        return None
    try:
        sp, n = int(d.get('source_ports') or 0), int(d.get('distinct_targets') or len(d.get('targets') or []))
    except (TypeError, ValueError):
        return str(d.get('proto') or '?') + '|sp?|?'
    return '|'.join((str(d.get('proto') or '?'), 'sp' + (str(sp) if sp <= 2 else 'N'),
                     'many' if n >= SHAPE_MANY_TARGETS else 'few'))


#: An incident must stay gone this long before it counts as recovered and a "recovered" push is sent; reappearing meanwhile = still the same incident, no new alert
RECOVERY_QUIET_SECONDS = 3600


def needs_mac(alerts):
    """Alerts to dispatch (WARNING / REVIEW, non-ops) that carry a client_ip -> those needing a MAC."""
    return [a for a in alerts if a.get('level') in ('WARNING', 'REVIEW') and a.get('kind') not in OPS_KINDS
            and (a.get('details') or {}).get('client_ip')]


def annotate_macs(alerts, by_ip):
    """Add details.client_mac to needs_mac alerts (unknown in the device table = None, treated as an unrecognised device)."""
    for a in needs_mac(alerts):
        d = a['details']
        d[MAC_FIELD] = str(((by_ip or {}).get(d['client_ip']) or {}).get('mac') or '').upper() or None
    return alerts


def incident_key(alert):
    d = alert.get('details', {})
    keys = KIND_IDENTITY.get(alert.get('kind'), IDENTITY_KEYS)
    dimensions = {k:d[k] for k in keys if k in d}
    return hashlib.sha256(json.dumps([alert['kind'],dimensions],sort_keys=True).encode()).hexdigest()[:24]


def migrate_legacy_keys(alerts, incidents):
    """DROP incident keys gained `proto`: when an incident tracked under the old key (without proto) first shows up
    under the new key, move the old entry over unchanged (notified / pattern_seen / gone_since included) so it is not
    re-queued as new and the old key does not push "recovered" an hour later. If the new key already exists, leave it."""
    for a in alerts:
        d = a.get('details') or {}
        if a.get('kind') not in KIND_IDENTITY or 'proto' not in d:
            continue
        key = incident_key(a)
        legacy = incident_key(dict(a, details={k: v for k, v in d.items() if k != 'proto'}))
        if key not in incidents and legacy in incidents:
            incidents[key] = incidents.pop(legacy)
            incidents[key]['migrated_from'] = legacy


def push_status(request_id):
    """Read the executor receipt back by request_id → succeeded / failed / unknown / running; None = the executor never received the request.
    One that never reached the handler (phase empty = just registered, no capability lock yet / prepare; running, or changed to unknown by recover) sent nothing: failed."""
    if str(REPO_SRC) not in sys.path:
        sys.path.insert(0, str(REPO_SRC))
    from gideon.core.store import Store
    rec = Store().get(request_id)
    if rec is None:
        return None
    if rec.status in ('running', 'unknown') and rec.phase in (None, 'prepare'):
        return 'failed'
    return rec.status


def gideon_sender(settings, request_id=None):
    """-> send(title, body, level) -> {"ok": ...}, delivered via the executor notify.owner_push (request_id, receipt).
    level only says "real risk" (active) vs "recovered / uncertain" (passive); tier and destination come from the
    category in config/notify.toml. This service has its own 6h reminder cadence, so it passes force (bypasses the
    24h same-content dedup, recorded)."""
    if str(REPO_SRC) not in sys.path:
        sys.path.insert(0, str(REPO_SRC))
    from gideon import notifyclient
    def send(title, body, level):
        category = 'netsec.risk' if level == 'active' else 'netsec.minor'
        try:
            status = notifyclient.push(title, body, category, request_id, force=True)
        except Exception as exc:
            return {'ok': False, 'reason': 'owner_push '+type(exc).__name__}
        ok = status in ('succeeded', 'unknown')
        return {'ok': ok, 'reason': None if ok else 'owner_push '+status}
    return send


def dispatch(alerts, state, settings, now, sender=None):
    state = json.loads(json.dumps(state or {}))
    incidents = state.setdefault('incidents', {})
    migrate_legacy_keys(alerts, incidents)
    old = set(incidents)
    visible_all = {incident_key(a):a for a in alerts if a['level'] in ['WARNING','REVIEW']}
    visible = {k:a for k,a in visible_all.items() if a['kind'] not in OPS_KINDS}
    ops_visible = {k:a for k,a in visible_all.items() if a['kind'] in OPS_KINDS}
    ops_due = []
    ops_state = state.setdefault('ops_incidents', {})
    need = settings.get('ops_consecutive_checks', 3)
    for key, alert in ops_visible.items():
        e = ops_state.setdefault(key, {'consecutive':0,'last_seen':0,'notified':False,'last_sent':0})
        if e['last_seen'] and now-e['last_seen'] > 660:
            e['consecutive']=0
        e['consecutive'] += 1;e['last_seen']=now;e['alert']=alert
        if e['consecutive'] >= need and (not e['notified'] or now-e['last_sent'] >= settings.get('ops_reminder_seconds',86400)):
            ops_due.append(key)
    for key in set(ops_state)-set(ops_visible):
        ops_state.pop(key,None)      # recovered: drop silently, no push
    due = []
    pattern_new = {}
    shape_new = {}
    for key, alert in visible.items():
        # first_seen = start of this occurrence: triage records it as since, push records of an earlier occurrence are not reused
        entry = incidents.setdefault(key, {'consecutive':0,'last_seen':0,'notified':False,'last_sent':0,'first_seen':now})
        details = alert.get('details') or {}
        if MAC_FIELD in details or 'mac' in entry:
            mac = str(details.get(MAC_FIELD) or '').upper() or None
            if 'mac' in entry and entry['mac'] != mac:
                entry = incidents[key] = {'consecutive':0,'last_seen':0,'notified':False,'last_sent':0,
                                          'first_seen':now,'mac_changed_from':entry['mac']}
            entry['mac'] = mac
        if entry['last_seen'] and now-entry['last_seen'] > 660:
            entry['consecutive']=0
        entry['consecutive'] += 1;entry['last_seen']=now;entry['alert']=alert
        ready = alert['level']=='WARNING' or entry['consecutive'] >= settings.get('review_consecutive_checks',2)
        field = PATTERN_FIELDS.get(alert['kind'])
        vals = {str(v) for v in (alert.get('details') or {}).get(field) or []} if field else set()
        changed = bool(entry['notified'] and field and not vals <= set(entry.get('pattern_seen') or []))
        shape = shape_key(alert)
        if shape is not None and entry['notified'] and 'shape_seen' not in entry:
            entry['shape_seen'] = [shape]             # old state (pushed before deploy): just record the current shape, no re-queue on deploy
        if shape is not None and entry['notified'] and shape not in (entry.get('shape_seen') or []):
            changed = True
        if ready and (not entry['notified'] or changed or now-entry['last_sent'] >= settings.get('reminder_seconds',21600)):
            due.append(key)
            if field:      # mark as investigated only once sent (queued / pushed); a failed push still counts as new next round
                pattern_new[key] = sorted(set(entry.get('pattern_seen') or []) | vals)
            if shape is not None:
                shape_new[key] = sorted(set(entry.get('shape_seen') or []) | {shape})
    for key in set(visible) & old:
        incidents[key].pop('gone_since', None)        # reappeared within the hour: same incident, not recovered
    quiet = settings.get('recovery_quiet_seconds', RECOVERY_QUIET_SECONDS)
    recovered = []
    for key in old-set(visible):
        e = incidents[key]
        if not (e['notified'] or e.get('attempted')):
            incidents.pop(key,None)                    # never pushed: drop silently
            continue
        e.setdefault('gone_since', now)
        if now-e['gone_since'] >= quiet:
            recovered.append(key)                      # push recovery only after a full hour gone
    events=[]
    def deliver(title, body, level):
        try:
            return (sender or gideon_sender(settings))(title,body,level)
        except Exception as exc:
            # Never stringify exceptions that may contain private endpoint/device keys.
            return {'ok':False,'reason':'Bark transport '+type(exc).__name__}
    triage=settings.get('triage') or {}
    if due and triage.get('enabled'):
        # Design decision: an agent investigates first (triage.py, Qwen -> Codex -> Claude); push only confirmed risks.
        # Only enqueue and return here so the 5-minute patrol is not blocked; alerts still present after 6h are re-queued.
        qdir=Path(triage['queue_dir']);qdir.mkdir(mode=0o700,parents=True,exist_ok=True)
        # round_alerts: all visible alerts this round; triage checks "no other alert from the same device" against this (the queue only has due ones)
        items=[{'key':k,'alert':visible[k],
                **{f:incidents[k][f] for f in ('first_seen','migrated_from') if f in incidents[k]}} for k in due]
        batch={'created_epoch':now,'incidents':items,
               'round_alerts':list(visible_all.values())}
        name='%d-%s.json'%(int(now),hashlib.sha256(','.join(due).encode()).hexdigest()[:8])
        tmp=qdir/(name+'.tmp');tmp.write_text(json.dumps(batch,ensure_ascii=False));tmp.replace(qdir/name)
        for key in due:
            incidents[key].update({'attempted':True,'notified':True,'last_sent':now,'triage':'queued'})
            if key in pattern_new:incidents[key]['pattern_seen']=pattern_new[key]
            if key in shape_new:incidents[key]['shape_seen']=shape_new[key]
        events.append({'type':'queued_for_triage','incidents':len(due),'ok':True,'reason':None})
        due=[]
    if triage.get('enabled') and recovered:
        # only alerts actually pushed after triage get a "recovered" push; false positives never pushed are dropped silently
        try:decisions=json.loads(Path(triage['decisions_file']).read_text())
        except (OSError,ValueError):decisions={}
        # Only alerts pushed as real risk (active) get "recovered"; uncertain (passive) or benign ones are dropped silently.
        # Old decisions without a level field -> treated as active (previous behaviour)
        def worth(k):
            # only verdicts of this occurrence count; for events whose key was moved at deploy time the old key's verdict counts too
            e=incidents[k]
            d=decisions.get(k) or decisions.get(e.get('migrated_from')) or {}
            if e.get('first_seen') is not None and d.get('since')!=e['first_seen']:     # without since = from before the deploy, an earlier occurrence
                return False
            return bool(d.get('pushed')) and d.get('level','active')=='active'
        stale=[k for k in recovered if not worth(k)]      # compute fully before popping: worth reads the incident entries
        for key in stale:
            incidents.pop(key,None)
        recovered=[k for k in recovered if k not in stale]
    if due:
        # Push titles / bodies below are read by the family (Chinese by design).
        body=['server-remote 家庭网络巡检','需要复核；这不是已经确认入侵。']
        for key in due[:10]:
            a=visible[key];d=a.get('details',{})
            keys=KIND_IDENTITY.get(a['kind'],IDENTITY_KEYS[:11])
            identity={k:d[k] for k in keys if k in d}
            body.append(LABELS.get(a['kind'],a['kind'])+' '+json.dumps(identity,ensure_ascii=False))
        if len(due)>10:body.append('另有 '+str(len(due)-10)+' 项，见完整报告。')
        body.append("查看：ssh server-remote 'cat ~/services/home-network-monitor/latest.txt'")
        for key in due:incidents[key]['attempted']=True
        result=deliver('家庭网络异常需复核 ('+str(len(due))+')','\n'.join(body),'active')
        events.append({'type':'alert','incidents':len(due),'ok':bool(result.get('ok')),
                       'reason':result.get('reason') if not result.get('ok') else None})
        if result.get('ok'):
            for key in due:
                incidents[key]['notified']=True;incidents[key]['last_sent']=now
                if key in pattern_new:incidents[key]['pattern_seen']=pattern_new[key]
                if key in shape_new:incidents[key]['shape_seen']=shape_new[key]
    if ops_due:
        # the patrol's own ops problems are merged into one push via netsec.minor (passive), not a real risk
        body=['server-remote 巡检自身运行问题(不是入侵告警):']
        for key in ops_due[:10]:
            a=ops_visible[key];d=a.get('details',{})
            body.append(LABELS.get(a['kind'],a['kind'])+' '+json.dumps(d,ensure_ascii=False)[:300]+'（已连续 %d 轮）'%ops_state[key]['consecutive'])
        result=deliver('巡检运行提醒 ('+str(len(ops_due))+')','\n'.join(body),'passive')
        events.append({'type':'ops','incidents':len(ops_due),'ok':bool(result.get('ok')),
                       'reason':result.get('reason') if not result.get('ok') else None})
        if result.get('ok'):
            for key in ops_due:ops_state[key]['notified']=True;ops_state[key]['last_sent']=now
    if recovered:
        body=['server-remote 家庭网络巡检','以下此前告警条件已经消失：']
        for key in recovered[:10]:
            a=incidents[key]['alert'];d=a.get('details',{})
            identity={k:d[k] for k in ['source','client_ip','name','host','port','service','path'] if k in d}
            body.append(LABELS.get(a['kind'],a['kind'])+' '+json.dumps(identity,ensure_ascii=False))
        body.append("查看：ssh server-remote 'cat ~/services/home-network-monitor/latest.txt'")
        result=deliver('家庭网络巡检：告警恢复','\n'.join(body),'passive')
        events.append({'type':'recovery','incidents':len(recovered),'ok':bool(result.get('ok')),
                       'reason':result.get('reason') if not result.get('ok') else None})
        if result.get('ok'):
            for key in recovered:incidents.pop(key,None)
    state['last_checked_epoch']=now
    return {'enabled':True,'events':events,'delivery_failed':any(not e['ok'] for e in events),
            'pending_incidents':len(incidents)+len(ops_state)}, state
