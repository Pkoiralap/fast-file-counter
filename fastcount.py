#!/usr/bin/env python3
import argparse
import os
import pwd
import sys
import time
import fastcount

def resolve_uid(owner_str):
    if owner_str is None:
        return -1
    
    try:
        return int(owner_str)
    except ValueError:
        pass

    try:
        return pwd.getpwnam(owner_str).pw_uid
    except KeyError:
        print(f"Error: User '{owner_str}' not found on system.", file=sys.stderr)
        sys.exit(1)

def main():
    parser = argparse.ArgumentParser(
        description="Blazing fast recursive file counter using parallel getdents64 / multithreaded dirent."
    )
    parser.add_argument("path", help="Target directory folder to traverse")
    default_threads = os.cpu_count() or 16
    parser.add_argument("-t", "--threads", type=int, default=default_threads, help=f"Number of worker threads (default: {default_threads} on this machine)")
    parser.add_argument("-o", "--owner", type=str, default=None, help="Optional user ownership filter (username or UID)")
    parser.add_argument("-p", "--progress", action="store_true", help="Print progress every 5 seconds")

    args = parser.parse_args()

    target_path = os.path.expanduser(args.path)
    uid = resolve_uid(args.owner)

    start_time = time.perf_counter()
    stats = fastcount.count_files(path=target_path, threads=args.threads, uid=uid, progress=args.progress)
    elapsed = time.perf_counter() - start_time

    files = stats["files"]
    dirs = stats["dirs"]
    total = stats["total"]
    rate = int(total / max(elapsed, 0.001))

    print(f"\nFinal Count:")
    print(f"  Files:   {files:,}")
    print(f"  Folders: {dirs:,}")
    print(f"  Total:   {total:,} entries in {elapsed:.3f} seconds ({rate:,} entries/sec)")

if __name__ == "__main__":
    main()
