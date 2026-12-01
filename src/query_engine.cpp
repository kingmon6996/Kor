#include "kor/query_engine.hpp"

#include "kor/exceptions.hpp"

#include <algorithm>
#include <cctype>
#include <charconv>
#include <cmath>
#include <cstdlib>
#include <limits>
#include <string_view>

#if defined(__AVX2__)
#include <immintrin.h>
#endif

#if defined(__aarch64__) || defined(_M_ARM64)
#include <arm_neon.h>
#endif

namespace kor {
namespace {

struct PathSegment {
    enum class Kind { kKey, kIndex };
    Kind kind = Kind::kKey;
    std::string key;
    std::size_t index = 0;
};

std::vector<PathSegment> parse_json_path_segments(std::string_view path) {
    if (path.empty()) {
        throw InvalidConfigurationError("JSON path must not be empty.");
    }
    std::vector<PathSegment> segments;
    std::size_t pos = 0;

    if (path[pos] == '$') {
        ++pos;
        if (pos == path.size()) {
            return segments;
        }
        if (path[pos] != '.' && path[pos] != '[') {
            throw InvalidConfigurationError("JSON path after '$' must start with '.' or '['.");
        }
    }

    while (pos < path.size()) {
        if (path[pos] == '.') {
            ++pos;
            if (pos >= path.size()) {
                throw InvalidConfigurationError("JSON path has trailing '.'.");
            }
            std::size_t start = pos;
            while (pos < path.size() && path[pos] != '.' && path[pos] != '[') {
                ++pos;
            }
            if (pos == start) {
                throw InvalidConfigurationError("JSON path has empty property segment.");
            }
            PathSegment seg;
            seg.kind = PathSegment::Kind::kKey;
            seg.key.assign(path.substr(start, pos - start));
            segments.push_back(std::move(seg));
        } else if (path[pos] == '[') {
            ++pos;
            if (pos >= path.size()) {
                throw InvalidConfigurationError("JSON path has unclosed '['.");
            }
            if (path[pos] == '\'' || path[pos] == '"') {
                const char quote = path[pos++];
                std::string key;
                while (pos < path.size() && path[pos] != quote) {
                    if (path[pos] == '\\' && pos + 1 < path.size()) {
                        ++pos;
                    }
                    key.push_back(path[pos++]);
                }
                if (pos >= path.size() || path[pos] != quote) {
                    throw InvalidConfigurationError("JSON path has unterminated quoted key.");
                }
                ++pos;
                if (pos >= path.size() || path[pos] != ']') {
                    throw InvalidConfigurationError("JSON path missing closing ']'.");
                }
                ++pos;
                PathSegment seg;
                seg.kind = PathSegment::Kind::kKey;
                seg.key = std::move(key);
                segments.push_back(std::move(seg));
            } else {
                std::size_t start = pos;
                while (pos < path.size() && path[pos] != ']') {
                    if (!std::isdigit(static_cast<unsigned char>(path[pos]))) {
                        throw InvalidConfigurationError("JSON path array index must be a non-negative integer.");
                    }
                    ++pos;
                }
                if (pos == start || pos >= path.size()) {
                    throw InvalidConfigurationError("JSON path has invalid array index.");
                }
                std::size_t idx = 0;
                const auto sv = path.substr(start, pos - start);
                const auto [ptr, ec] = std::from_chars(sv.data(), sv.data() + sv.size(), idx);
                if (ec != std::errc{} || ptr != sv.data() + sv.size()) {
                    throw InvalidConfigurationError("JSON path array index overflow.");
                }
                ++pos;  // consume ']'
                PathSegment seg;
                seg.kind = PathSegment::Kind::kIndex;
                seg.index = idx;
                segments.push_back(std::move(seg));
            }
        } else {
            // Bare relative key at start (e.g. "address.city")
            std::size_t start = pos;
            while (pos < path.size() && path[pos] != '.' && path[pos] != '[') {
                ++pos;
            }
            PathSegment seg;
            seg.kind = PathSegment::Kind::kKey;
            seg.key.assign(path.substr(start, pos - start));
            segments.push_back(std::move(seg));
        }
    }
    return segments;
}

// ---------------------------------------------------------------------------
// Lazy byte-skipping JSON scanner (subset of JSONPath)
// Skips irrelevant keys/values in raw JSON text without allocating a full DOM.
// ---------------------------------------------------------------------------

void skip_ws(std::string_view s, std::size_t& p) noexcept {
    while (p < s.size() && (s[p] == ' ' || s[p] == '\t' || s[p] == '\r' || s[p] == '\n')) {
        ++p;
    }
}

bool parse_json_string(std::string_view s, std::size_t& p, std::string& out) {
    if (p >= s.size() || s[p] != '"') {
        return false;
    }
    ++p;
    out.clear();
    while (p < s.size()) {
        const char ch = s[p++];
        if (ch == '"') {
            return true;
        }
        if (ch == '\\') {
            if (p >= s.size()) return false;
            const char esc = s[p++];
            switch (esc) {
                case '"':  out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/':  out.push_back('/'); break;
                case 'b':  out.push_back('\b'); break;
                case 'f':  out.push_back('\f'); break;
                case 'n':  out.push_back('\n'); break;
                case 'r':  out.push_back('\r'); break;
                case 't':  out.push_back('\t'); break;
                case 'u': {
                    if (p + 4 > s.size()) return false;
                    unsigned int cp = 0;
                    for (int i = 0; i < 4; ++i) {
                        const char h = s[p++];
                        cp <<= 4U;
                        if (h >= '0' && h <= '9') cp |= static_cast<unsigned int>(h - '0');
                        else if (h >= 'a' && h <= 'f') cp |= static_cast<unsigned int>(h - 'a' + 10);
                        else if (h >= 'A' && h <= 'F') cp |= static_cast<unsigned int>(h - 'A' + 10);
                        else return false;
                    }
                    if (cp < 0x80U) {
                        out.push_back(static_cast<char>(cp));
                    } else if (cp < 0x800U) {
                        out.push_back(static_cast<char>(0xC0U | (cp >> 6U)));
                        out.push_back(static_cast<char>(0x80U | (cp & 0x3FU)));
                    } else {
                        out.push_back(static_cast<char>(0xE0U | (cp >> 12U)));
                        out.push_back(static_cast<char>(0x80U | ((cp >> 6U) & 0x3FU)));
                        out.push_back(static_cast<char>(0x80U | (cp & 0x3FU)));
                    }
                    break;
                }
                default:
                    return false;
            }
        } else {
            out.push_back(ch);
        }
    }
    return false;
}

bool skip_json_string(std::string_view s, std::size_t& p) noexcept {
    if (p >= s.size() || s[p] != '"') {
        return false;
    }
    ++p;
    while (p < s.size()) {
        const char ch = s[p++];
        if (ch == '"') return true;
        if (ch == '\\') {
            if (p >= s.size()) return false;
            ++p;
        }
    }
    return false;
}

bool skip_json_value(std::string_view s, std::size_t& p) noexcept {
    skip_ws(s, p);
    if (p >= s.size()) return false;
    const char ch = s[p];
    if (ch == '"') {
        return skip_json_string(s, p);
    }
    if (ch == '{' || ch == '[') {
        const char open = ch;
        const char close = (open == '{') ? '}' : ']';
        int depth = 0;
        while (p < s.size()) {
            const char c = s[p];
            if (c == '"') {
                if (!skip_json_string(s, p)) return false;
                continue;
            }
            if (c == open) {
                ++depth;
            } else if (c == close) {
                --depth;
                if (depth == 0) {
                    ++p;
                    return true;
                }
            }
            ++p;
        }
        return false;
    }
    if (s.compare(p, 4, "true") == 0) { p += 4; return true; }
    if (s.compare(p, 5, "false") == 0) { p += 5; return true; }
    if (s.compare(p, 4, "null") == 0) { p += 4; return true; }
    // Number
    std::size_t start = p;
    while (p < s.size()) {
        const char c = s[p];
        if ((c >= '0' && c <= '9') || c == '-' || c == '+' || c == '.' || c == 'e' || c == 'E') {
            ++p;
        } else {
            break;
        }
    }
    return p > start;
}

std::optional<Value> parse_json_value(std::string_view s, std::size_t& p, std::size_t depth = 0) {
    if (depth > kMaxValueNestingDepth) {
        return std::nullopt;
    }
    skip_ws(s, p);
    if (p >= s.size()) return std::nullopt;
    const char ch = s[p];
    if (ch == '"') {
        std::string str;
        if (!parse_json_string(s, p, str)) return std::nullopt;
        return Value(std::move(str));
    }
    if (s.compare(p, 4, "true") == 0) {
        p += 4;
        return Value(true);
    }
    if (s.compare(p, 5, "false") == 0) {
        p += 5;
        return Value(false);
    }
    if (s.compare(p, 4, "null") == 0) {
        p += 4;
        return Value(nullptr);
    }
    if (ch == '{') {
        ++p;
        ValueMap map;
        skip_ws(s, p);
        if (p < s.size() && s[p] == '}') {
            ++p;
            return Value(std::move(map));
        }
        while (p < s.size()) {
            skip_ws(s, p);
            std::string key;
            if (!parse_json_string(s, p, key)) return std::nullopt;
            skip_ws(s, p);
            if (p >= s.size() || s[p] != ':') return std::nullopt;
            ++p;
            auto val = parse_json_value(s, p, depth + 1);
            if (!val.has_value()) return std::nullopt;
            map.insert_or_assign(std::move(key), std::move(*val));
            skip_ws(s, p);
            if (p < s.size() && s[p] == ',') {
                ++p;
                continue;
            }
            if (p < s.size() && s[p] == '}') {
                ++p;
                return Value(std::move(map));
            }
            return std::nullopt;
        }
        return std::nullopt;
    }
    if (ch == '[') {
        ++p;
        ValueList list;
        skip_ws(s, p);
        if (p < s.size() && s[p] == ']') {
            ++p;
            return Value(std::move(list));
        }
        while (p < s.size()) {
            auto val = parse_json_value(s, p, depth + 1);
            if (!val.has_value()) return std::nullopt;
            list.push_back(std::move(*val));
            skip_ws(s, p);
            if (p < s.size() && s[p] == ',') {
                ++p;
                continue;
            }
            if (p < s.size() && s[p] == ']') {
                ++p;
                return Value(std::move(list));
            }
            return std::nullopt;
        }
        return std::nullopt;
    }
    // Number
    std::size_t start = p;
    bool is_float = false;
    while (p < s.size()) {
        const char c = s[p];
        if (c == '.' || c == 'e' || c == 'E') {
            is_float = true;
            ++p;
        } else if ((c >= '0' && c <= '9') || c == '-' || c == '+') {
            ++p;
        } else {
            break;
        }
    }
    if (p == start) return std::nullopt;
    const auto num_sv = s.substr(start, p - start);
    if (!is_float) {
        std::int64_t iv = 0;
        const auto [ptr, ec] = std::from_chars(num_sv.data(), num_sv.data() + num_sv.size(), iv);
        if (ec == std::errc{} && ptr == num_sv.data() + num_sv.size()) {
            return Value(iv);
        }
        if (!num_sv.empty() && num_sv[0] != '-') {
            std::uint64_t uv = 0;
            const auto [uptr, uec] = std::from_chars(num_sv.data(), num_sv.data() + num_sv.size(), uv);
            if (uec == std::errc{} && uptr == num_sv.data() + num_sv.size()) {
                return Value(uv);
            }
        }
    }
    std::string num_str(num_sv);
    char* end_ptr = nullptr;
    const double dv = std::strtod(num_str.c_str(), &end_ptr);
    if (end_ptr == num_str.c_str() + num_str.size() && std::isfinite(dv)) {
        return Value(dv);
    }
    return std::nullopt;
}

std::optional<Value> scan_json_string_path(
    std::string_view s,
    std::size_t& p,
    const std::vector<PathSegment>& segments,
    std::size_t seg_idx) {
    if (seg_idx >= segments.size()) {
        return parse_json_value(s, p);
    }
    skip_ws(s, p);
    if (p >= s.size()) return std::nullopt;

    const auto& seg = segments[seg_idx];
    if (seg.kind == PathSegment::Kind::kKey) {
        if (s[p] != '{') return std::nullopt;
        ++p;
        skip_ws(s, p);
        if (p < s.size() && s[p] == '}') return std::nullopt;

        std::string key_buf;
        while (p < s.size()) {
            skip_ws(s, p);
            if (!parse_json_string(s, p, key_buf)) return std::nullopt;
            skip_ws(s, p);
            if (p >= s.size() || s[p] != ':') return std::nullopt;
            ++p;
            skip_ws(s, p);
            if (key_buf == seg.key) {
                return scan_json_string_path(s, p, segments, seg_idx + 1);
            }
            if (!skip_json_value(s, p)) return std::nullopt;
            skip_ws(s, p);
            if (p < s.size() && s[p] == ',') {
                ++p;
                continue;
            }
            break;
        }
        return std::nullopt;
    } else {
        if (s[p] != '[') return std::nullopt;
        ++p;
        skip_ws(s, p);
        if (p < s.size() && s[p] == ']') return std::nullopt;

        std::size_t current_idx = 0;
        while (p < s.size()) {
            skip_ws(s, p);
            if (current_idx == seg.index) {
                return scan_json_string_path(s, p, segments, seg_idx + 1);
            }
            if (!skip_json_value(s, p)) return std::nullopt;
            ++current_idx;
            skip_ws(s, p);
            if (p < s.size() && s[p] == ',') {
                ++p;
                continue;
            }
            break;
        }
        return std::nullopt;
    }
}

bool is_integer_value(const Value& v) noexcept {
    return v.is_int64() || v.is_uint64();
}

int compare_integers(const Value& a, const Value& b) noexcept {
    if (a.is_int64() && b.is_int64()) {
        const auto av = std::get<std::int64_t>(a.data);
        const auto bv = std::get<std::int64_t>(b.data);
        return av == bv ? 0 : (av < bv ? -1 : 1);
    }
    if (a.is_uint64() && b.is_uint64()) {
        const auto av = std::get<std::uint64_t>(a.data);
        const auto bv = std::get<std::uint64_t>(b.data);
        return av == bv ? 0 : (av < bv ? -1 : 1);
    }
    if (a.is_int64() && b.is_uint64()) {
        const auto av = std::get<std::int64_t>(a.data);
        const auto bv = std::get<std::uint64_t>(b.data);
        if (av < 0) return -1;
        const auto au = static_cast<std::uint64_t>(av);
        return au == bv ? 0 : (au < bv ? -1 : 1);
    }
    // a.is_uint64() && b.is_int64()
    const auto av = std::get<std::uint64_t>(a.data);
    const auto bv = std::get<std::int64_t>(b.data);
    if (bv < 0) return 1;
    const auto bu = static_cast<std::uint64_t>(bv);
    return av == bu ? 0 : (av < bu ? -1 : 1);
}

bool strict_eq(const Value& actual, const Value& expected) noexcept {
    if (is_integer_value(actual) && is_integer_value(expected)) {
        return compare_integers(actual, expected) == 0;
    }
    if (actual.data.index() != expected.data.index()) {
        return false;
    }
    return actual == expected;
}

bool strict_range_match(const Value& actual,
                        const std::optional<Value>& minimum,
                        const std::optional<Value>& maximum,
                        bool include_min,
                        bool include_max) noexcept {
    if (actual.is_bool() || !(is_integer_value(actual) || actual.is_double() || actual.is_string())) {
        return false;
    }
    auto same_category = [](const Value& x, const Value& y) noexcept {
        if (is_integer_value(x) && is_integer_value(y)) return true;
        return x.data.index() == y.data.index();
    };
    auto cmp = [](const Value& x, const Value& y) noexcept -> int {
        if (is_integer_value(x) && is_integer_value(y)) {
            return compare_integers(x, y);
        }
        if (x.is_double()) {
            const double dx = std::get<double>(x.data);
            const double dy = std::get<double>(y.data);
            return dx == dy ? 0 : (dx < dy ? -1 : 1);
        }
        const auto& sx = std::get<std::string>(x.data);
        const auto& sy = std::get<std::string>(y.data);
        return sx == sy ? 0 : (sx < sy ? -1 : 1);
    };
    if (minimum.has_value()) {
        if (!same_category(actual, *minimum)) return false;
        const int c = cmp(actual, *minimum);
        if (c < 0 || (c == 0 && !include_min)) return false;
    }
    if (maximum.has_value()) {
        if (!same_category(actual, *maximum)) return false;
        const int c = cmp(actual, *maximum);
        if (c > 0 || (c == 0 && !include_max)) return false;
    }
    return true;
}

}  // namespace

// ---------------------------------------------------------------------------
// 4.1 CompiledPlan & PlanCache
// ---------------------------------------------------------------------------

CompiledPlan::CompiledPlan(QueryInstruction root) : root_(std::move(root)) {}

bool CompiledPlan::evaluate(const Value& record) const {
    return evaluate_instruction(root_, record);
}

bool CompiledPlan::evaluate_instruction(const QueryInstruction& inst, const Value& record) {
    switch (inst.op) {
        case QueryOpCode::kEq: {
            const auto actual = extract_record_field(record, inst.field);
            return actual.has_value() && strict_eq(*actual, inst.target_value);
        }
        case QueryOpCode::kRange: {
            const auto actual = extract_record_field(record, inst.field);
            return actual.has_value() &&
                   strict_range_match(*actual, inst.min_value, inst.max_value,
                                      inst.include_min, inst.include_max);
        }
        case QueryOpCode::kExists: {
            const auto actual = extract_record_field(record, inst.field);
            return actual.has_value() == inst.exists_expected;
        }
        case QueryOpCode::kAnd: {
            for (const auto& child : inst.children) {
                if (!evaluate_instruction(child, record)) {
                    return false;
                }
            }
            return true;
        }
        case QueryOpCode::kOr: {
            for (const auto& child : inst.children) {
                if (evaluate_instruction(child, record)) {
                    return true;
                }
            }
            return false;
        }
        case QueryOpCode::kNot: {
            if (inst.children.empty()) {
                return false;
            }
            return !evaluate_instruction(inst.children.front(), record);
        }
    }
    return false;
}

PlanCache& PlanCache::instance() {
    static PlanCache singleton;
    return singleton;
}

std::shared_ptr<CompiledPlan> PlanCache::get_or_compile(
    std::size_t plan_hash,
    const std::function<CompiledPlan()>& compiler) {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        const auto it = cache_.find(plan_hash);
        if (it != cache_.end()) {
            return it->second;
        }
    }
    auto compiled = std::make_shared<CompiledPlan>(compiler());
    std::lock_guard<std::mutex> lock(mutex_);
    if (cache_.size() >= kMaxCachedPlans) {
        cache_.clear();
    }
    auto [it, inserted] = cache_.emplace(plan_hash, compiled);
    (void)inserted;
    return it->second;
}

void PlanCache::clear() noexcept {
    std::lock_guard<std::mutex> lock(mutex_);
    cache_.clear();
}

std::size_t PlanCache::size() const noexcept {
    std::lock_guard<std::mutex> lock(mutex_);
    return cache_.size();
}

// ---------------------------------------------------------------------------
// 4.2 SIMD Numeric Scan & Reductions
// ---------------------------------------------------------------------------

double simd_sum(const double* data, std::size_t n) noexcept {
    if (data == nullptr || n == 0U) {
        return 0.0;
    }
    std::size_t i = 0;
    double total = 0.0;

#if defined(__AVX2__)
    __m256d acc = _mm256_setzero_pd();
    for (; i + 4U <= n; i += 4U) {
        __m256d v = _mm256_loadu_pd(data + i);
        acc = _mm256_add_pd(acc, v);
    }
    alignas(32) double lanes[4];
    _mm256_store_pd(lanes, acc);
    total = lanes[0] + lanes[1] + lanes[2] + lanes[3];
#elif defined(__aarch64__) || defined(_M_ARM64)
    float64x2_t acc = vdupq_n_f64(0.0);
    for (; i + 2U <= n; i += 2U) {
        float64x2_t v = vld1q_f64(data + i);
        acc = vaddq_f64(acc, v);
    }
    total = vaddvq_f64(acc);
#else
    double s0 = 0.0, s1 = 0.0, s2 = 0.0, s3 = 0.0;
    for (; i + 4U <= n; i += 4U) {
        s0 += data[i];
        s1 += data[i + 1U];
        s2 += data[i + 2U];
        s3 += data[i + 3U];
    }
    total = (s0 + s1) + (s2 + s3);
#endif

    for (; i < n; ++i) {
        total += data[i];
    }
    return total;
}

double simd_min(const double* data, std::size_t n) noexcept {
    if (data == nullptr || n == 0U) {
        return 0.0;
    }
    std::size_t i = 0;
    double result = data[0];

#if defined(__AVX2__)
    if (n >= 4U) {
        __m256d vacc = _mm256_loadu_pd(data);
        i = 4U;
        for (; i + 4U <= n; i += 4U) {
            __m256d v = _mm256_loadu_pd(data + i);
            vacc = _mm256_min_pd(vacc, v);
        }
        alignas(32) double lanes[4];
        _mm256_store_pd(lanes, vacc);
        result = std::min({lanes[0], lanes[1], lanes[2], lanes[3]});
    }
#elif defined(__aarch64__) || defined(_M_ARM64)
    if (n >= 2U) {
        float64x2_t vacc = vld1q_f64(data);
        i = 2U;
        for (; i + 2U <= n; i += 2U) {
            float64x2_t v = vld1q_f64(data + i);
            vacc = vminq_f64(vacc, v);
        }
        result = vminvq_f64(vacc);
    }
#else
    if (n >= 4U) {
        double m0 = data[0], m1 = data[1], m2 = data[2], m3 = data[3];
        i = 4U;
        for (; i + 4U <= n; i += 4U) {
            m0 = std::min(m0, data[i]);
            m1 = std::min(m1, data[i + 1U]);
            m2 = std::min(m2, data[i + 2U]);
            m3 = std::min(m3, data[i + 3U]);
        }
        result = std::min({m0, m1, m2, m3});
    }
#endif

    for (; i < n; ++i) {
        result = std::min(result, data[i]);
    }
    return result;
}

double simd_max(const double* data, std::size_t n) noexcept {
    if (data == nullptr || n == 0U) {
        return 0.0;
    }
    std::size_t i = 0;
    double result = data[0];

#if defined(__AVX2__)
    if (n >= 4U) {
        __m256d vacc = _mm256_loadu_pd(data);
        i = 4U;
        for (; i + 4U <= n; i += 4U) {
            __m256d v = _mm256_loadu_pd(data + i);
            vacc = _mm256_max_pd(vacc, v);
        }
        alignas(32) double lanes[4];
        _mm256_store_pd(lanes, vacc);
        result = std::max({lanes[0], lanes[1], lanes[2], lanes[3]});
    }
#elif defined(__aarch64__) || defined(_M_ARM64)
    if (n >= 2U) {
        float64x2_t vacc = vld1q_f64(data);
        i = 2U;
        for (; i + 2U <= n; i += 2U) {
            float64x2_t v = vld1q_f64(data + i);
            vacc = vmaxq_f64(vacc, v);
        }
        result = vmaxvq_f64(vacc);
    }
#else
    if (n >= 4U) {
        double m0 = data[0], m1 = data[1], m2 = data[2], m3 = data[3];
        i = 4U;
        for (; i + 4U <= n; i += 4U) {
            m0 = std::max(m0, data[i]);
            m1 = std::max(m1, data[i + 1U]);
            m2 = std::max(m2, data[i + 2U]);
            m3 = std::max(m3, data[i + 3U]);
        }
        result = std::max({m0, m1, m2, m3});
    }
#endif

    for (; i < n; ++i) {
        result = std::max(result, data[i]);
    }
    return result;
}

SimdNumericStats simd_aggregate(const double* data, std::size_t n) noexcept {
    SimdNumericStats stats;
    stats.count = n;
    if (data == nullptr || n == 0U) {
        return stats;
    }
    stats.sum = simd_sum(data, n);
    stats.min = simd_min(data, n);
    stats.max = simd_max(data, n);
    stats.avg = stats.sum / static_cast<double>(n);
    return stats;
}

std::vector<std::size_t> simd_filter_range(
    const double* data,
    std::size_t n,
    double min_val,
    double max_val,
    bool include_min,
    bool include_max) {
    std::vector<std::size_t> matches;
    if (data == nullptr || n == 0U) {
        return matches;
    }
    std::size_t i = 0;

#if defined(__AVX2__)
    const __m256d vmin = _mm256_set1_pd(min_val);
    const __m256d vmax = _mm256_set1_pd(max_val);
    for (; i + 4U <= n; i += 4U) {
        const __m256d v = _mm256_loadu_pd(data + i);
        const __m256d ge_mask = include_min ? _mm256_cmp_pd(v, vmin, _CMP_GE_OQ)
                                            : _mm256_cmp_pd(v, vmin, _CMP_GT_OQ);
        const __m256d le_mask = include_max ? _mm256_cmp_pd(v, vmax, _CMP_LE_OQ)
                                            : _mm256_cmp_pd(v, vmax, _CMP_LT_OQ);
        const int bits = _mm256_movemask_pd(_mm256_and_pd(ge_mask, le_mask));
        for (int k = 0; k < 4; ++k) {
            if ((bits & (1 << k)) != 0) {
                matches.push_back(i + static_cast<std::size_t>(k));
            }
        }
    }
#endif

    for (; i < n; ++i) {
        const double val = data[i];
        const bool ok_min = include_min ? (val >= min_val) : (val > min_val);
        const bool ok_max = include_max ? (val <= max_val) : (val < max_val);
        if (ok_min && ok_max) {
            matches.push_back(i);
        }
    }
    return matches;
}

// ---------------------------------------------------------------------------
// 4.4 JSON Path & Column Helpers
// ---------------------------------------------------------------------------

std::optional<std::size_t> parse_column_index(const std::string& col) noexcept {
    if (col.empty()) {
        return std::nullopt;
    }
    std::size_t prefix_len = 0;
    const auto lower_starts_with = [&](std::string_view pfx) -> bool {
        if (col.size() <= pfx.size()) return false;
        for (std::size_t i = 0; i < pfx.size(); ++i) {
            if (std::tolower(static_cast<unsigned char>(col[i])) != pfx[i]) {
                return false;
            }
        }
        return true;
    };
    if (lower_starts_with("column")) {
        prefix_len = 6U;
    } else if (lower_starts_with("col")) {
        prefix_len = 3U;
    } else if (lower_starts_with("c")) {
        prefix_len = 1U;
    } else {
        return std::nullopt;
    }
    for (std::size_t i = prefix_len; i < col.size(); ++i) {
        if (!std::isdigit(static_cast<unsigned char>(col[i]))) {
            return std::nullopt;
        }
    }
    std::size_t one_based = 0;
    const auto sv = std::string_view(col).substr(prefix_len);
    const auto [ptr, ec] = std::from_chars(sv.data(), sv.data() + sv.size(), one_based);
    if (ec != std::errc{} || ptr != sv.data() + sv.size() || one_based == 0U) {
        return std::nullopt;
    }
    return one_based - 1U;
}

std::string make_json_path_field(const std::string& col, const std::string& json_path) {
    // Canonical prefix understood across storage, secondary_index, WAL, snapshot:
    // "@jp:<col>:<json_path>"
    return "@jp:" + col + ":" + json_path;
}

bool is_json_path_field(const std::string& field) noexcept {
    return field.rfind("@jp:", 0) == 0 || (!field.empty() && field[0] == '$');
}

bool parse_json_path_field(const std::string& field,
                           std::string& col_out,
                           std::string& path_out) {
    if (field.rfind("@jp:", 0) == 0) {
        const auto second_colon = field.find(':', 4U);
        if (second_colon == std::string::npos) {
            return false;
        }
        col_out = field.substr(4U, second_colon - 4U);
        path_out = field.substr(second_colon + 1U);
        return !path_out.empty();
    }
    if (!field.empty() && field[0] == '$') {
        col_out.clear();
        path_out = field;
        return true;
    }
    return false;
}

std::optional<Value> extract_json_path(const Value& root, const std::string& path) {
    const auto segments = parse_json_path_segments(path);
    const Value* current = &root;

    for (std::size_t i = 0; i < segments.size(); ++i) {
        if (current->is_string()) {
            // Byte-skipping lazy scan directly inside raw JSON string
            const auto& raw = std::get<std::string>(current->data);
            std::size_t pos = 0;
            return scan_json_string_path(raw, pos, segments, i);
        }
        const auto& seg = segments[i];
        if (seg.kind == PathSegment::Kind::kKey) {
            if (!current->is_map()) {
                return std::nullopt;
            }
            const auto& map = std::get<ValueMap>(current->data);
            const auto it = map.find(seg.key);
            if (it == map.end()) {
                return std::nullopt;
            }
            current = &it->second;
        } else {
            if (!current->is_list()) {
                return std::nullopt;
            }
            const auto& list = std::get<ValueList>(current->data);
            if (seg.index >= list.size()) {
                return std::nullopt;
            }
            current = &list[seg.index];
        }
    }
    return *current;
}

std::optional<Value> extract_record_field(const Value& record, const std::string& field) {
    if (field.empty()) {
        return std::nullopt;
    }
    if (is_json_path_field(field)) {
        std::string col;
        std::string path;
        if (!parse_json_path_field(field, col, path)) {
            return std::nullopt;
        }
        if (col.empty()) {
            return extract_json_path(record, path);
        }
        const auto col_val = extract_record_field(record, col);
        if (!col_val.has_value()) {
            return std::nullopt;
        }
        return extract_json_path(*col_val, path);
    }
    if (record.is_map()) {
        const auto& map = std::get<ValueMap>(record.data);
        const auto it = map.find(field);
        if (it == map.end()) {
            return std::nullopt;
        }
        return it->second;
    }
    if (record.is_list()) {
        const auto col_idx = parse_column_index(field);
        if (!col_idx.has_value()) {
            return std::nullopt;
        }
        const auto& list = std::get<ValueList>(record.data);
        if (*col_idx >= list.size()) {
            return std::nullopt;
        }
        return list[*col_idx];
    }
    return std::nullopt;
}

std::optional<double> value_to_finite_double(const Value& value) noexcept {
    if (value.is_int64()) {
        return static_cast<double>(std::get<std::int64_t>(value.data));
    }
    if (value.is_uint64()) {
        return static_cast<double>(std::get<std::uint64_t>(value.data));
    }
    if (value.is_double()) {
        const double d = std::get<double>(value.data);
        if (std::isfinite(d)) {
            return d;
        }
    }
    return std::nullopt;
}

}  // namespace kor
