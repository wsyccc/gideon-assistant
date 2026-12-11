# Local bridge: only for fleet-telemetry on the same network, no published port; forwards tesla/# one way to the HA broker
persistence false
log_dest stdout
listener 1883 0.0.0.0
allow_anonymous true

connection ha-broker
address 10.0.1.252:1883
remote_clientid tesla-ft-bridge
remote_username tesla_ft
remote_password @@PW@@
bridge_protocol_version mqttv311
try_private false
notifications false
cleansession true
topic tesla/# out 1
