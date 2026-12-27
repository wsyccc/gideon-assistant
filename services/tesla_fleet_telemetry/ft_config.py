#!/usr/bin/env python3
"""Read / write fleet_telemetry_config via the local tesla-http-proxy (signs with the app private key). ⛔ Touches only the vehicles list, fleet_telemetry_config
and read-only vehicle_data (408 when the car is asleep, never wakes it); never sends any vehicle command.
Usage: ft_config.py get | post | errors | tpms [VIN or last four]      Secrets live only in the secret table / local files and are never printed.
With exactly one car on the account the VIN may be omitted; with more than one it is required (⛔ never guess the first).
tpms = read-only tpms_* readings (bar) from vehicle_data?endpoints=vehicle_state, to cross-check the HA tire-pressure entities and recommended pressure."""
import json, os, pathlib, re, shutil, socket, ssl, subprocess, sys, tempfile, time, urllib.request, urllib.error
import pathlib as _pl, sys as _sys
try:  # cron runs the script directly without src on sys.path; tests exec the source without __file__
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / "src"))
except NameError:
    pass
from gideon import secretstore
D = os.environ.get('TESLA_TELEMETRY_RUNDIR') or os.path.expanduser('~/services/tesla-fleet-telemetry')  # run dir (secrets live here, ⛔ never in the repo)
HOST, PORT = 'tesla.home.example', 8443
def _f(sec, delta=None):
    d = {'interval_seconds': sec}
    if delta is not None:
        d['minimum_delta'] = delta
    return d
# Field scope is a design decision; tire pressure was added back later (see ⑨).
# Units: the car pushes RatedRange/Odometer/MilesToArrival in miles, multiplied by 1.609344 on the HA side; tire pressure comes in bar and is converted to psi on HA. Default 300 s; driving / media / arrival 60 s.
FIELDS = {
    # ① battery and range
    'Soc': _f(300, 0.5), 'EnergyRemaining': _f(300, 0.5), 'NominalFullPackEnergyKwh': _f(3600, 0.5), 'RatedRange': _f(300, 1),
    # ② charging
    # Charging state / charge port are rarely changing flags: send on change (1 s), else at 300 s an "unplugged then quickly replugged" Disconnected / port-closed gets throttled
    'DetailedChargeState': _f(1), 'ChargePortDoorOpen': _f(1),
    'ACChargingPower': _f(300, 0.5), 'ChargeAmps': _f(300, 1), 'ChargerVoltage': _f(300, 5),
    'ChargeLimitSoc': _f(300), 'TimeToFullCharge': _f(300, 0.1), 'ACChargingEnergyIn': _f(300, 0.1),
    'ScheduledChargingMode': _f(300),
    # ③ doors, windows, locks
    # Send on change (1 s is Tesla's minimum interval): at 300 s the door-close event was throttled, and once the car slept and disconnected it was never sent
    'DoorState': _f(1), 'FdWindow': _f(1), 'FpWindow': _f(1), 'RdWindow': _f(1), 'RpWindow': _f(1),
    'Locked': _f(1), 'SentryMode': _f(1),
    # ④ temperature
    'InsideTemp': _f(300, 1), 'OutsideTemp': _f(300, 1), 'HvacPower': _f(300),
    # ⑤ odometer and energy use
    'Odometer': _f(300, 1), 'LifetimeEnergyUsed': _f(300, 1), 'LifetimeEnergyChargedKwh': _f(300, 1),
    # ⑥ location
    'LocatedAtHome': _f(300), 'LocatedAtWork': _f(300), 'LocatedAtFavorite': _f(300),
    # ⑦ while driving (60 s)
    'MinutesToArrival': _f(60, 1), 'MilesToArrival': _f(60, 0.5), 'RouteTrafficMinutesDelay': _f(60, 1),
    'ExpectedEnergyPercentAtTripArrival': _f(60, 5),
    'MediaNowPlayingTitle': _f(60), 'MediaNowPlayingArtist': _f(60), 'MediaNowPlayingAlbum': _f(60),
    'MediaNowPlayingStation': _f(60), 'MediaNowPlayingDuration': _f(60), 'MediaNowPlayingElapsed': _f(60, 30000),
    'MediaPlaybackStatus': _f(60), 'MediaPlaybackSource': _f(60), 'MediaAudioVolume': _f(60, 0.5),
    'Gear': _f(60), 'VehicleSpeed': _f(60, 5),
    # ⑧ software (Version interval must be < 21600 s)
    'SoftwareUpdateAvailable': _f(3600), 'SoftwareUpdateVersion': _f(3600), 'Version': _f(21000),
    # ⑨ tire pressure (bar). Once removed because vehicle_data readings were all null; restored once vehicle_data had readings (FL/RL 2.975, FR/RR 3.05).
    # No minimum_delta: readings step by 0.025 bar and must match vehicle_data value for value; 300 s throttle, worst case ~35k messages/month for 4 fields, well within the free tier.
    # TpmsLastSeenPressureTime* not added (None in the same vehicle_data); Telemetry has no field for recommended pressure (checked the official proto) → ha_entities.RCP.
    'TpmsPressureFl': _f(300), 'TpmsPressureFr': _f(300), 'TpmsPressureRl': _f(300), 'TpmsPressureRr': _f(300),
    'TpmsSoftWarnings': _f(300), 'TpmsHardWarnings': _f(300),
}
# Fields that may only be configured if the token has the vehicle_location scope (60 s while driving); without that scope they're skipped, everything else proceeds
LOCATION_FIELDS = {'DestinationName': _f(60), 'DestinationLocation': _f(60)}
def _scp(access_token):
    import base64
    p = access_token.split('.')[1]
    return json.loads(base64.urlsafe_b64decode(p + '=' * (-len(p) % 4))).get('scp') or []
def fields_for(scp):
    if 'vehicle_location' in scp:
        return {**FIELDS, **LOCATION_FIELDS}
    skipped = ', '.join(sorted(LOCATION_FIELDS))
    print('authorization lacks vehicle_location: not configuring ' + skipped + ' (re-authorize via authorize-url first)')
    return dict(FIELDS)
def _proxy_tls(d):
    """The signing proxy listens on 127.0.0.1 only: each run generates a 1-day self-signed certificate in the 700 temp dir d (the old fixed proxy-tls/ cert lasted 30 days,
    and after it expired get / post all failed with CERTIFICATE_VERIFY_FAILED). Returns (cert, key)."""
    cert, key = os.path.join(d, 'proxy-cert.pem'), os.path.join(d, 'proxy-key.pem')
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes',
                    '-keyout', key, '-out', cert, '-days', '1', '-subj', '/CN=localhost',
                    '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1'], check=True, capture_output=True)
    return cert, key
def tpms_of(r):
    """vehicle_data response → its vehicle_state tpms_* keys (bar / bool / time); {} if the structure is wrong."""
    vs = r.get('response', {}).get('vehicle_state') if isinstance(r, dict) and isinstance(r.get('response'), dict) else None
    return {k: v for k, v in sorted(vs.items()) if k.startswith('tpms_')} if isinstance(vs, dict) else {}
def rcp_drift(tp, rcp):
    """Recommended pressure on the car (tpms_rcp_front_value / rear, bar) differs from ha_entities.RCP → one line per axle; unreadable counts too (update RCP after changing tires / cars)."""
    out = []
    for axle in ('front', 'rear'):
        got = tp.get('tpms_rcp_%s_value' % axle)
        if not isinstance(got, (int, float)) or abs(got - rcp[axle]) > 0.001:
            out.append('recommended pressure %s: car %r bar, ha_entities.RCP has %r bar' % (axle, got, rcp[axle]))
    return out
def cfg_summary(r):
    """fleet_telemetry_config readback → one-line summary: synced, field count, Tpms* field names (previously only the first 1500 chars were printed, hiding most of 50+ fields)."""
    resp = r.get('response') if isinstance(r, dict) else None
    if not isinstance(resp, dict):
        return 'CONFIG unreadable: ' + _mask(str(r))[:300]
    f = (resp.get('config') or {}).get('fields') or {}
    return 'CONFIG synced=%s limit_reached=%s fields=%d tpms=%s' % (
        resp.get('synced'), resp.get('limit_reached'), len(f), ','.join(sorted(k for k in f if k.startswith('Tpms'))))
def _rcp():
    import importlib.util
    spec = importlib.util.spec_from_file_location('tesla_ha_entities', pathlib.Path(__file__).with_name('ha_entities.py'))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod.RCP
_VIN = re.compile(r'\b[A-HJ-NPR-Z0-9]{17}\b')
def _mask(text):
    """Mask 17-character VINs as ***last-four before printing (readbacks / errors contain VINs; logs and chats never keep the full number)."""
    return _VIN.sub(lambda m: '***' + m.group(0)[-4:], text)
def _free_port():
    """Give the signing proxy a random free port each run: concurrent runs never connect to someone else's proxy (each trusts only its own fresh certificate)."""
    with socket.socket() as sk:
        sk.bind(('127.0.0.1', 0))
        return sk.getsockname()[1]
TIRE_KEYS = ('tpms_pressure_fl', 'tpms_pressure_fr', 'tpms_pressure_rl', 'tpms_pressure_rr')
def tpms_report(st, r, rcp):
    """tpms readback → (lines to print, exit code). Unreadable (car asleep 408 / 401 / 5xx / no tpms_*), missing / null readings on any wheel,
    or recommended pressure mismatch → 1; raw text has VINs masked."""
    tp = tpms_of(r) if st == 200 else {}
    if not tp:
        err = r.get('error') if isinstance(r, dict) and r.get('error') else r
        return ['TPMS %s unreadable: %s' % (st, _mask(str(err))[:200])], 1
    bad = ['MISSING tire pressure reading missing / not a number: ' + k for k in TIRE_KEYS if not isinstance(tp.get(k), (int, float)) or isinstance(tp.get(k), bool)]
    drift = ['DRIFT ' + d for d in rcp_drift(tp, rcp)]
    return ['TPMS %s %s' % (st, json.dumps(tp))] + bad + drift, (1 if bad or drift else 0)
def pick_vin(vins, want=None):
    """Pick the vehicle to operate on from the account's VINs: with want (full VIN or last four) only a unique match counts; without it, only when there is exactly one car; ⛔ never guess the first."""
    if want:
        hits = [v for v in vins if v == want or (len(want) == 4 and v.endswith(want))]
        return hits[0] if len(hits) == 1 else None
    return vins[0] if len(vins) == 1 else None
def post_problems(resp, readback, sent):
    """Post-config check: Tesla really updated this car (updated_vehicles ≥ 1, not in skipped_vehicles), and the fields read back ⊇ the fields sent."""
    out = []
    r = resp.get('response') if isinstance(resp, dict) else None
    if not isinstance(r, dict) or not isinstance(r.get('updated_vehicles'), int) or r['updated_vehicles'] < 1:
        out.append('POST updated no vehicle: ' + _mask(str(resp))[:200])
    elif r.get('skipped_vehicles'):
        out.append('POST skipped a vehicle: ' + _mask(json.dumps(r['skipped_vehicles']))[:200])
    rb = readback.get('response') if isinstance(readback, dict) else None
    got = set(((rb or {}).get('config') or {}).get('fields') or {}) if isinstance(rb, dict) else set()
    miss = sorted(set(sent) - got)
    if miss:
        out.append('readback missing fields: ' + ','.join(miss))
    return out
def _stop(p):
    """Stop the signing proxy: kill if it doesn't exit within 10 s; ⛔ never let TimeoutExpired skip cleaning up the private-key dir."""
    try:
        p.terminate(); p.wait(10)
    except Exception:
        p.kill(); p.wait(5)
def main(mode, want_vin=None):
    if mode not in ('get', 'post', 'errors', 'tpms'):
        print(__doc__)
        return 2
    tok = json.loads(secretstore.get('tesla-user-token.json'))['access_token']
    # The app private key's source of truth is the secret table; the signing proxy needs a file → a 600 copy in a 700 temp dir; from writing the copy onward we're inside try, so finally cleans up on any failure
    keydir = tempfile.mkdtemp(prefix='tesla-key-')
    p, rc = None, 0
    try:
        keyfile = os.path.join(keydir, 'app-key.pem')
        secretstore.load_store().get_to_file('tesla-app-key.pem', pathlib.Path(keyfile))
        env = dict(os.environ, TESLA_KEY_FILE=keyfile)
        pcert, pkey = _proxy_tls(keydir)
        port = _free_port()
        base = 'https://127.0.0.1:%d' % port
        p = subprocess.Popen([os.path.join(D, 'bin-tesla-http-proxy'), '-host', '127.0.0.1', '-port', str(port),
                              '-cert', pcert, '-tls-key', pkey,
                              '-disable-session-cache'], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ctx = ssl.create_default_context(cafile=pcert)
        def call(method, path, body=None):
            r = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                       headers={'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'})
            try:
                with urllib.request.urlopen(r, context=ctx, timeout=40) as x: return x.status, json.load(x)
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()[:600]
        for _ in range(30):
            if p.poll() is not None:  # port taken / broken binary: the proxy has exited; don't send requests to an empty port
                raise RuntimeError('signing proxy exited (rc=%s)' % p.returncode)
            try: urllib.request.urlopen(base + '/health', context=ctx, timeout=2); break
            except Exception: time.sleep(0.5)
        st, v = call('GET', '/api/1/vehicles')
        vins = [x['vin'] for x in v['response']] if st == 200 else []
        print('vehicles', st, ['***' + x[-4:] for x in vins])
        if not vins:
            print(_mask(str(v))[:300])
            return 1
        vin = pick_vin(vins, want_vin)
        if vin is None:
            print('%d vehicles on the account, %s; specify with `ft_config.py %s <VIN or last four>`' % (
                len(vins), 'none matching %s' % want_vin if want_vin else 'more than one', mode))
            return 1
        sent, posted = None, None
        if mode == 'post':
            ca = open(os.path.join(D, 'ca-chain.pem')).read()
            sent = fields_for(_scp(tok))
            cfg = {'hostname': HOST, 'port': PORT, 'ca': ca, 'fields': sent, 'delivery_policy': 'latest', 'prefer_typed': True}
            st, posted = call('POST', '/api/1/vehicles/fleet_telemetry_config', {'vins': [vin], 'config': cfg})
            print('POST', st, _mask(str(posted)))
            rc = rc or int(st != 200)
        if mode in ('get', 'post'):
            st, r = call('GET', f'/api/1/vehicles/{vin}/fleet_telemetry_config')
            if isinstance(r, dict) and 'response' in r and isinstance(r['response'], dict) and r['response'].get('config'):
                c = r['response']['config']; c['ca'] = '<%d bytes>' % len(c.get('ca', ''))
            print('GET', st, _mask(json.dumps(r)))
            print(cfg_summary(r))
            rc = rc or int(st != 200)
            for line in (post_problems(posted, r, sent) if sent is not None else []):
                print('PROBLEM', line)
                rc = 1
        if mode == 'tpms':  # read-only; 408 when the car is asleep, ⛔ never woken for this
            st, r = call('GET', f'/api/1/vehicles/{vin}/vehicle_data?endpoints=vehicle_state')
            lines, rc = tpms_report(st, r, _rcp())
            print('\n'.join(lines))
        if mode == 'errors':
            st, r = call('GET', f'/api/1/vehicles/{vin}/fleet_telemetry_errors')
            print('ERRORS', st, _mask(json.dumps(r))[:1500])
            rc = int(st != 200)
        return rc
    finally:
        try:
            if p is not None:
                _stop(p)
        finally:
            shutil.rmtree(keydir, ignore_errors=True)
if __name__ == '__main__':
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else 'get', sys.argv[2] if len(sys.argv) > 2 else None))
