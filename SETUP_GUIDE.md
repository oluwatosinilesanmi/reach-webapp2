# Reach Coverage Analysis — Web App Setup Guide
## Port 5001 (MLoS QA runs on 5000)

---

## Folder structure
```
reach_webapp2/
├── app.py
├── requirements.txt
├── SETUP_GUIDE.md
└── templates/
    └── index.html
```

---

## Step 1 — Open in VS Code
File → Open Folder → select reach_webapp2

## Step 2 — Open terminal
Ctrl + `

## Step 3 — Create & activate virtual environment
```bash
python -m venv venv
venv\Scripts\activate
```

## Step 4 — Install dependencies
```bash
pip install -r requirements.txt
```
If on Anaconda, you may only need:
```bash
pip install flask rapidfuzz
```

## Step 5 — Run the app
```bash
python app.py
```
You will see:
```
Reach Coverage App  —  http://127.0.0.1:5001
```

## Step 6 — Open in Chrome or Edge
```
http://127.0.0.1:5001
```
> Use Chrome or Edge — Firefox does not support webkitdirectory (folder upload).

---

## Inputs Required

| # | File | Format | Notes |
|---|------|--------|-------|
| 1 | Baseline Settlements | .csv | All settlements with lat/lon |
| 2 | Voronoi Boundaries | .sqlite | Settlement polygon boundaries |
| 3 | Grid Cells | .sqlite | Gridded coverage layer |
| 4 | eTally Data | .csv OR .xlsx | Both formats accepted |
| 5 | MST Data | .csv | Monitor Supervision Tool |
| 6 | GTS Tracks Folder | Folder of .csv | Select entire Tracks folder |

---

## The Four Tabs

### Setup & Run
Upload all 6 files, map columns, configure settings, and click Run.
A live progress console shows all 9 steps in real-time.

### Results
Summary stat cards + reach breakdown bars + Visited/Not Visited donut chart + CSV download.

### Reach Map (Leaflet)
Interactive map with:
- Color-coded points: dark green (≥70% coverage), yellow-green (30–69%), orange (<30%), red (Not Visited)
- Clustered markers (handles 60k+ points)
- Filter panel: by Status, Reached By, and LGA
- Popup on click: settlement name, ward, LGA, coverage %, reached_by, grids visited
- Satellite/OpenStreetMap tile layer toggle
- Stats overlay showing counts for the current filter

### LGA Summary
Table showing per-LGA totals, visited count, not-visited count, and coverage % with colour bars.

---

## Performance Notes
- Processing takes 10–20 minutes for 225k+ settlements and 2.8M grids
- The map supports up to 60,000 visible points; use filters to narrow results
- Ensure at least 8 GB RAM free
- Do not close the terminal while the analysis runs

## Troubleshooting
| Problem | Fix |
|---------|-----|
| Port 5001 in use | Change port=5001 → port=5002 at bottom of app.py |
| Folder upload not working | Use Chrome or Edge |
| eTally columns not showing | Upload the eTally file first; it auto-detects CSV or Excel |
| Map shows no points | Click "Load Reach Map" after switching to the Map tab |
| Out of memory | Reduce dataset size or add more RAM |
