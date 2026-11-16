package org.aerialpod.core.lan

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeoutOrNull
import org.aerialpod.core.db.Repo
import java.io.File
import kotlin.test.Test
import kotlin.test.assertTrue

/**
 * The real thing, the other way round from [DesktopInteropIT]: a listening
 * phone, found and dialled by the desktop's own `LanService`.
 *
 * Opt-in. Start this, then point a desktop holding the same pairing secret at
 * the port — its sweep, or `add_peer("127.0.0.1", port)`:
 *
 *     AERIALPOD_IT=1 AERIALPOD_IT_SECRET=/path/to/secret.hex \
 *       AERIALPOD_IT_PHONE_PORT=47723 \
 *       ./gradlew :shared:jvmTest --tests '*PhoneDiscoveryIT*' --rerun-tasks
 *
 * Passes once the desktop has completed the handshake and identified itself.
 */
class PhoneDiscoveryIT {

    private companion object {
        val enabled = System.getenv("AERIALPOD_IT") == "1"
        val secretFile = System.getenv("AERIALPOD_IT_SECRET") ?: ""
        val port = System.getenv("AERIALPOD_IT_PHONE_PORT")?.toIntOrNull() ?: 47723
        val waitMs = (System.getenv("AERIALPOD_IT_WAIT_SECS")?.toLongOrNull() ?: 90L) * 1000
    }

    @Test
    fun theDesktopFindsAListeningPhone() {
        if (!enabled) { println("PhoneDiscoveryIT skipped: set AERIALPOD_IT=1 to run"); return }
        val secret = File(secretFile).takeIf { it.isFile }?.readText()?.trim()?.hexToBytesOrNull()
            ?: error("no hex pairing secret at '$secretFile'")

        val phone = Device("00000000000000000000000000000002")
        phone.repo.setState(Repo.LAN_PORT, port.toLong())
        phone.repo.setState(Repo.LAN_LISTEN, true)
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        val service = LanPeerService(
            repo = phone.repo,
            sync = phone.sync,
            channelKey = { channelKey(secret) },
            deviceCaption = "PhoneDiscoveryIT",
            scope = scope,
            ioDispatcher = Dispatchers.IO,
        )
        try {
            service.start()
            println("PhoneDiscoveryIT listening on port $port")
            val found = runBlocking {
                withTimeoutOrNull(waitMs) {
                    while (service.peers.value.isEmpty()) delay(100)
                    true
                } ?: false
            }
            assertTrue(found, "no desktop connected within ${waitMs / 1000}s: ${service.status.value}")
            val peer = service.peers.value.single()
            println("PhoneDiscoveryIT found ${peer.caption} (${peer.deviceId}) at ${peer.address}")
            println("PhoneDiscoveryIT remembered: ${phone.repo.knownPeers().map { it.address to it.port }}")
        } finally {
            service.stop()
            scope.cancel()
        }
    }
}
