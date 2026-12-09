# =====================================================================================
# MODIFIED ON 2026-12-09 (BocquelLab, qudi setup). Original file kept next to this one:
#     /home/xilinx/startup.sh.orig-2026-12-09
#
# What changed: ONLY the choice of the IP address given to the Pyro4 name server and to
# startup.py (function choose_ip below). Everything else is the original script.
#   Before: the 2nd address of `hostname --all-ip-addresses`. When the lab PC's DHCP answer
#           arrived after this script started (cron: 20 s after boot, i.e. ~32 s; the answer
#           came at ~33 s through the Ethernet switch), that 2nd address was 192.168.3.1 (USB)
#           and the lab PC (192.168.0.1, "Instruments" network) could not reach the board.
#   Now:    the Ethernet address 192.168.0.x, waiting up to 90 s for it. If none comes
#           (board used elsewhere, USB only), the original rule is used after 90 s.
#
# Revert (on the board, as user xilinx):
#     cp /home/xilinx/startup.sh.orig-2026-12-09 /home/xilinx/startup.sh
#     sudo reboot
# Repository copies and notes: RFSoC-NV, startup/startup.sh, startup/startup.sh.orig-2026-12-09
# and startup/README.md (branch qudi-board-client).
# This script is run by /bin/sh (dash): keep it POSIX sh.
# =====================================================================================
. /etc/profile.d/xrt_setup.sh # Source the XRT env
. /root/.bashrc
env
export PATH="$PATH:/usr/local/bin"
export BOARD="RFSoC4x2"
export PYRO_SERIALIZERS_ACCEPTED="pickle"
export PYRO_PICKLE_PROTOCOL_VERSION="4"

# --- BocquelLab change 2026-12-09: address choice -------------------------------------
PREFERRED_PREFIX="192.168.0."  # "Instruments" network, address from the lab PC's DHCP server
WAIT_MAX=90                    # s to wait for it before falling back to the original rule

choose_ip() {
	waited=0
	while [ "$waited" -lt "$WAIT_MAX" ]; do
		for address in $(hostname --all-ip-addresses); do
			case "$address" in
				"$PREFERRED_PREFIX"*)
					echo "choose_ip: $address after ${waited} s" >&2
					echo "$address"
					return
					;;
			esac
		done
		sleep 1
		waited=$((waited + 1))
	done
	echo "choose_ip: no ${PREFERRED_PREFIX}x address after ${WAIT_MAX} s, original rule" >&2
	hostname --all-ip-addresses | tr ' ' '\n' | sort -n | head -n 2 | tail -n 1  # original rule
}
# --- end of the change -----------------------------------------------------------------

while true; do
	IP=$(choose_ip)  # was: IP=$(hostname --all-ip-addresses | tr ' ' '\n' | sort -n | head -n 2 | tail -n 1)
	if [ "$IP" ]; then
		/usr/local/share/pynq-venv/bin/pyro4-ns  -n $IP -p 8888 &
		/usr/local/share/pynq-venv/bin/python3 /home/xilinx/startup.py $IP;
	
		# Tuer le processus pyro4 encore en vie
		kill -9 $(pgrep "pyro4-ns")
	fi
	sleep 5;
done
