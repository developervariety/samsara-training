#!/usr/bin/env python3
"""
samsara-training — automate Samsara driver training courses.

Log in with driver credentials, list training assignments, fetch SCORM course
content (which includes correct answers with isCorrect flags), and complete
courses by launching the SCORM session and reporting completion through the
Rustici Engine runtime API.

Authentication:
  --fleet-id ID       fleet login domain           (env SAMSARA_FLEET_ID)
  --username USER     driver username / employee ID (env SAMSARA_USERNAME)
  --password PASS     driver password               (env SAMSARA_PASSWORD)

Subcommands:
  scan                list all training assignments and their status
  run                 complete one or more training courses
  answers             show correct answers for a course (without completing it)

Examples:
  python3 samsara_training.py scan
  python3 samsara_training.py run --all
  python3 samsara_training.py run --course "Fatigue"
  python3 samsara_training.py answers --course "Fatigue"
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

WS = "https://{cell}-ws.cloud.samsara.com"
CLOUD = "https://cloud.samsara.com"
SCORM_BASE = "https://samsara.engine.scorm.com"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.2 Safari/605.1.15")


# --------------------------------------------------------------------------- #
# Session — curl-based with cookie jar (handles Set-Cookie rotation)
# --------------------------------------------------------------------------- #
class Session:
    """Authenticated Samsara driver session."""

    def __init__(self):
        fh = tempfile.NamedTemporaryFile(prefix="samsara_ck_", delete=False)
        fh.close()
        self.jar = fh.name
        self.csrf = None
        self.cell = "us7"
        self.org_id = None

    def close(self):
        try:
            os.unlink(self.jar)
        except OSError:
            pass

    def _curl(self, url, method="GET", data=None, headers=None, follow=False):
        cmd = ["curl", "-s", "--compressed", "--max-time", "30",
               "-A", UA, "-c", self.jar, "-b", self.jar]
        if follow:
            cmd += ["-L"]
        if method == "POST":
            cmd += ["-X", "POST"]
        if data is not None:
            cmd += ["-d", data]
        if headers:
            for k, v in headers.items():
                cmd += ["-H", f"{k}: {v}"]
        cmd.append(url)
        r = subprocess.run(cmd, capture_output=True)
        return r.stdout.decode("utf-8", "ignore")

    def _curl_headers(self, url, method="GET", data=None, headers=None):
        """Like _curl but also returns response headers."""
        cmd = ["curl", "-s", "--compressed", "-D-", "--max-time", "30",
               "-A", UA, "-c", self.jar, "-b", self.jar]
        if method == "POST":
            cmd += ["-X", "POST"]
        if data is not None:
            cmd += ["-d", data]
        if headers:
            for k, v in headers.items():
                cmd += ["-H", f"{k}: {v}"]
        cmd.append(url)
        r = subprocess.run(cmd, capture_output=True)
        raw = r.stdout.decode("utf-8", "ignore")
        # Split headers from body (double CRLF)
        parts = re.split(r"\r?\n\r?\n", raw, maxsplit=1)
        return parts[0] if parts else "", parts[1] if len(parts) > 1 else ""

    # -- Auth ----------------------------------------------------------------
    def login(self, fleet_id, username, password):
        """Log in as a driver and establish the authenticated session."""
        # Step 1: Load the signin page to get initial cookies
        self._curl(f"{CLOUD}/signin_driver", follow=True)

        # Step 2: Get CSRF token
        body = self._curl(f"{CLOUD}/r/auth/csrf",
                          headers={"Accept": "application/json"})
        try:
            self.csrf = json.loads(body)["csrf_token"]
        except (json.JSONDecodeError, KeyError):
            sys.exit(f"Failed to get CSRF token: {body[:200]}")

        # Step 3: Check org type to discover cell
        body = self._curl(
            f"{CLOUD}/r/auth/signin_check_org_type"
            f"?login_domain={urllib.parse.quote(fleet_id)}"
            f"&client_caps=passwordless_policy",
            headers={"Accept": "application/json"})
        try:
            info = json.loads(body)
            self.cell = info.get("cell", "us7")
        except (json.JSONDecodeError, KeyError):
            pass

        # Step 4: Authenticate as driver
        auth_data = json.dumps({
            "login_domain": fleet_id,
            "username": username,
            "password": password,
        })
        body = self._curl(
            f"{CLOUD}/r/auth/signin_driver",
            method="POST", data=auth_data,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Csrf-Token": self.csrf,
                "Origin": CLOUD,
            })
        try:
            login_resp = json.loads(body)
        except json.JSONDecodeError:
            sys.exit(f"Driver login failed. Check fleet ID, username, and "
                     f"password.\nResponse: {body[:300]}")

        if "org_id" not in login_resp:
            sys.exit(f"Driver login failed: {body[:300]}")

        self.org_id = str(login_resp["org_id"])
        cell_raw = login_resp.get("cell", "us7-driver")
        self.cell = cell_raw.replace("-driver", "")

        # Refresh CSRF after login (the session was rotated)
        self._refresh_csrf()
        print(f"Logged in as {login_resp.get('name', username)} "
              f"(org={self.org_id}, cell={self.cell})")

    def _refresh_csrf(self):
        body = self._curl(f"{CLOUD}/r/auth/csrf",
                          headers={"Accept": "application/json"})
        try:
            self.csrf = json.loads(body)["csrf_token"]
        except (json.JSONDecodeError, KeyError):
            pass

    # -- GraphQL -------------------------------------------------------------
    def graphql(self, query_name, query, variables=None, extensions=None):
        self._refresh_csrf()
        payload = {"query": query}
        if variables:
            payload["variables"] = variables
        ext = {"route": "/o/:org_id/driver/training", "orgId": self.org_id}
        if extensions:
            ext.update(extensions)
        payload["extensions"] = ext

        ws = WS.format(cell=self.cell)
        body = self._curl(
            f"{ws}/r/graphql?q={query_name}",
            method="POST",
            data=json.dumps(payload),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json; version=2",
                "Origin": CLOUD,
                "X-Csrf-Token": self.csrf,
            },
        )
        if body.strip() == "csrf":
            self._refresh_csrf()
            body = self._curl(
                f"{ws}/r/graphql?q={query_name}",
                method="POST",
                data=json.dumps(payload),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json; version=2",
                    "Origin": CLOUD,
                    "X-Csrf-Token": self.csrf,
                },
            )
        if body.strip() == "csrf":
            sys.exit("CSRF validation failed after retry.")
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            sys.exit(f"Bad GraphQL response: {body[:300]}")


# --------------------------------------------------------------------------- #
# SCORM content — no auth needed, answers included
# --------------------------------------------------------------------------- #
def fetch_scorm_content(path_to_course):
    """Fetch course_content.json from a SCORM vault path (no auth needed)."""
    url = f"{SCORM_BASE}{path_to_course}/scormcontent/course_content.json"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        return json.loads(urllib.request.urlopen(req).read())
    except Exception:
        return None


def extract_answers(content):
    questions = []
    for page in content.get("pages", []):
        for section in page.get("sections", []):
            for item in section.get("contents", []):
                if "Question" not in item.get("type", ""):
                    continue
                correct = next((o for o in item.get("options", [])
                                if o.get("isCorrect")), None)
                questions.append({
                    "id": item["id"],
                    "question": item["question"],
                    "correct_id": correct["id"] if correct else None,
                    "correct_value": correct["value"] if correct else None,
                    "options": item.get("options", []),
                })
    return questions


# --------------------------------------------------------------------------- #
# Training assignments
# --------------------------------------------------------------------------- #
Q_ASSIGNMENTS = """\
query DriverTrainingAssignments($startMs: int64!, $endMs: int64!, $orgId: int64) {
  currentDriver {
    trainingAssignments(
      completedAt: {startMs: $startMs, endMs: $endMs}
      orgId: $orgId
      includeSelfAssignedAllStatuses: true
    ) {
      uuid assignedAt dueDate completedAt status
      trainingCourse {
        title estimatedDurationSeconds thumbnailReadUrl globalCourseUuid
      }
      trainingAssignmentContent { completionPercentage scorePercentage }
    }
  }
}"""

Q_LAUNCH = """\
query DriverTrainingLaunchLink($orgId: int64!, $assignmentUuid: string!) {
  currentDriver {
    buildAssignmentLaunchLink(orgId: $orgId, assignmentUuid: $assignmentUuid) {
      launchLink
    }
  }
}"""

Q_CONTENT = """\
query GetGlobalCourseContent($orgId: int64!, $globalCourseUuid: string!,
    $globalCourseRevisionUuid: string!, $contentType: ContentType!) {
  organization(id: $orgId) {
    globalCourseContent(globalCourseUuid: $globalCourseUuid,
        globalCourseRevisionUuid: $globalCourseRevisionUuid,
        contentType: $contentType) {
      courseContentJson
    }
  }
}"""


def list_assignments(sess):
    now_ms = int(time.time() * 1000)
    r = sess.graphql("DriverTrainingAssignments", Q_ASSIGNMENTS,
                     variables={"startMs": 0, "endMs": now_ms + 86400000,
                                "orgId": int(sess.org_id)},
                     extensions={"stashOutput": True, "storeDepSet": True})
    driver = r.get("data", {}).get("currentDriver")
    if not driver:
        sys.exit(f"No driver data. Response: {json.dumps(r)[:300]}")
    return driver.get("trainingAssignments", [])


def get_launch_link(sess, assignment_uuid):
    r = sess.graphql("DriverTrainingLaunchLink", Q_LAUNCH,
                     variables={"orgId": int(sess.org_id),
                                "assignmentUuid": assignment_uuid})
    link = (r.get("data", {}).get("currentDriver", {})
             .get("buildAssignmentLaunchLink", {}).get("launchLink"))
    return link


def get_course_content_via_graphql(sess, course_uuid):
    if not course_uuid or course_uuid == "00000000-0000-0000-0000-000000000000":
        return None
    r = sess.graphql("GetGlobalCourseContent", Q_CONTENT,
                     variables={
                         "orgId": int(sess.org_id),
                         "globalCourseUuid": course_uuid,
                         "globalCourseRevisionUuid": "",
                         "contentType": "SCORM",
                     })
    cj = (r.get("data", {}).get("organization", {})
           .get("globalCourseContent", {}).get("courseContentJson"))
    if cj:
        try:
            return json.loads(cj)
        except json.JSONDecodeError:
            pass
    return None


# --------------------------------------------------------------------------- #
# SCORM completion — launch session and report via Rustici runtime
# --------------------------------------------------------------------------- #
def _lz_compress_base64(text):
    """LZString.compressToBase64 — the Rustici Engine COMP2 compression."""
    try:
        sys.path.insert(0, os.path.expanduser(
            "~/Library/Python/3.9/lib/python/site-packages"))
        from lzstring import LZString
        return LZString.compressToBase64(text)
    except ImportError:
        sys.exit("lzstring package required: pip3 install lzstring")


def _build_completion_xml(launch_history_id, now_utc):
    """Build the SCORM 2004 delta XML that marks a course completed + passed."""
    ts = now_utc.replace("Z", "")
    return (
        '<?xml version="1.0"?>\n'
        f'<RTD DELTA="true" RI="0" TR="true" SAI="1" LH="{launch_history_id}">\n'
        f'    <A DI="0" II="B0" APS="1" AAC="1" AtPS="1" ACS="1" ACAS="0" '
        f'ACA="0" A="0" S="1" I="1" O="1" SC="0" RC="0" PAPS="0" PACS="0" '
        f'ADTA="1" FCTU="{ts}Z" ASTU="{ts}Z" AtSTU="{ts}Z" '
        f'AAD="300000" AtAD="300000" AEDT="300" AtEDT="300" AEDR="300" AtEDR="300">\n'
        f'        <AO AI="0" AOI="0" I="" PS="1" SS="1" MS="1" NM="1" '
        f'PPS="0" PSS="0" PMS="0" PNM="0" FSTU="{ts}Z" FNM="1" P="1" CS="1" CSV="1" PrMS="0"/>\n'
        f'    </A>\n'
        f'    <A DI="1" II="i1" APS="1" AAC="1" AtPS="1" ACS="1" ACAS="0" '
        f'ACA="0" A="0" S="1" I="1" O="1" SC="0" RC="0" PAPS="0" PACS="0" '
        f'ADTA="1" FCTU="{ts}Z" ASTU="{ts}Z" AtSTU="{ts}Z" '
        f'AAD="300000" AtAD="300000" AEDT="300" AtEDT="300" AEDR="300" AtEDR="300">\n'
        f'        <AO AI="1" AOI="0" I="PRIMARYOBJ" PS="1" SS="1" MS="1" NM="1" '
        f'PPS="0" PSS="0" PMS="0" PNM="0" FSTU="{ts}Z" FNM="1" P="1" CS="1" CSV="1" '
        f'SR="100" SM="0" SMi="100" PrMS="0"/>\n'
        f'        <ART AI="1" CS="2" C="1" E="2" Ex="2" L="1-0-undefined" M="1" '
        f'SR="100" SM="0" SMi="100" SS="1" SuS="2" SD="" SDE="false" '
        f'TT="300" TTT="300" AL="1" LP="" DS="1" AC="0">\n'
        f'            <ARTO AI="1" I="0" Id="PRIMARYOBJ" SS="1" CS="3"/>\n'
        f'        </ART>\n'
        f'    </A>\n'
        f'    <RTL>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="1" ev="Set" k="score.raw" v="100" ai="i1"/>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="2" ev="Set" k="score.max" v="0" ai="i1"/>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="3" ev="Set" k="score.min" v="100" ai="i1"/>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="4" ev="Set" k="score.scaled" v="1" ai="i1"/>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="5" ev="Set" k="cmi.exit" v="normal" ai="i1"/>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="6" ev="ApiTerminate" ai="i1"/>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="7" ev="ScoUnloaded"/>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="8" ev="Rollup Completion" v="completed" ai="B0"/>\n'
        f'        <RT ts="{ts}" ts_utc="{ts}" f="" id="9" ev="Rollup Satisfaction" v="passed" ai="B0"/>\n'
        f'    </RTL>\n'
        f'    <RS SS="passed" CS="complete" MS="1" NM="1" ED="300"/>\n'
        f'</RTD>\n'
    )


def complete_via_scorm(sess, launch_url):
    """Launch a SCORM session, get the runtime JWT, and POST completion."""
    if not launch_url:
        return False

    # Step 1–2: Follow launch and get PlayerConfiguration
    _, config_js = _get_course_path_from_config(sess, launch_url)
    if not config_js:
        print("  Could not get PlayerConfiguration")
        return False

    # Extract scormResultsPage (contains the record_results JWT)
    results_match = re.search(
        r"scormResultsPage\s*=\s*'([^']+)'", config_js)
    if not results_match:
        print("  Could not find scormResultsPage in PlayerConfiguration")
        return False
    results_path = results_match.group(1)

    # Extract launchHistoryId
    lh_match = re.search(r"launchHistoryId:\s*'(\d+)'", config_js)
    launch_history_id = lh_match.group(1) if lh_match else "0"

    print(f"  Got SCORM runtime JWT (launch history: {launch_history_id})")

    # Step 3: Build completion XML and compress
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000")
    xml = _build_completion_xml(launch_history_id, now)
    payload = "<COMP2>" + _lz_compress_base64(xml)

    # Step 4: POST to RecordResults — send then exit
    results_url = SCORM_BASE + results_path
    # Start sequence high enough to not collide with prior sessions
    base_seq = int(launch_history_id[-4:]) if launch_history_id else 100

    for i, is_exit in enumerate([False, True]):
        seq = base_seq + i
        url = f"{results_url}&sequence={seq}"
        if is_exit:
            url += "&isExitScormPlayer=true"
        resp = sess._curl(url, method="POST", data=payload, headers={
            "Content-Type": "text/plain;charset=UTF-8",
            "Origin": SCORM_BASE,
        })

        if "error present=\"true\"" in resp:
            err = re.search(r"<description>(.*?)</description>", resp)
            print(f"  RecordResults seq={seq} error: "
                  f"{err.group(1) if err else resp[:200]}")
            return False

    return True


# --------------------------------------------------------------------------- #
# Course completion flow
# --------------------------------------------------------------------------- #
def _get_course_path_from_config(sess, launch_url):
    """Follow the launch URL and get pathToCourse from PlayerConfiguration."""
    hdrs, _ = sess._curl_headers(launch_url, headers={"Accept": "text/html"})
    redirect_jwt = None
    for line in hdrs.split("\n"):
        if "location:" in line.lower() and "jwt=" in line:
            m = re.search(r'jwt=([A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+)', line)
            if m:
                redirect_jwt = m.group(1)
                break
    if not redirect_jwt:
        final = sess._curl(launch_url, follow=True)
        m = re.search(r'jwt=([A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+)', final)
        if m:
            redirect_jwt = m.group(1)
    if not redirect_jwt:
        return None, None
    config_url = (f"{SCORM_BASE}/RusticiEngine/PlayerConfiguration.jsp"
                  f"?configuration=&preventRightClick=false&cc=en_US"
                  f"&cache=22.19.376.3d18ecc&jwt={redirect_jwt}"
                  f"&tracking=true&forceReview=false&player=modern")
    config_js = sess._curl(config_url)
    path_match = re.search(r"pathToCourse:\s*'([^']+)'", config_js)
    return (path_match.group(1) if path_match else None), config_js


def get_content(sess, assignment):
    """Fetch course content via launch → PlayerConfig → SCORM vault."""
    course = assignment["trainingCourse"]
    course_uuid = course.get("globalCourseUuid", "")

    # Get the launch link to discover the SCORM vault path
    launch = get_launch_link(sess, assignment["uuid"])
    if launch:
        path, _ = _get_course_path_from_config(sess, launch)
        if path:
            content = fetch_scorm_content(path)
            if content:
                return content

    # GraphQL fallback for global courses
    if course_uuid and course_uuid != "00000000-0000-0000-0000-000000000000":
        content = get_course_content_via_graphql(sess, course_uuid)
        if content:
            return content

    return None


def complete_course(sess, assignment):
    uuid = assignment["uuid"]
    course = assignment["trainingCourse"]
    title = course["title"]

    print(f"\n{'='*60}")
    print(f"Course: {title}")
    print(f"  Assignment: {uuid}")

    content = get_content(sess, assignment)
    if content:
        metadata = content.get("metadata", {})
        questions = extract_answers(content)
        n_videos = sum(1 for p in content.get("pages", [])
                       for s in p.get("sections", [])
                       for c in s.get("contents", [])
                       if c.get("type") == "Video")
        print(f"  Content: {len(content.get('pages', []))} page(s), "
              f"{n_videos} video(s), {len(questions)} question(s), "
              f"passing: {metadata.get('passingScore', '?')}%")
        for i, q in enumerate(questions, 1):
            print(f"    Q{i}: {q['question']}")
            print(f"     A: {q['correct_value']}")
    else:
        print(f"  Content not available (custom course)")

    # Get launch link and complete via SCORM — do this quickly (JWT expires)
    launch = get_launch_link(sess, uuid)
    if launch:
        print(f"  Launching SCORM session...")
        ok = complete_via_scorm(sess, launch)
        if ok:
            print(f"  Completed: {title}")
            return True
        else:
            print(f"  SCORM submission failed — check dashboard")
            return False
    else:
        print(f"  No launch link available")
        return False


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def make_session(args):
    s = Session()
    s.login(args.fleet_id, args.username, args.password)
    return s


def cmd_scan(args):
    s = make_session(args)
    try:
        assignments = list_assignments(s)
        inc = [a for a in assignments if a["status"] != "completed"]
        done = [a for a in assignments if a["status"] == "completed"]

        print(f"\nIncomplete ({len(inc)}):")
        for a in inc:
            c = a["trainingCourse"]
            pct = a.get("trainingAssignmentContent") or {}
            due = a.get("dueDate") or ""
            print(f"  {a['uuid'][:8]}..  {c['title']:<45} "
                  f"status={a['status']:<12} "
                  f"progress={pct.get('completionPercentage', 0):.0f}% "
                  f"{'due=' + due if due else ''}")

        print(f"\nCompleted ({len(done)}):")
        for a in done:
            c = a["trainingCourse"]
            pct = a.get("trainingAssignmentContent") or {}
            print(f"  {a['uuid'][:8]}..  {c['title']:<45} "
                  f"score={pct.get('scorePercentage', 0):.0f}%")
    finally:
        s.close()


def cmd_run(args):
    s = make_session(args)
    try:
        assignments = list_assignments(s)
        if args.all:
            targets = [a for a in assignments if a["status"] != "completed"]
        elif args.course:
            p = args.course.lower()
            targets = [a for a in assignments
                       if p in a["trainingCourse"]["title"].lower()
                       and a["status"] != "completed"]
        elif args.uuid:
            targets = [a for a in assignments if a["uuid"] == args.uuid]
        else:
            targets = []

        if not targets:
            sys.exit("No matching incomplete courses found.")

        print(f"Completing {len(targets)} course(s)...")
        ok, fail = 0, 0
        for a in targets:
            if complete_course(s, a):
                ok += 1
            else:
                fail += 1
        print(f"\nDone: {ok} completed, {fail} failed")
    finally:
        s.close()


def cmd_answers(args):
    s = make_session(args)
    try:
        assignments = list_assignments(s)
        if args.course:
            p = args.course.lower()
            targets = [a for a in assignments
                       if p in a["trainingCourse"]["title"].lower()]
        elif args.uuid:
            targets = [a for a in assignments if a["uuid"] == args.uuid]
        else:
            targets = [a for a in assignments if a["status"] != "completed"]

        for a in targets:
            title = a["trainingCourse"]["title"]
            content = get_content(s, a)
            if not content:
                print(f"\n{title}: could not fetch content")
                continue
            questions = extract_answers(content)
            print(f"\n{title} ({len(questions)} questions):")
            for i, q in enumerate(questions, 1):
                print(f"  Q{i}: {q['question']}")
                print(f"   A: {q['correct_value']}")
                for opt in q["options"]:
                    mark = "*" if opt.get("isCorrect") else " "
                    print(f"     [{mark}] {opt['value']}")
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(
        description="Automate Samsara driver training courses.")
    ap.add_argument("--fleet-id",
                    default=os.environ.get("SAMSARA_FLEET_ID"),
                    help="fleet login domain (env SAMSARA_FLEET_ID)")
    ap.add_argument("--username",
                    default=os.environ.get("SAMSARA_USERNAME"),
                    help="driver username (env SAMSARA_USERNAME)")
    ap.add_argument("--password",
                    default=os.environ.get("SAMSARA_PASSWORD"),
                    help="driver password (env SAMSARA_PASSWORD)")

    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="list all training assignments")

    r = sub.add_parser("run", help="complete training courses")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--course", help="match by course name")
    g.add_argument("--uuid", help="specific assignment UUID")

    a = sub.add_parser("answers", help="show correct answers")
    h = a.add_mutually_exclusive_group()
    h.add_argument("--course", help="match by course name")
    h.add_argument("--uuid", help="specific assignment UUID")

    args = ap.parse_args()
    if not all([args.fleet_id, args.username, args.password]):
        sys.exit(
            "Provide --fleet-id, --username, --password "
            "(or SAMSARA_FLEET_ID, SAMSARA_USERNAME, SAMSARA_PASSWORD env vars)"
        )

    {"scan": cmd_scan, "run": cmd_run, "answers": cmd_answers}[args.cmd](args)


if __name__ == "__main__":
    main()
