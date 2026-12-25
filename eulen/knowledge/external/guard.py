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
  happily accepts as loopback. Brackets are the same kind of claim: a bracketed host that is
  not a plain IPv6 address (an IPvFuture literal, or one with a zone identifier) is refused,
  because stripping its brackets would name a different host.
- **Resolved address** — every address the name answers with must be globally routable; one
  private answer among several rejects the whole name.

**An IPv6 address may carry an IPv4 destination, and the embedded address is what is
validated.** That is a property of the *address*, so it holds for a literal and for a
resolved answer alike, and it is why the predicate below is not simply `is_global`:

- **IPv4-mapped** (`::ffff:127.0.0.1`) — unwrapped.
- **NAT64** (`64:ff9b::/96` well known, `64:ff9b:1::/48` local use) — the well-known prefix
  is unwrapped, the local-use range is refused outright.
- **IPv4-compatible** (`::/96`, e.g. `::7f00:1`) and **IPv4-translated**
  (`::ffff:0:0:0/96`, e.g. `::ffff:0:127.0.0.1`) — the two deprecated transition forms,
  refused outright: nothing on the public internet is addressed that way, and both carry
  an IPv4 destination a stack may act on.
- **A network-specific NAT64 prefix** — an operator's own translation range, which is only
  knowable by asking. RFC 7050's probe (`ipv4only.arpa`) names it, and every RFC 6052
  layout is then read by its embedded IPv4 address. See `_nat64_prefixes` — including what
  happens when the probe cannot be answered at all, which is the only case in this module
  that fails closed.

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
import re
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit, urlunsplit

import idna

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

_NAT64_PROBE: Final = "ipv4only.arpa"
"""RFC 7050's discovery name.

A host that runs DNS64 answers it with a **synthesised AAAA** built from the probe's A
record (192.0.0.170 / 192.0.0.171) under whatever prefix that deployment translates with.
So the answer is not a destination — it is a statement about this host's own network, and
the only way to learn a network-specific prefix without being told it. A host with no NAT64
answers with the A records alone (or not at all), which is `_nat64_prefixes` returning
nothing and the checks below behaving exactly as they did before this existed.
"""

_NAT64_PROBE_ADDRESSES: Final[frozenset[bytes]] = frozenset(
    {b"\xc0\x00\x00\xaa", b"\xc0\x00\x00\xab"}
)
"""The probe's two A records, 192.0.0.170 and 192.0.0.171, as the four bytes a synthesis
places in the address. Finding one of them at an RFC 6052 position *is* finding the prefix."""

_IPV4_COMPATIBLE: Final = ipaddress.ip_network("::/96")
"""RFC 4291's deprecated IPv4-compatible range: `::7f00:1` is 127.0.0.1 to a stack that
still honours the old form, and `ipaddress` calls the range global."""

_IPV4_TRANSLATED: Final = ipaddress.ip_network("::ffff:0:0:0/96")
"""RFC 2765's IPv4-translated range: `::ffff:0:7f00:1` is 127.0.0.1 to an SIIT host, and
`ipaddress` calls the range global too. Distinct from the IPv4-*mapped* `::ffff:0:0/96`,
which is a different prefix with a different meaning."""

_RFC6052_PREFIX_LENGTHS: Final = (32, 40, 48, 56, 64, 96)
"""Every prefix length RFC 6052 defines a layout for. All six are read, not the two common
ones: the layout is a property of the deployment, and one that only handled /96 would be a
check the address's spelling decides whether to apply."""

_UNDISCOVERABLE_TRANSLATION: Final = (
    "this host could not be asked whether it translates IPv6, so an IPv6 destination cannot "
    "be validated"
)
"""The reason an IPv6 destination is refused when RFC 7050's probe cannot be answered.

**A stable string, because a rung records it**: §10.11 needs a caller able to say *why* a rung
produced nothing, and this is the one refusal here that is about the guard's own knowledge
rather than about the URL. It is also the guard's only fail-closed path — see
`resolve_and_pin`."""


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


def _bracketed(host: str) -> str:
    """`host` as it is written where a colon would otherwise be ambiguous.

    `urlsplit` hands back an IPv6 literal without its brackets, and a URL authority or a
    libcurl `--resolve` entry is split on colons: unbracketed, `2606:4700::1111:8443` cannot
    be told from an address followed by a port, and libcurl refuses the URL outright
    (measured: "Port number was not a decimal number"). Only an IPv6 literal contains a colon
    here, so the colon is the test.
    """
    return f"[{host}]" if ":" in host else host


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
    def resolve_directive(self) -> str:
        """The pin, in libcurl's `--resolve` vocabulary: `host:port:addr[,addr…]`.

        libcurl reads this as a pre-seeded DNS cache entry, so the connection goes to a
        validated address while SNI, `Host:` and certificate verification all still use
        `host`. That is precisely the semantics the pin needs, and getting it from the
        transport rather than reimplementing it is what keeps the TLS half correct.

        IPv6 literals are bracketed, the spelling libcurl documents — in the addresses, and
        in `host` too when the URL named a literal, where the unbracketed form is a host token
        full of colons that no libcurl can split from the port. Both spellings of an address
        were measured to work; the documented one does not depend on how a given libcurl
        splits a colon-separated string.
        """
        rendered = ",".join(_bracketed(address) for address in self.addresses)
        return f"{_bracketed(self.host)}:{self.port}:{rendered}"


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
    make a blocked suffix look like an allowed one. Encoded as a browser does, by UTS 46's mapping
    and nothing stricter: the standard library's 2003 rules turn `straße.de` into another site's
    name, and those of 2008 refuse `i❤.ws`. A trailing dot is stripped: `example.com.` is the same
    name fully qualified, and leaving it would make the suffix table miss.
    """
    host = raw.strip().rstrip(".")
    if not host:
        raise ValueError("empty host")
    try:
        mapped = idna.uts46_remap(host, std3_rules=False)
    except UnicodeError:
        # Not a name, and the caller's checks refuse it as one.
        return host.casefold()
    return ".".join(
        label if label.isascii() else f"xn--{label.encode('punycode').decode('ascii')}"
        for label in mapped.split(".")
    )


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


def _rfc6052_embedded(address: ipaddress.IPv6Address, prefix_length: int) -> ipaddress.IPv4Address:
    """The IPv4 address an RFC 6052 layout carries, per its §2.2 table.

    Read positionally rather than parsed: the standard places the embedded address's bits
    immediately after the prefix, skips bits 64–71 (the `u` octet, which it requires to be
    zero), and continues. So each prefix length is a different slice, and the two common
    ones (`/96` and `/64`) are two of six rather than the rule.
    """
    packed = address.packed
    match prefix_length:
        case 32:
            return ipaddress.IPv4Address(packed[4:8])
        case 40:
            return ipaddress.IPv4Address(packed[5:8] + packed[9:10])
        case 48:
            return ipaddress.IPv4Address(packed[6:8] + packed[9:11])
        case 56:
            return ipaddress.IPv4Address(packed[7:8] + packed[9:12])
        case 64:
            return ipaddress.IPv4Address(packed[9:13])
        case 96:
            return ipaddress.IPv4Address(packed[12:16])
    raise ValueError(f"RFC 6052 defines no layout at /{prefix_length}.")  # pragma: no cover


def _rfc6052_prefix(address: ipaddress.IPv6Address) -> ipaddress.IPv6Network | None:
    """The NAT64 prefix a probe answer was synthesised under, or `None` if it was not.

    An answer is recognised by carrying one of the probe's own A records at a layout
    position **and** keeping RFC 6052's `u` octet zero, which no ordinary address does by
    accident: a false prefix would refuse a legitimate destination, so the test is the
    standard's, not a heuristic on the bytes.
    """
    for length in _RFC6052_PREFIX_LENGTHS:
        if length <= 64 and address.packed[8] != 0:
            continue
        if _rfc6052_embedded(address, length).packed in _NAT64_PROBE_ADDRESSES:
            return ipaddress.IPv6Network((address, length), strict=False)
    return None


def _nat64_prefixes(resolver: Resolver) -> tuple[ipaddress.IPv6Network, ...] | None:
    """Every NAT64 prefix this host translates with, or `None` where it could not be asked.

    **Asked for, because it cannot be known.** A network-specific NAT64 prefix is an
    operator's choice; `2a00:…::/96` embedding `10.0.0.1` looks exactly like an ordinary
    global address to every predicate there is, and a NAT64 host routes it to the embedded
    address. The probe's synthesised answer is the deployment stating its own prefix.

    **Three outcomes, and the difference between the last two is why the return type is
    optional.** An answer carrying a synthesised AAAA is a prefix. An answer carrying no IPv6
    at all is a *fact*: RFC 7050 §3 requires a DNS64 to synthesise for the probe, so a
    resolver that answers with the A records has stated that nothing in this path translates.
    A query that **fails** states nothing — it is `None` — and `_translation_prefixes` carries
    that distinction to the caller rather than collapsing it into "no prefixes".
    """
    try:
        answers = resolver(_NAT64_PROBE, 80)
    except OSError:
        return None
    found: list[ipaddress.IPv6Network] = []
    for candidate in answers:
        address = _as_ip(candidate)
        if isinstance(address, ipaddress.IPv6Address):
            prefix = _rfc6052_prefix(address)
            if prefix is not None:
                found.append(prefix)
    return tuple(dict.fromkeys(found))


def _translation_prefixes(
    resolver: Resolver,
    addresses: Sequence[ipaddress.IPv4Address | ipaddress.IPv6Address | None],
) -> tuple[ipaddress.IPv6Network, ...] | None:
    """The NAT64 prefixes to validate `addresses` against, or `None` where that is unknown.

    Discovery costs one resolver call and is asked for only where the answer can matter: an
    IPv4 address is not inside a translation prefix, so a name that answered with IPv4 alone
    pays nothing for a check that could not have refused it — **and cannot be refused by a
    failure to discover**, because there is nothing a v4 answer could reach through a v6
    translation.

    For an IPv6 answer the two non-answers are different. "This path does not translate" is a
    fact the resolver stated and the answer is validated normally; "this path could not be
    asked" is not, and the caller refuses rather than assuming — the one case where the guard
    fails closed (`resolve_and_pin`). A refusal here is a *rung's* error (§10.11), so a
    resolver hiccup costs one rung of the ladder and never a turn.
    """
    if not any(isinstance(address, ipaddress.IPv6Address) for address in addresses):
        return ()
    return _nat64_prefixes(resolver)


def _is_globally_routable(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    nat64_prefixes: Sequence[ipaddress.IPv6Network] = (),
) -> bool:
    """Whether an address is a unicast destination out on the public internet (§21.4).

    **One positive predicate rather than a list of exclusions.** `is_global` is false for
    loopback, private ranges, link-local — which is where `169.254.169.254` lives, the
    address this whole module exists for — the unspecified address, and the carrier-grade
    NAT range that `is_private` alone reports as false. Enumerating exclusions instead would
    mean the next reserved allocation is admitted until somebody notices.

    Cases `is_global` alone gets wrong for this purpose, each found by probing it:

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
    - **IPv4-compatible and IPv4-translated addresses** (`::7f00:1`, `::ffff:0:7f00:1`) are
      the same failure under two more spellings, and `is_global` calls both ranges global:
      each carries an IPv4 destination and neither is how anything public is addressed, so
      both are refused rather than unwrapped. `nat64_prefixes`, where given, are this host's
      own discovered translation prefixes; an address under one is validated by the IPv4
      address that prefix's layout embeds (`_rfc6052_embedded`).
    """
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _is_globally_routable(address.ipv4_mapped)
        if address in _NAT64_WELL_KNOWN:
            return _is_globally_routable(ipaddress.IPv4Address(address.packed[-4:]))
        if (
            address in _NAT64_LOCAL_USE
            or address in _IPV4_COMPATIBLE
            or address in _IPV4_TRANSLATED
        ):
            return False
        for prefix in nat64_prefixes:
            if address in prefix:
                return _is_globally_routable(_rfc6052_embedded(address, prefix.prefixlen))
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
    try:
        # `urlsplit` raises a bare `ValueError` for the bracketed-host forms it cannot
        # parse — `http://[`, `http://[::1`, `http://[::1]x` — and its netloc attributes
        # raise the same way on an interpreter that validates the brackets lazily. Both are
        # facts about the spelling, so both are refusals: a caller that catches only this
        # module's own exception must never see one of these escape as a plain `ValueError`,
        # which is what made a malformed URL a 500 in task creation, a crash on a hostile
        # redirect hop, and a failed monitoring occurrence instead of the refusal each of
        # those paths already handles.
        parts = urlsplit(candidate)
        username = parts.username
        password = parts.password
        raw_host = parts.hostname
    except ValueError as error:
        raise SSRFRejectedError(url[:80], "the URL is malformed") from error

    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFRejectedError(url, f"scheme {parts.scheme!r} is not http or https")
    if username is not None or password is not None:
        # §21.4's first named rejection. A URL carrying userinfo is one a human reads as
        # naming the host after the `@` and some parsers read as naming the host before it,
        # and the disagreement is the exploit rather than a side effect of it.
        raise SSRFRejectedError(url, "the URL carries userinfo")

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

    **The one place this guard fails closed, and why.** Everything else here falls back to
    validating less when a fact is unavailable; an IPv6 destination whose translation prefix
    could not be discovered has no such fallback, because assuming "this host does not
    translate" is assuming the attacker's own configuration for them (RFC 7050's probe is how
    it is supposed to be known). So an IPv6 address plus a probe that could not be answered is
    refused — see `_UNDISCOVERABLE_TRANSLATION`.
    """
    admitted = _admit(url)
    if admitted.literal is not None:
        literal = admitted.literal
        prefixes = _translation_prefixes(resolver, (literal,))
        if prefixes is None:
            raise SSRFRejectedError(url, _UNDISCOVERABLE_TRANSLATION)
        if not _is_globally_routable(literal, prefixes):
            raise SSRFRejectedError(
                url, f"{admitted.host} is inside a NAT64 prefix and embeds a non-routable address"
            )
        addresses: tuple[str, ...] = (str(literal),)
    else:
        try:
            answers = tuple(dict.fromkeys(resolver(admitted.host, admitted.port)))
        except OSError as error:
            raise SSRFRejectedError(url, "the host could not be resolved") from error
        if not answers:
            raise SSRFRejectedError(url, "the host resolved to no addresses")
        parsed = tuple(_as_ip(candidate) for candidate in answers)
        prefixes = _translation_prefixes(resolver, parsed)
        if prefixes is None:
            raise SSRFRejectedError(url, _UNDISCOVERABLE_TRANSLATION)
        for answer in parsed:
            if answer is None or not _is_globally_routable(answer, prefixes):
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
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
    except ValueError as error:
        # The same malformed spellings `_admit` refuses (see there): a normaliser that let
        # a bare `ValueError` out for them would make the refusal depend on which entry
        # point a caller reached for, and every caller of this one already handles a refusal.
        raise SSRFRejectedError(url[:80], "the URL is malformed") from error
    with contextlib.suppress(ValueError):
        host = _normalise_host(host)
    # `hostname` dropped an IPv6 literal's brackets; they go back on, around the address in its
    # one compressed spelling so `[2606:4700:0:0:0:0:0:1111]` and `[2606:4700::1111]` are one page.
    literal = _as_ip(host)
    if parts.netloc.rpartition("@")[2].startswith("[") and not (
        isinstance(literal, ipaddress.IPv6Address) and literal.scope_id is None
    ):
        # Brackets delimit an IPv6 literal and nothing else this guard fetches. `urlsplit` also
        # accepts an IPvFuture literal (`[v1.fe]`) and a zone-identified one
        # (`[2606:4700::1%25eth0]`): the first would leave here as the DNS name `v1.fe` -- a
        # different host, resolved and fetched as if the URL had named it -- and the second
        # carries the name of an interface on whichever host reads it, which no public
        # destination has.
        raise SSRFRejectedError(url[:80], "the host is a bracketed literal but not an IPv6 address")
    host = _bracketed(str(literal) if literal is not None else host)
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
    "PinnedUrl",
    "Resolver",
    "SSRFRejectedError",
    "admissible_url",
    "normalise_url",
    "resolve_and_pin",
    "resolve_and_pin_async",
    "system_resolver",
]
