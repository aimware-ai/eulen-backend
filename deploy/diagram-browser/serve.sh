#!/bin/sh
# Starts Eulen's diagram browser (§16.4.1) — see this directory's Dockerfile.
#
# DIAGRAM_BROWSER_TOKEN becomes the endpoint's path, and the proxy refuses every other path,
# so it is the service's credential. It is refused here unless it is long enough to be one and
# made only of characters a URL path carries as they are: a token that needed escaping would
# name a different path in the worker's DIAGRAM_RENDER_BROWSER_URL than the one served.
#
# **It is handed over in the environment and nowhere else.** `proxy.mjs` authenticates the
# request itself and starts Playwright with no `--path`, so the credential is not in any
# process's argument list.
set -eu

token="${DIAGRAM_BROWSER_TOKEN:-}"
if [ "${#token}" -lt 32 ]; then
    echo "diagram-browser: DIAGRAM_BROWSER_TOKEN must be at least 32 characters" >&2
    exit 64
fi
case "$token" in
    *[!A-Za-z0-9_-]*)
        echo "diagram-browser: DIAGRAM_BROWSER_TOKEN may contain only A-Z, a-z, 0-9, _ and -" >&2
        exit 64
        ;;
esac

exec node /usr/local/bin/diagram-browser-proxy.mjs
