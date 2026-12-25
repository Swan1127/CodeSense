"""Conservative C++ token comparison for guided exercises, without executing student code."""
import re

_TOKEN = re.compile(
    r'(?P<literal>(?:u8|[uUL])?(?:"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'))'
    r'|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)'
    r'|(?P<word>\w+)|(?P<operator><=>|>>=|<<=|->\*|\.\.\.|::|\.\*|->|\+\+|--|&&|\|\||<<|>>|[=!<>+\-*/%&|^]=)'
    r'|(?P<other>\S)'
)


def code_tokens(code):
    return tuple(m.group() for m in _TOKEN.finditer(code) if m.lastgroup != "comment")


def same_code(left, right):
    """Only tolerate formatting. Keep comments, raw strings and directives conservative."""
    if left.strip() == right.strip():
        return True
    if any(marker in text for text in (left, right) for marker in ('R"', '#', '\\\n', '//', '/*')):
        return False
    return code_tokens(left) == code_tokens(right)


def changed_literal_spacing(left, right):
    """Different whitespace inside an otherwise identical quoted value changes output."""
    a, b = code_tokens(left), code_tokens(right)
    return (a != b and len(a) == len(b) and all(
        x == y or (x.startswith(('"', "'")) and ''.join(x.split()) == ''.join(y.split()))
        for x, y in zip(a, b)
    ))


def without_comments(text):
    return _TOKEN.sub(lambda m: " " if m.lastgroup == "comment" else m.group(), text)


def comparison_key(text):
    """Swap simple operands only in standalone conditions, never expressions with effects."""
    tokens = list(code_tokens(text))
    for i in range(1, len(tokens) - 1):
        if tokens[i] not in (">", ">="):
            continue
        if (i > 1 and tokens[i-2] not in ("(", ";", "&&", "||")) or (
            i + 2 < len(tokens) and tokens[i+2] not in (")", ";", "&&", "||")
        ):
            continue
        if all(re.fullmatch(r"[a-zA-Z_]\w*|\d+", t) for t in (tokens[i-1], tokens[i+1])):
            tokens[i-1], tokens[i+1] = tokens[i+1], tokens[i-1]
            tokens[i] = "<" if tokens[i] == ">" else "<="
    return tuple(tokens)
