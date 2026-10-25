# syntax=docker/dockerfile:1
# Eulen's diagram browser (§16.4.1): Playwright's own server, private to the Railway project.
#
# **Playwright is not exposed directly.** `serve.sh` starts `proxy.mjs`, which authenticates
# the credential path in constant time and tunnels the connection to a Playwright server
# bound to loopback. Playwright itself runs with no `--path` and no secret in its environment,
# so the token exists only in the proxy's memory and never in any process's argument list or
# `/proc` entry.
#
# `worker-long-running` connects with Playwright's `connect` at DIAGRAM_RENDER_BROWSER_URL and
# is handed a fresh Chromium for each export; it draws the export's Mermaid diagrams with the
# Mermaid build vendored in `eulen/workspace/assets/` and closes the browser. Nothing here
# reaches the internet on Eulen's behalf, and no student content leaves the project.
#
# **The Playwright release is the one `uv.lock` pins for the Python client** — the server and
# the client must be the same release, and
# `tests/eulen/workspace/test_diagram_browser.py` fails the build the moment they differ. A
# Playwright upgrade is therefore one reviewed change: `uv.lock`, the tag and digest below,
# and `PLAYWRIGHT_VERSION`.
#
# The image is Microsoft's (Apache-2.0), pinned by digest so a rebuild cannot silently change
# the browser. It carries Chromium and its system dependencies; this adds only what Eulen's
# diagrams need beyond them:
#
# - `fonts-noto-core` — Noto Sans and Noto Naskh Arabic, the faces `MERMAID_CONFIG` names and
#   `nixpacks.toml` installs for the PDF exporter, so a diagram's Arabic labels are shaped in
#   the same typeface as the document around them.
# - `tini` — PID 1 reaps the browser processes the server launches and forwards SIGTERM on a
#   redeploy, which a Node process as PID 1 does not do.
FROM mcr.microsoft.com/playwright:v1.64.0-noble@sha256:06a9939e57531807f8d5fd76ce44b53165ffb7d7501d87ab10e285c20b1e971f

ARG PLAYWRIGHT_VERSION=1.64.0

RUN apt-get update \
    && apt-get install --yes --no-install-recommends fonts-noto-core tini \
    && rm -rf /var/lib/apt/lists/* \
    && PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 npm install --global --no-audit --no-fund "playwright@${PLAYWRIGHT_VERSION}"

COPY --chmod=0755 deploy/diagram-browser/serve.sh /usr/local/bin/diagram-browser-serve
COPY --chmod=0644 deploy/diagram-browser/proxy.mjs /usr/local/bin/diagram-browser-proxy.mjs

USER pwuser
WORKDIR /home/pwuser

# DIAGRAM_BROWSER_MAX_CLIENTS bounds concurrent browsers to what `worker-long-running` can ask
# for at once — ARQ's default of ten jobs. DIAGRAM_BROWSER_TOKEN has no default: `serve.sh`
# refuses to start without one.
ENV PORT=3000 DIAGRAM_BROWSER_MAX_CLIENTS=10

EXPOSE 3000

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/diagram-browser-serve"]
