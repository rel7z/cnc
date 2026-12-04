# Manager shortcuts

Open `~/Desktop/InternetMap_manager.py` and choose **10. CNC Manager ↔ Internet Map** to open CNC Manager with the saved CNC profile. From `~/Desktop/CNC_Manager.py`, choose **10. Internet Map ↔ CNC** to return.

CNC's shortcut wires the selected controller SSH configuration and worker inventory into Internet Map's existing private manager profile. The current deployment has seven workers. Internet Map is installed on the same controller, and its seven Go agents were deployed and verified through CNC REST. The dashboard opens through `http://127.0.0.1:13501`.

Tests: `python3 -m unittest discover -s tests -p test_manager_shortcuts.py -q`.

The web UI now also has direct links: Internet Map’s top bar links to **CNC Dashboard**, and CNC’s sidebar links to **Internet Map**. The UI redirects read `CNC_DASHBOARD_URL` and `CNC_INTERNET_MAP_URL` from the controller environment, synchronized by CNC’s bundle bridge from the manager profiles.
