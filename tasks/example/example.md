# Task: Build `cjsonq`, a JSON Parser and Path-Query CLI in C11

## 1. Overview

Implement `cjsonq`, a standalone command-line tool written in C11. It reads a JSON document from a file or from standard input, optionally evaluates a small path query against it, and prints the selected value either pretty-printed, compact, or as a raw string.

The entire implementation must use only the C standard library. No third-party JSON, parsing, or utility libraries are allowed (no cJSON, jansson, yyjson, jsmn, PCRE, glib, and similar). Shelling out to `system()`, `popen()`, `python`, `jq`, or any other external tool to do the work is forbidden.

## 2. Hard Constraints

- Language standard: C11, compiled with `-std=c11`.
- Dependencies: C standard library only. Prefer pure ISO C.
- Warnings: zero warnings under `-Wall -Wextra -Werror`, with `gcc` and `clang` if both are available.
- Sanitizers: zero errors and zero leaks under `-fsanitize=address,undefined`, including on every error path (malformed input, invalid query, runtime lookup failures).
- Toolchain: if no C compiler is installed, install one with `sudo apt-get update && sudo apt-get install -y gcc make`. Network access goes through the configured HTTP/HTTPS proxy.
- Memory: every allocation must be freed on every path, including parse errors, partially built objects, and query failures.

## 3. Detailed CLI Interface

Synopsis:

```text
cjsonq [OPTIONS] [QUERY] [FILE]
```

Options:

- `-c`, `--compact`: print the result as compact single-line JSON with no insignificant whitespace.
- `-r`, `--raw`: if the selected value is a JSON string, print its decoded contents followed by a single newline, with no surrounding quotes and no JSON escaping. For any non-string value, print the normal JSON output as if `-r` were absent.
- `-h`, `--help`: print usage to stdout and exit 0.
- `--`: end of options. Everything after it is positional, even if it begins with `-`.

Positional arguments:

- 0 positional arguments: query is `.`, input is stdin.
- 1 positional argument: it is the QUERY, input is stdin.
- 2 positional arguments: first is QUERY, second is FILE.
- More than 2 positional arguments: usage error, exit code 2.
- `-` as FILE, or omitting FILE, means read from stdin.

Output rules:

- Default output is pretty-printed JSON with 2-space indentation per nesting level, one key or element per line, `": "` between key and value, and a single newline at the end of the output.
- Empty object and empty array print as `{}` and `[]` even in pretty mode.
- Compact mode (`-c`) prints no spaces or newlines except inside strings.
- Output goes to stdout only on full success. On any error nothing is written to stdout (no partial output), and the error message goes to stderr.

Exit codes:

- `0`: success.
- `1`: input error (cannot open file, read error, malformed JSON, nesting depth exceeded).
- `2`: usage error (unknown option, too many positional arguments, missing option argument).
- `3`: query error (invalid query syntax, missing key, type mismatch, index out of range).

Error messages go to stderr, start with `cjsonq: `, and are one line.

## 4. JSON Parsing and Serialization (RFC 8259)

Value types: object, array, string, number, true, false, null.

Strings:

- Strings may be of arbitrary length. Store them with an explicit length, not as NUL-terminated C strings, so that an escaped `\u0000` produces an embedded NUL byte that is preserved and round-trips.
- Supported escapes: `\"`, `\\`, `\/`, `\b`, `\f`, `\n`, `\r`, `\t`, and `\uXXXX`.
- `\uXXXX` is decoded to UTF-8. A high surrogate (D800-DBFF) must be immediately followed by `\u` with a low surrogate (DC00-DFFF); the pair is combined into one code point encoded as 4-byte UTF-8. A lone high or lone low surrogate is a parse error.
- Raw bytes 0x00-0x1F inside a string are a parse error. Raw bytes 0x20 and above are copied as-is. Invalid UTF-8 input may be rejected with exit 1 (recommended).
- On output, escape `"`, `\`, and control characters 0x00-0x1F. Use `\b`, `\f`, `\n`, `\r`, `\t` where applicable, and `\u00XX` otherwise. Do not escape `/`. Emit other bytes unchanged.

Numbers:

- Follow the RFC 8259 grammar exactly: optional `-`, then `0` or a nonzero digit followed by digits, optional fraction `.` followed by one or more digits, optional exponent `e` or `E` with optional sign and one or more digits.
- Reject leading zeros such as `01`, a bare `-`, `1.`, `.5`, `+1`, `NaN`, and `Infinity`.
- Preserve the exact textual representation of numbers. Do not convert through `double` when storing or printing, so 64-bit integers such as `9007199254740993` are not corrupted. Store the original lexeme and print it back verbatim.

Objects:

- Keys are strings, stored in insertion order, and output preserves that order.
- Duplicate keys: the last occurrence wins. The stored position is the position of the first occurrence, and the value is replaced by the last one. Document this in code comments.
- Keys may contain any string content, including `.`, `[`, spaces, and embedded NULs.

Arrays: ordered, may be empty, may be nested.

Literals: `true`, `false`, and `null` must match exactly, lowercase.

Whitespace: space, tab, LF, and CR only, between tokens.

Rejections (all exit 1):

- Trailing commas in arrays or objects.
- Unquoted object keys.
- Single-quoted strings.
- Comments of any kind.
- Any non-whitespace after the root value.
- Empty input or whitespace-only input.
- Unterminated strings, arrays, or objects.

Nesting depth:

- Maintain a recursion depth counter. Reject input whose nesting depth exceeds 512 with exit 1 and a message such as `cjsonq: nesting depth exceeds 512`. The parser must never overflow the C stack for any input.

Pretty-printing example, 2-space indent:

```text
{
  "name": "cjsonq",
  "tags": [
    "json",
    "c"
  ],
  "empty": {},
  "none": null
}
```

## 5. Query Syntax

A query is a sequence of path segments applied left to right to the root value.

Segments:

- `.` alone: the whole document. Valid as the entire query, or as the leading token before other segments.
- `.key`: object member lookup. `key` is an identifier made of ASCII letters, digits, `_`, and `-`, and must start with a letter or `_`.
- `["quoted.key"]`: object member lookup for keys that are not identifiers. Inside the quotes the same JSON string escape rules apply (for example `["a\\b"]` refers to the key `a\b`). The quoted form is accepted at any position.
- `[N]`: array element lookup, where `N` is a non-negative decimal integer with no sign and no leading zeros except `0` itself.
- The leading dot before a bracket is optional, so `[0].a` and `.[0].a` are equivalent. `.a[0]`, `.a.b`, and `.a["b"]` are also valid.
- Segments may be chained arbitrarily.

Examples of valid queries:

- `.`
- `.users`
- `.users[0].name`
- `.[0].name`
- `[1].scores[2]`
- `["weird key"].value`
- `.a-b_c.d`

Invalid queries, all exit 3 with a message:

- Empty string as the query argument. (The empty string is a query error, not a request for the root. Use `.` for the root.)
- Two dots in a row (`..a`), a trailing dot (`.a.`), or a bare word without a leading dot (`a`).
- Empty brackets `[]`, negative indices `[-1]`, non-integer indices `[1.5]`, indices with a leading zero such as `[01]`, and non-numeric content inside unquoted brackets.
- Unterminated brackets or quoted keys, and invalid escapes inside quoted keys.
- Any character not allowed by the grammar outside quoted keys.

Runtime errors, all exit 3:

- Looking up a key that does not exist in an object.
- Using `.key` on a value that is not an object, or `[N]` on a value that is not an array.
- Array index greater than or equal to the array length.

## 6. Concrete CLI Examples

Pretty-print the whole document from stdin:

```text
$ echo '{"a":1,"b":[true,null]}' | ./cjsonq
{
  "a": 1,
  "b": [
    true,
    null
  ]
}
```

Compact output of a nested value from a file:

```text
$ ./cjsonq -c .users[0] users.json
{"name":"Ada","scores":[10,20]}
```

Raw string output:

```text
$ echo '{"msg":"hi\nthere"}' | ./cjsonq -r .msg
hi
there
```

Raw mode on a non-string prints normal JSON:

```text
$ echo '{"n":42}' | ./cjsonq -r .n
42
```

Malformed input, exit 1, nothing on stdout:

```text
$ echo '{"a":1,}' | ./cjsonq; echo $?
cjsonq: malformed JSON at line 1, column 8: trailing comma
1
```

Invalid query, exit 3:

```text
$ echo '{"a":1}' | ./cjsonq .a..b; echo $?
cjsonq: invalid query at position 3
3
```

Usage error, exit 2:

```text
$ ./cjsonq --bogus
cjsonq: unknown option: --bogus
2
```

## 7. Deliverables (all in WORKSPACE_DIR)

1. Clean, modular C11 sources. Suggested layout: `src/json_value.h` and `src/json_value.c` (data model and memory ownership), `src/json_parse.c`, `src/json_write.c`, `src/query.c`, `src/main.c`, with matching headers. Keep each file focused and document public functions with brief comments.
2. A `Makefile` with these targets:
   - `all`: builds `./cjsonq` with `-std=c11 -Wall -Wextra -Werror -O2`.
   - `asan`: builds `./cjsonq_asan` with `-std=c11 -Wall -Wextra -Werror -g -fsanitize=address,undefined`.
   - `test`: depends on `all` and `asan`, then runs `python3 test_cjsonq.py`.
   - `clean`: removes binaries and object files.
3. A comprehensive `test_cjsonq.py` (standard library only) that runs the binaries via `subprocess` and covers:
   - Valid documents of every type, including empty object and array.
   - Strings with all escapes, UTF-16 surrogate pairs, embedded `\u0000`, and rejection of lone surrogates and raw control characters.
   - Number grammar accept and reject cases, and exact preservation of `9007199254740993`.
   - Duplicate keys (last value wins, first position kept) and insertion-order preservation.
   - Rejection of trailing commas, unquoted keys, trailing garbage, and leading zeros.
   - Nesting depth 512 accepted and 513 rejected, without crashing.
   - Query forms: `.`, `.key`, `["quoted.key"]`, `[N]`, `[0].a` and `.[0].a` equivalence, chaining, and every invalid-query case.
   - Flags `-c`, `-r`, `-h`, `--`, stdin via `-`, and omitted FILE.
   - Exit codes 0, 1, 2, and 3, and empty stdout on every error.
   - A stress test with a generated JSON document of at least 1 MB, run under both `./cjsonq` and `./cjsonq_asan`, checking that output round-trips and the process exits 0.
4. `make test` must pass cleanly before the task is considered finished. Run it and report the result.

## 8. Completion Checklist

- Both binaries build with zero warnings.
- `make test` passes with both binaries.
- No third-party libraries are used.
- No leaks or sanitizer reports.
- Every error path produces no partial stdout.
