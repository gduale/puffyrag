#!/usr/bin/env python3
"""Download OpenBSD mailing lists from Gmane as .eml files (Python 3.10+, macOS/Linux)."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import time

HOST = "news.gmane.io"
GROUPS = {name: "gmane.os.openbsd." + ("cvs" if name == "source-changes" else name)
          for name in ("tech", "misc", "ports", "bugs", "announce", "source-changes")}
DEFAULT_DIR = Path(__file__).resolve().parent / "archives"
BLOCK = 100
MAILS_PER_PAUSE = 100
PAUSE_SECONDS = 10
MAX_LINE = 1024 * 1024
MAX_ARTICLE = 64 * 1024 * 1024


class Stop(Exception):
    """Stop without advancing past the current article number."""


def atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".part") as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def eml(root, name, num):
    return root / name / f"{num // 1000 * 1000:09d}" / f"{num}.eml"


@contextmanager
def exclusive(root):
    root.mkdir(parents=True, exist_ok=True)
        # Share the lock with earlier versions on existing archives.
    lock_name = ".collecte.lock" if (root / ".collecte.lock").exists() else ".download.lock"
    with (root / lock_name).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("Another download is running in this directory.") from None
        yield


def load(root):
    path = root / "state.json"
    if not path.exists() and (root / "etat.json").exists():
        # Read the original French checkpoint without changing it in place.
        path = root / "etat.json"
        keys = {"listes": "lists", "requêtes": "requests", "reprise": "resume_at",
                "téléchargés": "downloaded", "absents": "missing", "premier": "first",
                "dernier": "last", "bas": "low", "haut": "high", "tour": "turn"}
    else:
        keys = {}
    if not path.exists():
        return {"version": 1, "lists": {}, "requests": 0, "resume_at": 0}
    state = json.loads(path.read_text(encoding="utf-8"),
                       object_hook=lambda obj: {keys.get(k, k): v for k, v in obj.items()})
    if state.get("version") != 1:
        raise Stop("Unsupported download checkpoint version.")
    return state


def save(root, state):
    atomic(root / "state.json", (json.dumps(state, indent=2, ensure_ascii=False)+"\n").encode())


def line(stream):
    data = stream.readline(MAX_LINE + 1)
    if len(data) > MAX_LINE:
        raise Stop("NNTP line too long.")
    if not data.endswith(b"\r\n"):
        raise ConnectionError("NNTP connection lost")
    return data


def response(stream, *allowed):
    reply = line(stream).decode("utf-8", "replace").strip()
    if reply[:3] not in allowed:
        raise Stop(f"Unexpected NNTP response. Download paused. {reply[:200]}")
    return reply.split()


def article(stream, num):
    status = response(stream, "220", "423")
    if status[0] == "423":  # Missing article numbers are common in Usenet archives.
        return None
    if len(status) < 3 or status[1] != str(num):
        raise Stop("The server returned a different article number.")
    raw = bytearray()
    while True:
        chunk = line(stream)
        if chunk == b".\r\n":
            break
        if chunk.startswith(b".."):  # Undo NNTP dot-stuffing.
            chunk = chunk[1:]
        raw.extend(chunk)
        if len(raw) > MAX_ARTICLE:
            raise Stop(f"Article {num} exceeds 64 MiB. Resume at the same article.")
    if b"\r\n\r\n" not in raw:
        raise Stop(f"Article {num} has no separator between headers and body.")
    return raw


class Reader:
    def __init__(self):
        self.sock = self.stream = self.selected = None

    def close(self):
        if self.stream:
            self.stream.close()
        if self.sock:
            self.sock.close()
        self.sock = self.stream = self.selected = None

    def select(self, name):
        if not self.sock:
            self.sock = socket.create_connection((HOST, 119), timeout=45)
            self.stream = self.sock.makefile("rb")
            response(self.stream, "200", "201")
        self.sock.sendall(f"GROUP {GROUPS[name]}\r\n".encode("ascii"))
        parts = response(self.stream, "211")
        if len(parts) < 5 or parts[4] != GROUPS[name]:
            raise Stop("Unexpected NNTP group.")
        self.selected = name
        return int(parts[2]), int(parts[3])

    def get(self, name, num):
        if self.selected != name:
            self.select(name)
        self.sock.sendall(f"ARTICLE {num}\r\n".encode("ascii"))
        return article(self.stream, num)


def next_number(progress, first, last):
    if last < first or last == 0:
        return None
    if "high" not in progress:
        return last
    if progress["high"] < last:
        return max(first, progress["high"] + 1)
    if progress["low"] > first:
        return progress["low"] - 1
    return None


def collect(root, names, limit, delay, reader):
    state = load(root)
    groups = state["lists"]
    # Older checkpoints included 423 responses in the request count.
    state.setdefault("downloaded", sum(p["mails"] for p in groups.values()))
    queue = sorted(names, key=lambda n: groups.get(n, {}).get("turn", 0))
    bounds = {}
    processed = 0

    def request(method, *args):
        for retry in range(4):
            wait = state["resume_at"] - time.time()
            if wait > 0:
                if wait > 5:
                    print(f"Waiting {math.ceil(wait)} s before the next request.", flush=True)
                time.sleep(wait)
            try:
                result = method(*args)
            except Stop:
                state["resume_at"] = time.time() + 1800
                save(root, state)
                raise
            except OSError as exc:
                reader.close()
                state["resume_at"] = time.time() + 60 * 2**retry
                save(root, state)
                if retry == 3:
                    raise Stop(f"Network unavailable after four attempts. {exc}") from exc
                print(f"Network error. Retrying the same article. {exc}", flush=True)
                continue
            state["resume_at"] = 0
            return result

    try:
        while queue and (limit is None or processed < limit):
            name = queue.pop(0)
            p = groups.setdefault(name, {"mails": 0, "missing": 0})
            if name not in bounds:
                bounds[name] = request(reader.select, name)
                p["first"], p["last"] = bounds[name]
                print(f"{name}@ · Gmane range {p['first']} to {p['last']}", flush=True)
                save(root, state)
            for _ in range(BLOCK):
                if limit is not None and processed >= limit:
                    break
                num = next_number(p, *bounds[name])
                if num is None:
                    print(f"{name}@ · up to date for this range.", flush=True)
                    break
                path = eml(root, name, num)
                if shutil.disk_usage(root).free < 2 * 1024**3:
                    raise Stop("Less than 2 GiB of free disk space.")
                # A crash can occur between renaming the .eml file and saving the checkpoint.
                if path.is_file() and path.stat().st_size:
                    present = True
                else:
                    raw = request(reader.get, name, num)
                    state["requests"] += 1
                    present = raw is not None
                    if present:
                        atomic(path, raw)
                        state["downloaded"] += 1
                        if state["downloaded"] % MAILS_PER_PAUSE == 0:
                            state["resume_at"] = time.time() + PAUSE_SECONDS
                        elif delay:
                            state["resume_at"] = time.time() + delay
                p["mails" if present else "missing"] += 1
                p["low"] = min(num, p.get("low", num))
                p["high"] = max(num, p.get("high", num))
                p["turn"] = time.time()
                save(root, state)
                processed += 1
                if processed <= 5 or processed % 10 == 0:
                    print(f"{processed} processed · {name}@ #{num} · "
                          f"{p['mails']} files, {p['missing']} missing articles on this list", flush=True)
            else:
                if next_number(p, *bounds[name]) is not None:
                    queue.append(name)
    finally:
        reader.close()
    print(f"Done. Processed {processed} article numbers in this run.")


def report(root):
    groups = load(root)["lists"]
    print(f"Local archive: {root}")
    if not groups:
        print("No downloads recorded.")
    for name, p in groups.items():
        print(f"{name:15} {p['mails']:7} .eml  {p['missing']:6} missing  "
              f"processed {p.get('low','–')} to {p.get('high','–')}  "
              f"known range {p['first']} to {p['last']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lists", nargs="+", choices=GROUPS, default=list(GROUPS),
                        help="all six lists by default, rotating every 100 article numbers")
    sizes = parser.add_mutually_exclusive_group()
    sizes.add_argument("--limit", type=int, default=600, help="article numbers per run across all lists (default 600)")
    sizes.add_argument("--all", action="store_true", help="scan all known ranges and stop")
    parser.add_argument("--delay", type=float, default=0, help=f"seconds between downloads (default 0, fixed {PAUSE_SECONDS} s pause every {MAILS_PER_PAUSE} messages)")
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIR, help="destination (defaults to archives/ next to the script)")
    parser.add_argument("--status", action="store_true", help="show progress offline")
    opts = parser.parse_args()
    if opts.limit < 1 or not math.isfinite(opts.delay) or opts.delay < 0:
        parser.error("The limit must be positive and the delay must be nonnegative.")
    root = opts.directory.expanduser().resolve()
    if opts.status:
        report(root)
        return
    with exclusive(root):
        collect(root, list(dict.fromkeys(opts.lists)), None if opts.all else opts.limit,
                opts.delay, Reader())
    report(root)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nDownload interrupted. Run the same command to resume.", file=sys.stderr)
        sys.exit(130)
    except (OSError, Stop, ValueError, KeyError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        sys.exit(1)
