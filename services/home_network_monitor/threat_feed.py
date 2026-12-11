"""Local Spamhaus DROP matching; feed metadata/copyright is retained verbatim."""
import ipaddress
import json
import os
import re
from pathlib import Path
import time
import urllib.request


def decode(raw):
    rows=[json.loads(x) for x in raw.splitlines() if x.strip()]
    networks=[];metadata=[]
    for row in rows:
        if row.get('type')=='metadata':metadata.append(row)
        elif row.get('cidr'):
            net=ipaddress.ip_network(row['cidr'],strict=True)
            if net.prefixlen==0:raise ValueError('Refusing default-route feed entry')
            networks.append((net,row.get('sblid')))
    if not networks or not metadata:raise ValueError('Feed missing networks/metadata')
    return networks,metadata


def load(settings, now):
    root=Path(settings['cache_directory']).expanduser();root.mkdir(mode=0o700,exist_ok=True)
    record_file=root/'spamhaus-drop-downloaded.json'
    try:record=json.loads(record_file.read_text())
    except (OSError,ValueError):record={}
    path=root/'spamhaus-drop-v4.jsonl'
    last=record.get('last_attempt_epoch',record.get('downloaded_epoch',0))
    max_age=settings.get('max_age_seconds',259200)
    # Fetch interval: when the list was published >24h ago (upstream late / we failed to fetch), retry every 3h;
    # a fresh list naturally restores 24h. A larger upstream Cache-Control max-age wins (Spamhaus terms: never
    # fetch more often than upstream declares).
    interval=settings.get('refresh_seconds',86400)
    try:
        pub=max(float(x.get('timestamp',0)) for x in decode(path.read_bytes())[1])
        if now-pub>settings.get('stale_after_seconds',86400):interval=settings.get('retry_seconds',10800)
    except Exception:interval=settings.get('retry_seconds',10800)
    interval=max(interval,min(int(record.get('cache_max_age',0)),86400))
    if now-last>=interval:
        record['last_attempt_epoch']=now
        try:
            req=urllib.request.Request('https://www.spamhaus.org/drop/drop_v4.json',headers={'User-Agent':'OwnerHomeNetworkMonitor/1.0'})
            with urllib.request.urlopen(req,timeout=10) as response:
                raw=response.read(2000001);cc=str(response.headers.get('Cache-Control','')) if getattr(response,'headers',None) else ''
            if len(raw)>2000000:raise ValueError('Feed too large')
            decode(raw)
            temp=path.with_suffix('.new');temp.write_bytes(raw);os.chmod(temp,0o600);os.replace(temp,path)
            record['downloaded_epoch']=now;record['url']='https://www.spamhaus.org/drop/drop_v4.json';record['last_error']=None
            m=re.search(r'max-age=(\d+)',cc);record['cache_max_age']=int(m.group(1)) if m else 0
        except Exception as exc:
            record['last_error']=type(exc).__name__
        temp=record_file.with_suffix('.new');temp.write_text(json.dumps(record,indent=2)+'\n');os.chmod(temp,0o600);os.replace(temp,record_file)
    return _assess(path,record,now,max_age,interval)


def _assess(path,record,now,max_age,interval=None):
    """Validity of the cached list (shared by load and cached): usable if publish / download age <= max_age.
    Beyond that, upstream publishing late (latest download succeeded) = upstream_late, still used;
    download failure / not downloaded for too long = fetch_failed -> empty list."""
    failure=record.get('last_error')
    try:
        networks,metadata=decode(path.read_bytes())
        published=max(float(x.get('timestamp',0)) for x in metadata)
        downloaded=record.get('downloaded_epoch',0)
        age=max(now-published,now-downloaded)
        ok=age<=max_age
        # Distinguish the cause: last download succeeded and the list went stale afterwards (no new upstream release) = upstream_late; download failure = fetch_failed
        reason=None
        if not ok:reason='fetch_failed' if (failure or now-downloaded>max_age) else 'upstream_late'
        status={'ok':ok,'stale_reason':reason,'networks':len(networks),
                'source':'The Spamhaus Project DROP','source_url':'https://www.spamhaus.org/drop/drop_v4.json',
                'age_hours':round(age/3600,2),'published_age_hours':round((now-published)/3600,2),'metadata':metadata,
                'download_error':failure,'update_interval_hours':None if interval is None else round(interval/3600,1),
                'coverage':'IPv4 DROP networks; not all C2 infrastructure, domains or IPv6 destinations'}
        # Upstream late: we already hold upstream's latest version, keep matching; only give up when the failure is ours
        return networks if (ok or reason=='upstream_late') else [],status
    except Exception as exc:
        return [],{'ok':False,'stale_reason':'fetch_failed','source':'The Spamhaus Project DROP','error':type(exc).__name__,'download_error':failure}


def cached(settings, now):
    """Read the cache only (never downloads, creates dirs or writes the download record); validity is exactly as in
    load -> (networks, status). Unusable (stale and not upstream_late / unreadable) gives networks = [].
    Used by triage to check DROP membership."""
    root=Path(settings['cache_directory']).expanduser()
    try:record=json.loads((root/'spamhaus-drop-downloaded.json').read_text())
    except (OSError,ValueError):record={}
    if not isinstance(record,dict):record={}
    return _assess(root/'spamhaus-drop-v4.jsonl',record,now,settings.get('max_age_seconds',259200))


_UNESTABLISHED={'SYN_SENT','SYN-SENT','SYN_RECV','SYN-RECV'}


def match(peers,networks,exceptions=()):
    excluded=[ipaddress.ip_network(x) for x in exceptions]
    hits=[];seen=set();index={}
    for p in peers:
        try:address=ipaddress.ip_address(p['target_ip'])
        except ValueError:continue
        if any(address.version==n.version and address in n for n in excluded):continue
        for net,sbl in networks:
            if address.version==net.version and address in net:
                # Port is part of the key: aggregate groups by device + port, so another port on the same target must
                # not merge into the first. Protocol + local source port too: a UDP speed test and a TCP connection
                # to the same target are different things, and the source-port count must be computable.
                key=(p['client_ip'],p['target_ip'],p.get('port'),p.get('proto'),p.get('sport'),str(net))
                # No state field = undecidable; treat as established (conservative, still pushed)
                est=str(p.get('state') or '').upper() not in _UNESTABLISHED
                if key in index:index[key]['established']=index[key]['established'] or est
                if key not in seen:
                    hits.append({'client_ip':p['client_ip'],'target_ip':p['target_ip'],'port':p.get('port'),
                                 'proto':p.get('proto'),'sport':p.get('sport'),'established':est,'cidr':str(net),'sblid':sbl,'source':'The Spamhaus Project DROP',
                                 'note':'Observed contact with a listed high-risk network; investigate, do not assume infection'})
                    seen.add(key);index[key]=hits[-1]
                break
    return hits


#: Max target details kept per aggregated alert (the rest are only counted); triage looks up ownership for these
TARGETS_KEPT = 40


def _source_ports(hs):
    """Distinct local source ports used by this group; any hit missing a source port -> 0 (undecidable, so a sweep pattern never matches)."""
    sports = [h.get('sport') for h in hs]
    if any(sp is None for sp in sports):
        return 0
    return len(set(sports))


def aggregate(hits):
    """DROP hits -> one alert per device (client_ip) + remote port + protocol.

    A VPN client speed-testing ~208 data-centre hosts on UDP 8900 every ~10 min hits a different set of DROP IPs
    each batch; keying events on target_ip made every batch a "new alert" followed by "recovered" next run.
    -> [(level, kind, details)]; any established hit in the group = WARNING, all SYN-only = INFO (log only).
    details carries no single target_ip / cidr (those would enter the event key); targets go in targets
    (<= TARGETS_KEPT). proto / source_ports (distinct local source ports) let known-pattern matching recognise a
    single-source-port UDP sweep; if any hit lacks a source port, source_ports = 0 (undecidable, pattern never
    matches; counting only the known ones could let one or two hits satisfy the sweep). Legacy data without proto
    gets no proto field (event key unchanged)."""
    groups = {}
    for h in hits:
        groups.setdefault((h.get('client_ip'), h.get('port'), h.get('proto')), []).append(h)
    out = []
    for (client, port, proto), hs in groups.items():
        est = any(h.get('established') is not False for h in hs)
        targets, seen = [], set()
        for h in hs:
            if h.get('target_ip') not in seen:
                seen.add(h.get('target_ip'))
                targets.append({'ip': h.get('target_ip'), 'cidr': h.get('cidr'), 'established': h.get('established')})
        details = {'client_ip': client, 'port': port, 'established': est, 'hit_count': len(hs),
                   'distinct_targets': len(targets), 'cidrs': sorted({str(h.get('cidr')) for h in hs}),
                   'sblids': sorted({str(h.get('sblid')) for h in hs if h.get('sblid')}),
                   'targets': targets[:TARGETS_KEPT], 'source': 'The Spamhaus Project DROP',
                   'source_ports': _source_ports(hs),
                   'note': 'Observed contact with listed high-risk networks; investigate, do not assume infection'}
        if proto:
            details['proto'] = proto
        if est:
            out.append(('WARNING', 'outbound_contact_with_spamhaus_drop_network', details))
        else:
            # SYN only, no reply, no data -> log only, not pushed (INFO never reaches Bark); a real connection stays WARNING
            out.append(('INFO', 'outbound_syn_only_contact_with_spamhaus_drop_network', details))
    return out
