#!/bin/bash
set -e

echo "=== PTZ ONVIF Server Installer ==="
cd "$(dirname "$0")"

# Determine the real user (works whether run as 'sudo bash install.sh' or directly)
REAL_USER="${SUDO_USER:-$USER}"
REAL_HOME=$(getent passwd "$REAL_USER" | cut -d: -f6)

# System dependencies
echo "[1/5] Installing system packages..."
sudo apt-get update -qq
sudo apt-get install -y -qq \
  python3-pip python3-venv \
  v4l-utils \
  ffmpeg \
  authbind

# Python virtualenv
echo "[2/5] Setting up Python environment..."
sudo -u "$REAL_USER" python3 -m venv venv
sudo -u "$REAL_USER" venv/bin/pip install --upgrade pip -q
sudo -u "$REAL_USER" venv/bin/pip install -r requirements.txt -q

# User permissions (access video devices without sudo)
echo "[3/5] Adding user to video group..."
sudo usermod -aG video "$REAL_USER" 2>/dev/null || true

# Allow binding to privileged ports 80 and 554 without root (for manual runs)
echo "[4/5] Configuring port 80 and 554 access..."
sudo touch /etc/authbind/byport/554
sudo chmod 755 /etc/authbind/byport/554

# Main service + watchdog timer
echo "[5/5] Installing systemd units..."
INSTALL_DIR="$(pwd)"

sudo tee /etc/systemd/system/ptz-server.service > /dev/null <<EOF
[Unit]
Description=PTZ ONVIF Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
ExecStart=${INSTALL_DIR}/venv/bin/python main.py
Restart=always
RestartSec=5
StartLimitIntervalSec=60
StartLimitBurst=5
User=${REAL_USER}
Environment=PYTHONUNBUFFERED=1
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE

[Install]
WantedBy=multi-user.target
EOF

# Watchdog: HTTP health check that restarts the server if it stops responding
sudo tee /etc/systemd/system/ptz-watchdog.service > /dev/null <<'EOF'
[Unit]
Description=PTZ Server watchdog health check
After=ptz-server.service

[Service]
Type=oneshot
ExecStart=/bin/bash -c '\
  if systemctl is-active --quiet ptz-server && \
     ! curl -sf --max-time 5 http://localhost:8080/api/status > /dev/null 2>&1; then \
    echo "PTZ health check failed — restarting ptz-server"; \
    systemctl restart ptz-server; \
  fi'
EOF

sudo tee /etc/systemd/system/ptz-watchdog.timer > /dev/null <<'EOF'
[Unit]
Description=PTZ Server watchdog timer
Requires=ptz-server.service

[Timer]
OnBootSec=60
OnUnitActiveSec=30
AccuracySec=5

[Install]
WantedBy=timers.target
EOF

# NetworkManager dispatcher: restart ptz-server when an interface gets an IP
# (ethernet cable plugged in, or wifi joins a new network)
NM_DISPATCHER_DIR="/etc/NetworkManager/dispatcher.d"
sudo mkdir -p "$NM_DISPATCHER_DIR"
sudo tee "$NM_DISPATCHER_DIR/99-ptz-restart" > /dev/null <<'EOF'
#!/bin/bash
IFACE=$1
ACTION=$2
# Ignore loopback; act when a real interface comes up or gets a new DHCP lease
[[ "$IFACE" == "lo" ]] && exit 0
case "$ACTION" in
  up|dhcp4-change|dhcp6-change)
    systemctl restart ptz-server
    ;;
esac
EOF
sudo chmod +x "$NM_DISPATCHER_DIR/99-ptz-restart"

# Allow the watchdog service to restart ptz-server without a password prompt
SUDOERS_FILE="/etc/sudoers.d/ptz-watchdog"
sudo tee "$SUDOERS_FILE" > /dev/null <<'EOF'
# ptz-watchdog timer runs as root via systemd, but keep this for manual use
%sudo ALL=(ALL) NOPASSWD: /bin/systemctl restart ptz-server
EOF

sudo systemctl daemon-reload
sudo systemctl enable ptz-server.service
sudo systemctl enable ptz-watchdog.timer

HOST_IP=$(hostname -I | awk '{print $1}')
echo ""
echo "=== Installation complete ==="
echo ""
echo "Start now:"
echo "  sudo systemctl start ptz-server ptz-watchdog.timer"
echo ""
echo "  --- or manual run ---"
echo "  source venv/bin/activate && python main.py"
echo ""
echo "Web UI + ONVIF:  http://${HOST_IP}:8080/"
echo "ONVIF device:    http://${HOST_IP}:8080/onvif/device_service"
echo "RTSP stream:     rtsp://${HOST_IP}:8554/camera/cam0"
