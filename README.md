# Google Photos Takeout Verifier

A Python tool to verify, repair, and organize Google Photos Takeout exports. This script helps ensure your extracted photos are complete, fixes extensionless files, and generates plans for filling album gaps from archives or extracted sources.

## Features

- **Verification**: Check extraction completeness against archive catalogs
- **Extension Fixing**: Detect and rename extensionless media files based on MIME types
- **Album Filling**: Generate plans to copy missing media from archives or extracted sources into album folders
- **Resume Support**: Continue interrupted operations from saved state
- **Progress Tracking**: Visual progress bars for long operations
- **Dry Run Mode**: Preview changes without modifying files
- **Safety Features**: Comprehensive logging and backup-aware operations

## Requirements

- Python 3.9+
- macOS with Homebrew (for `lsar`, `unar`, `file` commands)

Install the project:
```bash
pip install -e .
```

Or install dependencies manually:
```bash
pip install tqdm
```

## Usage

After installation:
```bash
takeout-verify [OPTIONS] ARCHIVES_DIR EXTRACTED_DIR
```

Or run directly:
```bash
python takeout_verify.py [OPTIONS] ARCHIVES_DIR EXTRACTED_DIR
```

### Arguments

- `ARCHIVES_DIR`: Directory containing Google Takeout ZIP files
- `EXTRACTED_DIR`: Directory where archives should be extracted

### Options

- `--clean-first`: Remove existing extraction before starting
- `--fix-extensionless`: Detect and fix extensionless media files
- `--resume`: Continue from previous interrupted run
- `--dry-run`: Show what would be done without making changes
- `--force`: Force overwrite existing files during fixing
- `--yes`: Skip confirmation prompts

### Examples

Initial verification and fixing:
```bash
takeout-verify --clean-first --fix-extensionless /path/to/archives /path/to/extracted
```

Resume interrupted operation:
```bash
takeout-verify --resume /path/to/archives /path/to/extracted
```

Dry run to preview changes:
```bash
takeout-verify --dry-run --fix-extensionless /path/to/archives /path/to/extracted
```

## Output

The script generates several reports in the `reports/` directory:
- `takeout_zip_catalog.tsv`: Archive contents catalog
- `album_fill_plan.tsv`: Plan for filling missing album media
- `extensionless_media.tsv`: Report of fixed extensionless files
- `missing_from_extracted.txt`: Files not extracted
- `sidecar_missing_duplicates.txt`: Duplicate stem analysis

## Notes

- Designed for Google Photos Takeout exports with album organization
- Uses sidecar JSON metadata to determine correct file extensions
- Safely handles malformed exports and edge cases
- All operations are logged and can be reviewed before execution
- Project uses modern Python packaging with `pyproject.toml`

## Vibe-Coded

This tool was vibe-coded with the help of AI assistance, focusing on intuitive operation and robust error handling.