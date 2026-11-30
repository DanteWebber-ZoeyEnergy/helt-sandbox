#!/usr/bin/env python3
"""
customer_guide.py -- the customer API access guide (PDF), and onboarding a
new API customer (API_SECURITY_SPEC.md: headless users, a document each).

The guide is aws/access_guide/guide.html filled in with the customer's
credentials and their LIVE grants from helt_entitlements, then printed to
PDF with WeasyPrint. The password goes into the PDF and nowhere else: it is
never printed or logged, no HTML copy is written, and it reaches the aws CLI
through a 0600 temp file that is deleted at once (not the command line).

    # new customer: Cognito user + random password + a copy of an existing
    # customer's grants, then their guide
    python3 aws/customer_guide.py onboard --user igezi@helt.telemetry \\
        --copy-from sandbox@helt.telemetry

    # re-issue an existing customer's guide: asks for their current password
    # (hidden) and checks it signs in before writing anything
    python3 aws/customer_guide.py render --user sandbox@helt.telemetry --version 3

    # layout check: no password, no AWS writes
    python3 aws/customer_guide.py preview --user sandbox@helt.telemetry --out /tmp/g.pdf

Guides land in ~/helt-customers/<user>/ (0700 / 0600, outside every git
tree, like ~/helt-packs). Reads REGION / COGNITO_* / API_ID from config.env
itself and shells out to the aws CLI like grant.py, so it uses your
`aws login` session.

WeasyPrint lives in the repo's git-ignored .venv and needs Homebrew's pango;
the script re-runs itself under that venv. One-time setup, in the repo root:
    python3 -m venv .venv && .venv/bin/pip install weasyprint
"""
import argparse
import datetime
import getpass
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

AWS_DIR = Path(__file__).resolve().parent
REPO = AWS_DIR.parent
VENV = REPO / ".venv"
BREW_LIB = "/opt/homebrew/lib"          # pango / harfbuzz / fontconfig
TEMPLATE = AWS_DIR / "access_guide" / "guide.html"
OUT_ROOT = Path.home() / "helt-customers"


def _reexec_in_venv():
    """WeasyPrint is in .venv and finds pango via DYLD_FALLBACK_LIBRARY_PATH,
    which dyld only reads at process start -- so re-run under both."""
    in_venv = Path(sys.prefix).resolve() == VENV.resolve()
    has_lib = BREW_LIB in os.environ.get("DYLD_FALLBACK_LIBRARY_PATH", "").split(":")
    if in_venv and has_lib:
        return
    py = VENV / "bin" / "python"
    if not py.exists():
        sys.exit(f"no WeasyPrint venv at {VENV} -- in {REPO} run:\n"
                 "  python3 -m venv .venv && .venv/bin/pip install weasyprint")
    env = dict(os.environ)
    old = env.get("DYLD_FALLBACK_LIBRARY_PATH")
    env["DYLD_FALLBACK_LIBRARY_PATH"] = BREW_LIB + (":" + old if old else "")
    os.execve(str(py), [str(py), str(Path(__file__).resolve()), *sys.argv[1:]], env)


def _load_config():
    """The few config.env values this needs (grant.py reads them at import)."""
    want = {"REGION", "COGNITO_POOL_ID", "COGNITO_CLIENT_ID", "API_ID"}
    for line in (AWS_DIR / "config.env").read_text().splitlines():
        m = re.match(r"\s*export\s+([A-Z_][A-Z0-9_]*)=(\S*)", line)
        if m and m[1] in want:
            os.environ.setdefault(m[1], m[2].strip("'\""))
    missing = want - os.environ.keys()
    if missing:
        sys.exit(f"config.env is missing {sorted(missing)}")


_reexec_in_venv()
_load_config()
sys.path.insert(0, str(AWS_DIR))
import grant                               # noqa: E402  (needs the env above)
from weasyprint import HTML                # noqa: E402

REGION = os.environ["REGION"]
POOL = os.environ["COGNITO_POOL_ID"]
CLIENT_ID = os.environ["COGNITO_CLIENT_ID"]
API = f"https://{os.environ['API_ID']}.execute-api.{REGION}.amazonaws.com"

# The guide documents exactly these field groups (sandbox-query FIELD_GROUPS).
# 'ops' is internal; a grant without location would 403 the guide's /track
# calls. Another mix needs the template adapted first.
GUIDE_GROUPS = {"core", "health", "location"}

# ---------------------------------------------------------------- content --
# Pack kinds. Real packs (any id not SANDBOX-) run the SI firmware; sandbox
# packs are publisher/fake_pack.py. They report different fields.
HELT, SANDBOX = "helt", "sandbox"
KINDS = {
    HELT: {
        "label": "HELT", "plural": "HELT packs",
        "what": ("<strong>HELT packs</strong> in service. They upload over the mobile "
                 "network: every 5 minutes while parked (a reading every 30 s), every "
                 "10 s while moving."),
    },
    SANDBOX: {
        "label": "Sandbox", "plural": "sandbox packs",
        "what": ("<strong>Sandbox packs</strong>: simulated packs with realistic "
                 "charge / discharge behaviour, for building and testing your "
                 "integration. They report every 30 s."),
    },
}


def kind_of(pack_id):
    return SANDBOX if pack_id.startswith("SANDBOX-") else HELT


# (section, field names, unit, meaning, kinds that report it). Must cover
# sandbox-query FIELD_GROUPS core + health + location. HELT packs: firmware
# CLOUD_SYNC_DESIGN.md "Interval summary" + LOCATION_DESIGN.md; they do not
# send the per-port fields or cycle_count.
BOTH = {HELT, SANDBOX}
FIELDS = [
    ("Power & charge", ["soc_pct"], "%", "State of charge, 0–100", BOTH),
    ("Power & charge", ["batt_power_avg_w"], "W",
     "Battery power, mean over the last 30 s — <strong>+</strong> charging, "
     "<strong>−</strong> discharging", {HELT}),
    ("Power & charge", ["ac_output_avg_w"], "W",
     "AC (inverter) output, mean over the last 30 s", {HELT}),
    ("Power & charge", ["dc_output_avg_w"], "W",
     "DC (12 V / USB) output, mean over the last 30 s", {HELT}),
    ("Power & charge", ["total_input_w"], "W",
     "Total charge input power (AC input + solar input)", {SANDBOX}),
    ("Power & charge", ["total_output_w"], "W",
     "Total load output power (AC output + DC output)", {SANDBOX}),
    ("Power & charge", ["ac_input_w"], "W",
     "AC (mains) charger input — ≈720 W while charging", {SANDBOX}),
    ("Power & charge", ["solar_input_w"], "W",
     "Solar (MPPT) input — up to 400 W", {SANDBOX}),
    ("Power & charge", ["ac_output_w"], "W",
     "AC inverter output — up to 2 000 W", {SANDBOX}),
    ("Power & charge", ["dc_output_w"], "W",
     "DC (12 V / USB) output — up to 580 W", {SANDBOX}),
    ("Wear & environment", ["soh_pct"], "%", "State of health of the battery", BOTH),
    ("Wear & environment", ["cycle_count"], "—",
     "Equivalent full charge/discharge cycles", {SANDBOX}),
    ("Wear & environment", ["enclosure_temp_c"], "°C", "Enclosure air temperature", BOTH),
    ("Wear & environment", ["enclosure_humidity_pct"], "%RH",
     "Enclosure relative humidity", BOTH),
    ("Position", ["lat", "lon"], "° (WGS84)",
     "GPS position — absent while the GPS has no fix (e.g. indoors)", BOTH),
    ("Position", ["net_lat", "net_lon"], "° (WGS84)",
     "Approximate position from a scan of nearby WiFi networks and the mobile-network "
     "cell, reported while the GPS has no fix", {HELT}),
    ("Position", ["net_acc_m"], "m",
     "Accuracy radius of the network position (68 % confidence)", {HELT}),
    ("Position", ["net_src"], "—",
     "What the network position came from: 1 = WiFi scan, 2 = mobile cell, 3 = both", {HELT}),
    ("Position", ["net_age_s"], "s",
     "Age of the network position when the reading was taken", {HELT}),
]
SECTIONS = ["Power & charge", "Wear & environment", "Position"]

POWER_FN = {
    frozenset(BOTH): '''def battery_power(t):
    <span class="c">"""Battery power in W, + = charging. HELT packs report it directly,
    sandbox packs as total input minus total output."""</span>
    if "batt_power_avg_w" in t:
        return t["batt_power_avg_w"]
    if "total_input_w" in t and "total_output_w" in t:
        return t["total_input_w"] - t["total_output_w"]
    return None   <span class="c"># no power reading in this window</span>
''',
    frozenset({HELT}): '''def battery_power(t):
    <span class="c">"""Battery power in W (30 s mean), + = charging."""</span>
    return t.get("batt_power_avg_w")   <span class="c"># None: no reading in this window</span>
''',
    frozenset({SANDBOX}): '''def battery_power(t):
    <span class="c">"""Net battery power in W, + = charging: total input minus total output."""</span>
    if "total_input_w" in t and "total_output_w" in t:
        return t["total_input_w"] - t["total_output_w"]
    return None
''',
}

HISTORY_EXAMPLE = {
    HELT: '''{ "pack_id": "%s", "range": "24h",
  "series": {
    "soc_pct":          [ {"t": 1790812800, "v": 71},  {"t": 1790813100, "v": 72},  … ],
    "batt_power_avg_w": [ {"t": 1790812800, "v": 412}, {"t": 1790813100, "v": 398}, … ],
    …
  } }''',
    SANDBOX: '''{ "pack_id": "%s", "range": "24h",
  "series": {
    "soc_pct":     [ {"t": 1790812800, "v": 71}, {"t": 1790813100, "v": 72}, … ],
    "ac_output_w": [ {"t": 1790812800, "v": 0},  {"t": 1790813100, "v": 0},  … ],
    …
  } }''',
}

LATEST_EXAMPLE = {
    HELT: '''{
  "pack_id": "%s",
  "updated_ts": 1790920830,
  "telemetry": {
    "soc_pct": 72,
    "batt_power_avg_w": -184,
    "ac_output_avg_w": 162,   "dc_output_avg_w": 14,
    "soh_pct": 100,
    "enclosure_temp_c": 24.1,
    "enclosure_humidity_pct": 44.9,
    "net_lat": -33.924912,    "net_lon": 18.424103,
    "net_acc_m": 39,  "net_src": 3,  "net_age_s": 57
  },
  "telemetry_ts": { "soc_pct": 1790920830, "batt_power_avg_w": 1790920830, … },
  "status": {}
}''',
    SANDBOX: '''{
  "pack_id": "%s",
  "updated_ts": 1790920830,
  "telemetry": {
    "soc_pct": 67,
    "total_input_w": 1053,  "total_output_w": 0,
    "ac_input_w": 726,      "solar_input_w": 327,
    "ac_output_w": 0,       "dc_output_w": 0,
    "soh_pct": 98.9,        "cycle_count": 183,
    "enclosure_temp_c": 24.1,
    "enclosure_humidity_pct": 46.9,
    "lat": -33.924912,      "lon": 18.424103
  },
  "telemetry_ts": { "soc_pct": 1790920830, … },
  "status": {}
}''',
}

WORDS = "zero one two three four five six seven eight nine ten eleven twelve".split()


def words(n):
    return WORDS[n] if n < len(WORDS) else str(n)


def runs(ids):
    """['HELT-0001','HELT-0002','HELT-0003'] -> HELT-0001 – HELT-0003 (as
    <code>); runs shorter than 3 and odd ids are listed one by one."""
    def key(p):
        m = re.match(r"^(.*?)(\d+)$", p)
        return (m[1], len(m[2]), int(m[2])) if m else (p, 0, -1)
    groups = []
    for p in sorted(ids, key=key):
        k = key(p)
        if groups and k[2] >= 0 and key(groups[-1][-1])[:2] == k[:2] \
                and key(groups[-1][-1])[2] + 1 == k[2]:
            groups[-1].append(p)
        else:
            groups.append([p])
    parts = []
    for g in groups:
        if len(g) >= 3:
            parts.append(f"<code>{g[0]}</code> – <code>{g[-1]}</code>")
        else:
            parts.extend(f"<code>{p}</code>" for p in g)
    return ", ".join(parts)


def field_tables(kinds):
    cols = [k for k in (HELT, SANDBOX) if k in kinds] if len(kinds) > 1 else []
    out = []
    for section in SECTIONS:
        rows = [f for f in FIELDS if f[0] == section and f[4] & kinds]
        if not rows:
            continue
        head = ("<tr><th>Field</th><th>Unit</th><th>Meaning</th>"
                + "".join(f'<th class="k">{KINDS[k]["label"]}</th>' for k in cols)
                + "</tr>")
        body = []
        for _, names, unit, meaning, has in rows:
            ticks = "".join('<td class="k">✓</td>' if k in has else '<td class="k no">—</td>'
                            for k in cols)
            body.append(f'      <tr><td>{", ".join(f"<code>{n}</code>" for n in names)}</td>'
                        f"<td>{unit}</td><td>{meaning}</td>{ticks}</tr>")
        out.append(f"  <h3>{html.escape(section)}</h3>\n  <table class=\"fields\">\n"
                   f"    <thead>{head}</thead>\n    <tbody>\n"
                   + "\n".join(body) + "\n    </tbody>\n  </table>\n")
    return "\n".join(out)


def guide_values(email, password, packs, version, issued):
    by_kind = {k: sorted(p for p in packs if kind_of(p) == k) for k in (HELT, SANDBOX)}
    kinds = {k for k, v in by_kind.items() if v}
    both = len(kinds) == 2
    ordered = by_kind[HELT] + by_kind[SANDBOX]
    example = ordered[0]
    first_kind = kind_of(example)

    creds = "<br>".join(
        f"{runs(v)} ({words(len(v))} {KINDS[k]['plural']})"
        for k, v in by_kind.items() if v)
    pack_rows = "\n".join(
        f"      <tr><td class=\"nw\">{runs(v)}</td><td>{KINDS[k]['what']}</td></tr>"
        for k, v in by_kind.items() if v)

    if HELT in kinds:
        start = ("On HELT packs, battery / AC / DC power, state of health and the "
                 "network position were added on <strong>30 September – 1 October "
                 "2026</strong> (a firmware update); their history starts there. State "
                 "of charge, environment and GPS position go back further.")
        track_desc = ("seven days of position trail: GPS fixes as <code>{t, lat, lon}</code> "
                      "and network positions as <code>{t, lat, lon, acc}</code>")
        track_short = "position trail — GPS fixes and network positions"
        track_ep = ("<code>/track</code> returns <code>{series:[{t, lat, lon}], "
                    "net:[{t, lat, lon, acc}]}</code>: GPS fixes, and network positions"
                    + (" (HELT packs)" if both else "") + " while the GPS has no fix.")
        partial = "the 30-second power averages, the GPS and network positions"
        absent = "for example the inverter switched off, or no GPS fix indoors"
        latest_note = ('<p class="note">This pack is indoors, so the GPS has no fix and the '
                       "position comes from <code>net_*</code>; outdoors, <code>lat</code> / "
                       "<code>lon</code> appear instead.</p>")
    else:
        start = ("The six per-port power fields (<code>total_input_w</code> … "
                 "<code>dc_output_w</code>) began recording on <strong>3 August 2026</strong>; "
                 "history before that has the other fields only.")
        track_desc = "seven days of GPS trail as <code>{t, lat, lon}</code> points"
        track_short = "GPS trail"
        track_ep = "<code>/track</code> returns <code>{series:[{t, lat, lon}]}</code>: the GPS fixes."
        partial = "for example the GPS position while there is no fix"
        absent = "for example no GPS fix"
        latest_note = ""

    if both:
        intro = ("HELT packs and sandbox packs report different fields: HELT packs "
                 "measure battery, AC and DC power as 30-second averages and add a "
                 "network position when the GPS has no fix; sandbox packs simulate "
                 "per-port power metering. The ticks show which packs report each field.")
        packs_note = "<p>The two kinds report different fields — see “Your data fields”.</p>"
        cadence = ("HELT packs upload over the mobile network every 5 minutes while parked "
                   "(a reading every 30 s) and every 10 s while moving; sandbox packs "
                   "report every 30 s.")
    elif HELT in kinds:
        intro = "All of your packs report the fields below."
        packs_note = ""
        cadence = ("Your packs upload over the mobile network every 5 minutes while parked "
                   "(a reading every 30 s) and every 10 s while moving.")
    else:
        intro = "All of your packs report the fields below."
        packs_note = ""
        cadence = "Telemetry is batched from each pack every 30 seconds — that is the data's native cadence."

    esc = html.escape
    return {
        "ISSUED": f"{issued.day} {issued:%B %Y}", "VERSION": esc(version),
        "API": API, "REGION": REGION, "CLIENT_ID": CLIENT_ID,
        "EMAIL": esc(email), "PASSWORD": esc(password),
        "PACKS_CREDS": creds, "PACK_ROWS": pack_rows, "PACKS_NOTE": packs_note,
        "POWER_FN": POWER_FN[frozenset(kinds)],
        "EXAMPLE_PACK": example,
        "HISTORY_EXAMPLE": HISTORY_EXAMPLE[first_kind] % example,
        "START_DATES": start,
        "TRACK_DESC": track_desc, "TRACK_SHORT": track_short, "TRACK_ENDPOINT": track_ep,
        "FIRST_PACK": ordered[0], "LAST_PACK": ordered[-1],
        "PARTIAL_FIELDS": partial,
        "FIELDS_INTRO": intro, "ABSENT_EXAMPLES": absent,
        "FIELD_TABLES": field_tables(kinds),
        "LATEST_EXAMPLE": LATEST_EXAMPLE[first_kind] % example,
        "LATEST_NOTE": latest_note,
        "CADENCE": cadence,
    }


def fill(template, values):
    def sub(m):
        if m[1] not in values:
            sys.exit(f"template placeholder {m[1]} has no value")
        return values[m[1]]
    out = re.sub(r"\{\{([A-Z_]+)\}\}", sub, template)
    unused = set(values) - set(re.findall(r"\{\{([A-Z_]+)\}\}", template))
    if unused:
        sys.exit(f"values not used by the template: {sorted(unused)}")
    return out


def write_pdf(values, out):
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    doc = HTML(string=fill(TEMPLATE.read_text(), values), base_url=str(TEMPLATE.parent))
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        doc.write_pdf(f)
    print(f"wrote    {out}")


# ------------------------------------------------------------------ AWS ----
def grants_of(email):
    """{pack_id: [groups as stored]} -- refuses what the guide can't describe."""
    rows = {r["pack_id"]["S"]: sorted(r["field_groups"]["SS"])
            for r in grant._rows_for(grant.sub_for(email))}
    if not rows:
        sys.exit(f"{email} has no grants")
    if "*" in rows:
        sys.exit(f"{email} has a '*' (every pack) grant -- an internal account, no guide")
    for pack, groups in rows.items():
        g = set(grant.GROUPS if groups == ["ALL"] else groups)
        if g != GUIDE_GROUPS:
            sys.exit(f"{email} has {sorted(g)} on {pack}; the guide documents exactly "
                     f"{sorted(GUIDE_GROUPS)} -- adapt access_guide/guide.html first")
    return rows


def user_exists(email):
    r = subprocess.run(["aws", "cognito-idp", "admin-get-user", "--user-pool-id", POOL,
                        "--username", email, "--region", REGION],
                       capture_output=True, text=True)
    if r.returncode == 0:
        return True
    if "UserNotFoundException" in r.stderr:
        return False
    sys.exit(f"FAILED: aws cognito-idp admin-get-user\n{r.stderr.strip()}")


def new_password():
    # pool policy: >= 12 chars, upper, lower, number, symbol (setup.sh step7)
    return "Helt#1-" + secrets.token_hex(8)


def set_password(email, password):
    """Permanent password, passed to the CLI in a 0600 file, never argv."""
    d = tempfile.mkdtemp(prefix="helt-guide-")
    try:
        p = os.path.join(d, "pw.json")
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"UserPoolId": POOL, "Username": email,
                       "Password": password, "Permanent": True}, f)
        grant.aws("cognito-idp", "admin-set-user-password", "--cli-input-json", f"file://{p}")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def put_grants(email, rows):
    """Same rows and fields as `grant.py grant`, one per pack."""
    sub = grant.sub_for(email)
    by = grant.aws("sts", "get-caller-identity").get("Arn", "?")
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for pack, groups in sorted(rows.items()):
        item = {"user_id": {"S": sub}, "pack_id": {"S": pack},
                "field_groups": {"SS": groups}, "user_email": {"S": email},
                "granted_by": {"S": by}, "granted_at": {"S": at}}
        grant.aws("dynamodb", "put-item", "--table-name", grant.TABLE,
                  "--item", json.dumps(item))
        print(f"granted  {email}  {pack}  {','.join(groups)}")


def sign_in(email, password):
    """The guide's own token fetch. Exits if the password is rejected."""
    req = urllib.request.Request(
        f"https://cognito-idp.{REGION}.amazonaws.com/",
        data=json.dumps({"AuthFlow": "USER_PASSWORD_AUTH", "ClientId": CLIENT_ID,
                         "AuthParameters": {"USERNAME": email, "PASSWORD": password}}).encode(),
        headers={"Content-Type": "application/x-amz-json-1.1",
                 "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        err = json.loads(e.read() or b"{}").get("__type", e.code)
        sys.exit(f"sign-in as {email} failed: {err}")
    if "AuthenticationResult" not in res:
        sys.exit(f"sign-in as {email} needs a challenge ({res.get('ChallengeName')}), "
                 "not a plain password")
    return res["AuthenticationResult"]["AccessToken"]


def check_packs(token, packs):
    """Each pack in the guide must answer /latest with 200 for this user."""
    bad = []
    for p in sorted(packs):
        req = urllib.request.Request(f"{API}/packs/{p}/latest",
                                     headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        if code != 200:
            bad.append(f"{p} -> {code}")
    if bad:
        print("WARNING  not readable as this user: " + ", ".join(bad))
    else:
        print(f"checked  sign-in OK, all {len(packs)} packs readable")


# ------------------------------------------------------------- commands ----
def default_out(email, version):
    return OUT_ROOT / email / f"HELT-Telemetry-API-Access-Guide-{email.split('@')[0]}-{version}.pdf"


def norm_version(v):
    return v if v.startswith("v") else f"v{v}"


def cmd_preview(a):
    packs = grants_of(a.user)
    values = guide_values(a.user, "•" * 23, packs, norm_version(a.version),
                          datetime.date.today())
    write_pdf(values, Path(a.out))


def cmd_render(a):
    version = norm_version(a.version)
    packs = grants_of(a.user)
    if a.new_password:
        password = new_password()
        set_password(a.user, password)
        print(f"password {a.user} has a NEW password (the old one no longer works)")
    else:
        password = getpass.getpass(f"current password for {a.user} (hidden): ")
        if not password or re.search(r"[\s'\"\\]", password):
            sys.exit("a password with spaces, quotes or backslashes would break the "
                     "guide's code examples -- use --new-password")
    token = sign_in(a.user, password)          # before anything is written
    write_pdf(guide_values(a.user, password, packs, version, datetime.date.today()),
              Path(a.out) if a.out else default_out(a.user, version))
    check_packs(token, packs)


def cmd_onboard(a):
    version = norm_version(a.version)
    rows = grants_of(a.copy_from)              # validate before creating anything
    if user_exists(a.user):
        sys.exit(f"{a.user} already exists -- `render --user {a.user} --version N` "
                 "re-issues their guide (add --new-password to reset it)")
    grant.aws("cognito-idp", "admin-create-user", "--user-pool-id", POOL,
              "--username", a.user,
              "--user-attributes", f"Name=email,Value={a.user}", "Name=email_verified,Value=true",
              "--message-action", "SUPPRESS")
    print(f"created  {a.user}")
    password = new_password()
    set_password(a.user, password)
    put_grants(a.user, rows)
    # the PDF is the password's only copy: write it before anything can fail
    write_pdf(guide_values(a.user, password, rows, version, datetime.date.today()),
              Path(a.out) if a.out else default_out(a.user, version))
    check_packs(sign_in(a.user, password), rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    o = sp.add_parser("onboard", help="create a customer, copy grants, write their guide")
    o.add_argument("--user", required=True, help="new customer's email (their sign-in)")
    o.add_argument("--copy-from", required=True, help="existing customer whose grants to copy")
    o.add_argument("--version", default="v1", help="guide version (default v1)")
    o.add_argument("--out", help="PDF path (default ~/helt-customers/<user>/...)")
    o.set_defaults(fn=cmd_onboard)

    r = sp.add_parser("render", help="re-issue an existing customer's guide")
    r.add_argument("--user", required=True)
    r.add_argument("--version", required=True, help="e.g. 3 or v3")
    r.add_argument("--new-password", action="store_true",
                   help="set a fresh password instead of asking for the current one "
                        "(breaks the customer's running integration)")
    r.add_argument("--out", help="PDF path (default ~/helt-customers/<user>/...)")
    r.set_defaults(fn=cmd_render)

    v = sp.add_parser("preview", help="layout check with a dummy password")
    v.add_argument("--user", required=True)
    v.add_argument("--version", default="v1")
    v.add_argument("--out", required=True)
    v.set_defaults(fn=cmd_preview)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
