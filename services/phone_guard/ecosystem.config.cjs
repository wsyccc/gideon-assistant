// Template: copy on server to the runtime dir ~/services/phone_guard/ecosystem.config.cjs (pm2 reads that copy).
// Code is in the Gideon repo, interpreter bin/gideon-python; no secrets (the phone address is read from the check-in runtime state/adb_wifi.txt).
const GIDEON = process.env.HOME + "/Personal/Gideon";
module.exports = {
  apps: [{
    name: "phone-guard",
    script: GIDEON + "/services/phone_guard/watch.py",
    cwd: process.env.HOME + "/services/phone_guard",
    interpreter: GIDEON + "/bin/gideon-python",
    autorestart: true,
    restart_delay: 5000,
    time: true,
    env: { PYTHONUNBUFFERED: "1" }
  }]
};
