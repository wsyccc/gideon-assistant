#!/usr/bin/env python3
"""Refresh the Tesla user token (refresh_token rotates and the new one must be stored). Source of truth = the Synology secret table; never printed, never kept in a resident file.
Secret names: tesla-user-token.json (token JSON), tesla-app.env (CLIENT_ID / CLIENT_SECRET).
Usage: tesla_token.py refresh   (write the new token back to the secret table and read back its sha256)   |  tesla_token.py access  (print only the access_token to stdout, for pipes)
      tesla_token.py exchange <auth code or callback URL>  (exchange an OAuth code for the first token; codes expire within minutes, exchange immediately)
      tesla_token.py authorize-url  (print the authorization link for the owner to click, scope = SCOPES)  |  tesla_token.py scopes  (read back the current token's scp without printing the token)
cron runs refresh every 6 hours (access_token expires in 8 h; refresh_token rotates every time and must be persisted)."""
import json, os, sys, time, urllib.parse, urllib.request
import pathlib as _pl, sys as _sys
try:  # cron runs the script directly without src on sys.path; tests exec the source without __file__
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / "src"))
except NameError:
    pass
from gideon import secretstore
D = os.environ.get('TESLA_TELEMETRY_RUNDIR') or os.path.expanduser('~/services/tesla-fleet-telemetry')  # run dir (emergency copy only, ⛔ never in the repo)
PENDING = os.path.join(D, '.pending-user-token.json')  # emergency copy after rotation, before the store succeeds (600); deleted once the stored copy reads back
TOKEN_NAME, ENV_NAME = 'tesla-user-token.json', 'tesla-app.env'
def env():
    e = {}
    for l in secretstore.get(ENV_NAME).splitlines():
        if '=' in l:
            k, v = l.rstrip('\n').split('=', 1); e[k] = v.strip().strip('"\'')
    return e
URL = 'https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token'
REDIRECT = 'https://tesla.home.example/auth/callback'
AUTHORIZE = 'https://auth.tesla.com/oauth2/v3/authorize'
# Design decision: only vehicle_location is added; ⛔ vehicle-control / charging command scopes are never requested (no vehicle commands are sent)
SCOPES = ('openid', 'offline_access', 'vehicle_device_data', 'vehicle_location')
FORBIDDEN_SCOPES = ('vehicle_cmds', 'vehicle_charging_cmds', 'energy_cmds')
def authorize_url(client_id, state=None):
    if set(SCOPES) & set(FORBIDDEN_SCOPES):
        raise SystemExit('SCOPES contains a vehicle-control scope; refusing to build the authorization link')
    q = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': REDIRECT, 'scope': ' '.join(SCOPES),
         'state': state or os.urandom(8).hex(), 'locale': 'en-US', 'prompt_missing_scopes': 'true'}
    return AUTHORIZE + '?' + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)
def scopes_of(access_token):
    # Decode only the JWT payload for scp (no signature check; read back for humans / for ft_config to decide fields)
    import base64
    p = access_token.split('.')[1]
    return list(json.loads(base64.urlsafe_b64decode(p + '=' * (-len(p) % 4))).get('scp') or [])
def post_token(data):
    r = urllib.request.urlopen(urllib.request.Request(URL, data=urllib.parse.urlencode(data).encode()), timeout=30)
    n = json.load(r)
    if not n.get('access_token') or not n.get('refresh_token'):
        raise SystemExit('token response lacks access_token / refresh_token; not persisted')
    n['obtained_at'] = int(time.time())
    return n
def code_of(arg):
    q = urllib.parse.urlparse(arg).query
    return urllib.parse.parse_qs(q)['code'][0] if 'code=' in q else arg
def save(n):
    # The old refresh_token is invalidated immediately: write a 600 emergency copy first, then store (put reads back sha256), delete the copy only on success
    tmp = PENDING + '.new'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f: json.dump(n, f)
    os.replace(tmp, PENDING)
    secretstore.put(TOKEN_NAME, json.dumps(n))
    os.unlink(PENDING)
def _current():
    # A failed store last round leaves an emergency copy that is newer than the store (whose refresh_token is already invalid) → use it first
    if os.path.exists(PENDING):
        return json.load(open(PENDING))
    return json.loads(secretstore.get(TOKEN_NAME))
def refresh():
    e = env(); t = _current()
    n = post_token({'grant_type': 'refresh_token', 'client_id': e['TESLA_CLIENT_ID'], 'refresh_token': t['refresh_token']})
    save(n)
    return n
def exchange(code):
    e = env()
    n = post_token({'grant_type': 'authorization_code', 'client_id': e['TESLA_CLIENT_ID'], 'client_secret': e['TESLA_CLIENT_SECRET'],
                    'code': code_of(code), 'redirect_uri': REDIRECT})
    save(n)
    return n
if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'refresh'
    if cmd == 'refresh':
        n = refresh(); print('refreshed; expires_in', n.get('expires_in'))
    elif cmd == 'exchange':
        n = exchange(sys.argv[2]); print('exchanged; expires_in', n.get('expires_in'))
    elif cmd == 'authorize-url':
        print(authorize_url(env()['TESLA_CLIENT_ID']))
    elif cmd == 'scopes':
        granted = scopes_of(_current()['access_token'])  # scope names only
        print(' '.join(granted))
    elif cmd == 'access':
        sys.stdout.write(_current()['access_token'])
