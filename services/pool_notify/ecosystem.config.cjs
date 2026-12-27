// Template: copy on server to the run directory ~/services/pool_notify/ecosystem.config.cjs (pm2 reads that copy).
// HTTP receiver for the pool route table's gideon channel: bin/gideon-owner-dm serve. The token is not here but in ~/.config/model-accounts/gideon.token (600).
const GIDEON = process.env.HOME + "/Personal/Gideon";
module.exports = {
  apps: [{
    name: "pool-notify",
    script: GIDEON + "/bin/gideon-owner-dm",
    args: "serve --bind 10.100.0.1 --port 8780",
    cwd: process.env.HOME + "/services/pool_notify",
    interpreter: "none",
    autorestart: true,
    restart_delay: 3000,
    max_restarts: 50,
    time: true,
    env: { PYTHONUNBUFFERED: "1" }
  }]
};
