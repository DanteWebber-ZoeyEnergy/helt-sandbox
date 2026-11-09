"""
AWS IoT Rule -> InfluxDB Cloud.
Replaces Telegraf. Receives MQTT messages via IoT Rule SQL, transforms
JSON to InfluxDB line protocol, POSTs to the v2 write API.

ONE SOURCE, TWO DEPLOYMENTS (since Phase L3): this file is byte-identical to
helt-sandbox/lambdas/ingest/lambda_function.py. It runs as `helt-iot-influx`
(real packs -> bucket helt_prod) and as `sandbox-ingest` (SANDBOX-* fakes ->
helt_sandbox); only the environment differs. The field lists are the union
of what the firmware sends and what the sandbox publisher sends, so every
field keeps the one type it already has in each bucket (IOx locks a column's
type at its first write -- see HANDOFF.md §5 #2 and cloud/influxdb_schema.md).
Change both copies together.

Environment variables (set on the Lambda):
    INFLUXDB_URL     -- write endpoint, e.g. https://us-east-1-1.aws.cloud2.influxdata.com
    INFLUXDB_TOKEN   -- write-scoped API token (secret)
    INFLUXDB_BUCKET  -- target bucket, e.g. helt_prod
    INFLUXDB_ORG     -- org name or ID
    EVENTS_HOST      -- optional: the AppSync Events HTTP host
                        (<id>.appsync-api.<region>.amazonaws.com) of `helt-live`.
                        Set = every telemetry upload is also pushed live to the
                        dashboard's internal viewers (see publish_live). Unset =
                        no push, the write path exactly as before.

Trigger: AWS IoT Rule `helt_to_influx` (and `sandbox_to_influx`) on SQL
    SELECT *, topic() AS mqtt_topic FROM 'helt/pack/+/+'

Stdlib only -- no Lambda layers.
"""

import datetime, hashlib, hmac, http.client, json, os, re, time, urllib.request, urllib.error

INFLUXDB_URL    = os.environ["INFLUXDB_URL"]
INFLUXDB_TOKEN  = os.environ["INFLUXDB_TOKEN"]
INFLUXDB_BUCKET = os.environ["INFLUXDB_BUCKET"]
INFLUXDB_ORG    = os.environ["INFLUXDB_ORG"]

WRITE_URL = (
    f"{INFLUXDB_URL}/api/v2/write"
    f"?org={INFLUXDB_ORG}&bucket={INFLUXDB_BUCKET}&precision=s"
)
# The state / output changes (pack_change) are dated to the millisecond: two
# changes inside one second (an output on and off again) must not share a
# point. Their own write, after the samples'.
WRITE_URL_MS = (
    f"{INFLUXDB_URL}/api/v2/write"
    f"?org={INFLUXDB_ORG}&bucket={INFLUXDB_BUCKET}&precision=ms"
)

# Telemetry fields by line-protocol type. A key not listed here is dropped.
# Adding a name is safe; moving a name to another list is NOT (its column's
# type is already locked in the bucket it lives in).
UINT_FIELDS = (
    # firmware v1
    "seq", "si_state", "bms_state", "soc_pct", "inv_output_w", "dc_input_w",
    "bms_protections",
    # sandbox power ports (fake_pack.py) + cycle count
    "total_input_w", "total_output_w", "ac_output_w", "dc_output_w",
    "ac_input_w", "solar_input_w", "cycle_count",
    # interval summary (Phase L3)
    "interval_s", "ac_output_avg_w", "dc_output_avg_w",
    "ac_surge_count", "ac_surge_max_w", "fault_count",
    # network position (Phase L2/L3)
    "net_acc_m", "net_src", "net_age_s",
    # per-cell block, every 5 min: cell1_mv .. cell14_mv
    *(f"cell{i}_mv" for i in range(1, 15)),
    # output states + the FAULT / FAIL cause (firmware REMOTE_FAULT_DESIGN.md
    # §2): 0/1 on every sample; the cause (CAN 0x040 code, 1 FAIL latch /
    # 2 STATE block) only while FAULT / FAIL with the cause known
    "ac_out_on", "dc_out_on", "bms_fault_code", "bms_fault_src",
    # lid sensor (firmware CLOUD_SYNC_DESIGN.md "Lid sensor"): 1 closed /
    # 0 open once a signature is saved and the decision has settled; the
    # distance from the signature, % of the closed tolerance (255 = 255 % or
    # more). And the state / output changes a full log dropped.
    "lid_closed", "lid_match_pct", "changes_lost",
)
FLOAT_FIELDS = (
    "pack_voltage_v", "current_a", "max_cell_temp_c",
    "enclosure_temp_c", "enclosure_humidity_pct", "soh_pct", "lat", "lon",
    "net_lat", "net_lon",
    # interval summary: inverter NTC channels (0x301) and MPPTs (0x401)
    "inv_filter_inductor_c", "inv_ntc1_c", "inv_control_circuitry_c",
    "inv_rectifier_diode_hs_c", "inv_igbt1_c", "inv_ntc5_c",
    "inv_dcdc_fet_hs_c", "inv_ac_charger_hs_c",
    "mppt_solar_temp_c", "mppt_ac_temp_c",
    # per-cell block: cell_temp1_c .. cell_temp5_c
    *(f"cell_temp{i}_c" for i in range(1, 6)),
)
INT_FIELDS = (
    "power_w",            # firmware v1, signed
    "batt_power_avg_w",   # interval summary, + = charge
    # lid sensor: the field on the MLX90393's axes, whole uT, signed
    "lid_bx_ut", "lid_by_ut", "lid_bz_ut",
)

# State / output changes (firmware CLOUD_SYNC_DESIGN.md "State and output
# changes"): a sample's "changes" are every change of these since the sample
# before, as {field, value, age_ms}. Each becomes one pack_change point at
# the sample's (anchored) ts minus its age, to the millisecond.
CHANGE_FIELDS = ("si_state", "bms_state", "ac_out_on", "dc_out_on")

def fault_source(code):
    """Which node a fault code belongs to (firmware error_manager.h): the
    BMS 0x040 wire codes (incl. the 0x20 / 0x21 SYS-faults it raises for the
    inverter and DC board), the inverter 0x063 bitmap (0x40-0x5F), the DC
    board 0x070 bitmap (0x60-0x7F)."""
    if 0x01 <= code <= 0x3F: return "bms"
    if 0x40 <= code <= 0x5F: return "inv"
    if 0x60 <= code <= 0x7F: return "dc"
    return "other"

# BMS diagnostic snapshot (firmware REMOTE_FAULT_DESIGN.md §3): a status
# message {"bms_diag": {...}} -> one pack_bms_diag point. The four blocks are
# filed as the pack sent them (lower-case hex, byte for byte) for the client's
# decoder; nothing here decodes them. Every key is checked on its own: a bad
# one is dropped with a WARN and the rest is still filed.
DIAG_TRIGGERS = ("fault", "fail", "connect", "periodic", "cmd")
DIAG_UINT_FIELDS = ("bms_state", "fault_code", "fault_src",
                    *(f"s{i}" for i in range(1, 5)), *(f"v{i}" for i in range(1, 5)))
DIAG_HEX_FIELDS = tuple(f"b{i}" for i in range(1, 5))
DIAG_HEX = re.compile(r"(?:[0-9a-f]{2}){1,128}")   # fullmatch: 2-256 chars, even

def json_uint(v):
    """v if it is a JSON integer a uint field can hold (a bool is not one), else None."""
    return v if type(v) is int and 0 <= v < 1 << 64 else None

def change_entry(pack_id, c, ts):
    """(t_ms, field, value) of one sample's change, or None (WARN logged)."""
    if not isinstance(c, dict):
        print(f"WARN: {pack_id}: malformed change entry {str(c)[:80]!r}")
        return None
    field, value, age = c.get("field"), json_uint(c.get("value")), json_uint(c.get("age_ms"))
    if not isinstance(field, str) or field not in CHANGE_FIELDS or value is None \
            or value > 0xFF or age is None:
        print(f"WARN: {pack_id}: malformed change entry {str(c)[:80]!r}")
        return None
    t_ms = ts * 1000 - age
    if t_ms <= 0:
        print(f"WARN: {pack_id}: change before 1970 {str(c)[:80]!r}")
        return None
    return t_ms, field, value

def influx_write(url, lines):
    """POST lines; None when written, else the result to return (a 4xx: the
    IoT Rule invokes us asynchronously, and Lambda's default retry would
    replay the identical batch twice more to the same answer -- so it is
    swallowed, the ERROR line the record). A 5xx is raised for the retry."""
    body = "\n".join(lines).encode()
    req = urllib.request.Request(url, data=body, method="POST",
        headers={"Authorization": f"Token {INFLUXDB_TOKEN}", "Content-Type": "text/plain"})
    try:
        urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as e:
        print(f"ERROR: InfluxDB {e.code}: {e.read().decode()[:300]}")
        if e.code < 500:
            return {"statusCode": 200, "body": f"influx {e.code}: {len(lines)} lines rejected"}
        raise
    return None

def bms_diag_line(pack_id, d, rx_ts):
    """The pack_bms_diag line for one snapshot, or None (WARN logged)."""
    if not isinstance(d, dict):
        print(f"WARN: {pack_id}: bms_diag is not an object: {str(d)[:80]!r}")
        return None
    trigger = d.get("trigger")
    if not isinstance(trigger, str) or trigger not in DIAG_TRIGGERS:
        print(f"WARN: {pack_id}: bms_diag trigger {str(trigger)[:40]!r} filed as other")
        trigger = "other"
    fields, bad = [], []
    for k in DIAG_UINT_FIELDS:
        if k in d:
            v = json_uint(d[k])
            if v is None: bad.append(k)
            else: fields.append(f"{k}={v}u")
    for k in DIAG_HEX_FIELDS:
        if k in d:
            if isinstance(d[k], str) and DIAG_HEX.fullmatch(d[k]): fields.append(f'{k}="{d[k]}"')
            else: bad.append(k)
    if bad:
        print(f"WARN: {pack_id}: bms_diag dropped malformed {', '.join(bad)}")
    if not fields:
        print(f"WARN: {pack_id}: bms_diag has no usable field: not filed")
        return None
    # the SI's time of the read once its clock is set, else ours
    ts = json_uint(d.get("ts"))
    if d.get("ts_synced") is not True or not ts:
        ts = rx_ts
    return (f"pack_bms_diag,pack_id={esc_tag(pack_id)},trigger={esc_tag(trigger)} "
            f"{','.join(fields)} {ts}")

def lambda_handler(event, context):
    topic = event.get("mqtt_topic", "")
    parts = topic.split("/")
    if len(parts) != 4 or parts[0] != "helt" or parts[1] != "pack":
        print(f"WARN: unexpected topic: {topic}")
        return {"statusCode": 400}

    pack_id, suffix = parts[2], parts[3]
    lines = []
    change_lines = []          # pack_change, precision=ms: their own write
    # what this upload adds, exactly as written: pushed after the write
    live = {"pack_id": pack_id, "samples": [], "faults": [], "changes": []}

    if suffix == "telemetry" and event.get("schema") == "v1":
        samples = event.get("samples", [])
        # Pre-SNTP samples ship with ts=0 / ts_synced=false and the cloud side
        # post-corrects (CLOUD_SYNC_DESIGN.md decision 6): anchor them on the
        # first synced sample of the batch via the seq counter, which advances
        # once per CONFIG_CLOUD_SAMPLE_PERIOD_MS (1000 ms). A batch with no
        # synced sample drops them -- ts=0 is 1970, outside the bucket's
        # retention, and IOx rejects the line (HTTP 400 "partial write").
        anchor = next((s for s in samples if s.get("ts_synced") and s.get("ts")), None)
        dropped = 0
        dropped_faults = 0
        dropped_changes = 0
        for s in samples:
            ts = int(s.get("ts", 0))
            if ts <= 0:
                if anchor is None or "seq" not in s:
                    dropped += 1
                    dropped_faults += len(s.get("faults") or [])
                    ch = s.get("changes")
                    dropped_changes += len(ch) if isinstance(ch, list) else 0
                    continue
                ts = int(anchor["ts"]) - (int(anchor["seq"]) - int(s["seq"]))
            tags = f"pack_id={esc_tag(pack_id)},ts_synced={'true' if s.get('ts_synced') else 'false'}"
            fields = []
            vals = {}                  # the same values, for the live push
            for f in UINT_FIELDS:
                if f in s: vals[f] = int(s[f]); fields.append(f"{f}={vals[f]}u")
            for f in FLOAT_FIELDS:
                if f in s: vals[f] = float(s[f]); fields.append(f"{f}={vals[f]}")
            for f in INT_FIELDS:
                if f in s: vals[f] = int(s[f]); fields.append(f"{f}={vals[f]}i")
            if fields:
                lines.append(f"telemetry,{tags} {','.join(fields)} {ts}")
                live["samples"].append({"ts": ts, "ts_synced": bool(s.get("ts_synced")), **vals})

            # Interval summary faults (Phase L3): one point each, dated at the
            # sample's (anchored) ts minus its age. Two of the same code in
            # the same second share a point -- fault_count above has them all.
            for flt in s.get("faults") or []:
                try:
                    code, age = int(flt["code"]), int(flt["age_s"])
                except (KeyError, TypeError, ValueError):
                    print(f"WARN: {pack_id}: malformed fault entry {flt!r}")
                    continue
                if not (0 <= code <= 0xFF) or age < 0:
                    print(f"WARN: {pack_id}: fault out of range {flt!r}")
                    continue
                ftags = (f"pack_id={esc_tag(pack_id)},src={fault_source(code)},"
                         f"code=0x{code:02X}")
                lines.append(f"pack_fault,{ftags} n=1u {ts - age}")
                live["faults"].append({"t": ts - age, "src": fault_source(code),
                                       "code": f"0x{code:02X}"})

            # State / output changes since the sample before: one point each,
            # to the ms, at the sample's (anchored) ts minus its age.
            changes = s.get("changes")
            if changes is not None and not isinstance(changes, list):
                print(f"WARN: {pack_id}: changes is not a list: {str(changes)[:80]!r}")
                changes = None
            for c in changes or []:
                ce = change_entry(pack_id, c, ts)
                if ce is None:
                    continue
                t_ms, field, value = ce
                change_lines.append(f"pack_change,pack_id={esc_tag(pack_id)},field={field} "
                                    f"value={value}u {t_ms}")
                live["changes"].append({"t": t_ms / 1000, "field": field, "value": value})
        if dropped:
            print(f"WARN: {pack_id}: dropped {dropped} unsynced samples "
                  f"({dropped_faults} faults, {dropped_changes} changes) "
                  f"(no synced anchor in batch)")

    elif suffix == "status":
        tags = f"pack_id={esc_tag(pack_id)}"
        ts = int(time.time())
        if "ack" in event:
            ack = event["ack"]
            atags = f"{tags},status={esc_tag(str(ack.get('status','?')))}"
            af = []
            if "request_id" in ack: af.append(f"request_id={int(ack['request_id'])}u")
            if ack.get("result"):   af.append(f'result="{esc_fstr(str(ack["result"]))}"')
            if af: lines.append(f"pack_command_ack,{atags} {','.join(af)} {ts}")
        elif "online" in event:
            sf = [f"online={'true' if event['online'] else 'false'}"]
            # reset / hang: why this SI boot began, and what had stopped
            # before a hang-watchdog reset (firmware WATCHDOG_DESIGN.md)
            for k in ("fw_version","ip","reset","hang"):
                if event.get(k): sf.append(f'{k}="{esc_fstr(str(event[k]))}"')
            for k in ("uptime_s","si_state"):
                if k in event: sf.append(f"{k}={int(event[k])}u")
            lines.append(f"pack_status,{tags} {','.join(sf)} {ts}")
        elif "bms_diag" in event:
            line = bms_diag_line(pack_id, event["bms_diag"], ts)
            if line:
                lines.append(line)

    # A 4xx is a payload / schema / retention rejection: swallowed, the ERROR
    # line the record (influx_write), and the other write still goes -- the
    # samples and their changes stand or fall on their own. A 5xx on either
    # is raised and replays the whole upload: re-writing the same points is
    # harmless. The live push carries what was written.
    samples_rejected = influx_write(WRITE_URL, lines) if lines else None
    changes_rejected = influx_write(WRITE_URL_MS, change_lines) if change_lines else None
    if changes_rejected:
        live["changes"] = []
    if not samples_rejected and live["samples"]:
        publish_live(live)
    return samples_rejected or changes_rejected or \
        {"statusCode": 200, "body": f"{len(lines) + len(change_lines)} lines"}


# ---- live push (dashboard "H"): internal viewers get each upload in seconds --
# After the InfluxDB write -- never before, never instead -- the upload's
# samples (as written: anchored ts, known fields, typed) and faults go to the
# AppSync Events channel /packs/<pack_id> of the `helt-live` Event API, which
# only internal users may subscribe to (its onSubscribe handler checks the '*'
# ALL row in helt_entitlements). Best-effort: a short timeout, every failure
# logged as a WARN and swallowed, so the write and the Lambda's result never
# depend on it (a lost push costs the viewer nothing: the dashboard re-reads
# the API on reconnect and falls back to polling). Signed with the function
# role's credentials (appsync:EventPublish on the `packs` namespace).
EVENTS_HOST = os.environ.get("EVENTS_HOST", "")
EVENTS_TIMEOUT_S = 2.0
# a channel segment: 1-50 alphanumerics and dashes, not starting/ending with one
CHANNEL_SEG = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?$")
_events_conn = None            # kept across warm invocations: no TLS handshake each time


def sigv4(method, host, path, query, headers, body, region, service, key_id, secret, token, now):
    """AWS Signature V4: `headers` plus host, x-amz-date, the session token
    (if any) and authorization. `query` is the canonical query string."""
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    h.update({"host": host, "x-amz-date": amz_date})
    if token:
        h["x-amz-security-token"] = token
    signed = ";".join(sorted(h))
    canonical = "\n".join([method, path, query,
                           "".join(f"{k}:{h[k]}\n" for k in sorted(h)),
                           signed, hashlib.sha256(body).hexdigest()])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical.encode()).hexdigest()])
    k = ("AWS4" + secret).encode()
    for part in (day, region, service, "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    h["authorization"] = (f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, "
                          f"SignedHeaders={signed}, Signature={sig}")
    return h


def publish_live(upload):
    """POST one upload to /packs/<pack_id>. Never raises."""
    global _events_conn
    pack_id = upload["pack_id"]
    if not EVENTS_HOST or not CHANNEL_SEG.match(pack_id):
        return
    t0 = time.monotonic()
    try:
        body = json.dumps({"channel": f"/packs/{pack_id}",
                           "events": [json.dumps(upload, separators=(",", ":"))]},
                          separators=(",", ":")).encode()
        for attempt in (1, 2):
            reused = _events_conn is not None
            try:
                if _events_conn is None:
                    _events_conn = http.client.HTTPSConnection(EVENTS_HOST, timeout=EVENTS_TIMEOUT_S)
                headers = sigv4("POST", EVENTS_HOST, "/event", "",
                                {"content-type": "application/json"}, body,
                                os.environ.get("AWS_REGION", "us-east-1"), "appsync",
                                os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"],
                                os.environ.get("AWS_SESSION_TOKEN"),
                                datetime.datetime.now(datetime.timezone.utc))
                _events_conn.request("POST", "/event", body=body, headers=headers)
                r = _events_conn.getresponse()
                ans = r.read()
                break
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
                # the kept connection was closed by the far end while idle:
                # once, on a fresh one, if there is time
                _events_conn = None
                if attempt == 2 or not reused or time.monotonic() - t0 > EVENTS_TIMEOUT_S / 2:
                    raise
        if r.status != 200 or json.loads(ans or b"{}").get("failed"):
            print(f"WARN: live push {pack_id}: HTTP {r.status} {ans[:200]!r}")
    except Exception as e:
        _events_conn = None
        print(f"WARN: live push {pack_id}: {type(e).__name__}: {e} "
              f"({(time.monotonic() - t0) * 1000:.0f} ms)")

def esc_tag(s):  return s.replace(" ","\\ ").replace(",","\\,").replace("=","\\=")
# Backslash first, then the quote: the other order doubles the backslash it
# just added in front of a quote and breaks the line.
def esc_fstr(s): return s.replace("\\","\\\\").replace('"','\\"')
