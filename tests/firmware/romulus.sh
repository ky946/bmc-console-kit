#!/bin/bash
set -euo pipefail

directory=${1:-artifacts/romulus}
mkdir -p "$directory"
chmod 700 "$directory"
cd "$directory"

image=romulus.mtd
checksum=4123fe635a9e02b2988769da185503d4bc4b847a6f29325c62bdafaf94e4384b
source_url='https://jenkins.openbmc.org/job/latest-master/label=docker-builder,target=romulus/1802/artifact/openbmc/build/tmp/deploy/images/romulus/obmc-phosphor-image-romulus.static.mtd'
if [[ ! -s "$image" ]]; then
    curl --fail --silent --show-error --location --connect-timeout 10 --max-time 120 \
      "$source_url" --output "$image.part"
    mv -- "$image.part" "$image"
fi
printf '%s  %s\n' "$checksum" "$image" | sha256sum --check
exec qemu-system-arm -M romulus-bmc -m 512 \
  -drive "file=$image,if=mtd,format=raw,snapshot=on" \
  -watchdog-action none -no-reboot \
  -nic user,hostfwd=tcp:127.0.0.1:18443-:443 \
  -display none -monitor none -serial 'unix:serial.sock,server=on,wait=off,logfile=boot.log'
