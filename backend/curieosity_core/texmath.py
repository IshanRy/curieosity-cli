"""LaTeX in a terminal: turned into the Unicode a person would write by hand.

    \\[ a = \\frac{15\\ \\text{N}}{10\\ \\text{kg}} = 1.5\\ \\text{m/s}^2 \\]
        →   a = (15 N)/(10 kg) = 1.5 m/s²

A terminal can't typeset, but nearly everything a student meets can be said in plain
characters: fractions (½, (a+b)/c), powers and indices (x², H₂O, 10⁻¹⁹), roots (√, ∛),
Greek, operators (× ≤ → ⇌), vectors and hats (F⃗, x̂), \\text{units}, \\mathbb{R}, aligned
equations on their own lines, and mhchem's \\ce{H2O}.

render(text) is what everything displayed goes through. It only touches maths: text inside
$…$, $$…$$, \\(…\\), \\[…\\] and \\begin{align}…, plus bare commands such as \\frac or \\times
that a model wrote without delimiters. Code (`…` and ``` blocks), money ("$5 and $10"),
file names and ordinary prose are left alone. Text without any backslash, dollar or ^{ is
returned untouched, so calling it everywhere is cheap, and rendering twice changes nothing.

safe_cut(buf) is for streaming: how much of a half-arrived answer can be rendered now,
without cutting through a formula.
"""
from __future__ import annotations

import re

# ── symbols ─────────────────────────────────────────────────────────────────
_GREEK = {"alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
          "zeta": "ζ", "eta": "η", "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
          "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π", "varpi": "ϖ", "rho": "ρ",
          "varrho": "ϱ", "sigma": "σ", "varsigma": "ς", "tau": "τ", "upsilon": "υ", "phi": "φ",
          "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω", "Gamma": "Γ", "Delta": "Δ",
          "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ",
          "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω"}
_SYMBOLS = {
    "times": "×", "cdot": "·", "div": "÷", "pm": "±", "mp": "∓", "ast": "∗", "star": "⋆", "circ": "∘",
    "bullet": "•", "approx": "≈", "neq": "≠", "ne": "≠", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥",
    "ll": "≪", "gg": "≫", "equiv": "≡", "sim": "∼", "simeq": "≃", "cong": "≅", "propto": "∝",
    "to": "→", "rightarrow": "→", "longrightarrow": "→", "leftarrow": "←", "longleftarrow": "←",
    "leftrightarrow": "↔", "Rightarrow": "⇒", "Longrightarrow": "⇒", "implies": "⇒", "Leftarrow": "⇐",
    "Leftrightarrow": "⇔", "iff": "⇔", "rightleftharpoons": "⇌", "leftrightharpoons": "⇌",
    "uparrow": "↑", "downarrow": "↓", "mapsto": "↦", "infty": "∞", "partial": "∂", "nabla": "∇",
    "sum": "∑", "prod": "∏", "int": "∫", "oint": "∮", "iint": "∬", "iiint": "∭", "sqrt": "√",
    "degree": "°", "angle": "∠", "perp": "⊥", "parallel": "∥", "in": "∈", "notin": "∉", "ni": "∋",
    "subset": "⊂", "subseteq": "⊆", "supset": "⊃", "supseteq": "⊇", "cup": "∪", "cap": "∩",
    "emptyset": "∅", "varnothing": "∅", "forall": "∀", "exists": "∃", "neg": "¬", "lnot": "¬",
    "land": "∧", "wedge": "∧", "lor": "∨", "vee": "∨", "therefore": "∴", "because": "∵",
    "hbar": "ħ", "ell": "ℓ", "Re": "ℜ", "Im": "ℑ", "aleph": "ℵ", "prime": "′", "dots": "…",
    "ldots": "…", "cdots": "⋯", "vdots": "⋮", "ddots": "⋱", "checkmark": "✓", "dagger": "†",
    "langle": "⟨", "rangle": "⟩", "lceil": "⌈", "rceil": "⌉", "lfloor": "⌊", "rfloor": "⌋",
    "lbrace": "{", "rbrace": "}", "vert": "|", "Vert": "‖", "|": "‖", "mid": "|", "backslash": "\\",
    "textdegree": "°", "AA": "Å", "o": "ø", "%": "%", "$": "$", "&": "&", "#": "#", "_": "_",
    "{": "{", "}": "}", "textbackslash": "\\", "oplus": "⊕", "otimes": "⊗", "odot": "⊙",
    "setminus": "∖", "triangle": "△", "square": "□", "diamond": "◇", "neq̸": "≠",
}
_SPACES = {",": " ", ";": " ", ":": " ", " ": " ", "quad": "  ", "qquad": "   ", "enspace": " ",
           "thinspace": " ", "medspace": " ", "thickspace": " ", "!": "", "hspace": "", "vspace": "",
           "nobreakspace": " "}
_FUNCS = {"sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh",
          "log", "ln", "lg", "exp", "lim", "max", "min", "sup", "inf", "det", "arg", "deg", "dim",
          "ker", "gcd", "mod", "Pr", "limsup", "liminf"}
_DROP = {"left", "right", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr", "biggl", "biggr",
         "displaystyle", "textstyle", "scriptstyle", "limits", "nolimits", "middle", "mathstrut",
         "strut", "protect", "relax", "allowbreak", "nonumber", "notag", "centering", "noindent"}
_TEXT_CMDS = {"text", "textbf", "textit", "textrm", "textsf", "texttt", "textnormal", "mbox", "hbox",
              "emph", "mathrm", "mathbf", "mathit", "mathsf", "mathtt", "mathnormal", "operatorname",
              "boldsymbol", "bm", "mathcal", "mathscr", "mathfrak", "cancel", "bcancel", "xcancel",
              "underbrace", "overbrace", "phantom", "vphantom", "hphantom", "color", "textcolor"}
_BB = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ", "P": "ℙ", "H": "ℍ", "E": "𝔼"}
_ACCENTS = {"vec": "\u20d7", "hat": "\u0302", "widehat": "\u0302", "bar": "\u0304", "overline": "\u0305",
            "underline": "\u0332", "dot": "\u0307", "ddot": "\u0308", "tilde": "\u0303",
            "widetilde": "\u0303", "check": "\u030c", "breve": "\u0306", "acute": "\u0301",
            "grave": "\u0300", "overrightarrow": "\u20d7"}
_FRACS = {("1", "2"): "½", ("1", "3"): "⅓", ("2", "3"): "⅔", ("1", "4"): "¼", ("3", "4"): "¾",
          ("1", "5"): "⅕", ("2", "5"): "⅖", ("3", "5"): "⅗", ("4", "5"): "⅘", ("1", "6"): "⅙",
          ("5", "6"): "⅚", ("1", "8"): "⅛", ("3", "8"): "⅜", ("5", "8"): "⅝", ("7", "8"): "⅞"}
_SUP = dict(zip("0123456789+-−=()nijabcdefghklmoprstuvwxyz",
                "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾ⁿⁱʲᵃᵇᶜᵈᵉᶠᵍʰᵏˡᵐᵒᵖʳˢᵗᵘᵛʷˣʸᶻ"))
_SUB = dict(zip("0123456789+-−=()aehijklmnoprstuvx",
                "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ"))
_ENVS_LINES = {"align", "align*", "aligned", "alignat", "alignat*", "gather", "gather*", "gathered",
               "eqnarray", "eqnarray*", "split", "multline", "multline*", "flalign", "flalign*"}
_ENVS_SKIP = {"equation", "equation*", "displaymath", "math"}
_MATRIX = {"matrix": ("", ""), "pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"),
           "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖"), "smallmatrix": ("(", ")"), "array": ("", "")}


def _script(s: str, table: dict, mark: str) -> str:
    """`s` as a superscript/subscript: real characters when every one has them, else ^(…)."""
    s = s.strip()
    if not s:
        return ""
    if s == "°" or s == "′" or s == "″":
        return s
    if all(ch in table for ch in s):
        return "".join(table[ch] for ch in s)
    return mark + (s if len(s) == 1 else f"({s})")


_SCRIPTS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱʲᵃᵇᶜᵈᵉᶠᵍʰᵏˡᵐᵒᵖʳˢᵗᵘᵛʷˣʸᶻ₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ′″°\u20d7\u0302\u0304\u0305\u0307\u0308\u0303"


def _atomic(s: str) -> bool:
    """Reads unambiguously next to a / or √ without brackets: one number, one letter
    (with its indices or accent), or something already in brackets. "mc" and "2a" are not:
    Q/mc could mean (Q/m)c."""
    s = s.strip()
    if re.fullmatch(r"\d[\d.,]*[" + _SCRIPTS + r"]*", s):
        return True
    if re.fullmatch(r"[^\W\d_][" + _SCRIPTS + r"]*", s):
        return True
    return bool(re.fullmatch(r"\([^()]*\)", s)) or bool(re.fullmatch(r"\[[^\[\]]*\]", s))


def _paren(s: str) -> str:
    s = s.strip()
    return s if _atomic(s) else f"({s})"


class _P:
    """One conversion: a string, a position, and whether we're in bare (undelimited) mode."""

    def __init__(self, s: str, bare: bool = False):
        self.s, self.bare = s, bare

    # a {group}, or the single next token, from position i -> (content, next i)
    def arg(self, i: int):
        s = self.s
        while i < len(s) and s[i] == " ":
            i += 1
        if i >= len(s):
            return "", i
        if s[i] == "{":
            depth, j = 0, i
            while j < len(s):
                if s[j] == "\\" and j + 1 < len(s):
                    j += 2
                    continue
                depth += (s[j] == "{") - (s[j] == "}")
                j += 1
                if depth == 0:
                    return s[i + 1:j - 1], j
            return s[i + 1:], len(s)
        if s[i] == "\\":
            m = re.match(r"\\([A-Za-z]+|.)", s[i:])
            return m.group(0), i + m.end()
        return s[i], i + 1

    def opt(self, i: int):
        """An optional [..] argument at i -> (content or None, next i)."""
        j = i
        while j < len(self.s) and self.s[j] == " ":
            j += 1
        if j < len(self.s) and self.s[j] == "[":
            k = self.s.find("]", j)
            if k > 0:
                return self.s[j + 1:k], k + 1
        return None, i

    def run(self) -> str:
        s, out, i, n = self.s, [], 0, len(self.s)
        while i < n:
            c = s[i]
            if c == "\\":
                i = self.command(i, out)
            elif c in "^_" and (not self.bare or (i + 1 < n and (s[i + 1] == "{" or (c == "^" and s[i + 1].isdigit())))):
                body, i = self.arg(i + 1)
                inner = _P(body, self.bare).run()
                if inner.strip() in ("∘", "°"):                  # 30^\circ
                    inner = "°"
                out.append(_script(inner, _SUP, "^") if c == "^" else _script(inner, _SUB, "_"))
            elif c in "{}" and not self.bare:
                i += 1
            elif c == "~" and not self.bare:
                out.append(" ")
                i += 1
            elif c == "&" and not self.bare:
                out.append("  ")
                i += 1
            else:
                out.append(c)
                i += 1
        return "".join(out)

    def command(self, i: int, out: list) -> int:
        s = self.s
        m = re.match(r"\\([A-Za-z]+\*?|.)", s[i:], re.S)
        if not m:
            out.append("\\")
            return i + 1
        name, j = m.group(1), i + m.end()
        name = name.rstrip("*") if name.endswith("*") and name[:-1].isalpha() else name
        if name == "\\":                                   # \\  a line break
            out.append("\n")
            _, j2 = self.opt(j)
            return j2
        if name in _GREEK or name in ("hbar", "ell", "partial", "nabla"):
            out.append(_GREEK.get(name) or _SYMBOLS[name])
            # TeX swallows the space after a control word, so \Delta T is ΔT (but 2 \pi r keeps
            # the space before it, and \alpha + \beta the ones around the +)
            if j < len(s) and s[j] == " " and j + 1 < len(s) and s[j + 1].isalnum():
                j += 1
        elif name in _SPACES:
            out.append(_SPACES[name])
            if name in ("hspace", "vspace"):
                _, j = self.arg(j)
        elif name in _DROP:
            if name in ("left", "right", "middle", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl",
                        "Bigr", "biggl", "biggr") and j < len(s) and s[j] == ".":
                j += 1                                     # \left. is an invisible bracket
        elif name in ("frac", "dfrac", "tfrac", "cfrac"):
            a, j = self.arg(j)
            b, j = self.arg(j)
            A, B = _P(a, self.bare).run().strip(), _P(b, self.bare).run().strip()
            out.append(_FRACS.get((A, B)) or f"{_paren(A)}/{_paren(B)}")
        elif name in ("binom", "dbinom", "tbinom"):
            a, j = self.arg(j)
            b, j = self.arg(j)
            out.append(f"C({_P(a, self.bare).run().strip()}, {_P(b, self.bare).run().strip()})")
        elif name == "sqrt":
            root, j = self.opt(j)
            a, j = self.arg(j)
            A = _P(a, self.bare).run().strip()
            sym = {None: "√", "2": "√", "3": "∛", "4": "∜"}.get(root)
            if sym is None:
                sym = _script(_P(root, self.bare).run(), _SUP, "^") + "√"
            out.append(sym + _paren(A))
        elif name in _TEXT_CMDS:
            if name in ("color", "textcolor"):
                _, j = self.arg(j)                         # the colour's name
            a, j = self.arg(j)
            if name in ("text", "textbf", "textit", "textrm", "textsf", "texttt", "textnormal", "mbox",
                        "hbox", "emph"):
                out.append(a if "\\" not in a else _P(a, self.bare).run())
            else:
                out.append(_P(a, self.bare).run())
        elif name == "mathbb":
            a, j = self.arg(j)
            out.append(_BB.get(a.strip(), a))
        elif name in _ACCENTS:
            a, j = self.arg(j)
            A = _P(a, self.bare).run()
            comb = _ACCENTS[name]
            if name in ("overline", "underline", "bar") or len(A) != 1:
                out.append("".join(ch + comb if ch.strip() else ch for ch in A) if len(A) > 1 and name != "vec"
                           else (A + comb if A else ""))
                if len(A) > 1 and name in ("vec", "overrightarrow"):
                    out[-1] = "→" + A
            else:
                out.append(A + comb)
        elif name == "boxed":
            a, j = self.arg(j)
            out.append("[ " + _P(a, self.bare).run().strip() + " ]")
        elif name in ("ce", "pu"):
            a, j = self.arg(j)
            out.append(_chem(a))
        elif name in ("begin", "end"):
            return self.environment(i, j, name)
        elif name in ("label", "tag", "ref", "eqref", "cite", "footnote"):
            _, j = self.arg(j)
        elif name in ("stackrel", "overset", "underset", "xrightarrow", "xleftarrow"):
            if name in ("xrightarrow", "xleftarrow"):
                _, j0 = self.opt(j)
                a, j = self.arg(j0)
                arrow = "→" if name == "xrightarrow" else "←"
                above = _P(a, self.bare).run().strip()
                out.append(f"{arrow}({above})" if above else arrow)
            else:
                a, j = self.arg(j)
                b, j = self.arg(j)
                out.append(_P(b, self.bare).run())
        elif name in _FUNCS:
            out.append(name)
        elif name in _SYMBOLS:
            out.append(_SYMBOLS[name])
        else:                                              # unknown: keep the word, lose the backslash
            out.append(name if name.isalpha() else name)
        return j

    def environment(self, i: int, j: int, kind: str) -> int:
        """\\begin{env}…\\end{env} at i (name already read up to j)."""
        s = self.s
        env, j = self.arg(j)
        if kind == "end":
            return j
        if env in _MATRIX or env == "cases":
            if env == "array" or env == "tabular":
                _, j = self.arg(j)                         # the column spec
        end = s.find("\\end{" + env + "}", j)
        body = s[j:end if end >= 0 else len(s)]
        after = (end + len("\\end{" + env + "}")) if end >= 0 else len(s)
        rows = [r for r in re.split(r"\\\\(?:\[[^\]]*\])?", body)]
        rows = [_P(r, self.bare).run().strip() for r in rows if r.strip()]
        rows = [re.sub(r"\s{2,}", "  ", r) for r in rows]
        if env in _ENVS_LINES:
            text = "\n".join(rows)
        elif env in _ENVS_SKIP:
            text = " ".join(rows)
        elif env == "cases":
            text = "\n".join(("{ " if k == 0 else "  ") + r for k, r in enumerate(rows))
        elif env in _MATRIX:
            lo, hi = _MATRIX[env]
            text = lo + "; ".join(re.sub(r"\s{2,}", " ", r) for r in rows) + hi
        else:
            text = "\n".join(rows)
        self._env_out = text
        # splice: the caller appends via out; do it by recursion on the remainder
        return self._splice(i, after, text)

    def _splice(self, start: int, after: int, text: str) -> int:
        self.s = self.s[:start] + "\u0001" + text.replace("\\", "\u0002") + "\u0001" + self.s[after:]
        return start


def _chem(s: str) -> str:
    """mhchem: H2O → H₂O, SO4^2- → SO₄²⁻, A + B -> C → A + B → C."""
    s = s.replace("<=>", "⇌").replace("<->", "↔").replace("->", "→").replace("<-", "←")
    s = re.sub(r"\^\{?([0-9]*[+-])\}?", lambda m: _script(m.group(1), _SUP, "^"), s)
    s = re.sub(r"\^\{?([0-9]+)\}?", lambda m: _script(m.group(1), _SUP, "^"), s)
    s = re.sub(r"(?<=[A-Za-z)\]])(\d+)", lambda m: _script(m.group(1), _SUB, "_"), s)
    s = re.sub(r"_\{?(\d+)\}?", lambda m: _script(m.group(1), _SUB, "_"), s)
    s = re.sub(r"(?<![\w)])(\d)(?=[A-Z])", r"\1", s)
    return s.replace("{", "").replace("}", "")


def tex(expr: str, bare: bool = False) -> str:
    """One piece of LaTeX maths → readable text."""
    p = _P(expr, bare)
    out = p.run()
    # environments were spliced back into the string as \u0001…\u0001: render until none are left
    guard = 0
    while "\u0001" in out and guard < 40:
        guard += 1
        out = re.sub("\u0001(.*?)\u0001", lambda m: m.group(1).replace("\u0002", "\\"), out, flags=re.S)
    out = out.replace("\u0001", "").replace("\u0002", "\\")
    if not bare:
        out = re.sub(r"[ \t]*(=|≈|≠|≤|≥|→|⇒|⇔|⇌|∝|≡)[ \t]*", r" \1 ", out)
        out = re.sub(r"[ \t]{2,}", " ", out)
        out = re.sub(r"[ \t]*\n[ \t]*", "\n", out)
    return out.strip(" \t")


# ── finding the maths in a piece of text ────────────────────────────────────
_CODE = re.compile(r"```.*?```|`[^`\n]+`", re.S)
_DISPLAY = re.compile(
    r"\\\[(?P<a>.+?)\\\]"
    r"|\$\$(?P<b>.+?)\$\$"
    r"|\\begin\{(?P<env>equation\*?|align\*?|aligned|gather\*?|eqnarray\*?|multline\*?|split|displaymath|flalign\*?)\}"
    r"(?P<c>.+?)\\end\{(?P=env)\}", re.S)
_INLINE = re.compile(r"\\\((?P<a>.+?)\\\)", re.S)
_DOLLAR = re.compile(r"(?<![\\$\w])\$(?![\s$])(?P<a>[^$\n]+?)(?<![\s\\])\$(?![\w$])")
_BARE_CMD = re.compile(
    r"\\(?:frac|dfrac|tfrac|sqrt|text|textbf|mathrm|mathbf|times|cdot|div|pm|mp|approx|neq|leq|geq|le|ge|"
    r"to|rightarrow|leftarrow|Rightarrow|rightleftharpoons|infty|partial|nabla|sum|int|prod|degree|circ|"
    r"propto|vec|hat|bar|overline|ce|mathbb|boxed|left|right|quad|alpha|beta|gamma|delta|epsilon|theta|"
    r"lambda|mu|nu|pi|rho|sigma|tau|phi|omega|Delta|Omega|Sigma|Phi|Gamma|Lambda|Theta|Psi|"
    r"ldots|cdots|ln|log|sin|cos|tan|therefore|because|implies|iff)(?![A-Za-z])|[A-Za-z0-9)}\]]\^\{[^{}]*\}")


def _looks_like_math(s: str) -> bool:
    """For a lone $…$: real maths, not "$5 and $10"."""
    if re.search(r"[\\^_{}=<>+\-*/]", s):
        return not re.fullmatch(r"\d[\d,.]*\s.*", s) or "\\" in s
    return bool(re.fullmatch(r"[A-Za-z]{1,2}\d?|[α-ωΑ-Ω]", s))


def _display(expr: str) -> str:
    body = tex(expr).strip("\n")
    return "\n" + " ".join(body.split("\n")) + "\n" if "\n" not in body else "\n" + body + "\n"


def _render_plain(t: str) -> str:
    """Maths in one stretch of non-code text."""
    if "\\" not in t and "$" not in t and "^{" not in t:
        return t

    def disp(m):
        return _display(m.group("a") or m.group("b") or m.group("c"))
    t = _DISPLAY.sub(disp, t)
    t = _INLINE.sub(lambda m: tex(m.group("a")), t)
    t = _DOLLAR.sub(lambda m: tex(m.group("a")) if _looks_like_math(m.group("a")) else m.group(0), t)
    # bare commands the model wrote without delimiters: only the lines that have them
    if _BARE_CMD.search(t):
        t = "\n".join(tex(ln, bare=True) if _BARE_CMD.search(ln) else ln for ln in t.split("\n"))
    t = re.sub(r"[ \t]*\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", t)
    return t


def render(text: str, edges: bool = False) -> str:
    """`text` with its LaTeX turned into readable characters. Never raises.
    `edges`: keep the line breaks a formula leaves at the very start/end (for a piece of a
    stream, where they separate it from the text on either side)."""
    text = str(text if text is not None else "")
    if "\\" not in text and "$" not in text and "^{" not in text:
        return text
    try:
        out, last = [], 0
        for m in _CODE.finditer(text):
            out.append(_render_plain(text[last:m.start()]))
            out.append(m.group(0))
            last = m.end()
        out.append(_render_plain(text[last:]))
        res = re.sub(r"\n{3,}", "\n\n", "".join(out))
        if not edges and not text.startswith("\n"):   # a formula at the very start/end: no blank line there
            res = res.lstrip("\n")
        if not edges and not text.endswith("\n"):
            res = res.rstrip("\n")
        return res
    except Exception:  # noqa: BLE001 — a display nicety must never lose the answer
        return text


# ── streaming ───────────────────────────────────────────────────────────────
_OPENERS = (("\\[", "\\]"), ("$$", "$$"), ("\\(", "\\)"), ("$", "$"))
HOLD_MAX = 900
LONE_DOLLAR_MAX = 160       # a single $ might open maths or be money: wait this long, no more


def safe_cut(buf: str, final: bool = False) -> int:
    """How much of `buf` (an answer so far) can be rendered now: everything up to a formula
    that hasn't finished arriving, or a command whose argument is still coming. All of it
    when `final`, or when waiting any longer would stall the answer."""
    n = len(buf)
    if final or n == 0:
        return n
    i, hold, closed_to = 0, None, 0
    while i < n:
        if buf.startswith("```", i):                       # skip code, it is never rendered
            k = buf.find("```", i + 3)
            if k < 0:
                return i if n - i < HOLD_MAX else n
            i = k + 3
            continue
        if buf[i] == "`":
            k = buf.find("`", i + 1)
            nl = buf.find("\n", i + 1)
            if k < 0 and (nl < 0 or nl > n):
                return i if n - i < 200 else n
            i = (k if k >= 0 else i) + 1
            continue
        opener = next(((o, c) for o, c in _OPENERS if buf.startswith(o, i)), None)
        if opener and not (i > 0 and buf[i - 1] == "\\" and opener[0][0] == "$"):
            o, c = opener
            k = buf.find(c, i + len(o))
            if o == "$":                                    # a lone $ never spans a line
                nl = buf.find("\n", i + 1)
                if k < 0 or (0 <= nl < k):
                    if nl >= 0 or (i + 1 < n and buf[i + 1] == " "):
                        i += 1                               # "$ 5": not an opener, or the line ended
                        continue
                    hold = i if n - i < LONE_DOLLAR_MAX else None
                    if hold is None:
                        i += 1
                        continue
                    break
            elif k < 0:
                hold = i
                break
            i = (k + len(c)) if k >= 0 else n
            closed_to = i
            continue
        if buf.startswith("\\begin{", i):
            k = buf.find("}", i)
            env = buf[i + 7:k] if k > 0 else ""
            if k < 0 or buf.find("\\end{" + env + "}", k) < 0:
                hold = i
                break
        i += 1
    if hold is None:
        # a command still arriving: "\fra", "\frac{1", "\text{k" — hold from its backslash
        m = re.search(r"\\[A-Za-z]*$", buf)
        if m:
            hold = m.start()
        else:
            depth, start = 0, None
            for j in range(max(0, n - 300), n):
                ch = buf[j]
                if ch == "\\" and re.match(r"\\[A-Za-z]+\*?\s*[\[{]", buf[j:]):
                    start = j if depth == 0 else start
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
                    if depth == 0:
                        start = None
            if depth > 0 and start is not None:
                hold = start
        if hold is None and buf.endswith(("$", "^", "_")) and n >= 1 and closed_to < n:
            hold = n - 1                                     # (unless that $ just closed a formula)
    if hold is None:
        return n
    return hold if n - hold < HOLD_MAX else n
