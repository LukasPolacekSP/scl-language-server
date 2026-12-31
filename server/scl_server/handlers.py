import re
from lsprotocol.types import (
    CompletionItem,
    CompletionParams,
    Hover,
    HoverParams,
    MarkupContent,
    MarkupKind,
    DocumentHighlightParams,
    DocumentHighlight,
    DocumentHighlightKind,
    Range,
    Position,
)
from pygls.server import LanguageServer

from parser_structured import get_parser, update_parser

BRACKET_PAIRS = {'(': ')', ')': '(', '{': '}', '}': '{', '[': ']', ']': '['}

def _column_encoding(doc) -> tuple[str, int]:
    """Python codec and bytes per LSP code unit, without a byte-order mark."""
    encoding = getattr(getattr(doc, "position_codec", None), "encoding", None)
    if encoding == "utf-8":
        return "utf-8", 1
    if encoding == "utf-32":
        return "utf-32-le", 4
    return "utf-16-le", 2  # LSP default

def _python_column(doc, line: str, character: int) -> int:
    if line.isascii():
        return character
    codec, size = _column_encoding(doc)
    # A client offset inside a multibyte character stops before that character.
    prefix = line[:character].encode(codec)[:character * size]
    return len(prefix.decode(codec, errors="ignore"))

def _client_column(doc, line: str, index: int) -> int:
    if line.isascii():
        return index
    codec, size = _column_encoding(doc)
    return len(line[:index].encode(codec)) // size

def find_hover_token_with_segment(line: str, char: int) -> tuple[str, int] | None:
    if char > len(line):
        return None
    start = char
    end = char

    while start > 0 and (line[start - 1].isalnum() or line[start - 1] in '._'):
        start -= 1
    while end < len(line) and (line[end].isalnum() or line[end] in '._'):
        end += 1

    token = line[start:end]
    if not token:
        return None

    relative_pos = char - start
    segments = token.split(".")
    seg_index = 0
    offset = 0

    for i, seg in enumerate(segments):
        if offset <= relative_pos <= offset + len(seg):
            seg_index = i
            break
        offset += len(seg) + 1  # +1 for dot

    return token, seg_index

def handle_hover(ls: LanguageServer, params: HoverParams) -> Hover | None:
    doc = ls.workspace.get_text_document(params.text_document.uri)
    update_parser(doc)

    lines = doc.lines
    if params.position.line >= len(lines):
        return None

    line = lines[params.position.line]
    char = _python_column(doc, line, params.position.character)

    token_info = find_hover_token_with_segment(line, char)
    if not token_info:
        return None

    full_token, segment_index = token_info
    path = full_token.split('.')
    target_path = path[:segment_index + 1]
    full_path_str = ".".join(target_path)

    parser = get_parser()
    node = parser.get_node_ci(full_path_str)
    if not node:
        return None

    # Build comment chain
    comment_chain = []
    for i in range(len(target_path)):
        sub_path = ".".join(target_path[:i+1])
        n = parser.get_node_ci(sub_path)
        if n and n.comment:
            comment_chain.append(n.comment)
    comment_str = ", ".join(comment_chain) if comment_chain else ""

    if node.data_type == "STRUCT":
        type_str = "Type: STRUCT"
        comment_out = f"\nComment:\n{comment_str}" if comment_str else ""
        result = f"{type_str}{comment_out}"
    else:
        type_str = f"Type: {node.data_type}"
        default_str = f"\nDefault: {node.default}" if node.default else ""
        comment_out = f"\nComment: {comment_str}" if comment_str else ""
        result = f"{type_str}{default_str}{comment_out}"

    return Hover(contents=MarkupContent(kind=MarkupKind.PlainText, value=result))

def handle_completion(ls: LanguageServer, params: CompletionParams) -> list[CompletionItem]:
    doc = ls.workspace.get_text_document(params.text_document.uri)
    update_parser(doc)

    lines = doc.lines
    if params.position.line >= len(lines):
        return []

    line = lines[params.position.line]
    line = line[:_python_column(doc, line, params.position.character)]
    match = re.search(r'([\w.]+)$', line)
    if not match:
        return []

    full_path = match.group(1)
    path_parts = full_path.split('.')
    prefix = path_parts[-1]
    path = path_parts[:-1]
    parent_path_str = ".".join(path) if path else None

    parser = get_parser()
    if parent_path_str:
        parent_node = parser.get_node_ci(parent_path_str)
        candidates = list(parent_node.children.keys()) if parent_node and parent_node.children else []
    else:
        candidates = list(parser.variables.keys())

    filtered = [c for c in candidates if c.startswith(prefix)]
    return [CompletionItem(label=s) for s in filtered]

def _find_matching_bracket(lines: list[str], pos: Position, step: int) -> Position | None:
    """Scan from pos in the given direction (step=+1 forward, step=-1
    backward) tracking bracket depth, and return the Position of the
    matching bracket, or None if it isn't found."""
    start_char = lines[pos.line][pos.character]
    target_char = BRACKET_PAIRS[start_char]
    stack = 1

    l = pos.line
    while 0 <= l < len(lines):
        line_text = lines[l]
        if l == pos.line:
            char_range = range(pos.character + step, len(line_text) if step > 0 else -1, step)
        else:
            char_range = range(0, len(line_text)) if step > 0 else range(len(line_text) - 1, -1, -1)
        for c in char_range:
            ch = line_text[c]
            if ch == start_char:
                stack += 1
            elif ch == target_char:
                stack -= 1
                if stack == 0:
                    return Position(line=l, character=c)
        l += step
    return None

def handle_highlight(ls: LanguageServer, params: DocumentHighlightParams) -> list[DocumentHighlight]:
    doc = ls.workspace.get_text_document(params.text_document.uri)
    lines = doc.lines
    pos = params.position

    if pos.line >= len(lines):
        return []

    line = lines[pos.line]
    index = _python_column(doc, line, pos.character)
    if index >= len(line):
        return []

    char = line[index]
    if char not in BRACKET_PAIRS:
        return []

    scan_start = Position(line=pos.line, character=index)
    match = _find_matching_bracket(lines, scan_start, step=1 if char in '([{' else -1)
    if match:
        match = Position(
            line=match.line, character=_client_column(doc, lines[match.line], match.character)
        )
        return [
            DocumentHighlight(
                range=Range(start=pos, end=Position(line=pos.line, character=pos.character + 1)),
                kind=DocumentHighlightKind.Text,
            ),
            DocumentHighlight(
                range=Range(start=match, end=Position(line=match.line, character=match.character + 1)),
                kind=DocumentHighlightKind.Text,
            ),
        ]
    return []
