#pragma once

#include <array>
#include <atomic>
#include <cstddef>
#include <optional>
#include <shared_mutex>
#include <string>
#include <unordered_map>

#include "kor/record.hpp"
#include "kor/shard_lock.hpp"

namespace kor {

class HashIndex {
public:
    using map_type = std::unordered_map<std::string, Record>;

    HashIndex() = default;
    HashIndex(const HashIndex& other);
    HashIndex& operator=(const HashIndex& other);
    HashIndex(HashIndex&& other) noexcept;
    HashIndex& operator=(HashIndex&& other) noexcept;

    bool contains(const std::string& key) const;
    std::optional<Record> get(const std::string& key) const;
    bool set(const std::string& key, const Record& record);
    void reserve(std::size_t additional_entries);
    bool erase(const std::string& key);
    std::size_t size() const noexcept;
    bool empty() const noexcept;
    void clear() noexcept;
    void swap(HashIndex& other) noexcept;

    template <typename Fn>
    void for_each(Fn&& fn) const {
        for (const auto& bucket : shards_) {
            for (const auto& [key, record] : bucket) {
                fn(key, record);
            }
        }
    }

    template <typename Fn>
    void for_each_sharded(const ShardLockMap& locks, Fn&& fn) const {
        for (std::size_t s = 0; s < kShardCount; ++s) {
            std::shared_lock<std::shared_mutex> lock(
                const_cast<ShardLockMap&>(locks).shard(s));
            for (const auto& [key, record] : shards_[s]) {
                fn(key, record);
            }
        }
    }

private:
    std::array<map_type, kShardCount> shards_{};
    std::atomic<std::size_t> total_size_{0U};
};

}  // namespace kor
