#!/bin/bash

set -euo pipefail

# to skip any questions from APT
export DEBIAN_FRONTEND=noninteractive
export DEBIAN_PRIORITY=critical
export APT_LISTCHANGES_FRONTEND=none
export NEEDRESTART_MODE=a

# Keep existing config files and retry transient mirror failures so apt never
# stops to ask a question.
APT_OPTS=(
  -y
  -o Acquire::Retries=3
  -o Dpkg::Options::=--force-confdef
  -o Dpkg::Options::=--force-confold
)

RUN_USER=pi
RUN_GROUP=pi

HOME_DIR="/home/$RUN_USER"
INSTALL_DIR="$HOME_DIR/PlaneSign"

# The install is built from a single shallow clone so every file comes from the
# same commit. Override either value to install from a fork or a test branch.
PLANESIGN_REPO_URL="${PLANESIGN_REPO_URL:-https://github.com/dmod/PlaneSign.git}"
PLANESIGN_BRANCH="${PLANESIGN_BRANCH:-main}"
# Only the nightly planesign-update.service sets this. Preserve a running sign's
# settings across the update and leave a stopped container stopped.
PLANESIGN_KEEP_STOPPED="${PLANESIGN_KEEP_STOPPED:-false}"
RESUME_REQUEST=/run/planesign-update/active

COMPOSE_FILE="$INSTALL_DIR/compose.yaml"
CONTAINER_NAME=PlaneSignRuntime
# The latest run's output, shown on the web UI's settings page.
UPDATE_LOG="$INSTALL_DIR/logs/update.log"

REBOOT_REQUIRED=false
STOPPED_APT_TIMERS=()

# Raspberry Pi OS starts apt-daily/unattended-upgrades a few minutes after boot;
# they hold the same dpkg locks this installer needs.
stop_background_apt_jobs() {
  local unit
  for unit in apt-daily.timer apt-daily-upgrade.timer; do
    if systemctl is-active --quiet "$unit"; then
      STOPPED_APT_TIMERS+=("$unit")
    fi
  done
  for unit in \
      apt-daily.timer \
      apt-daily-upgrade.timer \
      apt-daily.service \
      apt-daily-upgrade.service \
      unattended-upgrades.service; do
    systemctl stop "$unit" >/dev/null 2>&1 || true
  done
}

apt_locks_held() {
  local lock
  for lock in /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock \
              /var/lib/apt/lists/lock /var/cache/apt/archives/lock; do
    [ -e "$lock" ] || continue
    if command -v fuser >/dev/null 2>&1; then
      fuser "$lock" >/dev/null 2>&1 && return 0
    fi
  done
  pgrep -x 'apt|apt-get|dpkg|unattended-upgrade' >/dev/null 2>&1
}

wait_for_apt_locks() {
  local waited=0
  local max_wait=300

  while apt_locks_held; do
    if [ "$waited" -ge "$max_wait" ]; then
      echo "Timed out waiting for apt/dpkg locks; continuing anyway."
      return 0
    fi
    echo "Another package manager is running; waiting for it to finish..."
    sleep 5
    waited=$((waited + 5))
  done
}

# A previously interrupted apt/dpkg run (power loss, reboot, or killed
# installer) leaves half-unpacked packages behind, and every later apt-get
# aborts with exit code 100 until dpkg is reconfigured.
repair_dpkg() {
  wait_for_apt_locks
  echo "Repairing any interrupted dpkg state..."
  dpkg --configure -a --force-confdef --force-confold || true
  apt-get "${APT_OPTS[@]}" --fix-broken install || true
}

# apt-get exits 100 for lock contention, interrupted dpkg state, and transient
# mirror errors; repair and retry instead of failing the whole install.
apt_get() {
  local attempt

  for attempt in 1 2 3; do
    wait_for_apt_locks
    if apt-get "${APT_OPTS[@]}" "$@"; then
      return 0
    fi

    echo "'apt-get $*' failed (attempt $attempt/3); attempting recovery..." >&2
    repair_dpkg
    if [ "$attempt" -eq 2 ]; then
      # Corrupt/partial package lists also surface as exit code 100.
      rm -rf /var/lib/apt/lists/*
      apt-get clean || true
      apt-get "${APT_OPTS[@]}" update || true
    fi
    sleep 5
  done

  echo "'apt-get $*' failed after 3 attempts" >&2
  return 1
}

# Copies one file out of the clone into the install tree.
install_from_clone() {
  local relative_path="$1"
  local destination="$2"

  if [ ! -f "$TEMP_CLONE/$relative_path" ]; then
    echo "Required file '$relative_path' is missing from $PLANESIGN_REPO_URL ($PLANESIGN_BRANCH)" >&2
    exit 1
  fi

  install \
      -o "$RUN_USER" \
      -g "$RUN_GROUP" \
      -m 644 \
      "$TEMP_CLONE/$relative_path" \
      "$destination"
}

# The settings page shows this last line of logs/update.log as the result.
log_result() {
  local code=$?
  # On reboot the sign may stop after this script exits. /run clears at boot.
  if [ "$PLANESIGN_KEEP_STOPPED" = true ] && { [ "$code" -ne 0 ] || [ "$REBOOT_REQUIRED" = false ]; }; then
    rm -f "$RESUME_REQUEST"
  fi
  if [ "$code" -eq 0 ]; then
    echo "PlaneSign update succeeded at $(date '+%F %T')"
  else
    echo "PlaneSign update FAILED (exit code $code) at $(date '+%F %T')"
  fi
}

# Compose refuses a container name it does not manage (one from an older install's `docker run`),
# so remove only that. A container Compose manages is left to `compose up`, which recreates it only
# when the image or compose.yaml changed: the nightly update must not restart an up-to-date sign.
remove_unmanaged_planesign_container() {
  local config_files
  if config_files="$(docker container inspect --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$CONTAINER_NAME" 2>/dev/null)" \
      && [ "$config_files" != "$COMPOSE_FILE" ]; then
    echo "Removing $CONTAINER_NAME, which Compose does not manage, before Compose creates it..."
    docker rm --force "$CONTAINER_NAME"
  fi
}

# Brings the container up to date with the pulled image and compose.yaml.
update_container() {
  local up_args=(--detach)
  # A missing container prints nothing here, so a first install always starts the sign.
  if [ "$PLANESIGN_KEEP_STOPPED" = true ] \
      && [ "$(docker container inspect --format '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null)" = false ]; then
    echo "$CONTAINER_NAME is stopped; updating it without starting it"
    # Recreates it on the new image when something changed, so `docker start` runs the current version.
    up_args=(--no-start)
  fi
  remove_unmanaged_planesign_container
  docker compose -f "$COMPOSE_FILE" up "${up_args[@]}" --remove-orphans
}

main() {
  if [ "$(id -u)" -ne 0 ]; then
    echo "This installer must be run as root."
    exit 1
  fi

  # tee -p keeps writing the log if the caller stops reading (the Bluetooth service restarting).
  install -d -o "$RUN_USER" -g "$RUN_GROUP" -m 755 "$INSTALL_DIR" "$INSTALL_DIR/logs"
  exec > >(tee -p "$UPDATE_LOG") 2>&1
  trap log_result EXIT

  echo "PlaneSign install starting at $(date '+%F %T')..."

  install -d -m 755 /run/planesign-update
  if [ "$PLANESIGN_KEEP_STOPPED" = true ]; then
    touch "$RESUME_REQUEST"
  fi

  stop_background_apt_jobs
  # Remove the old source before even apt-get --fix-broken reads the conflict.
  if [ -f /etc/apt/sources.list.d/docker.sources ]; then
    rm -f /etc/apt/sources.list.d/docker.list
  fi
  repair_dpkg

  if [ -f /boot/firmware/cmdline.txt ]; then
    BOOT_DIR=/boot/firmware
  else
    BOOT_DIR=/boot
  fi

  CMDLINE_FILE="$BOOT_DIR/cmdline.txt"
  CONFIG_FILE="$BOOT_DIR/config.txt"

  # Performance upgrade for isolcpus
  if [ -f "$CMDLINE_FILE" ] && ! grep -qw "isolcpus" "$CMDLINE_FILE"; then
    echo "Adding isolcpus config to $CMDLINE_FILE"
    sed -i '$ s/$/ isolcpus=3/' "$CMDLINE_FILE"
    REBOOT_REQUIRED=true
  elif [ -f "$CMDLINE_FILE" ]; then
    echo "isolcpus config found in $CMDLINE_FILE"
    # Saved by an earlier run that did not reboot yet.
    if ! grep -qw "isolcpus" /proc/cmdline; then
      echo "isolcpus is not active yet; a reboot is required"
      REBOOT_REQUIRED=true
    fi
  else
    echo "Warning: $CMDLINE_FILE not found; skipping isolcpus config"
  fi

  # Turn off onboard audio
  if lsmod | grep -wq "snd_bcm2835"; then
    echo "snd_bcm2835 is loaded, unloading..."
    # On an update run the sign container is still playing audio, which keeps the
    # module busy. The blacklist below takes care of it after a reboot, so a
    # failure here must not abort the install.
    if ! rmmod snd_bcm2835; then
      echo "Warning: unable to unload snd_bcm2835 (still in use); the blacklist applies after a reboot"
      REBOOT_REQUIRED=true
    fi
  fi
  if [ -f "$CONFIG_FILE" ]; then
    if grep -q 'dtparam=audio=on' "$CONFIG_FILE"; then
      echo "Disabling onboard audio in $CONFIG_FILE"
      sed -i 's/dtparam=audio=on/dtparam=audio=off/' "$CONFIG_FILE"
      REBOOT_REQUIRED=true
    fi
  else
    echo "Warning: $CONFIG_FILE not found; skipping onboard audio config"
  fi
  if [ ! -f /etc/modprobe.d/alsa-blacklist.conf ] || ! grep -q "blacklist snd_bcm2835" /etc/modprobe.d/alsa-blacklist.conf; then
    echo "Blacklisting snd_bcm2835 module..."
    echo "blacklist snd_bcm2835" | tee -a /etc/modprobe.d/alsa-blacklist.conf
  else
    echo "snd_bcm2835 already blacklisted"
  fi

  # Stop existing versions of nginx (from legacy non-Docker installs). The container
  # runs its own nginx on the host network, and its start command is chained with
  # `&&`, so a host nginx still holding ports 80/443 makes the container exit and
  # restart-loop. Disabling alone only takes effect on the next boot.
  if systemctl list-unit-files nginx.service &>/dev/null && systemctl list-unit-files nginx.service | grep -q nginx; then
    echo "Legacy nginx service found, stopping and disabling..."
    systemctl disable --now nginx || echo "Warning: unable to stop legacy nginx; it may keep ports 80/443 from the container"
  fi

  apt_get update

  apt_get install \
      bluez \
      ca-certificates \
      curl \
      git \
      network-manager dnsmasq-base nftables python3-qrcode python3-flask python3-waitress \
      python3-dbus

  # A single shallow clone supplies both the runtime files and the seed data
  # directories. Cloning once replaces a round trip per file and guarantees they
  # all come from the same commit.
  BLE_DIR="$INSTALL_DIR/ble"
  TEMP_CLONE="$(mktemp -d)"
  echo "Fetching PlaneSign files from $PLANESIGN_REPO_URL ($PLANESIGN_BRANCH)"
  git clone --depth 1 --branch "$PLANESIGN_BRANCH" "$PLANESIGN_REPO_URL" "$TEMP_CLONE"

  install -d \
      -o "$RUN_USER" \
      -g "$RUN_GROUP" \
      -m 755 \
      "$INSTALL_DIR"

  install -d \
      -o "$RUN_USER" \
      -g "$RUN_GROUP" \
      -m 755 \
      "$BLE_DIR"

  for file in __init__.py gatt.py planesign_ble.py planesign-ble.service wifi.py onboarding_client.py; do
    install_from_clone "ble/$file" "$BLE_DIR/$file"
  done

  bash "$TEMP_CLONE/onboarding/install.sh" "$TEMP_CLONE"
  install_from_clone sign.conf.sample "$INSTALL_DIR/sign.conf.sample"
  install_from_clone compose.yaml "$COMPOSE_FILE"

  # Persistent host directories, seeded from the same checkout. sketches and logs are not
  # tracked in the repository, so they are left empty for the runtime to populate. Each must
  # exist before `compose up`, or Docker creates the missing bind-mount source owned by root.
  for dir in datafiles sketches icons logs; do
      install -d \
          -o "$RUN_USER" \
          -g "$RUN_GROUP" \
          -m 755 \
          "$INSTALL_DIR/$dir"

      if [ -d "$TEMP_CLONE/$dir" ]; then
          cp -a "$TEMP_CLONE/$dir/." "$INSTALL_DIR/$dir/"
          chown -R "$RUN_USER:$RUN_GROUP" "$INSTALL_DIR/$dir"
      fi
  done

  install -m 644 "$TEMP_CLONE/auto_update/planesign-update.service" "$TEMP_CLONE/auto_update/planesign-update.timer" /etc/systemd/system/
  systemctl daemon-reload
  # Always enabled: AUTO_UPDATE in sign.conf decides each night whether the run does anything.
  systemctl enable --now planesign-update.timer

  rm -rf "$TEMP_CLONE"

  systemctl enable bluetooth.service >/dev/null 2>&1 || true
  systemctl is-active --quiet bluetooth.service || systemctl start bluetooth.service
  rfkill unblock bluetooth || echo "Warning: unable to unblock Bluetooth"
  (echo "power on"; echo "quit") | bluetoothctl >/dev/null 2>&1 || true

  ln --force --symbolic "$INSTALL_DIR/ble/planesign-ble.service" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable planesign-ble.service

  # Verify bluetooth adapter status
  echo "Bluetooth status:"
  rfkill list bluetooth | grep -E "Soft|Hard" || echo "  Warning: no rfkill Bluetooth status found"
  bluetoothctl show 2>/dev/null | grep -E "Name|Powered|Address" || echo "  Warning: no adapter found"

  # Add Docker's official GPG key:
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc

  # Replace the legacy repository with Docker's current deb822 format.
  rm -f /etc/apt/sources.list.d/docker.list
  cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: $(. /etc/os-release && echo "$VERSION_CODENAME")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
  apt_get update

  apt_get install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

  groupadd --force docker
  usermod -aG docker "$RUN_USER"

  systemctl enable --now docker.service
  systemctl enable --now containerd.service

  if [ ! -f "$INSTALL_DIR/sign.conf" ]; then
    install \
      -o "$RUN_USER" \
      -g "$RUN_GROUP" \
      -m 644 \
      "$INSTALL_DIR/sign.conf.sample" \
      "$INSTALL_DIR/sign.conf"
  fi

  docker compose -f "$COMPOSE_FILE" config >/dev/null
  docker compose -f "$COMPOSE_FILE" pull
  update_container

  echo "Removing unused Docker images..."
  docker image prune --force || echo "Warning: unable to prune unused Docker images"

  chown -R "$RUN_USER:$RUN_GROUP" "$INSTALL_DIR"

  # Not every Raspberry Pi OS package writes this marker, so it is only one of the checks.
  if [ -f /run/reboot-required ]; then
    echo "The system reports a pending reboot"
    REBOOT_REQUIRED=true
  fi

  if [ "$REBOOT_REQUIRED" = true ]; then
    echo "Installation and configuration completed! Rebooting..."
    # Rebooting while a package operation is in flight is what corrupts dpkg for
    # the next run, so make sure nothing is mid-install first.
    wait_for_apt_locks
    sync
    reboot
  else
    if [ "${#STOPPED_APT_TIMERS[@]}" -gt 0 ]; then
      systemctl start "${STOPPED_APT_TIMERS[@]}" || echo "Warning: unable to restart ${STOPPED_APT_TIMERS[*]}"
    fi
    # App-triggered updates run inside planesign-ble.service, and restarting it
    # kills its whole cgroup, including this installer. Restart it from a
    # transient unit once the installer has exited and reported its result.
    systemd-run --on-active=10 systemctl restart planesign-ble.service \
      || echo "Warning: unable to schedule a restart of planesign-ble.service"
    echo "Update completed; no reboot required."
  fi
}

main "$@"
