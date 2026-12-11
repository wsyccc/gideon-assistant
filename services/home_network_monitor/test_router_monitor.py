import unittest
import router_monitor as r


def row(src,dst,reply,port=443,state='ESTABLISHED'):
    return f'ipv4 2 tcp 6 114 {state} src={src} dst={dst} sport=12345 dport={port} src={reply} dst=66.183.67.95 sport={port} dport=12345 [ASSURED] mark=0 use=1'


class RouterTests(unittest.TestCase):
    def test_original_tuple_and_multiple_devices(self):
        text=row('10.0.1.57','8.8.8.8','8.8.8.8')+'\n'+row('10.0.1.8','1.1.1.1','1.1.1.1',22)
        s=r.parse_conntrack(text);self.assertEqual(s['client_ip_count'],2)
        self.assertEqual(s['clients'][0]['external_flows'],1);self.assertEqual(s['clients'][0]['top_external_ports'][0]['port'],443)

    def test_nat_hairpin_does_not_count_as_external(self):
        s=r.parse_conntrack(row('10.0.1.160','66.183.67.95','10.0.1.4'))
        self.assertEqual(s['nat_hairpin_rows'],1);self.assertEqual(s['clients'][0]['external_flows'],0)

    def test_inbound_is_not_assigned_to_external_source_as_lan_device(self):
        s=r.parse_conntrack(row('8.8.8.8','66.183.67.95','10.0.1.6',5010))
        self.assertEqual(s['client_ip_count'],0);self.assertEqual(s['top_inbound_public_sources'][0]['target_lan_ip'],'10.0.1.6')

    def test_unparsed_or_invalid_records_are_not_claimed_clean(self):
        s=r.collect({'ssh_argv':['fixture']},lambda *a,**kw:(0,'garbage',''))
        self.assertFalse(s['ok']);self.assertEqual(r.review(s,{})[0]['level'],'WARNING')

    def test_new_cloud_ip_is_not_an_attack_verdict(self):
        s={'ok':True,**r.parse_conntrack(row('10.0.1.57','8.8.8.8','8.8.8.8'))}
        self.assertEqual(r.review(s,{}),[])

    def test_big_connection_growth_is_review_not_automatic_block(self):
        text='\n'.join(row('10.0.1.57','8.8.8.8','8.8.8.8',p) for p in range(100,350))
        s={'ok':True,**r.parse_conntrack(text)};issues=r.review(s,{'initial_external_flow_counts':{'10.0.1.57':20}})
        self.assertEqual(issues[0]['level'],'REVIEW');self.assertEqual(issues[0]['details']['client_ip'],'10.0.1.57')

    def test_closed_connections_are_not_active_or_a_port_scan(self):
        text='\n'.join(row('10.0.1.6','8.8.8.8','8.8.8.8',p,'TIME_WAIT') for p in range(100,800))
        s={'ok':True,**r.parse_conntrack(text)}
        self.assertEqual(s['clients'][0]['active_external_flows'],0)
        self.assertEqual(s['clients'][0]['unique_external_ports'],0)
        self.assertEqual([a['level'] for a in r.review(s,{})],['INFO'])

    def test_normal_https_volume_is_quiet_but_extreme_volume_is_reviewed(self):
        text='\n'.join(row('10.0.1.6','8.8.8.8','8.8.8.8') for _ in range(700))
        s={'ok':True,**r.parse_conntrack(text)}
        self.assertEqual([a['level'] for a in r.review(s,{})],['INFO'])
        s={'ok':True,**r.parse_conntrack(text+'\n'+text)}
        self.assertEqual([a['level'] for a in r.review(s,{})],['REVIEW'])

    def test_multicast_is_not_an_external_destination(self):
        s=r.parse_conntrack(row('10.0.1.6','224.0.0.251','224.0.0.251',5353))
        self.assertEqual(s['clients'][0]['external_flows'],0)

    def test_active_scanning_is_not_suppressed_by_quiet_volume_policy(self):
        text='\n'.join(row('10.0.1.6','8.8.8.8','8.8.8.8',p,'SYN_SENT') for p in range(100,115))
        s={'ok':True,**r.parse_conntrack(text)}
        self.assertIn('router_incomplete_tcp_scan_pattern',{a['kind'] for a in r.review(s,{})})

    def test_router_ssh_failure_is_explicit(self):
        s=r.collect({'ssh_argv':['fixture']},lambda *a,**kw:(255,'','denied'))
        self.assertFalse(s['ok']);self.assertEqual(r.review(s,{})[0]['kind'],'router_connection_collection_incomplete')


if __name__=='__main__':unittest.main()
