# Concurrent device operations

PyLabRobot device methods are asynchronous. `asyncio` can initialize independent devices at the same time or overlap an operation on one device with an operation on another.

Concurrency is not a scheduler: it does not choose a safe order for robot movements. Overlap commands to different devices only. Commands to the same device, for example two STAR commands, share one connection and must be awaited one after the other.

## Initialize independent devices

`asyncio.gather()` waits for several awaitables:

```python
import asyncio

devices = [star, scila]

try:
    await asyncio.gather(*(device.setup() for device in devices))
    # Run the protocol here.
finally:
    await asyncio.gather(
        *(device.stop() for device in devices),
        return_exceptions=True,
    )
```

The example uses `return_exceptions=True` during cleanup so that one failing `stop()` does not prevent the other devices from stopping. Check the returned exceptions and handle them in your application when cleanup needs to be audited.

## Overlap independent work

`asyncio.gather()` also runs operations on different devices at the same time. Here a STAR picks up a plate with its CoRe grippers while an Inheco SCILA opens a drawer, and the plate is placed once both are done:

```python
async def pick_up_plate():
    await star.core_grippers.pick_up_tools()
    await star.core_grippers.pick_up_resource(plate)


drawer = scila.drawers[1]
# The drawer opens while the STAR picks up the plate.
await asyncio.gather(drawer.open(), pick_up_plate())
# Both are done: the drawer is open and the plate is held.
await star.core_grippers.place_resource(drawer)
```

![The SCILA drawer opens while the STAR picks up the plate; the STAR places the plate once the drawer is open.](img/asyncio/gather-timeline.png)

Opening the drawer must be safe while the grippers move. If the drawer and the grippers share workspace or an interlock, await one before starting the other instead of overlapping them.

If one of the operations fails, `gather()` raises its exception at once, and the other operation keeps running.

## Cancellation and cleanup

Cancelling a Python task does not necessarily stop a device that already received a command. Keep `finally` blocks for connection cleanup, and follow the device-specific stop or emergency-procedure instructions when a protocol is interrupted.
