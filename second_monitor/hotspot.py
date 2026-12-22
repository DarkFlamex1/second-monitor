"""A separate Wi-Fi network for the other computer."""
import base64
import os
import re
import shlex
import shutil

from . import root
from .util import Problem, run, saved_code


HOTSPOT_IP = "10.77.0.1"
HOTSPOT_IF = "monap"
HOTSPOT_NAME = "linux-screen"

# Runs as root. It lives until its stdin closes, which happens however this
# program ends, and then undoes everything. Nothing here survives a reboot.
HOTSPOT_ROOT = r"""
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
parent=$1 ifc=$2 mac=$3 ip=$4 port=$5
nm=/run/NetworkManager/conf.d/90-mon.conf
dir= wpa= dhcp= saving=

unhook() {  # remove our firewall chains
  for t in iptables ip6tables; do
    for c in INPUT FORWARD; do
      while $t -w -D $c -i $ifc -j MON_$c; do :; done
    done
    while $t -w -D FORWARD -o $ifc -j DROP; do :; done
    for c in INPUT FORWARD; do $t -w -F MON_$c; $t -w -X MON_$c; done
  done
} 2>/dev/null

reload() { nmcli general reload conf >/dev/null 2>&1 || true; }

cleanup() {
  trap '' INT TERM HUP
  set +e
  [ -z "$dhcp" ] || kill $dhcp
  [ -z "$wpa" ] || kill $wpa
  wait
  iw dev $ifc del
  [ -z "$saving" ] || iw dev $parent set power_save on
  unhook
  rm -f $nm
  reload
  [ -z "$dir" ] || rm -rf "$dir"
} 2>/dev/null

fail() {
  echo "error $1"
  [ ! -s "$dir/log" ] || tail -n 8 "$dir/log"
  exit 1
}

read -r config64
umask 077
trap cleanup EXIT
trap 'exit 1' INT TERM HUP
dir=$(mktemp -d /run/mon.XXXXXX)
iw dev $ifc del 2>/dev/null || true  # left over from a run that was killed
unhook || true

# keep NetworkManager away from the new interface
if [ -d /run/NetworkManager ]; then
  mkdir -p -m 755 /run/NetworkManager/conf.d
  printf '[device-mon]\nmatch-device=interface-name:%s\nmanaged=0\n' \
    $ifc > $nm
  chmod 644 $nm
  reload
fi

# The other computer reaches the page and an address, nothing else: no other
# service here, and nothing beyond this computer.
fw() { $t -w "$@" 2>>"$dir/log" || fail "could not set up the firewall"; }
for t in iptables ip6tables; do
  fw -N MON_INPUT
  fw -N MON_FORWARD
  if [ $t = iptables ]; then
    fw -A MON_INPUT -p tcp -d $ip --dport $port -j ACCEPT
    fw -A MON_INPUT -p udp --dport 67 -j ACCEPT
  fi
  fw -A MON_INPUT -j DROP
  fw -A MON_FORWARD -j DROP
  fw -I INPUT -i $ifc -j MON_INPUT
  fw -I FORWARD -i $ifc -j MON_FORWARD
  fw -I FORWARD -o $ifc -j DROP
done

# an access point from the start: the card allows only one client interface
iw dev $parent interface add $ifc type __ap addr $mac 2>>"$dir/log" ||
  fail "could not add a second Wi-Fi interface"
echo 1 > /proc/sys/net/ipv6/conf/$ifc/disable_ipv6 2>/dev/null || true

printf %s "$config64" | base64 -d > "$dir/wpa.conf"
wpa_supplicant -i $ifc -D nl80211 -c "$dir/wpa.conf" >>"$dir/log" 2>&1 &
wpa=$!
n=0
until grep -q AP-ENABLED "$dir/log"; do
  n=$((n + 1))
  kill -0 $wpa 2>/dev/null && [ $n -lt 75 ] ||
    fail "the hotspot did not start"
  sleep 0.2
done
ip addr add $ip/24 dev $ifc
ip link set $ifc up

# Wi-Fi delays vary a lot, which makes TCP think packets are lost and slow to a
# crawl. BBR ignores that, and the rest helps where it is not available.
net="${ip%.*}.0/24 dev $ifc scope link src $ip initcwnd 40 rto_min 300ms"
modprobe tcp_bbr 2>/dev/null || true
ip route replace $net congctl bbr 2>/dev/null ||
  ip route replace $net 2>>"$dir/log" || true
case $(iw dev $parent get power_save 2>/dev/null) in
  *on) iw dev $parent set power_save off 2>/dev/null && saving=1 ;;
esac

# options 3 and 6 left empty: no router and no DNS for the other computer
dnsmasq --keep-in-foreground --conf-file=/dev/null --port=0 \
  --interface=$ifc --except-interface=lo --bind-interfaces \
  --dhcp-range=${ip%.*}.10,${ip%.*}.50,1h --dhcp-option=3 --dhcp-option=6 \
  --dhcp-authoritative --dhcp-leasefile="$dir/leases" --user=root \
  --pid-file= --log-facility=- >>"$dir/log" 2>&1 &
dhcp=$!
sleep 0.5
kill -0 $dhcp 2>/dev/null || fail "dnsmasq did not start"
echo ready
cat >/dev/null
"""


def wifi_state(text):
    """Read `iw dev`. Returns (phy, interface, mac, channel, MHz)."""
    best = phy = None
    for part in re.split(r"^(?=phy#)|^\s+(?=Interface |Unnamed)", text,
                         flags=re.M):
        m = re.match(r"phy#(\d+)", part)
        if m:
            phy = "phy" + m[1]
        name = re.match(r"Interface (\S+)", part)
        if not name or not re.search(r"^\s+type managed$", part, re.M):
            continue
        mac = re.search(r"^\s+addr (\S+)", part, re.M)[1]
        ch = re.search(r"^\s+channel (\d+) \((\d+)", part, re.M)
        found = (phy, name[1], mac, *(map(int, ch.groups()) if ch
                                      else (None, None)))
        if best is None or ch and best[3] is None:
            best = found
    return best


def channel_problem(text, mhz):
    """Why a hotspot may not use this frequency, from `iw phy X channels`."""
    m = re.search(rf"^\s*\* {mhz} MHz(.*(?:\n(?!\s*\*|Band).*)*)", text, re.M)
    if not m or "disabled" in m[1]:
        return "is not allowed here"
    if re.search("radar", m[1], re.I):
        return "is shared with radar, where this computer may not host"
    if re.search(r"no.?IR", m[1], re.I):
        return "does not allow hosting"
    return None


def hotspot_config(name, password, ch, mhz):
    wide = ""
    mid = 5210 if 36 <= ch <= 48 else 5775 if 149 <= ch <= 161 else 0
    if mhz > 5000 and mid:  # 80 MHz
        side = 1 if ch in (36, 44, 149, 157) else -1
        wide = (f"\n  ht40={side}\n  vht=1\n  max_oper_chwidth=1"
                f"\n  vht_center_freq1={mid}")
    return f"""ap_scan=2
network={{
  ssid="{name}"
  mode=2
  frequency={mhz}
  key_mgmt=WPA-PSK
  proto=RSN
  pairwise=CCMP
  group=CCMP
  psk="{password}"{wide}
}}
"""


class Hotspot:
    """A Wi-Fi of our own beside the normal connection, without internet."""

    def __init__(self, port):
        for tool in ("pkexec" if root.GRAPHICAL else "sudo", "bash", "iw",
                     "wpa_supplicant", "dnsmasq", "iptables", "ip6tables"):
            if not shutil.which(tool, path=os.environ.get("PATH", "") +
                                ":/usr/sbin:/sbin"):
                raise Problem(f"The hotspot needs the {tool} command")
        ok, out = run("iw", "dev")
        state = wifi_state(out) if ok else None
        if not state:
            raise Problem("No Wi-Fi interface found")
        phy, parent, mac, ch, mhz = state
        if ch is None:
            ch, mhz = 36, 5180  # not on any Wi-Fi, so free to choose
        else:
            self.check_channel(phy, parent, ch, mhz)
        # same address with the "made up locally" bit flipped
        mac = f"{int(mac[:2], 16) ^ 2:02x}{mac[2:]}"

        password = saved_code("hotspot-password", 4, 4)
        config = hotspot_config(HOTSPOT_NAME, password, ch, mhz)
        print("The hotspot needs root to set up Wi-Fi and the firewall",
              flush=True)
        self.helper = root.RootHelper(
            "Hotspot", HOTSPOT_ROOT,
            [parent, HOTSPOT_IF, mac, HOTSPOT_IP, str(port)],
            base64.b64encode(config.encode()).decode() + "\n")
        self.stop = self.helper.stop
        self.alive = self.helper.alive
        self.password, self.channel = password, ch

    @staticmethod
    def check_channel(phy, parent, ch, mhz):
        """One radio, one channel: we must host where we are connected."""
        ok, name = run("nmcli", "-g", "GENERAL.CONNECTION", "device", "show",
                       parent) if shutil.which("nmcli") else (False, "")
        name = name if ok and name else "YOUR-WIFI"
        lock = (f"  nmcli connection modify {shlex.quote(name)} "
                "802-11-wireless.band bg\n"
                f"  nmcli connection up {shlex.quote(name)}\n"
                "Undo it later with band \"\" in place of band bg.")
        ok, out = run("iw", "phy", phy, "channels")
        why = channel_problem(out, mhz) if ok else None
        if why:
            raise Problem(
                f"The hotspot must share your Wi-Fi's channel, but channel "
                f"{ch} {why}.\nEither set the router to channel 36-48 or "
                f"149-161, or stay on 2.4 GHz (slower):\n{lock}")
        ok, band = run("nmcli", "-g", "802-11-wireless.band", "connection",
                       "show", name) if ok else (False, "")
        if ok and not band:
            print("Note: if this computer moves to another Wi-Fi channel, "
                  "the hotspot drops.\nTo hold it on 2.4 GHz:\n" + lock
                  if mhz < 3000 else
                  "Note: if this computer moves to another Wi-Fi channel, "
                  "the hotspot drops.", flush=True)
