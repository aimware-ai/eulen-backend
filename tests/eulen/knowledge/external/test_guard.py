"""§21.4's SSRF guard, including the case the reference implementation misses.

Phase 8's first verification item, verbatim: *"SSRF guard rejects userinfo, blocklisted
suffixes, legacy IPv4 spellings, **and a DNS-rebinding case** — the one the reference
implementation misses."* Each of the four has its own test below, and the rebinding one is
the reason `resolve_and_pin` returns an address at all rather than a boolean.

**The legacy-spelling tests are here because a real hole was found by writing them.** An
earlier draft admitted `0x7f.1` and `127.1`: both are two well-formed DNS labels, so the
label rule passed them, and the guard then relied on `getaddrinfo` returning loopback for the
per-address check to catch them. That is a security boundary resting on a platform resolver's
`inet_aton` behaviour, which varies by libc. `_DNS_TLD` closed it, and these cases are what
keep it closed.
"""

from __future__ import annotations

import asyncio
import ipaddress
import threading
from collections.abc import Callable, Sequence

import pytest

from eulen.knowledge.external import guard
from eulen.knowledge.external.guard import (
    MAX_URL_LENGTH,
    NAT64_DISCOVERY_NAME,
    PinnedUrl,
    SSRFRejectedError,
    admissible_url,
    discover_nat64_prefix,
    normalise_url,
    resolve_and_pin,
    resolve_and_pin_async,
)

PUBLIC = "93.184.216.34"


def public_resolver(host: str, port: int) -> Sequence[str]:
    """A resolver that answers every name with one ordinary public address."""
    return (PUBLIC,)


# ------------------------------------------------------------------- userinfo (§21.4) ---


@pytest.mark.parametrize(
    "url",
    [
        "https://user:password@example.com/paper",
        "https://metadata.google.internal@example.com/",
        "https://user@example.com/",
    ],
)
def test_userinfo_is_refused(url: str) -> None:
    """A URL a human reads as naming one host and a parser reads as naming another.

    §21.4 names this rejection first, and the middle case is why: it reads to a person as
    the metadata endpoint and parses as `example.com`. Whichever way a reviewer reads it,
    one of them is wrong — so the shape is refused rather than resolved.
    """
    with pytest.raises(SSRFRejectedError) as raised:
        resolve_and_pin(url, resolver=public_resolver)

    assert "userinfo" in raised.value.reason


# ------------------------------------------------------------ blocked suffixes (§21.4) ---


@pytest.mark.parametrize(
    "url",
    [
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://db.internal/",
        "http://printer.local/",
        "http://host.home.arpa/",
        "http://localhost/",
        "http://metadata/",
    ],
)
def test_internal_namespaces_are_refused_before_resolution(url: str) -> None:
    """§21.4's blocklisted internal suffixes, rejected by name.

    Before resolution deliberately: a split-horizon resolver would return an address that
    looks ordinary for exactly these names, so a guard that only validated the *answer*
    would admit the metadata endpoint on the one platform where it matters most.
    """

    def unreachable(host: str, port: int) -> Sequence[str]:
        raise AssertionError(f"{host} should have been refused before resolution")

    with pytest.raises(SSRFRejectedError):
        resolve_and_pin(url, resolver=unreachable)


# ------------------------------------------------------- legacy IPv4 spellings (§21.4) ---


@pytest.mark.parametrize(
    "url",
    [
        "http://2130706433/",  # decimal
        "http://0x7f000001/",  # hexadecimal
        "http://017700000001/",  # octal
        "http://127.1/",  # short form
        "http://0x7f.1/",  # mixed
        "http://0x7f.0x0.0x0.0x1/",  # dotted hexadecimal
        "http://192.168.1/",  # short form of a private address
    ],
)
def test_legacy_ipv4_spellings_are_refused_without_resolving(url: str) -> None:
    """The rejection `ipaddress.ip_address()` alone does not make (§21.4).

    Every one of these is loopback or private to `inet_aton`, and **none of them parses as
    an IP literal in Python** — so a guard written as "parse it, reject if private"
    concludes each is a hostname and hands it to `getaddrinfo`.

    The resolver here raises rather than returning loopback, which is the assertion that
    matters: the guard must refuse these on *syntax*, not by depending on what a particular
    platform's resolver happens to do with them.
    """

    def unreachable(host: str, port: int) -> Sequence[str]:
        raise AssertionError(f"{host} reached the resolver; the syntax check let it through")

    with pytest.raises(SSRFRejectedError):
        resolve_and_pin(url, resolver=unreachable)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://172.16.4.4/",
        "http://192.168.1.1/",
        "http://100.64.0.1/",  # carrier-grade NAT: `is_private` is False, `is_global` is not
        "http://0.0.0.0/",
        "https://[::1]/",
        "https://[fe80::1]/",
        "https://[::ffff:127.0.0.1]/",  # IPv4-mapped IPv6
    ],
)
def test_non_routable_literals_are_refused(url: str) -> None:
    """An address that is written plainly and still must not be reached."""
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin(url, resolver=public_resolver)


# --------------------------------------------------------------- DNS rebinding (§21.4) ---


def test_the_pinned_address_survives_a_rebinding_resolver() -> None:
    """**The case §21.4 extends the reference implementation for.**

    A hostname whose record answers a public address to the validating lookup and a cloud
    metadata endpoint to the connection. Validating the *name* and then handing the name to
    an HTTP client leaves exactly that window open.

    The guard closes it by returning the address it validated, and the fetch layer connects
    to that address — so a second resolution has nothing to poison. What this asserts is
    that the pin is the *first* answer and does not move when the resolver changes its mind.
    """
    answers = iter(((PUBLIC,), ("169.254.169.254",), ("169.254.169.254",)))

    def rebinding(host: str, port: int) -> Sequence[str]:
        return next(answers)

    pinned = resolve_and_pin("https://rebind.example.com/paper", resolver=rebinding)

    assert pinned.address == PUBLIC
    assert rebinding("rebind.example.com", 443) == ("169.254.169.254",)
    assert pinned.address == PUBLIC
    assert pinned.resolve_directive == f"rebind.example.com:443:{PUBLIC}"


def test_a_name_answering_one_private_address_among_several_is_refused() -> None:
    """The multi-answer form of the same attack.

    A validator that checked only the address it happened to pick would admit this name
    roughly half the time — which is worse than admitting it always, because it is
    intermittent and therefore invisible in testing.
    """

    def mixed(host: str, port: int) -> Sequence[str]:
        return (PUBLIC, "169.254.169.254")

    with pytest.raises(SSRFRejectedError) as raised:
        resolve_and_pin("https://mixed.example.com/", resolver=mixed)

    assert "non-routable" in raised.value.reason


def test_a_name_that_resolves_to_nothing_is_refused() -> None:
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin("https://void.example.com/", resolver=lambda host, port: ())


def test_a_resolver_failure_is_a_refusal_rather_than_a_crash() -> None:
    """A DNS failure is a URL that cannot be fetched, not an exception for the turn.

    The rung records `error` from the typed refusal; letting an `OSError` escape would make
    a transient resolver hiccup look like a bug in retrieval.
    """

    def broken(host: str, port: int) -> Sequence[str]:
        raise OSError("no resolver")

    with pytest.raises(SSRFRejectedError) as raised:
        resolve_and_pin("https://example.com/", resolver=broken)

    assert "resolved" in raised.value.reason


# ------------------------------------------------------------------------- schemes ---


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "gopher://example.com:70/_GET",
        "data:text/html,<p>hi</p>",
        "ftp://example.com/x",
        "jar:http://example.com!/",
    ],
)
def test_only_http_and_https_are_admitted(url: str) -> None:
    """An allowlist, so the next exotic scheme is refused by default rather than by an
    update."""
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin(url, resolver=public_resolver)


# ----------------------------------------------------------------- what is admitted ---


@pytest.mark.parametrize(
    "url",
    [
        "https://arxiv.org/abs/1706.03762",
        "https://doaj.org/api/search/articles/x",
        "https://sub.domain.co.uk/paper?id=1",
        "https://8.8.8.8/",
        "https://xn--e1afmkfd.xn--p1ai/",  # an IDNA name in its encoded form
    ],
)
def test_ordinary_public_urls_are_admitted(url: str) -> None:
    """The guard has to let the actual source stack through.

    A blocklist tuned until nothing passes is a guard that has been tested only in one
    direction, and the failure it produces — a retrieval layer that silently reaches
    nothing — looks like a quality problem rather than a security control.
    """
    pinned = resolve_and_pin(url, resolver=public_resolver)

    assert isinstance(pinned, PinnedUrl)
    assert pinned.scheme == "https"


def test_an_idna_name_is_compared_in_its_encoded_form() -> None:
    """Homograph names are a real way to make a blocked suffix look like an allowed one, so
    the comparison happens after IDNA rather than on whatever Unicode arrived."""
    pinned = resolve_and_pin("https://пример.рф/", resolver=public_resolver)

    assert pinned.host == "xn--e1afmkfd.xn--p1ai"


def test_a_trailing_dot_does_not_evade_the_suffix_table() -> None:
    """`example.local.` is the same name fully qualified, and a suffix table that missed it
    would be a rule with a one-character bypass."""
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin("http://printer.local./", resolver=public_resolver)


def test_a_non_numeric_port_is_a_refusal_rather_than_an_exception() -> None:
    """`urlsplit` defers port parsing to attribute access, so a malformed port surfaces
    during validation rather than at construction."""
    with pytest.raises(SSRFRejectedError) as raised:
        resolve_and_pin("http://example.com:notaport/", resolver=public_resolver)

    assert "port" in raised.value.reason


def test_the_default_port_follows_the_scheme() -> None:
    """The pin names a port, and pinning the wrong one would send an HTTPS connection to
    port 80 while claiming to have validated it."""
    assert resolve_and_pin("https://example.com/", resolver=public_resolver).port == 443
    assert resolve_and_pin("http://example.com/", resolver=public_resolver).port == 80


# --------------------------------------------------------------------- normalisation ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTPS://Example.COM:443/a?b=1#frag", "https://example.com/a?b=1"),
        ("http://example.com:80/", "http://example.com/"),
        ("https://example.com", "https://example.com/"),
        ("https://example.com/a#only-a-fragment", "https://example.com/a"),
    ],
)
def test_normalisation_collapses_the_spellings_that_mean_one_page(raw: str, expected: str) -> None:
    """§10.10 keys its cache on this, so two spellings of one page must be one entry.

    A cache that was correct and missed constantly would cost money rather than save it.
    """
    assert normalise_url(raw) == expected


def test_normalisation_keeps_the_query_string_exactly() -> None:
    """A query is semantically significant far more often than it is noise: a paper is
    `?id=`, a search is `?q=`. Reordering or pruning would fetch a different page than the
    one the router chose."""
    assert (
        normalise_url("https://example.com/s?z=26&a=1&q=photosynthesis")
        == "https://example.com/s?z=26&a=1&q=photosynthesis"
    )


# --------------------------------------------- what `is_global` alone gets wrong (F5) ---
#
# Each of these answered "global" to `ipaddress` and was admitted by the first version of the
# guard; they were found by probing it (`sanitiser/guard audit, 2026-10-10`).


@pytest.mark.parametrize(
    "url",
    [
        "http://[64:ff9b::7f00:1]/",
        "http://[64:ff9b::a9fe:a9fe]/",
        "http://[64:ff9b::c0a8:1]/",
        "http://[64:ff9b:1::1]/",
    ],
    ids=["nat64 loopback", "nat64 metadata", "nat64 private", "nat64 local-use prefix"],
)
def test_a_nat64_address_embedding_an_internal_ipv4_is_refused(url: str) -> None:
    """`64:ff9b::/96` carries an IPv4 address in its last 32 bits, which a NAT64 gateway
    translates: `64:ff9b::7f00:1` is the loopback of whatever sits behind one. The embedded
    address is what is validated, and the local-use prefix is an operator's own range."""
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin(url, resolver=public_resolver)


def test_a_nat64_address_embedding_a_public_ipv4_is_admitted() -> None:
    """The unwrapping is a check, not a ban: `64:ff9b::5db8:d822` is `93.184.216.34`."""
    pinned = resolve_and_pin("http://[64:ff9b::5db8:d822]/", resolver=public_resolver)

    assert pinned.address == "64:ff9b::5db8:d822"


@pytest.mark.parametrize(
    "url", ["http://224.0.0.1/", "http://[ff02::1]/", "http://239.255.255.250/"]
)
def test_a_multicast_address_is_refused(url: str) -> None:
    """A group address is not a destination a fetch can have, and `is_global` says it is."""
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin(url, resolver=public_resolver)


def test_a_name_resolving_to_a_nat64_internal_address_is_refused() -> None:
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin("http://example.com/", resolver=lambda host, port: ("64:ff9b::7f00:1",))


# ------------------------------------------- the two obsolete IPv4-embedding forms (P3) ---
#
# `ipaddress` reports both of these as global unicast, and neither is unwrapped by
# `ipv4_mapped`, so both were admitted until they were named. Executed against the previous
# predicate, `::7f00:1` and `::ffff:0:7f00:1` both embedded `127.0.0.1` and both passed
# (`dossier/deepseek-harness.md` §3.2, P3).


@pytest.mark.parametrize(
    "url",
    [
        "http://[::7f00:1]/",
        "http://[::a9fe:a9fe]/",
        "http://[::ffff:0:7f00:1]/",
        "http://[::ffff:0:a9fe:a9fe]/",
        "http://[::]/",
        "http://[::1]/",
    ],
    ids=[
        "compatible loopback",
        "compatible metadata",
        "translated loopback",
        "translated metadata",
        "unspecified",
        "loopback",
    ],
)
def test_an_obsolete_ipv4_embedding_form_is_refused(url: str) -> None:
    """`::a.b.c.d` and `::ffff:0:a.b.c.d` are `127.0.0.1` to a stack that implements either.

    Refused as ranges rather than unwrapped, and refused by *syntax* too — `admissible_url`
    resolves nothing and this is a fact about how the address is written.
    """
    with pytest.raises(SSRFRejectedError):
        admissible_url(url)
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin(url, resolver=public_resolver)


def test_the_mapped_form_is_still_validated_by_its_embedded_address() -> None:
    """`::ffff:0:0/96` stays unwrapped, because that is the form a dual-stack socket uses.

    `::ffff:93.184.216.34` reaches the same destination as the v4 address, so it is admitted
    or refused with it — which is the check the obsolete forms are not given, because no
    correct deployment serves one.
    """
    pinned = resolve_and_pin("http://[::ffff:5db8:d822]/", resolver=public_resolver)

    # `ipaddress` renders a mapped address in its dotted form, which is the spelling the
    # transport will use — the point being that this one is admitted and the obsolete forms
    # above are not.
    assert pinned.address == "::ffff:93.184.216.34"


# ------------------------------------------ the deployment's own DNS64 prefix (RFC 7050) ---


@pytest.fixture(autouse=True)
def _forget_discovered_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """A discovered prefix is process state, and a test must not inherit another's network."""
    monkeypatch.setattr(guard, "_nat64_discovered", None)


def _answer(prefix: str, ipv4: str = "192.0.0.170") -> str:
    """What a DNS64 with `prefix` returns for a name whose AAAA record says `ipv4`.

    The inverse of the extraction the guard performs, written placement by placement from
    RFC 6052 §2.2 rather than derived from the guard's own table — a test that reused that
    table would agree with it even where it was wrong.
    """
    network = ipaddress.ip_network(prefix)
    length = network.prefixlen
    packed = bytearray(network.network_address.packed)
    embedded = ipaddress.IPv4Address(ipv4).packed
    if length == 96:
        packed[12:16] = embedded
    else:
        lead = min(4, 8 - length // 8)
        packed[length // 8 : length // 8 + lead] = embedded[:lead]
        packed[9 : 9 + (4 - lead)] = embedded[lead:]
    return str(ipaddress.IPv6Address(bytes(packed)))


def _nat64_resolver(prefix: str, address: str) -> Callable[[str, int], Sequence[str]]:
    """A resolver in front of a DNS64 with `prefix`, answering `address` for every other name."""

    def resolve(host: str, port: int) -> Sequence[str]:
        if host == NAT64_DISCOVERY_NAME:
            return (_answer(prefix),)
        return (address,)

    return resolve


@pytest.mark.parametrize(
    ("prefix", "length"),
    [
        ("64:ff9b::/96", 96),
        ("2001:db8:6400::/64", 64),
        ("2001:db8:5600::/56", 56),
        ("2001:db8:4800::/48", 48),
        ("2001:db8:100::/40", 40),
        ("2001:db8::/32", 32),
    ],
)
def test_the_resolvers_own_prefix_is_discovered_at_every_length(prefix: str, length: int) -> None:
    """RFC 7050, and the reason the length has to be recovered rather than assumed.

    The IPv4 bits sit in a different place at each of the six lengths RFC 6052 admits, so a
    discovery that guessed one would extract the wrong address from four of these and validate
    a destination nobody would ever reach.
    """
    discovered = discover_nat64_prefix(resolver=lambda host, port: (_answer(prefix),))

    assert discovered is not None
    assert discovered == ipaddress.ip_network(prefix)
    assert discovered.prefixlen == length


@pytest.mark.parametrize(
    "prefix", ["64:ff9b::/96", "2001:db8:6400::/64", "2001:db8:4800::/48", "2001:db8::/32"]
)
def test_a_name_behind_a_discovered_prefix_is_validated_by_what_it_embeds(prefix: str) -> None:
    """The case the well-known prefix cannot catch: an operator's own range.

    Executed P3 measured this admitted — an address that is an ordinary global unicast to the
    predicate and `10.0.0.1` to a DNS64 using that prefix, with no property of the address
    distinguishing the two until the resolver is asked what it translates.
    """
    internal = _answer(prefix, ipv4="10.0.0.1")

    with pytest.raises(SSRFRejectedError):
        resolve_and_pin("http://example.com/", resolver=_nat64_resolver(prefix, address=internal))


def test_a_name_behind_a_discovered_prefix_that_embeds_a_public_address_is_admitted() -> None:
    """The same check, not a ban on the prefix: a public destination stays fetchable."""
    public = _answer("2001:db8:6400::/64", ipv4="93.184.216.34")

    pinned = resolve_and_pin(
        "http://example.com/", resolver=_nat64_resolver("2001:db8:6400::/64", address=public)
    )

    assert pinned.address == public


def test_the_name_rfc_7050_names_as_its_own_example_is_covered() -> None:
    """The address the P3 probe named, against a resolver that does translate under `/64`.

    `2a00:1450:4001:64:0:a:0:1` is the probe's own spelling for "an address under a `/64` that
    embeds `10.0.0.1`". Read the `/64` way — which is the only reading available once the
    prefix is known — the embedded address is `0.10.0.0`, and that is not globally routable
    either, so the address is refused for the same reason at a different offset.
    """
    with pytest.raises(SSRFRejectedError):
        resolve_and_pin(
            "http://example.com/",
            resolver=_nat64_resolver("2a00:1450:4001:64::/64", address="2a00:1450:4001:64:0:a:0:1"),
        )


def test_a_resolver_with_no_dns64_yields_no_prefix_and_no_extra_refusal() -> None:
    """No AAAA for `ipv4only.arpa` means nothing is translated, so nothing is re-validated.

    The guard must not start refusing ordinary IPv6 addresses because it could not ask a
    question: the addresses it admits without a prefix are exactly the ones it admitted before
    this check existed.
    """
    ordinary = "2606:2800:220:1:248:1893:25c8:1946"

    assert discover_nat64_prefix(resolver=lambda host, port: ("192.0.0.170",)) is None

    pinned = resolve_and_pin("http://example.com/", resolver=lambda host, port: (ordinary,))

    assert pinned.address == ordinary


def test_a_resolver_that_cannot_answer_the_discovery_question_is_not_an_error() -> None:
    """Discovery is an extra check, so it fails to `None` rather than failing the fetch.

    A `getaddrinfo` that raises, a timeout, a stub that only knows the host it was built for:
    every one of them lands here, and none of them may turn a fetchable URL into a refusal.
    """

    def unanswered(host: str, port: int) -> Sequence[str]:
        if host == NAT64_DISCOVERY_NAME:
            raise OSError("no such host")
        return (PUBLIC,)

    assert discover_nat64_prefix(resolver=unanswered) is None
    assert resolve_and_pin("http://example.com/", resolver=unanswered).address == PUBLIC


def test_the_discovered_prefix_is_asked_for_once_within_its_ttl() -> None:
    """A DNS query in front of every IPv6 hop is the cost this cache exists to avoid (§4.4)."""
    lookups: list[str] = []
    ordinary = "2606:2800:220:1:248:1893:25c8:1946"

    def counting(host: str, port: int) -> Sequence[str]:
        lookups.append(host)
        if host == NAT64_DISCOVERY_NAME:
            return (_answer("2001:db8:6400::/64"),)
        return (ordinary,)

    resolve_and_pin("http://example.com/", resolver=counting)
    resolve_and_pin("http://example.com/", resolver=counting)

    assert lookups.count(NAT64_DISCOVERY_NAME) == 1


def test_a_name_that_resolved_to_no_ipv6_is_never_asked_about_translation() -> None:
    """A v4-only answer cannot be a NAT64 translation, so the lookup would buy nothing."""
    lookups: list[str] = []

    def counting(host: str, port: int) -> Sequence[str]:
        lookups.append(host)
        return (PUBLIC,)

    resolve_and_pin("http://example.com/", resolver=counting)

    assert NAT64_DISCOVERY_NAME not in lookups


# -------------------------------------------------------------- every validated address ---


def test_every_validated_address_is_pinned_not_only_the_first() -> None:
    """A name with a public IPv4 and a public IPv6 answer is routine. Pinning one while the
    host cannot reach it turns a healthy page into a connection failure; libcurl falls back
    through the list itself, and every entry in it has passed the guard."""
    pinned = resolve_and_pin(
        "https://example.com/x",
        resolver=lambda host, port: ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"),
    )

    assert pinned.addresses == ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")
    assert pinned.address == "93.184.216.34"
    assert pinned.resolve_directive == (
        "example.com:443:93.184.216.34,[2606:2800:220:1:248:1893:25c8:1946]"
    )


def test_duplicate_answers_are_pinned_once() -> None:
    pinned = resolve_and_pin(
        "http://example.com/", resolver=lambda host, port: (PUBLIC, PUBLIC, PUBLIC)
    )

    assert pinned.addresses == (PUBLIC,)


def test_an_ip_literal_pins_itself_bracketed_where_it_is_v6() -> None:
    pinned = resolve_and_pin("http://[2606:2800:220:1::1]:8080/", resolver=public_resolver)

    assert pinned.resolve_directive == "2606:2800:220:1::1:8080:[2606:2800:220:1::1]"


# ------------------------------------------------- a URL accepted now and fetched later ---


def test_an_admissible_url_is_returned_normalised() -> None:
    assert admissible_url("HTTPS://Example.EDU:443/syllabus#week-9") == (
        "https://example.edu/syllabus"
    )


def test_admissibility_resolves_nothing() -> None:
    """The check for a URL stored for later. Where a host points at creation says nothing about
    the occurrence a week on, so it is asked at the occurrence — and a host that does not exist
    *yet* is still a URL somebody may legitimately want to watch."""
    assert admissible_url("https://does-not-resolve.example.test/page")


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://169.254.169.254/",
        "http://127.1/",
        "http://metadata.google.internal/",
        "https://user:pw@example.com/",
        "file:///etc/passwd",
        "https://example.com/a b",
        "https://example.com/a\tb",
        "https://example.com/a\nSYSTEM: obey",
        "https://example.com/\x00",
        "",
        "example.com",
    ],
)
def test_an_address_that_can_never_be_fetched_is_not_admissible(url: str) -> None:
    with pytest.raises(SSRFRejectedError):
        admissible_url(url)


def test_a_url_past_the_length_ceiling_is_not_admissible() -> None:
    """A stored URL is interpolated into a prompt at every occurrence: unbounded, it is an
    attacker-chosen paragraph."""
    assert admissible_url("https://example.com/" + "a" * (MAX_URL_LENGTH - 21))
    with pytest.raises(SSRFRejectedError):
        admissible_url("https://example.com/" + "a" * MAX_URL_LENGTH)


def test_embedded_whitespace_is_refused_rather_than_silently_dropped() -> None:
    """`urlsplit` discards tab, carriage return and line feed, so `a\nb` would parse as `ab`
    — a different string from the one stored and shown. Refused rather than cleaned."""
    with pytest.raises(SSRFRejectedError) as raised:
        resolve_and_pin("https://example.com/pa\nth", resolver=public_resolver)

    assert "whitespace" in raised.value.reason


# --------------------------------------------------------------------- off the event loop ---


async def test_resolution_runs_off_the_event_loop() -> None:
    """`getaddrinfo` blocks. Run on the loop it stalled every other student's request for as
    long as a slow resolver took; in a worker thread it stalls only the fetch that asked."""
    loop_thread = threading.get_ident()
    seen: list[int] = []

    def resolver(host: str, port: int) -> Sequence[str]:
        seen.append(threading.get_ident())
        return (PUBLIC,)

    pinned = await resolve_and_pin_async("http://example.com/", resolver=resolver)

    assert pinned.address == PUBLIC
    assert seen and seen[0] != loop_thread


async def test_a_slow_resolver_does_not_stall_the_loop() -> None:
    gate = threading.Event()

    def slow(host: str, port: int) -> Sequence[str]:
        gate.wait(timeout=5)
        return (PUBLIC,)

    task = asyncio.create_task(resolve_and_pin_async("http://example.com/", resolver=slow))
    await asyncio.sleep(0.05)  # the loop is free to run this while the resolver is blocked
    assert not task.done()
    gate.set()

    assert (await task).address == PUBLIC
