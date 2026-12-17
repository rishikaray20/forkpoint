# fx_noise.py -- identical logic, run-to-run noise only.
#
# Usage: python fx_noise.py        (same command for A and B)
#
# Prints object() reprs (memory addresses), id() values ("id=<n>") and a
# fresh temp directory path. With default (built-in) masks forkpoint must
# report 0 divergences (exit 0); with --no-builtin-masks it reports > 0.
# Ids are only kept inside strings containing "id=", never as bare ints.
import os
import tempfile


class Token:
    pass


def main():
    tok = Token()
    obj = object()
    text = f"token {tok!r} obj {obj!r} id={id(obj)}"  # @TEXT
    tmp = tempfile.mkdtemp(prefix="fp-noise-")  # @TMP
    print(text)
    print("tmp", tmp)
    os.rmdir(tmp)


main()
