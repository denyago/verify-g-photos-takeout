#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Photos Takeout verifier & album-filler
  - hardened (dry-run safe, path guards, preflight)
  - progress + resume + clean-first
  - macOS AppleDouble (._*) files ignored
  - pinned stage headers (won't be cleared), rolling progress auto-cleans
  - optional --no-ansi to avoid cursor control sequences
  - extension-aware lookup & expanded media formats

Requirements (macOS/Homebrew):
    brew install unar

Artifacts (in --report-dir, default /tmp):
- takeout_zip_catalog.tsv
- missing_from_extracted.txt
- sidecars_list.txt
- sidecar_missing.tsv
- sidecar_missing_duplicates.txt
- album_fill_plan.tsv
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict, Counter, deque
from pathlib import Path
from typing import Dict, List, Tuple, Iterable
import shutil
import hashlib
import time

# ---------- UI helpers ----------

class RollingLogger:
    """
    Two zones:
      - pinned (printed once, never cleared): for section/stage headers
      - rolling (last N lines): for live progress; gets cleared/redrawn
    """
    def __init__(self, size: int = 20, enable_ansi: bool = True):
        self.size = size
        self.enable_ansi = enable_ansi and sys.stdout.isatty() and size > 0
        self.buf = deque(maxlen=size)
        self.last_rendered = 0  # how many rolling lines are currently on screen

    def pin(self, line: str):
        ts = time.strftime('%H:%M:%S')
        print(f"[{ts}] {line}")
        sys.stdout.flush()

    def log(self, line: str):
        ts = time.strftime('%H:%M:%S')
        self.buf.append(f"[{ts}] {line}")
        self.render()

    def render(self):
        if not self.enable_ansi:
            # fallback: just print the latest rolling line
            if self.buf:
                print(self.buf[-1])
                sys.stdout.flush()
            return
        # clear previously rendered rolling lines
        for _ in range(self.last_rendered):
            sys.stdout.write('\x1b[1A')  # cursor up
            sys.stdout.write('\x1b[2K')  # erase line
        # draw current buffer
        for line in self.buf:
            print(line)
        sys.stdout.flush()
        self.last_rendered = len(self.buf)

    def section(self, title: str):
        border = "-" * max(10, min(60, len(title) + 10))
        self.pin(border)
        self.pin(title)
        self.pin(border)

def progress_string(done: int, total: int, width: int = 30) -> str:
    if total <= 0:
        return "[----------]"
    filled = int(width * done / total)
    bar = "#" * filled + "-" * (width - filled)
    return f"[{bar}] {done}/{total}"

# ---------- Core logic ----------

MEDIA_EXT_RE = re.compile(
    r'\.(jpg|jpeg|heic|png|gif|webp|tif|tiff|'
    r'dng|nef|cr2|cr3|arw|rw2|orf|raf|srw|pef|'
    r'psd|bmp|mp4|mov|m4v|avi|mkv)$',
    re.IGNORECASE
)
SIDECAR_SUFFIX = '.supplemental-metadata.json'

def is_dot_underscore(path_like) -> bool:
    name = os.path.basename(str(path_like))
    return name.startswith('._')

def run(cmd: List[str], capture=True, check=True, text=True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=capture, check=check, text=text)

def require_cmd(name: str):
    from shutil import which
    if which(name) is None:
        print(f"[FATAL] Required tool '{name}' not found in PATH. Install via Homebrew, e.g. 'brew install unar'.", file=sys.stderr)
        sys.exit(2)

def lsar_json(archive_path: Path) -> dict:
    cp = run(['lsar', '-j', str(archive_path)])
    return json.loads(cp.stdout)

def unar_extract(archive_path: Path, internal_path: str, output_dir: Path) -> None:
    if '..' in Path(internal_path).parts:
        raise ValueError(f"Refusing to extract suspicious internal path: {internal_path}")
    output_dir.mkdir(parents=True, exist_ok=True)
    cmd = ['unar', '-quiet', '-force-overwrite', '-o', str(output_dir), str(archive_path), internal_path]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def build_archive_catalog(archives_dir: Path, cat_tsv: Path, resume: bool, logger: RollingLogger) -> List[Tuple[Path, str, bool]]:
    entries: List[Tuple[Path, str, bool]] = []
    if resume and cat_tsv.exists():
        logger.section("[resume] Using existing catalog")
        with cat_tsv.open('r', encoding='utf-8') as f:
            for raw in f:
                line = raw.rstrip('\n')
                if not line or '\t' not in line:
                    continue
                z, internal = line.split('\t', 1)
                if z and internal:
                    entries.append((Path(z), internal, False))
        logger.pin(f"Catalog entries loaded: {len(entries)}")
        return entries

    zips = sorted(archives_dir.glob('takeout-*.zip'))
    total = len(zips)
    logger.section(f"[1/6] Scanning {total} archive part(s)")
    for i, z in enumerate(zips, 1):
        logger.log(f"{progress_string(i, total)} lsar {z.name}")
        try:
            data = lsar_json(z)
        except subprocess.CalledProcessError as e:
            logger.pin(f"[ERROR] lsar failed on {z}: {e}")
            continue
        contents = data.get('lsarContents') or []
        for it in contents:
            internal = it.get('XADFileName')
            is_dir = bool(it.get('XADIsDirectory'))
            if not internal:
                continue
            entries.append((z, internal, is_dir))
    with cat_tsv.open('w', encoding='utf-8') as f:
        for z, internal, is_dir in entries:
            if not is_dir:
                f.write(f"{z}\t{internal}\n")
    logger.pin(f"Wrote catalog: {cat_tsv} (files only)")
    return entries

def index_catalog(entries: List[Tuple[Path, str, bool]]):
    internal_to_zip: Dict[str, Path] = {}
    basename_to_media_entries: Dict[str, List[Tuple[Path, str]]] = defaultdict(list)
    all_internal_files = set()
    for z, internal, is_dir in entries:
        if is_dir:
            continue
        all_internal_files.add(internal)
        internal_to_zip[internal] = z
        bn = os.path.basename(internal)
        if MEDIA_EXT_RE.search(bn):
            basename_to_media_entries[bn].append((z, internal))
    return internal_to_zip, basename_to_media_entries, all_internal_files

def verify_extraction(all_internal_files: Iterable[str], extracted_root: Path, miss_file: Path, resume: bool, logger: RollingLogger) -> List[str]:
    missing = []
    if resume and miss_file.exists():
        logger.section("[resume] Using existing extraction verification")
        with miss_file.open('r', encoding='utf-8') as f:
            missing = [ln.strip() for ln in f if ln.strip()]
        logger.pin(f"Previously missing: {len(missing)}")
        return missing

    all_list = list(all_internal_files)
    total = len(all_list)
    logger.section(f"[2/6] Verifying extraction of {total} file(s)")
    for i, internal in enumerate(all_list, 1):
        if i % 1000 == 0 or i == total:
            logger.log(f"{progress_string(i, total)} verify: {internal[-80:]}")
        p = extracted_root / internal
        if not p.is_file():
            missing.append(internal)
    with miss_file.open('w', encoding='utf-8') as f:
        for m in sorted(missing):
            f.write(m + '\n')
    logger.pin(f"Missing from extracted tree: {len(missing)} -> {miss_file}")
    return missing

def find_sidecar_jsons(extracted_root: Path, sidecars_list_file: Path, resume: bool, logger: RollingLogger) -> List[Path]:
    if resume and sidecars_list_file.exists():
        logger.section("[resume] Using existing sidecar list")
        paths = [Path(ln.strip()) for ln in sidecars_list_file.read_text(encoding='utf-8').splitlines() if ln.strip()]
        logger.pin(f"Sidecars listed: {len(paths)}")
        return paths

    logger.section("[3/6] Scanning for sidecar JSONs (this can take a while)")
    candidates = []
    bases = [
        extracted_root / 'Takeout' / 'Google Photos',
        extracted_root / 'Google Photos',
        extracted_root,
    ]
    seen = set()
    for base in bases:
        if not base.exists():
            continue
        for root, dirs, files in os.walk(base):
            logger.log(f"scan: {root}")
            for fn in files:
                if is_dot_underscore(fn):
                    continue
                if not fn.endswith(SIDECAR_SUFFIX):
                    continue
                p = Path(root) / fn
                if not p.is_file():
                    continue
                try:
                    with open(p, 'rb') as fh:
                        head = fh.read(1024).lstrip()
                        if not head:
                            continue
                except Exception:
                    continue
                if p not in seen:
                    candidates.append(p)
                    seen.add(p)
    with sidecars_list_file.open('w', encoding='utf-8') as f:
        for p in candidates:
            f.write(str(p) + '\n')
    logger.pin(f"Sidecars found: {len(candidates)} -> {sidecars_list_file}")
    return candidates

def sidecar_missing_media(sidecars: List[Path], sidecar_missing_file: Path, resume: bool, logger: RollingLogger) -> List[Tuple[Path, Path, str]]:
    if resume and sidecar_missing_file.exists():
        logger.section("[resume] Using existing sidecar-missing list")
        rows = []
        with sidecar_missing_file.open('r', encoding='utf-8') as f:
            for line in f:
                if not line.strip():
                    continue
                parts = line.rstrip('\n').split('\t')
                if len(parts) != 3:
                    continue
                sc, album, stem = parts
                rows.append((Path(sc), Path(album), stem))
        logger.pin(f"Sidecars missing media: {len(rows)}")
        return rows

    total = len(sidecars)
    logger.section(f"[4/6] Checking {total} sidecars for missing media")
    missing = []
    for i, j in enumerate(sidecars, 1):
        if i % 1000 == 0 or i == total:
            logger.log(f"{progress_string(i, total)} check: {str(j)[-80:]}")
        if is_dot_underscore(j.name):
            continue
        s = str(j)
        if s.endswith(SIDECAR_SUFFIX):
            s = s[: -len(SIDECAR_SUFFIX)]
        base = Path(s)
        folder = base.parent
        stem = base.name
        has_media = False
        if folder.exists():
            for p in folder.iterdir():
                if not p.is_file():
                    continue
                if is_dot_underscore(p.name):
                    continue
                if p.stem == stem and MEDIA_EXT_RE.search(p.name):
                    has_media = True
                    break
        if not has_media:
            missing.append((j, folder / stem, stem))

    with sidecar_missing_file.open('w', encoding='utf-8') as f:
        for sc, exp_base, stem in missing:
            f.write(f"{sc}\t{exp_base.parent}\t{stem}\n")
    logger.pin(f"Sidecars missing media: {len(missing)} -> {sidecar_missing_file}")
    return missing

def choose_source_for_basename(
    stem: str,
    extracted_root: Path,
    basename_to_media_entries: Dict[str, List[Tuple[Path, str]]]
) -> List[Tuple[str, Path, Path]]:
    """
    Return list of (basename, extracted_source_path_or_None, zip_path).
    If stem already includes an extension, try exact basename (case-insensitive) first.
    Otherwise probe with a list of common extensions.
    """
    candidates: List[Tuple[str, Path, Path]] = []

    # Try exact match if stem already contains an extension
    if '.' in stem:
        target = stem.lower()
        for bn, lst in basename_to_media_entries.items():
            if bn.lower() == target:
                for (zip_path, internal) in lst:
                    extracted_path = extracted_root / internal
                    candidates.append((bn, extracted_path if extracted_path.is_file() else None, zip_path))
        if candidates:
            return candidates

    # Probe common extensions if no exact match or no extension in stem
    probes = [
        f"{stem}.JPG", f"{stem}.JPEG", f"{stem}.HEIC",
        f"{stem}.PNG", f"{stem}.WEBP",
        f"{stem}.TIF", f"{stem}.TIFF",
        f"{stem}.DNG", f"{stem}.NEF", f"{stem}.CR2", f"{stem}.CR3",
        f"{stem}.ARW", f"{stem}.RW2", f"{stem}.ORF", f"{stem}.RAF", f"{stem}.SRW", f"{stem}.PEF",
        f"{stem}.PSD", f"{stem}.BMP",
        f"{stem}.MP4", f"{stem}.MOV", f"{stem}.M4V", f"{stem}.AVI", f"{stem}.MKV",
    ]
    seen = set()
    for bn in probes:
        for (zip_path, internal) in basename_to_media_entries.get(bn, []):
            key = (str(zip_path), internal)
            if key in seen:
                continue
            seen.add(key)
            extracted_path = extracted_root / internal
            candidates.append((bn, extracted_path if extracted_path.is_file() else None, zip_path))
    return candidates

def sha1sum(p: Path) -> str:
    h = hashlib.sha1()
    with p.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()

def copy_into_album(target_album_folder: Path, target_filename: str, src_file: Path, dry_run: bool, action: str):
    target_album_folder.mkdir(parents=True, exist_ok=True)
    target_path = target_album_folder / target_filename
    if target_path.exists():
        print(f"  [SKIP] already exists: {target_path}")
        return
    if dry_run:
        print(f"  [DRY] {action}: {src_file} -> {target_path}")
        return
    if action == 'move':
        shutil.move(str(src_file), str(target_path))
        print(f"  [OK ] moved: {target_path}")
    else:
        shutil.copy2(src_file, target_path)
        print(f"  [OK ] copied: {target_path}")

def warn_gap_in_parts(archives_dir: Path):
    parts = []
    for z in archives_dir.glob('takeout-*-1-*.zip'):
        m = re.search(r'-1-0*([0-9]+)\.zip$', z.name)
        if m:
            parts.append(int(m.group(1)))
    if parts:
        parts.sort()
        expect = list(range(parts[0], parts[-1]+1))
        missing = sorted(set(expect) - set(parts))
        if missing:
            print(f"[WARN] Missing ZIP parts: {missing}. Re-download may be required.", file=sys.stderr)

def main():
    ap = argparse.ArgumentParser(description="Verify Google Photos Takeout and fill missing album media from archives/extracted tree.")
    ap.add_argument('--archives', required=True, type=Path, help='Directory with takeout-*.zip parts')
    ap.add_argument('--extracted', required=True, type=Path, help='Root folder containing Takeout/… (the extracted export)')
    ap.add_argument('--yes', action='store_true', help='Do not prompt; perform copy/extract automatically')
    ap.add_argument('--dry-run', action='store_true', help='Show planned actions without writing changes')
    ap.add_argument('--action', choices=['copy','move'], default='copy', help='When filling albums, copy (default) or move media')
    ap.add_argument('--checksum', action='store_true', help='If destination exists, verify content matches before skipping')
    ap.add_argument('--report-dir', type=Path, default=Path('/tmp'), help='Directory to write CSV/TSV reports')
    ap.add_argument('--resume', action='store_true', default=True, help='Resume from existing artifacts when present (default)')
    ap.add_argument('--restart', action='store_true', help='Ignore artifacts and recompute all steps')
    ap.add_argument('--clean-first', action='store_true', help='Delete known artifact files in report-dir before running')
    ap.add_argument('--buffer', type=int, default=20, help='Number of rolling progress lines to keep on screen')
    ap.add_argument('--no-ansi', action='store_true', help='Disable cursor control; always print new lines')
    args = ap.parse_args()

    require_cmd('lsar')
    require_cmd('unar')

    archives_dir: Path = args.archives.expanduser()
    extracted_root: Path = args.extracted.expanduser()
    report_dir: Path = args.report_dir
    report_dir.mkdir(parents=True, exist_ok=True)

    cat_tsv = report_dir / 'takeout_zip_catalog.tsv'
    miss_file = report_dir / 'missing_from_extracted.txt'
    sidecars_list_file = report_dir / 'sidecars_list.txt'
    sidecar_missing_file = report_dir / 'sidecar_missing.tsv'
    dup_txt = report_dir / 'sidecar_missing_duplicates.txt'
    plan_tsv = report_dir / 'album_fill_plan.tsv'

    if args.clean_first:
        for p in [cat_tsv, miss_file, sidecars_list_file, sidecar_missing_file, dup_txt, plan_tsv]:
            if p.exists():
                try:
                    p.unlink()
                except Exception as e:
                    print(f"[WARN] Could not delete {p}: {e}", file=sys.stderr)

    resume = args.resume and not args.restart

    warn_gap_in_parts(archives_dir)

    logger = RollingLogger(size=args.buffer, enable_ansi=not args.no_ansi)

    # 1) catalog
    entries = build_archive_catalog(archives_dir, cat_tsv, resume, logger)

    # 2) indexes
    internal_to_zip, basename_to_media_entries, all_internal_files = index_catalog(entries)

    # 3) verify extraction
    missing_from_extracted = verify_extraction(all_internal_files, extracted_root, miss_file, resume, logger)

    # 4) sidecar list
    sidecars = find_sidecar_jsons(extracted_root, sidecars_list_file, resume, logger)

    # 5) sidecar missing
    sidecar_missing = sidecar_missing_media(sidecars, sidecar_missing_file, resume, logger)

    # duplicates
    stem_counts = Counter([stem for _, _, stem in sidecar_missing])
    with dup_txt.open('w', encoding='utf-8') as f:
        for stem, cnt in stem_counts.most_common():
            if cnt > 1:
                f.write(f"{stem}\t{cnt}\n")
    logger.pin(f"Stems missing across multiple albums: {sum(1 for c in stem_counts.values() if c>1)} (details: {dup_txt})")

    # plan
    with plan_tsv.open('w', encoding='utf-8') as f:
        f.write("album_folder\tdesired_filename\tsource_state\tsource_path_or_zip\tinternal_if_zip\n")
        for (sidecar_path, expected_base_path, stem) in sidecar_missing:
            album_folder = sidecar_path.parent
            candidates = choose_source_for_basename(stem, extracted_root, basename_to_media_entries)
            if not candidates:
                desired = stem if '.' in stem else f"{stem}<unknown-ext>"
                f.write(f"{album_folder}\t{desired}\tMISSING\t-\t-\n")
                continue
            chosen_bn, extracted_src, zip_path = None, None, None
            for bn, ex_src, zp in candidates:
                if ex_src is not None:
                    chosen_bn, extracted_src, zip_path = bn, ex_src, None
                    break
            if chosen_bn is None:
                chosen_bn, extracted_src, zip_path = candidates[0]
            if extracted_src is not None:
                f.write(f"{album_folder}\t{chosen_bn}\tEXTRACTED\t{extracted_src}\t-\n")
            else:
                z_internal = None
                for zp, internal in basename_to_media_entries.get(chosen_bn, []):
                    if str(zp) == str(zip_path):
                        z_internal = internal
                        break
                f.write(f"{album_folder}\t{chosen_bn}\tARCHIVE\t{zip_path}\t{z_internal}\n")
    logger.section("[5/6] Plan written")
    logger.pin(f"{plan_tsv}")

    # preview & apply
    to_fix = []
    with plan_tsv.open('r', encoding='utf-8') as f:
        next(f, None)
        for line in f:
            parts = line.rstrip('\n').split('\t')
            if len(parts) != 5:
                continue
            album, desired, state, src, internal = parts
            if state in ('EXTRACTED','ARCHIVE'):
                to_fix.append((Path(album), desired, state, Path(src) if state=='EXTRACTED' else Path(src), internal))

    logger.section(f"[6/6] Apply phase ({len(to_fix)} files available to place)")

    proceed = args.yes
    if not args.yes:
        ans = input(f"{'(DRY) ' if args.dry_run else ''}Copy/move into album folders? ({len(to_fix)} files) [y/N]: ").strip().lower()
        proceed = ans in ('y','yes')
    if not proceed:
        print("No changes made. Inspect reports in:", report_dir)
        return

    total = len(to_fix)
    for i, (album_folder, desired, state, src, internal) in enumerate(to_fix, 1):
        logger.log(f"{progress_string(i, total)} place: {album_folder.name}/{desired}  <- {state}")
        if args.dry_run:
            print(f"  [DRY] would place into album: {album_folder}/{desired}")
            if state == 'ARCHIVE':
                print(f"  [DRY] would extract from ZIP: {src} :: {internal}")
            continue

        if state == 'EXTRACTED':
            src_path = src
        else:
            z_internal = internal
            if not z_internal:
                print(f"[WARN] No internal path for {desired} in {src}", file=sys.stderr)
                continue
            tmpdir = album_folder / '.unar_tmp'
            try:
                unar_extract(src, z_internal, tmpdir)
                candidate = tmpdir / z_internal
                if candidate.is_file():
                    src_path = candidate
                else:
                    candidate2 = tmpdir / os.path.basename(z_internal)
                    if candidate2.is_file():
                        src_path = candidate2
                    else:
                        print(f"[WARN] Could not locate extracted file for {desired}", file=sys.stderr)
                        continue
            except subprocess.CalledProcessError as e:
                print(f"[ERROR] unar failed for {src} :: {z_internal}: {e}", file=sys.stderr)
                continue

        dest_path = album_folder / desired
        if dest_path.exists() and args.checksum:
            try:
                if sha1sum(dest_path) != sha1sum(src_path):
                    print(f"[WARN] Destination exists with different content: {dest_path}", file=sys.stderr)
            except Exception as e:
                print(f"[WARN] Checksum failed for {dest_path}: {e}", file=sys.stderr)

        copy_into_album(album_folder, desired, src_path, dry_run=False, action=args.action)

        tmp_root = album_folder / '.unar_tmp'
        if tmp_root.exists() and tmp_root.is_dir() and tmp_root.parent == album_folder:
            try:
                shutil.rmtree(tmp_root)
            except Exception:
                pass

    print("Done.")
    print(f"Reports in: {report_dir}")
    print("  - takeout_zip_catalog.tsv")
    print("  - missing_from_extracted.txt")
    print("  - sidecars_list.txt")
    print("  - sidecar_missing.tsv")
    print("  - sidecar_missing_duplicates.txt")
    print("  - album_fill_plan.tsv")

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
