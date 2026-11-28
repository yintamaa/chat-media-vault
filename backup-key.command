#!/bin/sh
exec /usr/bin/python3 -B "$(dirname "$0")/rotate.py" backup-key
