package org.aerialpod.core.lan

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeoutOrNull
import org.aerialpod.core.db.Repo
import kotlin.test.AfterTest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/**
 * "Let my computer find this phone", over real loopback sockets.
 *
 * The listening side is exactly what a phone runs; the dialling side stands in
 * for the desktop's sweep, which after its probe dials the same way — a client
 * handshake, then ident and snapshot.
 */
class DiscoveryTest {

    private val scopes = mutableListOf<CoroutineScope>()

    @AfterTest
    fun tearDown() = scopes.forEach { it.cancel() }

    private fun freePort(): Int = java.net.ServerSocket(0).use { it.localPort }

    private class Node(val device: Device, val service: LanPeerService)

    private fun node(id: String, port: Int, key: ByteArray, listen: Boolean): Node {
        val device = Device(id)
        device.repo.setState(Repo.LAN_PORT, port.toLong())
        device.repo.setState(Repo.LAN_LISTEN, listen)
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO).also { scopes += it }
        val service = LanPeerService(
            repo = device.repo,
            sync = device.sync,
            channelKey = { key },
            deviceCaption = id.take(6),
            scope = scope,
            ioDispatcher = Dispatchers.IO,
        )
        return Node(device, service)
    }

    private suspend fun until(timeoutMs: Long = 8_000, check: () -> Boolean): Boolean =
        withTimeoutOrNull(timeoutMs) {
            while (!check()) delay(50)
            true
        } ?: false

    private val key = ByteArray(32) { it.toByte() }

    @Test
    fun aListeningPhoneIsFoundWithNoAddressTypedIn() = runBlocking {
        val phonePort = freePort()
        val phone = node("aaaa0000aaaa0000aaaa0000aaaa0000", phonePort, key, listen = true)
        val computer = node("bbbb0000bbbb0000bbbb0000bbbb0000", freePort(), key, listen = false)
        phone.service.start()
        computer.service.start()
        assertTrue(until { phone.service.status.value.startsWith("Waiting for your computer") })

        // The phone stores nothing; only the computer knows where to dial.
        computer.service.addManualPeer("127.0.0.1", phonePort)

        assertTrue(until { phone.service.peers.value.size == 1 }, phone.service.status.value)
        assertTrue(until { computer.service.peers.value.size == 1 })
        assertEquals("bbbb0000bbbb0000bbbb0000bbbb0000", phone.service.peers.value[0].deviceId)
        assertTrue(phone.device.repo.manualPeers().isEmpty())
        // ...but it now remembers the computer, so it can dial back next time.
        assertEquals(
            "127.0.0.1",
            phone.device.repo.knownPeers().single().address,
        )
    }

    @Test
    fun aDifferentPairingCodeGetsNowhere() = runBlocking {
        val phonePort = freePort()
        val phone = node("aaaa1111aaaa1111aaaa1111aaaa1111", phonePort, key, listen = true)
        val stranger = node(
            "cccc1111cccc1111cccc1111cccc1111", freePort(), ByteArray(32) { 7 }, listen = false,
        )
        phone.service.start()
        stranger.service.start()
        assertTrue(until { phone.service.status.value.startsWith("Waiting for your computer") })

        stranger.service.addManualPeer("127.0.0.1", phonePort)

        assertTrue(
            until { "different pairing code" in phone.service.status.value },
            phone.service.status.value,
        )
        assertTrue(phone.service.peers.value.isEmpty())
        assertTrue(phone.device.repo.knownPeers().isEmpty())
    }

    @Test
    fun withDiscoveryOffNothingListens() = runBlocking {
        val phonePort = freePort()
        val phone = node("aaaa2222aaaa2222aaaa2222aaaa2222", phonePort, key, listen = false)
        phone.service.start()
        assertTrue(until { phone.service.status.value == "No paired devices yet." })
        val refused = runCatching {
            java.net.Socket().use { it.connect(java.net.InetSocketAddress("127.0.0.1", phonePort), 500) }
        }.isFailure
        assertTrue(refused, "something accepted on the phone's port with discovery off")

        // Turning it on opens the port; turning it off closes it again.
        phone.service.setDiscoverable(true)
        assertTrue(until {
            runCatching {
                java.net.Socket().use { it.connect(java.net.InetSocketAddress("127.0.0.1", phonePort), 500) }
            }.isSuccess
        })
        phone.service.setDiscoverable(false)
        assertTrue(until {
            runCatching {
                java.net.Socket().use { it.connect(java.net.InetSocketAddress("127.0.0.1", phonePort), 500) }
            }.isFailure
        })
    }

    @Test
    fun twoEndsDiallingEachOtherSettleOnOneLink() = runBlocking {
        val portA = freePort()
        val portB = freePort()
        val a = node("aaaa3333aaaa3333aaaa3333aaaa3333", portA, key, listen = true)
        val b = node("bbbb3333bbbb3333bbbb3333bbbb3333", portB, key, listen = true)
        a.service.start()
        b.service.start()
        assertTrue(until { a.service.status.value.startsWith("Waiting") })
        assertTrue(until { b.service.status.value.startsWith("Waiting") })

        a.service.addManualPeer("127.0.0.1", portB)
        b.service.addManualPeer("127.0.0.1", portA)

        assertTrue(until { a.service.peers.value.size == 1 && b.service.peers.value.size == 1 })
        // Both ends must drop the same duplicate. If they disagreed, each would
        // close the other's survivor and the link would fall over shortly after.
        delay(1_500)
        assertEquals(1, a.service.peers.value.size, a.service.status.value)
        assertEquals(1, b.service.peers.value.size, b.service.status.value)
    }

    @Test
    fun malformedAddressesAreNeverStored() = runBlocking {
        val phone = node("aaaa4444aaaa4444aaaa4444aaaa4444", freePort(), key, listen = false)
        phone.service.start()
        // 192.0.2.0/24 is reserved for documentation: valid, and never answers.
        phone.service.addManualPeer("192.0.2:10", 47722)
        phone.service.addManualPeer("192.0.2.10", 0)
        phone.service.addManualPeer(" 192.0.2.10 ", 47722)
        assertTrue(until { phone.device.repo.manualPeers().isNotEmpty() })
        delay(200)
        assertEquals(listOf("192.0.2.10" to 47722), phone.device.repo.manualPeers())

        phone.service.removeManualPeer("192.0.2.10", 47722)
        assertTrue(until { phone.device.repo.manualPeers().isEmpty() })
    }
}
