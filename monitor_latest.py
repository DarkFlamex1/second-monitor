#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Show an extra Hyprland (or Sway) screen in a browser. View only.

Needs no packages, only the second_monitor folder beside it. Run it from a
terminal inside your desktop session:

    uv run monitor_latest.py --lan --https

and open the address it prints on the other computer. The browser warns once
about the self-signed certificate: compare its SHA-256 fingerprint with the one
printed here. Without --https, --lan is unencrypted. Or leave both out and
tunnel, which is encrypted and gives no warning:

    ssh -L 8000:localhost:8000 you@linux-ip

Or connect over a hotspot, without internet access:

    uv run monitor_latest.py --hotspot

It asks for your sudo password, prints the Wi-Fi name and password, and stays
on its own home Wi-Fi meanwhile. It needs iw, wpa_supplicant, dnsmasq and
iptables. Ctrl+C removes the hotspot again.

The extra screen goes away when you close the page. Press Ctrl+C to quit.
"""
from second_monitor.app import main


if __name__ == "__main__":
    main()
