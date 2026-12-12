"""A static walker over the viz pages' HTML sinks (engram#5100 slice 4, round 4, group A).

A sink is a place where text becomes markup: an `.innerHTML` / `.outerHTML` assignment, an
`insertAdjacentHTML(...)` call, or `document.write(...)`. The walker finds every sink in a file's
script, takes the expression that flows into it, and reports each operand that is not provably
free of markup:

    a string literal; a number; a template literal whose `${...}` parts are themselves safe;
    a call of a name the file's config lists as returning escaped text (`esc`) or a number-or-dash
    (`fmtN`, ...); a call of a function whose own `return` expressions the walker checks too
    (`html_fns`); a call of a function that returns only fixed literals (`literal_fns`); a
    `Math.*` call or arithmetic (a number); `.toFixed(...)` / `.length` (a number or a throw);
    `.map(cb)` whose callback body is safe; `.join(...)` of a safe array; a ternary or `||`
    whose branches are safe; and a variable the config lists in `safe_vars`.

A `safe_vars` entry is a promise, so the walker checks the promise: EVERY assignment to that name
in the file (`const p50 = ...`, `html += ...`, `lines.push(...)`) is a sink too, whether or not
the right-hand side holds a `<`. (Round 3 only walked statements that held a `<`, so
`const p50 = stats.p50;` slipped past it.)

It is a conservative reader, not a JavaScript parser: an operand it cannot place is reported, and
the config names what a file is allowed to rely on, each with its reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

VIZ = Path(__file__).resolve().parent.parent / "src" / "engram" / "viz"

_REGEX_PREV = set("(,=:[!&|?{};") | {""}

SINK_RE = re.compile(r"\.(?:innerHTML|outerHTML)\s*(\+?=)(?!=)|insertAdjacentHTML\s*\("
                     r"|document\.write(?:ln)?\s*\(")


@dataclass
class Cfg:
    safe_calls: frozenset = frozenset({"esc"})        # return escaped text or number-or-dash
    safe_vars: frozenset = frozenset()                # names whose every assignment is a sink
    html_fns: frozenset = frozenset()                 # functions whose `return`s are sinks
    literal_fns: dict = field(default_factory=dict)   # name -> why it returns only literals
    numeric_fns: frozenset = frozenset()              # functions that return a number
    indirect_keys: tuple = ()                         # `key: <expr>` object properties that
    #                                                   reach innerHTML through a helper
    min_sinks: int = 1                                # the file must show at least this many
    # (text the sink expression must contain, operand, reason): one named operand in one sink the
    # walker cannot prove but a reader can -- the reason is the claim a reviewer checks
    accepted: tuple = ()


# ---- scanning ----------------------------------------------------------------------------------


def _skip_literal(js, i):
    """`js[i]` opens a string, template or comment: the index after it; else `i`."""
    c = js[i]
    n = len(js)
    if c in "'\"":
        j = i + 1
        while j < n and js[j] != c:
            j += 2 if js[j] == "\\" else 1
        return j + 1
    if c == "`":
        j = i + 1
        while j < n and js[j] != "`":
            if js[j] == "\\":
                j += 2
            elif js.startswith("${", j):
                j = _skip_braced(js, j + 1)
            else:
                j += 1
        return j + 1
    if js.startswith("//", i):
        k = js.find("\n", i)
        return n if k < 0 else k
    if js.startswith("/*", i):
        k = js.find("*/", i + 2)
        return n if k < 0 else k + 2
    return i


def _skip_braced(js, i):
    """`js[i]` is `{`: the index after its matching `}`."""
    depth = 0
    for k, c in _structural(js, i):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return k + 1
    return len(js)


def _structural(js, start=0):
    """(index, char) of every character outside a string, template, comment or regex literal."""
    i, n, prev = start, len(js), ""
    while i < n:
        c = js[i]
        if js.startswith("//", i) or js.startswith("/*", i):
            i = _skip_literal(js, i)
            continue
        if c in "'\"`":
            i = _skip_literal(js, i)
            prev = "x"
            continue
        if c == "/" and prev in _REGEX_PREV:
            j, in_class = i + 1, False
            while j < n and (js[j] != "/" or in_class):
                if js[j] == "\\":
                    j += 1
                elif js[j] == "[":
                    in_class = True
                elif js[j] == "]":
                    in_class = False
                j += 1
            i, prev = j + 1, "x"
            continue
        if not c.isspace():
            prev = c
        yield i, c
        i += 1


def _expr_end(js, i, stops=";"):
    """The index where the expression starting at `i` ends: a stop character at depth 0, or a
    closing bracket that nothing in the expression opened."""
    depth = 0
    for k, c in _structural(js, i):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return k
            depth -= 1
        elif depth == 0 and c in stops:
            return k
    return len(js)


def _split_top(expr, seps):
    """Split `expr` at each of `seps` (operator strings) found at depth 0 outside literals."""
    parts, depth, last, skip_to = [], 0, 0, 0
    for k, c in _structural(expr):
        if k < skip_to:
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0:
            for sep in seps:
                if expr.startswith(sep, k):
                    if sep == "+" and (expr[k + 1:k + 2] in ("+", "=") or expr[k - 1:k] == "+"):
                        continue
                    parts.append(expr[last:k])
                    last = skip_to = k + len(sep)
                    break
    parts.append(expr[last:])
    return [p.strip() for p in parts]


def _ternary(expr):
    """(condition, then, else) of a top-level `a ? b : c`, else None."""
    depth, q, nest = 0, None, 0
    for k, c in _structural(expr):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0:
            if c == "?" and expr[k + 1:k + 2] not in (".", "?") and expr[k - 1:k] != "?":
                if q is None:
                    q = k
                else:
                    nest += 1
            elif c == ":" and q is not None:
                if nest == 0:
                    return expr[:q], expr[q + 1:k], expr[k + 1:]
                nest -= 1
    return None


def _wrapped(e, opener="("):
    """True when `e` is one bracketed group: `(...)` or `[...]`."""
    if not e.startswith(opener):
        return False
    depth = 0
    for k, c in _structural(e):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                return k == len(e) - 1
    return False


def _has_top_op(e, ops):
    depth = 0
    for k, c in _structural(e):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and c in ops and k > 0 and e[k - 1:k] != c and e[k + 1:k + 2] != ">":
            return True
    return False


def _last_member(op):
    """(receiver, member, args or None) of the last top-level `.member` / `.member(args)` of
    `op`; None when `op` has no top-level dot."""
    depth, dots = 0, []
    for k, c in _structural(op):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and c == "." and not op[k + 1:k + 2].isdigit():
            dots.append(k)
    for p in reversed(dots):
        m = re.match(r"([A-Za-z_$][\w$]*)\s*(\(|$)", op[p + 1:])
        if not m:
            continue
        rest = op[p + 1 + m.end(1):].strip()
        if rest == "":
            return op[:p].strip(), m.group(1), None
        if _wrapped(rest):
            return op[:p].strip(), m.group(1), rest[1:-1]
    return None


def _template_parts(op):
    """The `${...}` expressions of a template literal operand."""
    out, i, n = [], 1, len(op) - 1
    while i < n:
        if op[i] == "\\":
            i += 2
        elif op.startswith("${", i):
            end = _skip_braced(op, i + 1)
            out.append(op[i + 2:end - 1])
            i = end
        else:
            i += 1
    return out


def _arrow_bodies(cb):
    """The expressions a `.map(cb)` callback can produce."""
    head = _split_top(cb, ["=>"])
    if len(head) >= 2:
        body = "=>".join(head[1:]).strip()
    else:
        m = re.match(r"function\s*\w*\s*\([^)]*\)\s*(\{.*\})\s*\Z", cb, re.S)
        body = m.group(1) if m else cb
    if body.startswith("{"):
        out = []
        for m in re.finditer(r"\breturn\s+", body):
            e = _expr_end(body, m.end())
            out.append(body[m.end():e])
        return out
    return [body]


_PASS_THROUGH = {"filter", "slice", "sort", "reverse", "trim", "toUpperCase", "toLowerCase",
                 "flat"}
_NUMBER_RE = re.compile(r"-?\d+(\.\d+)?\Z")


def unsafe_operands(expr, cfg):
    """Every operand of `expr` that the walker cannot show to be free of markup."""
    e = expr.strip()
    if not e:
        return []
    if _wrapped(e):
        return unsafe_operands(e[1:-1], cfg)
    t = _ternary(e)
    if t:
        return unsafe_operands(t[1], cfg) + unsafe_operands(t[2], cfg)
    for sep in ("||", "??"):
        parts = _split_top(e, [sep])
        if len(parts) > 1:
            return [b for p in parts for b in unsafe_operands(p, cfg)]
    parts = _split_top(e, ["&&"])
    if len(parts) > 1:  # `a && b` is a falsy `a` or `b`; a falsy value is no markup
        return unsafe_operands(parts[-1], cfg)
    parts = _split_top(e, ["+"])
    if len(parts) > 1:
        return [b for p in parts for b in unsafe_operands(p, cfg)]
    op = e
    if op[0] in "'\"" and _skip_literal(op, 0) == len(op):
        return []
    if op[0] == "`" and _skip_literal(op, 0) == len(op):
        return [b for part in _template_parts(op) for b in unsafe_operands(part, cfg)]
    if _NUMBER_RE.match(op) or op in ("true", "false", "null", "undefined"):
        return []
    if op in cfg.safe_vars:
        return []
    if _wrapped(op, "["):
        return [b for el in _split_top(op[1:-1], [","]) if el for b in unsafe_operands(el, cfg)]
    if _has_top_op(op, "-*/%"):
        return []  # arithmetic yields a number
    m = re.match(r"([A-Za-z_$][\w$]*)\s*\(", op)
    if m and _wrapped(op[m.end(1):].strip()):  # a plain call: name(args)
        name = m.group(1)
        if (name in cfg.safe_calls or name in cfg.html_fns or name in cfg.literal_fns
                or name in cfg.numeric_fns or name in ("Number", "parseInt", "parseFloat")):
            return []
        if name == "String":
            return unsafe_operands(op[m.end():-1], cfg)
        return [op]
    last = _last_member(op)
    if last:
        recv, member, args = last
        if recv == "Math" and args is not None:
            return []
        if member == "length" and args is None:
            return []
        if member == "toFixed" and args is not None:
            return []
        if member == "map" and args is not None:
            if args.strip() in cfg.safe_calls:  # `.map(escHtml)`: the callback is the escape
                return []
            return [b for body in _arrow_bodies(args) for b in unsafe_operands(body, cfg)]
        if member == "join" and args is not None:
            return unsafe_operands(recv, cfg)
        if member in _PASS_THROUGH:
            return unsafe_operands(recv, cfg)
    return [op]


# ---- sinks -------------------------------------------------------------------------------------


def script_of(text, is_js):
    """The script of a file's text: all of it for `.js`; for `.html`, the inline `<script>` blocks
    with every other line blanked, so a line number in the script is the file's own line number."""
    if is_js:
        return text
    out, last = [], 0
    for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", text, re.S):
        out.append("\n" * text.count("\n", last, m.start(1)))
        out.append(m.group(1))
        last = m.end(1)
    return "".join(out)


def script_text(path):
    return script_of(Path(path).read_text(encoding="utf-8"), str(path).endswith(".js"))


def _line(js, i):
    return js.count("\n", 0, i) + 1


def sinks(js, cfg):
    """[(line, kind, expression)] for every sink in `js`."""
    found = []
    for m in SINK_RE.finditer(js):
        if _before_literal(js, m.start()):
            continue
        if m.group(1):  # .innerHTML = / +=
            start = m.end()
            found.append((_line(js, m.start()), "assign", js[start:_expr_end(js, start)]))
        else:  # insertAdjacentHTML( / document.write(
            start = m.end()
            if "insertAdjacent" in m.group(0):
                comma = _expr_end(js, start, stops=",")
                start = comma + 1
            found.append((_line(js, m.start()), "call", js[start:_expr_end(js, start)]))
    for name in sorted(cfg.safe_vars):
        for m in re.finditer(r"(?<![\w.$])" + re.escape(name) + r"\s*(\+?=)(?![=>])", js):
            if _before_literal(js, m.start()):
                continue
            start = m.end()
            found.append((_line(js, m.start()), f"var {name}", js[start:_expr_end(js, start)]))
        for m in re.finditer(r"(?<![\w.$])" + re.escape(name) + r"\.push\(", js):
            if _before_literal(js, m.start()):
                continue
            start = m.end()
            end = _expr_end(js, start)
            for arg in _split_top(js[start:end], [","]):
                found.append((_line(js, m.start()), f"push {name}", arg))
    for name in sorted(cfg.html_fns):
        for m in re.finditer(r"function\s+" + re.escape(name) + r"\s*\(", js):
            body_start = js.index("{", _expr_end(js, m.end()))
            body = js[body_start:_skip_braced(js, body_start)]
            for r in re.finditer(r"\breturn\s+", body):
                found.append((_line(js, body_start + r.start()), f"return of {name}",
                              body[r.end():_expr_end(body, r.end())]))
        # `const name = (args) => <expression>;`
        for m in re.finditer(r"(?:const|let|var)\s+" + re.escape(name) + r"\s*=\s*"
                             r"(?:\([^)]*\)|\w+)\s*=>\s*", js):
            found.append((_line(js, m.start()), f"return of {name}",
                          js[m.end():_expr_end(js, m.end())]))
    for key in cfg.indirect_keys:
        for m in re.finditer(r"(?<![\w$])" + re.escape(key) + r"\s*:\s*", js):
            if _before_literal(js, m.start()):
                continue
            found.append((_line(js, m.start()), f"property {key}",
                          js[m.end():_expr_end(js, m.end(), stops=",")]))
    return found


def _pattern_names(pattern):
    """The identifiers a binding pattern (a parameter list, a destructuring, a loop binding) binds:
    the default values are dropped, and in `{key: name}` only `name` is bound."""
    out, depth, cur = [], 0, ""
    parts = []
    for ch in pattern:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    for part in parts:
        part = part.strip().lstrip(".").strip()
        if not part:
            continue
        part = re.split(r"=(?![=>])", part, 1)[0].strip()  # drop a default value
        if part[:1] in "[{":
            inner = part[1:part.rfind("]" if part[0] == "[" else "}")]
            out.extend(_pattern_names(inner))
        elif ":" in part and not part.startswith("["):
            out.extend(_pattern_names(part.split(":", 1)[1]))
        else:
            out.extend(re.findall(r"[\w$]+", part)[:1])
    return out


_BIND_SHAPES = (
    ("function parameter", re.compile(r"\bfunction\b\s*[\w$]*\s*\(([^()]*)\)")),
    ("arrow parameter", re.compile(r"\(([^()]*)\)\s*=>")),
    ("arrow parameter", re.compile(r"(?<![\w.$)])([\w$]+)\s*=>")),
    ("for binding", re.compile(r"\bfor\s*(?:await\s*)?\(\s*(?:const|let|var)\s+(.+?)\s+(?:of|in)\b")),
    ("destructuring binding", re.compile(r"\b(?:const|let|var)\s*(\{[^{}]*\}|\[[^\[\]]*\])\s*=(?!=)")),
    ("catch binding", re.compile(r"\bcatch\s*\(\s*([\w$]+)\s*\)")),
)


def rebinds(js, cfg):
    """[(line, name, shape)] for every `cfg.safe_vars` name bound as a function or arrow parameter,
    a `for ... of/in` binding, a destructuring or a `catch` binding. These are not sinks (so they
    do not move `sink_count`), but each puts a value the walker never checked under a name it
    trusts. A plain `name = ...`, `name += ...` or `const name = ...` is a sink, not a rebind."""
    found = []
    for shape, rx in _BIND_SHAPES:
        for m in rx.finditer(js):
            if _before_literal(js, m.start()):
                continue
            for name in _pattern_names(m.group(1)):
                if name in cfg.safe_vars:
                    found.append((_line(js, m.start()), name, shape))
    return sorted(set(found))


def _before_literal(js, pos):
    """True when `pos` sits inside a comment or a string (so a match there is not code)."""
    last_nl = js.rfind("\n", 0, pos) + 1
    line_start = js[last_nl:pos]
    stripped = line_start.lstrip()
    if stripped.startswith("//") or stripped.startswith("*") or stripped.startswith("/*"):
        return True
    return False


def violations_of_text(js, cfg):
    """[(line, sink kind, unsafe operand)] for a script's text."""
    out = []
    for line, kind, expr in sinks(js, cfg):
        for bad in unsafe_operands(expr, cfg):
            if any(frag in expr and bad == operand for frag, operand, _ in cfg.accepted):
                continue
            out.append((line, kind, " ".join(bad.split())[:90]))
    for line, name, shape in rebinds(js, cfg):
        out.append((line, f"bound {name}",
                    f"{name} is a safe_vars name also bound as a {shape}; rename one"))
    return out


def violations(path, cfg):
    """[(line, sink kind, unsafe operand)] for one file."""
    return violations_of_text(script_text(path), cfg)


def sink_count(path, cfg):
    return len(sinks(script_text(path), cfg))


def files_with_sinks():
    """Every template and static script that assigns innerHTML / outerHTML or calls
    insertAdjacentHTML / document.write, by glob."""
    out = []
    for p in sorted(list((VIZ / "templates").glob("*.html")) + list((VIZ / "static").glob("*.js"))):
        js = script_text(p)
        if any(not _before_literal(js, m.start()) for m in SINK_RE.finditer(js)):
            out.append(p.relative_to(VIZ).as_posix())
    return out
