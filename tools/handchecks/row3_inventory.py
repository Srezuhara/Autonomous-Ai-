"""
Hand-check of row 3 (multi-entity inventory) — using the API as a user would.

Four CRUDs in a row is not what this row is for. The row exists to test
whether the entities are RELATED: whether a StockMovement actually moves
stock, whether the per-warehouse level reflects it, whether the low-stock
report answers from the data rather than from a constant, and whether a
foreign key to something that does not exist is refused.

    create   -> Supplier, Warehouse, Product, in dependency order
    relate   -> a StockMovement referencing real ids is accepted
    move     -> the warehouse stock level CHANGES by what was moved,
                read before and after
    report   -> low-stock lists a product pushed under its threshold,
                and does NOT list one left above it
    refuse   -> a movement naming a product that does not exist is refused
    restart  -> everything written is still there

Payloads are built from the build's own OpenAPI schema rather than guessed,
because the field names are the build's to choose — and a renamed field is
then a named finding instead of a wall of 422s.

    venv/Scripts/python.exe tools/handchecks/row3_inventory.py <build-dir>

The database is removed before the server starts, so the run begins from the
state a user who just downloaded the ZIP would have.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools import sandbox  # noqa: E402

_DEFAULT = r"C:\programes\comppython\Aiautonomous\generated_projects"
PROJECT = Path(sys.argv[1] if len(sys.argv) > 1 else _DEFAULT)
PYTHON = sys.executable
_PREFERRED_PORT = 8755

def _free_port(preferred):
    """A port nothing is listening on, `preferred` if it is free.

    A hand-check that binds a FIXED port silently talks to whatever is
    already there. A leftover uvicorn from an earlier run answered this
    script's requests once, and the result was a full 13/22 verdict —
    declared routes, ids, findings and all — about a DIFFERENT build. The
    run looked completely normal. Nothing in the output said the server it
    questioned was not the server it started.
    """
    import socket
    for port in [preferred] + list(range(preferred + 100, preferred + 140)):
        with socket.socket() as s:
            s.settimeout(0.4)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise SystemExit("no free port for the hand-check server")


PORT = _free_port(_PREFERRED_PORT)
BASE = f"http://127.0.0.1:{PORT}"

results = []


def check(name, ok, detail=""):
    results.append((ok, name, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}]  {name}" + (f"  {detail}" if detail else ""))


def call(method, path, payload=None, _followed=False):
    """A 307/308 is followed once with the same method and body, as `fetch`
    does; urllib refuses to (row 1, 2026-09-27)."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(raw) if raw else None
            except json.JSONDecodeError:
                return response.status, raw
    except urllib.error.HTTPError as e:
        # Reading the body of an error response can itself fail — and when it
        # did, the HTTPError escaped this function and killed the run. A 500
        # from the app under test must be a FINDING, not the end of the
        # hand-check ([[a-harness-failure-is-not-a-verdict]]).
        location = e.headers.get("Location") if e.code in (307, 308) else None
        if location and not _followed:
            target = urllib.parse.urlsplit(location)
            return call(method, target.path + (f"?{target.query}" if target.query else ""),
                        payload, _followed=True)
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            return e.code, f"<unreadable {e.code} body>"
        try:
            return e.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return e.code, raw
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def join(collection, suffix):
    """`/suppliers/` + `1` -> `/suppliers/1`, without doubling the slash.

    The declared path is used VERBATIM everywhere else: stripping a trailing
    slash turns a POST into a 307 redirect that urllib does not replay with
    its body, which reads as the app refusing a perfectly good payload.
    """
    return collection.rstrip("/") + "/" + str(suffix).lstrip("/")


def entry_point():
    for candidate in ("backend.main:app", "main:app", "app.main:app",
                      "backend.app:app", "api.main:app"):
        module = candidate.split(":")[0].replace(".", "/") + ".py"
        if (PROJECT / module).is_file():
            return candidate
    return "main:app"


def start():
    # A scrubbed environment (no operator keys), output to a log file, and the
    # process tree killed at exit even if this script raises.
    return sandbox.host_process(
        [PYTHON, "-m", "uvicorn", TARGET, "--port", str(PORT),
         "--host", "127.0.0.1"],
        cwd=PROJECT, env_extra={"PYTHONPATH": str(PROJECT)})


def stop(p):
    p.close()


def rows_of(body):
    if isinstance(body, list):
        return [r for r in body if isinstance(r, dict)]
    if isinstance(body, dict):
        for key in ("items", "results", "data", "products", "movements",
                    "suppliers", "warehouses"):
            if isinstance(body.get(key), list):
                return [r for r in body[key] if isinstance(r, dict)]
    return []


# ── 1. Boot ──────────────────────────────────────────────────────────────────
print("\n[1] uvicorn — the app boots on a clean database")
for stale in list(PROJECT.rglob("*.db")) + list(PROJECT.rglob("*.sqlite3")):
    try:
        stale.unlink()
    except Exception:
        pass

TARGET = entry_point()
proc = start()
started = False
for _ in range(60):
    time.sleep(1)
    status, _b = call("GET", "/openapi.json")
    if status:
        started = True
        break
    if proc.poll() is not None:
        break

if not started:
    out = proc.output()
    check(f"the server starts ({TARGET})", False, out[-900:])
    print(f"\n0/{len(results)} hand-checks passed")
    sys.exit(1)
check(f"the server starts ({TARGET})", True, f"port {PORT}")
# The app that answers must be the app this script launched. Comparing the
# process we started against the one on the socket is the only thing that
# distinguishes "the build has these routes" from "something else does".
if proc.poll() is not None:
    out = proc.output()
    check("the server this script started is the one answering", False,
          f"our uvicorn exited with {proc.returncode}: {out[-600:]}")
    print(f"\n0/{len(results)} hand-checks passed")
    sys.exit(1)


status, schema = call("GET", "/openapi.json")
schema = schema if isinstance(schema, dict) else {}
paths = schema.get("paths", {})
print(f"      declared routes: {sorted(paths)}")


# ── 2. Locate the four entities ──────────────────────────────────────────────
print("\n[2] the four entities the request named")

ENTITIES = {
    "supplier":  ("supplier", "suppliers"),
    "warehouse": ("warehouse", "warehouses"),
    "product":   ("product", "products"),
    "movement":  ("stockmovement", "stock_movement", "stock-movement",
                  "movement", "movements", "stock"),
}
COLLECTION = {}
for name, words in ENTITIES.items():
    best = ""
    for p, ops in paths.items():
        if "{" in p or "post" not in ops or "get" not in ops:
            continue
        flat = p.lower().replace("-", "").replace("_", "")
        if any(w.replace("-", "").replace("_", "") in flat for w in words):
            if not best or len(p) < len(best):
                best = p
    # Verbatim: see join(). A stripped trailing slash becomes a 307.
    COLLECTION[name] = best
    check(f"the API declares a {name} collection (GET + POST)",
          bool(best), best or f"nothing matching {words}")


def deref(node):
    """Resolve a single $ref one level, which is all FastAPI emits here."""
    if isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"].split("/")[-1]
        return schema.get("components", {}).get("schemas", {}).get(ref, {})
    return node if isinstance(node, dict) else {}


def body_schema(path):
    ops = paths.get(path, {}) or paths.get(path + "/", {})
    post = ops.get("post", {})
    content = (post.get("requestBody", {}) or {}).get("content", {})
    return deref((content.get("application/json", {}) or {}).get("schema", {}))


def sample(prop, name):
    """A value of the right kind for one property."""
    prop = deref(prop)
    kind = prop.get("type")
    if "enum" in prop and prop["enum"]:
        return prop["enum"][0]
    if kind in ("integer", "number"):
        return 1 if kind == "integer" else 1.0
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return {}
    if "anyOf" in prop or "oneOf" in prop:
        for alt in prop.get("anyOf", prop.get("oneOf", [])):
            alt = deref(alt)
            if alt.get("type") and alt.get("type") != "null":
                return sample(alt, name)
    fmt = prop.get("format", "")
    if fmt == "date-time":
        return "2026-01-01T00:00:00"
    if fmt == "date":
        return "2026-01-01"
    return f"hc-{name}"


def payload_for(path, overrides=None):
    """A minimal valid body, built from the build's OWN declared schema."""
    s = body_schema(path)
    props = s.get("properties", {}) or {}
    required = s.get("required", list(props))
    out = {}
    for name in props:
        if name in ("id",) or name.endswith("_at"):
            continue
        if name in required or len(props) <= 8:
            out[name] = sample(props[name], name)
    out.update(overrides or {})
    return out


def create(name, overrides=None, label=""):
    path = COLLECTION.get(name)
    if not path:
        return None, None
    body = payload_for(path, overrides)
    status, created = call("POST", path, body)
    ok = status in (200, 201) and isinstance(created, dict)
    check(f"POST {path} creates a {name}{label}", ok,
          f"{status} sent={json.dumps(body)[:150]} got={str(created)[:150]}")
    return (created.get("id") if ok else None), created


# ── 3. Create them in dependency order ───────────────────────────────────────
print("\n[3] create Supplier -> Warehouse -> Product, in dependency order")
supplier_id, _supplier = create("supplier")
warehouse_id, _warehouse = create("warehouse")

# A product usually points at a supplier, and may point at a warehouse. Fill
# whichever foreign keys its own schema declares.
prod_over = {}
prod_props = (body_schema(COLLECTION.get("product", "")) or {}).get("properties", {})
for key in prod_props:
    low = key.lower()
    if "supplier" in low and supplier_id is not None:
        prod_over[key] = supplier_id
    if "warehouse" in low and warehouse_id is not None:
        prod_over[key] = warehouse_id
    if low in ("quantity", "stock", "stock_level", "on_hand", "qty"):
        prod_over[key] = 10
    if "threshold" in low or "reorder" in low or "minimum" in low or low == "min_stock":
        prod_over[key] = 5
product_id, product = create("product", prod_over)

for name, ident in (("supplier", supplier_id), ("warehouse", warehouse_id),
                    ("product", product_id)):
    check(f"...the {name} came back with an id", ident is not None)

# Each one is readable again on a separate request.
for name, ident in (("supplier", supplier_id), ("warehouse", warehouse_id),
                    ("product", product_id)):
    if ident is None or not COLLECTION.get(name):
        continue
    status, got = call("GET", join(COLLECTION[name], ident))
    check(f"the {name} is readable by id on a SEPARATE request",
          status == 200 and isinstance(got, dict), str(status))


def stock_level():
    """The stock this build reports for our product, by whatever route it
    offers. Returns `(value, where)` or `(None, tried)`."""
    tried = []
    candidates = []
    if COLLECTION.get("warehouse") and warehouse_id is not None:
        wh = COLLECTION['warehouse']
        candidates += [join(wh, f"{warehouse_id}/stock"),
                       join(wh, f"{warehouse_id}/products"),
                       join(wh, f"{warehouse_id}/stock_levels"),
                       join(wh, f"{warehouse_id}/stock-levels"),
                       join(wh, warehouse_id)]
    for p in paths:
        low = p.lower()
        if "stock" in low and "{" not in low and "movement" not in low:
            candidates.append(p)
        # `/stock/{warehouse_id}`: a per-warehouse stock query outside the
        # warehouse collection (`7f65f1b2`'s shape), never tried before.
        params = re.findall(r"\{([^}]+)\}", p)
        if "stock" in low and "movement" not in low and len(params) == 1:
            ident = (warehouse_id if "warehouse" in params[0].lower()
                     else product_id if "product" in params[0].lower() else None)
            if ident is not None:
                candidates.append(p.replace("{" + params[0] + "}", str(ident)))
    if COLLECTION.get("product") and product_id is not None:
        candidates.append(join(COLLECTION['product'], product_id))
    for path in candidates:
        tried.append(path)
        status, body = call("GET", path)
        if status != 200:
            continue
        pool = rows_of(body) or ([body] if isinstance(body, dict) else [])
        for row in pool:
            if product_id is not None and row.get("id") not in (product_id, None):
                if not any(v == product_id for k, v in row.items()
                           if "product" in k.lower()):
                    continue
            for key, value in row.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    if key.lower() in ("quantity", "stock", "stock_level", "qty",
                                       "on_hand", "available", "level", "amount"):
                        return value, path
    return None, tried


# ── 4. A movement actually moves stock ───────────────────────────────────────
print("\n[4] a StockMovement CHANGES the level, read before and after")
before, where = stock_level()
check("the stock level for the product is readable", before is not None,
      f"from {where}" if before is not None else f"tried {where}")

move_over = {}
move_props = (body_schema(COLLECTION.get("movement", "")) or {}).get("properties", {})
for key in move_props:
    low = key.lower()
    if "product" in low:
        move_over[key] = product_id
    elif "warehouse" in low:
        move_over[key] = warehouse_id
    elif "supplier" in low:
        move_over[key] = supplier_id
    elif low in ("quantity", "qty", "amount", "change", "delta"):
        move_over[key] = 7
    elif "type" in low or "direction" in low or "kind" in low:
        prop = deref(move_props[key])
        if prop.get("enum"):
            move_over[key] = prop["enum"][0]
        else:
            move_over[key] = "IN"
movement_id, _movement = create("movement", move_over, " referencing real ids")

after, where_after = stock_level()
check("the stock level is readable again after the movement",
      after is not None, f"from {where_after}")
if before is not None and after is not None:
    check("...and the movement CHANGED it — the entities are related",
          after != before,
          f"{before} -> {after} (a movement that changes nothing means the "
          f"entities are four independent tables)")

# ── 5. The low-stock report answers from the data ────────────────────────────
print("\n[5] low-stock reports what is actually low")
# `/stock/low` is a low-stock report too: matching only `low[-_]?stock` read
# `7f65f1b2`'s declared report as "no report" (2026-09-28).
low_paths = [p for p in paths
             if re.search(r"low[-_]?stock|stock[-_/]low|reorder|below", p, re.I)
             and "{" not in p]
check("the API declares a low-stock report", bool(low_paths), str(low_paths))

if low_paths:
    report = low_paths[0]
    status, body = call("GET", report)
    # A 422 here is usually a sibling `/stock/{warehouse_id}` declared FIRST,
    # parsing "low" as an id: the report exists and cannot be reached.
    stem = report.rsplit("/", 1)[0]
    shadow = [p for p in paths if re.fullmatch(re.escape(stem) + r"/\{[^}/]+\}", p)]
    check(f"GET {report} answers 200", status == 200,
          f"{status}" + (f" (shadowed by {shadow[0]}?)" if status == 422 and shadow else ""))
    listed_before = {r.get("id") for r in rows_of(body)} | {
        v for r in rows_of(body) for k, v in r.items() if "product" in k.lower()}
    # An error body lists nothing, so "not listed" passed against a 422
    # (`7f65f1b2`, 2026-09-28): an unreachable report is not judged, and not
    # judged is not a pass.
    report_ok = status == 200
    check("...and our product, stocked above its threshold, is NOT listed",
          report_ok and product_id is not None and product_id not in listed_before,
          f"listed {sorted(x for x in listed_before if x is not None)}" if report_ok
          else "not judged: the report did not answer 200")

    # Push it under the threshold and ask again.
    out_over = dict(move_over)
    # With a direction field the amount is positive: `-20` plus type "out" is
    # a double negative that ADDS 20 in any app that subtracts an OUT amount
    # (a correct control went 7 -> 27, 2026-09-28). Only a signed-delta
    # schema, with no direction field, gets the negative number.
    directed = any(w in k.lower() for k in move_props
                   for w in ("type", "direction", "kind"))
    for key in move_props:
        low = key.lower()
        if low in ("quantity", "qty", "amount", "change", "delta"):
            out_over[key] = 20 if directed else -20
        if "type" in low or "direction" in low or "kind" in low:
            prop = deref(move_props[key])
            enum = prop.get("enum") or []
            out_over[key] = next((e for e in enum
                                  if str(e).lower() in ("out", "outbound",
                                                        "removal", "sale")),
                                 enum[0] if enum else "OUT")
            if len(enum) > 1 and out_over[key] == enum[0]:
                out_over[key] = enum[1]
    path = COLLECTION.get("movement")
    if path:
        status, _ = call("POST", path, {**payload_for(path), **out_over})
        drained, _w = stock_level()
        check("a large outbound movement is accepted", status in (200, 201, 400, 422),
              str(status))
        status, body2 = call("GET", report)
        listed_after = {r.get("id") for r in rows_of(body2)} | {
            v for r in rows_of(body2) for k, v in r.items()
            if "product" in k.lower()}
        moved = (drained is not None and before is not None and drained < before)
        check("...and after draining the stock the report CHANGES",
              report_ok and status == 200 and product_id is not None
              and ((product_id in listed_after) or (listed_after != listed_before)),
              f"before {sorted(x for x in listed_before if x is not None)} "
              f"after {sorted(x for x in listed_after if x is not None)}; "
              f"level {before} -> {drained}"
              + ("" if moved else " (the outbound move did not reduce stock)"))

# ── 6. A dangling foreign key is refused ─────────────────────────────────────
print("\n[6] a movement naming a product that does not exist is refused")
path = COLLECTION.get("movement")
if path:
    bogus = dict(move_over)
    for key in move_props:
        if "product" in key.lower():
            bogus[key] = 987654
    status, body = call("POST", path, {**payload_for(path), **bogus})
    check("a StockMovement for a non-existent product is refused",
          status in (400, 404, 409, 422),
          f"{status} — accepting it means the foreign key is decoration")

# ── 7. Survives a restart ────────────────────────────────────────────────────
print("\n[7] the database is a database, not a dictionary")
stop(proc)
proc = start()
back = False
for _ in range(60):
    time.sleep(1)
    status, _b = call("GET", COLLECTION.get("product") or "/openapi.json")
    if status:
        back = True
        break
    if proc.poll() is not None:
        break
check("the server starts again on the same database", back)
if back and COLLECTION.get("product") and product_id is not None:
    status, body = call("GET", join(COLLECTION['product'], product_id))
    check("...and the product written before the restart is still there",
          status == 200, str(status))

stop(proc)

bad = [r for r in results if not r[0]]
print(f"\n{len(results) - len(bad)}/{len(results)} hand-checks passed")
for ok, name, detail in results:
    if not ok:
        print(f"  FAILED: {name}  {detail}")
sys.exit(1 if bad else 0)
