#!/bin/bash
# smoke.sh — shell-level smoke test for vm.sh in DRY_RUN mode (no KVM needed).
set -euo pipefail
cd "$(dirname "$0")"
export DRY_RUN=1

out=$(./vm.sh up);       echo "$out" | grep -q "qemu-system-x86_64"
out=$(./vm.sh suspend);  echo "$out" | grep -q "stop"
out=$(./vm.sh resume);   echo "$out" | grep -q "cont"
out=$(./vm.sh status);   echo "$out" | grep -q "down"
out=$(./vm.sh down);     echo "$out" | grep -q "not running"
echo "VM SMOKE PASS"