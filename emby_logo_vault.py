#!/usr/bin/env python3
"""
emby_logo_vault.py

Back up, preview and restore Emby live TV channel logos across all three
Emby channel image slots: Primary, LogoLight and LogoLightColor.

Runs a small local web interface so you can see every logo on both a light
and a dark background before pushing anything back into Emby, and drop in
your own replacement artwork.

Optionally does the same for Dispatcharr, which holds one logo per channel
and sits upstream of Emby. Either server alone is a complete setup: configure
Emby only, Dispatcharr only, or both. One vault holds the artwork either way,
and each server is pushed to separately.

Stdlib only. Python 3.8+.

    export EMBY_URL="http://192.168.1.10:8096"
    export EMBY_API_KEY="your_key_here"
    ./emby_logo_vault.py

Or Dispatcharr on its own:

    export DISPATCHARR_URL="http://192.168.1.10:9191"
    export DISPATCHARR_API_KEY="your_key_here"
    ./emby_logo_vault.py

Then open http://localhost:8077

Command line, no browser:
    ./emby_logo_vault.py backup
    ./emby_logo_vault.py status
    ./emby_logo_vault.py restore [--target emby|dispatcharr|both] [--preview] [--force]
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IMAGE_TYPES = ["Primary", "LogoLight", "LogoLightColor"]

# Dispatcharr holds a single logo per channel, and it sits upstream of Emby:
# its M3U is what Emby imports. Treating it as a fourth vault slot means the
# grid, the library picker, copy between slots and the exclusion rules all
# work on it without special cases.
DISPATCHARR = "Dispatcharr"
VAULT_SLOTS = IMAGE_TYPES + [DISPATCHARR]

TYPE_LABEL = {
    "Primary": "Primary",
    "LogoLight": "Logo light",
    "LogoLightColor": "Logo light color",
    DISPATCHARR: "Dispatcharr",
}

TYPE_NOTE = {
    "Primary": "shown on light backgrounds",
    "LogoLight": "dark backgrounds, plain",
    "LogoLightColor": "dark backgrounds, default",
    DISPATCHARR: "upstream, feeds Emby on refresh",
}

# For the status table, where the full labels do not fit side by side.
TYPE_SHORT = {
    "Primary": "Primary",
    "LogoLight": "Light",
    "LogoLightColor": "Light color",
    DISPATCHARR: "Dispatcharr",
}

MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
}
EXT_MIME = {v: k for k, v in MIME_EXT.items()}

# What Dispatcharr's own upload validator accepts, which is everything Emby
# takes except bitmaps, at 5MB.
DIS_MIME = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml"}
DIS_MAX_BYTES = 5 * 1024 * 1024

MANIFEST_NAME = "manifest.json"
IMAGE_DIR = "images"

STATE = {
    "base": None, "key": None, "vault": None,
    # Dispatcharr, all optional. Either an API key or a username and password.
    "dis_base": None, "dis_key": None, "dis_user": None, "dis_pass": None,
    "dis_token": None,
}
LOCK = threading.Lock()


# ----------------------------------------------------------------------
# Emby API
# ----------------------------------------------------------------------

def emby_enabled():
    return bool(STATE["base"] and STATE["key"])


def api_call(path, method="GET", params=None, body=None, content_type=None,
             timeout=60):
    params = dict(params or {})
    params["api_key"] = STATE["key"]
    url = "{}/emby{}?{}".format(
        STATE["base"], path, urllib.parse.urlencode(params)
    )
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Accept", "application/json")
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers or {})
    except urllib.error.URLError as e:
        raise RuntimeError("Cannot reach Emby at {}: {}".format(STATE["base"], e.reason))


def api_json(path, params=None):
    status, raw, _ = api_call(path, params=params)
    if status != 200:
        raise RuntimeError("Emby returned {} for {}: {}".format(
            status, path, raw[:300].decode("utf8", "replace")))
    return json.loads(raw.decode("utf8"))


def fetch_channels():
    if not emby_enabled():
        return []
    data = api_json("/LiveTv/Channels", {
        "Limit": 10000,
        "Fields": "ImageTags,ChannelNumber,Tags",
        "EnableImageTypes": ",".join(IMAGE_TYPES),
    })
    return data.get("Items", [])


def fetch_image(item_id, image_type):
    status, raw, headers = api_call("/Items/{}/Images/{}".format(item_id, image_type))
    if status != 200 or not raw:
        return None, None
    ctype = (headers.get("Content-Type") or "image/png").split(";")[0].strip()
    return raw, ctype


def probe_image(item_id, image_type):
    """Ask the image endpoint directly rather than trusting the tag list."""
    try:
        status, raw, _ = api_call(
            "/Items/{}/Images/{}".format(item_id, image_type),
            params={"maxHeight": 1}, timeout=20)
        return status == 200 and bool(raw)
    except RuntimeError:
        return False


def upload_image(item_id, image_type, data, content_type):
    """Emby wants the body as base64 text with the real mime type in the header."""
    api_call("/Items/{}/Images/{}".format(item_id, image_type), method="DELETE")
    status, raw, _ = api_call(
        "/Items/{}/Images/{}".format(item_id, image_type),
        method="POST", body=base64.b64encode(data), content_type=content_type
    )
    if status not in (200, 204):
        return False, "{} {}".format(status, raw[:200].decode("utf8", "replace"))
    return True, ""


# ----------------------------------------------------------------------
# Dispatcharr API
#
# Dispatcharr is the upstream: its M3U is what Emby imports, so a logo fixed
# here survives into Emby on the next refresh instead of being overwritten by
# one. Two things about its data model drive the code below.
#
# A logo is a row with a unique URL, not a blob on the channel. Channels point
# at one by id, so the URL doubles as a drift tag the way Emby's ImageTags do,
# and nothing has to be downloaded to notice a provider swapping artwork.
#
# An auto created channel keeps provider metadata in its own columns and user
# edits in a separate override row. An M3U sync rewrites the columns and never
# the override, so writing the logo as an override is what makes it stick.
# Manual channels have no override and sync never touches them, so there the
# plain field is already durable.
# ----------------------------------------------------------------------

def dis_enabled():
    return bool(STATE["dis_base"] and (STATE["dis_key"] or STATE["dis_user"]))


def active_slots():
    """The slots this run actually has a server for.

    Either server can be left out. With only Dispatcharr configured the vault
    keeps its one logo per channel and the three Emby slots are not shown;
    with only Emby, nothing changes from before Dispatcharr existed.
    """
    return ((IMAGE_TYPES if emby_enabled() else [])
            + ([DISPATCHARR] if dis_enabled() else []))


def dis_login():
    """Trade a username and password for a bearer token."""
    body = json.dumps({"username": STATE["dis_user"],
                       "password": STATE["dis_pass"]}).encode("utf8")
    status, raw, _ = dis_raw("/api/accounts/token/", method="POST", body=body,
                             content_type="application/json", authed=False)
    if status != 200:
        raise RuntimeError("Dispatcharr rejected those credentials ({})".format(status))
    STATE["dis_token"] = json.loads(raw.decode("utf8")).get("access")
    if not STATE["dis_token"]:
        raise RuntimeError("Dispatcharr returned no access token")
    return STATE["dis_token"]


def dis_raw(path, method="GET", params=None, body=None, content_type=None,
            timeout=60, authed=True):
    url = "{}{}".format(STATE["dis_base"], path)
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Accept", "application/json")
    if content_type:
        req.add_header("Content-Type", content_type)
    if authed:
        if STATE["dis_key"]:
            req.add_header("X-API-Key", STATE["dis_key"])
        elif STATE["dis_token"]:
            req.add_header("Authorization", "Bearer " + STATE["dis_token"])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers or {})
    except urllib.error.URLError as e:
        raise RuntimeError("Cannot reach Dispatcharr at {}: {}".format(
            STATE["dis_base"], e.reason))


def dis_call(path, method="GET", params=None, body=None, content_type=None,
             timeout=60):
    """As dis_raw, but logs in first and once more if a token has expired."""
    if not STATE["dis_key"] and not STATE["dis_token"]:
        dis_login()
    status, raw, headers = dis_raw(path, method, params, body, content_type, timeout)
    if status == 401 and not STATE["dis_key"]:
        dis_login()
        status, raw, headers = dis_raw(path, method, params, body, content_type, timeout)
    return status, raw, headers


def dis_json(path, params=None):
    status, raw, _ = dis_call(path, params=params)
    if status != 200:
        raise RuntimeError("Dispatcharr returned {} for {}: {}".format(
            status, path, raw[:300].decode("utf8", "replace")))
    data = json.loads(raw.decode("utf8"))
    # Its list endpoints drop the pagination envelope when no page is asked for.
    return data.get("results", []) if isinstance(data, dict) else data


def fetch_dis_channels():
    return dis_json("/api/channels/channels/")


def fetch_dis_logos():
    return {lg["id"]: lg for lg in dis_json("/api/channels/logos/",
                                            {"no_pagination": "true"})}


def fetch_dis_groups():
    """Channel group id to name.

    Optional: an older Dispatcharr without this endpoint should cost you the
    group filter, not the whole Dispatcharr column.
    """
    try:
        return {g["id"]: g.get("name") or "" for g in
                dis_json("/api/channels/groups/")}
    except (RuntimeError, KeyError, TypeError):
        return {}


def dis_logo_id(ch):
    """The logo the M3U will actually emit: the override's, else the channel's."""
    eff = ch.get("effective_logo_id")
    return eff if eff is not None else ch.get("logo_id")


def dis_group_id(ch):
    """The group the M3U will emit, overrides winning, as with the logo."""
    eff = ch.get("effective_channel_group_id")
    return eff if eff is not None else ch.get("channel_group_id")


def fetch_dis_image(logo_id):
    status, raw, headers = dis_call(
        "/api/channels/logos/{}/cache".format(logo_id), timeout=40)
    if status != 200 or not raw:
        return None, None
    ctype = (headers.get("Content-Type") or "image/png").split(";")[0].strip()
    return raw, ctype


def dis_multipart(fields, data, filename, content_type):
    """Build a multipart body. Dispatcharr's upload takes a file, not base64."""
    boundary = "----logovault{}".format(hashlib.sha256(
        filename.encode("utf8") + str(time.time()).encode()).hexdigest()[:24])
    out = []
    for name, value in fields.items():
        out.append(b"--" + boundary.encode())
        out.append('Content-Disposition: form-data; name="{}"'.format(name).encode())
        out.append(b"")
        out.append(str(value).encode("utf8"))
    out.append(b"--" + boundary.encode())
    out.append('Content-Disposition: form-data; name="file"; filename="{}"'
               .format(filename).encode("utf8"))
    out.append("Content-Type: {}".format(content_type).encode())
    out.append(b"")
    out.append(data)
    out.append(b"--" + boundary.encode() + b"--")
    out.append(b"")
    return b"\r\n".join(out), "multipart/form-data; boundary=" + boundary


def dis_upload_logo(name, data, content_type):
    """Upload artwork and return the id of the logo row holding it.

    Overwrites by filename, so pushing the same channel twice replaces the
    file rather than piling up near duplicates in the logo manager.
    """
    if content_type not in DIS_MIME:
        return None, "Dispatcharr will not take {}".format(content_type)
    if len(data) > DIS_MAX_BYTES:
        return None, "{} KB is over Dispatcharr's 5 MB limit".format(len(data) // 1024)
    filename = "logovault_{}{}".format(name, MIME_EXT.get(content_type, ".png"))
    body, ctype = dis_multipart(
        {"name": name, "overwrite": "true"}, data, filename, content_type)
    status, raw, _ = dis_call("/api/channels/logos/upload/", method="POST",
                              body=body, content_type=ctype, timeout=90)
    if status not in (200, 201):
        return None, "upload returned {} {}".format(
            status, raw[:200].decode("utf8", "replace"))
    try:
        return json.loads(raw.decode("utf8"))["id"], ""
    except (ValueError, KeyError):
        return None, "upload returned no logo id"


def dis_assign_logo(ch, logo_id):
    """Point a channel at a logo, where the next M3U sync cannot undo it."""
    if ch.get("auto_created"):
        payload = {"override": {"logo_id": logo_id}}
    else:
        payload = {"logo_id": logo_id}
    status, raw, _ = dis_call(
        "/api/channels/channels/{}/".format(ch["id"]), method="PATCH",
        body=json.dumps(payload).encode("utf8"),
        content_type="application/json")
    if status not in (200, 202, 204):
        return False, "{} {}".format(status, raw[:200].decode("utf8", "replace"))
    return True, ""


# ----------------------------------------------------------------------
# Vault
# ----------------------------------------------------------------------

def norm(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def safe_stem(name):
    s = re.sub(r"[^A-Za-z0-9 ._]+", "", name or "").strip()
    return re.sub(r"\s+", "_", s) or "unnamed"


def sha256(b):
    return hashlib.sha256(b).hexdigest()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


RULES_NAME = "exclusions.json"


def rules_path():
    return os.path.join(STATE["vault"], RULES_NAME)


def read_rules():
    p = rules_path()
    if not os.path.exists(p):
        return {"groups": [], "patterns": []}
    try:
        with open(p, "r", encoding="utf8") as f:
            r = json.load(f)
    except (ValueError, OSError):
        return {"groups": [], "patterns": []}
    return {"groups": list(r.get("groups") or []),
            "patterns": list(r.get("patterns") or [])}


def write_rules(rules):
    os.makedirs(STATE["vault"], exist_ok=True)
    tmp = rules_path() + ".tmp"
    with open(tmp, "w", encoding="utf8") as f:
        json.dump({"groups": sorted(set(rules.get("groups") or [])),
                   "patterns": [x for x in (rules.get("patterns") or []) if x.strip()]},
                  f, indent=2)
    os.replace(tmp, rules_path())


def channel_groups(ch):
    """M3U group titles arrive as Emby tags."""
    tags = ch.get("Tags") or ch.get("TagItems") or []
    out = []
    for t in tags:
        name = t.get("Name") if isinstance(t, dict) else t
        if name:
            out.append(str(name))
    return out


def matches_pattern(name, pattern):
    pattern = pattern.strip()
    if not pattern:
        return False
    if pattern.lower().startswith("re:"):
        try:
            return re.search(pattern[3:], name or "", re.I) is not None
        except re.error:
            return False
    return pattern.lower() in (name or "").lower()


def excluded_by(name, groups, rules):
    """The one exclusion test, over a name and whatever groups a channel is in.

    Groups reach here from two places that usually agree, because both derive
    from the same M3U: Emby's tags and Dispatcharr's channel group. Matching
    by name means one rule covers a channel on both servers.
    """
    if set(groups) & set(rules.get("groups") or []):
        return True
    return any(matches_pattern(name or "", p) for p in rules.get("patterns") or [])


def is_excluded(ch, rules):
    """For an Emby channel object."""
    return excluded_by(ch.get("Name"), channel_groups(ch), rules)


def dis_groups(ch):
    g = (ch or {}).get("_group")
    return [g] if g else []


def all_groups(emby_ch, dis_ch):
    """Every group a channel belongs to, across both servers, deduplicated."""
    out = list(channel_groups(emby_ch)) if emby_ch else []
    for g in dis_groups(dis_ch):
        if g not in out:
            out.append(g)
    return out


def manifest_path():
    return os.path.join(STATE["vault"], MANIFEST_NAME)


def read_manifest():
    p = manifest_path()
    if not os.path.exists(p):
        return {"created": None, "updated": None, "channels": {}}
    with open(p, "r", encoding="utf8") as f:
        m = json.load(f)
    m.setdefault("channels", {})
    return m


def write_manifest(m, snapshot=False):
    os.makedirs(STATE["vault"], exist_ok=True)
    p = manifest_path()
    if snapshot and os.path.exists(p):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        os.rename(p, os.path.join(STATE["vault"], "manifest.{}.json".format(stamp)))
    m["updated"] = now_iso()
    m.setdefault("created", m["updated"])
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf8") as f:
        json.dump(m, f, indent=2)
    os.replace(tmp, p)


def vault_write_image(key, image_type, data, content_type, tag=None, origin="emby",
                      source=None):
    """Save one image into the vault and return its manifest record."""
    imgdir = os.path.join(STATE["vault"], IMAGE_DIR)
    os.makedirs(imgdir, exist_ok=True)
    fname = "{}__{}{}".format(key, image_type, MIME_EXT.get(content_type, ".png"))
    with open(os.path.join(imgdir, fname), "wb") as f:
        f.write(data)
    return {
        "file": fname,
        "content_type": content_type,
        "sha256": sha256(data),
        "tag": tag,
        "bytes": len(data),
        "origin": origin,
        "source": source,
        "saved": now_iso(),
    }


def vault_read_image(rec):
    p = os.path.join(STATE["vault"], IMAGE_DIR, rec["file"])
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        return f.read()


# ----------------------------------------------------------------------
# State assembly
# ----------------------------------------------------------------------

def slot_record(rec, live_tag, live_bytes=None, orphan=False):
    """One cell: what the server holds, what the vault holds, and the verdict.

    live_bytes is a callable, so a byte comparison only happens when neither
    side offers a tag to compare instead.
    """
    if live_tag and rec:
        rtag = rec.get("tag")
        if rtag and rtag != "probed" and live_tag != "probed":
            status = "match" if rtag == live_tag else "differs"
        else:
            data = live_bytes() if live_bytes else None
            status = ("match" if data and sha256(data) == rec.get("sha256")
                      else "differs")
    elif live_tag and not rec:
        status = "unsaved"
    elif rec and not live_tag:
        status = "orphan" if orphan else "gone"
    else:
        status = "empty"
    return {
        "status": status,
        "live": bool(live_tag),
        "live_tag": live_tag,
        "vault": bool(rec),
        "vault_sha": (rec or {}).get("sha256"),
        "origin": (rec or {}).get("origin"),
        "source": (rec or {}).get("source"),
        "saved": (rec or {}).get("saved"),
    }


def dis_slot(ch, rec):
    """The Dispatcharr cell. A logo's URL is unique, so it serves as the tag."""
    if not ch:
        return slot_record(rec, None, orphan=True)
    logo = ch.get("_logo") or {}
    lid = logo.get("id")
    slot = slot_record(
        rec, logo.get("url"),
        live_bytes=(lambda: fetch_dis_image(lid)[0]) if lid else None)
    slot["live_id"] = lid
    # An auto created channel takes the logo as an override, which survives an
    # M3U sync. A manual one has no override and sync never touches it.
    slot["override"] = bool(ch.get("auto_created"))
    return slot


def build_state(deep=False):
    """Join live Emby and Dispatcharr channels against the vault.

    Compares tags rather than bytes wherever either side offers one, which is
    what keeps this quick on a guide with a few thousand channels.
    """
    # Either server is optional, and a reachability problem on one must not
    # take the other's side of the page down with it.
    channels, emby_error = [], None
    if emby_enabled():
        try:
            channels = fetch_channels()
            if deep:
                deep_probe(channels)
        except RuntimeError as e:
            emby_error = str(e)

    dis_by_key, dis_error = {}, None
    if dis_enabled():
        try:
            dis_by_key = load_dis_channels()
        except RuntimeError as e:
            dis_error = str(e)

    m = read_manifest()
    rules = read_rules()
    group_counts = {}
    vault_channels = m["channels"]

    rows = []
    seen = set()

    for ch in channels:
        key = norm(ch.get("Name"))
        seen.add(key)
        vimages = (vault_channels.get(key, {})).get("images", {})
        live_tags = ch.get("ImageTags") or {}
        dch = dis_by_key.get(key)

        slots = {}
        for t in IMAGE_TYPES:
            slots[t] = slot_record(
                vimages.get(t), live_tags.get(t),
                live_bytes=lambda t=t, c=ch: fetch_image(c["Id"], t)[0])
        slots[DISPATCHARR] = dis_slot(dch, vimages.get(DISPATCHARR))

        groups = all_groups(ch, dch)
        for g in (groups or ["Ungrouped"]):
            group_counts[g] = group_counts.get(g, 0) + 1

        rows.append({
            "key": key,
            "name": ch.get("Name") or "Unnamed",
            "number": ch.get("ChannelNumber") or "",
            "id": ch.get("Id"),
            "in_emby": True,
            "dis_id": (dch or {}).get("id"),
            "groups": groups,
            "excluded": excluded_by(ch.get("Name"), groups, rules),
            "slots": slots,
        })

    # Channels Dispatcharr carries that Emby has not imported yet. Their logos
    # are still worth saving and fixing, since Emby picks them up on refresh.
    for key, dch in dis_by_key.items():
        if key in seen:
            continue
        seen.add(key)
        name = dis_name(dch) or key
        vimages = (vault_channels.get(key, {})).get("images", {})
        slots = {t: slot_record(vimages.get(t), None) for t in IMAGE_TYPES}
        slots[DISPATCHARR] = dis_slot(dch, vimages.get(DISPATCHARR))
        groups = all_groups(None, dch)
        for g in (groups or ["Ungrouped"]):
            group_counts[g] = group_counts.get(g, 0) + 1
        rows.append({
            "key": key,
            "name": name,
            "number": dch.get("effective_channel_number") or dch.get("channel_number") or "",
            "id": None,
            "in_emby": False,
            "dis_id": dch.get("id"),
            "groups": groups,
            "excluded": excluded_by(name, groups, rules),
            "slots": slots,
        })

    # Channels that exist only in the vault, so you can still see what you hold.
    for key, vc in vault_channels.items():
        if key in seen:
            continue
        vimages = vc.get("images") or {}
        slots = {t: slot_record(vimages.get(t), None, orphan=True)
                 for t in VAULT_SLOTS}
        rows.append({
            "key": key,
            "name": vc.get("name") or key,
            "number": vc.get("number") or "",
            "id": vc.get("emby_id"),
            "in_emby": False,
            "dis_id": None,
            "groups": [],
            "excluded": is_excluded({"Name": vc.get("name") or key}, rules),
            "slots": slots,
        })

    rows.sort(key=lambda r: (chan_sort(r["number"]), r["name"].lower()))
    groups = [{"name": g, "count": c, "excluded": g in (rules.get("groups") or [])}
              for g, c in sorted(group_counts.items(), key=lambda kv: -kv[1])]
    return {
        "channels": rows,
        "groups": groups,
        "rules": rules,
        "excluded_count": sum(1 for r in rows if r["excluded"]),
        "types": active_slots(),
        "emby_types": IMAGE_TYPES,
        "dis_type": DISPATCHARR,
        "labels": TYPE_LABEL,
        "notes": TYPE_NOTE,
        "manifest": {"created": m.get("created"), "updated": m.get("updated")},
        "emby": emby_enabled(),
        "emby_url": STATE["base"],
        "emby_error": emby_error,
        "dispatcharr": dis_enabled(),
        "dispatcharr_url": STATE["dis_base"],
        "dispatcharr_error": dis_error,
        "vault": os.path.abspath(STATE["vault"]),
    }


def deep_probe(channels):
    """Some Emby builds leave LogoLight tags out of the channel list response.
    Ask each image endpoint directly and fill in what the list did not report."""
    from concurrent.futures import ThreadPoolExecutor

    jobs = []
    for ch in channels:
        tags = ch.setdefault("ImageTags", {}) or {}
        ch["ImageTags"] = tags
        for t in IMAGE_TYPES:
            if not tags.get(t):
                jobs.append((ch, t))
    if not jobs:
        return
    with ThreadPoolExecutor(max_workers=12) as pool:
        found = list(pool.map(lambda j: probe_image(j[0]["Id"], j[1]), jobs))
    for (ch, t), ok in zip(jobs, found):
        if ok:
            # Synthetic marker. Real tags come back on the next backup.
            ch["ImageTags"][t] = "probed"


def chan_sort(num):
    try:
        return (0, float(str(num).replace(" ", "") or 1e9))
    except ValueError:
        return (1, 1e9)


def load_dis_channels():
    """Dispatcharr channels keyed the same way as Emby's, with the logo row
    and the group name resolved and attached."""
    if not dis_enabled():
        return {}
    logos = fetch_dis_logos()
    groups = fetch_dis_groups()
    out = {}
    for c in fetch_dis_channels():
        c["_logo"] = logos.get(dis_logo_id(c)) or {}
        c["_group"] = groups.get(dis_group_id(c)) or ""
        out[norm(dis_name(c))] = c
    return out


def dis_name(ch):
    return ch.get("effective_name") or ch.get("name") or ""


def backup_one_emby(m, key, t, ch):
    """True saved, False failed, None nothing there to save."""
    if not ch:
        return False
    tag = (ch.get("ImageTags") or {}).get(t)
    if not tag:
        return None
    data, ctype = fetch_image(ch["Id"], t)
    if not data:
        return False
    entry = m["channels"].setdefault(key, {"images": {}})
    entry["name"] = ch.get("Name")
    entry["emby_id"] = ch.get("Id")
    entry["number"] = ch.get("ChannelNumber")
    entry.setdefault("images", {})[t] = vault_write_image(
        safe_stem(ch.get("Name")) + "_" + key[:8], t, data, ctype,
        tag=(None if tag == "probed" else tag), origin="emby")
    return True


def backup_one_dis(m, key, ch):
    """The logo's URL goes in as the tag, which is how drift is spotted later."""
    if not ch:
        return False
    logo = ch.get("_logo") or {}
    if not logo.get("id"):
        return None
    data, ctype = fetch_dis_image(logo["id"])
    if not data:
        return False
    entry = m["channels"].setdefault(key, {"images": {}})
    entry.setdefault("name", dis_name(ch))
    entry["dis_id"] = ch.get("id")
    entry.setdefault("number", ch.get("effective_channel_number")
                     or ch.get("channel_number"))
    entry.setdefault("images", {})[DISPATCHARR] = vault_write_image(
        safe_stem(dis_name(ch)) + "_" + key[:8], DISPATCHARR, data, ctype,
        tag=logo.get("url"), origin="dispatcharr")
    return True


def do_backup(targets=None, deep=True):
    """Save artwork into the vault.

    targets: list of (key, slot) or None for everything both servers hold.
    """
    channels = fetch_channels()
    if deep:
        deep_probe(channels)
    by_key = {norm(c.get("Name")): c for c in channels}
    dis_by_key = load_dis_channels()
    m = read_manifest()

    if targets is None:
        rules = read_rules()
        targets = []
        for c in channels:
            key = norm(c.get("Name"))
            # An Emby channel's groups include its Dispatcharr group, so one
            # rule covers it on both servers.
            if excluded_by(c.get("Name"), all_groups(c, dis_by_key.get(key)), rules):
                continue
            tags = c.get("ImageTags") or {}
            for t in IMAGE_TYPES:
                if tags.get(t):
                    targets.append((key, t))
        for key, c in dis_by_key.items():
            if not excluded_by(dis_name(c), all_groups(None, c), rules):
                targets.append((key, DISPATCHARR))

    saved, failed = 0, 0
    for key, t in targets:
        if t == DISPATCHARR:
            ok = backup_one_dis(m, key, dis_by_key.get(key))
        else:
            ok = backup_one_emby(m, key, t, by_key.get(key))
        if ok is None:
            continue
        if ok:
            saved += 1
        else:
            failed += 1

    write_manifest(m)
    return {"saved": saved, "failed": failed}


def do_copy_slot(keys, source="Primary", targets=None, overwrite=False):
    """Duplicate one slot's artwork into the other slots for each channel.

    Prefers the vault copy of the source, falling back to whatever the server
    holding that slot has. Writes into the vault only, so nothing reaches Emby
    or Dispatcharr until you push.
    """
    slots = active_slots()
    if source not in slots:
        # With only Dispatcharr configured there is no Primary to copy from.
        source = slots[0] if slots else "Primary"
    targets = targets or [t for t in slots if t != source]
    channels = fetch_channels()
    deep_probe(channels)
    by_key = {norm(c.get("Name")): c for c in channels}
    dis_by_key = load_dis_channels() if source == DISPATCHARR else {}
    m = read_manifest()

    copied = skipped = no_source = 0
    for key in keys:
        vc = m["channels"].get(key) or {}
        rec = (vc.get("images") or {}).get(source)
        data = vault_read_image(rec) if rec else None
        ctype = rec["content_type"] if rec else None

        if data is None and source == DISPATCHARR:
            logo = (dis_by_key.get(key) or {}).get("_logo") or {}
            if logo.get("id"):
                data, ctype = fetch_dis_image(logo["id"])
        elif data is None:
            ch = by_key.get(key)
            if ch:
                data, ctype = fetch_image(ch["Id"], source)
        if data is None:
            no_source += 1
            continue

        ch = by_key.get(key)
        entry = m["channels"].setdefault(key, {
            "name": (ch or {}).get("Name") or vc.get("name") or key,
            "emby_id": (ch or {}).get("Id") or vc.get("emby_id"),
            "number": (ch or {}).get("ChannelNumber") or vc.get("number"),
            "images": {},
        })
        stem = safe_stem(entry.get("name")) + "_" + key[:8]
        for t in targets:
            if t == source:
                continue
            if entry["images"].get(t) and not overwrite:
                skipped += 1
                continue
            entry["images"][t] = vault_write_image(
                stem, t, data, ctype, tag=None, origin="copy", source=source)
            copied += 1

    write_manifest(m)
    return {"copied": copied, "skipped": skipped, "no_source": no_source}


def build_library():
    """Every distinct image in the vault, folded by content hash."""
    m = read_manifest()
    lib = {}
    for key, vc in m["channels"].items():
        for t, rec in (vc.get("images") or {}).items():
            sha = rec.get("sha256")
            if not sha:
                continue
            e = lib.setdefault(sha, {
                "sha": sha, "file": rec["file"],
                "content_type": rec.get("content_type", "image/png"),
                "channels": [], "types": [],
            })
            nm = vc.get("name") or key
            if nm not in e["channels"]:
                e["channels"].append(nm)
            if t not in e["types"]:
                e["types"].append(t)
    out = list(lib.values())
    out.sort(key=lambda e: (e["channels"][0] or "").lower())
    return out


def library_lookup(sha):
    for e in build_library():
        if e["sha"] == sha:
            return e
    return None


def do_assign_from_library(key, image_type, sha, name=None, cid=None, number=None):
    """Point one channel slot at artwork already held in the vault."""
    src = library_lookup(sha)
    if not src:
        return {"ok": False, "msg": "that image is no longer in the vault"}
    path = os.path.join(STATE["vault"], IMAGE_DIR, src["file"])
    if not os.path.exists(path):
        return {"ok": False, "msg": "vault file missing"}
    with open(path, "rb") as f:
        data = f.read()

    m = read_manifest()
    entry = m["channels"].setdefault(key, {
        "name": name or key, "emby_id": cid, "number": number, "images": {},
    })
    if name:
        entry["name"] = name
    if cid:
        entry["emby_id"] = cid
    entry["images"][image_type] = vault_write_image(
        safe_stem(entry.get("name")) + "_" + key[:8], image_type, data,
        src["content_type"], tag=None, origin="library",
        source=src["channels"][0])
    write_manifest(m)
    return {"ok": True, "from": src["channels"][0]}


def do_restore(targets, force=False):
    """Push the vault back into Emby. Emby slots only; Dispatcharr is separate."""
    if not emby_enabled():
        raise RuntimeError(
            "Emby is not configured. Set EMBY_URL and EMBY_API_KEY, or pass "
            "--url and --key.")
    targets = [(k, t) for k, t in targets if t in IMAGE_TYPES]
    channels = fetch_channels()
    by_key = {norm(c.get("Name")): c for c in channels}
    by_id = {c.get("Id"): c for c in channels}
    m = read_manifest()

    results = []
    for key, t in targets:
        vc = m["channels"].get(key) or {}
        rec = (vc.get("images") or {}).get(t)
        if not rec:
            results.append({"key": key, "type": t, "ok": False, "msg": "not in vault"})
            continue
        ch = by_key.get(key) or by_id.get(vc.get("emby_id"))
        if not ch:
            results.append({"key": key, "type": t, "ok": False, "msg": "no matching channel in Emby"})
            continue
        data = vault_read_image(rec)
        if data is None:
            results.append({"key": key, "type": t, "ok": False, "msg": "vault file missing"})
            continue
        live_tag = (ch.get("ImageTags") or {}).get(t)
        rtag = rec.get("tag")
        if not force and live_tag and rtag and live_tag == rtag:
            results.append({"key": key, "type": t, "ok": True, "msg": "already matching, skipped"})
            continue
        ok, err = upload_image(ch["Id"], t, data, rec["content_type"])
        results.append({"key": key, "type": t, "ok": ok, "msg": err or "restored"})

    # Refresh tags so the UI shows green straight after a push.
    try:
        fresh = {norm(c.get("Name")): c for c in fetch_channels()}
        for key, t in targets:
            ch = fresh.get(key)
            vc = m["channels"].get(key) or {}
            rec = (vc.get("images") or {}).get(t)
            if ch and rec:
                newtag = (ch.get("ImageTags") or {}).get(t)
                if newtag:
                    rec["tag"] = newtag
        write_manifest(m)
    except RuntimeError:
        pass

    return results


def do_push_dispatcharr(keys, force=False):
    """Push the vault's Dispatcharr slot up into Dispatcharr.

    Uploads the artwork as a logo, then points the channel at it. On an auto
    created channel that write goes to the override row, which an M3U sync
    leaves alone, so the logo holds instead of reverting on the next refresh.
    Emby then inherits it whenever it refreshes its guide.
    """
    if not dis_enabled():
        raise RuntimeError(
            "Dispatcharr is not configured. Set DISPATCHARR_URL and either "
            "DISPATCHARR_API_KEY or DISPATCHARR_USER and DISPATCHARR_PASS.")
    dis_by_key = load_dis_channels()
    m = read_manifest()

    results = []
    for key in keys:
        rec = ((m["channels"].get(key) or {}).get("images") or {}).get(DISPATCHARR)
        ch = dis_by_key.get(key)
        ok, msg = False, ""

        if not rec:
            msg = "not in vault"
        elif not ch:
            msg = "no matching channel in Dispatcharr"
        else:
            data = vault_read_image(rec)
            if data is None:
                msg = "vault file missing"
            elif (not force and (ch.get("_logo") or {}).get("url")
                  and rec.get("tag")
                  and (ch["_logo"] or {}).get("url") == rec.get("tag")):
                # Both sides must actually carry a URL. A channel with no logo
                # at all matches nothing, so it is pushed rather than skipped.
                ok, msg = True, "already matching, skipped"
            else:
                logo_id, err = dis_upload_logo(
                    safe_stem(dis_name(ch)) + "_" + key[:8], data,
                    rec["content_type"])
                if not logo_id:
                    msg = err
                else:
                    ok, err = dis_assign_logo(ch, logo_id)
                    msg = err or (
                        "pushed as an override, so an M3U refresh cannot undo it"
                        if ch.get("auto_created") else "pushed")

        results.append({"key": key, "type": DISPATCHARR, "ok": ok, "msg": msg})

    # Refresh the stored tags so the grid shows green straight after a push.
    try:
        fresh = load_dis_channels()
        for key in keys:
            ch = fresh.get(key)
            rec = ((m["channels"].get(key) or {}).get("images") or {}).get(DISPATCHARR)
            if ch and rec:
                newtag = (ch.get("_logo") or {}).get("url")
                if newtag:
                    rec["tag"] = newtag
        write_manifest(m)
    except RuntimeError:
        pass

    return results


# ----------------------------------------------------------------------
# Web server
# ----------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, str):
            body = body.encode("utf8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj), "application/json")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf8")) if n else {}

    # -- GET ---------------------------------------------------------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path, q = u.path, urllib.parse.parse_qs(u.query)
        try:
            if path == "/":
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if path == "/api/state":
                deep = q.get("deep", ["0"])[0] == "1"
                with LOCK:
                    return self._json(build_state(deep=deep))
            if path.startswith("/img/live/"):
                _, _, _, cid, itype = path.split("/", 4)
                data, ctype = fetch_image(cid, itype)
                if not data:
                    return self._send(404, b"", "text/plain")
                return self._send(200, data, ctype,
                                  {"Cache-Control": "no-cache"})
            if path.startswith("/img/dis/"):
                # Proxied rather than linked directly, so the browser needs no
                # route to Dispatcharr of its own.
                data, ctype = fetch_dis_image(path.rsplit("/", 1)[-1])
                if not data:
                    return self._send(404, b"", "text/plain")
                return self._send(200, data, ctype,
                                  {"Cache-Control": "no-cache"})
            if path == "/api/rules":
                return self._json(read_rules())
            if path == "/api/library":
                with LOCK:
                    return self._json({"images": build_library()})
            if path.startswith("/img/lib/"):
                sha = path.rsplit("/", 1)[-1]
                e = library_lookup(sha)
                if not e:
                    return self._send(404, b"", "text/plain")
                fp = os.path.join(STATE["vault"], IMAGE_DIR, e["file"])
                if not os.path.exists(fp):
                    return self._send(404, b"", "text/plain")
                with open(fp, "rb") as fh:
                    return self._send(200, fh.read(), e["content_type"],
                                      {"Cache-Control": "max-age=300"})
            if path.startswith("/img/vault/"):
                _, _, _, key, itype = path.split("/", 4)
                m = read_manifest()
                rec = ((m["channels"].get(key) or {}).get("images") or {}).get(itype)
                if not rec:
                    return self._send(404, b"", "text/plain")
                data = vault_read_image(rec)
                if data is None:
                    return self._send(404, b"", "text/plain")
                return self._send(200, data, rec["content_type"],
                                  {"Cache-Control": "no-cache"})
        except RuntimeError as e:
            return self._json({"error": str(e)}, 502)
        except Exception as e:
            return self._json({"error": repr(e)}, 500)
        self._send(404, b"not found", "text/plain")

    # -- POST --------------------------------------------------------
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            body = self._body()
            if path == "/api/backup":
                items = body.get("items")
                targets = [(i["key"], i["type"]) for i in items] if items else None
                with LOCK:
                    return self._json(do_backup(targets))
            if path == "/api/restore":
                targets = [(i["key"], i["type"]) for i in body.get("items", [])]
                with LOCK:
                    return self._json({"results": do_restore(targets, body.get("force", False))})
            if path == "/api/push_dispatcharr":
                keys = [i["key"] for i in body.get("items", [])
                        if i.get("type") == DISPATCHARR]
                with LOCK:
                    return self._json({"results": do_push_dispatcharr(
                        keys, body.get("force", False))})
            if path in ("/api/copy_slot", "/api/copy_primary"):
                with LOCK:
                    return self._json(do_copy_slot(
                        body.get("keys", []),
                        body.get("source", "Primary"),
                        body.get("targets"),
                        body.get("overwrite", False)))
            if path == "/api/rules":
                with LOCK:
                    write_rules({"groups": body.get("groups", []),
                                 "patterns": body.get("patterns", [])})
                    return self._json(read_rules())
            if path == "/api/assign":
                with LOCK:
                    return self._json(do_assign_from_library(
                        body["key"], body["type"], body["sha"],
                        body.get("name"), body.get("id"), body.get("number")))
            if path == "/api/vault_set":
                return self._json(self._vault_set(body))
            if path == "/api/vault_clear":
                with LOCK:
                    m = read_manifest()
                    imgs = (m["channels"].get(body["key"]) or {}).get("images") or {}
                    imgs.pop(body["type"], None)
                    write_manifest(m)
                return self._json({"ok": True})
        except RuntimeError as e:
            return self._json({"error": str(e)}, 502)
        except Exception as e:
            return self._json({"error": repr(e)}, 500)
        self._send(404, b"not found", "text/plain")

    def _vault_set(self, body):
        """Put custom artwork into the vault for one channel and slot."""
        key, itype = body["key"], body["type"]
        raw = base64.b64decode(body["data"])
        ctype = body.get("content_type") or "image/png"
        if ctype not in MIME_EXT:
            ctype = "image/png"
        with LOCK:
            m = read_manifest()
            entry = m["channels"].setdefault(key, {
                "name": body.get("name") or key, "emby_id": body.get("id"),
                "number": body.get("number"), "images": {},
            })
            entry["images"][itype] = vault_write_image(
                safe_stem(entry.get("name")) + "_" + key[:8], itype,
                raw, ctype, tag=None, origin="custom")
            write_manifest(m)
        return {"ok": True, "bytes": len(raw)}


# ----------------------------------------------------------------------
# Web page
# ----------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Channel logo vault</title>
<style>
:root{
  /* Neutral grey surround, the way image editors frame artwork under review,
     so neither the light nor the dark preview swatch wins on contrast. */
  --surround:#4a4d52;
  --panel:#3e4146;
  --edge:#5e6268;
  --ink:#f1f2f3;
  --ink-dim:#b9bcc1;
  --drift:#f0b429;
  --absent:#e8695d;
  --held:#7fb3a4;
  --focus:#9ec9ff;
  --tile-light:#ffffff;
  --tile-dark:#0d0f12;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{
  background:var(--surround);color:var(--ink);
  font:400 14px/1.45 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  font-variant-numeric:tabular-nums;
}
button,input,select{font:inherit;color:inherit}
button{cursor:pointer}

header{
  position:sticky;top:0;z-index:20;background:var(--panel);
  border-bottom:1px solid var(--edge);
  padding:12px 20px;display:flex;gap:18px;align-items:center;flex-wrap:wrap;
}
h1{font-size:15px;font-weight:650;margin:0;letter-spacing:.005em}
.meta{font-size:12px;color:var(--ink-dim)}
.spacer{flex:1}

.seg{display:flex;border:1px solid var(--edge);border-radius:7px;overflow:hidden}
.seg button{background:transparent;border:0;padding:6px 13px;font-size:13px;color:var(--ink-dim)}
.seg button[aria-pressed=true]{background:var(--surround);color:var(--ink);font-weight:500}
.seg button+button{border-left:1px solid var(--edge)}

.btn{background:var(--surround);border:1px solid var(--edge);border-radius:7px;
     padding:6px 14px;font-size:13px}
.btn:hover{border-color:#7d828a}
.btn.go{background:#5b7f74;border-color:#6d968a;font-weight:500}
.btn.go:disabled{background:var(--surround);border-color:var(--edge);color:#8a8e94;cursor:default}
.btn:focus-visible,.seg button:focus-visible,input:focus-visible{
  outline:2px solid var(--focus);outline-offset:2px}

input[type=search]{background:var(--surround);border:1px solid var(--edge);
  border-radius:7px;padding:6px 11px;width:200px}

#selbar{position:sticky;top:57px;z-index:12;background:var(--surround);
  border-bottom:1px solid #565a60;padding:9px 20px;display:flex;gap:8px;
  align-items:center;flex-wrap:wrap}
#selbar .lbl{font-size:12.5px;color:var(--ink-dim);margin-right:2px}
#selbar button{background:transparent;border:1px solid var(--edge);border-radius:6px;
  padding:4px 11px;font-size:12.5px;color:var(--ink-dim)}
#selbar button:hover{color:var(--ink);border-color:#7d828a}
#selbar button[aria-pressed=true]{background:var(--panel);color:var(--ink);
  border-color:var(--focus);font-weight:500}
#selbar .scope{font-size:11.5px;color:#8f9399;margin-left:auto}
.chan{display:flex;gap:9px;align-items:flex-start}
.chan .meta{min-width:0;flex:1}
.rowbox{margin-top:5px;width:15px;height:15px;flex:none;accent-color:var(--focus)}
#grid{padding:8px 20px 120px}
/* Column count follows the slots the server reports, so the Dispatcharr
   column appears only when Dispatcharr is configured. */
.head{display:grid;grid-template-columns:220px repeat(var(--cols,3),var(--colw,1fr));
  gap:14px;
  padding:14px 0 8px;position:sticky;top:57px;background:var(--surround);z-index:10}
.head div{font-size:13px;font-weight:500}
.head span{display:block;font-size:11.5px;color:var(--ink-dim);font-weight:400}

.row{display:grid;grid-template-columns:220px repeat(var(--cols,3),var(--colw,1fr));
  gap:14px;
  padding:10px 0;border-top:1px solid #565a60;align-items:start}
.chan{padding-top:4px;min-width:0}
.num{font-size:12px;color:var(--ink-dim)}
.nm{font-weight:500;overflow-wrap:anywhere}
.absent-note{font-size:11.5px;color:var(--absent)}

.cell{border:1px solid transparent;border-radius:9px;padding:6px;position:relative}
.cell.sel{border-color:var(--focus);background:rgba(158,201,255,.09)}
.cell.drop{border-color:var(--held);border-style:dashed}
.pair{display:flex;gap:8px;align-items:stretch}
.tile{flex:1;min-width:0;border-radius:6px;height:66px;display:flex;
  align-items:center;justify-content:center;padding:6px;position:relative}
.tile img{max-width:100%;max-height:100%;object-fit:contain;display:block}
body[data-bg=light] .tile{background:var(--tile-light)}
body[data-bg=dark] .tile{background:var(--tile-dark)}
body[data-bg=check] .tile{
  background-color:#fff;
  background-image:linear-gradient(45deg,#c9ccd1 25%,transparent 25%,transparent 75%,#c9ccd1 75%),
                   linear-gradient(45deg,#c9ccd1 25%,transparent 25%,transparent 75%,#c9ccd1 75%);
  background-size:14px 14px;background-position:0 0,7px 7px}
.tile.void{background:#54585e;border:1px dashed #71767d}
.void em{font-style:normal;font-size:11.5px;color:var(--ink-dim)}
.tag{position:absolute;bottom:3px;left:5px;font-size:10px;padding:0 4px;
  border-radius:3px;background:rgba(0,0,0,.55);color:#fff}
body[data-bg=light] .tag{background:rgba(255,255,255,.75);color:#222}

.state{margin-top:5px;display:flex;gap:8px;align-items:center;font-size:11.5px}
.dot{width:7px;height:7px;border-radius:50%;flex:none}
.s-match .dot{background:var(--held)}
.s-differs .dot{background:var(--drift)}
.s-unsaved .dot{background:var(--ink-dim)}
.s-gone .dot,.s-orphan .dot{background:var(--absent)}
.s-empty{color:#8f9399}
.s-empty .dot{background:#71767d}
.acts{margin-left:auto;display:flex;gap:6px;opacity:0;transition:opacity .12s}
.cell:hover .acts,.cell:focus-within .acts{opacity:1}
.acts button{background:transparent;border:1px solid var(--edge);border-radius:5px;
  font-size:11px;padding:1px 7px;color:var(--ink-dim)}
.acts button:hover{color:var(--ink);border-color:#7d828a}

.pop{position:absolute;right:6px;top:100%;margin-top:2px;z-index:30;
  background:var(--panel);border:1px solid var(--edge);border-radius:8px;
  padding:5px;display:flex;flex-direction:column;gap:3px;min-width:150px;
  box-shadow:0 6px 18px rgba(0,0,0,.35)}
.pop button{background:transparent;border:0;text-align:left;padding:5px 8px;
  border-radius:5px;font-size:12.5px;color:var(--ink)}
.pop button:hover{background:var(--surround)}
.pop .hint{font-size:11px;color:var(--ink-dim);padding:2px 8px 4px}

.row.off{opacity:.42}
.row.off .cell{pointer-events:none}
.exnote{font-size:11.5px;color:var(--drift)}
.grouplist{overflow:auto;padding:4px 18px 14px;display:grid;gap:2px}
.grow{display:flex;align-items:center;gap:10px;padding:7px 9px;border-radius:7px}
.grow:hover{background:var(--surround)}
.grow input{accent-color:var(--drift);width:15px;height:15px;flex:none}
.grow .gn{flex:1;overflow-wrap:anywhere}
.grow .gc{font-size:12px;color:var(--ink-dim)}
.patbox{padding:12px 18px 16px;border-top:1px solid var(--edge)}
.patbox textarea{width:100%;min-height:66px;background:var(--surround);
  border:1px solid var(--edge);border-radius:7px;padding:8px 10px;resize:vertical;
  font:inherit;color:var(--ink)}
.patbox p{font-size:12px;color:var(--ink-dim);margin:0 0 7px}
.veil{position:fixed;inset:0;background:rgba(15,17,20,.62);z-index:60;
  display:flex;align-items:center;justify-content:center;padding:24px}
[hidden]{display:none!important}
body.locked{overflow:hidden}
.smsg{font-size:12.5px;color:var(--drift);padding:9px 18px 0;overflow-wrap:anywhere}
.sheet{background:var(--panel);border:1px solid var(--edge);border-radius:12px;
  width:min(920px,100%);max-height:86vh;display:flex;flex-direction:column}
.sheet header{position:static;background:transparent;border:0;
  border-bottom:1px solid var(--edge);padding:14px 18px}
.sheet h2{font-size:14px;font-weight:650;margin:0}
.sheet .sub{font-size:12px;color:var(--ink-dim);margin-top:2px}
.libgrid{overflow:auto;padding:14px 18px 18px;display:grid;gap:12px;
  grid-template-columns:repeat(auto-fill,minmax(132px,1fr))}
.lib{border:1px solid var(--edge);border-radius:9px;padding:7px;background:transparent;
  display:flex;flex-direction:column;gap:6px;text-align:left}
.lib:hover,.lib:focus-visible{border-color:var(--focus)}
.lib .swatch{height:62px;border-radius:6px;display:flex;align-items:center;
  justify-content:center;padding:6px}
body[data-bg=light] .lib .swatch{background:var(--tile-light)}
body[data-bg=dark] .lib .swatch{background:var(--tile-dark)}
body[data-bg=check] .lib .swatch{background-color:#fff;
  background-image:linear-gradient(45deg,#c9ccd1 25%,transparent 25%,transparent 75%,#c9ccd1 75%),
                   linear-gradient(45deg,#c9ccd1 25%,transparent 25%,transparent 75%,#c9ccd1 75%);
  background-size:14px 14px;background-position:0 0,7px 7px}
.lib img{max-width:100%;max-height:100%;object-fit:contain}
.lib .cap{font-size:11.5px;line-height:1.3;overflow-wrap:anywhere;color:var(--ink-dim)}
footer{position:fixed;bottom:0;left:0;right:0;background:var(--panel);
  border-top:1px solid var(--edge);padding:11px 20px;display:flex;gap:14px;
  align-items:center;z-index:20}
#log{font-size:12px;color:var(--ink-dim);max-height:34px;overflow:auto;flex:1}
.empty{padding:60px 20px;text-align:center;color:var(--ink-dim)}
@media (max-width:900px){
  .head,.row{grid-template-columns:1fr}
  .head{display:none}
  .cell::before{content:attr(data-label);font-size:11.5px;color:var(--ink-dim);
    display:block;margin-bottom:4px}
}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body data-bg="dark">

<header>
  <h1>Channel logo vault</h1>
  <div class="seg" role="group" aria-label="Preview background">
    <button data-bg="light">Light</button>
    <button data-bg="dark" aria-pressed="true">Dark</button>
    <button data-bg="check">Checker</button>
  </div>
  <div class="seg" role="group" aria-label="Show">
    <button data-view="show" data-v="all" aria-pressed="true">All</button>
    <button data-view="show" data-v="drift">Changed</button>
    <button data-view="show" data-v="unsaved">Not saved</button>
    <button data-view="show" data-v="edited">Edited</button>
    <button data-view="show" data-v="excluded">Excluded</button>
  </div>
  <input type="search" id="q" placeholder="Filter channels" aria-label="Filter channels">
  <div class="spacer"></div>
  <button class="btn" id="groups">Groups</button>
  <button class="btn" id="fill" hidden>Fill blanks from Primary</button>
  <button class="btn" id="deep" hidden>Deep scan</button>
  <button class="btn" id="backupAll">Back up everything</button>
  <div class="meta" id="mstamp"></div>
</header>

<div id="selbar">
  <span class="lbl">Select</span>
  <button data-sel="all">Every cell</button>
  <span id="selslots"></span>
  <button data-sel="none">Clear</button>
  <span class="scope" id="scope"></span>
</div>

<div id="grid"><div class="empty">Loading channels...</div></div>

<footer>
  <button class="btn go" id="push" disabled hidden>Push selected to Emby</button>
  <button class="btn go" id="pushdis" disabled hidden>Push selected to Dispatcharr</button>
  <button class="btn" id="save" disabled>Save selected to vault</button>
  <button class="btn" id="clear" disabled>Clear selection</button>
  <div id="log">Select any cell to stage it. Drop an image file on a cell to replace the stored artwork.</div>
</footer>

<input type="file" id="picker" accept="image/*" hidden>
<div id="veil" hidden></div>

<script>
// Slots come from the server: the three Emby ones, plus Dispatcharr when it
// is configured. Emby and Dispatcharr are pushed separately.
let TYPES=["Primary","LogoLight","LogoLightColor"];
let EMBY_TYPES=TYPES, DIS_TYPE="Dispatcharr";
let DATA=null, SEL=new Set(), SHOW="all", Q="", pickTarget=null;

function say(t){
  document.getElementById("log").textContent=t;
  const m=document.getElementById("smsg");   // footer is behind the dim layer
  if(m){m.textContent=t; m.hidden=!t;}
}
const cellId=(k,t)=>k+"|"+t;
const hasArt=s=>!!(s.vault||s.live);
let BYKEY={};

// Cells worth acting on, limited to what the current filter shows.
function cellsFor(type){
  const out=[];
  for(const ch of DATA.channels.filter(visible))
    for(const t of TYPES)
      if((!type||t===type)&&hasArt(ch.slots[t])) out.push(cellId(ch.key,t));
  return out;
}

function bulkSelect(type){
  const ids=cellsFor(type);
  if(!ids.length){say("Nothing on screen to select. Try clearing the filter.");return;}
  const allOn=ids.every(i=>SEL.has(i));
  for(const i of ids) allOn?SEL.delete(i):SEL.add(i);
  render();
  say(allOn?("Deselected "+ids.length+" cells."):(SEL.size+" cells selected."));
}

// How many of the selection each action can actually act on.
const actionable=kind=>staged(kind).length;

async function jget(u){const r=await fetch(u);const j=await r.json();
  if(j.error)throw new Error(j.error);return j;}
async function jpost(u,b){const r=await fetch(u,{method:"POST",
  headers:{"Content-Type":"application/json"},body:JSON.stringify(b||{})});
  const j=await r.json(); if(j.error)throw new Error(j.error); return j;}

let DEEP=false;
async function load(){
  try{
    DATA=await jget("/api/state"+(DEEP?"?deep=1":""));
    TYPES=DATA.types; EMBY_TYPES=DATA.emby_types; DIS_TYPE=DATA.dis_type;
    document.documentElement.style.setProperty("--cols",TYPES.length);
    // One slot on a wide screen would otherwise stretch a 60px logo across it.
    document.documentElement.style.setProperty("--colw",
      TYPES.length===1?"minmax(0,520px)":"minmax(0,1fr)");
    // Each destination's button appears only when that server is configured,
    // so a Dispatcharr-only run has no dead Emby controls.
    document.getElementById("push").hidden=!DATA.emby;
    document.getElementById("pushdis").hidden=!DATA.dispatcharr;
    document.getElementById("deep").hidden=!DATA.emby;
    document.getElementById("fill").hidden=TYPES.length<2;
    document.getElementById("selslots").innerHTML=TYPES.map(t=>
      // Dispatcharr is a product name, so it keeps its capital.
      '<button data-sel="'+t+'">All '+
      esc(t===DIS_TYPE?DATA.labels[t]:DATA.labels[t].toLowerCase())+
      '</button>').join("");
    wireSelbar();
    render();
    // One server being unreachable must not take the other's side down with it.
    if(DATA.emby_error) say("Emby: "+DATA.emby_error);
    else if(DATA.dispatcharr_error) say("Dispatcharr: "+DATA.dispatcharr_error);
  }
  catch(e){ document.getElementById("grid").innerHTML=
    '<div class="empty">Could not read the channel list.<br>'+e.message+'</div>'; }
}

function visible(ch){
  if(ch.excluded && SHOW!=="excluded")return false;
  if(SHOW==="excluded")return ch.excluded;
  if(Q && !(ch.name.toLowerCase().includes(Q)||String(ch.number).includes(Q)))return false;
  if(SHOW==="all")return true;
  return TYPES.some(t=>{
    const s=ch.slots[t];
    if(SHOW==="drift")return s.status==="differs"||s.status==="gone";
    if(SHOW==="unsaved")return s.status==="unsaved";
    if(SHOW==="edited")return ["custom","copy","library"].includes(s.origin);
    return true;
  });
}

const WORD={match:"Matches vault",differs:"Changed upstream",unsaved:"Not in vault",
  gone:"Missing from server",orphan:"Vault only",empty:"No artwork"};
const SERVER=t=>t===DIS_TYPE?"Dispatcharr":"Emby";

function tile(ch,t,which){
  const s=ch.slots[t], bust="?v="+Date.now();
  if(which==="live"){
    if(!s.live)return '<div class="tile void"><em>none in '+SERVER(t)+'</em></div>';
    const src = t===DIS_TYPE ? "/img/dis/"+s.live_id
                             : "/img/live/"+ch.id+"/"+t+"?t="+encodeURIComponent(s.live_tag||"");
    return '<div class="tile"><img loading="lazy" alt="'+esc(ch.name)+' '+t+' in '+SERVER(t)+'" src="'+src+'"><span class="tag">'+SERVER(t)+'</span></div>';
  }
  if(!s.vault)return '<div class="tile void"><em>none in vault</em></div>';
  return '<div class="tile"><img loading="lazy" alt="'+esc(ch.name)+' '+t+' in vault" src="/img/vault/'+ch.key+'/'+t+bust+'"><span class="tag">'+esc(ORIGIN(s.origin,s.source))+'</span></div>';
}

const SHORT={Primary:"Primary",LogoLight:"Light",LogoLightColor:"Light color",
  Dispatcharr:"Dispatcharr"};
function ORIGIN(o,src){
  if(o==="custom")return "Custom";
  if(o==="copy")return "From "+(SHORT[src]||"another slot");
  if(o==="library")return "From "+(src||"vault");
  if(o==="dispatcharr")return "Dispatcharr";
  return "Vault";
}
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

function render(){
  const g=document.getElementById("grid");
  BYKEY={}; for(const c of DATA.channels) BYKEY[c.key]=c;
  const rows=DATA.channels.filter(visible);
  const sc=document.getElementById("scope");
  if(sc) sc.textContent=rows.length+" channels on screen"+
    (rows.length<DATA.channels.length?" of "+DATA.channels.length:"");
  document.getElementById("mstamp").textContent =
    DATA.manifest.updated ? "Vault updated "+DATA.manifest.updated.replace("T"," ").replace("+00:00"," UTC")
                          : "Vault is empty";
  if(!rows.length){g.innerHTML='<div class="empty">Nothing matches that filter.</div>';return;}

  let h='<div class="head"><div>Channel</div>';
  for(const t of TYPES)h+='<div>'+DATA.labels[t]+'<span>'+DATA.notes[t]+'</span></div>';
  h+='</div>';

  for(const ch of rows){
    const rowIds=TYPES.filter(t=>hasArt(ch.slots[t])).map(t=>cellId(ch.key,t));
    const rowOn=rowIds.length&&rowIds.every(i=>SEL.has(i));
    h+='<div class="row'+(ch.excluded?" off":"")+'"><div class="chan">'+
       '<input type="checkbox" class="rowbox" data-row="'+esc(ch.key)+'"'+
       (rowOn?" checked":"")+(rowIds.length?"":" disabled")+
       ' aria-label="Select every slot for '+esc(ch.name)+'">'+
       '<div class="meta"><div class="num">'+esc(ch.number||"")+'</div>'+
       '<div class="nm">'+esc(ch.name)+'</div>'+
       (DATA.emby&&!ch.in_emby?'<div class="absent-note">not in Emby now</div>':'')+
       (ch.excluded?'<div class="exnote">excluded</div>':'')+'</div></div>';
    for(const t of TYPES){
      const s=ch.slots[t], id=cellId(ch.key,t);
      h+='<div class="cell'+(SEL.has(id)?" sel":"")+'" data-id="'+id+'" data-label="'+DATA.labels[t]+'" tabindex="0" role="button" aria-pressed="'+SEL.has(id)+'">'+
         '<div class="pair">'+tile(ch,t,"live")+tile(ch,t,"vault")+'</div>'+
         '<div class="state s-'+s.status+'"><span class="dot"></span>'+WORD[s.status]+
         '<span class="acts">'+
           '<button data-act="copy" title="Copy this artwork into another slot">Copy to</button>'+
           '<button data-act="library" title="Pick artwork already held in the vault">From vault</button>'+
           '<button data-act="replace" title="Upload a file from this computer">'+(s.vault?'Replace':'Upload')+'</button>'+
           (s.vault?'<button data-act="clear" title="Drop this from the vault">Forget</button>':'')+
         '</span></div></div>';
    }
    h+='</div>';
  }
  g.innerHTML=h;
  syncButtons();
}

function syncButtons(){
  const n=SEL.size, np=actionable("push"), nd=actionable("pushdis"),
        ns=actionable("save");
  document.getElementById("push").disabled=!np;
  document.getElementById("pushdis").disabled=!nd;
  document.getElementById("save").disabled=!ns;
  document.getElementById("clear").disabled=!n;
  document.getElementById("push").textContent = n?("Push "+np+" to Emby"):"Push selected to Emby";
  document.getElementById("pushdis").textContent = n?("Push "+nd+" to Dispatcharr"):"Push selected to Dispatcharr";
  document.getElementById("save").textContent = n?("Save "+ns+" to vault"):"Save selected to vault";
  for(const b of document.querySelectorAll("#selbar button[data-sel]")){
    const k=b.dataset.sel;
    if(k==="none"){b.setAttribute("aria-pressed","false");continue;}
    const ids=cellsFor(k==="all"?null:k);
    b.setAttribute("aria-pressed", ids.length&&ids.every(i=>SEL.has(i)));
  }
}

function toggle(id){ SEL.has(id)?SEL.delete(id):SEL.add(id);
  const el=document.querySelector('[data-id="'+CSS.escape(id)+'"]');
  if(el){el.classList.toggle("sel",SEL.has(id));el.setAttribute("aria-pressed",SEL.has(id));}
  syncButtons(); }

// Re-wired after each load, since the per slot buttons are built from the
// slots the server reports.
function wireSelbar(){
  for(const b of document.querySelectorAll("#selbar button[data-sel]")){
    if(b.dataset.wired) continue;
    b.dataset.wired="1";
    b.addEventListener("click",()=>{
      const k=b.dataset.sel;
      if(k==="none"){SEL.clear();render();say("Selection cleared.");return;}
      bulkSelect(k==="all"?null:k);
    });
  }
}
wireSelbar();

document.getElementById("grid").addEventListener("change",e=>{
  const box=e.target.closest(".rowbox"); if(!box)return;
  const ch=BYKEY[box.dataset.row]; if(!ch)return;
  const ids=TYPES.filter(t=>hasArt(ch.slots[t])).map(t=>cellId(ch.key,t));
  for(const i of ids) box.checked?SEL.add(i):SEL.delete(i);
  render();
});

document.getElementById("grid").addEventListener("click",e=>{
  if(e.target.closest(".rowbox"))return;
  const act=e.target.closest("button[data-act]");
  const cell=e.target.closest(".cell");
  if(!cell)return;
  if(act){
    e.stopPropagation();
    const [k,t]=cell.dataset.id.split("|");
    const a=act.dataset.act;
    if(a==="replace"){pickTarget=[k,t];document.getElementById("picker").click();}
    else if(a==="copy"){openCopyMenu(cell,k,t);}
    else if(a==="library"){openLibrary(k,t);}
    else jpost("/api/vault_clear",{key:k,type:t}).then(()=>{say("Removed from vault.");load();});
    return;
  }
  toggle(cell.dataset.id);
});
document.getElementById("grid").addEventListener("keydown",e=>{
  if(e.key!==" "&&e.key!=="Enter")return;
  const cell=e.target.closest(".cell"); if(!cell)return;
  e.preventDefault(); toggle(cell.dataset.id);
});

function closePop(){document.querySelectorAll(".pop").forEach(p=>p.remove());}
document.addEventListener("click",e=>{
  if(!e.target.closest(".pop")&&!e.target.closest('[data-act="copy"]'))closePop();},true);

function openCopyMenu(cell,key,srcType){
  closePop();
  const ch=DATA.channels.find(c=>c.key===key);
  const p=document.createElement("div");
  p.className="pop";
  const has=ch.slots[srcType].vault||ch.slots[srcType].live;
  if(!has){
    p.innerHTML='<div class="hint">This slot has no artwork to copy.</div>';
  }else{
    const dests=TYPES.filter(t=>t!==srcType);
    if(!dests.length){
      p.innerHTML='<div class="hint">Only one slot is configured, so there is '+
        'nowhere to copy this to.</div>';
      cell.appendChild(p);
      return;
    }
    p.innerHTML='<div class="hint">Copy this artwork into</div>'+
      dests.map(t=>'<button data-t="'+t+'">'+DATA.labels[t]+'</button>').join("");
    p.addEventListener("click",async ev=>{
      const b=ev.target.closest("button[data-t]"); if(!b)return;
      closePop();
      say("Copying...");
      try{
        const r=await jpost("/api/copy_slot",{keys:[key],source:srcType,targets:[b.dataset.t],overwrite:true});
        say(r.copied?("Copied into "+DATA.labels[b.dataset.t].toLowerCase()+
             ". Check it against the background it will actually appear on, then push."):
             "Nothing to copy from that slot.");
        load();
      }catch(e){say("Copy failed. "+e.message);}
    });
  }
  cell.appendChild(p);
}

// ---- groups panel ----
document.getElementById("groups").addEventListener("click",openGroups);

function openGroups(){
  const gs=DATA.groups||[], pats=(DATA.rules&&DATA.rules.patterns)||[];
  openSheet(
    '<header><h2>Groups to skip</h2><div class="sub">'+
    (gs.length? 'Ticked groups are left out of Back up everything, Fill blanks and the command line. '+
                'Per cell buttons still work on them.'
              : 'Neither server is reporting groups for your channels, so use name patterns below.')+
    '</div></header>'+
    (gs.length?'<div class="grouplist" id="glist">'+gs.map(g=>
      '<label class="grow"><input type="checkbox" data-g="'+esc(g.name)+'"'+(g.excluded?" checked":"")+'>'+
      '<span class="gn">'+esc(g.name)+'</span><span class="gc">'+g.count+'</span></label>').join("")+'</div>':"")+
    '<div class="patbox"><p>Skip by name as well. One rule per line, matched anywhere in the channel name. '+
    'Start a line with re: for a regular expression.</p>'+
    '<textarea id="pats" spellcheck="false" placeholder="24/7&#10;PPV&#10;re:^VOD ">'+esc(pats.join("\n"))+'</textarea>'+
    '<div style="display:flex;gap:10px;margin-top:11px">'+
    '<button class="btn go" id="gsave">Save and reload</button>'+
    '<button class="btn" id="gx">Cancel</button></div></div>',
    "Choose which groups to skip");
  document.getElementById("gx").onclick=closeSheet;
  document.getElementById("gsave").onclick=async()=>{
    const groups=[...document.querySelectorAll('#glist input:checked')].map(i=>i.dataset.g);
    const patterns=document.getElementById("pats").value.split("\n").map(x=>x.trim()).filter(Boolean);
    try{
      await jpost("/api/rules",{groups,patterns});
      closeSheet(); SEL.clear(); await load();
      say(DATA.excluded_count+" channels are now skipped by bulk operations.");
    }catch(e){say("Could not save those rules. "+e.message);}
  };
}

// ---- vault picker ----
let LIB=[];
async function openLibrary(key,type){
  const ch=DATA.channels.find(c=>c.key===key)||{};
  openSheet(
    '<header><h2>Artwork in the vault</h2>'+
    '<div class="sub">Choosing one sets the '+DATA.labels[type].toLowerCase()+' slot for '+esc(ch.name||key)+'. '+
    'Nothing reaches Emby until you push.</div>'+
    '<div style="margin-top:10px;display:flex;gap:10px">'+
    '<input type="search" id="libq" placeholder="Filter by channel name" style="flex:1" aria-label="Filter artwork">'+
    '<button class="btn" id="libx">Close</button></div></header>'+
    '<div class="libgrid" id="libgrid">Loading...</div>',
    "Pick artwork from the vault");
  libTarget=[key,type];                 // after openSheet, which clears stale targets
  document.getElementById("libx").onclick=closeSheet;
  document.getElementById("libq").oninput=e=>drawLibrary(e.target.value.trim().toLowerCase());
  try{ LIB=(await jget("/api/library")).images; drawLibrary(""); }
  catch(e){ document.getElementById("libgrid").textContent="Could not read the vault. "+e.message; }
}
let libTarget=null;
const veilEl=()=>document.getElementById("veil");
const sheetOpen=()=>!veilEl().hidden;
let lastFocus=null;

const FOCUSABLE='a[href],button:not([disabled]),input:not([disabled]),'+
                'textarea:not([disabled]),select:not([disabled]),[tabindex]:not([tabindex="-1"])';

function openSheet(inner,label){
  closePop();
  libTarget=null;                       // never inherit a target from a previous sheet
  const v=veilEl();
  if(!sheetOpen()) lastFocus=document.activeElement;
  v.hidden=false; v.className="veil";
  v.innerHTML='<div class="sheet" role="dialog" aria-modal="true" aria-label="'+label+'">'+
              inner+'<div class="smsg" id="smsg" hidden></div></div>';
  document.body.classList.add("locked");
  v.onclick=e=>{if(e.target===v)closeSheet();};
  const first=v.querySelector(FOCUSABLE);
  if(first) first.focus();
}

function closeSheet(){
  const v=veilEl();
  if(v.hidden) return;
  v.hidden=true; v.className=""; v.innerHTML=""; v.onclick=null;
  document.body.classList.remove("locked");
  libTarget=null;
  if(lastFocus && lastFocus.isConnected) lastFocus.focus();
  lastFocus=null;
}
const closeLibrary=closeSheet;

document.addEventListener("keydown",e=>{
  if(e.key==="Escape"){closePop(); closeSheet(); return;}
  if(e.key!=="Tab" || !sheetOpen()) return;
  const f=[...veilEl().querySelectorAll(FOCUSABLE)].filter(x=>x.offsetParent!==null);
  if(!f.length) return;
  const first=f[0], last=f[f.length-1];
  if(e.shiftKey && document.activeElement===first){e.preventDefault(); last.focus();}
  else if(!e.shiftKey && document.activeElement===last){e.preventDefault(); first.focus();}
});

function drawLibrary(q){
  const g=document.getElementById("libgrid"); if(!g)return;
  const rows=LIB.filter(e=>!q||e.channels.some(c=>c.toLowerCase().includes(q)));
  if(!rows.length){g.innerHTML='<div style="color:var(--ink-dim)">Nothing in the vault matches. Back up some logos first.</div>';return;}
  g.innerHTML=rows.map(e=>
    '<button class="lib" data-sha="'+e.sha+'">'+
    '<div class="swatch"><img loading="lazy" alt="'+esc(e.channels[0])+'" src="/img/lib/'+e.sha+'"></div>'+
    '<div class="cap">'+esc(e.channels.slice(0,2).join(", "))+
      (e.channels.length>2?" +"+(e.channels.length-2):"")+'</div></button>').join("");
  g.onclick=async ev=>{
    const b=ev.target.closest(".lib"); if(!b||!libTarget)return;
    const [k,t]=libTarget;
    const ch=DATA.channels.find(c=>c.key===k)||{};
    try{
      const r=await jpost("/api/assign",{key:k,type:t,sha:b.dataset.sha,
        name:ch.name,id:ch.id,number:ch.number});
      if(!r.ok){say(r.msg);return;}
      closeSheet(); load();
      say("Set from "+r.from+". Select the cell and push it when it looks right.");
    }catch(e){say("Could not assign that. "+e.message);}
  };
}

// Drop artwork straight onto a cell.
document.getElementById("grid").addEventListener("dragover",e=>{
  const c=e.target.closest(".cell"); if(!c)return;
  e.preventDefault(); c.classList.add("drop");});
document.getElementById("grid").addEventListener("dragleave",e=>{
  const c=e.target.closest(".cell"); if(c)c.classList.remove("drop");});
document.getElementById("grid").addEventListener("drop",e=>{
  const c=e.target.closest(".cell"); if(!c)return;
  e.preventDefault(); c.classList.remove("drop");
  const f=e.dataTransfer.files[0]; if(!f)return;
  const [k,t]=c.dataset.id.split("|"); sendFile(k,t,f);});

document.getElementById("picker").addEventListener("change",e=>{
  const f=e.target.files[0]; if(f&&pickTarget)sendFile(pickTarget[0],pickTarget[1],f);
  e.target.value=""; pickTarget=null;});

function sendFile(key,type,file){
  const ch=DATA.channels.find(c=>c.key===key)||{};
  const fr=new FileReader();
  fr.onload=async()=>{
    try{
      await jpost("/api/vault_set",{key,type,name:ch.name,id:ch.id,number:ch.number,
        content_type:file.type||"image/png",data:fr.result.split(",")[1]});
      say("Stored "+file.name+" as the vault copy. Select the cell and push it to apply.");
      load();
    }catch(err){say("Could not store that file. "+err.message);}
  };
  fr.readAsDataURL(file);
}

function staged(kind){
  const out=[];
  for(const id of SEL){
    const i=id.lastIndexOf("|"), k=id.slice(0,i), t=id.slice(i+1);
    const ch=BYKEY[k]; if(!ch) continue;
    const s=ch.slots[t]; if(!s) continue;
    if(kind==="save"){ if(s.live) out.push({key:k,type:t}); continue; }
    // The two destinations are pushed separately, so each push takes only
    // the cells that belong to it.
    if(!s.vault) continue;
    if(kind==="pushdis" ? t===DIS_TYPE : t!==DIS_TYPE) out.push({key:k,type:t});
  }
  return out;
}

document.getElementById("push").addEventListener("click",async()=>{
  const items=staged("push");
  const dropped=SEL.size-items.length;
  if(!items.length){say("None of the selected cells hold vault artwork to push.");return;}
  say("Pushing "+items.length+" to Emby"+(dropped?" ("+dropped+" skipped, no vault artwork)":"")+"...");
  try{
    const r=await jpost("/api/restore",{items,force:true});
    const bad=r.results.filter(x=>!x.ok);
    say("Pushed "+(r.results.length-bad.length)+" of "+r.results.length+
        (bad.length?". Failed: "+bad.map(b=>b.key+" "+b.type+" ("+b.msg+")").join(", "):"."));
    SEL.clear(); load();
  }catch(e){say("Push failed. "+e.message);}
});

document.getElementById("pushdis").addEventListener("click",async()=>{
  const items=staged("pushdis");
  if(!items.length){say("Select a Dispatcharr cell holding vault artwork first.");return;}
  say("Pushing "+items.length+" to Dispatcharr...");
  try{
    const r=await jpost("/api/push_dispatcharr",{items,force:true});
    const bad=r.results.filter(x=>!x.ok);
    say("Pushed "+(r.results.length-bad.length)+" of "+r.results.length+" to Dispatcharr. "+
        (bad.length?"Failed: "+bad.map(b=>b.key+" ("+b.msg+")").join(", ")
                   :"Emby picks these up on its next guide refresh."));
    SEL.clear(); load();
  }catch(e){say("Push to Dispatcharr failed. "+e.message);}
});

document.getElementById("save").addEventListener("click",async()=>{
  const items=staged("save");
  const dropped=SEL.size-items.length;
  if(!items.length){say("None of the selected cells have server artwork to save.");return;}
  say("Saving "+items.length+" to the vault"+(dropped?" ("+dropped+" skipped, nothing on the server)":"")+"...");
  try{const r=await jpost("/api/backup",{items});
    say("Saved "+r.saved+", skipped "+r.failed+".");SEL.clear();load();}
  catch(e){say("Save failed. "+e.message);}
});

document.getElementById("clear").addEventListener("click",()=>{SEL.clear();render();});

document.getElementById("fill").addEventListener("click",async()=>{
  const rows=DATA.channels.filter(visible);
  const keys=rows.filter(c=>TYPES.some(t=>t!=="Primary"&&!c.slots[t].vault)).map(c=>c.key);
  if(!keys.length){say("Every channel on screen already has artwork in every other slot.");return;}
  say("Copying Primary into empty slots for "+keys.length+" channels...");
  try{
    const r=await jpost("/api/copy_slot",{keys,source:"Primary",overwrite:false});
    say("Filled "+r.copied+" empty slots. "+r.no_source+" channels had no Primary to copy. "+
        "Switch the preview to Dark and check them before pushing.");
    await load();
  }catch(e){say("Fill failed. "+e.message);}
});

document.getElementById("deep").addEventListener("click",async()=>{
  DEEP=true;
  say("Checking every image slot directly. Slower, but it catches logos Emby leaves out of the channel list...");
  await load();
  say("Deep scan done. Slots are now read from Emby itself rather than its summary.");
});

document.getElementById("backupAll").addEventListener("click",async()=>{
  const where=[DATA.emby?"Emby":null,DATA.dispatcharr?"Dispatcharr":null]
    .filter(Boolean).join(" and ");
  say("Reading every logo out of "+where+". This takes a moment on a large guide...");
  try{const r=await jpost("/api/backup",{});say("Vault now holds "+r.saved+" images. "+r.failed+" could not be read.");load();}
  catch(e){say("Backup failed. "+e.message);}
});

for(const b of document.querySelectorAll("[data-bg]")){
  b.addEventListener("click",()=>{
    document.body.dataset.bg=b.dataset.bg;
    document.querySelectorAll("[data-bg]").forEach(x=>x.setAttribute("aria-pressed",x===b));
  });
}
for(const b of document.querySelectorAll("[data-view=show]")){
  b.addEventListener("click",()=>{
    SHOW=b.dataset.v;
    document.querySelectorAll("[data-view=show]").forEach(x=>x.setAttribute("aria-pressed",x===b));
    render();
  });
}
let qt; document.getElementById("q").addEventListener("input",e=>{
  clearTimeout(qt); qt=setTimeout(()=>{Q=e.target.value.trim().toLowerCase();render();},160);});

load();
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------

def configure(args):
    STATE["base"] = (args.url or os.environ.get("EMBY_URL") or "").rstrip("/")
    STATE["key"] = args.key or os.environ.get("EMBY_API_KEY")
    STATE["vault"] = args.vault
    if STATE["base"] and not STATE["key"]:
        raise SystemExit("EMBY_URL is set but EMBY_API_KEY is not.")
    if STATE["key"] and not STATE["base"]:
        raise SystemExit("EMBY_API_KEY is set but EMBY_URL is not.")

    STATE["dis_base"] = (getattr(args, "dispatcharr_url", None)
                         or os.environ.get("DISPATCHARR_URL") or "").rstrip("/")
    STATE["dis_key"] = (getattr(args, "dispatcharr_key", None)
                        or os.environ.get("DISPATCHARR_API_KEY"))
    STATE["dis_user"] = (getattr(args, "dispatcharr_user", None)
                         or os.environ.get("DISPATCHARR_USER"))
    STATE["dis_pass"] = (getattr(args, "dispatcharr_pass", None)
                         or os.environ.get("DISPATCHARR_PASS"))
    if STATE["dis_base"] and not (STATE["dis_key"] or STATE["dis_user"]):
        raise SystemExit(
            "DISPATCHARR_URL is set but no credentials are. Set "
            "DISPATCHARR_API_KEY, or DISPATCHARR_USER and DISPATCHARR_PASS.")

    # Either server on its own is a complete setup; neither is not.
    if not emby_enabled() and not dis_enabled():
        raise SystemExit(
            "No server configured. Set EMBY_URL and EMBY_API_KEY for Emby, or "
            "DISPATCHARR_URL with DISPATCHARR_API_KEY for Dispatcharr, or both.")

    # A bind mounted vault owned by another user is the usual Docker snag, and
    # it would otherwise surface as a traceback on the first write.
    try:
        os.makedirs(STATE["vault"], exist_ok=True)
    except OSError as e:
        raise SystemExit("Cannot create the vault at {}: {}".format(
            STATE["vault"], e))
    if not os.access(STATE["vault"], os.W_OK | os.X_OK):
        raise SystemExit(
            "The vault at {} is not writable by this user (uid {}). In Docker, "
            "either chown that directory on the host or set PUID and PGID to "
            "match its owner.".format(os.path.abspath(STATE["vault"]),
                                      getattr(os, "geteuid", lambda: "?")()))


def cmd_serve(args):
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    url = "http://{}:{}".format(
        "localhost" if args.host in ("0.0.0.0", "") else args.host, args.port)
    if emby_enabled():
        print("Emby      {}".format(STATE["base"]))
    if dis_enabled():
        print("Dispatch  {}".format(STATE["dis_base"]))
    print("Vault     {}".format(os.path.abspath(STATE["vault"])))
    print("Interface {}".format(url))
    print("Ctrl+C to stop.")
    if args.open:
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


def cmd_backup(args):
    r = do_backup()
    print("Saved {} images, {} could not be read.".format(r["saved"], r["failed"]))
    print("Vault: {}".format(os.path.abspath(STATE["vault"])))


def cmd_fill(args):
    st = build_state()
    slots = st["types"]
    if len(slots) < 2:
        raise SystemExit(
            "Only one slot is configured ({}), so there is nothing to fill from "
            "it. Configure both servers to copy artwork between slots."
            .format(TYPE_LABEL[slots[0]] if slots else "none"))
    source = args.source if args.source in slots else slots[0]
    others = [t for t in slots if t != source]
    keys = [ch["key"] for ch in st["channels"] if not ch["excluded"]
            and (args.overwrite or any(not ch["slots"][t]["vault"] for t in others))]
    r = do_copy_slot(keys, source=source, overwrite=args.overwrite)
    print("Copied {} slots, skipped {} already filled, {} channels had no {}."
          .format(r["copied"], r["skipped"], r["no_source"], TYPE_LABEL[source]))
    print("Nothing has been pushed anywhere yet. Review, then run one of:")
    if emby_enabled():
        print("  restore --target emby --force      push to Emby")
    if dis_enabled():
        print("  restore --target dispatcharr       push to Dispatcharr")


def cmd_groups(args):
    st = build_state()
    if not st["groups"]:
        print("Neither server is reporting groups. Your M3U may not carry "
              "group titles.")
        print("Use name patterns in the web interface instead.")
        return
    print("{:<40} {:>7}  {}".format("Group", "Channels", "State"))
    for g in st["groups"]:
        print("{:<40} {:>7}  {}".format(
            g["name"][:40], g["count"], "excluded" if g["excluded"] else ""))
    pats = st["rules"].get("patterns") or []
    if pats:
        print("\nName patterns excluded: {}".format(", ".join(pats)))
    print("\n{} channels are excluded from bulk operations.".format(st["excluded_count"]))


def cmd_exclude(args):
    r = read_rules()
    r["groups"] = sorted(set(r["groups"]) | set(args.group))
    write_rules(r)
    print("Excluded: {}".format(", ".join(args.group)))
    cmd_groups(args)


def cmd_include(args):
    r = read_rules()
    r["groups"] = [g for g in r["groups"] if g not in args.group]
    write_rules(r)
    print("Included again: {}".format(", ".join(args.group)))
    cmd_groups(args)


def cmd_status(args):
    st = build_state()
    slots = st["types"]
    if st.get("emby_error"):
        print("Emby unreachable: {}".format(st["emby_error"]))
    if st.get("dispatcharr_error"):
        print("Dispatcharr unreachable: {}".format(st["dispatcharr_error"]))
    print("Vault updated: {}".format(st["manifest"]["updated"] or "never"))

    print("\n{:<10}{}".format("", "".join(
        "{:>14}".format(TYPE_SHORT[t]) for t in slots)))
    for k in ("match", "differs", "unsaved", "gone", "orphan", "empty"):
        row = [sum(1 for ch in st["channels"] if ch["slots"][t]["status"] == k)
               for t in slots]
        print("{:<10}{}".format(k, "".join("{:>14}".format(n) for n in row)))

    drift = [(ch["name"], t) for ch in st["channels"] for t in slots
             if ch["slots"][t]["status"] in ("differs", "gone")]
    if drift:
        print("\nChanged since backup:")
        for name, t in drift:
            print("  {:<38} {}".format(name[:38], TYPE_LABEL[t]))


def restore_targets(st, slots, force):
    targets, why = [], []
    for ch in st["channels"]:
        if ch["excluded"]:
            continue
        for t in slots:
            s = ch["slots"][t]
            if not s["vault"]:
                continue
            if force or s["status"] in ("differs", "gone"):
                targets.append((ch["key"], t))
                why.append((ch["name"], t, s["status"]))
    return targets, why


def cmd_restore(args):
    """Push the vault out. Emby and Dispatcharr are separate destinations."""
    # With both servers configured the default stays Emby, so existing timers
    # behave as they always have. With only one, that one is the default.
    target = args.target or ("emby" if emby_enabled() else "dispatcharr")
    to_emby = target in ("emby", "both")
    to_dis = target in ("dispatcharr", "both")
    if to_emby and not emby_enabled():
        raise SystemExit(
            "Emby is not configured. Set EMBY_URL and EMBY_API_KEY, or pass "
            "--url and --key.")
    if to_dis and not dis_enabled():
        raise SystemExit(
            "Dispatcharr is not configured. Set DISPATCHARR_URL and either "
            "DISPATCHARR_API_KEY or DISPATCHARR_USER and DISPATCHARR_PASS.")

    st = build_state()
    slots = (IMAGE_TYPES if to_emby else []) + ([DISPATCHARR] if to_dis else [])
    targets, why = restore_targets(st, slots, args.force)

    if args.preview:
        print("Would push {} images:".format(len(targets)))
        for name, t, s in why:
            print("  {:<38} {:<18} {}".format(name[:38], TYPE_LABEL[t], s))
        print("\nPreview only. Drop --preview to apply.")
        return

    if not targets:
        print("Nothing to restore.")
        return

    results = []
    if to_emby:
        results += do_restore([(k, t) for k, t in targets if t != DISPATCHARR],
                              force=args.force)
    if to_dis:
        results += do_push_dispatcharr(
            [k for k, t in targets if t == DISPATCHARR], force=args.force)

    ok = 0
    for r in results:
        if r["ok"]:
            ok += 1
        else:
            print("  failed  {} {}  ({})".format(r["key"], r["type"], r["msg"]))
    print("Pushed {} of {}.".format(ok, len(results)))
    if to_dis and ok:
        print("Dispatcharr logos are set as overrides where the channel was "
              "auto created, so an M3U refresh will not undo them.")


def main():
    p = argparse.ArgumentParser(description="Emby channel logo vault.")
    p.add_argument("--url", help="Emby base URL (or EMBY_URL)")
    p.add_argument("--key", help="Emby API key (or EMBY_API_KEY)")
    p.add_argument("--vault", default=os.environ.get("EMBY_LOGO_VAULT", "./emby_logo_vault"))
    p.add_argument("--dispatcharr-url", help="Dispatcharr base URL (or DISPATCHARR_URL)")
    p.add_argument("--dispatcharr-key", help="Dispatcharr API key (or DISPATCHARR_API_KEY)")
    p.add_argument("--dispatcharr-user", help="Dispatcharr username (or DISPATCHARR_USER)")
    p.add_argument("--dispatcharr-pass", help="Dispatcharr password (or DISPATCHARR_PASS)")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="Run the web interface (default)")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8077)
    s.add_argument("--open", action="store_true", help="Open a browser on start")

    sub.add_parser("backup", help="Save every logo to the vault")
    sub.add_parser("groups", help="List channel groups and which are excluded")
    x = sub.add_parser("exclude", help="Stop backing up one or more groups")
    x.add_argument("group", nargs="+")
    i = sub.add_parser("include", help="Start backing up one or more groups again")
    i.add_argument("group", nargs="+")
    f = sub.add_parser("fill", help="Copy one slot into the others in the vault")
    f.add_argument("--source", default="Primary", choices=VAULT_SLOTS,
                   help="Slot to copy from (default: Primary)")
    f.add_argument("--overwrite", action="store_true",
                   help="Also replace slots that already hold artwork")
    sub.add_parser("status", help="Report drift, change nothing")
    r = sub.add_parser("restore", help="Push vault logos back to a server")
    r.add_argument("--target", default=None,
                   choices=["emby", "dispatcharr", "both"],
                   help="Where to push (default: emby, or the only server configured)")
    r.add_argument("--preview", action="store_true")
    r.add_argument("--force", action="store_true")

    args = p.parse_args()
    if not args.cmd:
        args.cmd = "serve"
        args.host, args.port, args.open = "0.0.0.0", 8077, False
    configure(args)
    {"serve": cmd_serve, "backup": cmd_backup, "fill": cmd_fill,
     "groups": cmd_groups, "exclude": cmd_exclude, "include": cmd_include,
     "status": cmd_status, "restore": cmd_restore}[args.cmd](args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except RuntimeError as e:
        raise SystemExit(str(e))
