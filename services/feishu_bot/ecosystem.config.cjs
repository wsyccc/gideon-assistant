// Template: on the server, copy to the runtime dir ~/services/feishu_bot/ecosystem.config.cjs (that copy is what pm2 reads).
// Code lives in the Gideon repo; interpreter is Gideon's .venv (bin/gideon-python, includes lark-oapi). The App Secret is not here: the process reads it into memory from the NAS secrets table at startup.
const GIDEON = process.env.HOME + "/Personal/Gideon";
module.exports = {
  apps: [{
    name: "feishu-bot",
    script: GIDEON + "/services/feishu_bot/listener.py",
    cwd: process.env.HOME + "/services/feishu_bot",
    interpreter: GIDEON + "/bin/gideon-python",
    autorestart: true,
    restart_delay: 3000,
    max_restarts: 50,
    time: true,
    env: { PYTHONUNBUFFERED: "1" }
  }]
};
