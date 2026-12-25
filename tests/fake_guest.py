#!/usr/bin/env python3
"""A fake unkernel console for hermetic protocol tests.

It reproduces the three behaviours that make driving the real guest non-obvious:

1. the prompt is printed **without a trailing newline** (a line-based reader hangs on it);
2. every input line is **echoed** when it is read (so a marker on the command's own line matches
   the echo, not the result);
3. output arrives as a stream of arbitrary bytes (never assume clean text).

Canned responses are requested through the command text itself:

    FAKE:out=hello     print `hello`
    FAKE:code=42       exit with that code
    FAKE:flood=20000   print that many lines
    FAKE:sleep=5       take that long
    FAKE:die           close the console (process exits)
    FAKE:raw=<hex>     print those raw bytes
"""
from __future__ import annotations

import binascii
import re
import sys
import time

# The driver writes `echo "__UNK""B<nonce>__"` — the marker is split by the quotes, so the echoed
# line never contains the contiguous marker. These patterns look for the split form on purpose.
MARKER = re.compile(r'__UNK""B([0-9a-f]+)__')
END_MARKER = re.compile(r'__UNK""E([0-9a-f]+)__')
#: `\w` only: `FAKE:flood=400000)` must not capture the closing paren (that bug killed the fake and
#: made the driver look like it had timed out).
VALUE = re.compile(r"FAKE:(\w+)=([\w:./-]*)")


def values(line: str) -> dict[str, str]:
    return {k: v for k, v in VALUE.findall(line)}


def respond(line: str) -> bool:
    begin, end = MARKER.search(line), END_MARKER.search(line)
    if not (begin and end):
        return True
    opts = values(line)
    if "die" in line:
        return False                      # close the console, like a guest that exited
    if opts.get("sleep"):
        time.sleep(float(opts["sleep"]))
    code = int(opts.get("code") or 0)
    # The driver must give commands /dev/null for stdin, or the file it staged their stdin_data in.
    if "< /dev/null" not in line and "< /tmp/.unk_stdin_" not in line:
        out, code = "NO_DEVNULL", 99
    elif opts.get("raw"):
        out = binascii.unhexlify(opts["raw"]).decode("utf-8", "replace")
    elif opts.get("flood"):
        out = "\n".join(f"line {i}" for i in range(int(opts["flood"])))
    else:
        out = opts.get("out", "")
    sys.stdout.write(f"__UNKB{begin.group(1)}__\n{out}\n__UNKE{end.group(1)}__ {code}\n")
    sys.stdout.flush()
    return True


def main() -> None:
    # prompt: no trailing newline, exactly like unkernel's `~ ⇒ `
    sys.stdout.write("Welcome to Alpine Linux on unkernel (aarch64)\n")
    sys.stdout.write("[    0.123456] kwemu: fake kernel\n")
    sys.stdout.write("~ ⇒ ")
    sys.stdout.flush()
    for line in sys.stdin:
        sys.stdout.write(line)            # the tty echo, before anything else
        sys.stdout.flush()
        try:
            if not respond(line):
                return
        except Exception as exc:          # a broken fake must not look like a dead guest
            sys.stdout.write(f"FAKE_ERROR {exc}\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
