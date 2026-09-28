#!/bin/sh
# Starts Eulen's diagram browser (§16.4.1) — see this directory's Dockerfile.
#
# DIAGRAM_BROWSER_TOKEN becomes the endpoint's path, and the server refuses every other path,
# so it is the service's credential. It is refused here unless it is long enough to be one and
# made only of characters a URL path carries as they are: a token that needed escaping would
# name a different path in the worker's DIAGRAM_RENDER_BROWSER_URL than the one served.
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

# `::` listens on IPv6 and, through the dual-stack socket Node opens, IPv4 as well — Railway's
# private network is IPv6, and a local `docker run -p` reaches it over IPv4.
exec playwright run-server \
    --host :: \
    --port "${PORT:-3000}" \
    --path "/${token}" \
    --max-clients "${DIAGRAM_BROWSER_MAX_CLIENTS:-10}"
