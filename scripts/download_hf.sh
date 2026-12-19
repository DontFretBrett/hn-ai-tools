#!/bin/bash
# Download monthly HN parquet from Hugging Face and normalize files for the build.
# open-index/hacker-news through 2026-08; adhikasp/hackernews from 2026-08 onward.
# Sequential, polite: one file at a time with a short pause. Skips files already complete.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
END_DATE="${HN_END_DATE:-2026-12-18}"
OPEN_INDEX_DIR="$ROOT/data/raw/open-index"
ADHIKASP_DIR="$ROOT/data/raw/adhikasp"
mkdir -p "$OPEN_INDEX_DIR" "$ADHIKASP_DIR" "$ROOT/logs"

download() {
  local dest="$1" url="$2"
  local part="${dest}.part"
  if [ -s "$dest" ] && [ ! -f "$part" ]; then echo "skip $(basename "$dest")"; return 0; fi
  echo "get $(basename "$dest")"
  if curl -sSL --retry 3 -o "$part" "$url" && mv "$part" "$dest"; then
    sleep 2
    return 0
  fi
  echo "FAIL $(basename "$dest")"
  rm -f "$part"
  return 1
}

OPEN_INDEX_BASE="https://huggingface.co/datasets/open-index/hacker-news/resolve/main/data"
for ym in $(python3 -c "
for y in range(2023,2027):
  for m in range(1,13):
    if (y,m)<=(2026,8): print(f'{y}-{m:02d}')
"); do
  y=${ym%%-*}
  download "$OPEN_INDEX_DIR/$ym.parquet" "$OPEN_INDEX_BASE/$y/$ym.parquet" || true
done

ADHIKASP_BASE="https://huggingface.co/datasets/adhikasp/hackernews/resolve/main/data"
# Include the month after END_DATE so UTC+7 partitions still cover the last UTC day.
for ym in $(python3 -c "
from datetime import date
end = date.fromisoformat('$END_DATE')
year, month = 2026, 8
last_year, last_month = end.year, end.month + 1
if last_month == 13:
    last_year, last_month = last_year + 1, 1
while (year, month) <= (last_year, last_month):
    print(f'{year}-{month:02d}')
    month += 1
    if month == 13:
        year, month = year + 1, 1
"); do
  y=${ym%%-*}; m=$((10#${ym##*-}))
  dest="$ADHIKASP_DIR/$ym.parquet"
  url="$ADHIKASP_BASE/year=$y/month=$m/data.parquet"
  if [ -s "$dest" ] && [ ! -f "$dest.part" ]; then echo "skip adhikasp $ym"; continue; fi
  echo "get adhikasp $ym"
  if curl -sSL --retry 3 -f -o "$dest.part" "$url" && mv "$dest.part" "$dest"; then
    sleep 2
  else
    echo "SKIP adhikasp $ym (not published)"
    rm -f "$dest.part"
  fi
done

PYTHON="$ROOT/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then PYTHON="$(command -v python3)"; fi
"$PYTHON" "$ROOT/scripts/ingest_hn.py" --end "$END_DATE"
echo DONE
