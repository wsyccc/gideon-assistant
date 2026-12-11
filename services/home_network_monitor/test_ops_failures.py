"""Failures of the monitor itself are classed as ops issues, not security risks."""
import unittest
from pathlib import Path
import bark_notify
import monitor
from test_monitor import fixture, run


class OpsFailures(unittest.TestCase):
    def setUp(self):
        self.settings={'enabled':True}
        self.calls=[]
        self.sender=lambda title,body,level:self.calls.append((title,body,level)) or {'ok':True}

    def test_collection_timeout_is_ops_not_risk_and_needs_consecutive(self):
        # A collection failure of the monitor itself is not a real risk: push only after N consecutive runs, merged into one, as passive (netsec.minor)
        a=[{'level':'WARNING','kind':'journal_coverage_incomplete','details':{'source':'ssh','rc':-1}},
           {'level':'WARNING','kind':'journal_coverage_incomplete','details':{'source':'kernel','rc':-1}},
           {'level':'WARNING','kind':'collection_incomplete','details':{'listen':'TimeoutExpired'}}]
        state={}
        for i in range(2):
            result,state=bark_notify.dispatch(a,state,self.settings,1000+300*i,self.sender)
            self.assertEqual(self.calls,[])
        result,state=bark_notify.dispatch(a,state,self.settings,1600,self.sender)
        self.assertEqual(len(self.calls),1)           # merged into one push
        self.assertEqual(self.calls[0][2],'passive')  # not active (real risk)
        self.assertNotIn('真风险',self.calls[0][1])  # Chinese push body must not say "real risk"
        # silent after recovery
        result,state=bark_notify.dispatch([],state,self.settings,1900,self.sender)
        self.assertEqual(len(self.calls),1);self.assertEqual(state['ops_incidents'],{})

    def test_ops_alert_never_queued_for_triage(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            st=dict(self.settings,triage={'enabled':True,'queue_dir':d+'/q','decisions_file':d+'/x.json'})
            a=[{'level':'WARNING','kind':'collection_incomplete','details':{'x':'y'}}]
            state={}
            for i in range(3):
                result,state=bark_notify.dispatch(a,state,st,1000+300*i,self.sender)
            self.assertFalse(Path(d+'/q').exists() and list(Path(d+'/q').iterdir()))
            self.assertEqual(self.calls[-1][2],'passive')

    def test_ops_flap_resets_counter(self):
        a=[{'level':'WARNING','kind':'collection_incomplete','details':{'x':'y'}}]
        state={}
        for t,al in [(1000,a),(1300,a),(1600,[]),(1900,a),(2200,a)]:
            result,state=bark_notify.dispatch(al,state,self.settings,t,self.sender)
        self.assertEqual(self.calls,[])

    def test_journal_timeout_retries_once_with_longer_timeout(self):
        calls=[]
        def run_(argv,timeout=8,stdin=None):
            calls.append(timeout)
            return (-1,'','TimeoutExpired') if len(calls)==1 else (0,'{"MESSAGE":"x","__CURSOR":"c"}\n','')
        recs,cov=monitor.messages(['-u','ssh'],0,100,10,run=run_)
        self.assertEqual(len(calls),2);self.assertGreater(calls[1],calls[0])
        self.assertEqual(cov['rc'],0);self.assertTrue(cov['retried']);self.assertEqual(len(recs),1)
        recs,cov=monitor.messages(['-u','ssh'],0,100,10,run=lambda a,timeout=8,stdin=None:(-1,'','TimeoutExpired'))
        self.assertEqual(cov['rc'],-1)

    def test_memory_pressure_alert_lists_top_processes(self):
        s,b=fixture()
        s['memory']={'available_mb':100,'total_mb':3700,'swap_used_mb':3600,'load1':5.4,'top':[{'proc':'claude','rss_mb':900}]}
        al=[a for a in run(s,b)['alerts'] if a['kind']=='server_memory_pressure']
        self.assertEqual(len(al),1);self.assertEqual(al[0]['details']['top'][0]['proc'],'claude')
        s['memory']={'available_mb':2000,'total_mb':3700,'swap_used_mb':100,'load1':0.1,'top':[]}
        self.assertEqual([a for a in run(s,b)['alerts'] if a['kind']=='server_memory_pressure'],[])


if __name__ == '__main__':
    unittest.main()
