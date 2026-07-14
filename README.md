# CopyCat

Clone investing pipeline for tracking marquee investors using:

- SAST disclosures
- Bulk/Block deals
- AMFI market-cap classification
- Investor alias matching
- Email notifications

## Project Structure

config/
scripts/
data/

## Setup

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

## Run

python3 scripts/fetch_sast_disclosures.py
python3 scripts/fetch_bulk_block_deals.py
python3 scripts/build_signals.py
python3 scripts/notify_email.py

## Known Issues

- NSE/BSE APIs occasionally change.
- Bulk/Block deal endpoints may require periodic updates.
