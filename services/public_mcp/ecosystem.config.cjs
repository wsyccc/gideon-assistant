// Template: copy on server to the run dir ~/services/public_mcp/ecosystem.config.cjs (that copy is read by pm2).
// Code lives in the Gideon repo; bin/gideon-mcp sets PYTHONPATH and execs the in-repo .venv, so interpreter = none. The passphrase hash is in the secret table, not here.
const GIDEON = process.env.HOME + "/Personal/Gideon";
module.exports = {
  apps: [{
    name: "public-mcp",
    script: GIDEON + "/bin/gideon-mcp",
    args: "serve",
    interpreter: "none",
    cwd: process.env.HOME + "/services/public_mcp",
    autorestart: true,
    restart_delay: 3000,
    kill_timeout: 30000,   // stop / restart sends SIGINT first; the gateway waits up to 25 s for in-flight requests and already-queued alert cards
    max_restarts: 50,
    time: true,
    env: { PYTHONUNBUFFERED: "1" }
  }]
};
