"""Parse router conntrack snapshots; metadata only, not whole-LAN packet IDS."""
import collections
import ipaddress
import re

#: Max SYN_SENT targets kept per device (keeps alert details / latest.json bounded). Real Outlook retry bursts hit
#: 50-150 targets, so 40 was too few to verify "all targets are in the vendor's own ranges"; triage still puts only
#: the first 40 into its prompt.
SYN_TARGETS_KEPT = 200


def ip(value):
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def parse_conntrack(text, lan='10.0.1.0/24'):
    net = ipaddress.ip_network(lan)
    clients = {}
    ingress = collections.Counter()
    rows = valid = hairpin = lan_routed = 0
    peers=[]
    for line in text.splitlines():
        if not line.strip():
            continue
        rows += 1
        srcs = re.findall(r'\bsrc=(\S+)', line)
        dsts = re.findall(r'\bdst=(\S+)', line)
        ports = re.findall(r'\bdport=(\d+)', line)
        proto = re.search(r'\b(tcp|udp|icmp|icmpv6)\b', line)
        if len(srcs) < 2 or len(dsts) < 2 or not proto:
            continue
        a, dest, reply = ip(srcs[0]), ip(dsts[0]), ip(srcs[1])
        if not a or not dest or not reply:
            continue
        valid += 1
        is_lan = a.version == net.version and a in net
        reply_is_lan = reply.version == net.version and reply in net
        if is_lan:
            lan_routed += 1
            client = clients.setdefault(str(a), {'table_rows':0, 'external_flows':0, 'syn_sent':0,
                       'active_external_flows':0, 'states':collections.Counter(),
                       'destinations':collections.Counter(), 'ports':collections.Counter(),
                       'protocols':collections.Counter(), 'failed_ports':collections.defaultdict(set), 'failed_hosts':collections.defaultdict(set),
                       'syn_targets':[]})
            client['table_rows'] += 1
            if dest.is_global and reply_is_lan:
                # LAN -> own WAN address -> LAN server is NAT hairpin, not an external destination.
                hairpin += 1
                continue
            if not dest.is_global or dest.is_multicast:
                continue
            client['external_flows'] += 1
            state_match = re.search(r'\b(ESTABLISHED|SYN_SENT|SYN_RECV|TIME_WAIT|CLOSE_WAIT|FIN_WAIT|LAST_ACK|CLOSE)\b', line)
            state = state_match.group(1) if state_match else proto.group(1).upper()
            client['states'][state] += 1
            port=int(ports[0]) if ports else None
            sports = re.findall(r'\bsport=(\d+)', line)
            # Keep protocol + local source port: known-pattern matching must recognise "UDP fan-out from a single source port", not just the remote port
            peers.append({'client_ip':str(a),'target_ip':str(dest),'port':port,'state':state,
                          'proto':proto.group(1),'sport':int(sports[0]) if sports else None})
            # Conntrack retains closed TCP tuples. They are not concurrent active sessions.
            active = proto.group(1) != 'tcp' or state in ('ESTABLISHED','SYN_SENT','SYN_RECV')
            if not active:
                continue
            client['active_external_flows'] += 1
            if 'SYN_SENT' in line and port is not None:
                client['failed_ports'][str(dest)].add(port)
                client['failed_hosts'][port].add(str(dest))
                if len(client['syn_targets']) < SYN_TARGETS_KEPT:
                    client['syn_targets'].append({'ip':str(dest),'port':port})
            client['syn_sent'] += int('SYN_SENT' in line)
            client['destinations'][str(dest)] += 1
            client['protocols'][proto.group(1)] += 1
            if ports:
                client['ports'][int(ports[0])] += 1
        elif a.is_global and reply_is_lan:
            ingress[(str(a), str(reply), int(ports[0]) if ports else None, proto.group(1))] += 1
    summary = []
    for address, values in sorted(clients.items(), key=lambda v: -v[1]['external_flows']):
        summary.append({'client_ip':address, 'table_rows':values['table_rows'],
                        'external_flows':values['external_flows'], 'tcp_syn_sent':values['syn_sent'],
                        'active_external_flows':values['active_external_flows'],
                        'external_connection_states':dict(values['states']),
                        'unique_external_ips':len(values['destinations']),
                        'unique_external_ports':len(values['ports']),
                        'max_syn_sent_ports_one_host':max((len(x) for x in values['failed_ports'].values()),default=0),
                        'max_syn_sent_hosts_one_port':max((len(x) for x in values['failed_hosts'].values()),default=0),
                        'protocols':dict(values['protocols']),
                        'top_external_ports':[{'port':port,'flows':count} for port,count in values['ports'].most_common(8)],
                        'top_external_ips':[{'ip':address,'flows':count} for address,count in values['destinations'].most_common(3)],
                        'syn_sent_targets':values['syn_targets']})
    return {'table_rows':rows, 'parseable_rows':valid, 'lan_origin_rows':lan_routed,
            'client_ip_count':len(clients), 'nat_hairpin_rows':hairpin, 'clients':summary, '_outbound_peers':peers,
            'top_inbound_public_sources':[{'source_public_ip':a,'target_lan_ip':d,'public_port':p,
                  'protocol':pr,'flows':count} for (a,d,p,pr),count in ingress.most_common(15)],
            'interpretation':'IPv4 router-tracked connection snapshots; counts are flows, NOT traffic bytes or all devices',
            'offload_and_expired_short_flow_coverage_verified':False}


def collect(settings, command):
    rc, out, err = command(settings['ssh_argv'] + ['read-conntrack'], timeout=12)
    if rc:
        return {'ok':False, 'error':'router SSH collector failed', 'rc':rc, 'detail':err}
    summary = parse_conntrack(out, settings.get('lan_subnet','10.0.1.0/24'))
    if summary['parseable_rows'] == 0:
        return {'ok':False, 'error':'no parseable conntrack records', 'table_rows':summary['table_rows']}
    return {'ok':True, **summary}


def review(snapshot, settings):
    issues = []
    if not snapshot.get('ok'):
        return [{'level':'WARNING','kind':'router_connection_collection_incomplete','details':snapshot}]
    for client in snapshot['clients']:
        baseline = settings.get('initial_external_flow_counts',{}).get(client['client_ip'],0)
        reasons = []
        if client.get('max_syn_sent_ports_one_host',0)>=15 or client.get('max_syn_sent_hosts_one_port',0)>=25:
            issues.append({'level':'REVIEW','kind':'router_incomplete_tcp_scan_pattern',
                'details':{'client_ip':client['client_ip'],'ports_one_host':client.get('max_syn_sent_ports_one_host',0),
                           'hosts_one_port':client.get('max_syn_sent_hosts_one_port',0),
                           # Targets that never completed a handshake (IP / port); triage uses them to look up ownership (Microsoft / Apple / unknown ASN)
                           'syn_sent_targets':client.get('syn_sent_targets',[])[:SYN_TARGETS_KEPT],
                           'syn_sent_total':client.get('tcp_syn_sent',0),
                           'note':'Adapted Zeek scan heuristic using pending SYN snapshots, not final packet-level failures'}})
        active_flows = client.get('active_external_flows',client['external_flows'])
        if active_flows >= max(settings.get('active_flow_review_floor',1000), baseline*4):
            reasons.append('active external flow count above initial baseline and review floor')
        if client['unique_external_ips'] >= settings.get('distinct_ip_review_floor',200):
            reasons.append('active connections to at least 200 distinct external IPs in one snapshot')
        if client['unique_external_ports'] >= 20:
            reasons.append('at least 20 external destination ports in one snapshot')
        if client['tcp_syn_sent'] >= 100:
            reasons.append('at least 100 incomplete outgoing TCP handshakes in one snapshot')
        if reasons:
            issues.append({'level':'REVIEW','kind':'router_client_connection_pattern_to_review',
                           'details':{'client_ip':client['client_ip'],'reasons':reasons,
                                      'external_flows':client['external_flows'],
                                      'active_external_flows':active_flows,
                                      'initial_external_flows':baseline,
                                      'note':'Could be normal development, downloads or retries; not a compromise verdict'}})
        elif client['external_flows'] >= max(200, baseline*4) or client['unique_external_ips'] >= 80:
            issues.append({'level':'INFO','kind':'router_client_connection_volume_increase',
                           'details':{'client_ip':client['client_ip'],
                                      'external_flows':client['external_flows'],
                                      'active_external_flows':active_flows,
                                      'note':'Volume alone is recorded quietly; retained closed connections are not active sessions'}})
    return issues
