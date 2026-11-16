# Device sync on Android and iOS

The mobile apps join the existing peer mesh as **mostly dial-out peers** (see
[Being found](#being-found) for the one exception). They
speak the same wire protocol as the desktop, byte for byte, and require no
change to `lan/crypto.py`, `lan/protocol.py` or the snapshot format in
`lan/state.py`.

## Why a phone doesn't listen by default

`Channel`'s role — client or server — decides only who speaks first during the
handshake. Once `_establish()` runs, both ends hold a `Sealer` with keys for
both directions, `PeerLink.messageReceived` fires regardless of role, and
`_on_link_ready` sends a snapshot from *both* sides.

So one outbound TCP connection carries the full conversation: the phone pushes
its positions and queue intents up it, and receives the desktop's down it. A
listening socket on the phone would buy nothing.

That also removes the two things that make LAN sync hostile on mobile:

- **No subnet sweep.** `discovery.sweep()` knocks on every host in the local
  /22. On iOS that reads as port-scanning and burns battery; on both platforms
  it is unnecessary, because the desktop is a stable, remembered address.
- **No inbound reachability requirement.** Nothing has to survive the app being
  suspended in order for the *next* session to work.

The desktop keeps listening exactly as it does today. It is the rendezvous
point; two phones sync through it rather than to each other.

## Being found

Dial-out-only has one cost: the phone must already know where the desktop is.
A remembered address is right until the desktop moves. A laptop on a travel
router gets an address on a different subnet, the phone keeps dialling the
home one, and the user is left typing addresses by hand.

So the phone can opt in to being found. **Let my computer find this phone**
(Settings → Device sync, off by default) makes it listen on its peer port, and
the desktop's existing sweep does the rest:

- **TCP only.** No mDNS and no broadcast, for the reason the sweep exists at
  all: neither crosses a WireGuard tunnel. A unicast sweep of the desktop's own
  subnets reaches a phone on a tunnel `/24` exactly as it reaches one on WiFi.
  (A `/32` tunnel still has nothing to sweep; that is what a typed address is
  for.)
- **The pairing code is the filter.** The sweep finds every open port; the
  handshake rejects any device holding a different code before either side
  learns anything, so being found by the wrong computer gets it nowhere.
- **Only while it's worth the battery.** The phone listens only while the
  toggle is on *and* the app is in the foreground or playing. That is also all
  Android allows in practice, since a cached process is frozen and could not
  answer anyway. Backgrounding the app closes the listener along with the
  links (`onBackgrounded`).
- **The sweep runs every minute,** not every fifteen, since it now decides how
  long the user waits. It skips peers already connected, so a phone that has
  been found isn't knocked on again.
- **Once found, remembered.** The phone saves the desktop's address from the
  inbound connection, so the next session dials it directly, toggle or not.

Two ends can now dial each other at once. The phone keeps the duplicate the
desktop keeps, using the same rule as `_preferred()` (keep the session whose
client is the lower device id), or each end would close the other's survivor.
`PhoneDiscoveryIT` checks the whole path against the real desktop code.

## Typed addresses

Addresses typed into either app are checked to be dotted-quad IPv4 before
they're saved: `parseIpv4` on the phone, `discovery.parse_ipv4` on the
desktop, with identical rules. Anything else used to be saved verbatim and
dialled as a hostname, which fails before a packet leaves the phone. Both apps
can remove a saved address.

## Sync triggers

The desktop pushes a position every 5 seconds while playing
(`LanScheduler.POSITION_THROTTLE_MS`). Mobile does not: it syncs on **transport
events and connection events only**, which is both what the handoff actually
needs and what the radio can afford.

| Event | Action |
|---|---|
| Network path becomes syncable | Dial remembered peers |
| App foregrounded on a syncable path | Dial remembered peers |
| Playback starts and no link is up | Dial remembered peers |
| Link established | Snapshot exchange — automatic in `_on_link_ready` |
| Play / pause / seek / stop / episode change | `flush_now()` — immediate position push |
| Queue edit (add, remove, reorder, pin) | `push_snapshot_soon()` — 2 s debounce |
| Playback tick (~1 Hz) | **nothing** — the desktop's 5 s heartbeat is dropped |
| Dial fails | Exponential backoff, reset on path change or foreground |
| Backgrounded and not playing | Close the link |

On the desktop these fire from `hub.py`: `final=True` in the position handler
calls `flush_now()` (`hub.py:282`), and `queue.intentChanged` is wired to
`push_snapshot_soon()` (`hub.py:117`). Mobile wires the same two call sites and
simply omits the `note_position()` heartbeat between them.

**No periodic resync.** The desktop re-broadcasts every 5 minutes
(`RESYNC_INTERVAL_MS`) as a safety net. Mobile does not need one: a dropped or
reordered frame fails `Sealer.open()` with `InvalidTag`, which is fatal to the
channel by design, so the connection dies and the next dial begins with a full
snapshot exchange. Reconnection *is* the safety net.

## Network changes: dial on any of them

Any path change triggers a dial attempt. There is deliberately no metered- or
WiFi-only gate, because the gate would buy nothing:

- On cellular without a tunnel the dial **fails outright** — carriers do not
  route RFC1918, so a connect to `192.168.1.x` dies immediately. The cost is one
  TCP SYN; no snapshot is ever exchanged.
- The only way a peer address *is* reachable over cellular is a WireGuard
  tunnel — a documented feature, and a case where the user wants the sync.

A metered check would therefore have added a settings toggle and two
platform-specific capability APIs in exchange for breaking the tunnel case.

Two guards remain:

- **Debounce path callbacks by ~2 s.** One WiFi association fires several in a
  row (associate, DHCP, route install); coalesce them into a single dial.
- **Exponential backoff on repeated failure**, reset on foreground or path
  change. `_connect_to()` already skips peers with an established link, so a
  flapping network cannot stack duplicate connections.

Do not try to identify the *home* network: reading the SSID requires location
permission on both platforms, which is a bad trade. Dial the remembered
addresses on every path change and let failure be cheap.

Since the subnet sweep is gone, "a syncable device is detected" simply means a
remembered address answered the dial and completed the handshake.

## Fetching analysed audio

Ad spans fit the exact file they were found in, and dynamic ad insertion
gives every download a different one. So the phone's download worker first
asks the desktop that analysed an episode (the `updated_by` of its
`ad_segments` row) for that file, on a **second, short-lived connection** —
an ident with `"purpose": "file"`, then `file_get` → `file_head`,
`file_chunk`s, `file_end`. It is still dial-out only, and still the paired
handshake and AES-GCM framing, but kept off the sync link so a hundred
megabytes in flight never queues a position push behind it. The desktop never
registers a file link as a peer. See `lan/files.py` and `FileFetch.kt`.

The phone verifies size and SHA-256 before keeping the file, resumes a cut
transfer from where it stopped, and falls back to the podcast's server when
the desktop is unreachable or refuses.

## Snapshot size

Measured on a synthetic 10,000-episode library (50 podcasts, 1,000 in-progress
positions, 300 live intents):

    snapshot JSON        365 KiB
    connect exchange     730 KiB   (both ends send one)
    position push        261 bytes

The README's "a few kilobytes per sync" holds for a small library, not a large
one. Two consequences:

- A **connect** is cheap enough to do on every network change, but not cheap
  enough to do on a timer — which is why mobile drops `RESYNC_INTERVAL_MS`.
- **Live position pushes are the cheap path** at 261 bytes. Transport-event
  syncing costs essentially nothing; it is the snapshot exchange that has
  weight, and that happens once per connection.

## What the mobile peer implements

Keep, from `lan/service.py`:

- `_connect_known_peers()` — dial remembered peers, and any manually added
  address (the WireGuard `/32` case).
- The ident exchange, and `repo.remember_peer()` on success.
- `LanScheduler.SNAPSHOT_DEBOUNCE_MS = 2000`. Tuned; do not re-derive.
- `plain_address()` — the `::ffff:` normalisation still applies.

Omit: `QTcpServer` and `_on_incoming`, `discover_now()` / `_sweep_worker()`,
`_preferred()` (no simultaneous dial is possible when only one side dials),
`RESYNC_INTERVAL_MS`, `RETRY_INTERVAL_MS` (replaced by path callbacks), and
`POSITION_THROTTLE_MS` (no heartbeat).

Add, per platform: the path monitor above, and a re-dial on foreground.

## Process lifetime

What works depends on whether the OS is keeping the app alive:

| Phone state | Alive? | LAN sync |
|---|---|---|
| Playing audio, screen off | Yes — `UIBackgroundModes: audio` / foreground media service | Pause/stop pushes land live |
| App in foreground | Yes | Full sync |
| Closed, not playing | No | Reconnects on next open; gpodder covers the gap |

The third row is not a regression: `reconcile()` derives the queue from gpodder
episode actions whether or not a peer was ever reached, so a phone that has not
synced over LAN in days still opens to a correct queue. LAN sync raises the
resolution — exact position, queue order, pins — it is not load-bearing for
correctness.

## Permissions

- **iOS** — `NSLocalNetworkUsageDescription` is required to connect to a LAN
  address. With the sweep gone this is a single prompt with an honest
  justification ("AerialPod connects to your computer to sync your queue").
  No multicast entitlement is needed, since there is no Bonjour or broadcast.
  **Fire the first dial from the pairing screen**, not from an automatic
  connect at first launch, so the prompt arrives with visible context.
- **Android** — no permission beyond `INTERNET`. A foreground service with
  `mediaPlayback` type is needed for background audio, which is also what keeps
  the peer link alive while playing.
