#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Google Photos Takeout verifier & album-filler (hardened)

Requirements (macOS/Homebrew):
    brew install unar

What it does:
1) Builds a catalogue of everything inside your Takeout ZIP parts using `lsar -j`.
2) Verifies that archive files have been extracted under your extracted root.
3) Scans album sidecar JSONs (*.supplemental-metadata.json) and checks if the
   corresponding media file is present next to them.
4) Creates a report of missing-by-album media and shows where that media exists
   elsewhere (by filename) in the extracted tree or, if not extracted yet,
   which ZIP it resides in.
5) Optionally (with --yes) copies or moves the media into the album folders.
   If the source media isn't extracted, it will `unar` just that file into place.
   (Never extracts in --dry-run.)

It highlights if multiple albums miss the same photo (same basename).

Usage example:
    python3 takeout_verify.py \
      --archives "/Users/di/Downloads/GPhotos" \
      --extracted "/Volumes/Photo/Google-TakeAway/20250915" \
      --dry-run

    python3 takeout_verify.py \
      --archives "/Users/di/Downloads/GPhotos" \
      --extracted "/Volumes/Photo/Google-TakeAway/20250915" \
      --yes --action copy --checksum
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict, Counter
from pathlib import Path
from typing import Dict, List, Tuple, Iterable
import shutil
import hashlib
import io

class _Tee(io.TextIOBase):
    def __init__(self, *streams):
        self._streams = streams
    def write(self, s):
        for st in self._streams:
            st.write(s)
            st.flush()
        return len(s)
    def flush(self):
        for st in self._streams:
            st.flush()

def _clean_reports(report_dir: Path):
    patterns = [
        'takeout_zip_catalog.tsv',
        'missing_from_extracted.txt',
        'sidecar_missing_duplicates.txt',
        'album_fill_plan.tsv',
        'extensionless_media.tsv',
    ]
    removed = 0
    for name in patterns:
        f = report_dir / name
        if f.exists():
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
    print(f"[init] cleaned {removed} old report files in {report_dir}")

MEDIA_EXT_RE = re.compile(
    r'\.(jpg|jpeg|heic|png|gif|webp|tif|tiff|bmp|'
    r'mp4|mov|m4v|avi|mkv|webm|3gp|3g2|mpeg|mpg|mpe|'
    r'dng|cr2|cr3|nef|arw|raf|rw2|orf|srw|pef|rw1|nrw|'
    r'thm)$',
    re.IGNORECASE
)
SIDECAR_SUFFIX = '.supplemental-metadata.json'

def run(cmd: List[str], capture=True, check=True, text=True) -> subprocess.CompletedProcess:
    """Run a command and return CompletedProcess; raises CalledProcessError on failure when check=True."""
    return subprocess.run(cmd, capture_output=capture, check=check, text=text)

def require_cmd(name: str):
    """Fail fast if required external tool is missing."""
    from shutil import which
    if which(name) is None:
        print(f"[FATAL] Required tool '{name}' not found in PATH. Install via Homebrew, e.g. 'brew install unar'.", file=sys.stderr)
        sys.exit(2)

def lsar_json(archive_path: Path) -> dict:
    """Run lsar -j on a single archive and return parsed JSON."""
    cp = run(['lsar', '-j', str(archive_path)])
    return json.loads(cp.stdout)

def unar_extract(archive_path: Path, internal_path: str, output_dir: Path) -> None:
    """
    Extract a single internal path from the archive into output_dir using unar.
    Keeps internal subfolders; we'll move/rename afterward if needed.
    """
    # Safety: reject path traversal inside archives
    if '..' in Path(internal_path).parts:
        raise ValueError(f"Refusing to extract suspicious internal path: {internal_path}")
    output_dir.mkdir(parents=True, exist_ok=True)
    # unar arguments: quiet, force overwrite, output dir, archive, internal path
    cmd = ['unar', '-quiet', '-force-overwrite', '-o', str(output_dir), str(archive_path), internal_path]
    # don't capture to stream progress; but silence output
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def build_archive_catalog(archives_dir: Path) -> List[Tuple[Path, str, bool]]:
    """
    Return a list of (zip_path, internal_path, is_dir) for all items across takeout-*.zip in archives_dir.
    """
    entries: List[Tuple[Path, str, bool]] = []
    zips = sorted(archives_dir.glob('takeout-*.zip'))
    if not zips:
        print(f"[WARN] No takeout-*.zip archives found under {archives_dir}", file=sys.stderr)
    for z in zips:
        try:
            data = lsar_json(z)
        except subprocess.CalledProcessError as e:
            print(f"[ERROR] lsar failed on {z}: {e}", file=sys.stderr)
            continue
        contents = data.get('lsarContents') or []
        for it in contents:
            internal = it.get('XADFileName')
            is_dir = bool(it.get('XADIsDirectory'))
            if not internal:
                continue
            entries.append((z, internal, is_dir))
    return entries

def index_catalog(entries: List[Tuple[Path, str, bool]]):
    """
    Build helper indexes:
      - internal_to_zip: internal path -> zip path
      - basename_to_media_entries: base filename -> list of (zip, internal)
      - all_internal_files: set of internal file paths (files only)
    """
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

def verify_extraction(all_internal_files: Iterable[str], extracted_root: Path) -> List[str]:
    """
    Check that each internal file exists at extracted_root / internal_path.
    Return list of internal paths that are missing from the extracted tree.
    """
    missing = []
    for internal in all_internal_files:
        p = extracted_root / internal
        if not p.is_file():
            missing.append(internal)
    return missing

def find_sidecar_jsons(extracted_root: Path) -> List[Path]:
    """Find all *.supplemental-metadata.json files under extracted_root/Google Photos (albums & others)."""
    candidates = []
    likely = [
        extracted_root / 'Takeout' / 'Google Photos',
        extracted_root / 'Google Photos',
        extracted_root,  # fallback
    ]
    seen = set()
    for base in likely:
        if base.exists():
            for p in base.rglob(f'*{SIDECAR_SUFFIX}'):
                if p.is_file():
                    if p not in seen:
                        candidates.append(p)
                        seen.add(p)
    return candidates

def sidecar_missing_media(sidecars: List[Path]) -> List[Tuple[Path, Path, str]]:
    """
    For each sidecar, check if a sibling media with same basename exists.
    Return list of tuples: (sidecar_path, expected_media_path_without_ext, basename).
    """
    missing = []
    for j in sidecars:
        s = str(j)
        if s.endswith(SIDECAR_SUFFIX):
            s = s[: -len(SIDECAR_SUFFIX)]
        base = Path(s)
        folder = base.parent
        stem = base.name  # expected basename without extension
        has_media = False
        # Scan siblings for any media that matches the stem (case-insensitive on ext)
        if folder.exists():
            for p in folder.iterdir():
                if not p.is_file():
                    continue
                if p.name.startswith('._'):
                    continue  # ignore AppleDouble files
                if p.name.endswith('.json'):
                    continue
                # match exact basename (stem + extension), or extensionless file
                if p.stem == stem and (MEDIA_EXT_RE.search(p.name) or p.suffix == ''):
                    has_media = True
                    break
        if not has_media:
            missing.append((Path(j), folder / stem, stem))
    return missing


MIME_EXT_MAP = {
    'image/jpeg': '.jpg',
    'image/png': '.png',
    'image/heic': '.heic',
    'image/heif': '.heic',
    'image/tiff': '.tif',
    'image/bmp': '.bmp',
    'image/webp': '.webp',
    'video/mp4': '.mp4',
    'video/quicktime': '.mov',
    'video/x-msvideo': '.avi',
    'video/x-matroska': '.mkv',
    'video/webm': '.webm',
    'video/3gpp': '.3gp',
    'video/3gpp2': '.3g2',
    'video/mpeg': '.mpg',
    'application/octet-stream': None,
}

def mime_type(path: Path) -> str:
    try:
        cp = subprocess.run(['file', '-b', '--mime-type', str(path)], capture_output=True, text=True, check=True)
        return cp.stdout.strip()
    except Exception:
        return ''

def detect_extensionless_media(sidecars: List[Path]) -> List[dict]:
    """
    Find cases where a sidecar 'name.supplemental-metadata.json' sits next to a file 'name' (no extension).
    Return list of dicts with keys: folder, stem, media_path, sidecar_path, mime, suggested_ext.
    """
    findings = []
    for j in sidecars:
        s = str(j)
        if not s.endswith(SIDECAR_SUFFIX):
            continue
        stem = s[: -len(SIDECAR_SUFFIX)]
        media = Path(stem)
        if media.exists() and media.is_file() and media.suffix == '':
            m = mime_type(media)
            suggested = MIME_EXT_MAP.get(m, None)
            findings.append({
                'folder': str(media.parent),
                'stem': media.name,
                'media_path': media,
                'sidecar_path': Path(s),
                'mime': m,
                'suggested_ext': suggested,
            })
    return findings

def fix_extensionless_media(findings: List[dict], dry_run: bool, force: bool):
    """
    For each finding, rename 'folder/stem' -> 'folder/stem<ext>' and adjust sidecar:
      'folder/stem.supplemental-metadata.json' -> 'folder/stem<ext>.supplemental-metadata.json'
    Skip when suggested_ext is None.
    """
    for f in findings:
        media: Path = f['media_path']
        sidecar: Path = f['sidecar_path']
        ext = f['suggested_ext']
        if not ext:
            print(f"  [SKIP] {media} mime='{f['mime']}' -> unknown extension")
            continue
        target_media = media.with_name(media.name + ext)
        target_sidecar = sidecar.with_name(media.name + ext + SIDECAR_SUFFIX)
        # Conflicts
        if target_media.exists() and not force:
            print(f"  [SKIP] target exists: {target_media} (use --force to overwrite)")
            continue
        if target_sidecar.exists() and not force:
            print(f"  [SKIP] target exists: {target_sidecar} (use --force to overwrite)")
            continue
        if dry_run:
            print(f"  [DRY] rename {media.name} -> {target_media.name}")
            print(f"  [DRY] rename {sidecar.name} -> {target_sidecar.name}")
            continue
        # Perform renames
        try:
            if target_media.exists() and force:
                target_media.unlink()
            media.rename(target_media)
            if target_sidecar.exists() and force:
                target_sidecar.unlink()
            sidecar.rename(target_sidecar)
            print(f"  [OK ] fixed: {target_media.name} (+ sidecar)")
        except Exception as e:
            print(f"  [ERR] failed to fix {media}: {e}", file=sys.stderr)


def choose_source_for_basename(stem: str, extracted_root: Path, basename_to_media_entries: Dict[str, List[Tuple[Path, str]]]) -> List[Tuple[str, Path, Path]]:
    """
    Given a stem (e.g., 'DSC06959' or 'DSC06959-edited'), find candidate source files:
    - First, look for exact basename matches in the catalog index across archives (any folder).
    - Return list of triples: (basename, extracted_source_path_if_exists, archive_zip_path_if_needed)
      If extracted_source_path_if_exists is None, it means we must extract from the zip.
    """
    candidates: List[Tuple[str, Path, Path]] = []
    probes = [
        f"{stem}.JPG", f"{stem}.JPEG", f"{stem}.HEIC", f"{stem}.PNG", f"{stem}.WEBP",
        f"{stem}.TIF", f"{stem}.TIFF", f"{stem}.BMP",
        f"{stem}.MP4", f"{stem}.MOV", f"{stem}.M4V", f"{stem}.AVI", f"{stem}.MKV", f"{stem}.WEBM", f"{stem}.3GP", f"{stem}.3G2",
        f"{stem}.DNG", f"{stem}.CR2", f"{stem}.CR3", f"{stem}.NEF", f"{stem}.ARW", f"{stem}.RAF", f"{stem}.RW2", f"{stem}.ORF", f"{stem}.SRW", f"{stem}.PEF", f"{stem}.RW1", f"{stem}.NRW",
        f"{stem}.THM"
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
    """Optional: warn if takeout-…-1-###.zip sequence has gaps."""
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
    ap.add_argument('--clean-first', action='store_true', help='Remove old report files in --report-dir before writing new ones')
    ap.add_argument('--log', type=Path, help='Path to a log file; all output will be tee\'d here')
    ap.add_argument('--fix-extensionless', action='store_true', help='Rename extensionless media next to sidecars (and adjust sidecars)')
    ap.add_argument('--force', action='store_true', help='Overwrite targets when fixing extensionless media')
    args = ap.parse_args()

    # Preflight: ensure external tools are present
    require_cmd('lsar')
    require_cmd('unar')
    require_cmd('file')

    archives_dir: Path = args.archives.expanduser()
    extracted_root: Path = args.extracted.expanduser()
    report_dir: Path = args.report_dir
    # Setup logging tee if requested
    if args.log:
        report_dir.mkdir(parents=True, exist_ok=True)
        lf = open(args.log, 'a', encoding='utf-8')
        sys.stdout = _Tee(sys.stdout, lf)
        sys.stderr = _Tee(sys.stderr, lf)
        print(f"[init] logging to {args.log}")
    # Clean previous reports if requested
    if args.clean_first:
        report_dir.mkdir(parents=True, exist_ok=True)
        _clean_reports(report_dir)

    warn_gap_in_parts(archives_dir)

    print(f"[1/6] Scanning archives under: {archives_dir}")
    entries = build_archive_catalog(archives_dir)
    print(f"  - archives scanned: {len({z for z,_,_ in entries})}")
    print(f"  - catalog entries:  {len(entries)}")

    print(f"[2/6] Building indexes…")
    internal_to_zip, basename_to_media_entries, all_internal_files = index_catalog(entries)

    # Persist catalog for later inspection
    cat_tsv = report_dir / 'takeout_zip_catalog.tsv'
    with cat_tsv.open('w', encoding='utf-8') as f:
        for z, internal, is_dir in entries:
            if not is_dir:
                f.write(f"{z}\t{internal}\n")
    print(f"  - wrote catalog: {cat_tsv}")

    print(f"[3/6] Verifying extraction under: {extracted_root}")
    missing_from_extracted = verify_extraction(all_internal_files, extracted_root)
    miss_file = report_dir / 'missing_from_extracted.txt'
    with miss_file.open('w', encoding='utf-8') as f:
        for m in sorted(missing_from_extracted):
            f.write(m + '\n')
    print(f"  - files missing from extracted tree: {len(missing_from_extracted)}")
    print(f"  - list: {miss_file}")

    print(f"[4/6] Scanning sidecar JSONs to detect album-missing media…")
    sidecars = find_sidecar_jsons(extracted_root)
    sidecar_missing = sidecar_missing_media(sidecars)
    print(f"  - sidecars total: {len(sidecars)}")
    print(f"  - sidecars missing media next to them: {len(sidecar_missing)}")
    # Extensionless media report & optional fix
    extless = detect_extensionless_media(sidecars)
    extrep = report_dir / 'extensionless_media.tsv'
    with extrep.open('w', encoding='utf-8') as f:
        f.write('folder\tstem\tmime\tsuggested_ext\n')
        for it in extless:
            f.write(f"{it['folder']}\t{it['stem']}\t{it['mime']}\t{it['suggested_ext'] or ''}\n")
    print(f"  - extensionless media next to sidecars: {len(extless)} (report: {extrep})")
    if args.fix_extensionless and extless:
        print('[STEP] Fixing extensionless media (rename & adjust sidecars)…')
        fix_extensionless_media(extless, dry_run=args.dry_run, force=args.force)


    # Build tasks: for each missing, find source candidates
    tasks = []  # each: dict with keys {album_folder, desired_filename, stem, sidecar, candidates}
    stem_counts = Counter()
    for sidecar_path, expected_base_path, stem in sidecar_missing:
        album_folder = sidecar_path.parent
        candidates = choose_source_for_basename(stem, extracted_root, basename_to_media_entries)
        tasks.append({
            'album_folder': album_folder,
            'desired_filename': None,  # fill after choosing source
            'stem': stem,
            'sidecar': sidecar_path,
            'candidates': candidates,  # list of (basename, extracted_source_or_None, zip_path)
        })
        stem_counts[stem] += 1

    # Report summary & duplicates across albums
    dup_txt = report_dir / 'sidecar_missing_duplicates.txt'
    with dup_txt.open('w', encoding='utf-8') as f:
        for stem, cnt in stem_counts.most_common():
            if cnt > 1:
                f.write(f"{stem}\t{cnt}\n")
    print(f"  - stems missing across multiple albums: {sum(1 for c in stem_counts.values() if c>1)} (details: {dup_txt})")

    # Build a human-readable plan
    plan_tsv = report_dir / 'album_fill_plan.tsv'
    with plan_tsv.open('w', encoding='utf-8') as f:
        f.write("album_folder\tdesired_filename\tsource_state\tsource_path_or_zip\tinternal_if_zip\n")
        for t in tasks:
            if not t['candidates']:
                f.write(f"{t['album_folder']}\t{t['stem']}<unknown-ext>\tMISSING\t-\t-\n")
                continue
            # prefer an already-extracted candidate; otherwise keep first zip candidate
            chosen_bn, extracted_src, zip_path = None, None, None
            for bn, ex_src, zp in t['candidates']:
                if ex_src is not None:
                    chosen_bn, extracted_src, zip_path = bn, ex_src, None
                    break
            if chosen_bn is None:
                chosen_bn, extracted_src, zip_path = t['candidates'][0]
            t['desired_filename'] = chosen_bn
            if extracted_src is not None:
                f.write(f"{t['album_folder']}\t{chosen_bn}\tEXTRACTED\t{extracted_src}\t-\n")
            else:
                # find the matching internal for chosen_bn in that zip
                z_internal = None
                for zp, internal in basename_to_media_entries.get(chosen_bn, []):
                    if str(zp) == str(zip_path):
                        z_internal = internal
                        break
                f.write(f"{t['album_folder']}\t{chosen_bn}\tARCHIVE\t{zip_path}\t{z_internal}\n")
    print(f"  - wrote plan: {plan_tsv}")

    # Show quick preview
    to_fix = [t for t in tasks if t['candidates']]
    print(f"[5/6] Preview: {len(to_fix)} album media to place (that we can source).")
    preview_n = min(10, len(to_fix))
    for i, t in enumerate(to_fix[:preview_n], 1):
        state = "EXTRACTED" if any(ex is not None for _, ex, _ in t['candidates']) else "ARCHIVE"
        print(f"  {i:>3}. {t['album_folder'].name}/{t['desired_filename']}  <- {state}")

    # Prompt / auto-confirm
    proceed = args.yes
    if not args.yes:
        ans = input(f"[6/6] {('DRY ' if args.dry_run else '')}Copy/move into album folders? ({len(to_fix)} files) [y/N]: ").strip().lower()
        proceed = ans in ('y', 'yes')
    if not proceed:
        print("No changes made. Use --yes to apply, or inspect reports.")
        return

    # Execute copy/extract
    for t in to_fix:
        dest_folder: Path = t['album_folder']
        chosen_bn = t['desired_filename']
        # pick a usable source
        src_path = None
        zip_src = None
        for bn, ex_src, zp in t['candidates']:
            if bn != chosen_bn:
                continue
            if ex_src is not None and ex_src.is_file():
                src_path = ex_src
                break
            else:
                zip_src = zp
        if src_path is None and zip_src is not None:
            # we must know the internal path for this basename in this zip
            z_internal = None
            for zp2, internal in basename_to_media_entries.get(chosen_bn, []):
                if str(zp2) == str(zip_src):
                    z_internal = internal
                    break
            if z_internal:
                if args.dry_run:
                    print(f"  [DRY] would extract from ZIP: {zip_src} :: {z_internal}")
                else:
                    # extract to a temp dir inside the album folder (to avoid permission issues)
                    tmpdir = dest_folder / '.unar_tmp'
                    try:
                        unar_extract(zip_src, z_internal, tmpdir)
                        candidate = tmpdir / z_internal
                        if candidate.is_file():
                            src_path = candidate
                        else:
                            # Sometimes unar strips the top-level folder; try basename fallback
                            candidate2 = tmpdir / os.path.basename(z_internal)
                            if candidate2.is_file():
                                src_path = candidate2
                    except subprocess.CalledProcessError as e:
                        print(f"[ERROR] unar failed for {zip_src} :: {z_internal}: {e}", file=sys.stderr)
                        src_path = None

        if args.dry_run:
            print(f"  [DRY] would place into album: {dest_folder}/{chosen_bn}")
            continue

        if src_path is None:
            print(f"[WARN] Could not source {chosen_bn} for album {dest_folder}", file=sys.stderr)
            continue

        # Optional checksum check if destination exists
        dest_path = dest_folder / chosen_bn
        if dest_path.exists() and args.checksum:
            try:
                if sha1sum(dest_path) != sha1sum(src_path):
                    print(f"[WARN] Destination exists with different content: {dest_path}", file=sys.stderr)
            except Exception as e:
                print(f"[WARN] Checksum failed for {dest_path}: {e}", file=sys.stderr)

        # copy or move
        copy_into_album(dest_folder, chosen_bn, src_path, dry_run=False, action=args.action)

        # clean tmp if used (never in dry-run)
        tmp_root = dest_folder / '.unar_tmp'
        if tmp_root.exists():
            # Best-effort cleanup; ensure we only remove our exact temp root
            try:
                if tmp_root.is_dir() and tmp_root.parent == dest_folder:
                    shutil.rmtree(tmp_root)
            except Exception:
                pass

    print("Done.")
    print(f"Reports written to: {report_dir}")
    print("  - takeout_zip_catalog.tsv")
    print("  - missing_from_extracted.txt")
    print("  - sidecar_missing_duplicates.txt")
    print("  - album_fill_plan.tsv")

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
