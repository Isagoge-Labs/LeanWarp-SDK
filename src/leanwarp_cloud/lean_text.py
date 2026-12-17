"""Lean source read as text: what is certainly a comment, without a Lean parser.

The SDK and the runtime each carry this file, the same byte for byte, so a strict
check trusts no source the other would doubt.
"""

from __future__ import annotations

import re

# Languages inside Lean whose text holds comment marks that open no comment: a Verso
# document, whose documentation comments (`doc.verso`) Lean elaborates too, and JSX.
_OTHER_LANGUAGE = re.compile(r"[Vv]erso|#doc|Jsx")
# The next comment or quotation, what is likely a string, or (no group) a mark that could
# be either. Each starts with its own characters, so a search skips the rest quickly.
_MARK = re.compile(
    r"""
    # Lean looks for a comment after each whole token, and a token (a project can
    # declare `<--` or `q"`) holds no space: after a space or a newline a mark opens
    # what it says.
    --(?<![^ \n]--)(?P<line>[^\n]*)
    | /-(?<![^ \n]/-)(?P<block>)
    # A string that interpolates nothing: a token (`z}`) could hold its brace.
    | "(?<![^ \n]")(?P<string>[^"\\{]*(?:\\.[^"\\{]*)*")
    | «(?<![^ \n]«)(?P<name>[^»]*»)
    # Not a raw string or the character '"'.
    | "(?<![r#'\\]")(?P<likely>[^"\\]*(?:\\.[^"\\]*)*")
    | --|/-|"|«
    """,
    re.DOTALL | re.VERBOSE,
)
_COMMENT_EDGE = re.compile(r"/-|-/")
# What in a source could read a file other than its imports while it is checked,
# or run the source's own code with IO then, which could: read in all its code, strings
# included (see `names_in_code`).
READS_FILES = re.compile(
    # The letters they start with, which halves the search.
    r"(?=[#CEFHIMPSTbdeimprsuw])(?:"
    # Within longer names too: unsafeIO, mkFilePath, CommandElabM, command_elab,
    # macro_rules; not the English elaborate or Macros.
    r"unsafe|include_str|include_bytes|bv_check|FilePath"
    r"|(?<![a-z])(?:elab|macro)(?![a-z])|(?:Elab|Macro)(?![a-z])"
    # Whole words: file and process IO, and code run while checking.
    r"|(?<![\w'])(?:IO|FS|System|Process|Handle|readFile|readBinFile|pathExists|isDir|readDir"
    r"|walkDir|metadata|#eval|run_cmd|run_meta|run_tac|initialize|builtin_initialize"
    r"|implemented_by|extern|simproc|dsimproc|Tactic|TacticM|MetaM|CoreM)(?![\w']))"
)


def block_comment_end(source: str, start: int) -> int:
    """Where the block or documentation comment opening at ``start`` ends, or -1 when
    it is never closed. Comments nest. Lean passes over the character after ``/-``
    unread, so in ``/-/- text -/`` no second comment opens."""
    depth = 1
    for edge in _COMMENT_EDGE.finditer(source, start + 3):
        depth += 1 if edge.group() == "/-" else -1
        if not depth:
            return edge.end()
    return -1


def names_in_code(
    words: re.Pattern[str], text: str, position: int = 0, *, doubt: bool = True
) -> bool:
    """Whether the Lean code of ``text`` from ``position`` on holds one of ``words``.

    With ``doubt``, only text certain to be a comment is passed over: a string counts,
    and so does all of it from the first mark that could be read two ways, or a comment
    never closed. Without, only code outside strings counts, up to such a mark; what
    is likely a string is one."""
    commented = False
    while named := words.search(text, position):
        word = named.start()
        line = max(position, text.rfind("\n", position, word))
        # A quick answer for most words in code: no `--` before it on its line, and the
        # last block comment before it has closed. One inside a nested comment, after
        # an inner one, counts too.
        if (
            doubt
            and text.find("--", line, word) < 0
            and text.rfind("/-", position, word) <= text.rfind("-/", position, word)
        ):
            return True
        kind = None
        while position <= word:
            mark = _MARK.search(text, position)
            if mark is None or mark.start() > word:
                return True
            kind = mark.lastgroup
            if kind is None or (doubt and kind == "likely"):
                return doubt
            position = block_comment_end(text, mark.start()) if kind == "block" else mark.end()
            if position < 0:
                return doubt
        commented = kind in ("line", "block")
        if doubt and not commented:
            return True
    return doubt and commented and _OTHER_LANGUAGE.search(text) is not None
