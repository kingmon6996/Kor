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

import pytest

from kor import (
    And,
    Database,
    Eq,
    Exists,
    Not,
    Or,
    Range,
    _kor,
    async_connect,
    compile_filter,
)


def test_compiled_query_plan_cache_and_custom_filter(tmp_path):
    db = Database(path=tmp_path, name="plan-cache", max_memory=16)
    db.set("u:1", {"name": "Ada", "score": 91, "active": True})
    db.set("u:2", {"name": "Lin", "score": 75, "active": True})
    db.set("u:3", {"name": "Grace", "score": 88})

    assert hasattr(_kor, "plan_cache_clear")
    _kor.plan_cache_clear()

    flt = And(Range("score", 80), Or(Eq("active", True), Not(Exists("active"))))
    plan1 = compile_filter(flt)
    plan2 = compile_filter(And(Range("score", 80), Or(Eq("active", True), Not(Exists("active")))))
    assert plan1.plan_hash == plan2.plan_hash
    assert plan1 is plan2  # Python PlanCache hit

    res1 = db.query(flt, prefix="u:", limit=10)
    assert [k for k, _ in res1["records"]] == ["u:1", "u:3"]
    assert _kor.plan_cache_size() >= 1

    # Custom Python Filter fallback still works seamlessly
    class NameStartsWithA:
        def matches(self, value):
            return isinstance(value, dict) and str(value.get("name", "")).startswith("A")

    res2 = db.query(NameStartsWithA(), prefix="u:")
    assert [k for k, _ in res2["records"]] == ["u:1"]
    db.close()


def test_simd_aggregations_with_and_without_ordered_index(tmp_path):
    db = Database(path=tmp_path, name="agg", max_memory=16)
    db.set("r:1", {"score": 10, "tag": "a"})
    db.set("r:2", {"score": 50, "tag": "a"})
    db.set("r:3", {"score": 75, "tag": "b"})
    db.set("r:4", {"score": 100, "tag": "a"})
    db.set("r:5", {"tag": "no-score"})

    # General C++ SIMD reduction (no ordered index)
    assert db.aggregate("score", op="count") == 4
    assert db.aggregate("score", op="sum") == pytest.approx(235.0)
    assert db.aggregate("score", op="avg") == pytest.approx(58.75)
    assert db.aggregate("score", op="min") == pytest.approx(10.0)
    assert db.aggregate("score", op="max") == pytest.approx(100.0)

    # Filtered aggregations
    assert db.aggregate("score", op="avg", filter=Range("score", 50, 100)) == pytest.approx(75.0)
    assert db.aggregate("score", op="sum", filter=Eq("tag", "a")) == pytest.approx(160.0)
    assert db.aggregate("score", op="count", filter=Eq("tag", "missing")) == 0
    assert db.aggregate("score", op="avg", filter=Eq("tag", "missing")) is None
    assert db.aggregate("score", op="sum", filter=Eq("tag", "missing")) == pytest.approx(0.0)

    # Ordered index -> hits Phase 4.2 columnar SIMD scan path
    db.create_index("score_idx", "score", index_type="ordered")
    assert db.aggregate("score", op="sum") == pytest.approx(235.0)
    assert db.aggregate("score", op="avg", filter=Range("score", 50, 100)) == pytest.approx(75.0)
    assert db.aggregate("score", op="min", filter=Range("score", 50, 100, include_minimum=False)) == pytest.approx(75.0)
    db.close()


def test_fixed_column_aggregate_and_json_path_extract_and_index(tmp_path):
    token = Database(path=tmp_path, name="cols-json", number_of_values=3, max_memory=16)
    db = token.connect()
    db.set(key="user:1", c1="Alice", c2=30, c3={"address": {"city": "London"}, "tags": ["admin", "dev"]})
    db.set(key="user:2", c1="Bob", c2=60, c3='{"address": {"city": "Paris"}, "items": [{"name": "pen"}, {"name": "book"}]}')
    db.set(key="user:3", c1="Charlie", c2=90, c3={"address": {"city": "London"}})

    # Column aggregations (c2)
    assert db.aggregate("c2", op="avg", filter=Range("c2", 50, 100)) == pytest.approx(75.0)
    assert db.aggregate("c2", op="sum") == pytest.approx(180.0)
    assert db.aggregate("c2", op="count") == 3
    assert db.aggregate("c2", op="min") == pytest.approx(30.0)
    assert db.aggregate("c2", op="max") == pytest.approx(90.0)

    # Lazy JSON path extraction (nested dict/list AND raw JSON string)
    assert db.extract(key="user:1", col="c3", path="$.address.city") == "London"
    assert db.extract(key="user:1", col="c3", path="$.tags[1]") == "dev"
    assert db.extract(key="user:2", col="c3", path="$.address.city") == "Paris"
    assert db.extract(key="user:2", col="c3", path="$.items[1].name") == "book"
    assert db.extract(key="user:1", col="c3", path="$.missing.field") is None
    assert db.extract(key="missing:user", col="c3", path="$.address.city") is None

    # JSON path index + persistence across checkpoint & reopen
    db.create_index("city_idx", col="c3", json_path="$.address.city")
    london = db.find("city_idx", "London")
    assert [k for k, _ in london] == ["user:1", "user:3"]
    paris = db.find("city_idx", "Paris")
    assert [k for k, _ in paris] == ["user:2"]

    db.checkpoint()
    db.close()

    reopened = token.connect()
    assert [k for k, _ in reopened.find("city_idx", "London")] == ["user:1", "user:3"]
    assert reopened.extract(key="user:2", col="c3", path="$.items[0].name") == "pen"
    reopened.close()


def test_async_phase4_aggregate_and_extract(tmp_path):
    async def scenario():
        db = await async_connect(path=tmp_path, name="async-p4")
        await db.set("k:1", {"score": 20, "meta": {"city": "Tokyo"}})
        await db.set("k:2", {"score": 40, "meta": {"city": "London"}})
        await db.create_index("city_idx", json_path="$.meta.city")

        assert await db.aggregate("score", op="avg") == pytest.approx(30.0)
        assert await db.extract("k:1", path="$.meta.city") == "Tokyo"
        assert [k for k, _ in await db.find("city_idx", "London")] == ["k:2"]
        await db.close()

    asyncio.run(scenario())
