import copy
import ipaddress
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
import bark_notify
import log_retention
import threat_feed
import router_monitor
import monitor
from test_monitor import fixture,run


class BarkTests(unittest.TestCase):
    def setUp(self):
        self.calls=[];self.settings={'review_consecutive_checks':2,'reminder_seconds':21600}
        self.sender=lambda title,body,level:self.calls.append((title,body,level)) or {'ok':True}
        self.alert={'level':'WARNING','kind':'ssh_success_outside_baseline','details':{'source':'1.1.1.1'}}

    def test_warning_immediate_repeat_deduplicated_and_reminder(self):
        result,state=bark_notify.dispatch([self.alert],{},self.settings,1000,self.sender)
        self.assertEqual(len(self.calls),1)
        result,state=bark_notify.dispatch([self.alert],state,self.settings,1300,self.sender)
        self.assertEqual(len(self.calls),1)
        result,state=bark_notify.dispatch([self.alert],state,self.settings,22600,self.sender)
        self.assertEqual(len(self.calls),2)

    def test_review_two_polls_and_passive_recovery(self):
        a={**self.alert,'level':'REVIEW'}
        result,state=bark_notify.dispatch([a],{},self.settings,1000,self.sender);self.assertEqual(self.calls,[])
        result,state=bark_notify.dispatch([a],state,self.settings,1300,self.sender);self.assertEqual(len(self.calls),1)
        result,state=bark_notify.dispatch([],state,self.settings,1600,self.sender)
        self.assertEqual(len(self.calls),1)        # no recovery push right after it disappears; it must stay gone for a full hour
        result,state=bark_notify.dispatch([],state,self.settings,1600+3600,self.sender)
        self.assertEqual(self.calls[-1][2],'passive');self.assertEqual(state['incidents'],{})

    def test_changed_counts_do_not_create_another_incident(self):
        a={'level':'WARNING','kind':'repeat','details':{'source':'1.1.1.1','log_events':10}}
        z=copy.deepcopy(a);z['details']['log_events']=20
        self.assertEqual(bark_notify.incident_key(a),bark_notify.incident_key(z))

    def test_service_identity_and_recovery_are_understandable(self):
        a={'level':'WARNING','kind':'critical_service_probe_failed_twice',
           'details':{'name':'Mongo TCP','host':'10.0.1.4','port':27017}}
        z=copy.deepcopy(a);z['details']['name']='Other TCP';z['details']['host']='10.0.1.5'
        self.assertNotEqual(bark_notify.incident_key(a),bark_notify.incident_key(z))
        result,state=bark_notify.dispatch([a],{},self.settings,1000,self.sender)
        self.assertIn('Mongo TCP',self.calls[-1][1]);self.assertIn('10.0.1.4',self.calls[-1][1])
        result,state=bark_notify.dispatch([],state,self.settings,1300,self.sender)
        result,state=bark_notify.dispatch([],state,self.settings,1300+3600,self.sender)
        self.assertEqual(len(self.calls),2);self.assertIn('恢复',self.calls[-1][0])  # Chinese recovery push title
        self.assertIn('Mongo TCP',self.calls[-1][1]);self.assertIn('27017',self.calls[-1][1])

    def test_failed_delivery_retries_and_no_silent_success(self):
        bad=lambda *args:{'ok':False,'reason':'offline'}
        result,state=bark_notify.dispatch([self.alert],{},self.settings,1000,bad)
        self.assertTrue(result['delivery_failed']);self.assertFalse(next(iter(state['incidents'].values()))['notified'])
        result,state=bark_notify.dispatch([self.alert],state,self.settings,1300,self.sender)
        self.assertEqual(len(self.calls),1)

    def test_failed_delivery_of_resolved_issue_sends_recovery(self):
        result,state=bark_notify.dispatch([self.alert],{},self.settings,1000,lambda *a:{'ok':False})
        result,state=bark_notify.dispatch([],state,self.settings,1300,self.sender)
        result,state=bark_notify.dispatch([],state,self.settings,1300+3600,self.sender)
        self.assertEqual(len(self.calls),1);self.assertEqual(self.calls[0][2],'passive')

    def test_info_is_quiet_and_gap_resets_low_confidence(self):
        result,state=bark_notify.dispatch([{**self.alert,'level':'INFO'}],{},self.settings,1000,self.sender)
        self.assertEqual(self.calls,[])
        a={**self.alert,'level':'REVIEW'}
        result,state=bark_notify.dispatch([a],{},self.settings,1000,self.sender)
        result,state=bark_notify.dispatch([a],state,self.settings,2000,self.sender)
        self.assertEqual(self.calls,[])

    def test_transport_exception_does_not_expose_key(self):
        def bad(*a):raise RuntimeError('SECRET_DEVICE_KEY http://privateendpoint')
        result,state=bark_notify.dispatch([self.alert],{},self.settings,1000,bad)
        self.assertNotIn('SECRET_DEVICE_KEY',json.dumps(result))
        self.assertNotIn('privateendpoint',json.dumps(result))


class RetentionTests(unittest.TestCase):
    def test_age_capacity_and_foreign_files(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);now=time.time()
            old=root/'2026-08-01.jsonl';old.write_text('{}\n')
            import os
            os.utime(old,(now-31*86400,now-31*86400))
            a=root/'2026-10-12.jsonl';a.write_text('{}\n'*10);os.utime(a,(now-1,now-1))
            c=root/'2026-10-13.jsonl';c.write_text('{}\n'*10)
            foreign=root/'keep.jsonl';foreign.write_text('keep')
            result=log_retention.cleanup(root,now,days=30,total_bytes=40,daily_bytes=100)
            self.assertFalse(old.exists());self.assertFalse(a.exists());self.assertTrue(c.exists());self.assertTrue(foreign.exists())
            self.assertLessEqual(result['remaining_bytes'],40)

    def test_daily_trim_keeps_complete_json_lines(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);p=root/'2026-10-13.jsonl';p.write_text(''.join(json.dumps({'n':n})+'\n' for n in range(100)))
            result=log_retention.cleanup(root,time.time(),daily_bytes=200,total_bytes=1000)
            self.assertEqual(result['trimmed_files'],1)
            values=[json.loads(l)['n'] for l in p.read_text().splitlines()]
            self.assertEqual(values[-1],99);self.assertGreater(values[0],0)


class FeedAndRuleTests(unittest.TestCase):
    def test_cidr_match_exclusions_and_dedup(self):
        nets=[(ipaddress.ip_network('1.10.16.0/20'),'SBL-test')]
        peers=[{'client_ip':'10.0.1.57','target_ip':'1.10.16.1','port':443}]*2
        self.assertEqual(len(threat_feed.match(peers,nets)),1)
        self.assertEqual(threat_feed.match(peers,nets,['1.10.16.1/32']),[])
        self.assertEqual(threat_feed.match([{'client_ip':'10.0.1.57','target_ip':'8.8.8.8','port':53}],nets),[])

    def test_invalid_feed_and_default_route_rejected(self):
        with self.assertRaises(ValueError):threat_feed.decode(b'garbage')
        with self.assertRaises(ValueError):threat_feed.decode(b'{"cidr":"0.0.0.0/0"}\n{"type":"metadata","timestamp":1}')

    def test_feed_cached_daily_and_stale_is_not_clean(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);now=1000000
            (root/'spamhaus-drop-v4.jsonl').write_text('{"cidr":"1.10.16.0/20","sblid":"SBL-test"}\n'+json.dumps({'type':'metadata','timestamp':now-10,'copyright':'test'})+'\n')
            (root/'spamhaus-drop-downloaded.json').write_text(json.dumps({'downloaded_epoch':now-10}))
            with mock.patch('threat_feed.urllib.request.urlopen',side_effect=AssertionError('must not refetch')):
                nets,status=threat_feed.load({'cache_directory':td},now);self.assertTrue(status['ok']);self.assertEqual(len(nets),1)
            (root/'spamhaus-drop-downloaded.json').write_text(json.dumps({'downloaded_epoch':now-400000,'last_attempt_epoch':now-10}))
            nets,status=threat_feed.load({'cache_directory':td},now);self.assertFalse(status['ok']);self.assertEqual(nets,[])

    def _feed(self,td,now,pub,downloaded,**rec):
        root=Path(td)
        (root/'spamhaus-drop-v4.jsonl').write_text('{"cidr":"1.10.16.0/20","sblid":"SBL-test"}\n'+json.dumps({'type':'metadata','timestamp':pub})+'\n')
        (root/'spamhaus-drop-downloaded.json').write_text(json.dumps({'downloaded_epoch':downloaded,**rec}))

    def test_upstream_late_is_minor_not_risk_and_retries_every_3h(self):
        # Fails if the upstream_late distinction or the 3h retry is removed
        now=1000000;raw=('{"cidr":"1.10.16.0/20","sblid":"SBL-test"}\n'+json.dumps({'type':'metadata','timestamp':now-81*3600})+'\n').encode()
        class R:
            headers={'Cache-Control':'max-age=60'}
            def __enter__(s):return s
            def __exit__(s,*a):return False
            def read(s,n):return raw
        with tempfile.TemporaryDirectory() as td:
            self._feed(td,now,now-81*3600,now-4*3600,last_attempt_epoch=now-4*3600)
            with mock.patch('threat_feed.urllib.request.urlopen',return_value=R()) as u:
                nets,status=threat_feed.load({'cache_directory':td},now)
            self.assertEqual(u.call_count,1)
            self.assertFalse(status['ok']);self.assertEqual(status['stale_reason'],'upstream_late');self.assertIsNone(status['download_error'])
            self.assertEqual(len(nets),1)
            with mock.patch('threat_feed.urllib.request.urlopen',side_effect=AssertionError('must not refetch within 3h')):
                threat_feed.load({'cache_directory':td},now+3600)
            s,b=fixture();s['threat_feed']=status
            r={a['kind'] for a in run(s,b)['alerts']}
            self.assertIn('threat_feed_upstream_late',r);self.assertNotIn('threat_feed_unavailable_or_stale',r)
            import bark_notify
            self.assertIn('threat_feed_upstream_late',bark_notify.OPS_KINDS)

    def test_download_failure_is_our_problem_with_download_error(self):
        now=1000000
        with tempfile.TemporaryDirectory() as td:
            self._feed(td,now,now-81*3600,now-80*3600,last_attempt_epoch=now-4*3600)
            with mock.patch('threat_feed.urllib.request.urlopen',side_effect=OSError('down')):
                nets,status=threat_feed.load({'cache_directory':td},now)
            self.assertFalse(status['ok']);self.assertEqual(status['stale_reason'],'fetch_failed');self.assertEqual(status['download_error'],'OSError');self.assertEqual(nets,[])
            s,b=fixture();s['threat_feed']=status
            kinds={a['kind'] for a in run(s,b)['alerts']}
            self.assertIn('threat_feed_unavailable_or_stale',kinds);self.assertNotIn('threat_feed_upstream_late',kinds)

    def test_auth_duplicate_logs_count_one_connection(self):
        s,b=fixture();s['journal']['ssh']['records']=[{'message':'Invalid user bad from 1.1.1.1 port 4000'}, {'message':'Failed password for invalid user bad from 1.1.1.1 port 4000 ssh2'}]
        result=run(s,b);self.assertEqual(result['ssh_failed_connection_counts']['1.1.1.1'],1)
        self.assertNotIn('repeated_ssh_failure_logs',{a['kind'] for a in result['alerts']})

    def test_sigma_protocol_anomaly_and_threat_hit_are_warnings(self):
        s,b=fixture();s['journal']['ssh']['records']=[{'message':'error: Corrupted MAC on input [preauth]'}]
        s['threat_hits']=[{'client_ip':'10.0.1.57','target_ip':'1.10.16.1','cidr':'1.10.16.0/20','port':443}]
        kinds={a['kind'] for a in run(s,b)['alerts']}
        self.assertEqual(kinds,{'suspicious_ssh_protocol_errors','outbound_contact_with_spamhaus_drop_network'})

    def test_syn_only_drop_contact_is_info_not_warning(self):
        # Fails if everything reverts to WARNING, or match stops aggregating established connections with the same key
        nets=[(ipaddress.ip_network('1.10.16.0/20'),'SBL1')]
        mk=lambda st:[{'client_ip':'10.0.1.108','target_ip':'1.10.16.1','port':443,'state':st}]
        h=threat_feed.match(mk('SYN_SENT'),nets);self.assertFalse(h[0]['established'])
        self.assertTrue(threat_feed.match(mk('ESTABLISHED'),nets)[0]['established'])
        self.assertTrue(threat_feed.match(mk(None),nets)[0]['established'])
        self.assertTrue(threat_feed.match(mk('SYN_SENT')+mk('ESTABLISHED'),nets)[0]['established'])
        s,b=fixture();s['threat_hits']=h
        self.assertEqual({a['kind']:a['level'] for a in run(s,b)['alerts']},{'outbound_syn_only_contact_with_spamhaus_drop_network':'INFO'})
        s['threat_hits']=threat_feed.match(mk('ESTABLISHED'),nets)
        self.assertEqual({a['level'] for a in run(s,b)['alerts']},{'WARNING'})

    def test_syn_scan_heuristics_do_not_match_normal_https_sessions(self):
        from test_router_monitor import row
        txt='\n'.join(row('10.0.1.57','8.8.8.8','8.8.8.8',p,'SYN_SENT') for p in range(100,115))
        snap={'ok':True,**router_monitor.parse_conntrack(txt)}
        self.assertIn('router_incomplete_tcp_scan_pattern',{a['kind'] for a in router_monitor.review(snap,{})})
        txt='\n'.join(row('10.0.1.57','8.8.8.8','8.8.8.8',p,'ESTABLISHED') for p in range(100,115))
        snap={'ok':True,**router_monitor.parse_conntrack(txt)}
        self.assertNotIn('router_incomplete_tcp_scan_pattern',{a['kind'] for a in router_monitor.review(snap,{})})


if __name__=='__main__':unittest.main()
