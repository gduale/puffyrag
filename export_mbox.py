#!/usr/bin/env python3
"""Combine one list's .eml files into a new mboxrd file offline."""
import argparse
from email.utils import parsedate_tz, mktime_tz
from email.parser import BytesHeaderParser
import os
from pathlib import Path
import re
import tempfile
import time

from gmane import DEFAULT_DIR, GROUPS


def export(root, name, dest):
    if dest.exists():
        raise FileExistsError(f"File {dest} already exists. Choose another name.")
    count = 0
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False, suffix=".part") as out:
        tmp = Path(out.name)
        try:
            for folder in sorted((root / name).glob("[0-9]*")):
                if not folder.is_dir() or not folder.name.isdecimal():
                    continue
                files = (p for p in folder.glob("*.eml") if p.stem.isdecimal())
                for path in sorted(files, key=lambda x: int(x.stem)):
                    raw = path.read_bytes().replace(b"\r\n", b"\n")
                    headers = BytesHeaderParser().parsebytes(raw)
                    try:
                        date = time.asctime(time.gmtime(mktime_tz(parsedate_tz(str(headers["Date"])))))
                    except (ValueError, TypeError, OverflowError, OSError):
                        date = time.asctime(time.gmtime(path.stat().st_mtime))
                    out.write(f"From gmane@localhost {date}\n".encode("ascii"))
                    out.write(re.sub(br"(?m)^(>*From )", br">\1", raw))
                    out.write(b"\n" if raw.endswith(b"\n") else b"\n\n")
                    count += 1
            if count == 0:
                raise ValueError(f"No .eml files found under {root / name}")
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.link(tmp, dest)  # Same directory, no overwrite.
        finally:
            tmp.unlink(missing_ok=True)
    return count


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("list", choices=GROUPS)
    cli.add_argument("output", type=Path)
    cli.add_argument("--directory", type=Path, default=DEFAULT_DIR)
    args = cli.parse_args()
    try:
        n = export(args.directory, args.list, args.output)
        print(f"Exported {n} messages to {args.output}")
    except (OSError, ValueError) as err:
        cli.exit(1, f"{err}\n")
