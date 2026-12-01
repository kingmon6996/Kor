#include "kor/hash_index.hpp"

namespace kor {

HashIndex::HashIndex(const HashIndex& other)
    : shards_(other.shards_),
      total_size_(other.total_size_.load(std::memory_order_relaxed)) {}

HashIndex& HashIndex::operator=(const HashIndex& other) {
    if (this != &other) {
        shards_ = other.shards_;
        total_size_.store(other.total_size_.load(std::memory_order_relaxed),
                          std::memory_order_relaxed);
    }
    return *this;
}

HashIndex::HashIndex(HashIndex&& other) noexcept
    : shards_(std::move(other.shards_)),
      total_size_(other.total_size_.exchange(0U, std::memory_order_relaxed)) {}

HashIndex& HashIndex::operator=(HashIndex&& other) noexcept {
    if (this != &other) {
        shards_ = std::move(other.shards_);
        total_size_.store(other.total_size_.exchange(0U, std::memory_order_relaxed),
                          std::memory_order_relaxed);
    }
    return *this;
}

bool HashIndex::contains(const std::string& key) const {
    const auto& bucket = shards_[key_shard(key)];
    return bucket.find(key) != bucket.end();
}

std::optional<Record> HashIndex::get(const std::string& key) const {
    const auto& bucket = shards_[key_shard(key)];
    const auto found = bucket.find(key);
    if (found == bucket.end()) {
        return std::nullopt;
    }
    return found->second;
}

bool HashIndex::set(const std::string& key, const Record& record) {
    auto& bucket = shards_[key_shard(key)];
    auto [it, inserted] = bucket.insert_or_assign(key, record);
    (void)it;
    if (inserted) {
        total_size_.fetch_add(1U, std::memory_order_relaxed);
    }
    return true;
}

void HashIndex::reserve(std::size_t additional_entries) {
    const std::size_t per_shard = (additional_entries + kShardCount - 1U) / kShardCount;
    if (per_shard == 0U) {
        return;
    }
    for (auto& bucket : shards_) {
        bucket.reserve(bucket.size() + per_shard);
    }
}

bool HashIndex::erase(const std::string& key) {
    auto& bucket = shards_[key_shard(key)];
    if (bucket.erase(key) > 0U) {
        total_size_.fetch_sub(1U, std::memory_order_relaxed);
        return true;
    }
    return false;
}

std::size_t HashIndex::size() const noexcept {
    return total_size_.load(std::memory_order_relaxed);
}

bool HashIndex::empty() const noexcept {
    return total_size_.load(std::memory_order_relaxed) == 0U;
}

void HashIndex::clear() noexcept {
    for (auto& bucket : shards_) {
        bucket.clear();
    }
    total_size_.store(0U, std::memory_order_relaxed);
}

void HashIndex::swap(HashIndex& other) noexcept {
    shards_.swap(other.shards_);
    const std::size_t mine = total_size_.load(std::memory_order_relaxed);
    total_size_.store(other.total_size_.load(std::memory_order_relaxed),
                      std::memory_order_relaxed);
    other.total_size_.store(mine, std::memory_order_relaxed);
}

}  // namespace kor
