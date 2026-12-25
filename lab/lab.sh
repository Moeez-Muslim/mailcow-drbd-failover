#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'TEXT'
Three virtual machines to try everything on, including the failures.

  lab/lab.sh up      create and start them
  lab/lab.sh mail    send and read mail until Ctrl-C, and show what gets through
  lab/lab.sh down    delete them and their disks

Needs Lima 2 (https://lima-vm.io), 7 GB of free memory and 25 GB of disk space.
TEXT
}

template=$(dirname "$0")/node.yaml
cluster=192.168.104.100

create() {
  local name=$1 address=$2
  shift 2
  if ! grep --quiet --line-regexp "$name" <<<"$(limactl list --quiet 2>/dev/null)"; then
    limactl create --tty=false --name="$name" --set ".param.address = \"$address\"" "$@" "$template"
  fi
  limactl start "$name"
}

create_mail_node() {
  local name=$1 address=$2 disk="$1-data"
  if ! grep --quiet "\"name\":\"$disk\"" <<<"$(limactl disk list --json)"; then
    limactl disk create "$disk" --size 12GiB --format raw
  fi
  create "$name" "$address" --set ".additionalDisks = [{\"name\": \"$disk\", \"format\": false}]"
}

up() {
  local jobs=() job
  create_mail_node mailcow-a 192.168.104.11 &
  jobs+=($!)
  create_mail_node mailcow-b 192.168.104.12 &
  jobs+=($!)
  create mailcow-witness 192.168.104.13 --set '.memory = "1GiB" | .cpus = 1 | .disk = "10GiB"' &
  jobs+=($!)
  for job in "${jobs[@]}"; do
    wait "$job"
  done
  limactl list mailcow-a mailcow-b mailcow-witness
}

api() {
  limactl shell --workdir / mailcow-witness curl --silent --show-error --fail --insecure \
    --output /dev/null --header 'X-API-Key: LAB000-LAB000-LAB000-LAB000-LAB000' \
    --header 'Content-Type: application/json' --data "$2" "https://$cluster/api/v1/$1"
}

mail() {
  # If they exist already, mailcow says so and changes nothing.
  api add/domain '{"domain": "lab.example", "active": 1, "mailboxes": 10,
    "defquota": 512, "maxquota": 1024, "quota": 2048}'
  api add/mailbox '{"local_part": "user", "domain": "lab.example", "name": "Lab", "active": 1,
    "password": "correct-Horse-7-battery", "password2": "correct-Horse-7-battery", "quota": 512}'
  limactl copy "$(dirname "$0")/../tests/e2e/mailclient.py" mailcow-witness:/tmp/mailclient.py
  limactl shell --workdir / mailcow-witness python3 /tmp/mailclient.py --watch \
    --host "$cluster" --user user@lab.example --password correct-Horse-7-battery
}

down() {
  limactl delete --force mailcow-a mailcow-b mailcow-witness
  limactl disk delete --force mailcow-a-data mailcow-b-data
}

case ${1:-} in
  up | mail | down) "$1" ;;
  *)
    usage
    exit 2
    ;;
esac
