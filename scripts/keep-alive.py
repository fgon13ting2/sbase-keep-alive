#!/usr/bin/env python3
"""
Supabase Keep-Alive Script (support custom schema)
Bisa jalan di: GitHub Actions, cron lokal, Hermes

Config via environment variables:
  SUPABASE_URL_1, SUPABASE_KEY_1, SUPABASE_NAME_1
  SUPABASE_SCHEMA_1, SUPABASE_TABLE_1, SUPABASE_COLUMN_1  (optional override per project)
  SUPABASE_URL_2, SUPABASE_KEY_2, SUPABASE_NAME_2
  ...dst (sampai 99; nomor bolong tetap aman terbaca)

  KEEP_ALIVE_SCHEMA  (default: public — set ke "app" untuk custom schema)
  KEEP_ALIVE_TABLE   (default: keep-alive)
  KEEP_ALIVE_COLUMN  (default: name)

  DISCORD_WEBHOOK          (optional: Discord webhook URL)
  DISCORD_WEBHOOK_TH_1     (optional: thread_id untuk project 1, dst.)
  DISCORD_THREAD_NAME      (optional: isi HANYA jika webhook adalah Forum channel
                            dan ingin membuat post baru saat TH_i kosong)
  DISCORD_PING_ALL         (optional: "true" untuk @everyone saat gagal)
  DISCORD_ONLY_ON_FAILURE  (optional: "true" untuk kirim notif hanya jika ada gagal)
"""
import os
import sys
import json
import urllib.request
import urllib.error
from datetime import datetime, timezone
from urllib.parse import quote

# Load .env untuk test lokal — env vars asli selalu menang (setdefault).
_script_dir = os.path.dirname(os.path.abspath(__file__))
for _dir in (os.getcwd(), _script_dir, os.path.dirname(_script_dir)):
    _p = os.path.join(_dir, ".env")
    if os.path.isfile(_p):
        with open(_p, encoding="utf-8") as _f:
            for _l in _f:
                _l = _l.strip()
                if _l and not _l.startswith("#") and "=" in _l:
                    _k, _v = _l.split("=", 1)
                    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
        break

DEFAULT_SCHEMA = os.environ.get("KEEP_ALIVE_SCHEMA", "public").strip() or "public"
DEFAULT_TABLE = os.environ.get("KEEP_ALIVE_TABLE", "keep-alive").strip() or "keep-alive"
DEFAULT_COLUMN = os.environ.get("KEEP_ALIVE_COLUMN", "name").strip() or "name"

DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
DISCORD_THREAD_NAME = os.environ.get("DISCORD_THREAD_NAME", "").strip()
DISCORD_PING_ALL = os.environ.get("DISCORD_PING_ALL", "").lower() == "true"
ONLY_ON_FAILURE = os.environ.get("DISCORD_ONLY_ON_FAILURE", "false").lower() == "true"


def get_projects():
    projects = []
    for i in range(1, 100):
        url = os.environ.get(f"SUPABASE_URL_{i}", "").strip()
        key = os.environ.get(f"SUPABASE_KEY_{i}", "").strip()
        if not url or not key:
            continue
        projects.append({
            "index": i,
            "name": os.environ.get(f"SUPABASE_NAME_{i}", f"project-{i}").strip(),
            "url": url.rstrip("/"),
            "key": key,
            "schema": os.environ.get(f"SUPABASE_SCHEMA_{i}", DEFAULT_SCHEMA).strip() or "public",
            "table": os.environ.get(f"SUPABASE_TABLE_{i}", DEFAULT_TABLE).strip() or "keep-alive",
            "column": os.environ.get(f"SUPABASE_COLUMN_{i}", DEFAULT_COLUMN).strip() or "name",
        })
    return projects


def build_headers(key, schema, for_write=False):
    headers = {
        "apikey": key,
        "Accept-Profile": schema,
    }
    # API key baru (sb_publishable_ / sb_secret_) berbentuk opaque string, bukan Bearer JWT.
    if not key.startswith(("sb_publishable_", "sb_secret_")):
        headers["Authorization"] = f"Bearer {key}"
    if for_write:
        headers["Content-Type"] = "application/json"
        headers["Content-Profile"] = schema
    return headers


def format_http_error(err, key, schema):
    detail = err.read(4096).decode("utf-8", errors="replace").replace(key, "[REDACTED]")
    hint = ""
    if err.code == 406 and "PGRST106" in detail:
        hint = f" | Cek Dashboard → Data API → Exposed schemas (tambahkan '{schema}')"
    elif err.code in (401, 403) and ("42501" in detail or "permission denied" in detail.lower()):
        hint = " | Cek GRANT schema/tabel atau gunakan sb_secret_ / service_role key"
    base = f"{err}: {detail}" if detail else str(err)
    return base + hint


def ping_project(project):
    schema = project["schema"]
    table = project["table"]
    column = project["column"]
    table_q = quote(table, safe="")
    col_q = quote(column, safe="")

    rest_url = f"{project['url']}/rest/v1/{table_q}?select=id,{col_q}&limit=1"
    read_headers = build_headers(project["key"], schema, for_write=False)
    req = urllib.request.Request(rest_url, headers=read_headers)

    base_info = {
        "index": project["index"],
        "project": project["name"],
        "schema": schema,
        "table": table,
        "column": column,
    }

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 540:
            return {
                **base_info,
                "status": "paused",
                "message": "PROJECT PAUSED — buka Supabase Dashboard → Resume project!",
                "code": e.code,
            }
        return {
            **base_info,
            "status": "error",
            "message": format_http_error(e, project["key"], schema),
            "code": e.code,
        }
    except Exception as e:
        return {
            **base_info,
            "status": "error",
            "message": str(e).replace(project["key"], "[REDACTED]"),
            "code": 0,
        }

    # Best-effort WRITE setelah SELECT agar aktivitas tercatat lebih jelas.
    # Jika tulis ditolak (RLS/GRANT read-only), status tetap OK tapi alasannya dicatat.
    wrote = "no"
    write_note = ""
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        write_headers = build_headers(project["key"], schema, for_write=True)
        row_id = None
        if data and isinstance(data[0], dict):
            row_id = data[0].get("id")

        if row_id is None and not data:
            body = json.dumps({column: f"keep-alive {stamp}"}).encode("utf-8")
            req_ins = urllib.request.Request(
                f"{project['url']}/rest/v1/{table_q}",
                data=body,
                method="POST",
                headers={**write_headers, "Prefer": "return=representation"},
            )
            with urllib.request.urlopen(req_ins, timeout=15) as resp_ins:
                ins = json.loads(resp_ins.read())
                wrote = "insert"
                if ins and isinstance(ins, list) and isinstance(ins[0], dict):
                    row_id = ins[0].get("id")

        if row_id is not None:
            row_id_q = quote(str(row_id), safe="")
            body = json.dumps({column: f"keep-alive {stamp}"}).encode("utf-8")
            req_up = urllib.request.Request(
                f"{project['url']}/rest/v1/{table_q}?id=eq.{row_id_q}",
                data=body,
                method="PATCH",
                headers={**write_headers, "Prefer": "return=minimal"},
            )
            with urllib.request.urlopen(req_up, timeout=15):
                wrote = "insert+update" if wrote == "insert" else "update"
    except urllib.error.HTTPError as e:
        write_note = f"HTTP {e.code}"
    except Exception as e:
        write_note = str(e).replace(project["key"], "[REDACTED]")[:80]

    return {
        **base_info,
        "status": "ok",
        "rows": len(data),
        "code": 200,
        "wrote": wrote,
        "write_note": write_note,
    }


def send_discord_webhook(webhook_url, target_label, results, failed, ping_all, thread_name=None):
    total = len(results)
    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_display = now.strftime("%Y-%m-%d %H:%M:%S UTC")

    if failed == 0:
        color = 0x00FF00
        title = f":white_check_mark: Supabase Keep-Alive — All {total} OK  ({target_label})"
    else:
        paused = [r["project"] for r in results if r["status"] == "paused"]
        color = 0xFF0000
        if paused:
            title = f":red_circle: SUPERGENTING — PROJECT PAUSED: {', '.join(paused)}  ({target_label})"
        else:
            title = f":warning: Supabase Keep-Alive — {failed}/{total} FAILED  ({target_label})"

    fields = []
    for r in results:
        icon = ":white_check_mark:" if r["status"] == "ok" else (
            ":red_circle:" if r["status"] == "paused" else ":x:")
        target = f"{r['schema']}.{r['table']}"
        value = f"Target: `{target}` | Status: `{r['status'].upper()}` | Code: `{r['code']}`"
        if r["status"] == "ok":
            w = r.get("wrote", "no")
            if w != "no":
                value += f" | Write: `{w}`"
            else:
                note = f" — {r['write_note']}" if r.get("write_note") else ""
                value += f" | Write: `no (baca saja{note})`"
        else:
            value += f"\n```{r['message'][:256]}```"
        fields.append({"name": f"{icon} {r['project']}", "value": value, "inline": False})

    targets = {(r["schema"], r["table"], r["column"]) for r in results}
    if len(targets) == 1:
        sch, tbl, col = next(iter(targets))
        footer_text = f"Schema: {sch} | Table: {tbl} | Column: {col} | {now_display}"
    else:
        footer_text = f"Multi-target ({len(targets)}) | {now_display}"

    payload = {
        "embeds": [{
            "title": title,
            "color": color,
            "timestamp": now_iso,
            "fields": fields,
            "footer": {"text": footer_text},
        }]
    }

    if thread_name:
        payload["thread_name"] = thread_name
    if failed > 0 and ping_all:
        payload["content"] = "@everyone"

    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "SupabaseKeepAlive/2.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"  Discord → {target_label} (HTTP {resp.status})")
    except Exception as e:
        print(f"  Discord → {target_label} FAILED: {e}")


def send_discord(results):
    if not DISCORD_WEBHOOK:
        return

    groups: dict[str, list] = {}
    for r in results:
        thread_id = os.environ.get(f"DISCORD_WEBHOOK_TH_{r['index']}", "").strip()
        group_key = thread_id if thread_id else "__default__"
        groups.setdefault(group_key, []).append(r)

    for group_key, group_results in groups.items():
        group_failed = sum(1 for r in group_results if r["status"] != "ok")
        if ONLY_ON_FAILURE and group_failed == 0:
            continue

        if group_key == "__default__":
            url = DISCORD_WEBHOOK
            thread_name = DISCORD_THREAD_NAME or None
            target_label = f"forum:{thread_name}" if thread_name else "default"
        else:
            sep = "&" if "?" in DISCORD_WEBHOOK else "?"
            url = f"{DISCORD_WEBHOOK}{sep}thread_id={quote(group_key, safe='')}"
            thread_name = None
            target_label = f"thread:{group_key}"

        send_discord_webhook(url, target_label, group_results, group_failed, DISCORD_PING_ALL, thread_name)


def main():
    projects = get_projects()
    if not projects:
        print("ERROR: No Supabase projects configured!", file=sys.stderr)
        print("Set SUPABASE_URL_1, SUPABASE_KEY_1 env vars.", file=sys.stderr)
        sys.exit(1)

    print(f"Pinging {len(projects)} Supabase project(s)...")
    print(f"Default target: {DEFAULT_SCHEMA}.{DEFAULT_TABLE} ({DEFAULT_COLUMN})")
    print("-" * 50)

    results = [ping_project(p) for p in projects]

    failed = 0
    for r in results:
        icon = "OK" if r["status"] == "ok" else ("PAUSED" if r["status"] == "paused" else "FAIL")
        target = f"{r['schema']}.{r['table']}"
        extra = ""
        if r["status"] == "ok":
            note = f", {r['write_note']}" if r.get("write_note") else ""
            extra = f" [write={r.get('wrote')}{note}]"
        print(f"  [{icon}] {r['project']} ({target}){extra}")
        if r["status"] in ("error", "paused"):
            print(f"         {r['message']}")
            failed += 1

    print("-" * 50)
    print(f"Done: {len(results) - failed}/{len(results)} success")

    send_discord(results)
    sys.exit(1 if failed > 0 else 0)


if __name__ == "__main__":
    main()
