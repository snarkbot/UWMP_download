# UWMP Downloader

CLI tool to list and download UWMP documents by year and agency from [wuedata.water.ca.gov](https://wuedata.water.ca.gov/).

## Requirements

- Python 3.9+
- Internet access to `https://wuedata.water.ca.gov`

## Supported years

- `2000`
- `2005`
- `2010`
- `2015`
- `2020`

Years `2015` and `2020` are sourced from WUEdata UWMP endpoints.
Years `2000`, `2005`, and `2010` are sourced from the Box archives linked on the WUEdata homepage.

## Usage

Show available years:

```bash
python3 /Users/markshahinian/Documents/Work/Software/Codex/uwmp_downloader.py years
```

List agencies matching text:

```bash
python3 /Users/markshahinian/Documents/Work/Software/Codex/uwmp_downloader.py agencies \
  --years 2000,2005,2010,2015,2020 \
  --contains "San Diego"
```

Preview PDF files that would be downloaded:

```bash
python3 /Users/markshahinian/Documents/Work/Software/Codex/uwmp_downloader.py docs \
  --years 2020 \
  --contains "Adelanto"
```

Download multiple years for a specific agency pattern:

```bash
python3 /Users/markshahinian/Documents/Work/Software/Codex/uwmp_downloader.py download \
  --years 2000,2005,2010,2015,2020 \
  --contains "Adelanto" \
  --discovery-workers 12 \
  --workers 12 \
  --output-dir /Users/markshahinian/Documents/Work/Software/Codex/downloads
```

Batch download from a spreadsheet-style CSV:

1. Create a CSV (can be exported from Excel/Google Sheets) with headers:

```csv
agency,years
Palo Alto,"2000,2005,2010,2015,2020"
San Gabriel County Water District,2010
Adelanto,2020
```

2. Run batch mode:

```bash
python3 /Users/markshahinian/Documents/Work/Software/Codex/uwmp_downloader.py batch \
  --input /Users/markshahinian/Documents/Work/Software/Codex/agencies.csv \
  --default-years 2000,2005,2010,2015,2020 \
  --discovery-workers 12 \
  --workers 12 \
  --output-dir /Users/markshahinian/Documents/Work/Software/Codex/downloads
```

## Notes

- `--contains` is case-insensitive and repeatable; all values must match.
- `--regex` is repeatable and can be combined with `--contains`.
- By default, only `.pdf` files are included. Use `--include-non-pdf` to include other file types.
- Existing files are skipped unless `--overwrite` is set.
- Increase speed with `--discovery-workers` (metadata fetch) and `--workers` (file downloads).
- `batch` mode accepts CSV headers: `agency` (required), `years` (optional).
- `batch` mode applies additional fuzzy alias matching for `2005` archive names.
