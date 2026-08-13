#!/usr/bin/env python3
import argparse
import fnmatch
import os
import pwd
import sys
import tempfile
import time
import fastcount

class PathFilter:
    """
    Wildcard path matcher supporting:
      - File globs (e.g. *.tmp, *.log, *this*)
      - Path globs (e.g. /path/*/this, */this, data/*)
      - Directory names (e.g. node_modules, .git, build)
    """
    def __init__(self, pattern_strings, root_dir=None):
        self.patterns = []
        if isinstance(pattern_strings, str):
            pattern_strings = [pattern_strings]
        if pattern_strings:
            for item in pattern_strings:
                if item:
                    for p in item.split(","):
                        p = p.strip()
                        if p:
                            self.patterns.append(p)
        self.root_dir = os.path.abspath(root_dir) if root_dir else ""

    def __bool__(self):
        return len(self.patterns) > 0

    def is_ignored(self, rel_path, full_path=None):
        if not self.patterns:
            return False

        if full_path is None and self.root_dir:
            full_path = os.path.join(self.root_dir, rel_path)

        base_name = os.path.basename(rel_path.rstrip("/"))
        rel_with_slash = "/" + rel_path.lstrip("/")
        parts = [p for p in rel_path.split("/") if p]

        for pat in self.patterns:
            clean_pat = pat.strip()
            # 1. Match relative path directly (e.g. "foo/bar/this" against "*/this" or "*this*")
            if fnmatch.fnmatch(rel_path, clean_pat) or fnmatch.fnmatch(rel_with_slash, clean_pat):
                return True
            
            # 2. Match basename (e.g. "*.tmp", "*this*")
            if fnmatch.fnmatch(base_name, clean_pat):
                return True

            # 3. Match full path (e.g. "/path/*/this")
            if full_path and fnmatch.fnmatch(full_path, clean_pat):
                return True

            # 4. Match directory components (e.g. "node_modules", ".git")
            if any(fnmatch.fnmatch(part, clean_pat) for part in parts):
                return True

            # 5. Match directory prefix (e.g. "build/*" or "build")
            trimmed_pat = clean_pat.rstrip("/*")
            if trimmed_pat and (rel_path == trimmed_pat or rel_path.startswith(trimmed_pat + "/")):
                return True

        return False

    def summary(self):
        return ", ".join(self.patterns) if self.patterns else "None"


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

def scan_directory(dir_path, threads, uid, progress_flag, mode="all", path_filter=None):
    """
    Scans a directory using fastcount C-extension and returns:
    (files_set, dirs_set, stats, scan_time, ignored_count)
    """
    normalized_root = os.path.abspath(os.path.expanduser(dir_path))
    if not os.path.isdir(normalized_root):
        print(f"Error: Directory not found: '{dir_path}'", file=sys.stderr)
        sys.exit(1)

    prefix_len = len(normalized_root.rstrip("/")) + 1

    with tempfile.NamedTemporaryFile(mode="w+", delete=False, prefix="fastcount_cmp_") as tmp:
        tmp_name = tmp.name

    t0 = time.perf_counter()
    stats = fastcount.count_files(
        path=normalized_root,
        threads=threads,
        uid=uid,
        progress=progress_flag,
        list=True,
        output_file=tmp_name,
        type="tagged"
    )
    scan_time = time.perf_counter() - t0

    files_set = set()
    dirs_set = set()
    ignored_count = 0

    with open(tmp_name, "r", encoding="utf-8", errors="replace", buffering=2*1024*1024) as f:
        for line in f:
            if not line:
                continue
            tag = line[0]  # 'F' or 'D'
            if len(line) >= 2 and line[1] == '\t':
                raw_path = line[2:].rstrip("\n")
                if len(raw_path) >= prefix_len:
                    rel_path = raw_path[prefix_len:]
                elif raw_path == normalized_root or raw_path == normalized_root.rstrip("/"):
                    continue
                else:
                    rel_path = raw_path

                if path_filter and path_filter.is_ignored(rel_path, raw_path):
                    ignored_count += 1
                    continue

                if tag == 'F' and mode in ("all", "f"):
                    files_set.add(rel_path)
                elif tag == 'D' and mode in ("all", "d"):
                    dirs_set.add(rel_path)

    try:
        os.remove(tmp_name)
    except OSError:
        pass

    return files_set, dirs_set, stats, scan_time, ignored_count

def format_count(n):
    return f"{n:,}"

def main():
    parser = argparse.ArgumentParser(
        description="High-performance parallel directory comparison tool using fastcount with wildcard ignore filters."
    )
    parser.add_argument("src", help="Source directory path (SRC)")
    parser.add_argument("dest", help="Destination directory path (DEST)")
    
    default_threads = os.cpu_count() or 16
    parser.add_argument("-t", "--threads", type=int, default=default_threads, 
                        help=f"Number of worker threads (default: {default_threads} on this machine)")
    parser.add_argument("-o", "--owner", type=str, default=None, 
                        help="Optional user ownership filter (username or UID)")
    parser.add_argument("-p", "--progress", action="store_true", 
                        help="Print live progress every 5 seconds during scan")
    
    # Comparison mode flags
    type_group = parser.add_mutually_exclusive_group()
    type_group.add_argument(
        "--file", "--files", "-file", "-files",
        dest="mode",
        action="store_const",
        const="f",
        help="Compare files only"
    )
    type_group.add_argument(
        "--all", "-all", "-a",
        dest="mode",
        action="store_const",
        const="all",
        help="Compare both files and folders (default)"
    )
    type_group.add_argument(
        "--dir", "--dirs", "-dir", "-dirs", "--folders",
        dest="mode",
        action="store_const",
        const="d",
        help="Compare folders/directories only"
    )
    parser.set_defaults(mode="all")

    # Ignore options
    parser.add_argument(
        "-i", "--ignore",
        type=str, default=None,
        help="Comma-separated wildcard ignore patterns applied to both SRC and DEST (e.g. '*.tmp,*/cache/*,*this*')"
    )
    parser.add_argument(
        "--src-ignore", "--src_ignore",
        type=str, default=None,
        help="Comma-separated wildcard ignore patterns applied only to SRC (e.g. '/path/*/this,*.log')"
    )
    parser.add_argument(
        "--dst-ignore", "--dst_ignore", "--dest-ignore", "--dest_ignore",
        type=str, default=None,
        help="Comma-separated wildcard ignore patterns applied only to DEST (e.g. '*/backup/*,.DS_Store')"
    )

    parser.add_argument("-s", "--save-diffs", type=str, default=None,
                        help="Directory to save full difference lists (missing_from_dest.txt, extra_in_dest.txt, etc.)")
    parser.add_argument("-m", "--max-display", type=int, default=100,
                        help="Max difference lines to print to terminal (default: 100, 0 for unlimited)")

    args = parser.parse_args()

    src_root = os.path.abspath(os.path.expanduser(args.src))
    dest_root = os.path.abspath(os.path.expanduser(args.dest))
    uid = resolve_uid(args.owner)

    # Initialize Path Filters
    src_patterns = []
    if args.ignore:
        src_patterns.append(args.ignore)
    if args.src_ignore:
        src_patterns.append(args.src_ignore)
    src_filter = PathFilter(src_patterns, root_dir=src_root)

    dest_patterns = []
    if args.ignore:
        dest_patterns.append(args.ignore)
    if args.dst_ignore:
        dest_patterns.append(args.dst_ignore)
    dest_filter = PathFilter(dest_patterns, root_dir=dest_root)

    print(f"\n[1/3] Scanning Source (SRC): {src_root} ...", flush=True)
    if src_filter:
        print(f"      Ignore filters: {src_filter.summary()}", flush=True)
    src_files, src_dirs, src_stats, src_time, src_ignored = scan_directory(
        src_root, threads=args.threads, uid=uid, progress_flag=args.progress, mode=args.mode, path_filter=src_filter
    )
    src_total = len(src_files) + len(src_dirs)
    ignored_info = f", {src_ignored:,} ignored" if src_ignored else ""
    print(f"      Found {src_total:,} items ({len(src_files):,} files, {len(src_dirs):,} folders{ignored_info}) in {src_time:.3f}s", flush=True)

    print(f"\n[2/3] Scanning Destination (DEST): {dest_root} ...", flush=True)
    if dest_filter:
        print(f"      Ignore filters: {dest_filter.summary()}", flush=True)
    dest_files, dest_dirs, dest_stats, dest_time, dest_ignored = scan_directory(
        dest_root, threads=args.threads, uid=uid, progress_flag=args.progress, mode=args.mode, path_filter=dest_filter
    )
    dest_total = len(dest_files) + len(dest_dirs)
    ignored_info_dest = f", {dest_ignored:,} ignored" if dest_ignored else ""
    print(f"      Found {dest_total:,} items ({len(dest_files):,} files, {len(dest_dirs):,} folders{ignored_info_dest}) in {dest_time:.3f}s", flush=True)

    print(f"\n[3/3] Comparing relative directory structures ...", flush=True)
    t_cmp = time.perf_counter()

    # Compare files
    common_files = src_files & dest_files
    src_only_files = src_files - dest_files
    dest_only_files = dest_files - src_files

    # Compare directories
    common_dirs = src_dirs & dest_dirs
    src_only_dirs = src_dirs - dest_dirs
    dest_only_dirs = dest_dirs - src_dirs

    # Totals
    common_total = len(common_files) + len(common_dirs)
    src_only_total = len(src_only_files) + len(src_only_dirs)
    dest_only_total = len(dest_only_files) + len(dest_only_dirs)

    cmp_time = time.perf_counter() - t_cmp
    total_elapsed = src_time + dest_time + cmp_time

    # Output Summary Table
    print("\n" + "=" * 80)
    print("DIRECTORY COMPARISON SUMMARY")
    print("=" * 80)
    print(f"  Source (SRC):       {src_root}")
    if src_filter:
        print(f"    - Ignored:        {src_filter.summary()} ({src_ignored:,} items skipped)")
    print(f"  Destination (DEST): {dest_root}")
    if dest_filter:
        print(f"    - Ignored:        {dest_filter.summary()} ({dest_ignored:,} items skipped)")
    print(f"  Elapsed Time:       {total_elapsed:.3f}s (SRC: {src_time:.3f}s, DEST: {dest_time:.3f}s, Compare: {cmp_time:.3f}s)")
    print("-" * 80)
    print(f"  {'Category':<32} {'Total':>12} {'Files':>12} {'Folders':>12}")
    print("-" * 80)
    print(f"  {'Total in SRC':<32} {format_count(src_total):>12} {format_count(len(src_files)):>12} {format_count(len(src_dirs)):>12}")
    print(f"  {'Total in DEST':<32} {format_count(dest_total):>12} {format_count(len(dest_files)):>12} {format_count(len(dest_dirs)):>12}")
    print(f"  {'Present in BOTH (Matching)':<32} {format_count(common_total):>12} {format_count(len(common_files)):>12} {format_count(len(common_dirs)):>12}")
    print(f"  {'In SRC, NOT in DEST (Missing)':<32} {format_count(src_only_total):>12} {format_count(len(src_only_files)):>12} {format_count(len(src_only_dirs)):>12}")
    print(f"  {'In DEST, NOT in SRC (Extra)':<32} {format_count(dest_only_total):>12} {format_count(len(dest_only_files)):>12} {format_count(len(dest_only_dirs)):>12}")
    print("=" * 80)

    # Prepare detailed differences
    # Missing from DEST (src_only)
    missing_items = []
    for d in sorted(src_only_dirs):
        missing_items.append((d + "/", "FOLDER"))
    for f in sorted(src_only_files):
        missing_items.append((f, "FILE"))

    # Extra in DEST (dest_only)
    extra_items = []
    for d in sorted(dest_only_dirs):
        extra_items.append((d + "/", "FOLDER"))
    for f in sorted(dest_only_files):
        extra_items.append((f, "FILE"))

    # Optional file export
    if args.save_diffs:
        out_dir = os.path.abspath(os.path.expanduser(args.save_diffs))
        os.makedirs(out_dir, exist_ok=True)
        
        missing_path = os.path.join(out_dir, "missing_from_dest.txt")
        extra_path = os.path.join(out_dir, "extra_in_dest.txt")
        common_path = os.path.join(out_dir, "in_both.txt")
        summary_path = os.path.join(out_dir, "summary.txt")

        with open(missing_path, "w", encoding="utf-8") as f:
            for item, kind in missing_items:
                f.write(f"{item}\n")

        with open(extra_path, "w", encoding="utf-8") as f:
            for item, kind in extra_items:
                f.write(f"{item}\n")

        with open(common_path, "w", encoding="utf-8") as f:
            for d in sorted(common_dirs):
                f.write(f"{d}/\n")
            for item in sorted(common_files):
                f.write(f"{item}\n")

        with open(summary_path, "w", encoding="utf-8") as f:
            f.write(f"Source (SRC):       {src_root}\n")
            if src_filter:
                f.write(f"  - Ignored:        {src_filter.summary()} ({src_ignored} items skipped)\n")
            f.write(f"Destination (DEST): {dest_root}\n")
            if dest_filter:
                f.write(f"  - Ignored:        {dest_filter.summary()} ({dest_ignored} items skipped)\n")
            f.write(f"Total in SRC:       {src_total} (Files: {len(src_files)}, Folders: {len(src_dirs)})\n")
            f.write(f"Total in DEST:      {dest_total} (Files: {len(dest_files)}, Folders: {len(dest_dirs)})\n")
            f.write(f"Present in BOTH:    {common_total} (Files: {len(common_files)}, Folders: {len(common_dirs)})\n")
            f.write(f"Missing from DEST:  {src_only_total} (Files: {len(src_only_files)}, Folders: {len(src_only_dirs)})\n")
            f.write(f"Extra in DEST:      {dest_only_total} (Files: {len(dest_only_files)}, Folders: {len(dest_only_dirs)})\n")

        print(f"\n[Saved Lists to '{out_dir}']")
        print(f"  - Missing from DEST: {missing_path} ({len(missing_items):,} lines)")
        print(f"  - Extra in DEST:     {extra_path} ({len(extra_items):,} lines)")
        print(f"  - Present in BOTH:   {common_path} ({common_total:,} lines)")
        print(f"  - Summary Report:    {summary_path}")

    # Comprehensive Difference List output
    print("\nCOMPREHENSIVE DIFFERENCE LIST")
    print("=" * 80)

    max_disp = args.max_display

    print(f"\n[+] In SRC but MISSING from DEST ({len(missing_items):,} items):")
    if not missing_items:
        print("    (None - all source items exist in destination)")
    else:
        limit = len(missing_items) if max_disp <= 0 else min(len(missing_items), max_disp)
        for i in range(limit):
            path_str, kind = missing_items[i]
            print(f"    [{kind:<6}] {path_str}")
        if len(missing_items) > limit:
            print(f"    ... and {len(missing_items) - limit:,} more items (use --max-display 0 or --save-diffs to view all)")

    print(f"\n[-] In DEST but NOT in SRC (Extra in DEST) ({len(extra_items):,} items):")
    if not extra_items:
        print("    (None - no extra items in destination)")
    else:
        limit = len(extra_items) if max_disp <= 0 else min(len(extra_items), max_disp)
        for i in range(limit):
            path_str, kind = extra_items[i]
            print(f"    [{kind:<6}] {path_str}")
        if len(extra_items) > limit:
            print(f"    ... and {len(extra_items) - limit:,} more items (use --max-display 0 or --save-diffs to view all)")
    print()

if __name__ == "__main__":
    main()
