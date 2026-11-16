package org.aerialpod.core.lan

/**
 * The only address form device sync accepts by hand: dotted-quad IPv4.
 *
 * Anything else typed into the address box used to be stored verbatim and
 * dialled as a hostname, which fails before a packet leaves the phone and
 * surfaces as a bare "no route" — `192.168.1.29:227` sat in a peer list for
 * exactly that reason. Rejecting it at the door is the fix.
 *
 * Deliberately strict, and identical to `lan.discovery.parse_ipv4` on the
 * desktop, so an address one end accepts the other does too:
 *
 *  - exactly four decimal octets, each 0–255, no leading zeros (`010` is octal
 *    to some resolvers and decimal to others — refuse rather than guess);
 *  - a first octet of 1–223, since `0.x` is "this network" and 224 and up are
 *    multicast and reserved — none of them can be a peer to dial;
 *  - surrounding whitespace is forgiven, nothing else is.
 *
 * Returns the cleaned-up address, or null when [text] is not one.
 */
fun parseIpv4(text: String): String? {
    val parts = text.trim().split('.')
    if (parts.size != 4) return null
    val octets = parts.map { part ->
        if (part.isEmpty() || part.length > 3 || !part.all { it in '0'..'9' }) return null
        if (part.length > 1 && part[0] == '0') return null
        part.toInt().takeIf { it <= 255 } ?: return null
    }
    if (octets[0] !in 1..223) return null
    return octets.joinToString(".")
}

/** A TCP port a peer could be listening on. */
fun isValidPort(port: Int): Boolean = port in 1..65535

/**
 * What is wrong with [text] as a peer address, in words for the address box —
 * or null when it is a usable IPv4 address (or still empty).
 */
fun ipv4Problem(text: String): String? = when {
    text.isBlank() -> null
    parseIpv4(text) != null -> null
    // The commonest slip: the desktop shows "address:port", and that whole
    // string gets pasted into the address box.
    ':' in text -> "Put only the address here; the port goes in the Port box."
    else -> "Enter an IPv4 address, like 192.168.1.20."
}
