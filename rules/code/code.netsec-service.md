+++
id = "code.netsec-service"
title = "Home network security monitor: code lives in the repo, runtime data on the server"
trigger = "path"
paths = ["services/home_network_monitor/**"]
enforcement = "judgment"
summary = "The monitor runs on the server (cron, --home ~/services/home-network-monitor); run its tests before changing rules; deploy = git pull on the server; baselines / keys / reports never enter the repo."
+++
- It inspects the server itself (SSH, firewall, listening ports) and reads the router connection table with a read-only key stored on the server, so it can only run there.
- `config.json` in the repo is a snapshot of the runtime config and also a test fixture; when changing thresholds, sync the server's runtime copy (back it up first).
- Alert logic changes directly affect the owner's phone notifications: state which rule changed and why.
