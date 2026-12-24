/**
 * Eulen's diagram browser, front door (§16.4.1) — see this directory's Dockerfile.
 *
 * **The token never reaches an argument list.** `playwright run-server --path /<token>` puts
 * the service's credential in the server process's argv, which any process in the container
 * can read back — `ps`, `/proc/<pid>/cmdline` — and which a crash report or a `set -x` would
 * print in full. This proxy holds the token in memory, authenticates the request itself, and
 * spawns Playwright with no secret of any kind: `--path` is left at its default `/`, the
 * server binds loopback only, and the child's environment is stripped of the token too, so
 * nothing in its `/proc` entry names it.
 *
 * **The external contract is unchanged.** A worker still connects to `ws://host:3000/<token>`
 * with Playwright's own client: the proxy matches the path in constant time, rewrites it to
 * `/`, and tunnels the rest of the connection byte for byte — the WebSocket handshake, then
 * every frame — to a Playwright server nothing outside this container can reach.
 *
 * **Nothing is logged about a failed attempt beyond a status code.** A rejected request does
 * not echo the path it presented, because the path is either the credential or an attempt at
 * one.
 */

import { spawn } from "node:child_process";
import { timingSafeEqual, createHash } from "node:crypto";
import { createServer, STATUS_CODES } from "node:http";
import { connect as connectSocket } from "node:net";

const token = process.env.DIAGRAM_BROWSER_TOKEN ?? "";
if (token.length < 32) {
  process.stderr.write(
    "diagram-browser: DIAGRAM_BROWSER_TOKEN must be at least 32 characters\n",
  );
  process.exit(64);
}

const publicPort = Number(process.env.PORT ?? "3000");
const internalPort = publicPort + 1;
const maxClients = process.env.DIAGRAM_BROWSER_MAX_CLIENTS ?? "10";

/** The one path that authenticates, as a digest so the comparison leaks no length or content. */
const credential = createHash("sha256").update(`/${token}`, "utf8").digest();

function authenticates(path) {
  const presented = createHash("sha256").update(path, "utf8").digest();
  return timingSafeEqual(presented, credential);
}

function refuse(socket, status) {
  socket.write(
    `HTTP/1.1 ${status} ${STATUS_CODES[status]}\r\n` +
      "Connection: close\r\nContent-Length: 0\r\n\r\n",
  );
  socket.destroySoon();
}

/**
 * The child's environment with the credential removed.
 *
 * A spawned process inherits its parent's environment, so leaving it in place would put the
 * token back where this proxy exists to keep it out of.
 */
function childEnvironment() {
  const environment = { ...process.env };
  delete environment.DIAGRAM_BROWSER_TOKEN;
  return environment;
}

const playwright = spawn(
  "playwright",
  [
    "run-server",
    "--host",
    "127.0.0.1",
    "--port",
    String(internalPort),
    "--max-clients",
    maxClients,
  ],
  { env: childEnvironment(), stdio: ["ignore", "pipe", "pipe"] },
);

playwright.stdout.on("data", (chunk) => process.stdout.write(chunk));
playwright.stderr.on("data", (chunk) => process.stderr.write(chunk));
playwright.on("error", (error) => {
  process.stderr.write(`diagram-browser: could not start Playwright: ${error.message}\n`);
  process.exit(70);
});
playwright.on("exit", (code, signal) => {
  process.stderr.write(
    `diagram-browser: Playwright exited (${signal ?? code}); the service is going down\n`,
  );
  process.exit(code ?? 1);
});

for (const signal of ["SIGTERM", "SIGINT"]) {
  process.on(signal, () => {
    playwright.kill(signal);
  });
}

/** A request's headers, replayed as a block with `Host` pointing at the internal server. */
function forwardedHeaders(request) {
  const lines = [];
  for (let index = 0; index < request.rawHeaders.length; index += 2) {
    if (request.rawHeaders[index].toLowerCase() === "host") {
      continue;
    }
    lines.push(`${request.rawHeaders[index]}: ${request.rawHeaders[index + 1]}`);
  }
  lines.push(`Host: 127.0.0.1:${internalPort}`);
  return `${lines.join("\r\n")}\r\n\r\n`;
}

const server = createServer((request, response) => {
  // Playwright's client speaks WebSocket only. Anything else is answered and dropped without
  // saying whether the path it named was close to the credential.
  response.writeHead(404, { "Content-Length": "0", Connection: "close" });
  response.end();
});

server.on("upgrade", (request, socket, head) => {
  // Node stops listening for this socket's errors once it upgrades, and an error nobody
  // listens for ends the process: one client that resets its connection would take every
  // export's browser with it. An errored socket closes, and `close` below does the rest.
  socket.on("error", () => {});
  // Split rather than parsed: `new URL` throws on a path such as `//`.
  if (!authenticates(request.url.split("?", 1)[0])) {
    refuse(socket, 404);
    return;
  }
  const upstream = connectSocket(internalPort, "127.0.0.1");
  let tunnelled = false;
  upstream.on("error", () => {
    // Before the tunnel is up an HTTP status can still be spoken, and a 502 fails the
    // worker's export at once with a reason; after that the socket carries WebSocket frames,
    // so the client learns from the close.
    if (!tunnelled) refuse(socket, 502);
  });
  upstream.on("connect", () => {
    tunnelled = true;
    // The path is rewritten to the internal server's own, so the credential is not carried
    // any further than this process.
    upstream.write(`${request.method} / HTTP/${request.httpVersion}\r\n`);
    upstream.write(forwardedHeaders(request));
    upstream.write(head);
    upstream.pipe(socket);
    socket.pipe(upstream);
  });
  upstream.on("close", () => socket.destroySoon());
  socket.on("close", () => upstream.destroy());
});

/**
 * Announce readiness only once Playwright is actually accepting connections.
 *
 * The proxy's own port is bound first, so a banner printed here would let a deploy or a CI
 * step connect to a socket whose upstream does not exist yet. Probing the internal port and
 * retrying until it answers means the line this prints is a fact a caller can act on.
 */
function announceWhenReady() {
  const probe = () => {
    const socket = connectSocket(internalPort, "127.0.0.1");
    socket.on("connect", () => {
      socket.destroy();
      process.stdout.write(
        `diagram-browser: listening on ${publicPort}, Playwright on 127.0.0.1:${internalPort}\n`,
      );
    });
    socket.on("error", () => {
      socket.destroy();
      setTimeout(probe, 200);
    });
  };
  probe();
}

server.listen(publicPort, "::", announceWhenReady)
