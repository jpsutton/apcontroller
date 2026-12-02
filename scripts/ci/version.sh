#!/bin/sh
# Print the version being released (backend/apctl/__init__.py), after checking
# that the frontend's package.json carries the same one.
set -eu
cd "$(dirname "$0")/../.."

backend=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' backend/apctl/__init__.py)
frontend=$(sed -n 's/^  "version": "\(.*\)",$/\1/p' frontend/package.json | head -n 1)

if [ -z "$backend" ]; then
	echo "version.sh: no __version__ in backend/apctl/__init__.py" >&2
	exit 1
fi
if [ "$backend" != "$frontend" ]; then
	echo "version.sh: backend is $backend but frontend/package.json is ${frontend:-missing}" >&2
	exit 1
fi
echo "$backend"
