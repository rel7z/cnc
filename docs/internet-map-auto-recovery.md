# Internet Map connection recovery

CNC’s Internet Map shortcut requires the normal dashboard session. An expired session redirects to the login page and returns to Internet Map after sign-in; ordinary API requests still return HTTP 401. No credentials are placed in the shortcut URL.

Run `python3 infra/internet_map_bundle.py wire` after selecting a controller in CNC Manager. On macOS this also installs `com.cnc.internet-map-tunnel`, a launch agent checking the selected Internet Map tunnel every 30 seconds. It reconnects only its own SSH tunnel and checks the datasets endpoint. It never restarts cloud services, changes authentication, or launches scanning jobs. It refuses to repair a profile pointing at a different controller.

Manual check/repair: `python3 infra/internet_map_bundle.py repair`. Logs: `~/Library/Application Support/Internet Map Manager/tunnel-watchdog.log`. To stop automatic recovery: `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.cnc.internet-map-tunnel.plist`.

The separate Internet Map manager uses SO_REUSEADDR during its port availability check so TIME_WAIT does not prevent tunnel recovery. Live verification included terminating the owned tunnel and observing automatic recovery, expired-session redirects, and successful authenticated navigation.
