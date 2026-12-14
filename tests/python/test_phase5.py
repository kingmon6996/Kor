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

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from typing import Any, Optional

import pytest

import kor
from kor import (
    Database,
    DuplicateKeyError,
    KorModel,
    async_connect,
    connect,
    kor_column_names,
    kor_inferred_indexes,
)


@dataclass
class User(KorModel):
    __kor_columns__ = ["name", "age", "city"]

    name: str
    age: int
    city: str


@dataclass
class OptionalUser(KorModel):
    __kor_columns__ = ["name", "age", "active"]

    name: str
    age: Optional[int] = None
    active: bool = True


@dataclass
class Product(KorModel):
    title: str
    price: float
    in_stock: bool
    tags: list[str]


class DuckModel:
    def __init__(self, name: str, count: int) -> None:
        self.name = name
        self.count = count

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "count": self.count}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "DuckModel":
        return cls(name=value["name"], count=value["count"])


def test_kormodel_dict_save_load_load_all_and_persistence(tmp_path):
    assert kor_column_names(User) == ["name", "age", "city"]

    db = Database(path=tmp_path, name="phase5-dict", max_memory=16)
    alice = User("Alice", 30, "NYC")
    bob = User("Bob", 25, "SF")
    carol = User("Carol", 35, "Boston")

    db.save(alice, key="user:1")
    db.save(bob, "user:2")
    db.save(carol, key="user:3")
    db.set("other:1", {"unrelated": True})

    assert db.get("user:1") == {"name": "Alice", "age": 30, "city": "NYC"}
    assert db.load("user:1", User) == alice
    assert db.load("user:missing", User) is None

    with pytest.raises(DuplicateKeyError):
        db.save(User("Alice2", 31, "LA"), key="user:1", overwrite=False)

    db.save(User("Alice2", 31, "LA"), key="user:1", overwrite=True)
    assert db.load("user:1", User) == User("Alice2", 31, "LA")

    users = db.load_all(User, prefix="user:")
    assert users == [User("Alice2", 31, "LA"), bob, carol]

    keyed = db.load_all(User, prefix="user:", limit=2, with_keys=True)
    assert keyed == [("user:1", User("Alice2", 31, "LA")), ("user:2", bob)]
    assert db.load_all(User, prefix="user:", after="user:2") == [carol]

    db.close()

    reopened = Database(path=tmp_path, name="phase5-dict", max_memory=16)
    assert reopened.load("user:2", User) == bob
    assert reopened.load_all(User, prefix="user:") == [
        User("Alice2", 31, "LA"),
        bob,
        carol,
    ]
    reopened.close()


def test_kormodel_fixed_columns_native_and_rom_database(tmp_path):
    rom_dir = tmp_path / "rom_cols"
    token = Database(path=rom_dir, name="phase5-rom", number_of_values=3, max_memory=16)
    rom = token.connect()
    alice = User("Alice", 30, "NYC")
    rom.save(alice, key="user:1")
    rom.save(OptionalUser("Bob", None, False), key="opt:1")

    assert rom.get("user:1") == ["Alice", 30, "NYC"]
    assert rom.get("opt:1") == ["Bob", None, False]
    assert rom.load("user:1", User) == alice
    assert rom.load("opt:1", OptionalUser) == OptionalUser("Bob", None, False)
    assert rom.load("user:missing", User) is None

    with pytest.raises(ValueError):
        rom.save(Product("Widget", 9.99, True, ["sale"]), key="bad:1")

    with pytest.raises(DuplicateKeyError):
        rom.save(User("Dup", 99, "LA"), key="user:1", overwrite=False)
    rom.save(User("AliceV2", 31, "NYC"), key="user:1", overwrite=True)
    assert rom.load("user:1", User) == User("AliceV2", 31, "NYC")

    created = rom.create_model_indexes(User)
    assert len(created) == 3
    assert rom.find("c1", "AliceV2") == [("user:1", ["AliceV2", 31, "NYC"])]
    assert rom.create_model_indexes(User) == []
    rom.close()

    rom_reopened = Database.connect(path=rom_dir, name="phase5-rom", hex=token)
    assert rom_reopened.load("user:1", User) == User("AliceV2", 31, "NYC")
    assert rom_reopened.load_all(User, prefix="user:") == [User("AliceV2", 31, "NYC")]
    assert rom_reopened.load_all(OptionalUser, prefix="opt:") == [OptionalUser("Bob", None, False)]
    rom_reopened.close()

    # Also verify native Database fixed-column path directly
    native_dir = tmp_path / "native_cols"
    native_db = Database(path=native_dir, name="phase5-native-cols", max_memory=16)
    native_db.start()
    native_db._number_of_values = 3
    native_db.save(alice, key="u:1")
    assert native_db.get("u:1") == ["Alice", 30, "NYC"]
    assert native_db.load("u:1", User) == alice
    assert native_db.load("u:missing", User) is None
    with pytest.raises(DuplicateKeyError):
        native_db.save(User("Dup", 99, "LA"), key="u:1", overwrite=False)
    native_db.close()


def test_inferred_indexes_dict_and_column_modes(tmp_path):
    dict_specs = kor_inferred_indexes(Product)
    assert dict_specs == [
        ("product_title_idx", "title", "hash", False),
        ("product_price_idx", "price", "ordered", False),
        ("product_in_stock_idx", "in_stock", "hash", False),
    ]

    col_specs = kor_inferred_indexes(User, columns_mode=True, unique_fields=["name"], exclude=["city"])
    assert col_specs == [
        ("user_name_idx", "c1", "hash", True),
        ("user_age_idx", "c2", "ordered", False),
    ]

    db = Database(path=tmp_path / "dict_idx", name="dict-idx", max_memory=16)
    created = db.create_model_indexes(User, unique_fields=["name"])
    assert created == ["user_name_idx", "user_age_idx", "user_city_idx"]
    assert db.ensure_indexes(User) == []

    info_by_name = {info.name: info for info in db.list_indexes()}
    assert info_by_name["user_name_idx"].index_type == "hash"
    assert info_by_name["user_name_idx"].unique is True
    assert info_by_name["user_age_idx"].index_type == "ordered"
    assert info_by_name["user_city_idx"].index_type == "hash"

    db.save(User("Ada", 36, "London"), key="u:1")
    db.save(User("Lin", 28, "Austin"), key="u:2")
    assert [k for k, _ in db.find("city", "London")] == ["u:1"]
    assert [k for k, _ in db.find_range("age", 30, 40)] == ["u:1"]
    db.close()

    cdb = Database(path=tmp_path / "col_idx", name="col-idx", number_of_values=3, max_memory=16).connect()
    cdb.create_model_indexes(User)
    cdb.save(User("Ada", 36, "London"), key="u:1")
    cdb.save(User("Lin", 28, "Austin"), key="u:2")
    assert [k for k, _ in cdb.find("c1", "Ada")] == ["u:1"]
    assert [k for k, _ in cdb.find_range("c2", 25, 30)] == ["u:2"]
    cdb.close()


def test_async_model_save_load_load_all_and_indexes(tmp_path):
    async def scenario():
        async with await async_connect(path=tmp_path, name="phase5-async") as db:
            created = await db.create_model_indexes(User)
            assert created == ["user_name_idx", "user_age_idx", "user_city_idx"]
            assert await db.ensure_indexes(User) == []

            await db.save(User("Ada", 36, "London"), key="user:1")
            await db.save(User("Grace", 42, "NYC"), key="user:2")

            loaded = await db.load("user:1", User)
            assert loaded == User("Ada", 36, "London")
            assert await db.load("user:missing", User) is None

            all_users = await db.load_all(User, prefix="user:")
            assert all_users == [User("Ada", 36, "London"), User("Grace", 42, "NYC")]

    asyncio.run(scenario())


def test_soft_pydantic_validation(tmp_path):
    pydantic = pytest.importorskip("pydantic")

    class Account(pydantic.BaseModel):
        username: str
        balance: float
        verified: bool = True

    db = Database(path=tmp_path / "pyd", name="pyd-db", max_memory=16)
    acc = Account(username="ada", balance=125.5)
    db.save(acc, key="acc:1")
    assert db.load("acc:1", Account) == acc
    assert db.load_all(Account, prefix="acc:") == [acc]
    assert db.create_model_indexes(Account) == [
        "account_username_idx",
        "account_balance_idx",
        "account_verified_idx",
    ]

    with pytest.raises(pydantic.ValidationError):
        db.save(User("Bad", "not-an-int", "NYC"), key="bad:1")  # type: ignore[arg-type]

    # Local class defined inside a function with `from __future__ import annotations` active.
    @dataclass
    class LocalItem(KorModel):
        label: str
        qty: int

    db.save(LocalItem("book", 4), key="item:1")
    assert db.load("item:1", LocalItem) == LocalItem("book", 4)
    db.close()


def test_kormodel_without_pydantic(tmp_path, monkeypatch):
    # Simulate environment without pydantic installed.
    monkeypatch.setitem(sys.modules, "pydantic", None)
    db_no_pyd = Database(path=tmp_path / "no_pyd", name="no-pyd", max_memory=16)
    u = User("Alan", 41, "Manchester")
    db_no_pyd.save(u, key="user:1")
    assert db_no_pyd.load("user:1", User) == u
    assert db_no_pyd.load_all(User, prefix="user:") == [u]
    with pytest.raises(TypeError):
        db_no_pyd.save(User("Bad", "not-an-int", "NYC"), key="bad:2", validate=True)  # type: ignore[arg-type]
    db_no_pyd.close()


def test_duck_typed_kormodel_backward_compatibility(tmp_path):
    duck = DuckModel("widgets", 7)
    assert isinstance(duck, KorModel)

    db = Database(path=tmp_path, name="duck-db", max_memory=16)
    db.set_model("duck:1", duck)
    assert db.get_model("duck:1", DuckModel).to_dict() == {"name": "widgets", "count": 7}

    db.save(duck, key="duck:2")
    loaded = db.load("duck:2", DuckModel)
    assert isinstance(loaded, DuckModel)
    assert loaded.name == "widgets"
    assert loaded.count == 7
    assert db.create_model_indexes(DuckModel) == []
    db.close()
