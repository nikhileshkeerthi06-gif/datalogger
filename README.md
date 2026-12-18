# Temperature Data Logger

An industrial temperature data logger built on a Raspberry Pi. It reads PT100 RTD sensors through a PPI AIME analog input module (Modbus TCP) once per second, stores the data, sends email alarms, and shows everything on a web dashboard.

## Features

- 1-second logging (Date, Time, Temperature)
- Batch-wise storage: A (06:00-12:00), B (12:00-18:00), C (18:00-06:00)
- High/low alarms with email alerts
- Automatic batch-end report emails
- Export to PDF, CSV and Excel
- 1 year data retention
- React web dashboard with engineer/supervisor login
- Chatbot for fetching reports by time range

## Tech Stack

Python, FastAPI, React, Vite, Modbus TCP, Raspberry Pi OS

## Setup

```bash
git clone https://github.com/<your-username>/<your-repo-name>.git
cd <your-repo-name>
python -m venv .venv
python -m pip install -r requirements.txt
cd frontend && npm install
```

## Run

```bash
python -m uvicorn api:app --reload     # backend
cd frontend && npm run dev             # website
python batch_reports.py                # batch-end emails
```

## Test

```bash
python -m pytest
```

## Status

Working on simulated data. Real AIME hardware testing and Raspberry Pi deployment are pending.

## Author

Nikhilesh Keerthi
