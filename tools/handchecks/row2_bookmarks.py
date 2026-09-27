"""
Hand-check of row 2 (FastAPI + SQLite + a plain HTML/JS frontend) — using the
app as a user would.

`runtime_smoke` probes each declared route and reads the status code;
`static_smoke` loads the page. Neither asks the questions this row exists to
answer: does the CRUD persist, does tag filtering actually FILTER, and does
the shipped page talk to routes that exist?

    create  -> the response carries back what was sent, with an id
    list    -> the new bookmark is IN it
    get     -> by that id, same values
    update  -> the change is visible on a SEPARATE read
    filter  -> a tag NARROWS the list, and an absent tag returns nothing
    delete  -> gone from the list, and the get 404s
    page    -> every URL the JS fetches resolves to a declared route
    restart -> the data written before the restart is still there

The re-reads are the point: each assertion is made against a separate
request, so an endpoint that answers from memory without touching the
database fails here even though every status code is green.

The two failure modes this row is most likely to ship are drawn from
experience on rows 1 and 5:
  * a renamed or missing field (row 1 renamed `done` to `completed` and
    dropped `created_at`, and every status code stayed green);
  * a page that renders nothing until something is clicked, which a probe's
    own click hides — so the page's first-load markup is judged separately.

    venv/Scripts/python.exe tools/handchecks/row2_bookmarks.py <build-dir>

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
_PREFERRED_PORT = 8754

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
    """`(status, body)`. A transport failure is a status of 0, never a raise:
    a crashed request must be a finding, not the end of the run — including
    when reading the ERROR body itself fails, which killed an earlier run of
    the row 3 twin ([[a-harness-failure-is-not-a-verdict]]).

    A 307/308 is followed once with the same method and body, as `fetch`
    does; urllib refuses to (row 1, 2026-09-27)."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(raw) if raw else None
            except json.JSONDecodeError:
                return response.status, raw
    except urllib.error.HTTPError as e:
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


def entry_point():
    """`(module, app)` for uvicorn, discovered rather than assumed."""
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


# ── 1. The app really starts ─────────────────────────────────────────────────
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
    status, _body = call("GET", "/openapi.json")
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


# ── 2. Find the collection, rather than assuming what it is called ───────────
# The prompt says "bookmarks", but the build names its own routes. Reading the
# schema is how a client would find them, and it also means a rename shows up
# here as a named finding instead of as a wall of 404s.
status, schema = call("GET", "/openapi.json")
paths = sorted((schema or {}).get("paths", {})) if isinstance(schema, dict) else []
print(f"      declared routes: {paths}")

item_paths = [p for p in paths if re.search(r"\{[^}]+\}$", p)]
collections = [p for p in paths if p.rstrip("/") and not re.search(r"\{", p)]


def score(p):
    return ("bookmark" in p.lower(), len(p))


COLLECTION = ""
for candidate in sorted(collections, key=score, reverse=True):
    ops = (schema or {}).get("paths", {}).get(candidate, {})
    if "get" in ops and "post" in ops:
        # Verbatim. Stripping a trailing slash turns the POST into a 307
        # that urllib does not replay with its body, which reads as the app
        # refusing a perfectly good payload.
        COLLECTION = candidate
        break

check("the API declares a bookmarks collection with GET and POST",
      bool(COLLECTION), f"picked {COLLECTION!r} from {collections}")
if not COLLECTION:
    stop(proc)
    bad = [r for r in results if not r[0]]
    print(f"\n{len(results) - len(bad)}/{len(results)} hand-checks passed")
    sys.exit(1)

# The item path is the collection plus ONE parameter segment. Picking the
# first path that merely starts with the collection chose
# `/bookmarks/tag/{tag_name}` over `/bookmarks/{bookmark_id}`, because "t"
# sorts before "{" — and every PUT and DELETE then 405'd against the tag
# route, which reads exactly like an app that cannot update or delete.
_stem = COLLECTION.rstrip("/")
_one_segment = [p for p in item_paths
                if re.fullmatch(re.escape(_stem) + r"/\{[^}/]+\}", p)]
ITEM = (_one_segment or [p for p in item_paths if p.startswith(_stem)]
        or [_stem + "/{id}"])[0]
ITEM_TMPL = re.sub(r"\{[^}]+\}", "{}", ITEM)
print(f"      item route: {ITEM}")


def deref(node):
    if isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"].split("/")[-1]
        return (schema or {}).get("components", {}).get("schemas", {}).get(ref, {})
    return node if isinstance(node, dict) else {}


def create_schema():
    ops = (schema or {}).get("paths", {}).get(COLLECTION, {})
    content = ((ops.get("post", {}) or {}).get("requestBody", {}) or {}).get("content", {})
    return deref((content.get("application/json", {}) or {}).get("schema", {}))


def typed(field, value):
    """`value`, shaped the way THIS build declared the field.

    `tags` is the one that matters: sending "a,b" where the build declared
    `list[str]` is a 422 caused by the hand-check, not by the app, and it
    cascades into every later assertion looking like a broken CRUD.
    """
    prop = deref((create_schema().get("properties", {}) or {}).get(field, {}))
    kinds = [prop.get("type")] + [deref(a).get("type")
                                  for a in prop.get("anyOf", prop.get("oneOf", []))]
    if "array" in kinds:
        return [v.strip() for v in value.split(",")] if isinstance(value, str) else value
    return value

# ── 3. A whole CRUD lifecycle, asserted on content ───────────────────────────
print("\n[3] create -> list -> get -> update -> delete, re-read every time")

NEW = {"url": "https://example.com/one", "title": "Example One",
       "tags": typed("tags", "reference,example")}
status, created = call("POST", COLLECTION, NEW)
check(f"POST {COLLECTION} accepts a new bookmark", status in (200, 201),
      f"{status} {str(created)[:160]}")
check("...and answers with the title that was sent",
      isinstance(created, dict) and created.get("title") == "Example One",
      str(created)[:200])
bid = (created or {}).get("id") if isinstance(created, dict) else None
check("...and gives it an id", bid is not None, str(created)[:200])

status, listed = call("GET", COLLECTION)
rows = listed if isinstance(listed, list) else (listed or {}).get("items") \
    if isinstance(listed, dict) else []
rows = rows if isinstance(rows, list) else []
check(f"GET {COLLECTION} answers with a list", status == 200 and isinstance(rows, list),
      f"{status} {str(listed)[:160]}")
check("...and the bookmark just created is IN it",
      bid in [r.get("id") for r in rows if isinstance(r, dict)],
      f"id {bid} among {[r.get('id') for r in rows if isinstance(r, dict)]}")

status, fetched = call("GET", ITEM_TMPL.format(bid))
check("GET one by id answers", status == 200, str(status))
check("...with the same url it was created with",
      isinstance(fetched, dict) and fetched.get("url") == NEW["url"],
      str(fetched)[:200])

# ── 4. The entity the request ASKED for ──────────────────────────────────────
# Row 1 shipped `completed` where the prompt said `done`, and no `created_at`
# at all. Every status code stayed green and `feature_coverage` verified it.
print("\n[4] the fields the prompt named, by the names it used")
fields = set(created or {}) if isinstance(created, dict) else set()
for wanted in ("id", "url", "title", "tags", "created_at"):
    check(f"the Bookmark the request asked for has `{wanted}`",
          wanted in fields, f"it has {sorted(fields)}")

# ── 5. Update persists ───────────────────────────────────────────────────────
print("\n[5] an update is written down, not just echoed back")
changed = dict(fetched or NEW)
changed["title"] = "Example One (edited)"
changed.pop("id", None)
changed.pop("created_at", None)
status, _updated = call("PUT", ITEM_TMPL.format(bid), changed)
if status in (404, 405):
    status, _updated = call("PATCH", ITEM_TMPL.format(bid), {"title": changed["title"]})
check("an update is accepted", status in (200, 204), str(status))
status, refetched = call("GET", ITEM_TMPL.format(bid))
check("...and the new title is there on a SEPARATE read",
      isinstance(refetched, dict) and refetched.get("title") == "Example One (edited)",
      str(refetched)[:200])

# ── 6. Tag filtering actually filters ────────────────────────────────────────
# The question is not "does the filter endpoint answer 200" but "does it
# NARROW". A filter that ignores its argument returns everything and looks
# perfectly healthy.
print("\n[6] tag filtering narrows the list, and an absent tag returns nothing")
status, second = call("POST", COLLECTION,
                      {"url": "https://example.com/two", "title": "Example Two",
                       "tags": typed("tags", "news")})
second_id = (second or {}).get("id") if isinstance(second, dict) else None
check("a second bookmark with a DIFFERENT tag is accepted",
      status in (200, 201) and second_id is not None, str(status))
# The tags have to come BACK. A create that answers 201 and silently drops
# the tags makes every filter below meaningless, and no status code says so.
sent_tags = typed("tags", "news")
got_tags = (second or {}).get("tags") if isinstance(second, dict) else None
check("...and the tags that were sent come back on the created bookmark",
      bool(got_tags),
      f"sent {sent_tags!r}, got {got_tags!r} - tags are dropped on create")


def as_rows(body):
    if isinstance(body, list):
        return [r for r in body if isinstance(r, dict)]
    if isinstance(body, dict):
        for key in ("items", "bookmarks", "results", "data"):
            if isinstance(body.get(key), list):
                return [r for r in body[key] if isinstance(r, dict)]
    return []


# A DECLARED filter route is tried before any guessed query parameter.
# FastAPI answers 200 and ignores an unknown query param, so `?tag=news`
# "succeeds" against a build whose real filter lives at
# `/bookmarks/tag/{tag_name}` — and the unfiltered list that comes back
# then reads as a filter that does not filter. That is a hand-check bug
# reported as an app bug, which this project has paid for three times.
declared_filter = [p for p in paths
                   if re.search(r"tag", p, re.I) and re.search(r"\{[^}]+\}$", p)]
attempts = [re.sub(r"\{[^}]+\}", "news", p) for p in declared_filter]
attempts += [f"{COLLECTION}?tag=news", f"{COLLECTION}?tags=news",
             f"{COLLECTION}?tag_filter=news"]

filtered = None
for attempt in attempts:
    status, body = call("GET", attempt)
    if status == 200:
        filtered = (attempt, as_rows(body))
        break

# The detail is only printed when it is TRUE. Saying "none answered 200"
# beside a PASS is the kind of misleading evidence that has cost this project
# three wrong hand-check verdicts: a reader believes the sentence, not the
# verdict. Note that a filter which IGNORES its argument also answers 200 —
# that is why this check being green proves nothing on its own, and the
# exclusion check below is the one that discriminates.
check("a tag filter is reachable", filtered is not None,
      f"at {filtered[0]}" if filtered
      else "none of ?tag= ?tags= ?tag_filter= /tags/ answered 200")
if filtered:
    where, got = filtered
    ids = [r.get("id") for r in got]
    check(f"...and filtering by `news` ({where}) RETURNS the news bookmark",
          second_id in ids, f"ids {ids}")
    check("...and EXCLUDES the one tagged reference,example",
          bid not in ids, f"ids {ids} — a filter that ignores its argument "
                          f"returns everything and looks healthy")
    status, body = call("GET", where.replace("news", "nosuchtag"))
    check("...and a tag nothing carries returns an EMPTY list, not everything",
          status == 200 and as_rows(body) == [], str(body)[:160])

# ── 7. Delete ────────────────────────────────────────────────────────────────
print("\n[7] delete removes it, and the next read says so")
status, _ = call("DELETE", ITEM_TMPL.format(bid))
check("DELETE accepts the delete", status in (200, 202, 204), str(status))
status, after = call("GET", COLLECTION)
remaining = [r.get("id") for r in as_rows(after)]
check("...and it is gone from the list", bid not in remaining, f"ids {remaining}")
status, _ = call("GET", ITEM_TMPL.format(bid))
check("...and fetching it now answers 404, not 200 with stale data",
      status == 404, str(status))

# ── 8. It says no to the things it should ────────────────────────────────────
print("\n[8] the answers a user gets when they are wrong")
status, _ = call("GET", ITEM_TMPL.format(999999))
check("a bookmark that never existed is a 404", status == 404, str(status))
status, _ = call("POST", COLLECTION, {})
check("a create with no url is refused, not accepted as blank",
      status in (400, 422), str(status))

# ── 9. The page the user actually opens ──────────────────────────────────────
# Judged in two parts. First-load markup is judged on its own, because a probe
# that clicks before looking hides a page that renders nothing until clicked.
print("\n[9] the shipped page, and whether its JS talks to routes that exist")
html_files = [p for p in PROJECT.rglob("*.html")
              if "node_modules" not in p.parts]
check("the build ships an HTML page", bool(html_files),
      f"{[str(p.relative_to(PROJECT)) for p in html_files]}")

if html_files:
    # Across ALL pages. Judging only the biggest file blamed `form.html`
    # for not containing the list that `index.html` renders.
    pages = {p: p.read_text(encoding="utf-8", errors="replace") for p in html_files}
    page = max(html_files, key=lambda p: p.stat().st_size)
    markup = "\n".join(pages.values())
    js_files = [p for p in PROJECT.rglob("*.js")
                if "node_modules" not in p.parts]
    script = markup + "\n" + "\n".join(
        p.read_text(encoding="utf-8", errors="replace") for p in js_files)

    # A container the list is rendered into, and a form to add one, must
    # exist in the markup BEFORE any script runs.
    def in_any(pattern, what):
        hits = [str(f.relative_to(PROJECT)) for f, text in pages.items()
                if re.search(pattern, text, re.I)]
        check(what, bool(hits), ", ".join(hits) if hits
              else f"in none of {[str(f.relative_to(PROJECT)) for f in pages]}")

    in_any(r"<form|type=[\"']submit[\"']",
           "some shipped page has a form to add a bookmark")
    in_any(r"id=[\"'][^\"']*(list|bookmarks|items|table|container)",
           "...and an element the list is rendered into")
    in_any(r"(tag)[^<>]{0,40}(input|select)|id=[\"'][^\"']*tag",
           "...and a control to filter by tag")

    # Every URL the page fetches must resolve to a route the backend
    # declares. A dangling fetch is a 404 the user sees as an empty page.
    def literal_at(text, i):
        """The whole string literal starting at `text[i]`, `${...}` and all.

        Stopping at the first backtick truncates
        `` `${API_URL}/bookmarks${tag ? '?tag=' + t : ''}` `` into a fragment,
        which then looks like a route that does not exist. The interesting
        defect here is the opposite of dangling, so the read has to be exact:
        brace depth is tracked and quotes inside `${...}` are skipped.
        """
        quote, out, depth = text[i], [], 0
        j = i + 1
        while j < len(text):
            c = text[j]
            if c == "\\":
                j += 2
                continue
            if quote == "`" and c == "$" and text[j:j + 2] == "${":
                depth += 1
                out.append("${")
                j += 2
                continue
            if depth:
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                out.append(c)
                j += 1
                continue
            if c == quote:
                return "".join(out), j
            out.append(c)
            j += 1
        return "".join(out), j

    urls = set()
    for m in re.finditer(r"""fetch\(\s*(?=[`'"])""", script):
        urls.add(literal_at(script, m.end())[0])
    for m in re.finditer(r"""\.open\(\s*[`'"][A-Z]+[`'"]\s*,\s*(?=[`'"])""",
                         script):
        urls.add(literal_at(script, m.end())[0])
    urls.discard("")
    api_urls = {u for u in urls if not u.startswith(("http://", "https://"))}
    print(f"      the page fetches: {sorted(api_urls)}")
    check("the page fetches at least one API URL", bool(api_urls), str(sorted(urls)))

    declared = set(paths)

    def normalise(u):
        """`(path, query_names)` for a URL built in JavaScript.

        An interpolation is a path segment UNLESS it builds a query string,
        in which case the path ends there and the names inside it are query
        parameters. Getting this wrong in either direction is what made the
        two checks below disagree about the same URL: one called it dangling,
        the other could not read it and said nothing at all.
        """
        rest = re.sub(r"^\s*\$\{[^}]*\}", "", u)          # the `${API_URL}` base
        rest = re.sub(r"^\s*[A-Za-z_$][\w$]*\s*\+\s*", "", rest)
        path, names, i = "", set(), 0
        while i < len(rest):
            if rest.startswith("${", i):
                depth, j = 1, i + 2
                while j < len(rest) and depth:
                    depth += (rest[j] == "{") - (rest[j] == "}")
                    j += 1
                expr = rest[i + 2:j - 1]
                if "?" in expr or "&" in expr:
                    names |= set(re.findall(r"[?&]([A-Za-z_][\w]*)=", expr))
                    break                                  # the path ends here
                path += "{id}"
                i = j
                continue
            if rest[i] in "?#":
                names |= set(re.findall(r"[?&]([A-Za-z_][\w]*)=", rest[i:]))
                break
            path += rest[i]
            i += 1
        return "/" + path.lstrip("/"), names

    def match(path):
        p = path.rstrip("/") or "/"
        for d in declared:
            if re.fullmatch(re.sub(r"\{[^}]+\}", r"[^/]+", d).rstrip("/") or "/",
                            p):
                return d
        return None

    def resolves(u):
        return match(normalise(u)[0]) is not None

    dangling = sorted(u for u in api_urls if not resolves(u))
    check("every URL the page fetches resolves to a declared route",
          not dangling, f"dangling: {dangling}" if dangling else "")

    # The route existing is not the same as the CALL working. A page that
    # fetches `/bookmarks?tag=x` against a backend whose filter lives at
    # `/bookmarks/tag/{tag_name}` gets 200 and the UNFILTERED list: FastAPI
    # ignores a query parameter it does not declare. `web_assets` is
    # satisfied because the path matches, and the feature silently does
    # nothing. Nothing in the pipeline asks this question today.
    def query_names_declared_for(path):
        d = match(path)
        if d is None:
            return None
        names = set()
        for op in ((schema or {}).get("paths", {}).get(d, {}) or {}).values():
            if isinstance(op, dict):
                for prm in op.get("parameters", []) or []:
                    if prm.get("in") == "query":
                        names.add(prm.get("name"))
        return names

    ignored, unreadable = [], []
    for u in sorted(api_urls):
        path, sent = normalise(u)
        if not sent:
            continue
        known = query_names_declared_for(path)
        if known is None:
            # Not analysable is NOT a pass. Saying nothing here is how a
            # check reports green on the one call it exists to judge.
            unreadable.append(f"{u} (path {path} matches no declared route)")
            continue
        for name in sorted(sent - known):
            ignored.append(f"{path}?{name}= is ignored; "
                           f"{path} declares {sorted(known) or 'no query parameters'}")
    check("every query parameter the page sends is one the backend declares",
          not ignored and not unreadable,
          "; ".join(ignored + unreadable) if (ignored or unreadable)
          else f"checked {sum(1 for u in api_urls if normalise(u)[1])} parameterised call(s)")

    # Is the page REACHABLE? A build can ship a perfectly good index.html,
    # mount its static directory and still serve nothing at `/`, because no
    # route renders the template. `web_assets` parses the file and
    # `route_presence` counts the API routes; neither one asks whether a user
    # who opens the app sees anything at all.
    served = []
    for path in ("/", "/index.html", "/index", "/app", "/home",
                 "/static/index.html"):
        status, body = call("GET", path)
        if status == 200 and isinstance(body, str) and "<" in body:
            served.append(path)
    check("the page a user opens is SERVED by the app, not just shipped",
          bool(served),
          f"served at {served}" if served
          else "nothing renders the HTML - / and /index.html both 404")

    # And the assets it links are served, which is the question
    # `static_smoke` answered wrongly on this row: it serves the pages with
    # its OWN static server, so a `/static/...` href that the FastAPI app
    # mounts correctly still 404s inside the check.
    linked = re.findall(r"""(?:href|src)=["'](/[^"']+\.(?:css|js))["']""", markup)
    missing = []
    for asset in dict.fromkeys(linked):
        status, _b = call("GET", asset)
        if status != 200:
            missing.append(f"{asset} -> {status}")
    check("every stylesheet and script the page links is served by the app",
          not missing, f"{missing}" if missing else f"checked {linked}")

# ── 10. The data survives a restart ──────────────────────────────────────────
print("\n[10] the database is a database, not a dictionary")
status, kept = call("POST", COLLECTION,
                    {"url": "https://example.com/keep", "title": "Survives restart",
                     "tags": typed("tags", "keep")})
kept_id = (kept or {}).get("id") if isinstance(kept, dict) else None
check("a bookmark is written before the restart",
      kept_id is not None, str(status))

stop(proc)
proc = start()
back = False
for _ in range(60):
    time.sleep(1)
    status, _body = call("GET", COLLECTION)
    if status:
        back = True
        break
    if proc.poll() is not None:
        break
check("the server starts again on the same database", back)
if back:
    status, after_restart = call("GET", COLLECTION)
    ids = [r.get("id") for r in as_rows(after_restart)]
    check("...and the bookmark written before the restart is still there",
          kept_id in ids, f"id {kept_id} among {ids}")

stop(proc)

bad = [r for r in results if not r[0]]
print(f"\n{len(results) - len(bad)}/{len(results)} hand-checks passed")
for ok, name, detail in results:
    if not ok:
        print(f"  FAILED: {name}  {detail}")
sys.exit(1 if bad else 0)
