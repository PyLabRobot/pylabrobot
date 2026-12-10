# Concurrent device operations

PyLabRobot device methods are asynchronous. `asyncio` can initialize independent devices at the same time or overlap an operation on one device with an operation on another.

Concurrency is not a scheduler. It does not choose a safe order for robot movements, and it does not make a shared serial connection safe for simultaneous commands.

## Initialize independent devices

`asyncio.gather()` waits for several awaitables:

```python
import asyncio


async def main():
    devices = [liquid_handler, incubator]

    try:
        await asyncio.gather(*(device.setup() for device in devices))
        # Run the protocol here.
    finally:
        await asyncio.gather(
            *(device.stop() for device in devices),
            return_exceptions=True,
        )


asyncio.run(main())
```

The example uses `return_exceptions=True` during cleanup so that one failing `stop()` does not prevent the other devices from stopping. Check the returned exceptions and handle them in your application when cleanup needs to be audited.

## Overlap independent work

Create a task for an operation that can run while the robot prepares a plate. Await the task before the protocol depends on its result or on the completed operation.

```python
import asyncio


async def transfer_plate():
    # Replace these calls with the plate-transfer methods of your robot.
    await robot.pick_up_plate(plate)
    await robot.move_to(incubator)
    await robot.place_plate()


async def main():
    door_task = asyncio.create_task(incubator.open_door())

    try:
        await transfer_plate()
        await door_task
        # The incubator is open and the robot is at the transfer position.
    finally:
        if not door_task.done():
            door_task.cancel()
            await asyncio.gather(door_task, return_exceptions=True)


asyncio.run(main())
```

The method names in `transfer_plate()` are illustrative because plate handling differs between drivers. Use the methods and coordinates exposed by your device.

In this example, opening the incubator must be safe while the robot moves. If the door and robot share workspace or an interlock, await the required prerequisite instead of overlapping the operations.

## Await prerequisites explicitly

Do not start the next physical step until every required task has finished:

```python
door_task = asyncio.create_task(incubator.open_door())
await door_task  # The door is open before the transfer starts.
await robot.place_plate()
```

If several tasks can fail, handle their exceptions. An unawaited task can fail silently until its exception is retrieved.

## Cancellation and cleanup

Cancelling a Python task does not necessarily stop a device that already received a command. Keep `finally` blocks for connection cleanup, and follow the device-specific stop or emergency-procedure instructions when a protocol is interrupted.
