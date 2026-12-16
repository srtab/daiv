import asyncio
import threading

import pytest
from asgiref.sync import sync_to_async

from core.database_thread import DatabaseThread

pytestmark = pytest.mark.django_db(transaction=True)


async def test_the_connection_closes_when_the_wait_for_busy_work_is_cancelled(thread_connection):
    loop = asyncio.get_running_loop()
    working, may_end = asyncio.Event(), threading.Event()
    threads = []

    def work():
        threads.append(threading.current_thread())
        thread_connection.open()
        loop.call_soon_threadsafe(working.set)
        may_end.wait(timeout=5)

    async def unit_of_work():
        async with DatabaseThread():
            await sync_to_async(work)()

    task = asyncio.create_task(unit_of_work())
    await asyncio.wait_for(working.wait(), timeout=5)
    for _ in range(2):  # the first leaves the block while its thread is busy, the second cancels the wait for the close
        task.cancel()
        for _ in range(20):
            await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await task
    thread_connection.close.assert_not_called()

    may_end.set()
    await asyncio.to_thread(threads[0].join, 5)

    thread_connection.close.assert_called_once_with()
