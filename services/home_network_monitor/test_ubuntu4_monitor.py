import json
import tempfile
import unittest
from pathlib import Path
import ubuntu4_monitor as u4

CFG = json.loads((Path(__file__).parent / 'config.json').read_text())
LOGS = ('{"msg":"2026/10/21 10:04:53 http: TLS handshake error from 10.0.1.6:37964: tls: client didn\'t provide a certificate\\n"}\n'
        '{"msg":"2026/10/21 10:04:53 http: TLS handshake error from 10.0.1.6:37966: tls: first record does not look like a TLS handshake\\n"}\n'
        '{"msg":"TLS handshake error from 8.8.8.8:1: tls: bad"}\n{"msg":"starting_server"}\n')


def out(ufw='active', f2b='active', running='true', image='tesla/fleet-telemetry:v0.9.5', logs=LOGS):
    return f'ufw={ufw}\nfail2ban={f2b}\nimage={image}\nrunning={running}\nestablished=1\n--logs\n{logs}'


def sample(**kw):
    return {'ok': True, **u4.parse(out(**kw))}


class Ubuntu4Tests(unittest.TestCase):
    def test_parse_counts_handshake_failures_by_source(self):
        # Fails if handshake-failure lines stop being counted, or different sources are merged
        s = u4.parse(out())
        self.assertEqual((s['handshake_failures'], s['handshake_sources']), (3, 2))
        self.assertEqual(s['handshake_top']['10.0.1.6'], 2)

    def test_quiet_when_healthy(self):
        # Healthy sample: no alert when both ufw and fail2ban are active
        self.assertEqual(u4.review(sample(), CFG['ubuntu4']), [])

    def test_ufw_inactive_warns(self):
        # Fails if inactive ufw no longer alerts
        k = [a['kind'] for a in u4.review(sample(ufw='inactive'), CFG['ubuntu4'])]
        self.assertEqual(k, ['ubuntu4_security_service_not_active'])

    def test_fail2ban_inactive_warns(self):
        # Fails if fail2ban is not in require_active
        a = u4.review(sample(f2b='inactive'), CFG['ubuntu4'])
        self.assertEqual([x['details']['service'] for x in a], ['fail2ban'])

    def test_handshake_surge_warns_at_threshold(self):
        # Fails if the threshold check becomes > or is removed
        cfg = dict(CFG['ubuntu4'], handshake_failure_threshold=3)
        self.assertEqual([a['kind'] for a in u4.review(sample(), cfg)], ['fleet_telemetry_handshake_failures_surge'])
        cfg['handshake_failure_threshold'] = 4
        self.assertEqual(u4.review(sample(), cfg), [])

    def test_container_down_and_image_drift(self):
        # Fails if a stopped container / changed image tag is not reported
        k = {a['kind'] for a in u4.review(sample(running='false', image='tesla/fleet-telemetry:v0.9.6'), CFG['ubuntu4'])}
        self.assertEqual(k, {'fleet_telemetry_container_not_running', 'fleet_telemetry_image_changed'})

    def test_upgrade_available_review(self):
        # Fails if a new version is not flagged (or the same version is)
        s = sample(); s['latest_release'] = 'v0.10.0'
        self.assertEqual([a['kind'] for a in u4.review(s, CFG['ubuntu4'])], ['fleet_telemetry_upgrade_available'])
        s['latest_release'] = 'v0.9.5'
        self.assertEqual(u4.review(s, CFG['ubuntu4']), [])

    def test_collect_failure_is_a_warning_not_silence(self):
        # Fails if an ssh failure is treated as "all fine"
        s = u4.collect(CFG['ubuntu4'], lambda a, timeout, stdin: (255, '', 'x'), 1000)
        self.assertEqual(u4.review(s, CFG['ubuntu4'])[0]['kind'], 'ubuntu4_collection_incomplete')

    def test_collect_pipes_fixed_script_over_ssh(self):
        # Fails if the remote script is not piped to sh -s via stdin / the window ignores config
        seen = {}
        def cmd(a, timeout, stdin):
            seen.update(a=a, stdin=stdin)
            return 0, out(), ''
        def no_net(*a, **k):
            raise OSError('sealed')
        with tempfile.TemporaryDirectory() as d:
            s = u4.collect(CFG['ubuntu4'], cmd, 1000, Path(d), fetch=no_net)
        self.assertTrue(s['ok'] and s['latest_release'] is None)
        self.assertEqual(seen['a'][-2:], ['sh', '-s'])
        self.assertIn('docker logs --since 360s', seen['stdin'])
        # Fails if .format eats docker's {{...}} templates (happened on the real host)
        self.assertIn("--format '{{.Config.Image}}'", seen['stdin'])

    def test_latest_release_cached_one_day(self):
        # Fails if cache expiry breaks and GitHub is hit every 5 minutes
        calls = []

        class R:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self, *a): return b'{"tag_name":"v1.2.3"}'

        def fetch(*a, **k):
            calls.append(1)
            return R()
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / 'c.json'
            self.assertEqual(u4.latest_release(c, 1000, fetch), 'v1.2.3')
            self.assertEqual(u4.latest_release(c, 2000, fetch), 'v1.2.3')
        self.assertEqual(len(calls), 1)

    def test_8443_probe_in_baseline_and_wired_into_analyse(self):
        # Fails if the 8443 probe is dropped from the baseline / analyse does not wire in ubuntu4
        self.assertIn(8443, [p['port'] for p in CFG['probes']])
        from test_monitor import fixture, run
        s, b = fixture()
        s['ubuntu4'] = {'ok': False, 'error': 'x'}
        self.assertIn('ubuntu4_collection_incomplete', [a['kind'] for a in run(s, b)['alerts']])


if __name__ == '__main__':
    unittest.main()
