import copy
import json
from pathlib import Path
import unittest
from unittest import mock
import monitor

CFG = json.loads((Path(__file__).parent/'config.json').read_text())
KEY = 'SHA256:MqlF8Kr3pn3OZYmHqKvVyk0hgduJo+7BCMPi/WwqsT8'


def fixture():
    baseline = {'listeners': [], 'files': {}, 'ssh_key_fingerprints': [KEY],
                'neighbor_macs': [], 'infrastructure_macs': {'10.0.1.1':'00:11:22:f2:16:7b'}}
    sample = {'listeners': [], 'files': {}, 'connections': [], 'neighbors': [], 'counters': {},
              'services': {x:'active' for x in ['ufw','fail2ban','unattended-upgrades','cron']},
              'collection_errors': {}, 'missed_window': False, 'probes': [],
              'router_connections': {'ok':True,'clients':[]},'threat_feed':{'ok':True},'threat_hits':[],
              'ubuntu4': {'ok':True,'services':{'ufw':'active','fail2ban':'active'},'running':True,'image':'tesla/fleet-telemetry:v0.9.5','handshake_failures':0},
              'journal': {x:{'records': [], 'coverage': {'rc':0,'cap_reached':False}} for x in ['ssh','kernel','fail2ban']}}
    return sample, baseline


def run(sample, baseline, previous=None):
    return monitor.analyse(sample, baseline, previous or {}, CFG, 1000)


class DetectionTests(unittest.TestCase):
    def test_ss_ipv6_and_ephemeral_udp(self):
        data = ('tcp LISTEN 0 128 [::]:22 [::]:*\n'
                'tcp LISTEN 0 128 [::1]:6391 [::]:*\n'
                'tcp LISTEN 0 128 127.0.0.1:3000 0.0.0.0:*\n'
                'udp UNCONN 0 0 0.0.0.0:5353 0.0.0.0:*\n'
                'udp UNCONN 0 0 0.0.0.0:49471 0.0.0.0:*')
        self.assertEqual(monitor.listeners(data), [{'protocol':'tcp','address':'::','port':22},
                                                  {'protocol':'udp','address':'0.0.0.0','port':5353}])

    def test_endpoint_strips_brackets_and_interface(self):
        self.assertEqual(monitor.endpoint('[fd7a::a404]%tailscale0:50077'), ('fd7a::a404', 50077))

    def test_tailscale0_only_listeners_are_internal(self):
        data = ('tcp LISTEN 0 4096 100.' '100.164.3%tailscale0:44349 0.0.0.0:*\n'
                'tcp LISTEN 0 4096 [fd7a:115c:a1e0::a404]%tailscale0:50077 [::]:* users:(("tailscaled",pid=1,fd=9))\n')
        self.assertEqual(monitor.listeners(data), [])

    def test_tailnet_exceptions_still_reported(self):
        data = ('tcp LISTEN 0 4096 100.' '100.164.3%tailscale0:8080 0.0.0.0:* users:(("evil",pid=2,fd=3))\n'
                'tcp LISTEN 0 4096 0.0.0.0:44349 0.0.0.0:*\n'
                'tcp LISTEN 0 4096 [::]:50077 [::]:*\n'
                'tcp LISTEN 0 4096 10.0.1.6%tailscale0:9 0.0.0.0:*\n')
        self.assertEqual([x['port'] for x in monitor.listeners(data)], [9, 8080, 44349, 50077])

    def test_new_external_listener_and_watched_file_changes(self):
        s,b = fixture();s['listeners'] = [{'protocol':'tcp','address':'0.0.0.0','port':27017}]
        b['files'] = {'keys':{'readable':True,'sha256':'a'}};s['files'] = {'keys':{'readable':True,'sha256':'b'}}
        kinds = {a['kind'] for a in run(s,b)['alerts']}
        self.assertEqual(kinds, {'new_non_loopback_listener','watched_file_changed_or_unreadable'})

    def test_public_mcp_gateway_listener_is_registered_baseline(self):
        # Fails if config.json drops the public MCP gateway from expected_listeners, or analyse stops honouring
        # expected_listeners (gateway 10.0.1.6:18765 must not raise a new-listener alert); rebinding the same port to
        # 0.0.0.0 must still alert, and inbound traffic from NPM is not an outbound scan
        s,b = fixture();s['listeners'] = [{'protocol':'tcp','address':'10.0.1.6','port':18765}]
        self.assertEqual(run(s,b)['alerts'], [])
        s['listeners'] = [{'protocol':'tcp','address':'0.0.0.0','port':18765}]
        self.assertEqual({a['kind'] for a in run(s,b)['alerts']}, {'new_non_loopback_listener'})
        self.assertIn(18765, CFG['local_inbound_service_ports'])

    def test_model_panel_api_lan_listener_is_registered_baseline(self):
        # Red if: config.json drops the model panel entry 10.0.1.6:18766 (after release it pushes "new external listener"); rebinding to 0.0.0.0 must still report
        s,b = fixture();s['listeners'] = [{'protocol':'tcp','address':'10.0.1.6','port':18766}]
        self.assertEqual(run(s,b)['alerts'], [])
        s['listeners'] = [{'protocol':'tcp','address':'0.0.0.0','port':18766}]
        self.assertEqual({a['kind'] for a in run(s,b)['alerts']}, {'new_non_loopback_listener'})
        self.assertIn(18766, CFG['local_inbound_service_ports'])

    def test_pool_notify_tailnet_listener_is_registered_baseline(self):
        # Red if: config.json drops pool-notify 10.100.0.1:8780 from expected_listeners (registration required,
        # no more "new external listener" reports), or the registration is loosened to the whole port / other addresses; same port rebound to 0.0.0.0 and another new port nearby (8766) are still reported
        s,b = fixture();s['listeners'] = [{'protocol':'tcp','address':'10.100.0.1','port':8780}]
        self.assertEqual(run(s,b)['alerts'], [])
        s['listeners'] = [{'protocol':'tcp','address':'0.0.0.0','port':8780},
                          {'protocol':'tcp','address':'10.100.0.1','port':8766},
                          {'protocol':'udp','address':'10.100.0.1','port':8780}]
        flagged = [a['details'] for a in run(s,b)['alerts'] if a['kind'] == 'new_non_loopback_listener']
        self.assertEqual(sorted((x['protocol'], x['address'], x['port']) for x in flagged),
                         [('tcp','0.0.0.0',8780), ('tcp','10.100.0.1',8766), ('udp','10.100.0.1',8780)])
        entry = [x for x in CFG['expected_listeners'] if x['port'] == 8780]
        self.assertEqual(len(entry), 1);self.assertIn('pool-notify', entry[0]['note'])
        self.assertIn(8780, CFG['local_inbound_service_ports'])

    def test_failed_ssh_and_unrecognized_success(self):
        s,b = fixture();s['journal']['ssh']['records'] = [
          {'message':'Failed password for invalid user blocktest from 203.0.113.20 port '+str(4000+i)+' ssh2'} for i in range(10)]
        s['journal']['ssh']['records'].append({'message':'Accepted publickey for alex from 203.0.113.20 port 45 ssh2: ED25519 SHA256:UNKNOWN'})
        kinds = {a['kind'] for a in run(s,b)['alerts']}
        self.assertIn('ssh_success_outside_baseline', kinds);self.assertIn('repeated_ssh_failure_logs', kinds)

    def test_known_key_many_automation_connections_do_not_alarm(self):
        s,b = fixture();s['journal']['ssh']['records'] = [
          {'message':'Accepted publickey for alex from 10.0.1.1 port 44 ssh2: RSA '+KEY} for _ in range(150)]
        result = run(s,b);self.assertEqual(result['alerts'], [])
        self.assertEqual(result['ssh_success_counts']['publickey alex 10.0.1.1'],150)

    def test_multicast_igmp_is_not_port_scan(self):
        s,b = fixture();s['journal']['kernel']['records'] = [
          {'message':'[UFW BLOCK] SRC=10.0.1.237 DST=224.0.0.251 PROTO=2'} for _ in range(60)]
        result = run(s,b);self.assertEqual(result['alerts'], []);self.assertEqual(result['ignored_multicast_log_events'],60)

    def test_blocked_many_unicast_ports_are_review(self):
        s,b = fixture();s['journal']['kernel']['records'] = [
          {'message':'[UFW BLOCK] SRC=10.0.1.80 DST=10.0.1.6 PROTO=TCP DPT='+str(p)} for p in range(100,115)]
        self.assertIn('possible_probe_of_this_host', {a['kind'] for a in run(s,b)['alerts']})

    def test_repeated_probe_failure_and_log_truncation_not_clean(self):
        s,b = fixture();s['probes'] = [{'name':'NAS','ok':False,'error':'TimeoutError'}]
        s['journal']['ssh']['coverage']['cap_reached'] = True
        first = run(s,b);self.assertNotIn('critical_service_probe_failed_twice',{a['kind'] for a in first['alerts']})
        second = run(s,b,{'probe_failures':{'NAS':1}})
        self.assertEqual({a['kind'] for a in second['alerts']},{'critical_service_probe_failed_twice','journal_coverage_incomplete'})

    def test_ipv6_external_connection_parsing_and_loopback(self):
        c = monitor.connections('ESTAB 0 0 [fd4b::1]:52000 [2606:4700::1111]:443\nESTAB 0 0 127.0.0.1:55000 127.0.0.1:3080')
        self.assertEqual(len(c),1);self.assertEqual(c[0]['remote'],'2606:4700::1111');self.assertEqual(c[0]['remote_port'],443)

    def test_inbound_ssh_ephemeral_ports_not_outbound_scan(self):
        s,b = fixture();s['connections'] = [{'state':'ESTAB','local':'10.0.1.6','local_port':22,
                                            'remote':'10.0.1.1','remote_port':40000+p} for p in range(20)]
        self.assertEqual(run(s,b)['alerts'],[])

    def test_infrastructure_mac_change_and_counter_reset(self):
        s,b = fixture();s['neighbors'] = [{'dst':'10.0.1.1','lladdr':'00:aa:bb:1c:ae:0c'}]
        s['counters'] = {'eth0':{'rx_bytes':5,'tx_bytes':10}}
        result = run(s,b,{'checked_at_epoch':900,'counters':{'eth0':{'rx_bytes':500,'tx_bytes':1000}}})
        self.assertEqual(result['interface_average_mbps'],{})
        self.assertIn('infrastructure_neighbor_mac_changed',{a['kind'] for a in result['alerts']})

    def test_missing_security_service_is_not_clean(self):
        s,b = fixture();s['services']['ufw']='inactive'
        self.assertEqual(run(s,b)['alerts'][0]['kind'],'security_service_not_active')

    def test_expected_closed_probe_rejects_successful_connection(self):
        item = {'name':'blocked','host':'10.0.1.253','port':5900,'expect_blocked':True}
        with mock.patch('monitor.socket.create_connection'):
            self.assertFalse(monitor.probe(item)['ok'])
        with mock.patch('monitor.socket.create_connection',side_effect=TimeoutError):
            self.assertTrue(monitor.probe(item)['ok'])
        with mock.patch('monitor.socket.create_connection',side_effect=ConnectionRefusedError):
            self.assertTrue(monitor.probe(item)['ok'])

    def test_https_probe_path_and_expected_status(self):
        item = {'name':'t','host':'h','port':443,'sni':'x.example','path':'/a','expect_status':404}
        for status,ok in ((404,True),(200,False)):
            tls = mock.MagicMock();tls.recv.return_value = ('HTTP/1.1 %d X\r\n' % status).encode()
            with mock.patch('monitor.socket.create_connection'), \
                 mock.patch('monitor.ssl.create_default_context') as ctx:
                ctx.return_value.wrap_socket.return_value.__enter__.return_value = tls
                self.assertEqual(monitor.probe(item)['ok'],ok)
            self.assertIn(b'GET /a HTTP/1.1',tls.sendall.call_args[0][0])

    def test_tesla_probes_in_config(self):
        cfg = json.loads((Path(monitor.__file__).parent/'config.json').read_text())
        t = {p['path']:p['expect_status'] for p in cfg['probes'] if p.get('sni')=='tesla.home.example'}
        self.assertEqual(t,{'/':404,'/auth/callback':200,'/.well-known/appspecific/com.tesla.3p.public-key.pem':200})

    def test_router_error_surfaces_in_host_report(self):
        s,b = fixture();s['router_connections']={'ok':False,'error':'denied'}
        self.assertEqual(run(s,b)['alerts'][0]['kind'],'router_connection_collection_incomplete')

    def test_new_cdn_ip_does_not_mean_attack(self):
        s,b = fixture();s['connections'] = [{'state':'ESTAB','local':'10.0.1.6','local_port':52222,
                                            'remote':'1.1.1.1','remote_port':443}]
        self.assertEqual(run(s,b)['alerts'],[])
