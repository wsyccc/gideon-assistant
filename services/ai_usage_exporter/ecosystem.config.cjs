// Template: on the server, copy to the runtime dir ~/services/ai_usage/ecosystem.config.cjs (that copy is what pm2 reads).
// Code lives in the Gideon repo, interpreter is Gideon's .venv (bin/gideon-python, includes psutil); runtime data and .env live in AI_USAGE_HOME.
const GIDEON = process.env.HOME + "/Personal/Gideon";
module.exports = {
  apps: [{
    name: "ai-usage-exporter",
    script: GIDEON + "/services/ai_usage_exporter/exporter.py",
    cwd: process.env.HOME + "/services/ai_usage",
    interpreter: GIDEON + "/bin/gideon-python",
    autorestart: true,
    restart_delay: 2000,
    max_restarts: 20,
    time: true,
    env: { PYTHONUNBUFFERED: "1", AI_USAGE_HOME: process.env.HOME + "/services/ai_usage" }
  }]
};
