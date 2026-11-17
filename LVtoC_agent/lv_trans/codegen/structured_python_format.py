"""Line wrapping for generated Python, verified against the emitted AST."""

import ast
import io
import tokenize
from collections import defaultdict


LINE_WIDTH = 100
_OPEN = ('(', '[', '{')
_CLOSE = (')', ']', '}')
_OPERATORS = ('+', '-', '*', '/', '//', '%', '**', '&', '|', '^', '==', '!=', '<', '<=', '>', '>=',
              'and', 'or', 'if', 'else', 'for', 'in', 'as')


def string_literal(value):
    spelling = repr(value)
    if len(spelling) <= 68:
        return spelling
    parts = []
    start = 0
    while start < len(value):
        end = min(start + 64, len(value))
        while len(repr(value[start:end])) > 68:
            end = start + (end - start) // 2
        space = value.rfind(' ', start + (end - start) // 2, end)
        if space > start and end < len(value):
            end = space + 1
        parts.append(repr(value[start:end]))
        start = end
    return '(' + ' '.join(parts) + ')'


def _split_line(line, positions):
    base = len(line) - len(line.lstrip(' '))
    continuation = ' ' * (base + 4)
    chunks = []
    start = 0
    while len(line[start:].lstrip() if start else line) + (len(continuation) if start else 0) > LINE_WIDTH:
        left = start + len(line[start:]) - len(line[start:].lstrip()) if start else start
        room = LINE_WIDTH - (len(continuation) if start else 0)
        available = [(column, preference) for column, preference in positions if left < column <= left + room]
        if not available:
            break
        column, _ = min(available, key=lambda pair: (*pair[1], -pair[0]))
        chunk = line[start:column].rstrip()
        if start:
            chunk = continuation + chunk.lstrip()
        chunks.append(chunk)
        start = column
    tail = line[start:]
    return chunks + ([continuation + tail.lstrip()] if start else [tail])


def wrap_generated_python(source):
    lines = source.splitlines()
    long_lines = {n for n, line in enumerate(lines, 1) if len(line) > LINE_WIDTH}
    if not long_lines:
        return source

    positions = defaultdict(list)
    protected = set()
    depth = 0
    previous = None
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        row, column = token.start
        value = token.string
        if token.type == tokenize.STRING and token.end[0] > row:
            protected.update(range(row, token.end[0] + 1))
        if row in long_lines and depth and previous is not None and previous.end[0] == row:
            if token.type == tokenize.STRING and previous.type == tokenize.STRING:
                positions[row].append((column, (depth, 0)))
            elif value in _OPERATORS:
                positions[row].append((column, (depth, 1)))
        if token.type == tokenize.OP and value in _OPEN:
            depth += 1
            positions[row].append((token.end[1], (depth, 2)))
        elif token.type == tokenize.OP and value in _CLOSE:
            depth -= 1
        elif token.type == tokenize.OP and value == ',' and depth:
            positions[row].append((token.end[1], (depth, 0)))
        previous = token

    output = []
    for row, line in enumerate(lines, 1):
        output.extend(_split_line(line, positions[row]) if row in long_lines - protected else [line])
    candidate = '\n'.join(output) + '\n'
    if candidate == source:
        return source
    try:
        if ast.dump(ast.parse(candidate)) == ast.dump(ast.parse(source)):
            return candidate
    except SyntaxError:
        pass
    return source
