#pragma once

// Phase 4 — Query & Index Engine:
// 1. Compiled Query Plans & Plan Cache
// 2. SIMD Numeric Scan & Vectorized Reductions
// 3. JSON Path Extraction & Index Navigation

#include <cmath>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <unordered_map>
#include <vector>

#include "kor/value.hpp"

namespace kor {

// ---------------------------------------------------------------------------
// 4.1 Compiled Query Plan Bytecode & Plan Cache
// ---------------------------------------------------------------------------

enum class QueryOpCode : std::uint8_t {
    kEq = 1,
    kRange = 2,
    kExists = 3,
    kAnd = 4,
    kOr = 5,
    kNot = 6,
};

struct QueryInstruction {
    QueryOpCode op = QueryOpCode::kEq;
    std::string field;
    Value target_value;
    std::optional<Value> min_value;
    std::optional<Value> max_value;
    bool include_min = true;
    bool include_max = true;
    bool exists_expected = true;
    std::vector<QueryInstruction> children;
};

class CompiledPlan {
public:
    explicit CompiledPlan(QueryInstruction root);

    bool evaluate(const Value& record) const;

    const QueryInstruction& root() const noexcept { return root_; }

private:
    QueryInstruction root_;

    static bool evaluate_instruction(const QueryInstruction& inst, const Value& record);
};

class PlanCache {
public:
    static constexpr std::size_t kMaxCachedPlans = 4096U;

    static PlanCache& instance();

    std::shared_ptr<CompiledPlan> get_or_compile(
        std::size_t plan_hash,
        const std::function<CompiledPlan()>& compiler);

    void clear() noexcept;

    std::size_t size() const noexcept;

private:
    mutable std::mutex mutex_;
    std::unordered_map<std::size_t, std::shared_ptr<CompiledPlan>> cache_;
};

// ---------------------------------------------------------------------------
// 4.2 SIMD Column Scan for Numeric Fields
// ---------------------------------------------------------------------------

struct SimdNumericStats {
    double sum = 0.0;
    double min = 0.0;
    double max = 0.0;
    double avg = 0.0;
    std::size_t count = 0;
};

double simd_sum(const double* data, std::size_t n) noexcept;
double simd_min(const double* data, std::size_t n) noexcept;
double simd_max(const double* data, std::size_t n) noexcept;
SimdNumericStats simd_aggregate(const double* data, std::size_t n) noexcept;

std::vector<std::size_t> simd_filter_range(
    const double* data,
    std::size_t n,
    double min_val,
    double max_val,
    bool include_min = true,
    bool include_max = true);

// ---------------------------------------------------------------------------
// 4.4 JSON Path & Column Extraction Helpers
// ---------------------------------------------------------------------------

// Parses column names like "c1", "col2", "column3" into 0-based index.
std::optional<std::size_t> parse_column_index(const std::string& col) noexcept;

// Canonical encoding for JSON path index fields: "@jp:<col>:<json_path>"
std::string make_json_path_field(const std::string& col, const std::string& json_path);
bool is_json_path_field(const std::string& field) noexcept;
bool parse_json_path_field(const std::string& field,
                           std::string& col_out,
                           std::string& path_out);

// Extracts a nested value from a JSON-like Value (ValueMap / ValueList) or JSON string.
// Supports paths like: "$.address.city", "address.city", "items[0].name", "$.a['b.c']"
std::optional<Value> extract_json_path(const Value& root, const std::string& path);

// Extracts a field value from a record (ValueMap key, ValueList column cN, or JSONPath spec).
std::optional<Value> extract_record_field(const Value& record, const std::string& field);

// Converts a scalar numeric Value (int64, uint64, finite double) to double. Excludes bool.
std::optional<double> value_to_finite_double(const Value& value) noexcept;

}  // namespace kor
