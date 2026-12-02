#!/bin/sh
# The fast checks every pull request runs (checks.yml): shellcheck, a Python
# syntax check and the version script. No dependencies are installed and
# nothing is built; build.yml does that on pull requests into main.
set -eu
cd "$(dirname "$0")/../.."

shellcheck -x firmware/*.sh scripts/ci/*.sh
python3 -m compileall -q backend/apctl backend/tests
echo "version $(scripts/ci/version.sh)"
