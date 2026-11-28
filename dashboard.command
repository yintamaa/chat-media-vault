#!/bin/sh
exec /usr/bin/python3 -B "$(dirname "$0")/dashboard.py" --open "$@"
