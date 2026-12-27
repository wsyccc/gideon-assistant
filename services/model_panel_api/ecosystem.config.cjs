// Template: copy on server to the run directory ~/services/model_panel_api/ecosystem.config.cjs (pm2 reads that copy).
// The model panel's API for HA. The key is not here but in ~/.config/gideon/model-panel.token (600; run bin/gideon-model-api token first).
const GIDEON = process.env.HOME + "/Personal/Gideon";
module.exports = {
  apps: [{
    name: "model-panel-api",
    script: GIDEON + "/bin/gideon-model-api",
    // Accept only HA (10.0.1.252) and server itself (self-test); other sources are disconnected on connect
    args: "serve --bind 10.0.1.6 --port 18766 --allow 10.0.1.252 --allow 10.0.1.6",
    cwd: process.env.HOME + "/services/model_panel_api",
    interpreter: "none",
    autorestart: true,
    restart_delay: 3000,
    max_restarts: 50,
    time: true,
    env: { PYTHONUNBUFFERED: "1" }
  }]
};
