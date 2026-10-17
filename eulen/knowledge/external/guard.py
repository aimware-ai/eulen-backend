"""§21.4's SSRF guard: resolve, validate, then **pin** (§21.4, §32.60).

**The extension over the reference implementation is the third verb, and it is the whole
reason this module is more than a blocklist.** §21.4 is explicit: *"Extended beyond the
reference implementation with resolve-then-validate-then-pin, because validating only the
hostname does not stop DNS rebinding — a public hostname whose A record resolves to a cloud
metadata endpoint — which is a real threat for a service on Railway."*

Validating a hostname and then handing the *hostname* to an HTTP client leaves a window
between the two: the client resolves again, and nothing says it gets the same answer. A
name whose record has a one-second TTL can answer `93.184.216.34` to the check and
`169.254.169.254` to the connection. So this module returns a `PinnedUrl` carrying the
address that was actually validated, and the fetch layer connects to *that* — there is no
second resolution to poison.

**Four rejections, each closing a different route in, and each named because §21.4 names
it.**

- **Scheme allowlist** — `file://`, `gopher://`, `data:`: a URL that never touches the
  network but reads a disk or smuggles a payload.
- **Userinfo** — `https://metadata.google.internal@example.com/`: a host a human reads as
  one thing and a parser reads as another.
- **Host syntax** — legacy IPv4 spellings (`2130706433`, `0x7f.1`, `017700000001`, `127.1`)
  that `ipaddress.ip_address()` rejects while `inet_aton`, and therefore `getaddrinfo`,
  happily accepts as loopback.
- **Resolved address** — every address the name answers with must be globally routable; one
  private answer among several rejects the whole name.

**Legacy spellings are caught by syntax, before the resolver, and that ordering is the
point.** `ipaddress.ip_address("2130706433")` raises, so a check written as *"parse it as an
IP and reject if private"* concludes the string is a hostname and passes it to
`getaddrinfo`, which resolves it to `127.0.0.1` on every platform that uses `inet_aton`.
The rule here is therefore positive rather than negative: a host is admissible only if it is
a well-formed IP literal **or** a well-formed DNS name, and every legacy spelling is neither.

**Redirects are a fetch-layer concern that this module makes expressible.** A guard applied
only to the URL a caller supplied is defeated by a `302` to `http://169.254.169.254/`, so
`fetch.py` follows redirects itself and calls back into `resolve_and_pin` for every hop.
That is why this function is cheap, side-effect-free and safe to call repeatedly.

**What this module deliberately does not do.** It does not consult `robots.txt` (§32.61,
founder decision) and it takes no view on whether a page *should* be fetched — that is the
hierarchy's judgement (§10.1.1) and the throttle's (§21.4). It answers exactly one
question: whether this URL can be reached without reaching inside Eulen's own network.

§21.4 notes that an egress proxy applying the same policy at the network layer is an
equivalent enforcement point. This is the in-process implementation; a deployment that adds
such a proxy adds defence in depth rather than replacing this, because the pin also
protects against the rebinding case a proxy that resolves independently would reintroduce.

**Two entry points, because two callers need two different promises.** `resolve_and_pin` is
the fetch-time check: it resolves, so its answer is true for the instant it was given and the
`PinnedUrl` it returns is how that truth is carried to the connection. `admissible_url` is the
syntax-only check — scheme, userinfo, host shape, internal namespace, control characters — and
resolves nothing, which is what a URL accepted *for later* needs: a monitoring target is stored
at creation and fetched on every occurrence, and a DNS answer taken at creation says nothing
about the occurrence a week on. Each occurrence resolves again, at fetch time, inside the
ladder; creation refuses only what can never be fetched.

**Every validated address is pinned, not the first.** A name with a public IPv4 and a public
IPv6 answer is routine, and pinning one while the host cannot reach it would turn a healthy
page into a connection failure. libcurl's `--resolve` takes the whole list and falls back
through it itself (measured: a dead first address, a working second, one request), and every
entry in that list has passed `_is_globally_routable`, so falling back widens nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import socket
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})
"""The only two schemes an externally fetched URL may carry.

An allowlist rather than a blocklist, because the interesting schemes are the ones nobody
thought to list: `file://` reads the container's disk, `gopher://` can be shaped into a
request against an internal service that speaks a line protocol, and `data:` carries a
payload that never leaves the process. Enumerating what is permitted makes the next
exotic scheme rejected by default rather than by an update.
"""

BLOCKED_SUFFIXES: Final[tuple[str, ...]] = (
    ".local",
    ".localhost",
    ".internal",
    ".intranet",
    ".lan",
    ".home.arpa",
    ".corp",
    ".private",
)
"""Name suffixes that denote an internal namespace, rejected before resolution (§21.4).

**`.internal` is the one that matters most on the platform Eulen runs on**: Google Cloud's
metadata service answers to `metadata.google.internal`, and a name-based rejection catches
it even where a split-horizon resolver would have returned an address that looked ordinary.
The rest are the standing private-use namespaces — `.local` is mDNS, `.home.arpa` is the
reserved residential zone, and `.corp`/`.lan`/`.intranet` are what enterprise resolvers
serve internally.

Suffix matching rather than exact matching, because the whole zone is internal: rejecting
`internal` and admitting `db.internal` would be a rule that stops nothing.
"""

BLOCKED_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "metadata", "metadata.goog"})
"""Bare names with no dot that still resolve internally.

`localhost` needs no explanation. `metadata` and `metadata.goog` are the short forms a cloud
resolver answers for its own metadata endpoint, and neither carries a suffix the table above
would catch.
"""

_DNS_LABEL: Final = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
"""One label of a well-formed DNS name.

Lower-case ASCII only, because `_normalise_host` has already applied IDNA — an
internationalised name arrives here as its `xn--` form, and a name that cannot be encoded
that way is not a name. The lookarounds refuse leading and trailing hyphens, which is what
distinguishes a hostname from a fragment of shell.
"""

_DNS_TLD: Final = re.compile(r"^(?!0x)[a-z0-9-]*[a-z][a-z0-9-]*$")
"""The rightmost label of a real DNS name: it contains a letter and does not begin `0x`.

**This is the rule that actually closes the legacy-IPv4 route, and it was added because
testing showed the label rule alone did not.** `2130706433` is a single label and is
rejected for that — but `127.1` and `0x7f.1` are *two* well-formed labels each, so a guard
built only from `_DNS_LABEL` admits them as hostnames and then depends on `getaddrinfo`
returning loopback for the per-address check to catch. Depending on a platform resolver's
`inet_aton` behaviour to hold a security boundary is depending on something that varies by
libc, by musl-versus-glibc, and by whether a search domain happens to match first.

A real top-level domain always contains a letter (RFC 1123's requirement that a TLD not be
all-numeric exists for exactly this ambiguity), and no real label begins `0x`. So the
positive rule is the honest one: if the rightmost label could be read as a number, the host
is a numeric address spelled unusually, and §21.4 rejects it outright rather than resolving
it to find out.
"""

MAX_HOSTNAME_LENGTH: Final = 253
"""The longest a DNS name may be, per the protocol. A longer string is malformed rather
than merely unusual, and rejecting it here keeps `getaddrinfo` from deciding."""

MAX_URL_LENGTH: Final = 2_048
"""The longest URL this guard admits.

Two thousand and forty-eight is the figure browsers, CDNs and most origins converge on, and
it is a bound on what a stored or model-visible URL can carry: a monitoring target is
interpolated into a prompt on every occurrence, and an unbounded string there is an
attacker-chosen paragraph. A URL longer than any origin accepts is not one a fetch can serve."""

_NAT64_WELL_KNOWN: Final = ipaddress.ip_network("64:ff9b::/96")
"""RFC 6052's well-known NAT64 prefix. An address under it *embeds* an IPv4 address in its last
32 bits and a NAT64 gateway translates it, so `64:ff9b::7f00:1` is `127.0.0.1` for any host
behind one. `ipaddress` calls the prefix global, so the check unwraps it."""

_NAT64_LOCAL_USE: Final = ipaddress.ip_network("64:ff9b:1::/48")
"""RFC 8215's local-use NAT64 prefix: by definition an operator's own translation range, so
never a public destination."""

_IPV4_COMPATIBLE: Final = ipaddress.ip_network("::/96")
"""RFC 4291's IPv4-compatible range, deprecated and still routable through some stacks.

`::7f00:1` is `127.0.0.1` to anything that implements the old rule, and `ipaddress` reports
both `is_global` and every v4 predicate as though it were an ordinary global unicast address —
which is why it needed naming here rather than falling out of the positive predicate. Nothing
legitimate resolves to it: the range was deprecated precisely because it has no use.

**Refused whole rather than unwrapped.** Unwrapping it, as the mapped form is unwrapped, would
admit `::a.b.c.d` for a public IPv4 destination; but no correct deployment serves one, and a
representations table that admits the obsolete spelling is a table with a hole in it.
"""

_IPV4_TRANSLATED: Final = ipaddress.ip_network("::ffff:0:0:0/96")
"""RFC 2765 (SIIT) IPv4-translated addresses: `::ffff:0:7f00:1` is `127.0.0.1` again.

Disjoint from the IPv4-*mapped* range (`::ffff:0:0/96`) that `ipaddress.ipv4_mapped` handles:
the mapped form puts the address in the last 32 bits after 80 bits of zero, while this one
carries an extra zero group before it, which is exactly why the library's own unwrapping does
not see it and P3 measured it admitted.
"""

NAT64_DISCOVERY_NAME: Final = "ipv4only.arpa"
"""RFC 7050's well-known name for finding the resolver's own DNS64 prefix.

It carries AAAA records **only** when a DNS64 is synthesising them, and the value it carries is
this host's prefix with the well-known IPv4 pair placed through it — so a successful lookup is
positive evidence of the prefix, and a failure is evidence that the resolver translates nothing
and therefore cannot have produced a NAT64 address for any other name either.
"""

NAT64_WELL_KNOWN_IPV4: Final[frozenset[str]] = frozenset({"192.0.0.170", "192.0.0.171"})
"""The two addresses RFC 7050 places inside `ipv4only.arpa`'s AAAA records.

Both, because a resolver may answer with either or both — `.170` is the historical one and
`.171` is the address RFC 7050 §3 added for the case where the original was already in use.
"""

_NAT64_PREFIX_LENGTHS: Final[tuple[int, ...]] = (32, 40, 48, 56, 64, 96)
"""Every prefix length RFC 6052 admits, and the order they are tested in.

The IPv4 bits sit in a *different place* at each length, so the record's own value is the only
evidence about which one this resolver uses: the extraction below succeeds for exactly the
length in force, because the payload it recovers has to be RFC 7050's well-known pair.
"""

NAT64_PREFIX_TTL_SECONDS: Final = 600.0
"""How long a discovered prefix is trusted (§4.4).

A prefix belongs to the network a deployment runs in rather than to a request, and re-deriving
it per fetch would put a DNS query in front of every IPv6 hop for an answer that changes when an
operator changes it. Ten minutes: long enough that the lookup is amortised to nothing, short
enough that a fleet moved between networks notices within one of them.
"""

_nat64_discovered: tuple[float, ipaddress.IPv6Network | None] | None = None
"""The last discovery and when it was made, or `None` before the first (see the TTL constant).

Assignment rather than a lock: two threads racing to refresh it compute the same answer, and
the worst case of the race is that both do the lookup.
"""


class SSRFRejectedError(ValueError):
    """A URL was refused before any connection was attempted (§21.4).

    Carries the URL and a stable machine-readable `reason`, because §10.11 needs a caller
    able to record *why* a rung produced nothing, and free text is not something §25.3 can
    group by. It is a `ValueError` rather than a bespoke hierarchy: the URL is bad input,
    and every caller in this package treats it as a failed fetch rather than a condition to
    branch on.
    """

    def __init__(self, url: str, reason: str) -> None:
        self.url = url
        self.reason = reason
        super().__init__(f"Refused to fetch {url!r}: {reason}.")


@dataclass(frozen=True, slots=True)
class PinnedUrl:
    """A URL that has been validated, together with the addresses it must be fetched from.

    **The addresses are not advisory.** They are the output of the validation that permitted
    this fetch at all, and a fetcher that resolved `host` again instead of connecting to one of
    them would reintroduce exactly the rebinding window §21.4 extends the reference
    implementation to close. `resolve_directive` below is how that obligation is discharged
    for the one rung that connects from inside Eulen's network.
    """

    url: str
    """The normalised absolute URL, fragment removed."""

    host: str
    """The hostname, IDNA-encoded and lower-cased.

    Kept alongside the addresses because TLS still needs it: certificate verification and SNI
    are performed against the *name*, and connecting to a pinned address does not and must
    not weaken either. Pinning changes where the packets go, never what is trusted.
    """

    addresses: tuple[str, ...]
    """Every IP literal the name resolved to, each one validated. Never empty."""

    port: int
    scheme: str

    @property
    def address(self) -> str:
        """The first validated address — the one a single-address consumer pins."""
        return self.addresses[0]

    @property
    def resolve_directive(self) -> str:
        """The pin, in libcurl's `--resolve` vocabulary: `host:port:addr[,addr…]`.

        libcurl reads this as a pre-seeded DNS cache entry, so the connection goes to a
        validated address while SNI, `Host:` and certificate verification all still use
        `host`. That is precisely the semantics the pin needs, and getting it from the
        transport rather than reimplementing it is what keeps the TLS half correct.

        IPv6 literals are bracketed, the spelling libcurl documents. Both spellings were
        measured to work; the documented one does not depend on how a given libcurl splits a
        colon-separated string.
        """
        rendered = ",".join(
            f"[{address}]" if ":" in address else address for address in self.addresses
        )
        return f"{self.host}:{self.port}:{rendered}"


Resolver = Callable[[str, int], Sequence[str]]
"""How a hostname becomes addresses.

Injected rather than called directly so the rebinding case is testable: the property that
matters is that the *pinned* address is used, and demonstrating it requires a resolver whose
second answer differs from its first. A test that could not do that would be asserting the
blocklist and calling it a rebinding test.
"""


def system_resolver(host: str, port: int) -> Sequence[str]:
    """Resolve `host` through the platform resolver, returning every address it offers.

    **Every address, not the first.** A name that answers with one public address and one
    private one is the multi-answer variant of the same attack, and a validator that
    checked only the address it happened to pick would pass it roughly half the time —
    which is worse than failing, because it is intermittent.
    """
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return tuple(dict.fromkeys(str(info[4][0]) for info in infos))


def _normalise_host(raw: str) -> str:
    """A hostname in the one form the checks below are written against.

    IDNA-encoded, so an internationalised name is compared in its `xn--` form rather than in
    whatever visually-confusable Unicode it arrived as — homograph names are a real way to
    make a blocked suffix look like an allowed one. A trailing dot is stripped: `example.com.`
    is the same name fully qualified, and leaving it would make the suffix table miss.
    """
    host = raw.strip().rstrip(".").casefold()
    if not host:
        raise ValueError("empty host")
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        # Not an encodable name. It may still be an IP literal, which IDNA has no opinion
        # about, so the caller decides — but anything else has already failed to be a name.
        return host


def _as_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """`host` as an IP literal, or `None` if it is not one.

    Strict by construction: `ipaddress.ip_address` refuses every legacy spelling, which is
    exactly the property this guard depends on. A `None` here does **not** mean "therefore a
    hostname" — `_check_hostname` still has to prove that separately, and that two-sided
    proof is what closes the `2130706433` route.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _embedded_ipv4(packed: bytes, prefix_length: int) -> ipaddress.IPv4Address | None:
    """The IPv4 address a NAT64 prefix of `prefix_length` embeds in `packed` (RFC 6052 §2.2).

    Six placements, one per length, and the `u` octet at bits 64–71 of every length below `/96`
    is skipped rather than read: RFC 6052 requires it to be zero and reserves it, so an address
    that sets it is not one this function can recover an address from — and returning `None`
    there is what makes a malformed embedding fail closed rather than be validated as the wrong
    destination.
    """
    if prefix_length == 96:
        return ipaddress.IPv4Address(packed[12:16])
    if prefix_length == 64:
        return ipaddress.IPv4Address(packed[9:13])
    if prefix_length == 32:
        return ipaddress.IPv4Address(packed[4:8])
    if packed[8:9] != b"\x00":
        return None
    if prefix_length == 40:
        return ipaddress.IPv4Address(packed[5:8] + packed[9:10])
    if prefix_length == 48:
        return ipaddress.IPv4Address(packed[6:8] + packed[9:11])
    if prefix_length == 56:
        return ipaddress.IPv4Address(packed[7:8] + packed[9:12])
    return None


def _nat64_prefix_of(address: ipaddress.IPv6Address) -> ipaddress.IPv6Network | None:
    """The NAT64 prefix `address` reveals about the resolver that produced it (RFC 7050).

    Recognised by trying every length RFC 6052 admits and keeping the one whose extraction
    returns RFC 7050's well-known pair: `ipv4only.arpa` is the one name whose value is *known*
    in advance, which is what makes the length recoverable from a single answer.
    """
    packed = address.packed
    for length in _NAT64_PREFIX_LENGTHS:
        embedded = _embedded_ipv4(packed, length)
        if embedded is not None and str(embedded) in NAT64_WELL_KNOWN_IPV4:
            prefix = packed[: length // 8] + bytes(16 - length // 8)
            return ipaddress.IPv6Network((prefix, length))
    return None


def discover_nat64_prefix(*, resolver: Resolver = system_resolver) -> ipaddress.IPv6Network | None:
    """The resolver's own NAT64 prefix, per RFC 7050, or `None` where it has none.

    **Positive evidence, not a guess.** A NAT64 prefix is a deployment's own translation range
    and is discoverable only from inside that deployment: resolve `ipv4only.arpa`, and a
    resolver that translates anything answers with the prefix in force. `None` means this
    resolver synthesises nothing, so it cannot hand back a NAT64 address for any other name
    either — which is why "no prefix found" is a safe answer rather than an unknown one.

    Never raises: a lookup that fails, times out, answers with nothing, or reaches a resolver
    double that only knows the hosts a test asked about is the `None` case. That breadth is
    deliberate — discovery is an *extra* check layered over the rejections above it, and a
    guard whose security decision depended on this succeeding would have made the safe answer
    the fragile one. What it protects is the address a DNS64 would otherwise have synthesised,
    and a resolver that cannot answer at all is not one that synthesises.
    """
    try:
        answers = resolver(NAT64_DISCOVERY_NAME, 0)
    except Exception:
        logger.info(
            "DNS64 prefix discovery did not answer; no NAT64 translation assumed", exc_info=True
        )
        return None
    for candidate in answers:
        answer = _as_ip(candidate)
        if isinstance(answer, ipaddress.IPv6Address):
            prefix = _nat64_prefix_of(answer)
            if prefix is not None:
                return prefix
    return None


def _nat64_in_force(*, resolver: Resolver = system_resolver) -> ipaddress.IPv6Network | None:
    """`discover_nat64_prefix`, cached for `NAT64_PREFIX_TTL_SECONDS` (§4.4)."""
    global _nat64_discovered
    moment = time.monotonic()
    if _nat64_discovered is not None and moment - _nat64_discovered[0] < NAT64_PREFIX_TTL_SECONDS:
        return _nat64_discovered[1]
    prefix = discover_nat64_prefix(resolver=resolver)
    _nat64_discovered = (moment, prefix)
    return prefix


def _is_globally_routable(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    nat64: ipaddress.IPv6Network | None = None,
) -> bool:
    """Whether an address is a unicast destination out on the public internet (§21.4).

    **One positive predicate rather than a list of exclusions.** `is_global` is false for
    loopback, private ranges, link-local — which is where `169.254.169.254` lives, the
    address this whole module exists for — the unspecified address, and the carrier-grade
    NAT range that `is_private` alone reports as false. Enumerating exclusions instead would
    mean the next reserved allocation is admitted until somebody notices.

    Five cases `is_global` alone gets wrong for this purpose, each found by probing it:

    - **Multicast.** `224.0.0.1` and `ff02::1` are "global" to the predicate and are not a
      destination a fetch can have; admitting them makes the guard's answer depend on what
      the transport does with a group address.
    - **An IPv4-mapped IPv6 address** is unwrapped first. `::ffff:127.0.0.1` answers the v6
      predicates correctly today, and relying on that is relying on a library detail to hold a
      security boundary; unwrapping makes the check explicitly about the address that will
      actually be reached.
    - **NAT64.** `64:ff9b::/96` carries an IPv4 address in its last 32 bits, which a NAT64
      gateway translates; the predicate calls the prefix global, so `64:ff9b::7f00:1` — the
      loopback of whatever sits behind the gateway — was admitted. The embedded address is
      what is validated. The local-use prefix `64:ff9b:1::/48` is an operator's own
      translation range and is refused outright.
    - **The two obsolete IPv4-embedding forms**, `::/96` (compatible) and `::ffff:0:0:0/96`
      (translated), are refused outright rather than unwrapped — see each constant. Both are
      `is_global` to the library and both embed a v4 destination, which is the whole of what
      made them a way past this function.
    - **A NAT64 prefix that is not the well-known one.** RFC 6052 admits any network under
      which an operator may translate, and no property of an address says whether it is one:
      `2a00:1450:4001:64:0:a:0:1` is an ordinary address to this predicate and `10.0.0.1` to a
      DNS64 that uses `/64`. `nat64` is that deployment's discovered prefix
      (`discover_nat64_prefix`), and an address under it is validated by the IPv4 address it
      carries, exactly as the well-known prefix is. `None` — no DNS64 in front of this
      resolver — leaves the predicate reading the address as the ordinary unicast address it is.
    """
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _is_globally_routable(address.ipv4_mapped)
        if address in _NAT64_WELL_KNOWN:
            return _is_globally_routable(ipaddress.IPv4Address(address.packed[-4:]))
        if address in _NAT64_LOCAL_USE:
            return False
        if address in _IPV4_COMPATIBLE or address in _IPV4_TRANSLATED:
            return False
        if nat64 is not None and address in nat64:
            embedded = _embedded_ipv4(address.packed, nat64.prefixlen)
            if embedded is None:  # pragma: no cover — every admitted length recovers one
                return False
            return _is_globally_routable(embedded)
    if address.is_multicast:
        return False
    return bool(address.is_global)


def _check_hostname(url: str, host: str) -> None:
    """Reject a name that is internal, malformed, or not a name at all (§21.4)."""
    if host in BLOCKED_HOSTS:
        raise SSRFRejectedError(url, f"{host!r} is an internal name")
    if any(host.endswith(suffix) for suffix in BLOCKED_SUFFIXES):
        raise SSRFRejectedError(url, f"{host!r} is in a private namespace")
    if len(host) > MAX_HOSTNAME_LENGTH:
        raise SSRFRejectedError(url, "the hostname is longer than DNS permits")
    labels = host.split(".")
    # The positive rule that closes the legacy-spelling route: not an IP literal (the caller
    # already established that), a well-formed multi-label DNS name, **and** a rightmost
    # label that could not be read as a number. `2130706433` fails the label count,
    # `017700000001` fails it too, and `127.1` and `0x7f.1` fail the TLD rule — so all four
    # land here rather than at a resolver whose `inet_aton` would turn them into loopback.
    if len(labels) < 2 or not all(_DNS_LABEL.match(label) for label in labels):
        raise SSRFRejectedError(url, "the host is neither an IP address nor a valid hostname")
    if not _DNS_TLD.match(labels[-1]):
        raise SSRFRejectedError(url, "the host is a numeric address in a non-standard spelling")


@dataclass(frozen=True, slots=True)
class _Admitted:
    """A URL that passed every check that needs no network: what is left to prove is where
    its host points."""

    url: str
    scheme: str
    host: str
    port: int
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None


def _admit(url: str) -> _Admitted:
    """Every refusal that is a fact about the URL's *spelling* (§21.4), and nothing that
    needs a resolver.

    Shared by both entry points so that "admissible" means one thing: a URL `admissible_url`
    accepted can still be refused at fetch time for where it resolves, but never for how it
    is written.
    """
    candidate = url.strip()
    if len(candidate) > MAX_URL_LENGTH:
        raise SSRFRejectedError(url[:80], f"the URL is longer than {MAX_URL_LENGTH} characters")
    if any(ord(character) <= 0x20 or ord(character) == 0x7F for character in candidate):
        # `urlsplit` silently discards tab, carriage return and line feed, so a URL carrying
        # them parses as a different string from the one that was stored or interpolated into
        # a prompt. Refused rather than cleaned: nothing legitimate contains one.
        raise SSRFRejectedError(url[:80], "the URL contains whitespace or control characters")
    parts = urlsplit(candidate)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFRejectedError(url, f"scheme {parts.scheme!r} is not http or https")
    if parts.username is not None or parts.password is not None:
        # §21.4's first named rejection. A URL carrying userinfo is one a human reads as
        # naming the host after the `@` and some parsers read as naming the host before it,
        # and the disagreement is the exploit rather than a side effect of it.
        raise SSRFRejectedError(url, "the URL carries userinfo")

    raw_host = parts.hostname
    if not raw_host:
        raise SSRFRejectedError(url, "the URL has no host")
    try:
        host = _normalise_host(raw_host)
    except ValueError as error:
        raise SSRFRejectedError(url, "the host is malformed") from error

    try:
        port = parts.port
    except ValueError as error:
        # `urlsplit` defers port parsing to attribute access, so a non-numeric port arrives
        # here rather than at construction. It is malformed input, not a policy rejection.
        raise SSRFRejectedError(url, "the port is not a number") from error

    literal = _as_ip(host)
    if literal is not None:
        if not _is_globally_routable(literal):
            raise SSRFRejectedError(url, f"{host} is not a globally routable address")
    else:
        _check_hostname(url, host)
    return _Admitted(
        url=normalise_url(candidate),
        scheme=scheme,
        host=host,
        port=port if port is not None else (443 if scheme == "https" else 80),
        literal=literal,
    )


def admissible_url(url: str) -> str:
    """The normalised form of `url`, if nothing about how it is written makes it unfetchable.

    The check for a URL accepted *now* and fetched *later* (§14.3's monitoring target). It
    resolves nothing, deliberately — see this module's docstring — so it proves the URL is
    well-formed, http(s), unambiguous about its host and not in an internal namespace, and says
    nothing about where the host points today. Raises `SSRFRejectedError`.
    """
    return _admit(url).url


def resolve_and_pin(url: str, *, resolver: Resolver = system_resolver) -> PinnedUrl:
    """Validate `url` and return the addresses it must be fetched from (§21.4).

    The order is the name of the mechanism and it is not rearrangeable: **resolve**, then
    **validate every answer**, then **pin what was validated**. Validating before resolving
    would check a string; resolving after validating would check one answer and connect to
    another.

    An IP literal in the URL skips resolution and is validated directly — there is nothing
    to rebind, and the pin is the literal itself.

    Raises `SSRFRejectedError` for every refusal, with a stable reason. It never returns a
    partially-validated result: a caller holding a `PinnedUrl` holds proof that every check
    passed.
    """
    admitted = _admit(url)
    if admitted.literal is not None:
        # Re-validated with the deployment's own NAT64 prefix, which `_admit` could not know:
        # it is written against the URL's spelling and resolves nothing (§21.4's "checked by
        # syntax at creation and in full at each occurrence", read for a literal).
        addresses: tuple[str, ...] = (str(admitted.literal),)
        if isinstance(admitted.literal, ipaddress.IPv6Address) and not _is_globally_routable(
            admitted.literal, nat64=_nat64_in_force(resolver=resolver)
        ):
            raise SSRFRejectedError(url, f"{admitted.host} is not a globally routable address")
    else:
        try:
            answers = tuple(dict.fromkeys(resolver(admitted.host, admitted.port)))
        except OSError as error:
            raise SSRFRejectedError(url, "the host could not be resolved") from error
        if not answers:
            raise SSRFRejectedError(url, "the host resolved to no addresses")
        # Discovered once, and only where an answer is IPv6: a name that resolved to v4 only
        # cannot be pointing at a NAT64 translation, so the lookup would buy nothing.
        routable = [_as_ip(candidate) for candidate in answers]
        nat64 = (
            _nat64_in_force(resolver=resolver)
            if any(isinstance(answer, ipaddress.IPv6Address) for answer in routable)
            else None
        )
        for answer in routable:
            if answer is None or not _is_globally_routable(answer, nat64=nat64):
                # One private answer rejects the whole name. A resolver that returns a
                # public address and an internal one is the multi-answer form of rebinding,
                # and admitting the name because *an* answer was acceptable would make the
                # outcome depend on which address the transport happened to try first.
                raise SSRFRejectedError(url, f"{admitted.host} resolves to a non-routable address")
        addresses = answers
    return PinnedUrl(
        url=admitted.url,
        host=admitted.host,
        addresses=addresses,
        port=admitted.port,
        scheme=admitted.scheme,
    )


async def resolve_and_pin_async(url: str, *, resolver: Resolver = system_resolver) -> PinnedUrl:
    """`resolve_and_pin`, off the event loop.

    `getaddrinfo` is a blocking call, and the ladder runs it once per hop on a loop that is
    also serving every other student: a slow or failing resolver stalled all of them for as
    long as it took. A worker thread bounds that to the one fetch that asked.
    """
    return await asyncio.to_thread(resolve_and_pin, url, resolver=resolver)


def normalise_url(url: str) -> str:
    """One canonical spelling of a URL, for fetching and for §10.10's cache key.

    Scheme and host lower-cased, a redundant default port dropped, and the fragment
    removed — a fragment is never sent to a server, so two URLs differing only in one are
    one page and must not be two cache entries.

    **The query string is kept exactly as it arrived.** It is semantically significant far
    more often than it is noise: a paper is `?id=…`, a search result is `?q=…`, and a
    normaliser that reordered or pruned parameters would silently fetch a different page
    than the one the router chose.
    """
    parts = urlsplit(url.strip())
    host = parts.hostname or ""
    with contextlib.suppress(ValueError):
        host = _normalise_host(host)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    default_port = 443 if scheme == "https" else 80
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


__all__ = [
    "ALLOWED_SCHEMES",
    "BLOCKED_HOSTS",
    "BLOCKED_SUFFIXES",
    "MAX_HOSTNAME_LENGTH",
    "MAX_URL_LENGTH",
    "NAT64_DISCOVERY_NAME",
    "NAT64_PREFIX_TTL_SECONDS",
    "NAT64_WELL_KNOWN_IPV4",
    "PinnedUrl",
    "Resolver",
    "SSRFRejectedError",
    "admissible_url",
    "discover_nat64_prefix",
    "normalise_url",
    "resolve_and_pin",
    "resolve_and_pin_async",
    "system_resolver",
]
