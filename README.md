# samsara-training

Automate Samsara driver training courses.

Log in with driver credentials, list training assignments, fetch SCORM course
content (which includes correct answers with `isCorrect` flags), and complete
courses by launching the SCORM session and reporting completion through the
Rustici Engine runtime API.

## Install

```
pip3 install -r requirements.txt
```

## Usage

```bash
# List all assignments
python3 samsara_training.py --fleet-id <FLEET> --username <USER> --password <PASS> scan

# Show correct answers for a course
python3 samsara_training.py --fleet-id <FLEET> --username <USER> --password <PASS> answers --course "Fatigue"

# Complete all incomplete courses
python3 samsara_training.py --fleet-id <FLEET> --username <USER> --password <PASS> run --all

# Complete a specific course by name
python3 samsara_training.py --fleet-id <FLEET> --username <USER> --password <PASS> run --course "Fatigue"
```

You can also set environment variables instead of passing flags:

```bash
export SAMSARA_FLEET_ID=myfleet
export SAMSARA_USERNAME=123456
export SAMSARA_PASSWORD=mypassword
python3 samsara_training.py scan
```

## How it works

1. **Login** — POST to `/r/auth/signin_driver` with fleet ID, username, password
2. **CSRF** — GET `/r/auth/csrf` for the session CSRF token
3. **List** — GraphQL `DriverTrainingAssignments` to fetch all assignments
4. **Content** — Fetch `course_content.json` from the SCORM vault (no auth needed; answers are in the response with `isCorrect` flags)
5. **Launch** — GraphQL `DriverTrainingLaunchLink` to get the SCORM JWT launch URL
6. **Complete** — Follow the launch redirect, get the PlayerConfiguration (which contains the `RecordResults` JWT), build a SCORM 2004 completion XML, LZString-compress it, and POST to `RecordResults.jsp`

## Requirements

- Python 3.9+
- `curl` on PATH
- `lzstring` Python package (for SCORM payload compression)
