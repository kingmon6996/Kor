# Copyright 2026 Pravanjan Roy (kingmon6996)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import concurrent.futures
import threading
import time

import kor
from kor import Database, async_connect


def test_parallel_sharded_writes_and_reads(tmp_path):
    db = Database(path=tmp_path, name="sharded-parallel", max_memory=16)
    db.start()

    def worker(tid: int):
        for i in range(25):
            key = f"shard-{tid}:k:{i}"
            db.set(key, {"tid": tid, "i": i})
            assert db.get(key) == {"tid": tid, "i": i}

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(worker, tid) for tid in range(8)]
        for f in futures:
            f.result()

    assert db.count() == 200
    db.close()

    reopened = Database(path=tmp_path, name="sharded-parallel", max_memory=16)
    assert reopened.count() == 200
    assert reopened.get("shard-5:k:17") == {"tid": 5, "i": 17}
    reopened.close()


def test_async_dual_lane_read_does_not_queue_behind_slow_writes(tmp_path):
    async def scenario():
        db = await async_connect(
            path=tmp_path,
            name="dual-lanes",
            read_concurrency=8,
            write_concurrency=4,
        )
        await db.set("hot", {"ok": True})

        write_started = threading.Event()
        release_write = threading.Event()

        def slow_write():
            write_started.set()
            release_write.wait(timeout=5.0)
            return True

        # Saturate the 4-worker write lane
        write_tasks = [
            asyncio.create_task(db._write_concurrent(slow_write))
            for _ in range(4)
        ]
        assert await asyncio.to_thread(write_started.wait, 2.0)

        # Reads on the read lane must still complete immediately without waiting for slow_write!
        t0 = time.monotonic()
        val = await db.get("hot")
        elapsed = time.monotonic() - t0
        assert val == {"ok": True}
        assert elapsed < 1.0

        release_write.set()
        assert all(await asyncio.gather(*write_tasks))

        # Concurrent single-key async writes across shards
        await asyncio.gather(*(db.set(f"k:{i}", {"v": i}) for i in range(16)))
        results = await asyncio.gather(*(db.get(f"k:{i}") for i in range(16)))
        assert results == [{"v": i} for i in range(16)]
        await db.close()

    asyncio.run(scenario())
