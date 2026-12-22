#!/usr/bin/env python3
"""Package a Minecraft mods folder into independently extractable Discord ZIPs.

Run with Python 3.10+:
    py make_mod_zips.py
    py make_mod_zips.py "C:\\Users\\You\\AppData\\Roaming\\.minecraft\\mods"
    py make_mod_zips.py "C:\\path\\to\\mods" --max-mb 20

    py make_mod_zips.py "%appdata%\.minecraft\mods" --max-mb 20


Only .jar files are included (including nested .jar files); no source file is
modified or deleted. ZIPs and a verification manifest are created directly
inside the input folder. Existing ZIPs and other non-JARs are never included.
No third-party packages are required.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import tempfile
import time
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

DEFAULT_MB = "20"
PREFIX = "Somewhere-Else-mods"
COMPRESSION_LEVEL = 9
CHUNK = 1024 * 1024
# A classic ZIP has 22 bytes for the end-of-central-directory record and, for
# each filename, 30 local-header + 46 central-directory bytes + two names.
# We write to seekable files, without comments, extras, or ZIP64.
ZIP_END = 22


@dataclass(frozen=True)
class Mod:
    path: Path
    name: str
    size: int
    compressed_size: int
    method: int
    sha256: str

    @property
    def weight(self) -> int:
        return self.compressed_size + 76 + 2 * len(self.name.encode("utf-8"))


def human_bytes(n: int) -> str:
    return f"{n / 1_000_000:.3f} MB ({n:,} bytes)"


def limit_bytes(value: str) -> int:
    try:
        number = Decimal(value)
        if not number.is_finite() or not Decimal("0.001") <= number <= Decimal("1000"):
            raise ValueError
        return int(number * 1_000_000)
    except (InvalidOperation, ValueError):
        raise argparse.ArgumentTypeError("Enter a size from 0.001 through 1000 MB.") from None


def scan(folder: Path, *, quiet: bool = False) -> list[Path]:
    """Find actual JARs only; recurse into real directories, not symlinks."""
    paths: list[Path] = []
    ignored = 0

    def on_error(error: OSError) -> None:
        raise error

    for root, dirs, files in os.walk(folder, followlinks=False, onerror=on_error):
        base = Path(root)
        for dirname in list(dirs):
            directory = base / dirname
            if directory.is_symlink():
                raise ValueError(f"Linked subfolder cannot be audited: {directory}. "
                                 "Use a real copy of the mod files.")
            # Ignore our own unfinished staging directories.
            if dirname.startswith(".mod-zips-stage-"):
                dirs.remove(dirname)
        for filename in files:
            path = base / filename
            if path.suffix.lower() != ".jar":
                ignored += 1
                continue
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Not a regular JAR file: {path}")
            paths.append(path)

    if ignored and not quiet:
        print(f"Ignored {ignored} non-JAR file(s), including any previous ZIPs.")
    if not paths:
        raise ValueError(f"No .jar files were found in {folder}")
    if len(paths) > 65_535:
        raise ValueError("Too many files for this classic ZIP format.")
    return sorted(paths, key=lambda p: p.relative_to(folder).as_posix().casefold())


def inspect_mod(path: Path, folder: Path) -> Mod:
    """Precalculate the exact compressed payload and a source content digest."""
    name = path.relative_to(folder).as_posix()
    before = path.stat()
    if before.st_size >= 2_000_000_000:
        raise ValueError(f"JAR is too large for this tool: {name}")
    compressor = zlib.compressobj(COMPRESSION_LEVEL, zlib.DEFLATED, -15)
    digest = hashlib.sha256()
    count = compressed = 0
    with path.open("rb") as source:
        while data := source.read(CHUNK):
            count += len(data)
            digest.update(data)
            compressed += len(compressor.compress(data))
        compressed += len(compressor.flush())
    after = path.stat()
    if count != before.st_size or after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
        raise ValueError(f"File changed while being read: {name}. Close Minecraft and try again.")
    if compressed < count:
        return Mod(path, name, count, compressed, zipfile.ZIP_DEFLATED, digest.hexdigest())
    return Mod(path, name, count, count, zipfile.ZIP_STORED, digest.hexdigest())


def greedy(mods: list[Mod], capacity: int) -> list[list[Mod]]:
    """Best-fit decreasing: fast initial solution, normally already optimal."""
    groups: list[list[Mod]] = []
    free: list[int] = []
    for mod in mods:
        choices = [i for i, remaining in enumerate(free) if remaining >= mod.weight]
        if choices:
            i = min(choices, key=lambda j: free[j])
            groups[i].append(mod)
            free[i] -= mod.weight
        else:
            groups.append([mod])
            free.append(capacity - mod.weight)
    return groups


class SearchTimeout(Exception):
    pass


def fit_in_k(mods: list[Mod], capacity: int, k: int, deadline: float | None) -> list[list[Mod]] | None:
    """Exact feasibility search with symmetric-bin pruning and memoization."""
    free = [capacity] * k
    groups: list[list[Mod]] = [[] for _ in range(k)]
    failed: set[tuple[int, tuple[int, ...]]] = set()
    weights = [m.weight for m in mods]
    n = len(mods)
    suffix = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + weights[i]

    def visit(i: int) -> bool:
        if deadline is not None and time.monotonic() >= deadline:
            raise SearchTimeout
        if i == n:
            return True
        weight = weights[i]
        if weight > max(free) or suffix[i] > sum(r for r in free if r >= weights[-1]):
            return False
        key = (i, tuple(sorted(free)))
        if key in failed:
            return False
        tried: set[int] = set()
        for b in sorted(range(k), key=lambda j: free[j]):
            remaining = free[b]
            if remaining < weight or remaining in tried:
                continue
            tried.add(remaining)
            free[b] -= weight
            groups[b].append(mods[i])
            if visit(i + 1):
                return True
            groups[b].pop()
            free[b] = remaining
            if remaining == capacity:
                break  # All unused bins are equivalent.
        if len(failed) < 500_000:
            failed.add(key)
        return False

    if visit(0):
        return [g for g in groups if g]
    return None


def optimize(mods: list[Mod], capacity: int, seconds: float) -> tuple[list[list[Mod]], bool, int]:
    mods = sorted(mods, key=lambda m: (-m.weight, m.name.casefold(), m.name))
    best = greedy(mods, capacity)
    total = sum(m.weight for m in mods)
    lower = max((total + capacity - 1) // capacity,
                sum(m.weight * 2 > capacity for m in mods))
    if len(best) == lower:
        return best, True, lower
    deadline = None if seconds == 0 else time.monotonic() + seconds
    # Every smaller count is tested, beginning with the mathematical lower bound.
    # If the search times out, report the best solution honestly, not as optimal.
    for k in range(lower, len(best)):
        print(f"Checking whether {k} ZIP(s) can hold everything...", flush=True)
        try:
            result = fit_in_k(mods, capacity, k, deadline)
        except (SearchTimeout, RecursionError):
            return best, False, k
        if result is not None:
            return result, True, k
    return best, True, len(best)


def digest_entry(zf: zipfile.ZipFile, name: str) -> str:
    digest = hashlib.sha256()
    with zf.open(name, "r") as stream:
        while data := stream.read(CHUNK):
            digest.update(data)
    return digest.hexdigest()


def make_zips(folder: Path, maximum: int, seconds: float) -> list[Path]:
    paths = scan(folder)
    print(f"Found {len(paths)} JAR(s). Checking compressed sizes and hashes...", flush=True)
    mods = [inspect_mod(path, folder) for path in paths]

    # Windows filesystems are usually case-insensitive; reject an archive
    # with conflicting paths instead of silently overwriting on extraction.
    seen: set[str] = set()
    for mod in mods:
        folded = mod.name.casefold()
        if folded in seen:
            raise ValueError(f"Conflicting archive path (case-insensitive): {mod.name}")
        seen.add(folded)

    capacity = maximum - ZIP_END
    oversized = [m for m in mods if m.weight > capacity]
    if oversized:
        details = "\n".join(f"  {m.name}: requires {human_bytes(m.weight + ZIP_END)}" for m in oversized)
        raise ValueError(
            f"These individual mods cannot fit inside a {human_bytes(maximum)} ZIP:\n{details}\n"
            "No files were packaged. Increase --max-mb or share those mods separately."
        )

    groups, proven, lower = optimize(mods, capacity, seconds)
    if proven:
        print(f"Minimum possible: {len(groups)} ZIP(s) at this limit.")
    else:
        print(f"Best found: {len(groups)} ZIP(s); lower bound is {lower}. "
              "Use --search-seconds 0 to search without a time limit.")

    # Unique names keep previous runs separate. No existing file is replaced.
    run = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    stem = f"{PREFIX}-{run}"
    width = max(2, len(str(len(groups))))
    written: list[Path] = []
    manifest = [
        "SOMEWHERE ELSE - VERIFIED MOD ZIP SET",
        f"Size limit: {human_bytes(maximum)}",
        f"JAR count: {len(mods)}",
        f"ZIP count: {len(groups)} ({'proven minimum' if proven else 'best found; minimum not proven'})",
        "Extract EVERY ZIP into the same Minecraft mods folder.",
        "",
    ]
    expected = {m.name: m for m in mods}
    archived: set[str] = set()

    # Stage and verify the whole set first. Never publish half a set.
    with tempfile.TemporaryDirectory(prefix=".mod-zips-stage-", dir=folder) as staging:
        stage = Path(staging)
        staged: list[Path] = []
        for n, group in enumerate(groups, 1):
            name = f"{stem}-part-{n:0{width}d}-of-{len(groups):0{width}d}.zip"
            target = stage / name
            with zipfile.ZipFile(target, "w", allowZip64=False, strict_timestamps=False,
                                 compression=zipfile.ZIP_STORED) as zf:
                for mod in sorted(group, key=lambda m: m.name.casefold()):
                    zf.write(mod.path, arcname=mod.name, compress_type=mod.method,
                             compresslevel=COMPRESSION_LEVEL)

            actual = target.stat().st_size
            predicted = ZIP_END + sum(m.weight for m in group)
            if actual > maximum:
                raise ValueError(f"{name} exceeds the limit: {human_bytes(actual)}")
            if actual != predicted:
                raise ValueError(f"Unexpected ZIP metadata size in {name}. No partial set published.")
            with zipfile.ZipFile(target) as zf:
                names = zf.namelist()
                if set(names) != {m.name for m in group} or len(names) != len(group):
                    raise ValueError(f"Missing or duplicate member in {name}")
                for entry in zf.infolist():
                    mod = expected[entry.filename]
                    if entry.filename in archived:
                        raise ValueError(f"Duplicate archived mod: {entry.filename}")
                    if entry.file_size != mod.size or digest_entry(zf, entry.filename) != mod.sha256:
                        raise ValueError(f"Verification failed: {entry.filename}. A source file may have changed.")
                    archived.add(entry.filename)

            print(f"  Part {n}/{len(groups)}: {len(group)} mods, {human_bytes(actual)}")
            manifest.append(f"{name} | {human_bytes(actual)} | {len(group)} JAR(s)")
            for mod in sorted(group, key=lambda m: m.name.casefold()):
                manifest.append(f"  {mod.name}  | SHA-256 {mod.sha256}")
            manifest.append("")
            staged.append(target)

        if archived != set(expected):
            raise ValueError("Final coverage check failed. No partial set published.")
        # Rescan in case a new mod appeared/was removed during the run.
        current = {p.relative_to(folder).as_posix() for p in scan(folder, quiet=True)}
        if current != set(expected):
            raise ValueError("The mods folder changed during packaging. Run again.")

        report = stage / f"{stem}-manifest.txt"
        report.write_text("\n".join(manifest) + "\n", encoding="utf-8")
        staged.append(report)

        try:
            for source in staged:
                target = folder / source.name
                if target.exists():
                    raise FileExistsError(f"Refusing to overwrite {target}")
                source.rename(target)
                written.append(target)
        except BaseException:
            # Roll back this run even if interrupted during publishing.
            for target in written:
                target.unlink(missing_ok=True)
            raise

    print(f"\nVerified all {len(archived)} JARs exactly once. No source files changed.")
    print(f"Saved {len(groups)} ZIP(s) and a manifest directly in:\n{folder}")
    print("Send every ZIP from this run. Everyone extracts all of them into their mods folder.")
    return written


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", nargs="?", help="Path to the Minecraft mods folder; prompted for if omitted.")
    parser.add_argument("--max-mb", type=limit_bytes, metavar="MB", help=f"Maximum ZIP size in decimal MB (default: {DEFAULT_MB}).")
    parser.add_argument("--search-seconds", type=float, default=30,
                        help="Time allowed to prove the minimum (default 30; 0 means no limit).")
    args = parser.parse_args()
    if not 0 <= args.search_seconds < float("inf"):
        parser.error("--search-seconds must be zero or a positive finite number.")
    return args


def main() -> int:
    args = parse_args()
    interactive = args.folder is None
    try:
        if interactive:
            appdata = os.environ.get("APPDATA")
            default = Path(appdata) / ".minecraft" / "mods" if appdata else None
            if default is not None and default.is_dir():
                prompt = f"Mods folder [Enter for {default}]: "
            else:
                prompt = "Paste or drag the mods folder path here: "
            answer = input(prompt).strip().strip('"').strip("'")
            if not answer and default is not None and default.is_dir():
                answer = str(default)
            if not answer:
                raise ValueError("A mods folder is required.")
        else:
            answer = args.folder
        folder = Path(os.path.expandvars(answer)).expanduser().resolve(strict=True)
        if not folder.is_dir():
            raise ValueError(f"Not a directory: {folder}")
        maximum = args.max_mb
        if maximum is None:
            answer = input(f"Maximum ZIP size in MB [Enter for {DEFAULT_MB}]: ").strip() if interactive else ""
            maximum = limit_bytes(answer or DEFAULT_MB)
        make_zips(folder, maximum, args.search_seconds)
        return 0
    except (OSError, ValueError, argparse.ArgumentTypeError, zipfile.BadZipFile, RuntimeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled. Original mods were left unchanged.", file=sys.stderr)
        return 130
    finally:
        if interactive and os.name == "nt":
            try:
                input("\nPress Enter to close...")
            except (EOFError, KeyboardInterrupt):
                pass


if __name__ == "__main__":
    raise SystemExit(main())
