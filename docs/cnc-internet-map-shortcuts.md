# CNC ↔ Internet Map

The CNC dashboard sidebar includes **Internet Map ↗**. Internet Map has a top navigation link **← CNC Dashboard**. Both are regular browser links, using the separate ports already selected by the managers. The bridge writes these URLs into `/etc/cnc-app-links.env` on the controller; the UI route handlers read them at runtime. Current URLs are CNC `http://localhost:8120/dashboard` and Internet Map `http://127.0.0.1:13501/`. UI builds and services run on the VPS.

The existing Desktop Python launchers share the currently selected CNC deployment:

- `~/Desktop/CNC_Manager.py`: choose **10. Internet Map ↔ CNC**.
- `~/Desktop/InternetMap_manager.py`: choose **10. CNC Manager ↔ Internet Map**.

The CNC shortcut refreshes Internet Map's private profile from CNC Manager's selected controller SSH config and current worker inventory, then opens the existing Internet Map menu. Internet Map's return shortcut opens CNC Manager using the same saved CNC profile. The seven-worker inventory is read from deployment state. Existing private profile ports are preserved.

Internet Map application source remains in `~/Desktop/Internet Map`. Set `INTERNET_MAP_REPO` to use another checkout. The bundle adapter is `infra/internet_map_bundle.py`; it invokes the existing Internet Map installer and manager rather than duplicating them.

On the current fleet Internet Map runs on the controller, with seven registered Go agents installed through CNC REST. Its dashboard is available at `http://127.0.0.1:13501`. Switch to the Internet Map menu and choose Open dashboard to restore its SSH connection when needed. CNC remains at the local URL printed by CNC Manager.

Local checks: `python3 -m unittest infra/test_internet_map_bundle.py -v`. Internet Map's reciprocal shortcut checks are in `tests/test_manager_shortcuts.py` in its own checkout.
