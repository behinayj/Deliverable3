# Hospital Monitoring System (Group 36, Part B)

Implements the approved Deliverable 2 design (`partbfinal.docx`). One module is one file, laid out as in the Module Guide (`hms/hw`, `hms/sw`, `hms/behaviour`).

## Run

```bash
pip install -r requirements.txt
python -m hms                   # one process: HMS dashboard + ADC-01 only
```

Pages:
- HMS operator dashboard: http://127.0.0.1:8080/dashboard
- ADC-01 cabinet: http://127.0.0.1:8080/adc — same accounts as HMS (`nurse1`, `pharm1`, `tech1`, `admin1`, `it1`)

Demo accounts (password = username): `nurse1` (NURSE), `pharm1` (PHARMACIST), `tech1` (TECHNICIAN), `admin1` (HOSPITAL_ADMIN), `it1` (IT_SPECIALIST).

To reset the demo (clear all alarms, events and simulated cabinet state), stop the server and delete the `data/` folder.

State is held in memory. Events are persisted to `data/events.jsonl` and the simulated cabinets' state to `data/sim_state.json`; ADCs, thresholds and accounts are in `config/*.json`.

Username	Password	Role
nurse1
pharm1
tech1
admin1
it1
