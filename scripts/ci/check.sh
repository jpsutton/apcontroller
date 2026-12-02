#!/bin/sh
# The fast checks every pull request runs (checks.yml): shellcheck, a Python
# syntax check, the DHCP snooping daemon's C unit tests (native, with
# sanitizers) and the version script. No dependencies are installed; the
# firmware and image are built by build.yml on pull requests into main.
set -eu
cd "$(dirname "$0")/../.."

shellcheck -x firmware/*.sh scripts/ci/*.sh scripts/update-oui.sh
python3 -m compileall -q backend/apctl backend/tests
make -s -C firmware/packages/apctl-dhcpsnoop/test check clean
echo "version $(scripts/ci/version.sh)"
