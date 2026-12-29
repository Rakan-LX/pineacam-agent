"""Map a single owner-configured MIoT property to a read-only contact."""

import asyncio

from core.storage import timestamp


class MiotContact:
    """Bind a trusted property reader and subscription on the same event loop.

    The host owns credentials, transport selection and reconnection. Each new
    connection starts a new watch and must establish its own baseline.
    """

    def __init__(self, contact, *, did, siid, piid, open_value, closed_value):
        if type(did) is not str or not did.strip():
            raise ValueError("missing device")
        if any(type(i) is not int or i < 1 for i in (siid, piid)):
            raise ValueError("invalid property address")
        if (type(open_value) not in (bool, int, str) or type(open_value) is not type(closed_value)
                or open_value == closed_value):
            raise ValueError("two distinct, typed property values required")
        self.contact = contact
        self._address = did, siid, piid
        self._open = open_value
        self._closed = closed_value
        self._watching = False

    def state_of(self, value):
        """Discard provider-specific identifiers and return only the typed contact state."""
        if type(value) is type(self._open) and value in (self._open, self._closed):
            return "open" if value == self._open else "closed"
        return None

    def observe_value(self, value, at, *, snapshot):
        """Map one reading of the bound property. The first reading only establishes state."""
        state = self.state_of(value)
        delivered = self.contact.observe(state, observed_at=at, snapshot=snapshot)
        return state, delivered

    async def watch_hub(self, hub, stop, *, refresh=60, timeout=8):
        """Read and subscribe through an already authenticated MIoT central hub."""
        def available():
            return hub.can_push(self._address[0])

        async def read(did, siid, piid):
            result = await hub.get_prop_async(did, siid, piid)
            if isinstance(result, dict) and result.get("code") == 0:
                return result.get("value")
            return None

        async def subscribe(did, update):
            def receive(event):
                if event.did != did:
                    return
                for item in event.changes:
                    if (item.siid, item.piid) == self._address[1:]:
                        update(did, item.siid, item.piid, item.value, event.timestamp_ms / 1000)

            await hub.sub_device_props_async(did, receive)

        async def unsubscribe(did):
            hub.unsub_device_props(did)

        await self.watch(read, subscribe, unsubscribe, stop, refresh=refresh, timeout=timeout,
                         available=available)

    async def watch(self, read, subscribe, unsubscribe, stop, *, refresh=60, timeout=8,
                    available=None):
        """Watch until stop is set or the provider fails. All three adapters are async."""
        if not 0 < timestamp(timeout) < timestamp(refresh) < self.contact.max_age:
            raise ValueError("invalid contact refresh interval")
        if self._watching:
            raise RuntimeError("contact already watched")
        if stop.is_set():
            return
        if available is not None and not available():
            self.contact.disconnect()
            raise ConnectionError("contact source unavailable")
        self._watching = True
        clock = self.contact.scheduler.store.clock
        did, siid, piid = self._address
        generation = 0
        active = True

        def update(device, service, prop, value, observed_at):
            nonlocal generation
            if not active or stop.is_set() or device != did:
                return
            if type(service) is not int or type(prop) is not int or (service, prop) != (siid, piid):
                return
            if available is not None and not available():
                self.contact.disconnect()
                return
            generation += 1
            self.observe_value(value, observed_at, snapshot=False)

        self.contact.disconnect()
        try:
            await asyncio.wait_for(subscribe(did, update), timeout)
            while not stop.is_set():
                before = generation
                value = await asyncio.wait_for(read(did, siid, piid), timeout)
                # A push received during a read supersedes its possibly older result.
                if available is not None and not available():
                    raise ConnectionError("contact source disconnected")
                if before == generation and not stop.is_set():
                    self.observe_value(value, clock(), snapshot=True)
                loop = asyncio.get_running_loop()
                deadline = loop.time() + refresh
                while not stop.is_set() and (remaining := deadline - loop.time()) > 0:
                    try:
                        await asyncio.wait_for(stop.wait(), min(remaining, 1) if available else remaining)
                    except asyncio.TimeoutError:
                        if available is not None and not available():
                            raise ConnectionError("contact source disconnected")
        finally:
            active = False
            self.contact.disconnect()
            try:
                await asyncio.wait_for(unsubscribe(did), timeout)
            finally:
                self._watching = False
