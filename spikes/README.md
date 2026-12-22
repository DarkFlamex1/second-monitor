# Phase 1 tests

Throwaway programs that check the risky parts of the app. Tested on Hyprland
0.56.2 with Noctalia 5.2.1, started by systemd as user services.

| Question | Result |
|---|---|
| Does Noctalia show a tray icon made with Gio alone? | Yes |
| Does the program handle menu events and update its state? | Yes, with events sent by `busctl` |
| Does Noctalia draw the menu, and pass on real clicks? | Yes, submenus too. A left click calls `Activate` |
| Does `pkexec` from a user service show a password prompt? | Yes |
| Does the root script clean up when its parent closes stdin? | Yes |
| Does it clean up when its parent is killed with SIGKILL? | Yes |

Run them with:

```bash
/usr/bin/python3 spikes/tray.py
```

```bash
systemd-run --user --collect --wait --pipe /usr/bin/python3 "$PWD/spikes/root_prompt.py" /tmp/note --crash
```
