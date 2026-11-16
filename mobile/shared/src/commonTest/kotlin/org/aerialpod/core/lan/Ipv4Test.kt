package org.aerialpod.core.lan

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull

/** Same cases as the desktop's tests/test_lan_service.py — the two must agree. */
class Ipv4Test {

    @Test
    fun ipv4AddressesAreAccepted() {
        assertEquals("192.168.29.227", parseIpv4("192.168.29.227"))
        assertEquals("10.0.0.2", parseIpv4("  10.0.0.2 "))
        assertEquals("127.0.0.1", parseIpv4("127.0.0.1"))
        assertEquals("223.255.255.255", parseIpv4("223.255.255.255"))
    }

    @Test
    fun anythingElseIsRefused() {
        for (typed in listOf(
            "192.168.1.29:227",      // the one that started this
            "192.168.29.227:47722",  // address and port in the address box
            "192.168.1",
            "192.168.1.2.3",
            "192.168.1.256",
            "192.168.01.2",          // leading zero
            "0.0.0.0",
            "224.0.0.1",
            "255.255.255.255",
            "pi-desktop.local",
            "fe80::1",
            "1.2.3.-4",
            "1.2.3.4 5",
            "",
        )) {
            assertNull(parseIpv4(typed), "accepted \"$typed\"")
        }
    }

    @Test
    fun theAddressBoxSaysWhatIsWrong() {
        assertNull(ipv4Problem(""))
        assertNull(ipv4Problem("192.168.29.227"))
        assertNotNull(ipv4Problem("192.168.1.29:227")).let {
            assertEquals("Put only the address here; the port goes in the Port box.", it)
        }
        assertNotNull(ipv4Problem("192.168.1"))
    }

    @Test
    fun portsAreChecked() {
        assertEquals(true, isValidPort(47722))
        assertEquals(false, isValidPort(0))
        assertEquals(false, isValidPort(65536))
    }
}
