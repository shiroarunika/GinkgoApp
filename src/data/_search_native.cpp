/*
 * _search_native.cpp — C++17 native UTF-8 exact & fuzzy chat search for GinkgoApp.
 *
 * Replaces pure-Python regex tokenization, Levenshtein DP, and difflib.SequenceMatcher
 * in src/ui/chat/mixins/search.py with a GIL-released, RAII, zero-dependency C++17 engine.
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <algorithm>
#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

namespace {

// =========================================================================
// Minimal UTF-8 decoding & Unicode-aware word/lowercase helpers
// =========================================================================

// Decode one UTF-8 codepoint starting at s[i], advancing i. Invalid bytes become U+FFFD.
inline uint32_t next_utf8(std::string_view s, size_t& i) noexcept {
    uint8_t c0 = static_cast<uint8_t>(s[i++]);
    if (c0 < 0x80u) return c0;
    if ((c0 & 0xE0u) == 0xC0u && i < s.size()) {
        uint8_t c1 = static_cast<uint8_t>(s[i]);
        if ((c1 & 0xC0u) == 0x80u) {
            i++;
            return ((uint32_t)(c0 & 0x1Fu) << 6) | (uint32_t)(c1 & 0x3Fu);
        }
    } else if ((c0 & 0xF0u) == 0xE0u && i + 1 < s.size()) {
        uint8_t c1 = static_cast<uint8_t>(s[i]);
        uint8_t c2 = static_cast<uint8_t>(s[i + 1]);
        if ((c1 & 0xC0u) == 0x80u && (c2 & 0xC0u) == 0x80u) {
            i += 2;
            return ((uint32_t)(c0 & 0x0Fu) << 12) | ((uint32_t)(c1 & 0x3Fu) << 6) | (uint32_t)(c2 & 0x3Fu);
        }
    } else if ((c0 & 0xF8u) == 0xF0u && i + 2 < s.size()) {
        uint8_t c1 = static_cast<uint8_t>(s[i]);
        uint8_t c2 = static_cast<uint8_t>(s[i + 1]);
        uint8_t c3 = static_cast<uint8_t>(s[i + 2]);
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
    // Latin-1 Supplement uppercase (À..Ö, Ø..Þ)
    if ((cp >= 0xC0u && cp <= 0xD6u) || (cp >= 0xD8u && cp <= 0xDEu)) return cp + 32u;
    // Cyrillic А..Я
    if (cp >= 0x410u && cp <= 0x42Fu) return cp + 32u;
    return cp;
}

inline bool is_word_cp(uint32_t cp) noexcept {
    if (cp == '_') return true;
    if ((cp >= '0' && cp <= '9') || (cp >= 'A' && cp <= 'Z') || (cp >= 'a' && cp <= 'z')) return true;
    if (cp < 0x80u) return false;
    // Treat non-ASCII letters/digits (Latin extended, CJK, Cyrillic, Arabic, etc.) as word chars,
    // excluding common Unicode punctuation/whitespace ranges.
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
    while (i < s.size()) {
        out.push_back(static_cast<char32_t>(to_lower_cp(next_utf8(s, i))));
    }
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

static std::vector<std::u32string_view> split_ws(std::u32string_view s) {
    std::vector<std::u32string_view> parts;
    size_t i = 0, n = s.size();
    while (i < n) {
        while (i < n && is_space_cp(static_cast<uint32_t>(s[i]))) i++;
        size_t start = i;
        while (i < n && !is_space_cp(static_cast<uint32_t>(s[i]))) i++;
        if (i > start) parts.emplace_back(s.substr(start, i - start));
    }
    return parts;
}

// =========================================================================
// Fast Levenshtein (early-exit) & Ratcliff-Obershelp similarity ratio
// =========================================================================

static bool levenshtein_within(std::u32string_view a, std::u32string_view b, int max_dist,
                               std::vector<int>& prev, std::vector<int>& curr) noexcept {
    const int la = static_cast<int>(a.size());
    const int lb = static_cast<int>(b.size());
    if (std::abs(la - lb) > max_dist) return false;
    if (a == b) return true;
    prev.resize(static_cast<size_t>(lb + 1));
    curr.resize(static_cast<size_t>(lb + 1));
    for (int j = 0; j <= lb; ++j) prev[static_cast<size_t>(j)] = j;

    for (int i = 1; i <= la; ++i) {
        curr[0] = i;
        int row_min = i;
        char32_t ca = a[static_cast<size_t>(i - 1)];
        for (int j = 1; j <= lb; ++j) {
            int cost = (ca == b[static_cast<size_t>(j - 1)]) ? 0 : 1;
            int del = prev[static_cast<size_t>(j)] + 1;
            int ins = curr[static_cast<size_t>(j - 1)] + 1;
            int sub = prev[static_cast<size_t>(j - 1)] + cost;
            int v = std::min({del, ins, sub});
            curr[static_cast<size_t>(j)] = v;
            if (v < row_min) row_min = v;
        }
        if (row_min > max_dist) return false;
        std::swap(prev, curr);
    }
    return prev[static_cast<size_t>(lb)] <= max_dist;
}

// Exact Ratcliff-Obershelp matching character count (same algorithm as Python difflib.SequenceMatcher)
static size_t ro_matches(std::u32string_view a, std::u32string_view b, int depth = 0) noexcept {
    if (a.empty() || b.empty() || depth > 24) return 0;
    size_t best_len = 0, best_i = 0, best_j = 0;
    // Find longest common contiguous substring
    for (size_t i = 0; i < a.size(); ++i) {
        if (a.size() - i <= best_len) break;
        for (size_t j = 0; j < b.size(); ++j) {
            if (b.size() - j <= best_len) break;
            if (a[i] != b[j]) continue;
            size_t k = 1;
            while (i + k < a.size() && j + k < b.size() && a[i + k] == b[j + k]) k++;
            if (k > best_len) {
                best_len = k;
                best_i = i;
                best_j = j;
            }
        }
    }
    if (best_len == 0) return 0;
    size_t total = best_len;
    if (best_i > 0 && best_j > 0) {
        total += ro_matches(a.substr(0, best_i), b.substr(0, best_j), depth + 1);
    }
    if (best_i + best_len < a.size() && best_j + best_len < b.size()) {
        total += ro_matches(a.substr(best_i + best_len), b.substr(best_j + best_len), depth + 1);
    }
    return total;
}

static bool ro_ratio_at_least(std::u32string_view a, std::u32string_view b, double threshold) noexcept {
    const size_t total_len = a.size() + b.size();
    if (total_len == 0) return true;
    // Quick length upper bound: 2 * min(|a|, |b|) / (|a| + |b|) >= threshold
    const size_t min_len = std::min(a.size(), b.size());
    if (2.0 * static_cast<double>(min_len) < threshold * static_cast<double>(total_len)) return false;
    // Cap very long tokens to prevent quadratic blowup
    if (a.size() > 64 || b.size() > 64) return false;
    size_t m = ro_matches(a, b);
    return (2.0 * static_cast<double>(m)) >= (threshold * static_cast<double>(total_len));
}

static bool token_fuzzy_matches(std::u32string_view tok,
                                const std::vector<std::u32string_view>& words,
                                std::u32string_view full_text,
                                std::vector<int>& prev,
                                std::vector<int>& curr) noexcept {
    if (full_text.find(tok) != std::u32string_view::npos) return true;
    const size_t n = tok.size();
    if (n <= 2) return false;
    const int max_dist = (n <= 5) ? 1 : 2;
    for (std::u32string_view w : words) {
        if (w.find(tok) != std::u32string_view::npos) return true;
        if (levenshtein_within(tok, w, max_dist, prev, curr)) return true;
        if (n >= 4 && w.size() >= 4 && ro_ratio_at_least(tok, w, 0.72)) return true;
    }
    return false;
}

struct CompiledQuery {
    std::u32string q;
    std::vector<std::u32string_view> tokens;
    bool fuzzy = false;

    explicit CompiledQuery(std::string_view raw_q, bool is_fuzzy) : fuzzy(is_fuzzy) {
        q = trim_u32(decode_lower(raw_q));
        if (fuzzy && !q.empty()) {
            tokens = extract_words(q);
            if (tokens.empty()) tokens = split_ws(q);
        }
    }

    bool empty() const noexcept { return q.empty(); }

    bool match(std::string_view raw_text, std::vector<int>& prev, std::vector<int>& curr) const {
        if (q.empty() || raw_text.empty()) return false;
        std::u32string text = decode_lower(raw_text);
        if (text.empty()) return false;
        if (text.find(q) != std::u32string::npos) return true;
        if (!fuzzy || tokens.empty()) return false;
        auto words = extract_words(text);
        if (words.empty()) return false;
        for (std::u32string_view tok : tokens) {
            if (!token_fuzzy_matches(tok, words, text, prev, curr)) return false;
        }
        return true;
    }
};

// =========================================================================
// Python bindings
// =========================================================================

static PyObject* py_match_text(PyObject*, PyObject* args) {
    const char *text_ptr, *query_ptr;
    Py_ssize_t text_len, query_len;
    int fuzzy = 0;
    if (!PyArg_ParseTuple(args, "s#s#|p", &text_ptr, &text_len, &query_ptr, &query_len, &fuzzy)) {
        return nullptr;
    }
    bool matched = false;
    Py_BEGIN_ALLOW_THREADS
    CompiledQuery cq(std::string_view(query_ptr, static_cast<size_t>(query_len)), fuzzy != 0);
    std::vector<int> prev, curr;
    matched = cq.match(std::string_view(text_ptr, static_cast<size_t>(text_len)), prev, curr);
    Py_END_ALLOW_THREADS
    return PyBool_FromLong(matched ? 1 : 0);
}

static PyObject* py_search_texts(PyObject*, PyObject* args) {
    PyObject* seq_obj;
    const char* query_ptr;
    Py_ssize_t query_len;
    int fuzzy = 0;
    if (!PyArg_ParseTuple(args, "Os#|p", &seq_obj, &query_ptr, &query_len, &fuzzy)) {
        return nullptr;
    }
    PyObject* fast = PySequence_Fast(seq_obj, "texts must be a sequence of strings");
    if (!fast) return nullptr;

    Py_ssize_t count = PySequence_Fast_GET_SIZE(fast);
    PyObject** items = PySequence_Fast_ITEMS(fast);

    // Copy UTF-8 views/strings while holding GIL so we can release GIL for the whole scan
    std::vector<std::string_view> views;
    views.reserve(static_cast<size_t>(count));
    for (Py_ssize_t i = 0; i < count; ++i) {
        Py_ssize_t slen = 0;
        const char* sptr = PyUnicode_AsUTF8AndSize(items[i], &slen);
        if (!sptr) {
            Py_DECREF(fast);
            return nullptr;
        }
        views.emplace_back(sptr, static_cast<size_t>(slen));
    }

    std::vector<Py_ssize_t> matches;
    Py_BEGIN_ALLOW_THREADS
    CompiledQuery cq(std::string_view(query_ptr, static_cast<size_t>(query_len)), fuzzy != 0);
    if (!cq.empty()) {
        std::vector<int> prev, curr;
        // Newest-first order (count - 1 down to 0)
        for (Py_ssize_t i = count - 1; i >= 0; --i) {
            if (cq.match(views[static_cast<size_t>(i)], prev, curr)) {
                matches.push_back(i);
            }
        }
    }
    Py_END_ALLOW_THREADS

    Py_DECREF(fast);

    PyObject* out = PyList_New(static_cast<Py_ssize_t>(matches.size()));
    if (!out) return nullptr;
    for (size_t i = 0; i < matches.size(); ++i) {
        PyObject* idx_obj = PyLong_FromSsize_t(matches[i]);
        if (!idx_obj) {
            Py_DECREF(out);
            return nullptr;
        }
        PyList_SET_ITEM(out, static_cast<Py_ssize_t>(i), idx_obj);
    }
    return out;
}

static PyMethodDef kMethods[] = {
    {"match_text", py_match_text, METH_VARARGS, "Match one text string against query (exact or fuzzy)."},
    {"search_texts", py_search_texts, METH_VARARGS, "Return matching indices (newest-first) for a sequence of texts."},
    {nullptr, nullptr, 0, nullptr},
};

static struct PyModuleDef kModule = {
    PyModuleDef_HEAD_INIT,
    "_search_native",
    "C++17 native UTF-8 exact & fuzzy chat search engine for GinkgoApp.",
    -1,
    kMethods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

} // namespace

PyMODINIT_FUNC PyInit__search_native(void) {
    return PyModule_Create(&kModule);
}
