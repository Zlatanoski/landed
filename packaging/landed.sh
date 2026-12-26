#!/usr/bin/sh
# -I: nothing in the current folder or in the user's own Python folders is imported.
exec /usr/bin/python3 -I /usr/share/landed/app_installer/__main__.py "$@"
