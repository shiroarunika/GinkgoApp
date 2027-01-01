/*
 * _history_native.cpp — Native C++17 encrypted SQLite chat history engine for GinkgoApp.
 *
 * Features:
 *   - Dynamic SQLite3 C API (loads Python's bundled sqlite3.dll — zero extra binary size)
 *   - Dynamic OpenSSL EVP (loads Python's bundled libcrypto-1_1.dll / libcrypto-3.dll)
 *     implementing 100% Fernet-compatible AES-128-CBC + HMAC-SHA256 (hardware AES-NI)
 *   - Per-peer lazy RAM cache: initially loads 15 latest messages per peer
 *   - On-demand older pagination (`load_older`) & direct indexed Reply Jump (`load_until_msgid`)
 *   - Automatic RAM cache eviction: 20-minute idle TTL & 200 MB LRU cap (never evicts active peer)
 *   - Native C++ disk search (`search_disk`: exact & fuzzy UTF-8 without loading all rows into RAM)
 *   - Native C++ disk gallery (`gallery_disk`: indexed by msg_type without decrypting text rows)
 *   - Incremental WAL-mode SQLite writes (INSERT/UPDATE/DELETE per row, never overwrites .db)
 *   - Strict RAII memory & key hygiene (SecureZeroMemory on keys & plaintext scratch buffers)
 */
#define PY_SSIZE_T_CLEAN
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <Python.h>
#include "../security/vault_client.hpp"
#include <windows.h>
#include <wincrypt.h>

#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace {

// =========================================================================
#include "../security/fernet.hpp"

// 2. Dynamic SQLite3 C API Loader (uses Python's bundled sqlite3.dll)
// =========================================================================

struct sqlite3;
struct sqlite3_stmt;
using sqlite3_destructor_type = void (*)(void*);

static constexpr int kSQLITE_OK = 0;
static constexpr int kSQLITE_ROW = 100;
static constexpr int kSQLITE_DONE = 101;
static constexpr int kSQLITE_OPEN_READWRITE = 0x00000002;
static constexpr int kSQLITE_OPEN_CREATE = 0x00000004;
static constexpr int kSQLITE_OPEN_FULLMUTEX = 0x00010000;
static const sqlite3_destructor_type kSQLITE_TRANSIENT = reinterpret_cast<sqlite3_destructor_type>(-1);

struct SqliteApi {
    HMODULE dll = nullptr;
    int (*open_v2)(const char*, sqlite3**, int, const char*) = nullptr;
    int (*close_v2)(sqlite3*) = nullptr;
    int (*exec)(sqlite3*, const char*, void*, void*, char**) = nullptr;
    void (*free_fn)(void*) = nullptr;
    int (*prepare_v2)(sqlite3*, const char*, int, sqlite3_stmt**, const char**) = nullptr;
    int (*step)(sqlite3_stmt*) = nullptr;
    int (*finalize)(sqlite3_stmt*) = nullptr;
    int (*reset)(sqlite3_stmt*) = nullptr;
    int (*clear_bindings)(sqlite3_stmt*) = nullptr;
    int (*bind_text)(sqlite3_stmt*, int, const char*, int, sqlite3_destructor_type) = nullptr;
    int (*bind_blob)(sqlite3_stmt*, int, const void*, int, sqlite3_destructor_type) = nullptr;
    int (*bind_int64)(sqlite3_stmt*, int, int64_t) = nullptr;
    int (*bind_double)(sqlite3_stmt*, int, double) = nullptr;
    int (*bind_null)(sqlite3_stmt*, int) = nullptr;
    int64_t (*column_int64)(sqlite3_stmt*, int) = nullptr;
    double (*column_double)(sqlite3_stmt*, int) = nullptr;
    const unsigned char* (*column_text)(sqlite3_stmt*, int) = nullptr;
    const void* (*column_blob)(sqlite3_stmt*, int) = nullptr;
    int (*column_bytes)(sqlite3_stmt*, int) = nullptr;
    int (*changes)(sqlite3*) = nullptr;
    const char* (*errmsg)(sqlite3*) = nullptr;

    std::once_flag once;
    bool ok = false;

    bool ensure_loaded() {
        std::call_once(once, [this]() {
            static const wchar_t* kNames[] = { L"sqlite3.dll" };
            dll = load_python_or_system_dll(kNames, 1);
            if (!dll) return;
            auto sym = [this](const char* name) -> void* {
                return reinterpret_cast<void*>(GetProcAddress(dll, name));
            };
            open_v2 = reinterpret_cast<decltype(open_v2)>(sym("sqlite3_open_v2"));
            close_v2 = reinterpret_cast<decltype(close_v2)>(sym("sqlite3_close_v2"));
            exec = reinterpret_cast<decltype(exec)>(sym("sqlite3_exec"));
            free_fn = reinterpret_cast<decltype(free_fn)>(sym("sqlite3_free"));
            prepare_v2 = reinterpret_cast<decltype(prepare_v2)>(sym("sqlite3_prepare_v2"));
            step = reinterpret_cast<decltype(step)>(sym("sqlite3_step"));
            finalize = reinterpret_cast<decltype(finalize)>(sym("sqlite3_finalize"));
            reset = reinterpret_cast<decltype(reset)>(sym("sqlite3_reset"));
            clear_bindings = reinterpret_cast<decltype(clear_bindings)>(sym("sqlite3_clear_bindings"));
            bind_text = reinterpret_cast<decltype(bind_text)>(sym("sqlite3_bind_text"));
            bind_blob = reinterpret_cast<decltype(bind_blob)>(sym("sqlite3_bind_blob"));
            bind_int64 = reinterpret_cast<decltype(bind_int64)>(sym("sqlite3_bind_int64"));
            bind_double = reinterpret_cast<decltype(bind_double)>(sym("sqlite3_bind_double"));
            bind_null = reinterpret_cast<decltype(bind_null)>(sym("sqlite3_bind_null"));
            column_int64 = reinterpret_cast<decltype(column_int64)>(sym("sqlite3_column_int64"));
            column_double = reinterpret_cast<decltype(column_double)>(sym("sqlite3_column_double"));
            column_text = reinterpret_cast<decltype(column_text)>(sym("sqlite3_column_text"));
            column_blob = reinterpret_cast<decltype(column_blob)>(sym("sqlite3_column_blob"));
            column_bytes = reinterpret_cast<decltype(column_bytes)>(sym("sqlite3_column_bytes"));
            changes = reinterpret_cast<decltype(changes)>(sym("sqlite3_changes"));
            errmsg = reinterpret_cast<decltype(errmsg)>(sym("sqlite3_errmsg"));
            ok = open_v2 && close_v2 && exec && prepare_v2 && step && finalize &&
                 bind_text && bind_blob && bind_int64 && bind_double && bind_null &&
                 column_int64 && column_double && column_text && column_blob && column_bytes &&
                 changes && errmsg;
        });
        return ok;
    }
};

static SqliteApi g_sql;

struct StmtGuard {
    sqlite3_stmt* stmt = nullptr;
    StmtGuard() = default;
    StmtGuard(const StmtGuard&) = delete;
    StmtGuard& operator=(const StmtGuard&) = delete;
    ~StmtGuard() { if (stmt && g_sql.finalize) g_sql.finalize(stmt); }
};

// =========================================================================
// 3. Fast UTF-8 Exact & Fuzzy Matcher + JSON Searchable Text Extractor
// =========================================================================

inline uint32_t next_utf8(std::string_view s, size_t& i) noexcept {
    uint8_t c0 = static_cast<uint8_t>(s[i++]);
    if (c0 < 0x80u) return c0;
    if ((c0 & 0xE0u) == 0xC0u && i < s.size()) {
        uint8_t c1 = static_cast<uint8_t>(s[i]);
        if ((c1 & 0xC0u) == 0x80u) { i++; return ((uint32_t)(c0 & 0x1Fu) << 6) | (uint32_t)(c1 & 0x3Fu); }
    } else if ((c0 & 0xF0u) == 0xE0u && i + 1 < s.size()) {
        uint8_t c1 = static_cast<uint8_t>(s[i]), c2 = static_cast<uint8_t>(s[i + 1]);
        if ((c1 & 0xC0u) == 0x80u && (c2 & 0xC0u) == 0x80u) {
            i += 2;
            return ((uint32_t)(c0 & 0x0Fu) << 12) | ((uint32_t)(c1 & 0x3Fu) << 6) | (uint32_t)(c2 & 0x3Fu);
        }
    } else if ((c0 & 0xF8u) == 0xF0u && i + 2 < s.size()) {
        uint8_t c1 = static_cast<uint8_t>(s[i]), c2 = static_cast<uint8_t>(s[i + 1]), c3 = static_cast<uint8_t>(s[i + 2]);
        if ((c1 & 0xC0u) == 0x80u && (c2 & 0xC0u) == 0x80u && (c3 & 0xC0u) == 0x80u) {
            i += 3;
            return ((uint32_t)(c0 & 0x07u) << 18) | ((uint32_t)(c1 & 0x3Fu) << 12) |
                   ((uint32_t)(c2 & 0x3Fu) << 6) | (uint32_t)(c3 & 0x3Fu);
        }
    }
    return 0xFFFDu;
}

inline uint32_t to_lower_cp(uint32_t cp) noexcept {
    if (cp >= 'A' && cp <= 'Z') return cp + 32u;
    if ((cp >= 0xC0u && cp <= 0xD6u) || (cp >= 0xD8u && cp <= 0xDEu)) return cp + 32u;
    if (cp >= 0x410u && cp <= 0x42Fu) return cp + 32u;
    return cp;
}

inline bool is_word_cp(uint32_t cp) noexcept {
    if (cp == '_') return true;
    if ((cp >= '0' && cp <= '9') || (cp >= 'A' && cp <= 'Z') || (cp >= 'a' && cp <= 'z')) return true;
    if (cp < 0x80u) return false;
    if (cp == 0xA0u || (cp >= 0x2000u && cp <= 0x206Fu) || (cp >= 0x3000u && cp <= 0x303Fu)) return false;
    return true;
}

inline bool is_space_cp(uint32_t cp) noexcept {
    return cp == ' ' || cp == '\t' || cp == '\n' || cp == '\r' || cp == '\v' || cp == '\f' || cp == 0xA0u;
}

static std::u32string decode_lower(std::string_view s) {
    std::u32string out;
    out.reserve(s.size());
    size_t i = 0;
    while (i < s.size()) out.push_back(static_cast<char32_t>(to_lower_cp(next_utf8(s, i))));
    return out;
}

static std::u32string trim_u32(const std::u32string& s) {
    size_t b = 0, e = s.size();
    while (b < e && is_space_cp(static_cast<uint32_t>(s[b]))) b++;
    while (e > b && is_space_cp(static_cast<uint32_t>(s[e - 1]))) e--;
    return s.substr(b, e - b);
}

static std::vector<std::u32string_view> extract_words(std::u32string_view s) {
    std::vector<std::u32string_view> words;
    size_t i = 0, n = s.size();
    while (i < n) {
        while (i < n && !is_word_cp(static_cast<uint32_t>(s[i]))) i++;
        size_t start = i;
        while (i < n && is_word_cp(static_cast<uint32_t>(s[i]))) i++;
        if (i > start) words.emplace_back(s.substr(start, i - start));
    }
    return words;
}

static bool levenshtein_within(std::u32string_view a, std::u32string_view b, int max_dist,
                               std::vector<int>& prev, std::vector<int>& curr) noexcept {
    const int la = (int)a.size(), lb = (int)b.size();
    if (std::abs(la - lb) > max_dist) return false;
    if (a == b) return true;
    prev.resize((size_t)(lb + 1));
    curr.resize((size_t)(lb + 1));
    for (int j = 0; j <= lb; ++j) prev[(size_t)j] = j;
    for (int i = 1; i <= la; ++i) {
        curr[0] = i;
        int row_min = i;
        char32_t ca = a[(size_t)(i - 1)];
        for (int j = 1; j <= lb; ++j) {
            int cost = (ca == b[(size_t)(j - 1)]) ? 0 : 1;
            int v = std::min({prev[(size_t)j] + 1, curr[(size_t)(j - 1)] + 1, prev[(size_t)(j - 1)] + cost});
            curr[(size_t)j] = v;
            if (v < row_min) row_min = v;
        }
        if (row_min > max_dist) return false;
        std::swap(prev, curr);
    }
    return prev[(size_t)lb] <= max_dist;
}

static size_t ro_matches(std::u32string_view a, std::u32string_view b, int depth = 0) noexcept {
    if (a.empty() || b.empty() || depth > 24) return 0;
    size_t best_len = 0, best_i = 0, best_j = 0;
    for (size_t i = 0; i < a.size(); ++i) {
        if (a.size() - i <= best_len) break;
        for (size_t j = 0; j < b.size(); ++j) {
            if (b.size() - j <= best_len) break;
            if (a[i] != b[j]) continue;
            size_t k = 1;
            while (i + k < a.size() && j + k < b.size() && a[i + k] == b[j + k]) k++;
            if (k > best_len) { best_len = k; best_i = i; best_j = j; }
        }
    }
    if (best_len == 0) return 0;
    size_t total = best_len;
    if (best_i > 0 && best_j > 0) total += ro_matches(a.substr(0, best_i), b.substr(0, best_j), depth + 1);
    if (best_i + best_len < a.size() && best_j + best_len < b.size()) {
        total += ro_matches(a.substr(best_i + best_len), b.substr(best_j + best_len), depth + 1);
    }
    return total;
}

struct CompiledQuery {
    std::u32string q;
    std::vector<std::u32string_view> tokens;
    bool fuzzy = false;

    CompiledQuery(std::string_view raw_q, bool is_fuzzy) : fuzzy(is_fuzzy) {
        q = trim_u32(decode_lower(raw_q));
        if (fuzzy && !q.empty()) {
            tokens = extract_words(q);
            if (tokens.empty()) {
                size_t i = 0, n = q.size();
                while (i < n) {
                    while (i < n && is_space_cp((uint32_t)q[i])) i++;
                    size_t s = i;
                    while (i < n && !is_space_cp((uint32_t)q[i])) i++;
                    if (i > s) tokens.emplace_back(q.data() + s, i - s);
                }
            }
        }
    }

    bool match(std::string_view raw_text, std::vector<int>& prev, std::vector<int>& curr) const {
        if (q.empty() || raw_text.empty()) return false;
        std::u32string text = decode_lower(raw_text);
        if (text.empty()) return false;
        if (text.find(q) != std::u32string::npos) return true;
        if (!fuzzy || tokens.empty()) return false;
        auto words = extract_words(text);
        if (words.empty()) return false;
        for (std::u32string_view tok : tokens) {
            if (text.find(tok) != std::u32string::npos) continue;
            size_t n = tok.size();
            if (n <= 2) return false;
            int max_dist = (n <= 5) ? 1 : 2;
            bool ok = false;
            for (std::u32string_view w : words) {
                if (w.find(tok) != std::u32string_view::npos || levenshtein_within(tok, w, max_dist, prev, curr)) {
                    ok = true;
                    break;
                }
                if (n >= 4 && w.size() >= 4 && n <= 64 && w.size() <= 64) {
                    size_t tot = n + w.size();
                    if (2.0 * (double)std::min(n, w.size()) >= 0.72 * (double)tot &&
                        2.0 * (double)ro_matches(tok, w) >= 0.72 * (double)tot) {
                        ok = true;
                        break;
                    }
                }
            }
            if (!ok) return false;
        }
        return true;
    }
};

// Lightweight JSON string unescape & field extraction for searchable fields (content, caption, file_name, question, text)
static bool parse_json_string_at(std::string_view js, size_t& i, std::string& out) {
    if (i >= js.size() || js[i] != '"') return false;
    i++;
    out.clear();
    while (i < js.size()) {
        char c = js[i++];
        if (c == '"') return true;
        if (c == '\\' && i < js.size()) {
            char e = js[i++];
            switch (e) {
                case '"': case '\\': case '/': out.push_back(e); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                case 'u': {
                    if (i + 4 <= js.size()) {
                        uint32_t cp = 0;
                        for (int k = 0; k < 4; ++k) {
                            char h = js[i + k];
                            cp <<= 4;
                            if (h >= '0' && h <= '9') cp |= (uint32_t)(h - '0');
                            else if (h >= 'a' && h <= 'f') cp |= (uint32_t)(h - 'a' + 10);
                            else if (h >= 'A' && h <= 'F') cp |= (uint32_t)(h - 'A' + 10);
                        }
                        i += 4;
                        if (cp < 0x80) out.push_back((char)cp);
                        else if (cp < 0x800) {
                            out.push_back((char)(0xC0 | (cp >> 6)));
                            out.push_back((char)(0x80 | (cp & 0x3F)));
                        } else {
                            out.push_back((char)(0xE0 | (cp >> 12)));
                            out.push_back((char)(0x80 | ((cp >> 6) & 0x3F)));
                            out.push_back((char)(0x80 | (cp & 0x3F)));
                        }
                    }
                    break;
                }
                default: out.push_back(e); break;
            }
        } else {
            out.push_back(c);
        }
    }
    return false;
}

static std::string basename_utf8(std::string_view p) {
    size_t pos = p.find_last_of("/\\");
    return std::string(pos == std::string_view::npos ? p : p.substr(pos + 1));
}

// Extract searchable text matching Python's `_searchable_text(msg)` directly from decrypted JSON
static std::string extract_searchable_from_json(std::string_view js, std::string& out_type) {
    out_type.clear();
    std::string content, caption, file_name, question;
    std::vector<std::string> opt_texts;
    std::string key, val;
    size_t i = 0;
    int depth = 0;
    bool in_poll = false;
    int poll_depth = -1;

    while (i < js.size()) {
        char c = js[i];
        if (c == '{') { depth++; i++; continue; }
        if (c == '}') {
            if (in_poll && depth == poll_depth) { in_poll = false; poll_depth = -1; }
            depth--; i++; continue;
        }
        if (c == '"') {
            if (!parse_json_string_at(js, i, key)) break;
            while (i < js.size() && (js[i] == ' ' || js[i] == '\t' || js[i] == '\n' || js[i] == '\r')) i++;
            if (i < js.size() && js[i] == ':') {
                i++;
                while (i < js.size() && (js[i] == ' ' || js[i] == '\t' || js[i] == '\n' || js[i] == '\r')) i++;
                if (depth == 1 && key == "poll" && i < js.size() && js[i] == '{') {
                    in_poll = true;
                    poll_depth = depth + 1;
                    continue;
                }
                if (i < js.size() && js[i] == '"') {
                    if (!parse_json_string_at(js, i, val)) break;
                    if (depth == 1) {
                        if (key == "type") out_type = val;
                        else if (key == "content") content = val;
                        else if (key == "caption") caption = val;
                        else if (key == "file_name") file_name = val;
                    } else if (in_poll) {
                        if (key == "question") question = val;
                        else if (key == "text") opt_texts.push_back(val);
                    }
                }
            }
            continue;
        }
        i++;
    }

    if (out_type.empty()) out_type = "text";
    std::string out;
    auto add = [&](std::string_view s) {
        if (s.empty()) return;
        if (!out.empty()) out.push_back(' ');
        out.append(s);
    };
    if (out_type == "text") {
        add(content);
    } else if (out_type == "image") {
        add(caption);
        if (!content.empty()) add(basename_utf8(content));
    } else if (out_type == "file" || out_type == "folder") {
        if (!file_name.empty()) add(file_name);
        else if (!content.empty()) add(basename_utf8(content));
    } else if (out_type == "poll") {
        add(question);
        for (const auto& t : opt_texts) add(t);
    } else {
        add(content);
    }
    return out;
}

static void json_append_escaped(std::string& out, std::string_view s) {
    out.push_back('"');
    for (unsigned char c : s) {
        switch (c) {
            case '"':  out.append("\\\""); break;
            case '\\': out.append("\\\\"); break;
            case '\b': out.append("\\b"); break;
            case '\f': out.append("\\f"); break;
            case '\n': out.append("\\n"); break;
            case '\r': out.append("\\r"); break;
            case '\t': out.append("\\t"); break;
            default:
                if (c < 0x20u) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", (unsigned)c);
                    out.append(buf);
                } else {
                    out.push_back((char)c);
                }
                break;
        }
    }
    out.push_back('"');
}

// Extract top-level message metadata ("msg_id", "type", "epoch") from decrypted JSON
static void extract_msg_meta_from_json(std::string_view js, std::string& msg_id_out,
                                       std::string& msg_type_out, double& epoch_out, bool& has_epoch_out) {
    msg_id_out.clear();
    msg_type_out.clear();
    epoch_out = 0.0;
    has_epoch_out = false;
    std::string key, val;
    size_t i = 0;
    int depth = 0;
    while (i < js.size()) {
        char c = js[i];
        if (c == '{') { depth++; i++; continue; }
        if (c == '}') { depth--; i++; continue; }
        if (c == '"') {
            if (!parse_json_string_at(js, i, key)) break;
            while (i < js.size() && (js[i] == ' ' || js[i] == '\t' || js[i] == '\n' || js[i] == '\r')) i++;
            if (i < js.size() && js[i] == ':') {
                i++;
                while (i < js.size() && (js[i] == ' ' || js[i] == '\t' || js[i] == '\n' || js[i] == '\r')) i++;
                if (i < js.size() && js[i] == '"') {
                    if (!parse_json_string_at(js, i, val)) break;
                    if (depth == 1) {
                        if (key == "msg_id") msg_id_out = val;
                        else if (key == "type") msg_type_out = val;
                    }
                } else if (depth == 1 && key == "epoch" && i < js.size() &&
                           (js[i] == '-' || (js[i] >= '0' && js[i] <= '9'))) {
                    size_t start = i;
                    while (i < js.size() && (js[i] == '-' || js[i] == '+' || js[i] == '.' ||
                           js[i] == 'e' || js[i] == 'E' || (js[i] >= '0' && js[i] <= '9'))) i++;
                    std::string num(js.substr(start, i - start));
                    char* endp = nullptr;
                    double v = std::strtod(num.c_str(), &endp);
                    if (endp && endp != num.c_str() && std::isfinite(v) && v > 0.0) {
                        epoch_out = v;
                        has_epoch_out = true;
                    }
                }
            }
            continue;
        }
        i++;
    }
}

static bool extract_conv_meta_from_json(std::string_view js, std::string& target_out, std::string& stem_out) {
    target_out.clear();
    stem_out.clear();
    std::string key, val;
    size_t i = 0;
    int depth = 0;
    while (i < js.size()) {
        char c = js[i];
        if (c == '{') { depth++; i++; continue; }
        if (c == '}') { depth--; i++; continue; }
        if (c == '"') {
            if (!parse_json_string_at(js, i, key)) break;
            while (i < js.size() && (js[i] == ' ' || js[i] == '\t' || js[i] == '\n' || js[i] == '\r')) i++;
            if (i < js.size() && js[i] == ':') {
                i++;
                while (i < js.size() && (js[i] == ' ' || js[i] == '\t' || js[i] == '\n' || js[i] == '\r')) i++;
                if (i < js.size() && js[i] == '"') {
                    if (!parse_json_string_at(js, i, val)) break;
                    if (depth == 1) {
                        if (key == "t") target_out = val;
                        else if (key == "s") stem_out = val;
                    }
                }
            }
            continue;
        }
        i++;
    }
    return !target_out.empty();
}

static void extract_deleted_meta_from_json(std::string_view js, double& deleted_at_out, double& purge_after_out) {
    deleted_at_out = 0.0;
    purge_after_out = 0.0;
    std::string key, val;
    size_t i = 0;
    int depth = 0;
    while (i < js.size()) {
        char c = js[i];
        if (c == '{') { depth++; i++; continue; }
        if (c == '}') { depth--; i++; continue; }
        if (c == '"') {
            if (!parse_json_string_at(js, i, key)) break;
            while (i < js.size() && (js[i] == ' ' || js[i] == '\t' || js[i] == '\n' || js[i] == '\r')) i++;
            if (i < js.size() && js[i] == ':') {
                i++;
                while (i < js.size() && (js[i] == ' ' || js[i] == '\t' || js[i] == '\n' || js[i] == '\r')) i++;
                if (i < js.size() && js[i] == '"') {
                    if (!parse_json_string_at(js, i, val)) break;
                } else if (depth == 1 && (key == "deleted_at" || key == "purge_after") && i < js.size() &&
                           (js[i] == '-' || (js[i] >= '0' && js[i] <= '9'))) {
                    size_t start = i;
                    while (i < js.size() && (js[i] == '-' || js[i] == '+' || js[i] == '.' ||
                           js[i] == 'e' || js[i] == 'E' || (js[i] >= '0' && js[i] <= '9'))) i++;
                    std::string num(js.substr(start, i - start));
                    char* endp = nullptr;
                    double v = std::strtod(num.c_str(), &endp);
                    if (endp && endp != num.c_str() && std::isfinite(v) && v > 0.0) {
                        if (key == "deleted_at") deleted_at_out = v;
                        else purge_after_out = v;
                    }
                }
            }
            continue;
        }
        i++;
    }
}

static std::string replace_purge_after_in_json(const std::string& js, double new_purge) {
    char num_buf[64];
    std::snprintf(num_buf, sizeof(num_buf), "%.3f", new_purge);
    std::string_view sv(js);
    std::string key, val;
    size_t i = 0;
    int depth = 0;
    while (i < sv.size()) {
        char c = sv[i];
        if (c == '{') { depth++; i++; continue; }
        if (c == '}') { depth--; i++; continue; }
        if (c == '"') {
            if (!parse_json_string_at(sv, i, key)) break;
            while (i < sv.size() && (sv[i] == ' ' || sv[i] == '\t' || sv[i] == '\n' || sv[i] == '\r')) i++;
            if (i < sv.size() && sv[i] == ':') {
                i++;
                while (i < sv.size() && (sv[i] == ' ' || sv[i] == '\t' || sv[i] == '\n' || sv[i] == '\r')) i++;
                if (i < sv.size() && sv[i] == '"') {
                    if (!parse_json_string_at(sv, i, val)) break;
                } else if (depth == 1 && key == "purge_after" && i < sv.size() &&
                           (sv[i] == '-' || (sv[i] >= '0' && sv[i] <= '9'))) {
                    size_t start = i;
                    while (i < sv.size() && (sv[i] == '-' || sv[i] == '+' || sv[i] == '.' ||
                           sv[i] == 'e' || sv[i] == 'E' || (sv[i] >= '0' && sv[i] <= '9'))) i++;
                    std::string out;
                    out.reserve(js.size() + 16);
                    out.append(js, 0, start);
                    out.append(num_buf);
                    out.append(js, i, std::string::npos);
                    return out;
                }
            }
            continue;
        }
        i++;
    }
    size_t close_pos = js.rfind('}');
    if (close_pos == std::string::npos) return js;
    std::string out;
    out.reserve(js.size() + 32);
    out.append(js, 0, close_pos);
    out.append(",\"purge_after\":");
    out.append(num_buf);
    out.append(js, close_pos, std::string::npos);
    return out;
}

static double bucket_epoch_day(double epoch) noexcept {
    static constexpr double kDaySec = 86400.0;
    if (!std::isfinite(epoch) || epoch <= 0.0) return 0.0;
    return std::floor(epoch / kDaySec) * kDaySec;
}

// =========================================================================
// 3b. Native C++17 RFC 8259 JSON <-> PyObject Parser & Serializer
// =========================================================================

static void append_utf8_cp(std::string& out, uint32_t cp) {
    if (cp < 0x80u) {
        out.push_back((char)cp);
    } else if (cp < 0x800u) {
        out.push_back((char)(0xC0u | (cp >> 6)));
        out.push_back((char)(0x80u | (cp & 0x3Fu)));
    } else if (cp < 0x10000u) {
        out.push_back((char)(0xE0u | (cp >> 12)));
        out.push_back((char)(0x80u | ((cp >> 6) & 0x3Fu)));
        out.push_back((char)(0x80u | (cp & 0x3Fu)));
    } else if (cp <= 0x10FFFFu) {
        out.push_back((char)(0xF0u | (cp >> 18)));
        out.push_back((char)(0x80u | ((cp >> 12) & 0x3Fu)));
        out.push_back((char)(0x80u | ((cp >> 6) & 0x3Fu)));
        out.push_back((char)(0x80u | (cp & 0x3Fu)));
    } else {
        out.append("\xEF\xBF\xBD", 3);
    }
}

struct JsonToPyParser {
    const char* s;
    size_t n;
    size_t i = 0;

    JsonToPyParser(const char* data, size_t len) : s(data), n(len) {
        // Strip optional UTF-8 BOM
        if (n >= 3 && (uint8_t)s[0] == 0xEF && (uint8_t)s[1] == 0xBB && (uint8_t)s[2] == 0xBF) {
            i = 3;
        }
    }

    inline void skip_ws() noexcept {
        while (i < n && (s[i] == ' ' || s[i] == '\t' || s[i] == '\n' || s[i] == '\r')) ++i;
    }

    static inline int hex4(const char* p) noexcept {
        int v = 0;
        for (int k = 0; k < 4; ++k) {
            char c = p[k];
            v <<= 4;
            if (c >= '0' && c <= '9') v |= (c - '0');
            else if (c >= 'a' && c <= 'f') v |= (c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') v |= (c - 'A' + 10);
            else return -1;
        }
        return v;
    }

    PyObject* parse_string() {
        if (i >= n || s[i] != '"') return nullptr;
        ++i;
        size_t start = i;
        while (i < n && s[i] != '"' && s[i] != '\\') ++i;
        if (i < n && s[i] == '"') {
            PyObject* u = PyUnicode_DecodeUTF8(s + start, (Py_ssize_t)(i - start), "replace");
            ++i;
            return u;
        }
        std::string buf(s + start, i - start);
        while (i < n) {
            char c = s[i++];
            if (c == '"') {
                return PyUnicode_DecodeUTF8(buf.data(), (Py_ssize_t)buf.size(), "replace");
            }
            if (c == '\\') {
                if (i >= n) return nullptr;
                char e = s[i++];
                switch (e) {
                    case '"': case '\\': case '/': buf.push_back(e); break;
                    case 'b': buf.push_back('\b'); break;
                    case 'f': buf.push_back('\f'); break;
                    case 'n': buf.push_back('\n'); break;
                    case 'r': buf.push_back('\r'); break;
                    case 't': buf.push_back('\t'); break;
                    case 'u': {
                        if (i + 4 > n) return nullptr;
                        int hi = hex4(s + i);
                        if (hi < 0) return nullptr;
                        i += 4;
                        uint32_t cp = (uint32_t)hi;
                        if (cp >= 0xD800u && cp <= 0xDBFFu && i + 6 <= n && s[i] == '\\' && s[i + 1] == 'u') {
                            int lo = hex4(s + i + 2);
                            if (lo >= 0xDC00 && lo <= 0xDFFF) {
                                i += 6;
                                cp = 0x10000u + (((cp - 0xD800u) << 10) | ((uint32_t)lo - 0xDC00u));
                            }
                        }
                        append_utf8_cp(buf, cp);
                        break;
                    }
                    default: buf.push_back(e); break;
                }
            } else {
                buf.push_back(c);
            }
        }
        return nullptr;
    }

    PyObject* parse_number() {
        size_t start = i;
        bool is_float = false;
        if (i < n && s[i] == '-') ++i;
        while (i < n && s[i] >= '0' && s[i] <= '9') ++i;
        if (i < n && s[i] == '.') {
            is_float = true;
            ++i;
            while (i < n && s[i] >= '0' && s[i] <= '9') ++i;
        }
        if (i < n && (s[i] == 'e' || s[i] == 'E')) {
            is_float = true;
            ++i;
            if (i < n && (s[i] == '+' || s[i] == '-')) ++i;
            while (i < n && s[i] >= '0' && s[i] <= '9') ++i;
        }
        if (i == start) return nullptr;
        std::string tmp(s + start, i - start);
        if (!is_float) {
            char* endp = nullptr;
            errno = 0;
            long long v = std::strtoll(tmp.c_str(), &endp, 10);
            if (errno == 0 && endp == tmp.c_str() + tmp.size()) {
                return PyLong_FromLongLong(v);
            }
            return PyLong_FromString(tmp.c_str(), nullptr, 10);
        }
        char* endp = nullptr;
        double d = std::strtod(tmp.c_str(), &endp);
        if (endp != tmp.c_str() + tmp.size()) return nullptr;
        return PyFloat_FromDouble(d);
    }

    PyObject* parse_value(int depth = 0) {
        if (depth > 64) return nullptr;
        skip_ws();
        if (i >= n) return nullptr;
        char c = s[i];
        if (c == '"') return parse_string();
        if (c == '{') {
            ++i;
            PyObject* d = PyDict_New();
            if (!d) return nullptr;
            skip_ws();
            if (i < n && s[i] == '}') { ++i; return d; }
            while (i < n) {
                skip_ws();
                PyObject* k = parse_string();
                if (!k) { Py_DECREF(d); return nullptr; }
                skip_ws();
                if (i >= n || s[i] != ':') { Py_DECREF(k); Py_DECREF(d); return nullptr; }
                ++i;
                PyObject* v = parse_value(depth + 1);
                if (!v) { Py_DECREF(k); Py_DECREF(d); return nullptr; }
                int rc = PyDict_SetItem(d, k, v);
                Py_DECREF(k);
                Py_DECREF(v);
                if (rc < 0) { Py_DECREF(d); return nullptr; }
                skip_ws();
                if (i < n && s[i] == ',') { ++i; continue; }
                if (i < n && s[i] == '}') { ++i; return d; }
                Py_DECREF(d);
                return nullptr;
            }
            Py_DECREF(d);
            return nullptr;
        }
        if (c == '[') {
            ++i;
            PyObject* lst = PyList_New(0);
            if (!lst) return nullptr;
            skip_ws();
            if (i < n && s[i] == ']') { ++i; return lst; }
            while (i < n) {
                PyObject* v = parse_value(depth + 1);
                if (!v) { Py_DECREF(lst); return nullptr; }
                int rc = PyList_Append(lst, v);
                Py_DECREF(v);
                if (rc < 0) { Py_DECREF(lst); return nullptr; }
                skip_ws();
                if (i < n && s[i] == ',') { ++i; continue; }
                if (i < n && s[i] == ']') { ++i; return lst; }
                Py_DECREF(lst);
                return nullptr;
            }
            Py_DECREF(lst);
            return nullptr;
        }
        if (c == 't' && i + 4 <= n && std::memcmp(s + i, "true", 4) == 0) {
            i += 4; Py_INCREF(Py_True); return Py_True;
        }
        if (c == 'f' && i + 5 <= n && std::memcmp(s + i, "false", 5) == 0) {
            i += 5; Py_INCREF(Py_False); return Py_False;
        }
        if (c == 'n' && i + 4 <= n && std::memcmp(s + i, "null", 4) == 0) {
            i += 4; Py_INCREF(Py_None); return Py_None;
        }
        if (c == '-' || (c >= '0' && c <= '9')) return parse_number();
        return nullptr;
    }
};

// Parse JSON bytes into a Python dict (returns nullptr on invalid/non-dict without leaving PyErr set)
static PyObject* json_parse_dict(std::string_view js) {
    JsonToPyParser p(js.data(), js.size());
    PyObject* obj = p.parse_value(0);
    if (!obj) { PyErr_Clear(); return nullptr; }
    if (!PyDict_Check(obj)) { Py_DECREF(obj); return nullptr; }
    return obj;
}

static void json_escape_str(std::string_view sv, std::string& out) {
    out.push_back('"');
    for (unsigned char c : sv) {
        switch (c) {
            case '"':  out.append("\\\"", 2); break;
            case '\\': out.append("\\\\", 2); break;
            case '\b': out.append("\\b", 2); break;
            case '\f': out.append("\\f", 2); break;
            case '\n': out.append("\\n", 2); break;
            case '\r': out.append("\\r", 2); break;
            case '\t': out.append("\\t", 2); break;
            default:
                if (c < 0x20u) {
                    char buf[7];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", (unsigned)c);
                    out.append(buf, 6);
                } else {
                    out.push_back((char)c);
                }
                break;
        }
    }
    out.push_back('"');
}

static bool py_to_json(PyObject* obj, std::string& out, int depth = 0) {
    if (depth > 64) { PyErr_SetString(PyExc_ValueError, "JSON nesting too deep"); return false; }
    if (obj == Py_None) { out.append("null", 4); return true; }
    if (PyBool_Check(obj)) {
        if (obj == Py_True) out.append("true", 4);
        else out.append("false", 5);
        return true;
    }
    if (PyLong_Check(obj)) {
        int ov = 0;
        long long v = PyLong_AsLongLongAndOverflow(obj, &ov);
        if (ov == 0 && !(v == -1 && PyErr_Occurred())) {
            char buf[32];
            int n = std::snprintf(buf, sizeof(buf), "%lld", v);
            out.append(buf, (size_t)n);
            return true;
        }
        PyErr_Clear();
        PyObject* s = PyObject_Str(obj);
        if (!s) return false;
        Py_ssize_t len = 0;
        const char* p = PyUnicode_AsUTF8AndSize(s, &len);
        if (!p) { Py_DECREF(s); return false; }
        out.append(p, (size_t)len);
        Py_DECREF(s);
        return true;
    }
    if (PyFloat_Check(obj)) {
        double d = PyFloat_AS_DOUBLE(obj);
        if (!std::isfinite(d)) { out.append("null", 4); return true; }
        char* s = PyOS_double_to_string(d, 'r', 0, Py_DTSF_ADD_DOT_0, nullptr);
        if (!s) return false;
        out.append(s);
        PyMem_Free(s);
        return true;
    }
    if (PyUnicode_Check(obj)) {
        Py_ssize_t len = 0;
        const char* p = PyUnicode_AsUTF8AndSize(obj, &len);
        if (!p) return false;
        json_escape_str(std::string_view(p, (size_t)len), out);
        return true;
    }
    if (PyDict_Check(obj)) {
        out.push_back('{');
        PyObject *k = nullptr, *v = nullptr;
        Py_ssize_t pos = 0;
        bool first = true;
        while (PyDict_Next(obj, &pos, &k, &v)) {
            if (!first) out.push_back(',');
            first = false;
            if (PyUnicode_Check(k)) {
                Py_ssize_t kl = 0;
                const char* kp = PyUnicode_AsUTF8AndSize(k, &kl);
                if (!kp) return false;
                json_escape_str(std::string_view(kp, (size_t)kl), out);
            } else {
                PyObject* ks = PyObject_Str(k);
                if (!ks) return false;
                Py_ssize_t kl = 0;
                const char* kp = PyUnicode_AsUTF8AndSize(ks, &kl);
                if (!kp) { Py_DECREF(ks); return false; }
                json_escape_str(std::string_view(kp, (size_t)kl), out);
                Py_DECREF(ks);
            }
            out.push_back(':');
            if (!py_to_json(v, out, depth + 1)) return false;
        }
        out.push_back('}');
        return true;
    }
    if (PyList_Check(obj) || PyTuple_Check(obj)) {
        out.push_back('[');
        Py_ssize_t n = PySequence_Fast_GET_SIZE(obj);
        for (Py_ssize_t i = 0; i < n; ++i) {
            if (i > 0) out.push_back(',');
            if (!py_to_json(PySequence_Fast_GET_ITEM(obj, i), out, depth + 1)) return false;
        }
        out.push_back(']');
        return true;
    }
    PyErr_SetString(PyExc_TypeError, "Object is not JSON serializable");
    return false;
}

static bool extract_msg_dict_meta(PyObject* msg_dict, std::string& msg_id, double& epoch,
                                  bool& has_epoch, std::string& msg_type, std::string& json_out) {
    msg_id.clear();
    epoch = 0.0;
    has_epoch = false;
    msg_type = "text";
    json_out.clear();
    if (!PyDict_Check(msg_dict)) {
        PyErr_SetString(PyExc_TypeError, "message must be a dict");
        return false;
    }
    if (PyObject* mid = PyDict_GetItemString(msg_dict, "msg_id")) {
        if (mid != Py_None && PyObject_IsTrue(mid) == 1) {
            if (PyUnicode_Check(mid)) {
                Py_ssize_t l = 0;
                const char* p = PyUnicode_AsUTF8AndSize(mid, &l);
                if (p) msg_id.assign(p, (size_t)l);
            } else {
                PyObject* s = PyObject_Str(mid);
                if (s) {
                    Py_ssize_t l = 0;
                    const char* p = PyUnicode_AsUTF8AndSize(s, &l);
                    if (p) msg_id.assign(p, (size_t)l);
                    Py_DECREF(s);
                }
            }
        }
    }
    if (PyObject* ep = PyDict_GetItemString(msg_dict, "epoch")) {
        if ((PyFloat_Check(ep) || PyLong_Check(ep)) && !PyBool_Check(ep)) {
            double v = PyFloat_AsDouble(ep);
            if (!PyErr_Occurred() && v > 0.0) {
                epoch = v;
                has_epoch = true;
            } else {
                PyErr_Clear();
            }
        }
    }
    if (PyObject* mt = PyDict_GetItemString(msg_dict, "type")) {
        if (mt != Py_None && PyObject_IsTrue(mt) == 1) {
            if (PyUnicode_Check(mt)) {
                Py_ssize_t l = 0;
                const char* p = PyUnicode_AsUTF8AndSize(mt, &l);
                if (p && l > 0) msg_type.assign(p, (size_t)l);
            } else {
                PyObject* s = PyObject_Str(mt);
                if (s) {
                    Py_ssize_t l = 0;
                    const char* p = PyUnicode_AsUTF8AndSize(s, &l);
                    if (p && l > 0) msg_type.assign(p, (size_t)l);
                    Py_DECREF(s);
                }
            }
        }
    }
    json_out.reserve(256);
    return py_to_json(msg_dict, json_out, 0);
}

// =========================================================================
// 4. Encrypted SQLite + Protected Native RAM Cache Engine (15 initial, 5m TTL, 32MB LRU)
// =========================================================================

// Holds cached chat JSON encrypted in RAM via Windows CryptProtectMemory
// (CRYPTPROTECTMEMORY_SAME_PROCESS) with RAII SecureZeroMemory on destruction.
class ProtectedText {
    std::string buf_;
    size_t orig_len_ = 0;
    bool encrypted_ = false;
public:
    ProtectedText() = default;
    explicit ProtectedText(const std::string& plain) { set(plain); }
    ProtectedText(ProtectedText&& other) noexcept
        : buf_(std::move(other.buf_)), orig_len_(other.orig_len_), encrypted_(other.encrypted_) {
        other.orig_len_ = 0;
        other.encrypted_ = false;
    }
    ProtectedText& operator=(ProtectedText&& other) noexcept {
        if (this != &other) {
            clear();
            buf_ = std::move(other.buf_);
            orig_len_ = other.orig_len_;
            encrypted_ = other.encrypted_;
            other.orig_len_ = 0;
            other.encrypted_ = false;
        }
        return *this;
    }
    ProtectedText(const ProtectedText&) = delete;
    ProtectedText& operator=(const ProtectedText&) = delete;
    ~ProtectedText() { clear(); }

    void clear() noexcept {
        if (!buf_.empty()) {
            secure_zero(buf_.data(), buf_.size());
            buf_.clear();
        }
        orig_len_ = 0;
        encrypted_ = false;
    }

    bool set(const std::string& plain) {
        clear();
        if (plain.empty()) return true;
        orig_len_ = plain.size();
        constexpr size_t kBlock = 16; // CRYPTPROTECTMEMORY_BLOCK_SIZE
        size_t padded = ((orig_len_ + kBlock - 1) / kBlock) * kBlock;
        buf_.assign(padded, '\0');
        std::memcpy(buf_.data(), plain.data(), orig_len_);
        if (CryptProtectMemory(buf_.data(), static_cast<DWORD>(buf_.size()), CRYPTPROTECTMEMORY_SAME_PROCESS)) {
            encrypted_ = true;
            return true;
        }
        clear();
        return false;
    }

    bool decrypt_to(std::string& out) const {
        out.clear();
        if (orig_len_ == 0 || buf_.empty()) return true;
        if (!encrypted_) {
            out.assign(buf_.data(), orig_len_);
            return true;
        }
        std::string tmp = buf_;
        if (!CryptUnprotectMemory(tmp.data(), static_cast<DWORD>(tmp.size()), CRYPTPROTECTMEMORY_SAME_PROCESS)) {
            secure_zero(tmp.data(), tmp.size());
            return false;
        }
        out.assign(tmp.data(), orig_len_);
        secure_zero(tmp.data(), tmp.size());
        return true;
    }

    bool equals_plain(const std::string& plain) const {
        if (plain.size() != orig_len_) return false;
        if (orig_len_ == 0) return true;
        std::string dec;
        bool ok = decrypt_to(dec) && dec == plain;
        secure_zero(dec.data(), dec.size());
        return ok;
    }

    size_t mem_bytes() const noexcept { return buf_.capacity(); }
    bool is_encrypted() const noexcept { return encrypted_; }
};

struct CachedRow {
    int64_t seq = 0;
    std::string msg_id;
    std::string msg_type;
    double epoch = 0.0;
    ProtectedText json;

    CachedRow() = default;
    CachedRow(int64_t s, std::string mid, std::string mtype, double ep, const std::string& plain_json)
        : seq(s), msg_id(std::move(mid)), msg_type(std::move(mtype)), epoch(ep), json(plain_json) {}
    CachedRow(CachedRow&&) noexcept = default;
    CachedRow& operator=(CachedRow&&) noexcept = default;
    CachedRow(const CachedRow&) = delete;
    CachedRow& operator=(const CachedRow&) = delete;
    ~CachedRow() {
        if (!msg_id.empty()) secure_zero(msg_id.data(), msg_id.size());
        if (!msg_type.empty()) secure_zero(msg_type.data(), msg_type.size());
    }

    size_t mem_bytes() const noexcept {
        return sizeof(*this) + msg_id.capacity() + msg_type.capacity() + json.mem_bytes() + 32;
    }
};

struct PeerCache {
    std::deque<CachedRow> rows;      // ordered ascending by seq
    int64_t total_count = 0;         // exact total rows in SQLite + staged for this peer
    int64_t next_seq = 0;            // next monotonically increasing seq
    int64_t last_access_ms = 0;
    size_t est_bytes = 0;
    int dirty_ops = 0;               // >0 protects peer from eviction until flushed
};

static const char* kSchemaSql =
    "PRAGMA journal_mode=WAL;"
    "PRAGMA synchronous=NORMAL;"
    "PRAGMA temp_store=MEMORY;"
    "PRAGMA busy_timeout=15000;"
    "CREATE TABLE IF NOT EXISTS messages ("
    "  id        INTEGER PRIMARY KEY AUTOINCREMENT,"
    "  target_id TEXT NOT NULL,"
    "  stem      TEXT NOT NULL,"
    "  seq       INTEGER NOT NULL,"
    "  msg_id    TEXT,"
    "  epoch     REAL,"
    "  msg_type  TEXT DEFAULT '',"
    "  payload   BLOB NOT NULL"
    ");"
    "CREATE TABLE IF NOT EXISTS conversations ("
    "  target_hash TEXT PRIMARY KEY,"
    "  meta        BLOB NOT NULL"
    ");"
    "CREATE TABLE IF NOT EXISTS deleted_messages ("
    "  id          INTEGER PRIMARY KEY AUTOINCREMENT,"
    "  target_id   TEXT NOT NULL,"
    "  stem        TEXT NOT NULL,"
    "  seq         INTEGER NOT NULL,"
    "  purge_after REAL NOT NULL,"
    "  payload     BLOB NOT NULL"
    ");"
    "CREATE INDEX IF NOT EXISTS idx_messages_target_seq ON messages(target_id, seq);"
    "CREATE INDEX IF NOT EXISTS idx_messages_target_msgid ON messages(target_id, msg_id);"
    "CREATE INDEX IF NOT EXISTS idx_messages_stem ON messages(stem);"
    "CREATE INDEX IF NOT EXISTS idx_messages_epoch ON messages(epoch) WHERE epoch IS NOT NULL AND epoch > 0;"
    "CREATE INDEX IF NOT EXISTS idx_deleted_purge ON deleted_messages(purge_after);"
    "CREATE INDEX IF NOT EXISTS idx_deleted_target ON deleted_messages(target_id, seq);";

struct HistoryEngine {
    std::string db_path;
    Key32 key;
    Key32 index_key;
    bool use_subkeys = false;
    sqlite3* db = nullptr;
    std::mutex mtx;

    int initial_limit = 15;
    int64_t ttl_ms = 5ll * 60ll * 1000ll;                  // 5 minutes
    size_t max_ram_bytes = 32ull * 1024ull * 1024ull;      // 32 MB

    std::string active_peer;
    std::unordered_map<std::string, PeerCache> cache;
    std::unordered_map<std::string, std::string> idx_cache;
    std::unordered_set<std::string> saved_convs;
    size_t total_ram_bytes = 0;

    bool index_of_locked(std::string_view domain, const std::string& val, std::string& out,
                         bool cacheable = true) {
        if (val.empty()) {
            out.clear();
            return true;
        }
        std::string ck;
        if (cacheable) {
            ck.reserve(domain.size() + 1 + val.size());
            ck.append(domain);
            ck.push_back(':');
            ck.append(val);
            auto it = idx_cache.find(ck);
            if (it != idx_cache.end()) {
                out = it->second;
                return true;
            }
        }
        if (!fernet_index_token(index_key, domain, val, out)) return false;
        if (cacheable && idx_cache.size() < 4096) {
            idx_cache.emplace(std::move(ck), out);
        }
        return true;
    }

    bool save_conversation_locked(const std::string& target_id, const std::string& target_hash,
                                  const std::string& stem) {
        std::string key_mark = target_hash;
        key_mark.push_back('\0');
        key_mark.append(stem);
        if (saved_convs.count(key_mark)) return true;
        std::string meta_js = "{\"t\":";
        json_append_escaped(meta_js, target_id);
        meta_js += ",\"s\":";
        json_append_escaped(meta_js, stem);
        meta_js.push_back('}');
        std::string enc;
        bool ok = fernet_encrypt_evp(key, reinterpret_cast<const uint8_t*>(meta_js.data()), meta_js.size(), enc);
        secure_zero(meta_js.data(), meta_js.size());
        if (!ok) return false;
        StmtGuard st;
        if (g_sql.prepare_v2(
                db,
                "INSERT OR REPLACE INTO conversations (target_hash, meta) VALUES (?, ?)",
                -1, &st.stmt, nullptr) != kSQLITE_OK) return false;
        g_sql.bind_text(st.stmt, 1, target_hash.c_str(), (int)target_hash.size(), kSQLITE_TRANSIENT);
        g_sql.bind_blob(st.stmt, 2, enc.data(), (int)enc.size(), kSQLITE_TRANSIENT);
        if (g_sql.step(st.stmt) != kSQLITE_DONE) return false;
        saved_convs.insert(std::move(key_mark));
        return true;
    }

    bool migrate_v1_to_v2_locked() {
        int64_t ver = 0;
        {
            StmtGuard pv;
            if (g_sql.prepare_v2(db, "PRAGMA user_version;", -1, &pv.stmt, nullptr) == kSQLITE_OK &&
                g_sql.step(pv.stmt) == kSQLITE_ROW) {
                ver = g_sql.column_int64(pv.stmt, 0);
            }
        }
        if (ver >= 2) return true;

        int64_t count = 0;
        {
            StmtGuard cnt;
            if (g_sql.prepare_v2(db, "SELECT COUNT(*) FROM messages;", -1, &cnt.stmt, nullptr) == kSQLITE_OK &&
                g_sql.step(cnt.stmt) == kSQLITE_ROW) {
                count = g_sql.column_int64(cnt.stmt, 0);
            }
        }
        if (count == 0) {
            const char* set_ver = use_subkeys ? "PRAGMA user_version = 3;" : "PRAGMA user_version = 2;";
            return g_sql.exec(db, set_ver, nullptr, nullptr, nullptr) == kSQLITE_OK;
        }

        struct LegacyRow {
            int64_t id;
            std::string tid;
            std::string stem;
            std::string mid;
            double epoch;
            std::string mtype;
        };
        std::vector<LegacyRow> rows;
        rows.reserve((size_t)count);
        if (g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr) != kSQLITE_OK) return false;
        bool ok = true;
        {
            StmtGuard sel;
            if (g_sql.prepare_v2(
                    db, "SELECT id, target_id, stem, msg_id, epoch, msg_type FROM messages;",
                    -1, &sel.stmt, nullptr) != kSQLITE_OK) {
                ok = false;
            } else {
                while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
                    LegacyRow r;
                    r.id = g_sql.column_int64(sel.stmt, 0);
                    const auto* t = g_sql.column_text(sel.stmt, 1);
                    const auto* s = g_sql.column_text(sel.stmt, 2);
                    const auto* m = g_sql.column_text(sel.stmt, 3);
                    r.epoch = g_sql.column_double(sel.stmt, 4);
                    const auto* ty = g_sql.column_text(sel.stmt, 5);
                    r.tid = t ? reinterpret_cast<const char*>(t) : "";
                    r.stem = s ? reinterpret_cast<const char*>(s) : "";
                    r.mid = m ? reinterpret_cast<const char*>(m) : "";
                    r.mtype = ty ? reinterpret_cast<const char*>(ty) : "";
                    rows.push_back(std::move(r));
                }
            }
        }

        if (ok) {
            StmtGuard upd;
            if (g_sql.prepare_v2(
                    db,
                    "UPDATE messages SET target_id = ?, stem = ?, msg_id = ?, epoch = ?, msg_type = ? WHERE id = ?",
                    -1, &upd.stmt, nullptr) != kSQLITE_OK) {
                ok = false;
            } else {
                std::string th, sh, mh, tyh;
                for (const auto& r : rows) {
                    if (!index_of_locked("t", r.tid, th) ||
                        !index_of_locked("s", r.stem, sh) ||
                        !index_of_locked("m", r.mid, mh, false) ||
                        !index_of_locked("y", r.mtype, tyh)) {
                        ok = false;
                        break;
                    }
                    if (!save_conversation_locked(r.tid, th, r.stem)) {
                        ok = false;
                        break;
                    }
                    g_sql.reset(upd.stmt);
                    g_sql.clear_bindings(upd.stmt);
                    g_sql.bind_text(upd.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(upd.stmt, 2, sh.c_str(), (int)sh.size(), kSQLITE_TRANSIENT);
                    if (mh.empty()) g_sql.bind_null(upd.stmt, 3);
                    else g_sql.bind_text(upd.stmt, 3, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
                    double b_ep = bucket_epoch_day(r.epoch);
                    if (b_ep > 0.0) g_sql.bind_double(upd.stmt, 4, b_ep);
                    else g_sql.bind_null(upd.stmt, 4);
                    g_sql.bind_text(upd.stmt, 5, tyh.c_str(), (int)tyh.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_int64(upd.stmt, 6, r.id);
                    if (g_sql.step(upd.stmt) != kSQLITE_DONE) {
                        ok = false;
                        break;
                    }
                }
            }
        }
        if (ok) {
            const char* set_ver = use_subkeys ? "PRAGMA user_version = 3;" : "PRAGMA user_version = 2;";
            ok = (g_sql.exec(db, set_ver, nullptr, nullptr, nullptr) == kSQLITE_OK);
        }
        if (!ok) {
            g_sql.exec(db, "ROLLBACK;", nullptr, nullptr, nullptr);
            saved_convs.clear();
            return false;
        }
        if (g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr) != kSQLITE_OK) {
            g_sql.exec(db, "ROLLBACK;", nullptr, nullptr, nullptr);
            saved_convs.clear();
            return false;
        }
        // Purge old plaintext pages from WAL and SQLite free-list
        g_sql.exec(db, "PRAGMA wal_checkpoint(TRUNCATE);", nullptr, nullptr, nullptr);
        g_sql.exec(db, "VACUUM;", nullptr, nullptr, nullptr);
        g_sql.exec(db, "PRAGMA wal_checkpoint(TRUNCATE);", nullptr, nullptr, nullptr);
        return true;
    }

    bool open(const std::string& path, const uint8_t* raw_key32, bool separated_subkeys = false) {
        if (!g_sql.ensure_loaded() || (raw_key32 && !g_ssl.ensure_loaded())) return false;
        db_path = path;
        use_subkeys = separated_subkeys;
        Key32 master;
        master.remote = !raw_key32;
        if (raw_key32) std::memcpy(master.b.data(), raw_key32, 32);
        if (!derive_domain_subkey(master, separated_subkeys ? vaultipc::DomainHistory : vaultipc::DomainUnified, key) ||
            !derive_domain_subkey(master, separated_subkeys ? vaultipc::DomainIndex : vaultipc::DomainUnified, index_key)) {
            return false;
        }
        int flags = kSQLITE_OPEN_READWRITE | kSQLITE_OPEN_CREATE | kSQLITE_OPEN_FULLMUTEX;
        if (g_sql.open_v2(db_path.c_str(), &db, flags, nullptr) != kSQLITE_OK || !db) {
            if (db) { g_sql.close_v2(db); db = nullptr; }
            return false;
        }
        char* err = nullptr;
        if (g_sql.exec(db, kSchemaSql, nullptr, nullptr, &err) != kSQLITE_OK) {
            if (err && g_sql.free_fn) g_sql.free_fn(err);
            close();
            return false;
        }
        // Upgrade older history.db tables cleanly by adding msg_type column if missing
        g_sql.exec(db, "ALTER TABLE messages ADD COLUMN msg_type TEXT DEFAULT '';", nullptr, nullptr, nullptr);
        g_sql.exec(db, "CREATE INDEX IF NOT EXISTS idx_messages_target_type_seq ON messages(target_id, msg_type, seq);", nullptr, nullptr, nullptr);
        if (!migrate_v1_to_v2_locked()) {
            close();
            return false;
        }
        return true;
    }

    void close() {
        std::lock_guard<std::mutex> lk(mtx);
        cache.clear();
        idx_cache.clear();
        saved_convs.clear();
        total_ram_bytes = 0;
        if (db) {
            g_sql.close_v2(db);
            db = nullptr;
        }
    }

    ~HistoryEngine() { close(); }

    int64_t query_total_count_locked(const std::string& target_id) {
        std::string th;
        if (!index_of_locked("t", target_id, th)) return 0;
        StmtGuard st;
        if (g_sql.prepare_v2(db, "SELECT COUNT(*) FROM messages WHERE target_id = ?", -1, &st.stmt, nullptr) != kSQLITE_OK) {
            return 0;
        }
        g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
        return (g_sql.step(st.stmt) == kSQLITE_ROW) ? g_sql.column_int64(st.stmt, 0) : 0;
    }

    int evict_locked(int64_t override_ttl_ms = -1, size_t override_max_bytes = 0) {
        const int64_t use_ttl = (override_ttl_ms >= 0) ? override_ttl_ms : ttl_ms;
        const size_t use_max = (override_max_bytes > 0) ? override_max_bytes : max_ram_bytes;
        const int64_t now = steady_now_ms();
        int evicted = 0;

        // 1. TTL eviction: drop inactive, clean peers idle >= 20 minutes
        for (auto it = cache.begin(); it != cache.end(); ) {
            if (it->first != active_peer && it->second.dirty_ops <= 0 &&
                (now - it->second.last_access_ms) >= use_ttl) {
                total_ram_bytes -= std::min(total_ram_bytes, it->second.est_bytes);
                it = cache.erase(it);
                evicted++;
            } else {
                ++it;
            }
        }

        // 2. LRU RAM cap eviction: if total > 200 MB, evict oldest inactive, clean peers down to 85%
        if (total_ram_bytes > use_max) {
            size_t target_bytes = (use_max * 85) / 100;
            std::vector<std::pair<int64_t, std::string>> victims;
            victims.reserve(cache.size());
            for (const auto& kv : cache) {
                if (kv.first != active_peer && kv.second.dirty_ops <= 0) {
                    victims.emplace_back(kv.second.last_access_ms, kv.first);
                }
            }
            std::sort(victims.begin(), victims.end());
            for (const auto& v : victims) {
                if (total_ram_bytes <= target_bytes) break;
                auto it = cache.find(v.second);
                if (it != cache.end() && it->second.dirty_ops <= 0) {
                    total_ram_bytes -= std::min(total_ram_bytes, it->second.est_bytes);
                    cache.erase(it);
                    evicted++;
                }
            }
        }
        return evicted;
    }

    int wipe_cache_locked(bool include_active = true) {
        int evicted = 0;
        for (auto it = cache.begin(); it != cache.end(); ) {
            if ((include_active || it->first != active_peer) && it->second.dirty_ops <= 0) {
                total_ram_bytes -= std::min(total_ram_bytes, it->second.est_bytes);
                it = cache.erase(it);
                evicted++;
            } else {
                ++it;
            }
        }
        if (include_active) {
            idx_cache.clear();
        }
        return evicted;
    }

    bool any_ram_protected_locked() const noexcept {
        for (const auto& kv : cache) {
            for (const auto& r : kv.second.rows) {
                if (r.json.is_encrypted()) return true;
            }
        }
        return false;
    }

    int64_t query_max_seq_locked(const std::string& target_id) {
        std::string th;
        if (!index_of_locked("t", target_id, th)) return -1;
        StmtGuard st;
        if (g_sql.prepare_v2(db, "SELECT COALESCE(MAX(seq), -1) FROM messages WHERE target_id = ?", -1, &st.stmt, nullptr) != kSQLITE_OK) {
            return -1;
        }
        g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
        return (g_sql.step(st.stmt) == kSQLITE_ROW) ? g_sql.column_int64(st.stmt, 0) : -1;
    }

    PeerCache& ensure_loaded_locked(const std::string& target_id, int limit = 0) {
        auto it = cache.find(target_id);
        if (it != cache.end()) {
            it->second.last_access_ms = steady_now_ms();
            return it->second;
        }
        int want = (limit > 0) ? limit : initial_limit;
        PeerCache pc;
        pc.total_count = query_total_count_locked(target_id);
        pc.next_seq = query_max_seq_locked(target_id) + 1;
        pc.last_access_ms = steady_now_ms();
        std::string th;
        if (index_of_locked("t", target_id, th)) {
            StmtGuard st;
            if (g_sql.prepare_v2(
                    db,
                    "SELECT seq, msg_id, msg_type, epoch, payload FROM messages "
                    "WHERE target_id = ? ORDER BY seq DESC LIMIT ?",
                    -1, &st.stmt, nullptr) == kSQLITE_OK) {
                g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                g_sql.bind_int64(st.stmt, 2, want);
                while (g_sql.step(st.stmt) == kSQLITE_ROW) {
                    CachedRow row;
                    if (decode_row(st.stmt, row)) {
                        pc.est_bytes += row.mem_bytes();
                        pc.rows.push_front(std::move(row));
                    }
                }
            }
        }
        if (!pc.rows.empty() && pc.rows.back().seq + 1 > pc.next_seq) {
            pc.next_seq = pc.rows.back().seq + 1;
        }
        total_ram_bytes += pc.est_bytes;
        auto res = cache.emplace(target_id, std::move(pc));
        evict_locked();
        return res.first->second;
    }

    bool decode_row(sqlite3_stmt* stmt, CachedRow& out) const {
        out.seq = g_sql.column_int64(stmt, 0);
        double col_epoch = g_sql.column_double(stmt, 3);
        const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(stmt, 4));
        int blen = g_sql.column_bytes(stmt, 4);
        if (!blob || blen <= 0) return false;
        std::string plain;
        bool ok = fernet_decrypt_evp(key, blob, (size_t)blen, plain);
        if (ok) {
            double js_epoch = 0.0;
            bool has_js_epoch = false;
            extract_msg_meta_from_json(plain, out.msg_id, out.msg_type, js_epoch, has_js_epoch);
            if (out.msg_type.empty()) out.msg_type = "text";
            out.epoch = has_js_epoch ? js_epoch : col_epoch;
            ok = out.json.set(plain);
        }
        secure_zero(plain.data(), plain.size());
        return ok;
    }

    void get_recent(const std::string& target_id, int limit, int64_t& total_out,
                    std::vector<std::pair<int64_t, std::string>>& rows_out) {
        std::lock_guard<std::mutex> lk(mtx);
        rows_out.clear();
        if (!db) { total_out = 0; return; }
        PeerCache& pc = ensure_loaded_locked(target_id, limit);
        if (pc.dirty_ops <= 0) {
            pc.total_count = std::max<int64_t>((int64_t)pc.rows.size(), query_total_count_locked(target_id));
        }
        total_out = pc.total_count;
        rows_out.reserve(pc.rows.size());
        std::string plain;
        for (const auto& r : pc.rows) {
            if (r.json.decrypt_to(plain)) rows_out.emplace_back(r.seq, std::move(plain));
            plain.clear();
        }
    }

    void get_cached_only(const std::string& target_id, std::vector<std::string>& rows_out) {
        std::lock_guard<std::mutex> lk(mtx);
        rows_out.clear();
        auto it = cache.find(target_id);
        if (it == cache.end()) return;
        it->second.last_access_ms = steady_now_ms();
        rows_out.reserve(it->second.rows.size());
        std::string plain;
        for (const auto& r : it->second.rows) {
            if (r.json.decrypt_to(plain)) rows_out.push_back(std::move(plain));
            plain.clear();
        }
    }

    int64_t get_cached_count(const std::string& target_id) {
        std::lock_guard<std::mutex> lk(mtx);
        auto it = cache.find(target_id);
        return (it == cache.end()) ? 0 : (int64_t)it->second.rows.size();
    }

    int64_t get_total_count(const std::string& target_id) {
        std::lock_guard<std::mutex> lk(mtx);
        auto it = cache.find(target_id);
        if (it != cache.end()) return std::max<int64_t>((int64_t)it->second.rows.size(), it->second.total_count);
        if (!db) return 0;
        return query_total_count_locked(target_id);
    }

    bool find_cached_message(const std::string& msg_id, std::string& tid_out, std::string& json_out) {
        std::lock_guard<std::mutex> lk(mtx);
        if (msg_id.empty()) return false;
        for (const auto& kv : cache) {
            for (const auto& r : kv.second.rows) {
                if (r.msg_id == msg_id) {
                    tid_out = kv.first;
                    return r.json.decrypt_to(json_out);
                }
            }
        }
        return false;
    }

    bool find_message(const std::string& target_id, const std::string& msg_id, bool newest_first, std::string& json_out) {
        std::lock_guard<std::mutex> lk(mtx);
        if (!db || msg_id.empty()) return false;
        auto it = cache.find(target_id);
        if (it != cache.end()) {
            const auto& rows = it->second.rows;
            if (newest_first) {
                for (auto rit = rows.rbegin(); rit != rows.rend(); ++rit) {
                    if (rit->msg_id == msg_id) return rit->json.decrypt_to(json_out);
                }
            } else {
                for (const auto& r : rows) {
                    if (r.msg_id == msg_id) return r.json.decrypt_to(json_out);
                }
            }
        }
        // Fallback: single indexed SQLite lookup without loading thousands of messages into RAM
        std::string th, mh;
        if (!index_of_locked("t", target_id, th) || !index_of_locked("m", msg_id, mh, false)) return false;
        StmtGuard st;
        const char* sql = newest_first
            ? "SELECT payload FROM messages WHERE target_id = ? AND msg_id = ? ORDER BY seq DESC LIMIT 1"
            : "SELECT payload FROM messages WHERE target_id = ? AND msg_id = ? ORDER BY seq ASC LIMIT 1";
        if (g_sql.prepare_v2(db, sql, -1, &st.stmt, nullptr) != kSQLITE_OK) return false;
        g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
        g_sql.bind_text(st.stmt, 2, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
        if (g_sql.step(st.stmt) == kSQLITE_ROW) {
            const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(st.stmt, 0));
            int blen = g_sql.column_bytes(st.stmt, 0);
            if (blob && blen > 0 && fernet_decrypt_evp(key, blob, (size_t)blen, json_out)) {
                return true;
            }
        }
        return false;
    }

    int64_t stage_append(const std::string& target_id, const std::string& msg_id, double epoch,
                         const std::string& msg_type, const std::string& json,
                         bool& has_prev_out, std::string& prev_json_out) {
        std::lock_guard<std::mutex> lk(mtx);
        has_prev_out = false;
        prev_json_out.clear();
        if (!db) return -1;
        PeerCache& pc = ensure_loaded_locked(target_id);
        if (!pc.rows.empty()) {
            has_prev_out = pc.rows.back().json.decrypt_to(prev_json_out);
        }
        int64_t seq = pc.next_seq++;
        CachedRow row(seq, msg_id, msg_type, epoch, json);
        size_t b = row.mem_bytes();
        pc.rows.push_back(std::move(row));
        pc.est_bytes += b;
        total_ram_bytes += b;
        pc.total_count++;
        pc.dirty_ops++;
        pc.last_access_ms = steady_now_ms();
        return seq;
    }

    int64_t stage_update(const std::string& target_id, const std::string& msg_id,
                         const std::string& old_json, const std::string& new_msg_id,
                         double new_epoch, const std::string& new_msg_type, const std::string& new_json) {
        std::lock_guard<std::mutex> lk(mtx);
        if (!db) return -1;
        auto it = cache.find(target_id);
        if (it != cache.end()) {
            PeerCache& pc = it->second;
            for (auto rit = pc.rows.rbegin(); rit != pc.rows.rend(); ++rit) {
                bool matched = !msg_id.empty() ? (rit->msg_id == msg_id) : (!old_json.empty() && rit->json.equals_plain(old_json));
                if (matched) {
                    size_t old_b = rit->mem_bytes();
                    rit->msg_id = new_msg_id;
                    rit->msg_type = new_msg_type;
                    rit->epoch = new_epoch;
                    rit->json.set(new_json);
                    size_t new_b = rit->mem_bytes();
                    total_ram_bytes = total_ram_bytes - std::min(total_ram_bytes, old_b) + new_b;
                    pc.est_bytes = pc.est_bytes - std::min(pc.est_bytes, old_b) + new_b;
                    pc.dirty_ops++;
                    pc.last_access_ms = steady_now_ms();
                    return rit->seq;
                }
            }
        }
        // Not in RAM cache: look up seq directly in SQLite by msg_id so old message updates work incrementally
        if (!msg_id.empty()) {
            std::string th, mh;
            if (index_of_locked("t", target_id, th) && index_of_locked("m", msg_id, mh, false)) {
                StmtGuard st;
                if (g_sql.prepare_v2(
                        db,
                        "SELECT seq FROM messages WHERE target_id = ? AND msg_id = ? ORDER BY seq DESC LIMIT 1",
                        -1, &st.stmt, nullptr) == kSQLITE_OK) {
                    g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(st.stmt, 2, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
                    if (g_sql.step(st.stmt) == kSQLITE_ROW) {
                        return g_sql.column_int64(st.stmt, 0);
                    }
                }
            }
        }
        return -1;
    }

    int64_t stage_remove(const std::string& target_id, const std::string& msg_id, const std::string& match_json) {
        std::lock_guard<std::mutex> lk(mtx);
        if (!db) return -1;
        PeerCache& pc = ensure_loaded_locked(target_id);
        for (auto rit = pc.rows.rbegin(); rit != pc.rows.rend(); ++rit) {
            bool matched = !msg_id.empty() ? (rit->msg_id == msg_id) : (!match_json.empty() && rit->json.equals_plain(match_json));
            if (matched) {
                int64_t seq = rit->seq;
                size_t old_b = rit->mem_bytes();
                pc.rows.erase(std::next(rit).base());
                total_ram_bytes -= std::min(total_ram_bytes, old_b);
                pc.est_bytes -= std::min(pc.est_bytes, old_b);
                if (pc.total_count > 0) pc.total_count--;
                pc.dirty_ops++;
                pc.last_access_ms = steady_now_ms();
                return seq;
            }
        }
        // Fallback: if message exists on disk outside RAM window, find its seq via msg_id index
        if (!msg_id.empty()) {
            std::string th, mh;
            if (index_of_locked("t", target_id, th) && index_of_locked("m", msg_id, mh, false)) {
                StmtGuard st;
                if (g_sql.prepare_v2(
                        db,
                        "SELECT seq FROM messages WHERE target_id = ? AND msg_id = ? ORDER BY seq DESC LIMIT 1",
                        -1, &st.stmt, nullptr) == kSQLITE_OK) {
                    g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(st.stmt, 2, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
                    if (g_sql.step(st.stmt) == kSQLITE_ROW) {
                        if (pc.total_count > 0) pc.total_count--;
                        pc.dirty_ops++;
                        return g_sql.column_int64(st.stmt, 0);
                    }
                }
            }
        }
        return -1;
    }

    // Window pagination for Jump to Message: loads ONLY (before + 1 + after) rows around target msg_id
    // without pulling thousands of intermediate rows into RAM cache!
    bool load_window_msgid(const std::string& target_id, const std::string& msg_id,
                           int before, int after, int64_t& target_seq_out, int64_t& total_out,
                           bool& is_jump_window_out, std::vector<std::pair<int64_t, std::string>>& rows_out) {
        std::lock_guard<std::mutex> lk(mtx);
        rows_out.clear();
        target_seq_out = -1;
        is_jump_window_out = false;
        if (!db || msg_id.empty()) { total_out = 0; return false; }

        // 1. Check if already in RAM cache (zero SQLite needed!)
        auto it = cache.find(target_id);
        if (it != cache.end()) {
            for (const auto& r : it->second.rows) {
                if (r.msg_id == msg_id) {
                    target_seq_out = r.seq;
                    total_out = it->second.total_count;
                    it->second.last_access_ms = steady_now_ms();
                    return true;
                }
            }
        }

        // 2. Direct indexed SQLite lookup for target_seq
        std::string th, mh;
        if (!index_of_locked("t", target_id, th) || !index_of_locked("m", msg_id, mh, false)) return false;
        StmtGuard find_st;
        if (g_sql.prepare_v2(
                db,
                "SELECT seq FROM messages WHERE target_id = ? AND msg_id = ? ORDER BY seq DESC LIMIT 1",
                -1, &find_st.stmt, nullptr) != kSQLITE_OK) {
            return false;
        }
        g_sql.bind_text(find_st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
        g_sql.bind_text(find_st.stmt, 2, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
        if (g_sql.step(find_st.stmt) != kSQLITE_ROW) {
            total_out = query_total_count_locked(target_id);
            return false;
        }
        target_seq_out = g_sql.column_int64(find_st.stmt, 0);
        total_out = query_total_count_locked(target_id);
        is_jump_window_out = true;

        std::deque<std::pair<int64_t, std::string>> win;
        // Fetch `before + 1` rows <= target_seq (descending, pushed to front -> ascending)
        StmtGuard st_before;
        if (g_sql.prepare_v2(
                db,
                "SELECT seq, msg_id, msg_type, epoch, payload FROM messages "
                "WHERE target_id = ? AND seq <= ? ORDER BY seq DESC LIMIT ?",
                -1, &st_before.stmt, nullptr) == kSQLITE_OK) {
            g_sql.bind_text(st_before.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            g_sql.bind_int64(st_before.stmt, 2, target_seq_out);
            g_sql.bind_int64(st_before.stmt, 3, std::max(1, before + 1));
            while (g_sql.step(st_before.stmt) == kSQLITE_ROW) {
                CachedRow row;
                std::string plain;
                if (decode_row(st_before.stmt, row) && row.json.decrypt_to(plain)) {
                    win.emplace_front(row.seq, std::move(plain));
                }
            }
        }
        // Fetch `after` rows > target_seq (ascending)
        if (after > 0) {
            StmtGuard st_after;
            if (g_sql.prepare_v2(
                    db,
                    "SELECT seq, msg_id, msg_type, epoch, payload FROM messages "
                    "WHERE target_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                    -1, &st_after.stmt, nullptr) == kSQLITE_OK) {
                g_sql.bind_text(st_after.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                g_sql.bind_int64(st_after.stmt, 2, target_seq_out);
                g_sql.bind_int64(st_after.stmt, 3, after);
                while (g_sql.step(st_after.stmt) == kSQLITE_ROW) {
                    CachedRow row;
                    std::string plain;
                    if (decode_row(st_after.stmt, row) && row.json.decrypt_to(plain)) {
                        win.emplace_back(row.seq, std::move(plain));
                    }
                }
            }
        }
        rows_out.reserve(win.size());
        for (auto& p : win) rows_out.push_back(std::move(p));
        return true;
    }

    void load_older(const std::string& target_id, int limit, int64_t& total_out,
                    std::vector<std::pair<int64_t, std::string>>& added_out) {
        std::lock_guard<std::mutex> lk(mtx);
        added_out.clear();
        if (!db) { total_out = 0; return; }

        auto it = cache.find(target_id);
        if (it == cache.end()) {
            get_recent_unlocked_missing:
            PeerCache pc;
            pc.total_count = query_total_count_locked(target_id);
            pc.last_access_ms = steady_now_ms();
            it = cache.emplace(target_id, std::move(pc)).first;
        }
        (void)&&get_recent_unlocked_missing; // silence unused label if any

        PeerCache& pc = it->second;
        pc.last_access_ms = steady_now_ms();
        pc.total_count = query_total_count_locked(target_id);
        total_out = pc.total_count;

        std::string th;
        if (!index_of_locked("t", target_id, th)) return;
        StmtGuard st;
        if (pc.rows.empty()) {
            if (g_sql.prepare_v2(
                    db,
                    "SELECT seq, msg_id, msg_type, epoch, payload FROM messages "
                    "WHERE target_id = ? ORDER BY seq DESC LIMIT ?",
                    -1, &st.stmt, nullptr) != kSQLITE_OK) return;
            g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            g_sql.bind_int64(st.stmt, 2, std::max(1, limit));
        } else {
            int64_t before_seq = pc.rows.front().seq;
            if (g_sql.prepare_v2(
                    db,
                    "SELECT seq, msg_id, msg_type, epoch, payload FROM messages "
                    "WHERE target_id = ? AND seq < ? ORDER BY seq DESC LIMIT ?",
                    -1, &st.stmt, nullptr) != kSQLITE_OK) return;
            g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            g_sql.bind_int64(st.stmt, 2, before_seq);
            g_sql.bind_int64(st.stmt, 3, std::max(1, limit));
        }

        std::deque<CachedRow> fetched;
        size_t added_bytes = 0;
        while (g_sql.step(st.stmt) == kSQLITE_ROW) {
            CachedRow row;
            if (decode_row(st.stmt, row)) {
                added_bytes += row.mem_bytes();
                fetched.push_front(std::move(row));
            }
        }
        added_out.reserve(fetched.size());
        for (const auto& r : fetched) {
            std::string plain;
            if (r.json.decrypt_to(plain)) added_out.emplace_back(r.seq, std::move(plain));
        }
        // Prepend fetched (ascending) before existing pc.rows
        for (auto rit = fetched.rbegin(); rit != fetched.rend(); ++rit) {
            pc.rows.push_front(std::move(*rit));
        }
        pc.est_bytes += added_bytes;
        total_ram_bytes += added_bytes;
        evict_locked();
    }

    // Direct SQLite Reply Jump: find msg_id by index and load all messages from (target_seq - context) up to oldest cached
    bool load_until_msgid(const std::string& target_id, const std::string& msg_id, int context_before,
                          int64_t& target_seq_out, int64_t& total_out,
                          std::vector<std::pair<int64_t, std::string>>& added_out) {
        std::lock_guard<std::mutex> lk(mtx);
        added_out.clear();
        target_seq_out = -1;
        if (!db || msg_id.empty()) { total_out = 0; return false; }

        std::string th, mh;
        if (!index_of_locked("t", target_id, th) || !index_of_locked("m", msg_id, mh, false)) return false;
        StmtGuard find_st;
        if (g_sql.prepare_v2(
                db,
                "SELECT seq FROM messages WHERE target_id = ? AND msg_id = ? ORDER BY seq DESC LIMIT 1",
                -1, &find_st.stmt, nullptr) != kSQLITE_OK) {
            return false;
        }
        g_sql.bind_text(find_st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
        g_sql.bind_text(find_st.stmt, 2, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
        if (g_sql.step(find_st.stmt) != kSQLITE_ROW) {
            total_out = query_total_count_locked(target_id);
            return false;
        }
        target_seq_out = g_sql.column_int64(find_st.stmt, 0);

        auto it = cache.find(target_id);
        if (it == cache.end()) {
            PeerCache pc;
            pc.total_count = query_total_count_locked(target_id);
            pc.last_access_ms = steady_now_ms();
            it = cache.emplace(target_id, std::move(pc)).first;
        }
        PeerCache& pc = it->second;
        pc.last_access_ms = steady_now_ms();
        pc.total_count = query_total_count_locked(target_id);
        total_out = pc.total_count;

        // Already loaded in RAM cache?
        if (!pc.rows.empty() && target_seq_out >= pc.rows.front().seq) {
            return true;
        }

        // Find lower bound seq = max(0, target_seq - context_before)
        int64_t min_seq = std::max<int64_t>(0, target_seq_out - std::max(0, context_before));
        StmtGuard range_st;
        if (pc.rows.empty()) {
            if (g_sql.prepare_v2(
                    db,
                    "SELECT seq, msg_id, msg_type, epoch, payload FROM messages "
                    "WHERE target_id = ? AND seq >= ? ORDER BY seq ASC",
                    -1, &range_st.stmt, nullptr) != kSQLITE_OK) return false;
            g_sql.bind_text(range_st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            g_sql.bind_int64(range_st.stmt, 2, min_seq);
        } else {
            int64_t before_seq = pc.rows.front().seq;
            if (g_sql.prepare_v2(
                    db,
                    "SELECT seq, msg_id, msg_type, epoch, payload FROM messages "
                    "WHERE target_id = ? AND seq >= ? AND seq < ? ORDER BY seq ASC",
                    -1, &range_st.stmt, nullptr) != kSQLITE_OK) return false;
            g_sql.bind_text(range_st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            g_sql.bind_int64(range_st.stmt, 2, min_seq);
            g_sql.bind_int64(range_st.stmt, 3, before_seq);
        }

        std::deque<CachedRow> fetched;
        size_t added_bytes = 0;
        while (g_sql.step(range_st.stmt) == kSQLITE_ROW) {
            CachedRow row;
            if (decode_row(range_st.stmt, row)) {
                added_bytes += row.mem_bytes();
                fetched.push_back(std::move(row));
            }
        }
        added_out.reserve(fetched.size());
        for (const auto& r : fetched) {
            std::string plain;
            if (r.json.decrypt_to(plain)) added_out.emplace_back(r.seq, std::move(plain));
        }
        for (auto rit = fetched.rbegin(); rit != fetched.rend(); ++rit) {
            pc.rows.push_front(std::move(*rit));
        }
        pc.est_bytes += added_bytes;
        total_ram_bytes += added_bytes;
        evict_locked();
        return true;
    }

    // Batch IPC for full scans, keeping the original streaming path for local keys.
    template<class Consumer>
    void scan(sqlite3_stmt* stmt, int payload, Consumer consume) {
        using Meta = std::pair<int64_t, std::string>;
        std::vector<Meta> metadata;
        std::string request, response, plain;
        auto flush = [&]() {
            if (metadata.empty()) return true;
            bool ok = false;
            if (key.domain == 0) {
                ok = vaultipc::session.request(vaultipc::Batch, request.data(), request.size(), response);
            } else {
                std::string dom_req;
                dom_req.reserve(1 + request.size());
                dom_req.push_back(static_cast<char>(key.domain));
                dom_req.append(request);
                ok = vaultipc::session.request(vaultipc::BatchDom, dom_req.data(), dom_req.size(), response);
            }
            if (!ok) return false;
            std::string_view remaining(response), row;
            for (const auto& info : metadata) {
                if (!vaultipc::pop(remaining, row)) { vaultipc::failed = true; break; }
                if (!row.empty()) {
                    plain.assign(row);
                    consume(info.first, info.second, plain);
                    secure_zero(plain.data(), plain.size());
                }
            }
            secure_zero(response.data(), response.size());
            request.clear();
            metadata.clear();
            return !vaultipc::failed;
        };
        while (g_sql.step(stmt) == kSQLITE_ROW) {
            const auto* data = static_cast<const uint8_t*>(g_sql.column_blob(stmt, payload));
            int length = g_sql.column_bytes(stmt, payload);
            if (!data || length <= 0) continue;
            auto seq = payload ? g_sql.column_int64(stmt, 0) : 0;
            auto col = payload ? g_sql.column_text(stmt, 1) : nullptr;
            std::string value = col ? reinterpret_cast<const char*>(col) : "";
            if (!key.remote) {
                if (fernet_decrypt_evp(key, data, length, plain)) consume(seq, value, plain);
                secure_zero(plain.data(), plain.size());
                continue;
            }
            if (request.size() + length > (1u << 20) && !flush()) return;
            vaultipc::append(request, data, length);
            metadata.emplace_back(seq, std::move(value));
            if (metadata.size() == 128 && !flush()) return;
        }
        flush();
    }

    // Native disk search: streams directly from SQLite in C++ (newest-first), zero RAM cache bloat!
    void search_disk(const std::string& target_id, const std::string& query, bool fuzzy,
                     std::vector<std::tuple<int64_t, std::string, std::string>>& results_out) {
        std::lock_guard<std::mutex> lk(mtx);
        results_out.clear();
        if (!db || query.empty()) return;
        CompiledQuery cq(query, fuzzy);
        if (cq.q.empty()) return;

        std::string th;
        if (!index_of_locked("t", target_id, th)) return;
        StmtGuard st;
        if (g_sql.prepare_v2(
                db,
                "SELECT seq, msg_id, payload FROM messages WHERE target_id = ? ORDER BY seq DESC",
                -1, &st.stmt, nullptr) != kSQLITE_OK) {
            return;
        }
        g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);

        std::string mtype, real_mid, meta_type;
        double meta_ep = 0.0;
        bool has_meta_ep = false;
        std::vector<int> prev, curr;
        scan(st.stmt, 2, [&](int64_t seq, const std::string&, const std::string& plain) {
            std::string searchable = extract_searchable_from_json(plain, mtype);
            if (cq.match(searchable, prev, curr)) {
                extract_msg_meta_from_json(plain, real_mid, meta_type, meta_ep, has_meta_ep);
                results_out.emplace_back(seq, real_mid, plain);
            }
        });
    }

    // Native gallery from disk: uses blind-indexed msg_type to skip text rows!
    void gallery_disk(const std::string& target_id, std::vector<std::pair<int64_t, std::string>>& out) {
        std::lock_guard<std::mutex> lk(mtx);
        out.clear();
        if (!db) return;

        std::string th, t_img, t_file, t_folder;
        if (!index_of_locked("t", target_id, th) ||
            !index_of_locked("y", "image", t_img) ||
            !index_of_locked("y", "file", t_file) ||
            !index_of_locked("y", "folder", t_folder)) return;

        StmtGuard st;
        if (g_sql.prepare_v2(
                db,
                "SELECT seq, msg_type, payload FROM messages "
                "WHERE target_id = ? AND (msg_type IN (?, ?, ?) OR msg_type IS NULL OR msg_type = '') "
                "ORDER BY seq ASC",
                -1, &st.stmt, nullptr) != kSQLITE_OK) {
            return;
        }
        g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
        g_sql.bind_text(st.stmt, 2, t_img.c_str(), (int)t_img.size(), kSQLITE_TRANSIENT);
        g_sql.bind_text(st.stmt, 3, t_file.c_str(), (int)t_file.size(), kSQLITE_TRANSIENT);
        g_sql.bind_text(st.stmt, 4, t_folder.c_str(), (int)t_folder.size(), kSQLITE_TRANSIENT);

        std::string mtype;
        scan(st.stmt, 2, [&](int64_t seq, const std::string& type, const std::string& plain) {
            if (type.empty()) {
                extract_searchable_from_json(plain, mtype);
                if (mtype != "image" && mtype != "file" && mtype != "folder") return;
            }
            out.emplace_back(seq, plain);
        });
    }

    struct WriteOp {
        int kind = 0; // 1=append, 2=update, 3=delete, 4=soft_delete
        int64_t seq = 0;
        std::string msg_id;
        double epoch = 0.0;
        bool has_epoch = false;
        double purge_after = 0.0;
        std::string msg_type;
        std::string json;
    };

    bool apply_ops(const std::string& target_id, const std::string& stem, const std::vector<WriteOp>& ops) {
        std::lock_guard<std::mutex> lk(mtx);
        if (!db || ops.empty()) return true;

        std::string th, sh;
        if (!index_of_locked("t", target_id, th) || !index_of_locked("s", stem, sh)) return false;

        if (g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr) != kSQLITE_OK) return false;

        bool ok = true;
        bool wrote_row = false;
        std::string enc, mh, tyh;
        for (const auto& op : ops) {
            if (op.kind == 1) {
                if (!fernet_encrypt_evp(key, reinterpret_cast<const uint8_t*>(op.json.data()), op.json.size(), enc) ||
                    !index_of_locked("m", op.msg_id, mh, false) ||
                    !index_of_locked("y", op.msg_type, tyh)) {
                    ok = false; break;
                }
                StmtGuard st;
                if (g_sql.prepare_v2(
                        db,
                        "INSERT INTO messages (target_id, stem, seq, msg_id, epoch, msg_type, payload) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", -1, &st.stmt, nullptr) != kSQLITE_OK) {
                    ok = false; break;
                }
                g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                g_sql.bind_text(st.stmt, 2, sh.c_str(), (int)sh.size(), kSQLITE_TRANSIENT);
                g_sql.bind_int64(st.stmt, 3, op.seq);
                if (mh.empty()) g_sql.bind_null(st.stmt, 4);
                else g_sql.bind_text(st.stmt, 4, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
                double b_ep = op.has_epoch ? bucket_epoch_day(op.epoch) : 0.0;
                if (b_ep > 0.0) g_sql.bind_double(st.stmt, 5, b_ep);
                else g_sql.bind_null(st.stmt, 5);
                g_sql.bind_text(st.stmt, 6, tyh.c_str(), (int)tyh.size(), kSQLITE_TRANSIENT);
                g_sql.bind_blob(st.stmt, 7, enc.data(), (int)enc.size(), kSQLITE_TRANSIENT);
                if (g_sql.step(st.stmt) != kSQLITE_DONE) { ok = false; break; }
                wrote_row = true;
            } else if (op.kind == 2) {
                if (!fernet_encrypt_evp(key, reinterpret_cast<const uint8_t*>(op.json.data()), op.json.size(), enc) ||
                    !index_of_locked("m", op.msg_id, mh, false) ||
                    !index_of_locked("y", op.msg_type, tyh)) {
                    ok = false; break;
                }
                StmtGuard st;
                if (g_sql.prepare_v2(
                        db,
                        "UPDATE messages SET msg_id = ?, epoch = ?, msg_type = ?, payload = ? "
                        "WHERE target_id = ? AND seq = ?", -1, &st.stmt, nullptr) != kSQLITE_OK) {
                    ok = false; break;
                }
                if (mh.empty()) g_sql.bind_null(st.stmt, 1);
                else g_sql.bind_text(st.stmt, 1, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
                double b_ep = op.has_epoch ? bucket_epoch_day(op.epoch) : 0.0;
                if (b_ep > 0.0) g_sql.bind_double(st.stmt, 2, b_ep);
                else g_sql.bind_null(st.stmt, 2);
                g_sql.bind_text(st.stmt, 3, tyh.c_str(), (int)tyh.size(), kSQLITE_TRANSIENT);
                g_sql.bind_blob(st.stmt, 4, enc.data(), (int)enc.size(), kSQLITE_TRANSIENT);
                g_sql.bind_text(st.stmt, 5, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                g_sql.bind_int64(st.stmt, 6, op.seq);
                if (g_sql.step(st.stmt) != kSQLITE_DONE) { ok = false; break; }
                if (g_sql.changes(db) == 0) {
                    StmtGuard ins;
                    if (g_sql.prepare_v2(
                            db,
                            "INSERT INTO messages (target_id, stem, seq, msg_id, epoch, msg_type, payload) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)", -1, &ins.stmt, nullptr) != kSQLITE_OK) {
                        ok = false; break;
                    }
                    g_sql.bind_text(ins.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(ins.stmt, 2, sh.c_str(), (int)sh.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_int64(ins.stmt, 3, op.seq);
                    if (mh.empty()) g_sql.bind_null(ins.stmt, 4);
                    else g_sql.bind_text(ins.stmt, 4, mh.c_str(), (int)mh.size(), kSQLITE_TRANSIENT);
                    if (b_ep > 0.0) g_sql.bind_double(ins.stmt, 5, b_ep);
                    else g_sql.bind_null(ins.stmt, 5);
                    g_sql.bind_text(ins.stmt, 6, tyh.c_str(), (int)tyh.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_blob(ins.stmt, 7, enc.data(), (int)enc.size(), kSQLITE_TRANSIENT);
                    if (g_sql.step(ins.stmt) != kSQLITE_DONE) { ok = false; break; }
                }
                wrote_row = true;
            } else if (op.kind == 3) {
                StmtGuard st;
                if (g_sql.prepare_v2(db, "DELETE FROM messages WHERE target_id = ? AND seq = ?", -1, &st.stmt, nullptr) != kSQLITE_OK) {
                    ok = false; break;
                }
                g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                g_sql.bind_int64(st.stmt, 2, op.seq);
                if (g_sql.step(st.stmt) != kSQLITE_DONE) { ok = false; break; }
            } else if (op.kind == 4) {
                if (!fernet_encrypt_evp(key, reinterpret_cast<const uint8_t*>(op.json.data()), op.json.size(), enc)) {
                    ok = false; break;
                }
                {
                    StmtGuard st;
                    if (g_sql.prepare_v2(db, "DELETE FROM messages WHERE target_id = ? AND seq = ?", -1, &st.stmt, nullptr) != kSQLITE_OK) {
                        ok = false; break;
                    }
                    g_sql.bind_text(st.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_int64(st.stmt, 2, op.seq);
                    if (g_sql.step(st.stmt) != kSQLITE_DONE) { ok = false; break; }
                }
                {
                    StmtGuard ins;
                    if (g_sql.prepare_v2(
                            db,
                            "INSERT INTO deleted_messages (target_id, stem, seq, purge_after, payload) "
                            "VALUES (?, ?, ?, ?, ?)", -1, &ins.stmt, nullptr) != kSQLITE_OK) {
                        ok = false; break;
                    }
                    double b_pa = bucket_epoch_day(op.purge_after);
                    g_sql.bind_text(ins.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(ins.stmt, 2, sh.c_str(), (int)sh.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_int64(ins.stmt, 3, op.seq);
                    g_sql.bind_double(ins.stmt, 4, b_pa > 0.0 ? b_pa : op.purge_after);
                    g_sql.bind_blob(ins.stmt, 5, enc.data(), (int)enc.size(), kSQLITE_TRANSIENT);
                    if (g_sql.step(ins.stmt) != kSQLITE_DONE) { ok = false; break; }
                }
                wrote_row = true;
            }
        }

        if (ok && wrote_row) {
            ok = save_conversation_locked(target_id, th, stem);
        }

        if (!ok) {
            g_sql.exec(db, "ROLLBACK;", nullptr, nullptr, nullptr);
            return false;
        }
        if (g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr) != kSQLITE_OK) {
            g_sql.exec(db, "ROLLBACK;", nullptr, nullptr, nullptr);
            return false;
        }

        // Sync C++ RAM cache idempotently for this peer if currently cached
        auto it = cache.find(target_id);
        if (it != cache.end()) {
            PeerCache& pc = it->second;
            pc.last_access_ms = steady_now_ms();
            for (const auto& op : ops) {
                if (op.kind == 1) {
                    bool exists = false;
                    for (const auto& r : pc.rows) {
                        if (r.seq == op.seq) { exists = true; break; }
                    }
                    if (!exists) {
                        CachedRow row(op.seq, op.msg_id, op.msg_type, op.epoch, op.json);
                        size_t b = row.mem_bytes();
                        pc.rows.push_back(std::move(row));
                        pc.est_bytes += b;
                        total_ram_bytes += b;
                        pc.total_count++;
                    }
                    if (op.seq + 1 > pc.next_seq) pc.next_seq = op.seq + 1;
                } else if (op.kind == 2) {
                    for (auto& r : pc.rows) {
                        if (r.seq == op.seq) {
                            size_t old_b = r.mem_bytes();
                            r.msg_id = op.msg_id;
                            r.msg_type = op.msg_type;
                            r.epoch = op.epoch;
                            r.json.set(op.json);
                            size_t new_b = r.mem_bytes();
                            total_ram_bytes = total_ram_bytes - std::min(total_ram_bytes, old_b) + new_b;
                            pc.est_bytes = pc.est_bytes - std::min(pc.est_bytes, old_b) + new_b;
                            break;
                        }
                    }
                } else if (op.kind == 3 || op.kind == 4) {
                    for (auto rit = pc.rows.begin(); rit != pc.rows.end(); ++rit) {
                        if (rit->seq == op.seq) {
                            size_t old_b = rit->mem_bytes();
                            pc.rows.erase(rit);
                            total_ram_bytes -= std::min(total_ram_bytes, old_b);
                            pc.est_bytes -= std::min(pc.est_bytes, old_b);
                            if (pc.total_count > 0) pc.total_count--;
                            break;
                        }
                    }
                }
            }
            pc.dirty_ops = std::max(0, pc.dirty_ops - (int)ops.size());
            evict_locked();
        }
        return true;
    }

    int64_t max_seq(const std::string& target_id) {
        std::lock_guard<std::mutex> lk(mtx);
        if (!db) return -1;
        return query_max_seq_locked(target_id);
    }

    bool delete_chat(const std::string& target_id, std::vector<std::string>& dropped_out) {
        std::lock_guard<std::mutex> lk(mtx);
        dropped_out.clear();
        if (!db) return false;
        std::string th;
        if (!index_of_locked("t", target_id, th)) return false;
        auto it = cache.find(target_id);
        if (it != cache.end()) {
            total_ram_bytes -= std::min(total_ram_bytes, it->second.est_bytes);
            cache.erase(it);
        }
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT payload FROM messages WHERE target_id = ?", -1, &sel.stmt, nullptr) == kSQLITE_OK) {
            g_sql.bind_text(sel.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            std::string plain;
            while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
                const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 0));
                int blen = g_sql.column_bytes(sel.stmt, 0);
                if (blob && blen > 0 && fernet_decrypt_evp(key, blob, (size_t)blen, plain)) {
                    dropped_out.push_back(plain);
                }
            }
        }
        StmtGuard seld;
        if (g_sql.prepare_v2(db, "SELECT payload FROM deleted_messages WHERE target_id = ?", -1, &seld.stmt, nullptr) == kSQLITE_OK) {
            g_sql.bind_text(seld.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            std::string plain;
            while (g_sql.step(seld.stmt) == kSQLITE_ROW) {
                const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(seld.stmt, 0));
                int blen = g_sql.column_bytes(seld.stmt, 0);
                if (blob && blen > 0 && fernet_decrypt_evp(key, blob, (size_t)blen, plain)) {
                    dropped_out.push_back(plain);
                }
            }
        }
        if (vaultipc::failed) return false;
        StmtGuard del;
        if (g_sql.prepare_v2(db, "DELETE FROM messages WHERE target_id = ?", -1, &del.stmt, nullptr) != kSQLITE_OK) return false;
        g_sql.bind_text(del.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
        g_sql.step(del.stmt);
        bool changed = g_sql.changes(db) > 0;
        StmtGuard deld;
        if (g_sql.prepare_v2(db, "DELETE FROM deleted_messages WHERE target_id = ?", -1, &deld.stmt, nullptr) == kSQLITE_OK) {
            g_sql.bind_text(deld.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            g_sql.step(deld.stmt);
            if (g_sql.changes(db) > 0) changed = true;
        }
        StmtGuard delc;
        if (g_sql.prepare_v2(db, "DELETE FROM conversations WHERE target_hash = ?", -1, &delc.stmt, nullptr) == kSQLITE_OK) {
            g_sql.bind_text(delc.stmt, 1, th.c_str(), (int)th.size(), kSQLITE_TRANSIENT);
            g_sql.step(delc.stmt);
        }
        for (auto sit = saved_convs.begin(); sit != saved_convs.end(); ) {
            if (sit->rfind(th + '\0', 0) == 0) sit = saved_convs.erase(sit);
            else ++sit;
        }
        return changed;
    }

    bool rename_target(const std::string& old_id, const std::string& new_id, const std::string& new_stem) {
        std::lock_guard<std::mutex> lk(mtx);
        if (!db || old_id.empty() || new_id.empty() || old_id == new_id) return false;
        std::string old_h, new_h, new_sh;
        if (!index_of_locked("t", old_id, old_h) ||
            !index_of_locked("t", new_id, new_h) ||
            !index_of_locked("s", new_stem, new_sh)) return false;

        if (g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr) != kSQLITE_OK) return false;
        int64_t old_cnt = 0;
        {
            StmtGuard st;
            if (g_sql.prepare_v2(db, "SELECT COUNT(*) FROM messages WHERE target_id = ?", -1, &st.stmt, nullptr) == kSQLITE_OK) {
                g_sql.bind_text(st.stmt, 1, old_h.c_str(), (int)old_h.size(), kSQLITE_TRANSIENT);
                if (g_sql.step(st.stmt) == kSQLITE_ROW) old_cnt = g_sql.column_int64(st.stmt, 0);
            }
        }
        if (old_cnt == 0) {
            g_sql.exec(db, "ROLLBACK;", nullptr, nullptr, nullptr);
            return false;
        }
        int64_t max_new = -1;
        {
            StmtGuard st;
            if (g_sql.prepare_v2(db, "SELECT COALESCE(MAX(seq), -1) FROM messages WHERE target_id = ?", -1, &st.stmt, nullptr) == kSQLITE_OK) {
                g_sql.bind_text(st.stmt, 1, new_h.c_str(), (int)new_h.size(), kSQLITE_TRANSIENT);
                if (g_sql.step(st.stmt) == kSQLITE_ROW) max_new = g_sql.column_int64(st.stmt, 0);
            }
        }
        bool ok = false;
        {
            StmtGuard upd;
            if (max_new >= 0) {
                if (g_sql.prepare_v2(
                        db, "UPDATE messages SET seq = seq + ?, target_id = ?, stem = ? WHERE target_id = ?",
                        -1, &upd.stmt, nullptr) == kSQLITE_OK) {
                    g_sql.bind_int64(upd.stmt, 1, max_new + 1);
                    g_sql.bind_text(upd.stmt, 2, new_h.c_str(), (int)new_h.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(upd.stmt, 3, new_sh.c_str(), (int)new_sh.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(upd.stmt, 4, old_h.c_str(), (int)old_h.size(), kSQLITE_TRANSIENT);
                    ok = (g_sql.step(upd.stmt) == kSQLITE_DONE);
                }
            } else {
                if (g_sql.prepare_v2(
                        db, "UPDATE messages SET target_id = ?, stem = ? WHERE target_id = ?",
                        -1, &upd.stmt, nullptr) == kSQLITE_OK) {
                    g_sql.bind_text(upd.stmt, 1, new_h.c_str(), (int)new_h.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(upd.stmt, 2, new_sh.c_str(), (int)new_sh.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(upd.stmt, 3, old_h.c_str(), (int)old_h.size(), kSQLITE_TRANSIENT);
                    ok = (g_sql.step(upd.stmt) == kSQLITE_DONE);
                }
            }
        }
        if (ok) {
            StmtGuard updd;
            if (max_new >= 0) {
                if (g_sql.prepare_v2(
                        db, "UPDATE deleted_messages SET seq = seq + ?, target_id = ?, stem = ? WHERE target_id = ?",
                        -1, &updd.stmt, nullptr) == kSQLITE_OK) {
                    g_sql.bind_int64(updd.stmt, 1, max_new + 1);
                    g_sql.bind_text(updd.stmt, 2, new_h.c_str(), (int)new_h.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(updd.stmt, 3, new_sh.c_str(), (int)new_sh.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(updd.stmt, 4, old_h.c_str(), (int)old_h.size(), kSQLITE_TRANSIENT);
                    g_sql.step(updd.stmt);
                }
            } else {
                if (g_sql.prepare_v2(
                        db, "UPDATE deleted_messages SET target_id = ?, stem = ? WHERE target_id = ?",
                        -1, &updd.stmt, nullptr) == kSQLITE_OK) {
                    g_sql.bind_text(updd.stmt, 1, new_h.c_str(), (int)new_h.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(updd.stmt, 2, new_sh.c_str(), (int)new_sh.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_text(updd.stmt, 3, old_h.c_str(), (int)old_h.size(), kSQLITE_TRANSIENT);
                    g_sql.step(updd.stmt);
                }
            }
            StmtGuard delc;
            if (g_sql.prepare_v2(db, "DELETE FROM conversations WHERE target_hash = ?", -1, &delc.stmt, nullptr) == kSQLITE_OK) {
                g_sql.bind_text(delc.stmt, 1, old_h.c_str(), (int)old_h.size(), kSQLITE_TRANSIENT);
                g_sql.step(delc.stmt);
            }
            for (auto sit = saved_convs.begin(); sit != saved_convs.end(); ) {
                if (sit->rfind(old_h + '\0', 0) == 0 || sit->rfind(new_h + '\0', 0) == 0) sit = saved_convs.erase(sit);
                else ++sit;
            }
            ok = save_conversation_locked(new_id, new_h, new_stem);
        }
        if (!ok || g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr) != kSQLITE_OK) {
            g_sql.exec(db, "ROLLBACK;", nullptr, nullptr, nullptr);
            return false;
        }
        for (const auto& k : {old_id, new_id}) {
            auto it = cache.find(k);
            if (it != cache.end()) {
                total_ram_bytes -= std::min(total_ram_bytes, it->second.est_bytes);
                cache.erase(it);
            }
        }
        return true;
    }

    // Purge expired rows from C++ RAM cache (returns affected target_ids, seqs to delete, dropped jsons)
    void purge_cached_ram(double cutoff, std::vector<std::string>& affected_out,
                          std::vector<std::pair<std::string, std::vector<int64_t>>>& del_seqs_out,
                          std::vector<std::string>& dropped_out) {
        std::lock_guard<std::mutex> lk(mtx);
        affected_out.clear();
        del_seqs_out.clear();
        dropped_out.clear();
        for (auto& kv : cache) {
            PeerCache& pc = kv.second;
            std::vector<int64_t> del_seqs;
            for (auto rit = pc.rows.begin(); rit != pc.rows.end(); ) {
                if (rit->epoch > 0.0 && rit->epoch < cutoff) {
                    size_t b = rit->mem_bytes();
                    del_seqs.push_back(rit->seq);
                    std::string plain;
                    if (rit->json.decrypt_to(plain)) dropped_out.push_back(std::move(plain));
                    rit = pc.rows.erase(rit);
                    total_ram_bytes -= std::min(total_ram_bytes, b);
                    pc.est_bytes -= std::min(pc.est_bytes, b);
                    if (pc.total_count > 0) pc.total_count--;
                } else {
                    ++rit;
                }
            }
            if (!del_seqs.empty()) {
                pc.dirty_ops += (int)del_seqs.size();
                affected_out.push_back(kv.first);
                del_seqs_out.emplace_back(kv.first, std::move(del_seqs));
            }
        }
    }

    int purge_older_than(double cutoff, const std::unordered_set<std::string>& exclude,
                         std::vector<std::string>& dropped_out) {
        std::lock_guard<std::mutex> lk(mtx);
        dropped_out.clear();
        if (!db) return 0;
        std::unordered_set<std::string> excl_hashes;
        for (const auto& t : exclude) {
            std::string th;
            if (index_of_locked("t", t, th)) excl_hashes.insert(std::move(th));
        }
        double bucket_cutoff = bucket_epoch_day(cutoff);
        StmtGuard sel;
        if (g_sql.prepare_v2(
                db,
                "SELECT id, target_id, epoch, payload FROM messages WHERE epoch IS NOT NULL AND epoch > 0 AND epoch <= ?",
                -1, &sel.stmt, nullptr) != kSQLITE_OK) return 0;
        g_sql.bind_double(sel.stmt, 1, bucket_cutoff);
        std::vector<int64_t> del_ids;
        std::unordered_set<std::string> touched_hashes;
        std::string plain, mid_tmp, mtype_tmp;
        while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
            int64_t id = g_sql.column_int64(sel.stmt, 0);
            const auto* th_c = g_sql.column_text(sel.stmt, 1);
            std::string th = th_c ? reinterpret_cast<const char*>(th_c) : "";
            if (excl_hashes.count(th)) continue;
            double col_ep = g_sql.column_double(sel.stmt, 2);
            const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 3));
            int blen = g_sql.column_bytes(sel.stmt, 3);
            if (!blob || blen <= 0) continue;
            if (!fernet_decrypt_evp(key, blob, (size_t)blen, plain)) continue;
            double exact_ep = 0.0;
            bool has_exact = false;
            extract_msg_meta_from_json(plain, mid_tmp, mtype_tmp, exact_ep, has_exact);
            double effective_ep = has_exact ? exact_ep : col_ep;
            if (effective_ep > 0.0 && effective_ep < cutoff) {
                del_ids.push_back(id);
                touched_hashes.insert(th);
                dropped_out.push_back(plain);
            }
            secure_zero(plain.data(), plain.size());
        }
        if (vaultipc::failed || del_ids.empty()) return 0;
        g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr);
        StmtGuard del;
        if (g_sql.prepare_v2(db, "DELETE FROM messages WHERE id = ?", -1, &del.stmt, nullptr) == kSQLITE_OK) {
            for (int64_t id : del_ids) {
                g_sql.reset(del.stmt);
                g_sql.bind_int64(del.stmt, 1, id);
                g_sql.step(del.stmt);
            }
        }
        g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr);
        // Prune matching rows in RAM cache in-place and refresh exact total_count for touched peers
        for (auto& kv : cache) {
            std::string th;
            if (!index_of_locked("t", kv.first, th) || !touched_hashes.count(th)) continue;
            PeerCache& pc = kv.second;
            for (auto rit = pc.rows.begin(); rit != pc.rows.end(); ) {
                if (rit->epoch > 0.0 && rit->epoch < cutoff) {
                    size_t b = rit->mem_bytes();
                    rit = pc.rows.erase(rit);
                    total_ram_bytes -= std::min(total_ram_bytes, b);
                    pc.est_bytes -= std::min(pc.est_bytes, b);
                } else {
                    ++rit;
                }
            }
            pc.total_count = std::max<int64_t>((int64_t)pc.rows.size(), query_total_count_locked(kv.first));
        }
        return (int)del_ids.size();
    }

    int purge_groups(const std::unordered_set<std::string>& keep_stems_lower) {
        std::lock_guard<std::mutex> lk(mtx);
        if (!db) return 0;
        std::vector<std::string> drop_hashes;
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT target_hash, meta FROM conversations", -1, &sel.stmt, nullptr) == kSQLITE_OK) {
            std::string plain, tid, stem;
            while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
                const auto* h_c = g_sql.column_text(sel.stmt, 0);
                const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 1));
                int blen = g_sql.column_bytes(sel.stmt, 1);
                if (!h_c || !blob || blen <= 0) continue;
                if (!fernet_decrypt_evp(key, blob, (size_t)blen, plain)) continue;
                bool parsed = extract_conv_meta_from_json(plain, tid, stem);
                secure_zero(plain.data(), plain.size());
                if (!parsed) continue;
                std::string low = stem;
                std::transform(low.begin(), low.end(), low.begin(), [](unsigned char c) { return (char)std::tolower(c); });
                if (low.rfind("group-", 0) == 0 && !keep_stems_lower.count(low)) {
                    drop_hashes.emplace_back(reinterpret_cast<const char*>(h_c));
                }
            }
        }
        if (vaultipc::failed || drop_hashes.empty()) return 0;
        g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr);
        StmtGuard delm, deld, delc;
        if (g_sql.prepare_v2(db, "DELETE FROM messages WHERE target_id = ?", -1, &delm.stmt, nullptr) == kSQLITE_OK &&
            g_sql.prepare_v2(db, "DELETE FROM deleted_messages WHERE target_id = ?", -1, &deld.stmt, nullptr) == kSQLITE_OK &&
            g_sql.prepare_v2(db, "DELETE FROM conversations WHERE target_hash = ?", -1, &delc.stmt, nullptr) == kSQLITE_OK) {
            for (const auto& h : drop_hashes) {
                g_sql.reset(delm.stmt);
                g_sql.bind_text(delm.stmt, 1, h.c_str(), (int)h.size(), kSQLITE_TRANSIENT);
                g_sql.step(delm.stmt);
                g_sql.reset(deld.stmt);
                g_sql.bind_text(deld.stmt, 1, h.c_str(), (int)h.size(), kSQLITE_TRANSIENT);
                g_sql.step(deld.stmt);
                g_sql.reset(delc.stmt);
                g_sql.bind_text(delc.stmt, 1, h.c_str(), (int)h.size(), kSQLITE_TRANSIENT);
                g_sql.step(delc.stmt);
                for (auto sit = saved_convs.begin(); sit != saved_convs.end(); ) {
                    if (sit->rfind(h + '\0', 0) == 0) sit = saved_convs.erase(sit);
                    else ++sit;
                }
            }
        }
        g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr);
        for (auto it = cache.begin(); it != cache.end(); ) {
            std::string low = it->first;
            std::transform(low.begin(), low.end(), low.begin(), [](unsigned char c) { return (char)std::tolower(c); });
            if (low.rfind("group-", 0) == 0 && !keep_stems_lower.count(low)) {
                total_ram_bytes -= std::min(total_ram_bytes, it->second.est_bytes);
                it = cache.erase(it);
            } else {
                ++it;
            }
        }
        return (int)drop_hashes.size();
    }

    void cleanup_orphan_conversations_locked() {
        g_sql.exec(
            db,
            "DELETE FROM conversations WHERE target_hash NOT IN ("
            "  SELECT DISTINCT target_id FROM messages "
            "  UNION "
            "  SELECT DISTINCT target_id FROM deleted_messages"
            ");",
            nullptr, nullptr, nullptr);
        saved_convs.clear();
    }

    void vacuum_db_locked() {
        g_sql.exec(db, "PRAGMA wal_checkpoint(TRUNCATE);", nullptr, nullptr, nullptr);
        g_sql.exec(db, "VACUUM;", nullptr, nullptr, nullptr);
        g_sql.exec(db, "PRAGMA wal_checkpoint(TRUNCATE);", nullptr, nullptr, nullptr);
    }

    void deferred_deleted_stats(int64_t& count_out, double& oldest_deleted_out, double& next_purge_out) {
        std::lock_guard<std::mutex> lk(mtx);
        count_out = 0;
        oldest_deleted_out = 0.0;
        next_purge_out = 0.0;
        if (!db) return;
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT purge_after, payload FROM deleted_messages", -1, &sel.stmt, nullptr) != kSQLITE_OK) {
            return;
        }
        std::string plain;
        while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
            double col_pa = g_sql.column_double(sel.stmt, 0);
            const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 1));
            int blen = g_sql.column_bytes(sel.stmt, 1);
            count_out++;
            double del_at = 0.0, pa = 0.0;
            if (blob && blen > 0 && fernet_decrypt_evp(key, blob, (size_t)blen, plain)) {
                extract_deleted_meta_from_json(plain, del_at, pa);
                secure_zero(plain.data(), plain.size());
            }
            if (pa <= 0.0) pa = col_pa;
            if (del_at > 0.0 && (oldest_deleted_out == 0.0 || del_at < oldest_deleted_out)) {
                oldest_deleted_out = del_at;
            }
            if (pa > 0.0 && (next_purge_out == 0.0 || pa < next_purge_out)) {
                next_purge_out = pa;
            }
        }
    }

    int purge_expired_deleted(double now_epoch, std::vector<std::string>& dropped_out) {
        std::lock_guard<std::mutex> lk(mtx);
        dropped_out.clear();
        if (!db) return 0;
        double upper_bucket = bucket_epoch_day(now_epoch) + 86400.0;
        StmtGuard sel;
        if (g_sql.prepare_v2(
                db,
                "SELECT id, purge_after, payload FROM deleted_messages WHERE purge_after <= ?",
                -1, &sel.stmt, nullptr) != kSQLITE_OK) return 0;
        g_sql.bind_double(sel.stmt, 1, upper_bucket);
        std::vector<int64_t> del_ids;
        std::string plain;
        while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
            int64_t id = g_sql.column_int64(sel.stmt, 0);
            double col_pa = g_sql.column_double(sel.stmt, 1);
            const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 2));
            int blen = g_sql.column_bytes(sel.stmt, 2);
            double del_at = 0.0, exact_pa = 0.0;
            bool dec_ok = (blob && blen > 0 && fernet_decrypt_evp(key, blob, (size_t)blen, plain));
            if (dec_ok) extract_deleted_meta_from_json(plain, del_at, exact_pa);
            double eff_pa = (exact_pa > 0.0) ? exact_pa : col_pa;
            if (eff_pa <= now_epoch) {
                del_ids.push_back(id);
                if (dec_ok) dropped_out.push_back(plain);
            }
            if (dec_ok) secure_zero(plain.data(), plain.size());
        }
        if (vaultipc::failed || del_ids.empty()) return 0;
        g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr);
        StmtGuard del;
        if (g_sql.prepare_v2(db, "DELETE FROM deleted_messages WHERE id = ?", -1, &del.stmt, nullptr) == kSQLITE_OK) {
            for (int64_t id : del_ids) {
                g_sql.reset(del.stmt);
                g_sql.bind_int64(del.stmt, 1, id);
                g_sql.step(del.stmt);
            }
        }
        cleanup_orphan_conversations_locked();
        g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr);
        vacuum_db_locked();
        return (int)del_ids.size();
    }

    int purge_all_deleted(std::vector<std::string>& dropped_out) {
        std::lock_guard<std::mutex> lk(mtx);
        dropped_out.clear();
        if (!db) return 0;
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT payload FROM deleted_messages", -1, &sel.stmt, nullptr) == kSQLITE_OK) {
            std::string plain;
            while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
                const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 0));
                int blen = g_sql.column_bytes(sel.stmt, 0);
                if (blob && blen > 0 && fernet_decrypt_evp(key, blob, (size_t)blen, plain)) {
                    dropped_out.push_back(plain);
                    secure_zero(plain.data(), plain.size());
                }
            }
        }
        if (vaultipc::failed) return 0;
        g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr);
        g_sql.exec(db, "DELETE FROM deleted_messages;", nullptr, nullptr, nullptr);
        int removed = g_sql.changes(db);
        cleanup_orphan_conversations_locked();
        g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr);
        if (removed > 0) vacuum_db_locked();
        return removed;
    }

    int update_deleted_retention(int new_days, double now_epoch, std::vector<std::string>& dropped_out) {
        std::lock_guard<std::mutex> lk(mtx);
        dropped_out.clear();
        if (!db) return 0;
        struct UpdRow { int64_t id; double bucket_pa; std::string enc; };
        std::vector<int64_t> del_ids;
        std::vector<UpdRow> upd_rows;
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT id, purge_after, payload FROM deleted_messages", -1, &sel.stmt, nullptr) != kSQLITE_OK) {
            return 0;
        }
        std::string plain, enc;
        while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
            int64_t id = g_sql.column_int64(sel.stmt, 0);
            const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 2));
            int blen = g_sql.column_bytes(sel.stmt, 2);
            if (!blob || blen <= 0) continue;
            if (!fernet_decrypt_evp(key, blob, (size_t)blen, plain)) continue;
            double del_at = 0.0, old_pa = 0.0;
            extract_deleted_meta_from_json(plain, del_at, old_pa);
            double base_ts = (del_at > 0.0) ? del_at : now_epoch;
            double new_pa = base_ts + (double)std::max(0, new_days) * 86400.0;
            if (new_days <= 0 || new_pa <= now_epoch) {
                del_ids.push_back(id);
                dropped_out.push_back(plain);
            } else {
                std::string updated_js = replace_purge_after_in_json(plain, new_pa);
                if (fernet_encrypt_evp(key, reinterpret_cast<const uint8_t*>(updated_js.data()), updated_js.size(), enc)) {
                    double b_pa = bucket_epoch_day(new_pa);
                    upd_rows.push_back(UpdRow{id, b_pa > 0.0 ? b_pa : new_pa, enc});
                }
                secure_zero(updated_js.data(), updated_js.size());
            }
            secure_zero(plain.data(), plain.size());
        }
        if (vaultipc::failed) return 0;
        if (del_ids.empty() && upd_rows.empty()) return 0;
        g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr);
        if (!del_ids.empty()) {
            StmtGuard del;
            if (g_sql.prepare_v2(db, "DELETE FROM deleted_messages WHERE id = ?", -1, &del.stmt, nullptr) == kSQLITE_OK) {
                for (int64_t id : del_ids) {
                    g_sql.reset(del.stmt);
                    g_sql.bind_int64(del.stmt, 1, id);
                    g_sql.step(del.stmt);
                }
            }
            cleanup_orphan_conversations_locked();
        }
        if (!upd_rows.empty()) {
            StmtGuard upd;
            if (g_sql.prepare_v2(db, "UPDATE deleted_messages SET purge_after = ?, payload = ? WHERE id = ?", -1, &upd.stmt, nullptr) == kSQLITE_OK) {
                for (const auto& u : upd_rows) {
                    g_sql.reset(upd.stmt);
                    g_sql.bind_double(upd.stmt, 1, u.bucket_pa);
                    g_sql.bind_blob(upd.stmt, 2, u.enc.data(), (int)u.enc.size(), kSQLITE_TRANSIENT);
                    g_sql.bind_int64(upd.stmt, 3, u.id);
                    g_sql.step(upd.stmt);
                }
            }
        }
        g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr);
        if (!del_ids.empty()) vacuum_db_locked();
        return (int)del_ids.size();
    }

    void export_all(std::vector<std::pair<std::string, std::vector<std::string>>>& out) {
        std::lock_guard<std::mutex> lk(mtx);
        out.clear();
        if (!db) return;
        std::vector<std::pair<std::string, std::string>> targets; // (stem, target_hash)
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT target_hash, meta FROM conversations", -1, &sel.stmt, nullptr) == kSQLITE_OK) {
            std::string plain, tid, stem;
            while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
                const auto* h_c = g_sql.column_text(sel.stmt, 0);
                const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 1));
                int blen = g_sql.column_bytes(sel.stmt, 1);
                if (!h_c || !blob || blen <= 0) continue;
                if (!fernet_decrypt_evp(key, blob, (size_t)blen, plain)) continue;
                bool parsed = extract_conv_meta_from_json(plain, tid, stem);
                secure_zero(plain.data(), plain.size());
                if (parsed && !stem.empty()) {
                    targets.emplace_back(stem, reinterpret_cast<const char*>(h_c));
                }
            }
        }
        if (vaultipc::failed) return;
        std::sort(targets.begin(), targets.end());
        for (const auto& ts : targets) {
            std::vector<std::pair<int64_t, std::string>> merged;
            {
                StmtGuard rows;
                if (g_sql.prepare_v2(db, "SELECT seq, '', payload FROM messages WHERE target_id = ? ORDER BY seq ASC", -1, &rows.stmt, nullptr) == kSQLITE_OK) {
                    g_sql.bind_text(rows.stmt, 1, ts.second.c_str(), (int)ts.second.size(), kSQLITE_TRANSIENT);
                    scan(rows.stmt, 2, [&](int64_t seq, const std::string&, const std::string& plain) {
                        merged.emplace_back(seq, plain);
                    });
                    if (vaultipc::failed) return;
                }
            }
            {
                StmtGuard drows;
                if (g_sql.prepare_v2(db, "SELECT seq, '', payload FROM deleted_messages WHERE target_id = ? ORDER BY seq ASC", -1, &drows.stmt, nullptr) == kSQLITE_OK) {
                    g_sql.bind_text(drows.stmt, 1, ts.second.c_str(), (int)ts.second.size(), kSQLITE_TRANSIENT);
                    scan(drows.stmt, 2, [&](int64_t seq, const std::string&, const std::string& plain) {
                        merged.emplace_back(seq, plain);
                    });
                    if (vaultipc::failed) return;
                }
            }
            if (!merged.empty()) {
                std::stable_sort(merged.begin(), merged.end(),
                                 [](const auto& a, const auto& b) { return a.first < b.first; });
                std::vector<std::string> jsons;
                jsons.reserve(merged.size());
                for (auto& p : merged) jsons.push_back(std::move(p.second));
                out.emplace_back(ts.first, std::move(jsons));
            }
        }
    }
};

// =========================================================================
// 4b. Protected Native RAM Store for Ephemeral (Incognito) Chats
// =========================================================================

struct EphemeralRow {
    std::string msg_id;
    ProtectedText json;

    EphemeralRow() = default;
    EphemeralRow(EphemeralRow&&) noexcept = default;
    EphemeralRow& operator=(EphemeralRow&&) noexcept = default;
    EphemeralRow(const EphemeralRow&) = delete;
    EphemeralRow& operator=(const EphemeralRow&) = delete;
    ~EphemeralRow() {
        if (!msg_id.empty()) secure_zero(msg_id.data(), msg_id.size());
    }
};

struct EphemeralStore {
    std::mutex mtx;
    std::unordered_map<std::string, std::vector<EphemeralRow>> chats;

    bool append(const std::string& target_id, const std::string& msg_id, const std::string& plain_json,
                bool& has_prev_out, std::string& prev_json_out) {
        std::lock_guard<std::mutex> lk(mtx);
        has_prev_out = false;
        prev_json_out.clear();
        EphemeralRow row;
        row.msg_id = msg_id;
        if (!row.json.set(plain_json)) return false;
        auto& vec = chats[target_id];
        if (!vec.empty()) has_prev_out = vec.back().json.decrypt_to(prev_json_out);
        vec.push_back(std::move(row));
        return true;
    }

    void messages(const std::string& target_id, std::vector<std::string>& out) {
        std::lock_guard<std::mutex> lk(mtx);
        out.clear();
        auto it = chats.find(target_id);
        if (it == chats.end()) return;
        out.reserve(it->second.size());
        std::string plain;
        for (const auto& r : it->second) {
            if (r.json.decrypt_to(plain)) out.push_back(std::move(plain));
            plain.clear();
        }
    }

    int64_t count(const std::string& target_id) {
        std::lock_guard<std::mutex> lk(mtx);
        auto it = chats.find(target_id);
        return (it == chats.end()) ? 0 : (int64_t)it->second.size();
    }

    bool find(const std::string& target_id, const std::string& msg_id, bool newest_first, std::string& out) {
        std::lock_guard<std::mutex> lk(mtx);
        out.clear();
        auto it = chats.find(target_id);
        if (it == chats.end() || msg_id.empty()) return false;
        const auto& vec = it->second;
        if (newest_first) {
            for (auto rit = vec.rbegin(); rit != vec.rend(); ++rit) {
                if (rit->msg_id == msg_id) return rit->json.decrypt_to(out);
            }
        } else {
            for (const auto& r : vec) {
                if (r.msg_id == msg_id) return r.json.decrypt_to(out);
            }
        }
        return false;
    }

    bool find_any(const std::string& msg_id, std::string& tid_out, std::string& json_out) {
        std::lock_guard<std::mutex> lk(mtx);
        tid_out.clear();
        json_out.clear();
        if (msg_id.empty()) return false;
        for (const auto& kv : chats) {
            for (auto rit = kv.second.rbegin(); rit != kv.second.rend(); ++rit) {
                if (rit->msg_id == msg_id) {
                    tid_out = kv.first;
                    return rit->json.decrypt_to(json_out);
                }
            }
        }
        return false;
    }

    bool update(const std::string& target_id, const std::string& old_mid, const std::string& old_json,
                const std::string& new_mid, const std::string& new_json) {
        std::lock_guard<std::mutex> lk(mtx);
        auto it = chats.find(target_id);
        if (it == chats.end()) return false;
        for (auto rit = it->second.rbegin(); rit != it->second.rend(); ++rit) {
            bool matched = !old_mid.empty() ? (rit->msg_id == old_mid)
                                            : (!old_json.empty() && rit->json.equals_plain(old_json));
            if (matched) {
                if (!rit->json.set(new_json)) return false;
                rit->msg_id = new_mid;
                return true;
            }
        }
        return false;
    }

    bool remove(const std::string& target_id, const std::string& msg_id, const std::string& match_json) {
        std::lock_guard<std::mutex> lk(mtx);
        auto it = chats.find(target_id);
        if (it == chats.end()) return false;
        for (auto rit = it->second.rbegin(); rit != it->second.rend(); ++rit) {
            bool matched = !msg_id.empty() ? (rit->msg_id == msg_id)
                                           : (!match_json.empty() && rit->json.equals_plain(match_json));
            if (matched) {
                it->second.erase(std::next(rit).base());
                return true;
            }
        }
        return false;
    }

    bool remove_chat(const std::string& target_id) {
        std::lock_guard<std::mutex> lk(mtx);
        return chats.erase(target_id) > 0;
    }

    bool rename_chat(const std::string& old_id, const std::string& new_id) {
        std::lock_guard<std::mutex> lk(mtx);
        auto it = chats.find(old_id);
        if (it == chats.end()) return false;
        auto& dst = chats[new_id];
        for (auto& r : it->second) dst.push_back(std::move(r));
        chats.erase(it);
        return true;
    }

    void search(const std::string& target_id, const std::string& query, bool fuzzy, std::vector<std::string>& out) {
        std::lock_guard<std::mutex> lk(mtx);
        out.clear();
        auto it = chats.find(target_id);
        if (it == chats.end() || query.empty()) return;
        CompiledQuery cq(query, fuzzy);
        if (cq.q.empty()) return;
        std::string plain, mtype;
        std::vector<int> prev, curr;
        for (const auto& r : it->second) {
            if (!r.json.decrypt_to(plain)) continue;
            std::string searchable = extract_searchable_from_json(plain, mtype);
            if (cq.match(searchable, prev, curr)) out.push_back(plain);
            secure_zero(plain.data(), plain.size());
            plain.clear();
        }
    }

    void stats(size_t& chat_cnt, size_t& msg_cnt, bool& all_protected) {
        std::lock_guard<std::mutex> lk(mtx);
        chat_cnt = chats.size();
        msg_cnt = 0;
        all_protected = false;
        for (const auto& kv : chats) {
            for (const auto& r : kv.second) {
                msg_cnt++;
                if (r.json.is_encrypted()) all_protected = true;
            }
        }
    }
};

// =========================================================================
// 5. Python C-API Bindings
// =========================================================================

constexpr const char* CAP_ENGINE = "ginkgo.data.HistoryEngine";
constexpr const char* CAP_EPHEMERAL = "ginkgo.data.EphemeralStore";

static void engine_dtor(PyObject* cap) {
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) { PyErr_Clear(); return; }
    delete eng;
}

static void ephemeral_dtor(PyObject* cap) {
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) { PyErr_Clear(); return; }
    delete store;
}

static PyObject* py_fernet_encrypt(PyObject*, PyObject* args) {
    const char *k, *pt;
    Py_ssize_t klen, ptlen;
    if (!PyArg_ParseTuple(args, "y#y#", &k, &klen, &pt, &ptlen)) return nullptr;
    if (klen != 32) { PyErr_SetString(PyExc_ValueError, "key must be 32 bytes"); return nullptr; }
    Key32 key(reinterpret_cast<const uint8_t*>(k));
    std::string tok;
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = fernet_encrypt_evp(key, reinterpret_cast<const uint8_t*>(pt), (size_t)ptlen, tok);
    Py_END_ALLOW_THREADS
    if (!ok) { PyErr_SetString(PyExc_RuntimeError, "OpenSSL EVP Fernet encrypt failed"); return nullptr; }
    return PyBytes_FromStringAndSize(tok.data(), (Py_ssize_t)tok.size());
}

static PyObject* py_fernet_decrypt(PyObject*, PyObject* args) {
    const char *k, *tok;
    Py_ssize_t klen, toklen;
    if (!PyArg_ParseTuple(args, "y#y#", &k, &klen, &tok, &toklen)) return nullptr;
    if (klen != 32) { PyErr_SetString(PyExc_ValueError, "key must be 32 bytes"); return nullptr; }
    Key32 key(reinterpret_cast<const uint8_t*>(k));
    std::string pt;
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = fernet_decrypt_evp(key, reinterpret_cast<const uint8_t*>(tok), (size_t)toklen, pt);
    Py_END_ALLOW_THREADS
    if (!ok) Py_RETURN_NONE;
    PyObject* out = PyBytes_FromStringAndSize(pt.data(), (Py_ssize_t)pt.size());
    secure_zero(pt.data(), pt.size());
    return out;
}

static bool rekey_history_db_subkeys(const std::string& path, const uint8_t* raw_master32, bool to_subkeys) {
    if (!g_sql.ensure_loaded() || (raw_master32 && !g_ssl.ensure_loaded())) return false;
    Key32 master;
    master.remote = !raw_master32;
    if (raw_master32) std::memcpy(master.b.data(), raw_master32, 32);

    // Ensure schema is at least v2 before rekeying
    {
        HistoryEngine pre;
        if (!pre.open(path, raw_master32, !to_subkeys)) return false;
        pre.close();
    }

    Key32 old_hist, old_idx, new_hist, new_idx;
    if (!derive_domain_subkey(master, to_subkeys ? vaultipc::DomainUnified : vaultipc::DomainHistory, old_hist) ||
        !derive_domain_subkey(master, to_subkeys ? vaultipc::DomainUnified : vaultipc::DomainIndex, old_idx) ||
        !derive_domain_subkey(master, to_subkeys ? vaultipc::DomainHistory : vaultipc::DomainUnified, new_hist) ||
        !derive_domain_subkey(master, to_subkeys ? vaultipc::DomainIndex : vaultipc::DomainUnified, new_idx)) {
        return false;
    }

    sqlite3* db = nullptr;
    int flags = kSQLITE_OPEN_READWRITE | kSQLITE_OPEN_FULLMUTEX;
    if (g_sql.open_v2(path.c_str(), &db, flags, nullptr) != kSQLITE_OK || !db) {
        if (db) g_sql.close_v2(db);
        return false;
    }
    struct DbClose { sqlite3* d; ~DbClose() { if (d) g_sql.close_v2(d); } } guard{db};
    g_sql.exec(db, "PRAGMA busy_timeout=15000;", nullptr, nullptr, nullptr);

    int64_t ver = 0;
    {
        StmtGuard pv;
        if (g_sql.prepare_v2(db, "PRAGMA user_version;", -1, &pv.stmt, nullptr) == kSQLITE_OK &&
            g_sql.step(pv.stmt) == kSQLITE_ROW) {
            ver = g_sql.column_int64(pv.stmt, 0);
        }
    }
    int64_t target_ver = to_subkeys ? 3 : 2;
    if (ver == target_ver) return true;

    if (g_sql.exec(db, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr) != kSQLITE_OK) return false;
    bool ok = true;

    // 1. Read & decrypt conversations map: old_hash -> (tid, stem)
    struct ConvEntry { std::string old_hash, tid, stem, new_hash, new_sh, new_meta; };
    std::vector<ConvEntry> convs;
    std::unordered_map<std::string, size_t> old_hash_to_conv;
    {
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT target_hash, meta FROM conversations;", -1, &sel.stmt, nullptr) != kSQLITE_OK) {
            ok = false;
        } else {
            std::string plain;
            while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
                const auto* hc = g_sql.column_text(sel.stmt, 0);
                const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 1));
                int blen = g_sql.column_bytes(sel.stmt, 1);
                if (!hc || !blob || blen <= 0) continue;
                if (!fernet_decrypt_evp(old_hist, blob, (size_t)blen, plain)) {
                    ok = false; break;
                }
                ConvEntry ce;
                ce.old_hash = reinterpret_cast<const char*>(hc);
                bool parsed = extract_conv_meta_from_json(plain, ce.tid, ce.stem);
                if (!parsed ||
                    !fernet_index_token(new_idx, "t", ce.tid, ce.new_hash) ||
                    !fernet_index_token(new_idx, "s", ce.stem, ce.new_sh) ||
                    !fernet_encrypt_evp(new_hist, reinterpret_cast<const uint8_t*>(plain.data()), plain.size(), ce.new_meta)) {
                    secure_zero(plain.data(), plain.size());
                    ok = false; break;
                }
                secure_zero(plain.data(), plain.size());
                old_hash_to_conv[ce.old_hash] = convs.size();
                convs.push_back(std::move(ce));
            }
        }
    }

    // 2. Read, decrypt, and re-encrypt all messages
    struct MsgRekey { int64_t id; std::string th, sh, mh, tyh, payload; };
    std::vector<MsgRekey> msg_updates;
    if (ok) {
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT id, target_id, payload FROM messages;", -1, &sel.stmt, nullptr) != kSQLITE_OK) {
            ok = false;
        } else {
            std::string plain, mid, mtype;
            double ep = 0.0;
            bool has_ep = false;
            while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
                int64_t id = g_sql.column_int64(sel.stmt, 0);
                const auto* th_c = g_sql.column_text(sel.stmt, 1);
                const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 2));
                int blen = g_sql.column_bytes(sel.stmt, 2);
                if (!th_c || !blob || blen <= 0) { ok = false; break; }
                auto cit = old_hash_to_conv.find(reinterpret_cast<const char*>(th_c));
                if (cit == old_hash_to_conv.end()) { ok = false; break; }
                if (!fernet_decrypt_evp(old_hist, blob, (size_t)blen, plain)) { ok = false; break; }
                extract_msg_meta_from_json(plain, mid, mtype, ep, has_ep);
                if (mtype.empty()) mtype = "text";
                MsgRekey u;
                u.id = id;
                u.th = convs[cit->second].new_hash;
                u.sh = convs[cit->second].new_sh;
                if (!mid.empty() && !fernet_index_token(new_idx, "m", mid, u.mh)) { ok = false; }
                if (ok && !mtype.empty() && !fernet_index_token(new_idx, "y", mtype, u.tyh)) { ok = false; }
                if (ok && !fernet_encrypt_evp(new_hist, reinterpret_cast<const uint8_t*>(plain.data()), plain.size(), u.payload)) { ok = false; }
                secure_zero(plain.data(), plain.size());
                if (!ok) break;
                msg_updates.push_back(std::move(u));
            }
        }
    }

    // 2b. Read, decrypt, and re-encrypt all deferred deleted_messages
    struct DelRekey { int64_t id; std::string th, sh, payload; };
    std::vector<DelRekey> del_updates;
    if (ok) {
        StmtGuard sel;
        if (g_sql.prepare_v2(db, "SELECT id, target_id, payload FROM deleted_messages;", -1, &sel.stmt, nullptr) == kSQLITE_OK) {
            std::string plain;
            while (g_sql.step(sel.stmt) == kSQLITE_ROW) {
                int64_t id = g_sql.column_int64(sel.stmt, 0);
                const auto* th_c = g_sql.column_text(sel.stmt, 1);
                const auto* blob = static_cast<const uint8_t*>(g_sql.column_blob(sel.stmt, 2));
                int blen = g_sql.column_bytes(sel.stmt, 2);
                if (!th_c || !blob || blen <= 0) { ok = false; break; }
                auto cit = old_hash_to_conv.find(reinterpret_cast<const char*>(th_c));
                if (cit == old_hash_to_conv.end()) { ok = false; break; }
                if (!fernet_decrypt_evp(old_hist, blob, (size_t)blen, plain)) { ok = false; break; }
                DelRekey u;
                u.id = id;
                u.th = convs[cit->second].new_hash;
                u.sh = convs[cit->second].new_sh;
                if (!fernet_encrypt_evp(new_hist, reinterpret_cast<const uint8_t*>(plain.data()), plain.size(), u.payload)) { ok = false; }
                secure_zero(plain.data(), plain.size());
                if (!ok) break;
                del_updates.push_back(std::move(u));
            }
        }
    }

    // 3. Apply updates atomically
    if (ok) {
        if (g_sql.exec(db, "DELETE FROM conversations;", nullptr, nullptr, nullptr) != kSQLITE_OK) ok = false;
        StmtGuard insc;
        if (ok && g_sql.prepare_v2(db, "INSERT INTO conversations (target_hash, meta) VALUES (?, ?);", -1, &insc.stmt, nullptr) != kSQLITE_OK) ok = false;
        for (size_t i = 0; ok && i < convs.size(); ++i) {
            g_sql.reset(insc.stmt);
            g_sql.clear_bindings(insc.stmt);
            g_sql.bind_text(insc.stmt, 1, convs[i].new_hash.c_str(), (int)convs[i].new_hash.size(), kSQLITE_TRANSIENT);
            g_sql.bind_blob(insc.stmt, 2, convs[i].new_meta.data(), (int)convs[i].new_meta.size(), kSQLITE_TRANSIENT);
            if (g_sql.step(insc.stmt) != kSQLITE_DONE) ok = false;
        }
        StmtGuard updm;
        if (ok && g_sql.prepare_v2(db, "UPDATE messages SET target_id = ?, stem = ?, msg_id = ?, msg_type = ?, payload = ? WHERE id = ?;", -1, &updm.stmt, nullptr) != kSQLITE_OK) ok = false;
        for (size_t i = 0; ok && i < msg_updates.size(); ++i) {
            const auto& u = msg_updates[i];
            g_sql.reset(updm.stmt);
            g_sql.clear_bindings(updm.stmt);
            g_sql.bind_text(updm.stmt, 1, u.th.c_str(), (int)u.th.size(), kSQLITE_TRANSIENT);
            g_sql.bind_text(updm.stmt, 2, u.sh.c_str(), (int)u.sh.size(), kSQLITE_TRANSIENT);
            if (u.mh.empty()) g_sql.bind_null(updm.stmt, 3);
            else g_sql.bind_text(updm.stmt, 3, u.mh.c_str(), (int)u.mh.size(), kSQLITE_TRANSIENT);
            g_sql.bind_text(updm.stmt, 4, u.tyh.c_str(), (int)u.tyh.size(), kSQLITE_TRANSIENT);
            g_sql.bind_blob(updm.stmt, 5, u.payload.data(), (int)u.payload.size(), kSQLITE_TRANSIENT);
            g_sql.bind_int64(updm.stmt, 6, u.id);
            if (g_sql.step(updm.stmt) != kSQLITE_DONE) ok = false;
        }
        if (ok && !del_updates.empty()) {
            StmtGuard updd;
            if (g_sql.prepare_v2(db, "UPDATE deleted_messages SET target_id = ?, stem = ?, payload = ? WHERE id = ?;", -1, &updd.stmt, nullptr) != kSQLITE_OK) ok = false;
            for (size_t i = 0; ok && i < del_updates.size(); ++i) {
                const auto& u = del_updates[i];
                g_sql.reset(updd.stmt);
                g_sql.clear_bindings(updd.stmt);
                g_sql.bind_text(updd.stmt, 1, u.th.c_str(), (int)u.th.size(), kSQLITE_TRANSIENT);
                g_sql.bind_text(updd.stmt, 2, u.sh.c_str(), (int)u.sh.size(), kSQLITE_TRANSIENT);
                g_sql.bind_blob(updd.stmt, 3, u.payload.data(), (int)u.payload.size(), kSQLITE_TRANSIENT);
                g_sql.bind_int64(updd.stmt, 4, u.id);
                if (g_sql.step(updd.stmt) != kSQLITE_DONE) ok = false;
            }
        }
        if (ok) {
            const char* set_ver = to_subkeys ? "PRAGMA user_version = 3;" : "PRAGMA user_version = 2;";
            if (g_sql.exec(db, set_ver, nullptr, nullptr, nullptr) != kSQLITE_OK) ok = false;
        }
    }

    if (!ok || vaultipc::failed || g_sql.exec(db, "COMMIT;", nullptr, nullptr, nullptr) != kSQLITE_OK) {
        g_sql.exec(db, "ROLLBACK;", nullptr, nullptr, nullptr);
        return false;
    }
    g_sql.exec(db, "PRAGMA wal_checkpoint(TRUNCATE);", nullptr, nullptr, nullptr);
    g_sql.exec(db, "VACUUM;", nullptr, nullptr, nullptr);
    g_sql.exec(db, "PRAGMA wal_checkpoint(TRUNCATE);", nullptr, nullptr, nullptr);
    return true;
}

static PyObject* py_vault_call(PyObject*, PyObject* args) {
    const char* input;
    Py_ssize_t size;
    unsigned op;
    if (!PyArg_ParseTuple(args, "Iy#", &op, &input, &size)) return nullptr;
    const bool valid_op = (op == vaultipc::Open || op == vaultipc::Encrypt || op == vaultipc::Decrypt ||
                           op == vaultipc::ProbeTpm || op == vaultipc::MigrateMode ||
                           op == vaultipc::EncryptDom || op == vaultipc::DecryptDom);
    if (!valid_op) {
        PyErr_SetString(PyExc_ValueError, "Invalid vault operation");
        return nullptr;
    }
    std::string out;
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    if (op == vaultipc::Open) ok = vaultipc::session.open(std::string(input, size), out);
    else ok = vaultipc::session.request(op, input, size, out);
    Py_END_ALLOW_THREADS
    if (op == vaultipc::ProbeTpm) {
        if (vaultipc::failed) {
            vaultipc::failed = false;
            PyErr_SetString(PyExc_OSError, "The signed Ginkgo vault service is unavailable or denied access.");
            return nullptr;
        }
        std::string status = ok ? (out.empty() ? "TPM2_OK" : out) : ("FAIL:" + (out.empty() ? "UNKNOWN" : out));
        return PyBytes_FromStringAndSize(status.data(), status.size());
    }
    const bool soft_invalid = (op == vaultipc::Decrypt || op == vaultipc::DecryptDom);
    if (vaultipc::failed || (!ok && !soft_invalid)) {
        vaultipc::failed = false;
        PyErr_SetString(PyExc_OSError, "The signed Ginkgo vault service is unavailable or denied access.");
        return nullptr;
    }
    if (!ok) Py_RETURN_NONE;
    PyObject* result = PyBytes_FromStringAndSize(out.data(), out.size());
    secure_zero(out.data(), out.size());
    return result;
}

static PyObject* py_vault_status(PyObject*, PyObject*) {
    return PyUnicode_FromString(vaultipc::session.status_name());
}

static bool vault_failed() {
    if (!vaultipc::failed) return false;
    vaultipc::failed = false;
    PyErr_SetString(PyExc_OSError, "Vault service connection failed. Retry after reconnecting.");
    return true;
}

static PyObject* py_engine_open(PyObject*, PyObject* args) {
    const char *db_path, *k;
    Py_ssize_t klen;
    int initial_limit = 15;
    long long ttl_sec = 300;
    unsigned long long max_ram = 32ull * 1024ull * 1024ull;
    int use_subkeys = 0;
    if (!PyArg_ParseTuple(args, "sy#|iLKp", &db_path, &k, &klen, &initial_limit, &ttl_sec, &max_ram, &use_subkeys)) {
        return nullptr;
    }
    if (klen != 32 && klen != 0) { PyErr_SetString(PyExc_ValueError, "Invalid vault handle"); return nullptr; }
    auto eng = std::make_unique<HistoryEngine>();
    eng->initial_limit = std::max(1, initial_limit);
    eng->ttl_ms = std::max<int64_t>(1000, (int64_t)ttl_sec * 1000ll);
    eng->max_ram_bytes = std::max<size_t>(1024ull * 1024ull, (size_t)max_ram);
    bool ok = false;
    std::string path_s(db_path);
    Py_BEGIN_ALLOW_THREADS
    ok = eng->open(path_s, klen ? reinterpret_cast<const uint8_t*>(k) : nullptr, use_subkeys != 0);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    if (!ok) {
        PyErr_SetString(PyExc_OSError, "Could not open SQLite history database via native sqlite3/OpenSSL EVP");
        return nullptr;
    }
    PyObject* cap = PyCapsule_New(eng.get(), CAP_ENGINE, engine_dtor);
    if (!cap) return nullptr;
    eng.release();
    return cap;
}

static PyObject* py_engine_rekey_subkeys(PyObject*, PyObject* args) {
    const char *db_path, *k;
    Py_ssize_t klen;
    int to_subkeys = 1;
    if (!PyArg_ParseTuple(args, "sy#|p", &db_path, &k, &klen, &to_subkeys)) return nullptr;
    if (klen != 32 && klen != 0) { PyErr_SetString(PyExc_ValueError, "Invalid vault handle"); return nullptr; }
    bool ok = false;
    std::string path_s(db_path);
    Py_BEGIN_ALLOW_THREADS
    ok = rekey_history_db_subkeys(path_s, klen ? reinterpret_cast<const uint8_t*>(k) : nullptr, to_subkeys != 0);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    if (!ok) {
        PyErr_SetString(PyExc_OSError, "Failed to rekey history.db for vault subkeys.");
        return nullptr;
    }
    Py_RETURN_TRUE;
}

static PyObject* py_engine_set_active(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::lock_guard<std::mutex> lk(eng->mtx);
    eng->active_peer = tid ? tid : "";
    auto it = eng->cache.find(eng->active_peer);
    if (it != eng->cache.end()) it->second.last_access_ms = steady_now_ms();
    eng->evict_locked();
    Py_RETURN_NONE;
}

static PyObject* build_dict_list(std::vector<std::string>& jsons) {
    PyObject* lst = PyList_New(0);
    if (!lst) {
        for (auto& js : jsons) secure_zero(js.data(), js.size());
        return nullptr;
    }
    for (auto& js : jsons) {
        PyObject* d = json_parse_dict(js);
        secure_zero(js.data(), js.size());
        if (d) {
            int rc = PyList_Append(lst, d);
            Py_DECREF(d);
            if (rc < 0) {
                for (auto& rem : jsons) secure_zero(rem.data(), rem.size());
                Py_DECREF(lst);
                return nullptr;
            }
        }
    }
    return lst;
}

static PyObject* build_seq_dict_list(std::vector<std::pair<int64_t, std::string>>& rows) {
    PyObject* lst = PyList_New(0);
    if (!lst) {
        for (auto& r : rows) secure_zero(r.second.data(), r.second.size());
        return nullptr;
    }
    for (auto& r : rows) {
        PyObject* d = json_parse_dict(r.second);
        secure_zero(r.second.data(), r.second.size());
        if (!d) continue;
        PyObject* tup = Py_BuildValue("(LO)", (long long)r.first, d);
        Py_DECREF(d);
        if (!tup) {
            for (auto& rem : rows) secure_zero(rem.second.data(), rem.second.size());
            Py_DECREF(lst);
            return nullptr;
        }
        int rc = PyList_Append(lst, tup);
        Py_DECREF(tup);
        if (rc < 0) {
            for (auto& rem : rows) secure_zero(rem.second.data(), rem.second.size());
            Py_DECREF(lst);
            return nullptr;
        }
    }
    return lst;
}

static PyObject* py_json_loads(PyObject*, PyObject* args) {
    const char* s;
    Py_ssize_t len;
    if (!PyArg_ParseTuple(args, "s#", &s, &len)) return nullptr;
    JsonToPyParser p(s, (size_t)len);
    PyObject* obj = p.parse_value(0);
    if (!obj) {
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_ValueError, "Invalid JSON");
        return nullptr;
    }
    return obj;
}

static PyObject* py_json_dumps(PyObject*, PyObject* args) {
    PyObject* obj;
    if (!PyArg_ParseTuple(args, "O", &obj)) return nullptr;
    std::string out;
    out.reserve(256);
    if (!py_to_json(obj, out, 0)) return nullptr;
    return PyBytes_FromStringAndSize(out.data(), (Py_ssize_t)out.size());
}

static PyObject* py_engine_get_recent(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    int limit = 15;
    if (!PyArg_ParseTuple(args, "Os|i", &cap, &tid, &limit)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int64_t total = 0;
    std::vector<std::pair<int64_t, std::string>> rows;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    eng->get_recent(target, limit, total, rows);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* lst = build_seq_dict_list(rows);
    if (!lst) return nullptr;
    PyObject* res = Py_BuildValue("(LO)", (long long)total, lst);
    Py_DECREF(lst);
    return res;
}

static PyObject* py_engine_cached_messages(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::vector<std::string> rows;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    eng->get_cached_only(target, rows);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return build_dict_list(rows);
}

static PyObject* py_engine_cached_count(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int64_t cnt = eng->get_cached_count(tid);
    return PyLong_FromLongLong((long long)cnt);
}

static PyObject* py_engine_total_count(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int64_t cnt = 0;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    cnt = eng->get_total_count(target);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return PyLong_FromLongLong((long long)cnt);
}

static PyObject* py_engine_find_cached_message(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* mid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &mid)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::string tid_out, js_out;
    bool ok = false;
    std::string m(mid);
    Py_BEGIN_ALLOW_THREADS
    ok = eng->find_cached_message(m, tid_out, js_out);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    if (!ok) return Py_BuildValue("(OO)", Py_None, Py_None);
    PyObject* d = json_parse_dict(js_out);
    secure_zero(js_out.data(), js_out.size());
    if (!d) return Py_BuildValue("(OO)", Py_None, Py_None);
    PyObject* res = Py_BuildValue("(sO)", tid_out.c_str(), d);
    Py_DECREF(d);
    return res;
}

static PyObject* py_engine_find_message(PyObject*, PyObject* args) {
    PyObject* cap;
    const char *tid, *mid;
    int newest_first = 0;
    if (!PyArg_ParseTuple(args, "Oss|p", &cap, &tid, &mid, &newest_first)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::string js_out;
    bool ok = false;
    std::string target(tid), m(mid);
    Py_BEGIN_ALLOW_THREADS
    ok = eng->find_message(target, m, newest_first != 0, js_out);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    if (!ok) Py_RETURN_NONE;
    PyObject* d = json_parse_dict(js_out);
    secure_zero(js_out.data(), js_out.size());
    if (!d) Py_RETURN_NONE;
    return d;
}

static PyObject* py_engine_stage_append(PyObject*, PyObject* args) {
    PyObject *cap, *msg_dict;
    const char* tid;
    if (!PyArg_ParseTuple(args, "OsO", &cap, &tid, &msg_dict)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::string mid, mtype, js;
    double epoch = 0.0;
    bool has_epoch = false;
    if (!extract_msg_dict_meta(msg_dict, mid, epoch, has_epoch, mtype, js)) return nullptr;
    bool has_prev = false;
    std::string prev_js;
    int64_t seq = -1;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    seq = eng->stage_append(target, mid, epoch, mtype, js, has_prev, prev_js);
    Py_END_ALLOW_THREADS
    secure_zero(js.data(), js.size());
    if (vault_failed()) {
        secure_zero(prev_js.data(), prev_js.size());
        return nullptr;
    }
    PyObject* prev_obj = (has_prev ? json_parse_dict(prev_js) : nullptr);
    secure_zero(prev_js.data(), prev_js.size());
    if (!prev_obj) { Py_INCREF(Py_None); prev_obj = Py_None; }
    PyObject* res = Py_BuildValue("(LO)", (long long)seq, prev_obj);
    Py_DECREF(prev_obj);
    return res;
}

static PyObject* py_engine_stage_update(PyObject*, PyObject* args) {
    PyObject *cap, *msg_dict;
    const char *tid, *old_mid;
    const char *old_js = "";
    Py_ssize_t old_js_len = 0;
    if (!PyArg_ParseTuple(args, "Ossy#O", &cap, &tid, &old_mid, &old_js, &old_js_len, &msg_dict)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::string mid, mtype, js;
    double epoch = 0.0;
    bool has_epoch = false;
    if (!extract_msg_dict_meta(msg_dict, mid, epoch, has_epoch, mtype, js)) return nullptr;
    std::string target(tid), omid(old_mid ? old_mid : ""), ojs(old_js ? old_js : "", (size_t)old_js_len);
    int64_t seq = -1;
    Py_BEGIN_ALLOW_THREADS
    seq = eng->stage_update(target, omid, ojs, mid, epoch, mtype, js);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return PyLong_FromLongLong((long long)seq);
}

static PyObject* py_engine_stage_remove(PyObject*, PyObject* args) {
    PyObject *cap, *msg_dict;
    const char* tid;
    if (!PyArg_ParseTuple(args, "OsO", &cap, &tid, &msg_dict)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::string mid, mtype, js;
    double epoch = 0.0;
    bool has_epoch = false;
    if (!extract_msg_dict_meta(msg_dict, mid, epoch, has_epoch, mtype, js)) return nullptr;
    std::string target(tid);
    int64_t seq = -1;
    Py_BEGIN_ALLOW_THREADS
    seq = eng->stage_remove(target, mid, js);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return PyLong_FromLongLong((long long)seq);
}

static PyObject* py_engine_load_older(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    int limit = 30;
    if (!PyArg_ParseTuple(args, "Os|i", &cap, &tid, &limit)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int64_t total = 0;
    std::vector<std::pair<int64_t, std::string>> added;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    eng->load_older(target, limit, total, added);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* lst = build_seq_dict_list(added);
    if (!lst) return nullptr;
    PyObject* res = Py_BuildValue("(LO)", (long long)total, lst);
    Py_DECREF(lst);
    return res;
}

static PyObject* py_engine_load_until_msgid(PyObject*, PyObject* args) {
    PyObject* cap;
    const char *tid, *mid;
    int ctx = 5;
    if (!PyArg_ParseTuple(args, "Oss|i", &cap, &tid, &mid, &ctx)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int64_t target_seq = -1, total = 0;
    std::vector<std::pair<int64_t, std::string>> added;
    bool found = false;
    std::string target(tid), msgid(mid);
    Py_BEGIN_ALLOW_THREADS
    found = eng->load_until_msgid(target, msgid, ctx, target_seq, total, added);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* lst = build_seq_dict_list(added);
    if (!lst) return nullptr;
    PyObject* res = Py_BuildValue("(OLLO)", found ? Py_True : Py_False, (long long)target_seq, (long long)total, lst);
    Py_DECREF(lst);
    return res;
}

static PyObject* py_engine_load_window_msgid(PyObject*, PyObject* args) {
    PyObject* cap;
    const char *tid, *mid;
    int before = 15, after = 15;
    if (!PyArg_ParseTuple(args, "Oss|ii", &cap, &tid, &mid, &before, &after)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int64_t target_seq = -1, total = 0;
    bool is_jump_window = false;
    std::vector<std::pair<int64_t, std::string>> rows;
    bool found = false;
    std::string target(tid), msgid(mid);
    Py_BEGIN_ALLOW_THREADS
    found = eng->load_window_msgid(target, msgid, before, after, target_seq, total, is_jump_window, rows);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* lst = build_seq_dict_list(rows);
    if (!lst) return nullptr;
    PyObject* res = Py_BuildValue("(OLLO O)", found ? Py_True : Py_False,
                                  (long long)target_seq, (long long)total,
                                  is_jump_window ? Py_True : Py_False, lst);
    Py_DECREF(lst);
    return res;
}

static PyObject* py_engine_search_disk(PyObject*, PyObject* args) {
    PyObject* cap;
    const char *tid, *query;
    int fuzzy = 0;
    if (!PyArg_ParseTuple(args, "Oss|p", &cap, &tid, &query, &fuzzy)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::vector<std::tuple<int64_t, std::string, std::string>> hits;
    std::string target(tid), q(query);
    Py_BEGIN_ALLOW_THREADS
    eng->search_disk(target, q, fuzzy != 0, hits);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* lst = PyList_New(0);
    if (!lst) return nullptr;
    for (auto& h : hits) {
        PyObject* d = json_parse_dict(std::get<2>(h));
        secure_zero(std::get<2>(h).data(), std::get<2>(h).size());
        if (!d) continue;
        PyObject* tup = Py_BuildValue("(LsO)", (long long)std::get<0>(h), std::get<1>(h).c_str(), d);
        Py_DECREF(d);
        if (!tup) {
            for (auto& rem : hits) secure_zero(std::get<2>(rem).data(), std::get<2>(rem).size());
            Py_DECREF(lst);
            return nullptr;
        }
        int rc = PyList_Append(lst, tup);
        Py_DECREF(tup);
        if (rc < 0) {
            for (auto& rem : hits) secure_zero(std::get<2>(rem).data(), std::get<2>(rem).size());
            Py_DECREF(lst);
            return nullptr;
        }
    }
    return lst;
}

static PyObject* py_engine_gallery_disk(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::vector<std::pair<int64_t, std::string>> rows;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    eng->gallery_disk(target, rows);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return build_seq_dict_list(rows);
}

static PyObject* py_engine_apply_ops(PyObject*, PyObject* args) {
    PyObject *cap, *ops_obj;
    const char *tid, *stem;
    if (!PyArg_ParseTuple(args, "OssO", &cap, &tid, &stem, &ops_obj)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    PyObject* fast = PySequence_Fast(ops_obj, "ops must be a sequence");
    if (!fast) return nullptr;

    std::vector<HistoryEngine::WriteOp> ops;
    Py_ssize_t n = PySequence_Fast_GET_SIZE(fast);
    ops.reserve((size_t)n);
    for (Py_ssize_t i = 0; i < n; ++i) {
        PyObject* item = PySequence_Fast_GET_ITEM(fast, i);
        if (!PyTuple_Check(item) || PyTuple_GET_SIZE(item) < 2) {
            Py_DECREF(fast);
            PyErr_SetString(PyExc_TypeError, "each op must be a tuple (kind, seq, ...)");
            return nullptr;
        }
        int kind = (int)PyLong_AsLong(PyTuple_GET_ITEM(item, 0));
        long long seq = PyLong_AsLongLong(PyTuple_GET_ITEM(item, 1));
        if (PyErr_Occurred()) { Py_DECREF(fast); return nullptr; }
        HistoryEngine::WriteOp op;
        op.kind = kind;
        op.seq = (int64_t)seq;
        Py_ssize_t tlen = PyTuple_GET_SIZE(item);
        if ((kind == 1 || kind == 2 || kind == 4) && tlen == 3 && PyDict_Check(PyTuple_GET_ITEM(item, 2))) {
            // Fast native path: (OP_APPEND/OP_UPDATE/OP_SOFT_DELETE, seq, msg_dict) — serialize in C++!
            PyObject* d = PyTuple_GET_ITEM(item, 2);
            if (!extract_msg_dict_meta(d, op.msg_id, op.epoch, op.has_epoch, op.msg_type, op.json)) {
                Py_DECREF(fast);
                return nullptr;
            }
            if (kind == 4) {
                if (PyObject* pa = PyDict_GetItemString(d, "purge_after")) {
                    if ((PyFloat_Check(pa) || PyLong_Check(pa)) && !PyBool_Check(pa)) {
                        double v = PyFloat_AsDouble(pa);
                        if (!PyErr_Occurred() && v > 0.0) op.purge_after = v;
                        else PyErr_Clear();
                    }
                }
            }
        } else if (kind == 1 || kind == 2) {
            // Legacy tuple shape: (kind, seq, msg_id, epoch, msg_type, json_bytes)
            const char* mid = nullptr;
            PyObject* ep_obj = Py_None;
            const char* mtype = "";
            const char* js = "";
            Py_ssize_t jslen = 0;
            if (!PyArg_ParseTuple(item, "iL|zOsy#", &kind, &seq, &mid, &ep_obj, &mtype, &js, &jslen)) {
                Py_DECREF(fast);
                return nullptr;
            }
            if (mid) op.msg_id = mid;
            if (ep_obj && ep_obj != Py_None) {
                op.has_epoch = true;
                op.epoch = PyFloat_AsDouble(ep_obj);
                if (PyErr_Occurred()) { Py_DECREF(fast); return nullptr; }
            }
            if (mtype) op.msg_type = mtype;
            if (js && jslen > 0) op.json.assign(js, (size_t)jslen);
        } else if (kind != 3) {
            Py_DECREF(fast);
            PyErr_SetString(PyExc_ValueError, "unsupported history op kind");
            return nullptr;
        }
        ops.push_back(std::move(op));
    }
    Py_DECREF(fast);

    bool ok = false;
    std::string target(tid), stem_s(stem);
    Py_BEGIN_ALLOW_THREADS
    ok = eng->apply_ops(target, stem_s, ops);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    if (!ok) {
        PyErr_SetString(PyExc_OSError, "SQLite native apply_ops failed");
        return nullptr;
    }
    Py_RETURN_NONE;
}

static PyObject* py_engine_max_seq(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int64_t ms = -1;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    ms = eng->max_seq(target);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return PyLong_FromLongLong((long long)ms);
}

static PyObject* py_engine_evict(PyObject*, PyObject* args) {
    PyObject* cap;
    long long ttl_sec = -1;
    unsigned long long max_bytes = 0;
    if (!PyArg_ParseTuple(args, "O|LK", &cap, &ttl_sec, &max_bytes)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int evicted = 0;
    size_t ram = 0;
    {
        std::lock_guard<std::mutex> lk(eng->mtx);
        evicted = eng->evict_locked(ttl_sec >= 0 ? (int64_t)ttl_sec * 1000ll : -1, (size_t)max_bytes);
        ram = eng->total_ram_bytes;
    }
    return Py_BuildValue("(iK)", evicted, (unsigned long long)ram);
}

static PyObject* py_engine_wipe_cache(PyObject*, PyObject* args) {
    PyObject* cap;
    int include_active = 1;
    if (!PyArg_ParseTuple(args, "O|p", &cap, &include_active)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int evicted = 0;
    size_t ram = 0;
    {
        std::lock_guard<std::mutex> lk(eng->mtx);
        evicted = eng->wipe_cache_locked(include_active != 0);
        ram = eng->total_ram_bytes;
    }
    return Py_BuildValue("(iK)", evicted, (unsigned long long)ram);
}

static PyObject* py_engine_stats(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::lock_guard<std::mutex> lk(eng->mtx);
    bool protected_ram = eng->any_ram_protected_locked();
    return Py_BuildValue("{s:K,s:K,s:s,s:O}",
                         "peers", (unsigned long long)eng->cache.size(),
                         "ram_bytes", (unsigned long long)eng->total_ram_bytes,
                         "active_peer", eng->active_peer.c_str(),
                         "ram_protected", protected_ram ? Py_True : Py_False);
}

static PyObject* py_engine_delete_chat(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::vector<std::string> dropped;
    bool deleted = false;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    deleted = eng->delete_chat(target, dropped);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* lst = build_dict_list(dropped);
    if (!lst) return nullptr;
    PyObject* res = Py_BuildValue("(OO)", deleted ? Py_True : Py_False, lst);
    Py_DECREF(lst);
    return res;
}

static PyObject* py_engine_purge_cached(PyObject*, PyObject* args) {
    PyObject* cap;
    double cutoff;
    if (!PyArg_ParseTuple(args, "Od", &cap, &cutoff)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::vector<std::string> affected;
    std::vector<std::pair<std::string, std::vector<int64_t>>> del_seqs;
    std::vector<std::string> dropped;
    Py_BEGIN_ALLOW_THREADS
    eng->purge_cached_ram(cutoff, affected, del_seqs, dropped);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* aff_set = PySet_New(nullptr);
    PyObject* ops_dict = PyDict_New();
    PyObject* drop_lst = build_dict_list(dropped);
    if (!aff_set || !ops_dict || !drop_lst) {
        Py_XDECREF(aff_set); Py_XDECREF(ops_dict); Py_XDECREF(drop_lst);
        return nullptr;
    }
    for (const auto& t : affected) {
        PyObject* u = PyUnicode_FromStringAndSize(t.data(), (Py_ssize_t)t.size());
        if (!u || PySet_Add(aff_set, u) < 0) {
            Py_XDECREF(u); Py_DECREF(aff_set); Py_DECREF(ops_dict); Py_DECREF(drop_lst);
            return nullptr;
        }
        Py_DECREF(u);
    }
    for (const auto& kv : del_seqs) {
        PyObject* seq_lst = PyList_New((Py_ssize_t)kv.second.size());
        if (!seq_lst) { Py_DECREF(aff_set); Py_DECREF(ops_dict); Py_DECREF(drop_lst); return nullptr; }
        for (size_t i = 0; i < kv.second.size(); ++i) {
            PyList_SET_ITEM(seq_lst, (Py_ssize_t)i, PyLong_FromLongLong((long long)kv.second[i]));
        }
        PyDict_SetItemString(ops_dict, kv.first.c_str(), seq_lst);
        Py_DECREF(seq_lst);
    }
    PyObject* res = Py_BuildValue("(OOO)", aff_set, ops_dict, drop_lst);
    Py_DECREF(aff_set);
    Py_DECREF(ops_dict);
    Py_DECREF(drop_lst);
    return res;
}

static PyObject* py_engine_purge_older(PyObject*, PyObject* args) {
    PyObject *cap, *excl_obj;
    double cutoff;
    if (!PyArg_ParseTuple(args, "OdO", &cap, &cutoff, &excl_obj)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    PyObject* fast = PySequence_Fast(excl_obj, "exclude must be sequence");
    if (!fast) return nullptr;
    std::unordered_set<std::string> excl;
    for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(fast); ++i) {
        const char* s = PyUnicode_AsUTF8(PySequence_Fast_GET_ITEM(fast, i));
        if (s) excl.insert(s);
    }
    Py_DECREF(fast);

    std::vector<std::string> dropped;
    int cnt = 0;
    Py_BEGIN_ALLOW_THREADS
    cnt = eng->purge_older_than(cutoff, excl, dropped);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* lst = build_dict_list(dropped);
    if (!lst) return nullptr;
    PyObject* res = Py_BuildValue("(iO)", cnt, lst);
    Py_DECREF(lst);
    return res;
}

static PyObject* py_engine_purge_groups(PyObject*, PyObject* args) {
    PyObject *cap, *keep_obj;
    if (!PyArg_ParseTuple(args, "OO", &cap, &keep_obj)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    PyObject* fast = PySequence_Fast(keep_obj, "keep_stems must be sequence");
    if (!fast) return nullptr;
    std::unordered_set<std::string> keep;
    for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(fast); ++i) {
        const char* s = PyUnicode_AsUTF8(PySequence_Fast_GET_ITEM(fast, i));
        if (s) keep.insert(s);
    }
    Py_DECREF(fast);
    int removed = 0;
    Py_BEGIN_ALLOW_THREADS
    removed = eng->purge_groups(keep);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return PyLong_FromLong(removed);
}

static PyObject* py_engine_deferred_deleted_stats(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int64_t count = 0;
    double oldest = 0.0, next_purge = 0.0;
    Py_BEGIN_ALLOW_THREADS
    eng->deferred_deleted_stats(count, oldest, next_purge);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return Py_BuildValue("{s:L,s:d,s:d}", "count", (long long)count, "oldest_deleted_at", oldest, "next_purge_at", next_purge);
}

static PyObject* py_engine_purge_expired_deleted(PyObject*, PyObject* args) {
    PyObject* cap;
    double now_ep = 0.0;
    if (!PyArg_ParseTuple(args, "Od", &cap, &now_ep)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int removed = 0;
    std::vector<std::string> dropped;
    Py_BEGIN_ALLOW_THREADS
    removed = eng->purge_expired_deleted(now_ep, dropped);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* dl = build_dict_list(dropped);
    if (!dl) return nullptr;
    PyObject* res = Py_BuildValue("(iO)", removed, dl);
    Py_DECREF(dl);
    return res;
}

static PyObject* py_engine_purge_all_deleted(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int removed = 0;
    std::vector<std::string> dropped;
    Py_BEGIN_ALLOW_THREADS
    removed = eng->purge_all_deleted(dropped);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* dl = build_dict_list(dropped);
    if (!dl) return nullptr;
    PyObject* res = Py_BuildValue("(iO)", removed, dl);
    Py_DECREF(dl);
    return res;
}

static PyObject* py_engine_update_deleted_retention(PyObject*, PyObject* args) {
    PyObject* cap;
    int new_days = 0;
    double now_ep = 0.0;
    if (!PyArg_ParseTuple(args, "Oid", &cap, &new_days, &now_ep)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    int removed = 0;
    std::vector<std::string> dropped;
    Py_BEGIN_ALLOW_THREADS
    removed = eng->update_deleted_retention(new_days, now_ep, dropped);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* dl = build_dict_list(dropped);
    if (!dl) return nullptr;
    PyObject* res = Py_BuildValue("(iO)", removed, dl);
    Py_DECREF(dl);
    return res;
}

static PyObject* py_engine_export_all(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::vector<std::pair<std::string, std::vector<std::string>>> chats;
    Py_BEGIN_ALLOW_THREADS
    eng->export_all(chats);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    PyObject* lst = PyList_New((Py_ssize_t)chats.size());
    if (!lst) return nullptr;
    for (size_t i = 0; i < chats.size(); ++i) {
        PyObject* msgs = build_dict_list(chats[i].second);
        if (!msgs) { Py_DECREF(lst); return nullptr; }
        PyObject* tup = Py_BuildValue("(sO)", chats[i].first.c_str(), msgs);
        Py_DECREF(msgs);
        if (!tup) { Py_DECREF(lst); return nullptr; }
        PyList_SET_ITEM(lst, (Py_ssize_t)i, tup);
    }
    return lst;
}

static PyObject* py_engine_rename_target(PyObject*, PyObject* args) {
    PyObject* cap;
    const char *old_id, *new_id, *new_stem;
    if (!PyArg_ParseTuple(args, "Osss", &cap, &old_id, &new_id, &new_stem)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    std::string oid(old_id), nid(new_id), nst(new_stem);
    bool renamed = false;
    Py_BEGIN_ALLOW_THREADS
    renamed = eng->rename_target(oid, nid, nst);
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    return PyBool_FromLong(renamed ? 1 : 0);
}

static PyObject* py_engine_close(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* eng = static_cast<HistoryEngine*>(PyCapsule_GetPointer(cap, CAP_ENGINE));
    if (!eng) return nullptr;
    Py_BEGIN_ALLOW_THREADS
    eng->close();
    Py_END_ALLOW_THREADS
    if (vault_failed()) return nullptr;
    Py_RETURN_NONE;
}

static PyObject* py_ephemeral_new(PyObject*, PyObject*) {
    auto store = std::make_unique<EphemeralStore>();
    PyObject* cap = PyCapsule_New(store.get(), CAP_EPHEMERAL, ephemeral_dtor);
    if (!cap) return nullptr;
    store.release();
    return cap;
}

static PyObject* py_ephemeral_append(PyObject*, PyObject* args) {
    PyObject *cap, *msg_dict;
    const char* tid;
    if (!PyArg_ParseTuple(args, "OsO", &cap, &tid, &msg_dict)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    std::string mid, mtype, js;
    double epoch = 0.0;
    bool has_epoch = false;
    if (!extract_msg_dict_meta(msg_dict, mid, epoch, has_epoch, mtype, js)) return nullptr;
    bool has_prev = false, ok = false;
    std::string prev_js, target(tid);
    Py_BEGIN_ALLOW_THREADS
    ok = store->append(target, mid, js, has_prev, prev_js);
    Py_END_ALLOW_THREADS
    secure_zero(js.data(), js.size());
    if (!ok) {
        secure_zero(prev_js.data(), prev_js.size());
        PyErr_SetString(PyExc_OSError, "CryptProtectMemory failed for ephemeral message");
        return nullptr;
    }
    if (!has_prev) Py_RETURN_NONE;
    PyObject* d = json_parse_dict(prev_js);
    secure_zero(prev_js.data(), prev_js.size());
    if (!d) Py_RETURN_NONE;
    return d;
}

static PyObject* py_ephemeral_messages(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    std::vector<std::string> rows;
    std::string target(tid);
    Py_BEGIN_ALLOW_THREADS
    store->messages(target, rows);
    Py_END_ALLOW_THREADS
    return build_dict_list(rows);
}

static PyObject* py_ephemeral_count(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    return PyLong_FromLongLong((long long)store->count(tid));
}

static PyObject* py_ephemeral_find(PyObject*, PyObject* args) {
    PyObject* cap;
    const char *tid, *mid;
    int newest_first = 0;
    if (!PyArg_ParseTuple(args, "Oss|p", &cap, &tid, &mid, &newest_first)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    std::string js, target(tid), m(mid);
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = store->find(target, m, newest_first != 0, js);
    Py_END_ALLOW_THREADS
    if (!ok) Py_RETURN_NONE;
    PyObject* d = json_parse_dict(js);
    secure_zero(js.data(), js.size());
    if (!d) Py_RETURN_NONE;
    return d;
}

static PyObject* py_ephemeral_find_any(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* mid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &mid)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    std::string tid, js, m(mid);
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = store->find_any(m, tid, js);
    Py_END_ALLOW_THREADS
    if (!ok) return Py_BuildValue("(OO)", Py_None, Py_None);
    PyObject* d = json_parse_dict(js);
    secure_zero(js.data(), js.size());
    if (!d) return Py_BuildValue("(OO)", Py_None, Py_None);
    PyObject* res = Py_BuildValue("(sO)", tid.c_str(), d);
    Py_DECREF(d);
    return res;
}

static PyObject* py_ephemeral_update(PyObject*, PyObject* args) {
    PyObject *cap, *msg_dict;
    const char *tid, *old_mid, *old_js = "";
    Py_ssize_t old_js_len = 0;
    if (!PyArg_ParseTuple(args, "Ossy#O", &cap, &tid, &old_mid, &old_js, &old_js_len, &msg_dict)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    std::string mid, mtype, js;
    double epoch = 0.0;
    bool has_epoch = false;
    if (!extract_msg_dict_meta(msg_dict, mid, epoch, has_epoch, mtype, js)) return nullptr;
    std::string target(tid), omid(old_mid ? old_mid : ""), ojs(old_js ? old_js : "", (size_t)old_js_len);
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = store->update(target, omid, ojs, mid, js);
    Py_END_ALLOW_THREADS
    secure_zero(js.data(), js.size());
    secure_zero(ojs.data(), ojs.size());
    return PyBool_FromLong(ok ? 1 : 0);
}

static PyObject* py_ephemeral_remove(PyObject*, PyObject* args) {
    PyObject *cap, *msg_dict;
    const char* tid;
    if (!PyArg_ParseTuple(args, "OsO", &cap, &tid, &msg_dict)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    std::string mid, mtype, js;
    double epoch = 0.0;
    bool has_epoch = false;
    if (!extract_msg_dict_meta(msg_dict, mid, epoch, has_epoch, mtype, js)) return nullptr;
    std::string target(tid);
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = store->remove(target, mid, js);
    Py_END_ALLOW_THREADS
    secure_zero(js.data(), js.size());
    return PyBool_FromLong(ok ? 1 : 0);
}

static PyObject* py_ephemeral_delete(PyObject*, PyObject* args) {
    PyObject* cap;
    const char* tid;
    if (!PyArg_ParseTuple(args, "Os", &cap, &tid)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    return PyBool_FromLong(store->remove_chat(tid) ? 1 : 0);
}

static PyObject* py_ephemeral_rename(PyObject*, PyObject* args) {
    PyObject* cap;
    const char *old_id, *new_id;
    if (!PyArg_ParseTuple(args, "Oss", &cap, &old_id, &new_id)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    return PyBool_FromLong(store->rename_chat(old_id, new_id) ? 1 : 0);
}

static PyObject* py_ephemeral_search(PyObject*, PyObject* args) {
    PyObject* cap;
    const char *tid, *query;
    int fuzzy = 0;
    if (!PyArg_ParseTuple(args, "Oss|p", &cap, &tid, &query, &fuzzy)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    std::vector<std::string> hits;
    std::string target(tid), q(query);
    Py_BEGIN_ALLOW_THREADS
    store->search(target, q, fuzzy != 0, hits);
    Py_END_ALLOW_THREADS
    return build_dict_list(hits);
}

static PyObject* py_ephemeral_stats(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* store = static_cast<EphemeralStore*>(PyCapsule_GetPointer(cap, CAP_EPHEMERAL));
    if (!store) return nullptr;
    size_t chats = 0, msgs = 0;
    bool prot = false;
    store->stats(chats, msgs, prot);
    return Py_BuildValue("{s:K,s:K,s:O}",
                         "chats", (unsigned long long)chats,
                         "messages", (unsigned long long)msgs,
                         "ram_protected", prot ? Py_True : Py_False);
}

static PyMethodDef kMethods[] = {
    {"vault_call", py_vault_call, METH_VARARGS, "Use the authenticated Windows vault service."},
    {"vault_status", py_vault_status, METH_NOARGS, "Return live bound vault IPC session state."},
    {"fernet_encrypt", py_fernet_encrypt, METH_VARARGS, "OpenSSL EVP AES-128-CBC + HMAC-SHA256 Fernet encrypt."},
    {"fernet_decrypt", py_fernet_decrypt, METH_VARARGS, "OpenSSL EVP AES-128-CBC + HMAC-SHA256 Fernet decrypt."},
    {"json_loads", py_json_loads, METH_VARARGS, "Native C++17 RFC 8259 JSON parser to Python objects."},
    {"json_dumps", py_json_dumps, METH_VARARGS, "Native C++17 compact UTF-8 JSON serializer."},
    {"ephemeral_new", py_ephemeral_new, METH_NOARGS, "Create a CryptProtectMemory-backed ephemeral RAM store."},
    {"ephemeral_append", py_ephemeral_append, METH_VARARGS, "Append an encrypted ephemeral message."},
    {"ephemeral_messages", py_ephemeral_messages, METH_VARARGS, "Return decrypted ephemeral messages for target_id."},
    {"ephemeral_count", py_ephemeral_count, METH_VARARGS, "Return ephemeral message count for target_id."},
    {"ephemeral_find", py_ephemeral_find, METH_VARARGS, "Find ephemeral message by msg_id."},
    {"ephemeral_find_any", py_ephemeral_find_any, METH_VARARGS, "Find ephemeral message across all ephemeral chats."},
    {"ephemeral_update", py_ephemeral_update, METH_VARARGS, "Update an encrypted ephemeral message."},
    {"ephemeral_remove", py_ephemeral_remove, METH_VARARGS, "Remove an encrypted ephemeral message."},
    {"ephemeral_delete", py_ephemeral_delete, METH_VARARGS, "Securely wipe all ephemeral messages for target_id."},
    {"ephemeral_rename", py_ephemeral_rename, METH_VARARGS, "Rename an ephemeral target_id."},
    {"ephemeral_search", py_ephemeral_search, METH_VARARGS, "Search encrypted ephemeral messages in native C++."},
    {"ephemeral_stats", py_ephemeral_stats, METH_VARARGS, "Return ephemeral RAM store stats."},
    {"engine_open", py_engine_open, METH_VARARGS, "Open native SQLite + OpenSSL EVP history engine."},
    {"engine_rekey_subkeys", py_engine_rekey_subkeys, METH_VARARGS, "Rekey history.db between unified key and separated HKDF subkeys."},
    {"engine_set_active", py_engine_set_active, METH_VARARGS, "Set active peer (protected from RAM cache eviction)."},
    {"engine_get_recent", py_engine_get_recent, METH_VARARGS, "Load/return recent messages (default 15) as dicts from native cache/SQLite."},
    {"engine_cached_messages", py_engine_cached_messages, METH_VARARGS, "Return currently RAM-cached messages for target_id without disk I/O."},
    {"engine_cached_count", py_engine_cached_count, METH_VARARGS, "Return count of RAM-cached messages for target_id."},
    {"engine_total_count", py_engine_total_count, METH_VARARGS, "Return exact total message count for target_id."},
    {"engine_find_cached_message", py_engine_find_cached_message, METH_VARARGS, "Find message by msg_id across all RAM-cached peers."},
    {"engine_find_message", py_engine_find_message, METH_VARARGS, "Find message by msg_id in RAM cache or via indexed SQLite lookup."},
    {"engine_stage_append", py_engine_stage_append, METH_VARARGS, "Stage append in native RAM cache and return (seq, prev_msg)."},
    {"engine_stage_update", py_engine_stage_update, METH_VARARGS, "Stage update in native RAM cache and return matched seq (-1 if missing)."},
    {"engine_stage_remove", py_engine_stage_remove, METH_VARARGS, "Stage remove in native RAM cache and return matched seq (-1 if missing)."},
    {"engine_load_older", py_engine_load_older, METH_VARARGS, "Lazy-load older messages from SQLite into native RAM cache."},
    {"engine_load_until_msgid", py_engine_load_until_msgid, METH_VARARGS, "Load messages from SQLite up to msg_id into cache."},
    {"engine_load_window_msgid", py_engine_load_window_msgid, METH_VARARGS, "Window pagination: load only (before+1+after) rows around msg_id."},
    {"engine_search_disk", py_engine_search_disk, METH_VARARGS, "Search encrypted SQLite history natively in C++ (exact/fuzzy)."},
    {"engine_gallery_disk", py_engine_gallery_disk, METH_VARARGS, "Fetch all attachment messages directly from SQLite via msg_type index."},
    {"engine_apply_ops", py_engine_apply_ops, METH_VARARGS, "Apply incremental SQLite WAL transaction (append/update/delete only)."},
    {"engine_max_seq", py_engine_max_seq, METH_VARARGS, "Return highest seq in SQLite for target_id (-1 if empty)."},
    {"engine_evict", py_engine_evict, METH_VARARGS, "Run TTL & LRU RAM cache eviction."},
    {"engine_wipe_cache", py_engine_wipe_cache, METH_VARARGS, "Securely zero and drop all clean RAM cache entries."},
    {"engine_stats", py_engine_stats, METH_VARARGS, "Return native RAM cache stats."},
    {"engine_delete_chat", py_engine_delete_chat, METH_VARARGS, "Delete all SQLite rows for target_id."},
    {"engine_rename_target", py_engine_rename_target, METH_VARARGS, "Rename a blind-indexed target_id in SQLite."},
    {"engine_purge_cached", py_engine_purge_cached, METH_VARARGS, "Purge expired messages from native RAM cache."},
    {"engine_purge_older", py_engine_purge_older, METH_VARARGS, "Purge rows older than epoch cutoff across all peers via indexed SQL."},
    {"engine_purge_groups", py_engine_purge_groups, METH_VARARGS, "Purge temporary group chats from SQLite."},
    {"engine_deferred_deleted_stats", py_engine_deferred_deleted_stats, METH_VARARGS, "Return deferred deleted message count and next purge timestamp."},
    {"engine_purge_expired_deleted", py_engine_purge_expired_deleted, METH_VARARGS, "Permanently purge expired deferred deleted messages and VACUUM."},
    {"engine_purge_all_deleted", py_engine_purge_all_deleted, METH_VARARGS, "Permanently purge all deferred deleted messages and VACUUM."},
    {"engine_update_deleted_retention", py_engine_update_deleted_retention, METH_VARARGS, "Recalculate deferred deleted message deadlines for a new retention period."},
    {"engine_export_all", py_engine_export_all, METH_VARARGS, "Export decrypted message dicts for all chats."},
    {"engine_close", py_engine_close, METH_VARARGS, "Close SQLite handle and release RAM cache."},
    {nullptr, nullptr, 0, nullptr},
};

static struct PyModuleDef kModule = {
    PyModuleDef_HEAD_INIT,
    "_history_native",
    "Native C++17 encrypted SQLite chat history engine (OpenSSL EVP AES + native JSON + single RAM cache + disk search).",
    -1,
    kMethods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

} // namespace

PyMODINIT_FUNC PyInit__history_native(void) {
    PyObject* m = PyModule_Create(&kModule);
    if (!m) return nullptr;
#ifdef GINKGO_BOUND_BUILD
    PyModule_AddIntConstant(m, "BOUND_BUILD", 1);
    PyModule_AddStringConstant(m, "RELEASE_ROOT", GINKGO_ROOT_HEX);
    PyModule_AddStringConstant(m, "RELEASE_AUTH", GINKGO_AUTH_HEX);
    PyModule_AddStringConstant(m, "RELEASE_VERSION", GINKGO_RELEASE_VERSION);
#endif
    PyModule_AddIntConstant(m, "OP_APPEND", 1);
    PyModule_AddIntConstant(m, "OP_UPDATE", 2);
    PyModule_AddIntConstant(m, "OP_DELETE", 3);
    PyModule_AddIntConstant(m, "OP_SOFT_DELETE", 4);
    return m;
}
