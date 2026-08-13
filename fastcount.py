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
        description="Blazing fast recursive file counter and finder using parallel getdents64 / multithreaded dirent."
    )
    parser.add_argument("path", help="Target directory folder to traverse")
    default_threads = os.cpu_count() or 16
    parser.add_argument("-t", "--threads", type=int, default=default_threads, help=f"Number of worker threads (default: {default_threads} on this machine)")
    parser.add_argument("-o", "--owner", type=str, default=None, help="Optional user ownership filter (username or UID)")
    parser.add_argument("-p", "--progress", action="store_true", help="Print progress every 5 seconds")
    parser.add_argument("-l", "--list", action="store_true", help="Dump discovered paths to stdout (like find)")
    parser.add_argument("-O", "--output", type=str, default=None, help="Save dumped paths to specified file")

    # Options to use with -l or -O
    type_group = parser.add_mutually_exclusive_group()
    type_group.add_argument(
        "--file", "--files", "-file", "-files",
        dest="type",
        action="store_const",
        const="f",
        help="Dump files only when listing (default)"
    )
    type_group.add_argument(
        "--all", "-all", "-a",
        dest="type",
        action="store_const",
        const="all",
        help="Dump all entries (files + folders) when listing"
    )
    type_group.add_argument(
        "--dir", "--dirs", "-dir", "-dirs", "--folders",
        dest="type",
        action="store_const",
        const="d",
        help="Dump folders/directories only when listing"
    )
    parser.set_defaults(type="f")

    args = parser.parse_args()

    target_path = os.path.expanduser(args.path)
    uid = resolve_uid(args.owner)
    output_file = os.path.expanduser(args.output) if args.output else None

    list_files = args.list or (output_file is not None)

    start_time = time.perf_counter()
    stats = fastcount.count_files(
        path=target_path,
        threads=args.threads,
        uid=uid,
        progress=args.progress,
        list=list_files,
        output_file=output_file,
        type=args.type
    )
    elapsed = time.perf_counter() - start_time

    files = stats["files"]
    dirs = stats["dirs"]
    total = stats["total"]
    rate = int(total / max(elapsed, 0.001))

    # Send summary to stderr if stdout is used for piping file paths
    summary_stream = sys.stderr if (args.list and not args.output) else sys.stdout

    print(f"\nFinal Count:", file=summary_stream)
    print(f"  Files:   {files:,}", file=summary_stream)
    print(f"  Folders: {dirs:,}", file=summary_stream)
    print(f"  Total:   {total:,} entries in {elapsed:.3f} seconds ({rate:,} entries/sec)", file=summary_stream)
    if output_file:
        print(f"  Dumped to: {output_file}", file=summary_stream)

if __name__ == "__main__":
    main()
