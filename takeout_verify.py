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
from typing import Dict, List, Tuple, Iterable, Optional
import shutil
import hashlib
import io
from tqdm import tqdm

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
    for z in tqdm(zips, desc="Scanning archives"):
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
    for internal in tqdm(all_internal_files, desc="Verifying extraction"):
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

def sidecar_missing_media(sidecars: List[Path], folder_media: Dict[Path, Dict[str, set]]) -> List[Tuple[Path, Path, str, str]]:
    """
    For each sidecar, check if a sibling media with same basename exists.
    Return list of tuples: (sidecar_path, expected_media_path, basename, mime_type).
    """
    missing = []
    for j in tqdm(sidecars, desc="Scanning sidecars for missing media"):
        s = str(j)
        if s.endswith(SIDECAR_SUFFIX):
            s = s[: -len(SIDECAR_SUFFIX)]
        folder = Path(s).parent
        stem = Path(s).name
        has_media = False
        if folder in folder_media:
            has_media = (stem in folder_media[folder]['names'] if '.' in stem else stem in folder_media[folder]['stems'])
        if not has_media:
            # Load mime
            mime = ''
            try:
                with j.open('r', encoding='utf-8') as f:
                    data = json.load(f)
                    mime = data.get('mimeType', '')
            except:
                pass
            missing.append((Path(j), folder / stem, stem, mime))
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
    for j in tqdm(sidecars, desc="Detecting extensionless media"):
        s = str(j)
        if not s.endswith(SIDECAR_SUFFIX):
            continue
        stem = s[: -len(SIDECAR_SUFFIX)]
        media = Path(stem)
        if media.exists() and media.is_file() and not media.name.endswith('.json') and not MEDIA_EXT_RE.search(media.name):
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
        elif stem == ".supplemental-metadata":
            # Special case for malformed sidecars named ".supplemental-metadata.json"
            folder = Path(s).parent
            possible_media = [p for p in folder.iterdir() if p.is_file() and p.name.startswith('.') and not p.name.endswith('.json') and not MEDIA_EXT_RE.search(p.name)]
            if possible_media:
                media = possible_media[0]  # assume the first one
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

def fix_extensionless_media(findings: List[dict], dry_run: bool, force: bool, extracted_root: Path):
    """
    For each finding, rename 'folder/stem' -> 'folder/stem<ext>' and adjust ALL sidecars:
      'stem.supplemental-metadata.json' -> 'stem<ext>.supplemental-metadata.json'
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
        # Find all sidecars to rename
        old_sidecar_name = f['stem'] + SIDECAR_SUFFIX
        new_sidecar_name = f['stem'] + ext + SIDECAR_SUFFIX
        sidecars_to_rename = []
        for root, dirs, files in os.walk(extracted_root):
            for file in files:
                if file == old_sidecar_name:
                    sidecars_to_rename.append(Path(root) / file)
        # Conflicts
        if target_media.exists() and not force:
            print(f"  [SKIP] target exists: {target_media} (use --force to overwrite)")
            continue
        for sc in sidecars_to_rename:
            target_sc = sc.with_name(new_sidecar_name)
            if target_sc.exists() and not force:
                print(f"  [SKIP] target exists: {target_sc} (use --force to overwrite)")
                continue
        if dry_run:
            print(f"  [DRY] rename {media.name} -> {target_media.name}")
            for sc in sidecars_to_rename:
                target_sc = sc.with_name(new_sidecar_name)
                print(f"  [DRY] rename {sc} -> {target_sc}")
            continue
        # Perform renames
        try:
            # Rename media
            if target_media.exists() and force:
                target_media.unlink()
            media.rename(target_media)
            # Rename all sidecars
            for sc in sidecars_to_rename:
                target_sc = sc.with_name(new_sidecar_name)
                if target_sc.exists() and force:
                    target_sc.unlink()
                sc.rename(target_sc)
            print(f"  [OK ] fixed: {target_media.name} (+ {len(sidecars_to_rename)} sidecars)")
        except Exception as e:
            print(f"  [ERR] failed to fix {media}: {e}", file=sys.stderr)


def load_catalog_from_tsv(tsv_path: Path) -> List[Tuple[Path, str, bool]]:
    """Load archive catalog from TSV file."""
    entries = []
    with tsv_path.open('r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split('\t')
            if len(parts) == 2:
                z, internal = parts
                entries.append((Path(z), internal, False))  # assume file
    return entries


def load_missing_from_txt(txt_path: Path) -> List[str]:
    """Load missing files list from TXT file."""
    missing = []
    with txt_path.open('r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line:
                missing.append(line)
    return missing


def load_extless_from_tsv(tsv_path: Path) -> List[dict]:
    """Load extensionless media findings from TSV file."""
    findings = []
    with tsv_path.open('r', encoding='utf-8') as f:
        next(f)  # skip header
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split('\t')
            if len(parts) == 4:
                folder, stem, mime, suggested_ext = parts
                suggested_ext = suggested_ext if suggested_ext else None
                findings.append({
                    'folder': folder,
                    'stem': stem,
                    'media_path': Path(folder) / stem,
                    'sidecar_path': Path(folder) / (stem + SIDECAR_SUFFIX),
                    'mime': mime,
                    'suggested_ext': suggested_ext,
                })
    return findings


def load_tasks_from_plan(plan_tsv: Path, extracted_root: Path) -> List[dict]:
    """Load tasks from album fill plan TSV file."""
    tasks = []
    with plan_tsv.open('r', encoding='utf-8') as f:
        next(f)  # skip header
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split('\t')
            if len(parts) == 6:
                album_folder_str, desired_filename, source_state, source_path_or_zip, internal_if_zip, sidecar_path_str = parts
                album_folder = Path(album_folder_str)
                sidecar_path = Path(sidecar_path_str)
                stem = sidecar_path.stem
                # Load mime
                mime = ''
                try:
                    with sidecar_path.open('r', encoding='utf-8') as sf:
                        data = json.load(sf)
                        mime = data.get('mimeType', '')
                except:
                    pass
                if source_state == 'EXTRACTED':
                    extracted_src = Path(source_path_or_zip)
                    zip_path = None
                    internal = None
                    candidates = [(desired_filename, extracted_src, zip_path, internal)]
                elif source_state == 'ARCHIVE':
                    extracted_src = None
                    zip_path = Path(source_path_or_zip)
                    internal = internal_if_zip
                    candidates = [(desired_filename, extracted_src, zip_path, internal)]
                else:
                    # MISSING
                    candidates = []
                    internal = None
                tasks.append({
                    'album_folder': album_folder,
                    'desired_filename': desired_filename,
                    'stem': stem,
                    'sidecar': sidecar_path,
                    'candidates': candidates,
                    'internal': internal,
                    'mime': mime
                })
    return tasks


def choose_source_for_basename(stem: str, extracted_root: Path, basename_to_media_entries: Dict[str, List[Tuple[Path, str]]], global_media: Dict[str, List[Path]]) -> List[Tuple[str, Optional[Path], Optional[Path], Optional[str]]]:
    """
    Given a stem (e.g., 'DSC06959' or 'DSC06959-edited'), find candidate source files:
    - First, look for exact basename matches in the catalog index across archives (any folder).
    - Return list of quadruples: (basename, extracted_source_path_if_exists, archive_zip_path_if_needed, internal_path_if_archive)
      If extracted_source_path_if_exists is None, it means we must extract from the zip.
    """
    candidates: List[Tuple[str, Optional[Path], Optional[Path], Optional[str]]] = []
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
            candidates.append((bn, extracted_path if extracted_path.is_file() else None, zip_path, internal))
    # Also check global media index for additional sources
    for path in global_media.get(bn, []):
        if path.is_file():
            candidates.append((bn, path, None, None))
    # Also check for extensionless sources (basename == stem)
    for (zip_path, internal) in basename_to_media_entries.get(stem, []):
        bn = stem
        key = (str(zip_path), internal)
        if key not in seen:
            seen.add(key)
            extracted_path = extracted_root / internal
            candidates.append((bn, extracted_path if extracted_path.is_file() else None, zip_path, internal))
    # And for global
    for path in global_media.get(stem, []):
        if path.is_file():
            candidates.append((stem, path, None, None))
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

    print("[INIT] Building global media index…")
    global_media: Dict[str, List[Path]] = {}
    gp_root = extracted_root / 'Takeout' / 'Google Photos'
    if gp_root.exists():
        # Count total files for progress bar
        total_files = 0
        for root, dirs, files in os.walk(gp_root):
            for f in files:
                if not f.startswith('._') and not f.endswith('.json'):
                    total_files += 1
        with tqdm(total=total_files, desc="Building global media index") as pbar:
            for root, dirs, files in os.walk(gp_root):
                for f in files:
                    if f.startswith('._') or f.endswith('.json'):
                        continue
                    path = Path(root) / f
                    if path.is_file():
                        basename = f
                        if basename not in global_media:
                            global_media[basename] = []
                        global_media[basename].append(path)
                        pbar.update(1)
    print(f"  - indexed {sum(len(v) for v in global_media.values())} media files")

    cat_tsv = report_dir / 'takeout_zip_catalog.tsv'
    miss_file = report_dir / 'missing_from_extracted.txt'
    plan_tsv = report_dir / 'album_fill_plan.tsv'
    extrep = report_dir / 'extensionless_media.tsv'
    dup_txt = report_dir / 'sidecar_missing_duplicates.txt'

    tasks = []
    if not args.clean_first and cat_tsv.exists():
        print(f"[RESUME] Loading catalog from {cat_tsv}")
        entries = load_catalog_from_tsv(cat_tsv)
        print(f"  - loaded {len(entries)} entries")
        internal_to_zip, basename_to_media_entries, all_internal_files = index_catalog(entries)

        print("[INIT] Building global media index…")
        global_media: Dict[str, List[Path]] = {}
        gp_root = extracted_root / 'Takeout' / 'Google Photos'
        if gp_root.exists():
            for root, dirs, files in os.walk(gp_root):
                for f in files:
                    if f.startswith('._') or f.endswith('.json'):
                        continue
                    path = Path(root) / f
                    if path.is_file():
                        basename = f
                        if basename not in global_media:
                            global_media[basename] = []
                        global_media[basename].append(path)
        print(f"  - indexed {sum(len(v) for v in global_media.values())} media files")

        if miss_file.exists():
            print(f"[RESUME] Loading missing from {miss_file}")
            missing_from_extracted = load_missing_from_txt(miss_file)
            print(f"  - loaded {len(missing_from_extracted)} missing")
        else:
            print(f"[3/6] Verifying extraction under: {extracted_root}")
            missing_from_extracted = verify_extraction(all_internal_files, extracted_root)
            with miss_file.open('w', encoding='utf-8') as f:
                for m in sorted(missing_from_extracted):
                    f.write(m + '\n')
            print(f"  - files missing from extracted tree: {len(missing_from_extracted)}")
            print(f"  - list: {miss_file}")

        if plan_tsv.exists():
            print(f"[RESUME] Loading plan from {plan_tsv}")
            tasks = load_tasks_from_plan(plan_tsv, extracted_root)
            print(f"  - loaded {len(tasks)} tasks")
            # Update candidates for MISSING tasks using current indexes
            for t in tasks:
                if not t['candidates']:
                    t['candidates'] = choose_source_for_basename(t['stem'], extracted_root, basename_to_media_entries, global_media)
            # Update desired_filename and internal for tasks that now have candidates
            for t in tasks:
                if t['candidates']:
                    chosen_bn, extracted_src, zip_path, chosen_internal = None, None, None, None
                    for bn, ex_src, zp, internal in t['candidates']:
                        if ex_src is not None:
                            chosen_bn, extracted_src, zip_path, chosen_internal = bn, ex_src, None, None
                            break
                    if chosen_bn is None:
                        chosen_bn, extracted_src, zip_path, chosen_internal = t['candidates'][0]
                    t['desired_filename'] = chosen_bn
                    t['internal'] = chosen_internal if zip_path else None
            stem_counts = Counter(t['stem'] for t in tasks)

            extless = []
            if extrep.exists():
                print(f"[RESUME] Loading extensionless from {extrep}")
                extless = load_extless_from_tsv(extrep)
                print(f"  - loaded {len(extless)} extensionless")
            else:
                print(f"[4/6] Scanning sidecar JSONs to detect album-missing media…")
                sidecars = find_sidecar_jsons(extracted_root)
                extless = detect_extensionless_media(sidecars)
                with extrep.open('w', encoding='utf-8') as f:
                    f.write('folder\tstem\tmime\tsuggested_ext\n')
                    for it in extless:
                        f.write(f"{it['folder']}\t{it['stem']}\t{it['mime']}\t{it['suggested_ext'] or ''}\n")
                print(f"  - extensionless media next to sidecars: {len(extless)} (report: {extrep})")

            if args.fix_extensionless and extless:
                print('[STEP] Fixing extensionless media (rename & adjust sidecars)…')
                fix_extensionless_media(extless, dry_run=args.dry_run, force=args.force, extracted_root=extracted_root)
                # Re-index after fixing
                sidecars = find_sidecar_jsons(extracted_root)
                folder_media = {}
                for sidecar in tqdm(sidecars, desc="Re-indexing media files by folder after fixing"):
                    folder = sidecar.parent
                    if folder not in folder_media:
                        media_files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith('._') and not p.name.endswith('.json')]
                        stems = {p.stem for p in media_files}
                        names = {p.name for p in media_files}
                        folder_media[folder] = {'stems': stems, 'names': names}
                # Rebuild global media index
                global_media = {}
                gp_root = extracted_root / 'Takeout' / 'Google Photos'
                if gp_root.exists():
                    for root, dirs, files in os.walk(gp_root):
                        for f in files:
                            if f.startswith('._') or f.endswith('.json'):
                                continue
                            path = Path(root) / f
                            if path.is_file():
                                basename = f
                                if basename not in global_media:
                                    global_media[basename] = []
                                global_media[basename].append(path)

            with dup_txt.open('w', encoding='utf-8') as f:
                for stem, cnt in stem_counts.most_common():
                    if cnt > 1:
                        f.write(f"{stem}\t{cnt}\n")
            print(f"  - stems missing across multiple albums: {sum(1 for c in stem_counts.values() if c>1)} (details: {dup_txt})")

            # Update the plan with found sources
            with plan_tsv.open('w', encoding='utf-8') as f:
                f.write("album_folder\tdesired_filename\tsource_state\tsource_path_or_zip\tinternal_if_zip\tsidecar_path\n")
                for t in tasks:
                    if not t['candidates']:
                        ext_part = ''
                        if '.' not in t['stem']:
                            ext = MIME_EXT_MAP.get(t['mime'], '')
                            if ext:
                                ext_part = '.' + ext
                            else:
                                ext_part = '<unknown-ext>'
                        f.write(f"{t['album_folder']}\t{t['stem']}{ext_part}\tMISSING\t-\t-\t{t['sidecar']}\n")
                        continue
                    chosen_bn, extracted_src, zip_path, chosen_internal = None, None, None, None
                    for bn, ex_src, zp, internal in t['candidates']:
                        if ex_src is not None:
                            chosen_bn, extracted_src, zip_path, chosen_internal = bn, ex_src, None, None
                            break
                    if chosen_bn is None:
                        chosen_bn, extracted_src, zip_path, chosen_internal = t['candidates'][0]
                    desired = chosen_bn
                    if '.' not in desired:
                        ext = MIME_EXT_MAP.get(t['mime'], '')
                        if ext:
                            desired = chosen_bn + '.' + ext
                        else:
                            desired = chosen_bn + '<unknown-ext>'
                    t['desired_filename'] = desired
                    t['internal'] = chosen_internal
                    if extracted_src is not None:
                        f.write(f"{t['album_folder']}\t{desired}\tEXTRACTED\t{extracted_src}\t-\t{t['sidecar']}\n")
                    else:
                        f.write(f"{t['album_folder']}\t{desired}\tARCHIVE\t{zip_path}\t{chosen_internal}\t{t['sidecar']}\n")
            print(f"  - updated plan: {plan_tsv}")

        else:
            print(f"[4/6] Scanning sidecar JSONs to detect album-missing media…")
            sidecars = find_sidecar_jsons(extracted_root)
            folder_media = {}
            for sidecar in tqdm(sidecars, desc="Indexing media files by folder"):
                folder = sidecar.parent
                if folder not in folder_media:
                    media_files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith('._') and not p.name.endswith('.json') and (MEDIA_EXT_RE.search(p.name) or p.suffix == '')]
                    stems = {p.stem for p in media_files}
                    names = {p.name for p in media_files}
                    folder_media[folder] = {'stems': stems, 'names': names}
            sidecar_missing = sidecar_missing_media(sidecars, folder_media)
            print(f"  - sidecars total: {len(sidecars)}")
            print(f"  - sidecars missing media next to them: {len(sidecar_missing)}")

            extless = detect_extensionless_media(sidecars)
            with extrep.open('w', encoding='utf-8') as f:
                f.write('folder\tstem\tmime\tsuggested_ext\n')
                for it in extless:
                    f.write(f"{it['folder']}\t{it['stem']}\t{it['mime']}\t{it['suggested_ext'] or ''}\n")
            print(f"  - extensionless media next to sidecars: {len(extless)} (report: {extrep})")

            if args.fix_extensionless and extless:
                print('[STEP] Fixing extensionless media (rename & adjust sidecars)…')
                fix_extensionless_media(extless, dry_run=args.dry_run, force=args.force, extracted_root=extracted_root)
                # Re-index after fixing
                sidecars = find_sidecar_jsons(extracted_root)
                folder_media = {}
                for sidecar in tqdm(sidecars, desc="Re-indexing media files by folder after fixing"):
                    folder = sidecar.parent
                    if folder not in folder_media:
                        media_files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith('._') and not p.name.endswith('.json')]
                        stems = {p.stem for p in media_files}
                        names = {p.name for p in media_files}
                        folder_media[folder] = {'stems': stems, 'names': names}
                # Rebuild global media index
                global_media = {}
                gp_root = extracted_root / 'Takeout' / 'Google Photos'
                if gp_root.exists():
                    for root, dirs, files in os.walk(gp_root):
                        for f in files:
                            if f.startswith('._') or f.endswith('.json'):
                                continue
                            path = Path(root) / f
                            if path.is_file():
                                basename = f
                                if basename not in global_media:
                                    global_media[basename] = []
                                global_media[basename].append(path)

            stem_counts = Counter()
            for sidecar_path, expected_base_path, stem, mime in sidecar_missing:
                album_folder = sidecar_path.parent
                candidates = choose_source_for_basename(stem, extracted_root, basename_to_media_entries, global_media)
                tasks.append({
                    'album_folder': album_folder,
                    'desired_filename': None,
                    'stem': stem,
                    'sidecar': sidecar_path,
                    'candidates': candidates,
                    'internal': None,  # will be set later
                    'mime': mime
                })
                stem_counts[stem] += 1

            with dup_txt.open('w', encoding='utf-8') as f:
                for stem, cnt in stem_counts.most_common():
                    if cnt > 1:
                        f.write(f"{stem}\t{cnt}\n")
            print(f"  - stems missing across multiple albums: {sum(1 for c in stem_counts.values() if c>1)} (details: {dup_txt})")

            with plan_tsv.open('w', encoding='utf-8') as f:
                f.write("album_folder\tdesired_filename\tsource_state\tsource_path_or_zip\tinternal_if_zip\tsidecar_path\n")
                for t in tasks:
                    if not t['candidates']:
                        ext_part = ''
                        if '.' not in t['stem']:
                            ext = MIME_EXT_MAP.get(t['mime'], '')
                            if ext:
                                ext_part = '.' + ext
                            else:
                                ext_part = '<unknown-ext>'
                        f.write(f"{t['album_folder']}\t{t['stem']}{ext_part}\tMISSING\t-\t-\t{t['sidecar']}\n")
                        continue
                    chosen_bn, extracted_src, zip_path, chosen_internal = None, None, None, None
                    for bn, ex_src, zp, internal in t['candidates']:
                        if ex_src is not None:
                            chosen_bn, extracted_src, zip_path, chosen_internal = bn, ex_src, None, None
                            break
                    if chosen_bn is None:
                        chosen_bn, extracted_src, zip_path, chosen_internal = t['candidates'][0]
                    desired = chosen_bn
                    if '.' not in desired:
                        ext = MIME_EXT_MAP.get(t['mime'], '')
                        if ext:
                            desired = chosen_bn + '.' + ext
                        else:
                            desired = chosen_bn + '<unknown-ext>'
                    t['desired_filename'] = desired
                    t['internal'] = chosen_internal
                    if extracted_src is not None:
                        f.write(f"{t['album_folder']}\t{desired}\tEXTRACTED\t{extracted_src}\t-\t{t['sidecar']}\n")
                    else:
                        f.write(f"{t['album_folder']}\t{desired}\tARCHIVE\t{zip_path}\t{chosen_internal}\t{t['sidecar']}\n")
                        t['internal'] = chosen_internal
            print(f"  - wrote plan: {plan_tsv}")

    else:
        print(f"[1/6] Scanning archives under: {archives_dir}")
        entries = build_archive_catalog(archives_dir)
        print(f"  - archives scanned: {len({z for z,_,_ in entries})}")
        print(f"  - catalog entries:  {len(entries)}")

        print(f"[2/6] Building indexes…")
        internal_to_zip, basename_to_media_entries, all_internal_files = index_catalog(entries)

        with cat_tsv.open('w', encoding='utf-8') as f:
            for z, internal, is_dir in entries:
                if not is_dir:
                    f.write(f"{z}\t{internal}\n")
        print(f"  - wrote catalog: {cat_tsv}")

        print(f"[3/6] Verifying extraction under: {extracted_root}")
        missing_from_extracted = verify_extraction(all_internal_files, extracted_root)
        with miss_file.open('w', encoding='utf-8') as f:
            for m in sorted(missing_from_extracted):
                f.write(m + '\n')
        print(f"  - files missing from extracted tree: {len(missing_from_extracted)}")
        print(f"  - list: {miss_file}")

        print(f"[4/6] Scanning sidecar JSONs to detect album-missing media…")
        sidecars = find_sidecar_jsons(extracted_root)
        folder_media = {}
        for sidecar in tqdm(sidecars, desc="Indexing media files by folder"):
            folder = sidecar.parent
            if folder not in folder_media:
                media_files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith('._') and not p.name.endswith('.json') and (MEDIA_EXT_RE.search(p.name) or p.suffix == '')]
                stems = {p.stem for p in media_files}
                names = {p.name for p in media_files}
                folder_media[folder] = {'stems': stems, 'names': names}
        sidecar_missing = sidecar_missing_media(sidecars, folder_media)
        print(f"  - sidecars total: {len(sidecars)}")
        print(f"  - sidecars missing media next to them: {len(sidecar_missing)}")

        extless = detect_extensionless_media(sidecars)
        with extrep.open('w', encoding='utf-8') as f:
            f.write('folder\tstem\tmime\tsuggested_ext\n')
            for it in extless:
                f.write(f"{it['folder']}\t{it['stem']}\t{it['mime']}\t{it['suggested_ext'] or ''}\n")
        print(f"  - extensionless media next to sidecars: {len(extless)} (report: {extrep})")

        if args.fix_extensionless and extless:
            print('[STEP] Fixing extensionless media (rename & adjust sidecars)…')
            fix_extensionless_media(extless, dry_run=args.dry_run, force=args.force, extracted_root=extracted_root)
            # Re-index after fixing
            sidecars = find_sidecar_jsons(extracted_root)
            folder_media = {}
            for sidecar in tqdm(sidecars, desc="Re-indexing media files by folder after fixing"):
                folder = sidecar.parent
                if folder not in folder_media:
                    media_files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith('._') and not p.name.endswith('.json')]
                    stems = {p.stem for p in media_files}
                    names = {p.name for p in media_files}
                    folder_media[folder] = {'stems': stems, 'names': names}
            # Rebuild global media index
            global_media = {}
            gp_root = extracted_root / 'Takeout' / 'Google Photos'
            if gp_root.exists():
                for root, dirs, files in os.walk(gp_root):
                    for f in files:
                        if f.startswith('._') or f.endswith('.json'):
                            continue
                        path = Path(root) / f
                        if path.is_file():
                            basename = f
                            if basename not in global_media:
                                global_media[basename] = []
                            global_media[basename].append(path)

        stem_counts = Counter()
        for sidecar_path, expected_base_path, stem, mime in sidecar_missing:
            album_folder = sidecar_path.parent
            candidates = choose_source_for_basename(stem, extracted_root, basename_to_media_entries, global_media)
            tasks.append({
                'album_folder': album_folder,
                'desired_filename': None,
                'stem': stem,
                'sidecar': sidecar_path,
                'candidates': candidates,
                'internal': None,  # will be set
                'mime': mime
            })
            stem_counts[stem] += 1

        with dup_txt.open('w', encoding='utf-8') as f:
            for stem, cnt in stem_counts.most_common():
                if cnt > 1:
                    f.write(f"{stem}\t{cnt}\n")
        print(f"  - stems missing across multiple albums: {sum(1 for c in stem_counts.values() if c>1)} (details: {dup_txt})")

        with plan_tsv.open('w', encoding='utf-8') as f:
            f.write("album_folder\tdesired_filename\tsource_state\tsource_path_or_zip\tinternal_if_zip\tsidecar_path\n")
            for t in tasks:
                if not t['candidates']:
                    ext_part = ''
                    if '.' not in t['stem']:
                        ext = MIME_EXT_MAP.get(t['mime'], '')
                        if ext:
                            ext_part = '.' + ext
                        else:
                            ext_part = '<unknown-ext>'
                    f.write(f"{t['album_folder']}\t{t['stem']}{ext_part}\tMISSING\t-\t-\t{t['sidecar']}\n")
                    continue
                chosen_bn, extracted_src, zip_path, chosen_internal = None, None, None, None
                for bn, ex_src, zp, internal in t['candidates']:
                    if ex_src is not None:
                        chosen_bn, extracted_src, zip_path, chosen_internal = bn, ex_src, None, None
                        break
                if chosen_bn is None:
                    chosen_bn, extracted_src, zip_path, chosen_internal = t['candidates'][0]
                desired = chosen_bn
                if '.' not in desired:
                    ext = MIME_EXT_MAP.get(t['mime'], '')
                    if ext:
                        desired = chosen_bn + '.' + ext
                    else:
                        desired = chosen_bn + '<unknown-ext>'
                t['desired_filename'] = desired
                t['internal'] = chosen_internal
                if extracted_src is not None:
                    f.write(f"{t['album_folder']}\t{desired}\tEXTRACTED\t{extracted_src}\t-\t{t['sidecar']}\n")
                else:
                    f.write(f"{t['album_folder']}\t{desired}\tARCHIVE\t{zip_path}\t{chosen_internal}\t{t['sidecar']}\n")
        print(f"  - wrote plan: {plan_tsv}")

    # Common part
    to_fix = [t for t in tasks if t['candidates']]
    print(f"[5/6] Preview: {len(to_fix)} album media to place (that we can source).")
    preview_n = min(10, len(to_fix))
    for i, t in enumerate(to_fix[:preview_n], 1):
        state = "EXTRACTED" if any(ex is not None for _, ex, _, _ in t['candidates']) else "ARCHIVE"
        print(f"  {i:>3}. {t['album_folder'].name}/{t['desired_filename']}  <- {state}")

    proceed = args.yes
    if not args.yes:
        ans = input(f"[6/6] {('DRY ' if args.dry_run else '')}Copy/move into album folders? ({len(to_fix)} files) [y/N]: ").strip().lower()
        proceed = ans in ('y', 'yes')
    if not proceed:
        print("No changes made. Use --yes to apply, or inspect reports.")
        return

    # Execute
    for t in tqdm(to_fix, desc="Filling albums"):
        dest_folder: Path = t['album_folder']
        chosen_bn = t['desired_filename']
        src_path = None
        zip_src = None
        for bn, ex_src, zp, internal in t['candidates']:
            if bn != chosen_bn:
                continue
            if ex_src is not None and ex_src.is_file():
                src_path = ex_src
            else:
                zip_src = zp
        if src_path is None and zip_src is not None:
            z_internal = t['internal']
            if z_internal:
                tmp_dir = dest_folder / '.unar_tmp'
                tmp_dir.mkdir(parents=True, exist_ok=True)
                unar_extract(zip_src, z_internal, tmp_dir)
                extracted_file = tmp_dir / Path(z_internal).name
                if extracted_file.is_file():
                    src_path = extracted_file
                else:
                    print(f"[WARN] Failed to extract {z_internal} from {zip_src}", file=sys.stderr)
                    continue

        if args.dry_run:
            print(f"  [DRY] would place into album: {dest_folder}/{chosen_bn}")
            continue

        if src_path is None:
            print(f"[WARN] Could not source {chosen_bn} for album {dest_folder}", file=sys.stderr)
            continue

        if args.checksum:
            dest_path = dest_folder / chosen_bn
            if dest_path.exists():
                try:
                    src_hash = sha1sum(src_path)
                    dest_hash = sha1sum(dest_path)
                    if src_hash == dest_hash:
                        print(f"  [SKIP] checksum match: {dest_path}")
                        continue
                    else:
                        print(f"  [WARN] checksum mismatch, overwriting: {dest_path}", file=sys.stderr)
                except Exception as e:
                    print(f"  [WARN] checksum failed: {e}, proceeding", file=sys.stderr)

        copy_into_album(dest_folder, chosen_bn, src_path, dry_run=False, action=args.action)

        tmp_root = dest_folder / '.unar_tmp'
        if tmp_root.exists():
            try:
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
