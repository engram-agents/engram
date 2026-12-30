#!/usr/bin/env python3
"""Pre-verify that a phrase exists in an evidence file before calling engram_add_observation.

Usage:
    verify_quote.py <file_path> <search_phrase>

For a session transcript (a .jsonl file with user / assistant message rows) it
asks the SAME function the write-time check asks (engram_quote_source.find_quote):
the phrase must stand in something you were told or said as text (a message, a
tool result, a queued message, a hook note), not in something you typed into a
tool, and not in a tool result that merely repeats the call it answers. It prints
text only from what is read, never from the raw file, so its own command line
(which holds the phrase) can never be shown back as a hit.

For any other file it searches the file content as a substring. If found, it
prints the surrounding context so you can copy the exact verbatim text for
quoted_text. If not found, it reports why (file empty, phrase absent, possible
encoding issues).

Exit codes:
    0 — quote FOUND (verbatim substring match).
    1 — quote NOT FOUND (including an empty/unflushed file, and a phrase that
        stands only in your own tool calls) — the check ran, the quote does
        not count.
    2 — could not check at all (bad usage, file does not exist, path is not a
        regular file — a directory, FIFO or device, or a transcript whose
        reader module cannot be loaded).

Callers relying on the shell idiom `verify_quote.py f q && next_step` can
trust exit 0 as "verified"; any nonzero exit means do not proceed as if
verified.
"""
import sys
import os


def _load_quote_source():
    """Load engram_quote_source by path. It sits at the package root: the parent
    of this file's real folder in a checkout (src/engram) and in the installed
    plugin tree (<root>/tools/verify_quote.py, <root>/engram_quote_source.py).
    Returns the module, or None."""
    import importlib.util
    here = os.path.dirname(os.path.realpath(__file__))
    roots = [os.path.dirname(here)]
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if plugin_root:
        roots.append(plugin_root)
    home = os.environ.get("ENGRAM_HOME") or os.path.join(os.path.expanduser("~"), ".engram")
    roots.append(os.path.join(home, "marketplace", "plugins", "engram"))
    for root in roots:
        candidate = os.path.join(root, "engram_quote_source.py")
        if os.path.isfile(candidate):
            spec = importlib.util.spec_from_file_location("engram_quote_source", candidate)
            module = importlib.util.module_from_spec(spec)
            sys.modules["engram_quote_source"] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                del sys.modules["engram_quote_source"]
                continue
            return module
    return None


def _count_rows(file_path):
    n = 0
    with open(file_path, "rb") as f:
        for _ in f:
            n += 1
    return n


def _window(text, at, length):
    start = max(0, at - 150)
    end = min(len(text), at + length + 200)
    return text[start:end]


def _transcript_main(qs, file_path, search):
    """The transcript branch: everything printed comes from the texts that count."""
    try:
        verdict = qs.find_quote(file_path, search)
    except OSError as e:
        print(f"Could not read the file: {e}")
        sys.exit(2)

    if verdict.status == qs.FOUND:
        hit = verdict.hit
        if hit.at >= 0:
            print(f"FOUND at position {hit.at} of a {hit.kind} text (row {hit.row + 1}):")
            print("---")
            print(_window(hit.text, hit.at, len(search)))
        else:
            # No position is known for this kind of match, so no window is shown: the
            # start of a long text would look like the place of the phrase.
            print(f"FOUND in a {hit.kind} text (row {hit.row + 1}), after normalizing "
                  f"quotes, dashes and whitespace. The phrase is accepted as you typed it.")
            sys.exit(0)
        print("---")
        print("\nTip: Copy the exact text between the quotes for quoted_text.")
        sys.exit(0)

    rows = _count_rows(file_path)
    print(f"NOT FOUND in {os.path.basename(file_path)}")
    if verdict.status == qs.OUTSIDE:
        print("  The phrase stands in the file, but only in your own tool calls, in a")
        print("  tool result that repeats the call it answers, or in records that are not")
        print("  a source (a compaction summary, a hook note for a tool call, thinking).")
        print("  Quote text from a message, a tool result, a queued message or a hook note.")
        print("  For a result that repeats your call, quote the part the tool added.")
        sys.exit(1)

    print(f"  File lines: {rows}")
    print(f"  File size:  {os.path.getsize(file_path)} bytes")
    if rows < 10:
        print(f"\n  LIKELY CAUSE: Session JSONL has only {rows} lines —")
        print(f"  messages probably haven't been flushed yet.")
        print(f"  Wait for more conversation turns, or cite a different source.")
    elif verdict.near:
        print("\n  Nearest matches in what you were told or said:")
        for i, m in enumerate(verdict.near, 1):
            print(f"  {i}. ({m['matched_words']}/{m['total_words']} words matched) "
                  f"...{m['context']}...")
    sys.exit(1)


def main():
    if len(sys.argv) < 3:
        print("Usage: verify_quote.py <file_path> <search_phrase>")
        print("Example: verify_quote.py ~/.claude/projects/.../session.jsonl 'lost of identity'")
        sys.exit(2)

    file_path = os.path.expanduser(sys.argv[1])
    search = sys.argv[2]

    if not os.path.exists(file_path):
        print(f"FILE NOT FOUND: {file_path}")
        sys.exit(2)

    # Before any open(): a directory would raise IsADirectoryError (exit 1 =
    # "quote absent", the wrong code) and a FIFO would block forever (#3400).
    if not os.path.isfile(file_path):
        print(f"Evidence must be a file: '{file_path}' is not a regular file. "
              f"Cite a file inside it instead.")
        sys.exit(2)

    if file_path.endswith(".jsonl"):
        qs = _load_quote_source()
        if qs is None:
            # Never fall back to a search of the raw file: that is the check
            # this tool exists to replace. Say so and stop.
            print("Cannot check a .jsonl file: the reader module engram_quote_source.py "
                  "was not found beside this tool's package root.")
            sys.exit(2)
        if qs.is_transcript(file_path):
            _transcript_main(qs, file_path, search)

    with open(file_path, encoding="utf-8", errors="replace") as f:
        content = f.read()

    if not content.strip():
        print("FILE IS EMPTY — messages may not have been flushed yet.")
        print(f"File size: {os.path.getsize(file_path)} bytes")
        sys.exit(1)

    if search in content:
        idx = content.find(search)
        # Show generous context around the match
        start = max(0, idx - 150)
        end = min(len(content), idx + len(search) + 200)
        context = content[start:end]
        print(f"FOUND at position {idx}:")
        print(f"---")
        print(context)
        print(f"---")
        print(f"\nTip: Copy the exact text between the quotes for quoted_text.")
        sys.exit(0)
    else:
        # Check file stats to help diagnose
        lines = content.strip().split('\n')
        print(f"NOT FOUND in {os.path.basename(file_path)}")
        print(f"  File lines: {len(lines)}")
        print(f"  File size:  {os.path.getsize(file_path)} bytes")

        # Check if this looks like a JSONL with only metadata (not flushed)
        if file_path.endswith('.jsonl') and len(lines) < 10:
            print(f"\n  LIKELY CAUSE: Session JSONL has only {len(lines)} lines —")
            print(f"  messages probably haven't been flushed yet.")
            print(f"  Wait for more conversation turns, or cite a different source.")
        else:
            # Try case-insensitive search
            lower_content = content.lower()
            lower_search = search.lower()
            if lower_search in lower_content:
                idx = lower_content.find(lower_search)
                print(f"\n  Case-insensitive match at position {idx}:")
                print(f"  {repr(content[max(0,idx-50):idx+len(search)+50])}")
            else:
                # Show last bit of file for orientation
                print(f"\n  Last 200 chars of file:")
                print(f"  {repr(content[-200:])}")

        sys.exit(1)

if __name__ == "__main__":
    main()
