#!/bin/bash
# Called by either installer with the checked-out source tree.
set -euo pipefail
source_dir=$1
dest=/usr/local/lib/planesign-onboarding
unit=planesign-onboarding.service
changed=false
install -d -m 755 "$dest/templates" /run/planesign-onboarding/display
for source in onboarding/{service,nm_backend,hotspot,portal}.py ble/onboarding_client.py onboarding/templates/setup.html "onboarding/$unit"; do
  case "$source" in
    *"$unit") target="/etc/systemd/system/$unit" ;;
    */templates/*) target="$dest/templates/setup.html" ;;
    *) target="$dest/$(basename "$source")" ;;
  esac
  if ! cmp -s "$source_dir/$source" "$target"; then
    install -o root -g root -m 644 "$source_dir/$source" "$target"
    changed=true
  fi
done
systemctl daemon-reload
systemctl enable "$unit"
if [ "$changed" = true ]; then
  systemctl restart "$unit"
else
  systemctl start "$unit"
fi
