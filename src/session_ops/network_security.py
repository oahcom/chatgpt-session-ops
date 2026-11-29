"""Runtime-independent public-destination checks for outbound network requests.

IPv6 transition mechanisms can carry IPv4 destinations. Their outer
ipaddress classification has changed between CPython releases, so inspect
the embedded IPv4 endpoints directly before accepting the destination.
"""
from __future__ import annotations

import ipaddress
from typing import Union

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
_NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE_PREFIX = ipaddress.IPv6Network("64:ff9b:1::/48")


def is_public_destination(value: Union[str, IPAddress]) -> bool:
    """Return whether an IP destination is publicly routable.

    For 6to4, Teredo, ISATAP, NAT64, and IPv4-mapped IPv6, the embedded IPv4
    endpoint(s) determine reachability. This deliberately avoids relying on the
    runtime-specific is_global classification of the transition prefix.

    Only standardized NAT64 well-known/local-use prefixes are identifiable
    without deployment-specific configuration; network-specific RFC 6052
    prefixes must be supplied to policy or blocked by network egress controls.
    """
    try:
        address = ipaddress.ip_address(value)
    except (TypeError, ValueError):
        return False

    if isinstance(address, ipaddress.IPv6Address):
        # RFC 8215 reserves this prefix for local-use translation only.
        if address in _NAT64_LOCAL_USE_PREFIX:
            return False
        # RFC 6052's /96 well-known prefix embeds the complete IPv4 address
        # in the low 32 bits. Validate it explicitly across Python versions.
        if address in _NAT64_WELL_KNOWN_PREFIX:
            return is_public_destination(ipaddress.IPv4Address(address.packed[12:16]))

        mapped = address.ipv4_mapped
        if mapped is not None:
            return is_public_destination(mapped)

        six_to_four = address.sixtofour
        if six_to_four is not None:
            return is_public_destination(six_to_four)

        teredo = address.teredo
        if teredo is not None:
            server, client = teredo
            return is_public_destination(server) and is_public_destination(client)

        # RFC 5214 ISATAP embeds the underlying IPv4 locator in the low 32
        # bits of a Modified EUI-64 interface identifier. The u/g bits in
        # the first octet vary; 0000:5efe and 0200:5efe are the usual forms.
        interface_id_prefix = address.packed[8:12]
        if (
            interface_id_prefix[0] & 0xFC == 0
            and interface_id_prefix[1:] == bytes.fromhex("005efe")
        ):
            # An embedded public IPv4 address does not make a private,
            # link-local, or otherwise non-global outer IPv6 destination public.
            # Validate the actual IPv6 destination before considering its locator.
            if not (
                address.is_global
                and not address.is_private
                and not address.is_loopback
                and not address.is_link_local
                and not address.is_reserved
                and not address.is_multicast
                and not address.is_unspecified
            ):
                return False
            embedded = ipaddress.IPv4Address(address.packed[12:16])
            return is_public_destination(embedded)

    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_reserved
        and not address.is_multicast
        and not address.is_unspecified
    )
