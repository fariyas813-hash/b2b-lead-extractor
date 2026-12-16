# Automated B2B Local Business Lead Generation Tool

A **100% free and open-source** Google-sourced local business lead extraction, enrichment, and export platform built with **FastAPI**, **Playwright**, **httpx**, **BeautifulSoup4**, **SQLite**, **Pandas**, **OpenPyXL**, **Boto3**, and **Tailwind CSS**.

Zero paid APIs, zero paid scraping proxies, and zero external SaaS dependencies.

---

## System Architecture

```mermaid
flowchart LR
    UI["Sales Dashboard UI<br/>(HTML + Tailwind + Vanilla JS)"] -->|"HTTP :80"| Nginx["Nginx Reverse Proxy<br/>(Gzip + 300s Timeout)"]
    Nginx -->|"HTTP 127.0.0.1:8000"| API["FastAPI Backend<br/>(BackgroundTasks + REST API)"]
    API -->|"Headless Chromium"| Scraper["Playwright Scraper<br/>(Google Maps Public Listings)"]
    Scraper -->|"Website URLs"| Enricher["Async Website Enricher<br/>(httpx + BeautifulSoup4)"]
    Enricher -->|"Upsert & Deduplicate"| DB["SQLite Database<br/>(leads_platform.db)"]
    API -->|"Query & Filter"| DB
    API -->|"CSV / Styled .xlsx"| Export["Local Exports<br/>(exports/)"]
    Export -->|"Optional IAM Role Upload"| S3["AWS S3 Bucket"]
```

---

## Project Structure

```text
b2b-lead-extractor/
├── app/
│   ├── __init__.py
│   ├── database.py          # SQLite schema, UNIQUE(business_name, phone) upsert, filters, freshness
│   ├── enricher.py          # Async httpx + BS4 email & social link extractor (1 contact page fallback)
│   ├── main.py              # FastAPI endpoints, BackgroundTask pipeline, CSV/XLSX export, S3 upload
│   ├── refresh_stale.py     # Cron maintenance script to re-verify leads older than 30 days
│   └── scraper.py           # Rate-limited async Playwright Google Maps scraper + file logging
├── deploy/
│   ├── lead-extractor.service       # Ubuntu systemd unit file
│   ├── nginx-lead-extractor.conf    # Nginx reverse proxy config with gzip & 300s timeouts
│   ├── setup_al2023.sh              # Amazon Linux 2023 EC2 bootstrap (2GB swap, Docker, Nginx, cron)
│   └── setup_ec2.sh                 # Ubuntu 24.04 EC2 bootstrap (2GB swap, Nginx, weekly cron)
├── static/
│   └── index.html           # Sales Team Dashboard UI
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── README.md
```

---

## Key Features

- **Deduplication & Data Freshness**: SQLite enforces `UNIQUE(business_name, phone)` on `leads`, upserting duplicates while preserving populated fields and updating `last_checked_at`.
- **Polite Headless Scraping**: Playwright Chromium uses Linux-safe flags (`--no-sandbox`, `--disable-dev-shm-usage`, `--disable-gpu`), randomized `1.5s–3.2s` delays, per-listing error isolation, and live progress callbacks logged to `logs/scraper.log`.
- **Email & Social Enrichment**: Concurrent `httpx` crawler (`asyncio.Semaphore(3)`, 8s timeout) extracts `mailto:` and regex emails (filtering image/asset extensions) plus LinkedIn, Instagram, Facebook, and Twitter/X handles, checking up to 1 internal `/contact` or `/contact-us` page if needed.
- **Live Sales Dashboard**: Launch jobs, watch 2.5s live progress polling, filter by City / Category / Min Rating / Keyword, 1-click filter from Search History, and export to `.csv` or styled `.xlsx`.
- **Optional Zero-Key S3 Backup**: Set `AWS_S3_BUCKET` to automatically upload generated exports via EC2 IAM Role credentials.

---

## Local Setup & Run

### 1. Create a Virtual Environment & Install Dependencies

```bash
python -m venv venv
# Linux / macOS:
source venv/bin/activate
# Windows PowerShell:
# .\venv\Scripts\Activate.ps1

pip install -r requirements.txt
playwright install chromium
```

### 2. Start the Application

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

### 3. Run Stale Lead Refresh Manually (Optional)

```bash
python app/refresh_stale.py --days 30
```

---

## Ubuntu 24.04 EC2 Production Deployment

### Prerequisites
- Launch an Ubuntu 24.04 EC2 instance (`t3.small` or `t2.medium` recommended).
- Open Security Group inbound ports **22 (SSH)** and **80 (HTTP)**.
- Clone/upload this repository to `/home/ubuntu/b2b-lead-extractor`.

### Option A: Docker Compose + Nginx

1. **Install Docker & Docker Compose** on Ubuntu 24.04:
   ```bash
   sudo apt-get update -y
   sudo apt-get install -y docker.io docker-compose-v2
   sudo usermod -aG docker ubuntu
   newgrp docker
   ```
2. **Pre-create the SQLite file and runtime folders** before mounting volumes:
   ```bash
   cd /home/ubuntu/b2b-lead-extractor
   touch leads_platform.db
   mkdir -p exports logs
   ```
3. **Run the container** (set `AWS_S3_BUCKET` if using S3):
   ```bash
   AWS_S3_BUCKET=your-leads-bucket docker compose up -d --build
   ```
4. **Run EC2 setup script** for 2GB swap, Nginx reverse proxy, and weekly cron refresh:
   ```bash
   chmod +x deploy/setup_ec2.sh
   ./deploy/setup_ec2.sh
   ```

### Option B: Systemd + Nginx (Native Python)

1. **Create virtualenv & install Playwright Chromium + OS deps**:
   ```bash
   cd /home/ubuntu/b2b-lead-extractor
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   playwright install chromium
   sudo ./venv/bin/playwright install-deps chromium
   ```
2. **Run EC2 bootstrap script** (2GB swap, Nginx, weekly cron):
   ```bash
   chmod +x deploy/setup_ec2.sh
   ./deploy/setup_ec2.sh
   ```
3. **Enable and start the systemd service**:
   ```bash
   sudo cp deploy/lead-extractor.service /etc/systemd/system/lead-extractor.service
   sudo systemctl daemon-reload
   sudo systemctl enable lead-extractor
   sudo systemctl start lead-extractor
   sudo systemctl status lead-extractor
   ```

---

## Amazon Linux 2023 (AL2023) EC2 Deployment

### Prerequisites
- Launch an **Amazon Linux 2023** EC2 instance (`t3.small` or `t2.medium` recommended).
- Open Security Group inbound ports **22 (SSH)** and **80 (HTTP)**.
- Connect via SSH as `ec2-user` and clone/upload this repository to `/home/ec2-user/b2b-lead-extractor`:
  ```bash
  sudo dnf install -y git
  git clone <your-repo-url> /home/ec2-user/b2b-lead-extractor
  cd /home/ec2-user/b2b-lead-extractor
  ```

### Automated Setup (Docker Compose + Nginx + 2GB Swap + Weekly Cron)

1. **Run the Amazon Linux 2023 bootstrap script**:
   ```bash
   chmod +x deploy/setup_al2023.sh
   ./deploy/setup_al2023.sh
   ```
   This script creates a 2GB `/swapfile`, installs `git`, `nginx`, `docker`, `cronie`, and the Docker Compose v2 plugin via `sudo dnf`, configures `/etc/nginx/conf.d/lead-extractor.conf` (disabling the conflicting default port-80 server block in `/etc/nginx/nginx.conf` if present), enables `docker`, `crond`, and `nginx`, and registers the weekly Sunday `02:00 UTC` cron job (`docker compose exec -T lead-extractor python app/refresh_stale.py`).

2. **Activate `docker` group membership and launch the container**:
   ```bash
   newgrp docker
   cd /home/ec2-user/b2b-lead-extractor
   AWS_S3_BUCKET=your-leads-bucket docker compose up -d --build
   ```
   *(Omit `AWS_S3_BUCKET=...` if you are not syncing exports to S3.)*

3. **Verify the deployment**:
   ```bash
   docker compose ps
   curl -I http://127.0.0.1/
   ```

---

## AWS S3 Integration (EC2 IAM Role — Zero Hardcoded Keys)

1. In the **AWS IAM Console**, create an IAM Role for EC2 with `s3:PutObject` permission on your target bucket:
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": ["s3:PutObject"],
         "Resource": "arn:aws:s3:::your-b2b-leads-bucket/exports/*"
       }
     ]
   }
   ```
2. Attach the IAM Role to your EC2 instance (`Actions -> Security -> Modify IAM role`).
3. Set `AWS_S3_BUCKET=your-b2b-leads-bucket` in `docker-compose.yml` or `/etc/systemd/system/lead-extractor.service`. `boto3` automatically discovers the instance metadata credentials.

---

## CloudWatch Log Monitoring (Optional)

To stream `logs/scraper.log`, `logs/cron_refresh.log`, and `logs/service.log` to AWS CloudWatch:
1. Attach the `CloudWatchAgentServerPolicy` managed policy to your EC2 IAM Role.
2. Install the CloudWatch agent (`sudo apt-get install -y amazon-cloudwatch-agent` or AWS `.deb` package) and configure it to tail `/home/ubuntu/b2b-lead-extractor/logs/*.log`.

---

## Compliance & Ethical Scraping Notice

- **100% Open-Source & Rate-Limited**: Uses randomized `1.5s–3.2s` delays between Playwright actions and capped concurrency (`asyncio.Semaphore(3)`) for website enrichment to minimize load on public servers.
- **Public Business Contact Data Only**: Extracts publicly published B2B business listings, office phone numbers, and public corporate contact pages—never personal private data behind logins or paywalls.
- **India DPDP Act & TRAI DND Alignment**:
  - Under India's **Digital Personal Data Protection (DPDP) Act, 2023**, processing of data made publicly available by the business or for legitimate B2B commercial outreach must still respect purpose limitation, data accuracy (`last_checked_at` + 30-day refresh), and prompt opt-out/erasure requests.
  - Before making outbound promotional calls or SMS in India, always scrub extracted phone numbers against the **TRAI DND (Do Not Disturb / UCC)** registry and follow DLT registration rules for commercial communications.
