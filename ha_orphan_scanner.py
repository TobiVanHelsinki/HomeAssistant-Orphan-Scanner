#!/usr/bin/env python3
"""
Home Assistant Orphaned Entity Scanner  (v2)
=============================================
Scans dashboards, automations, and scripts for entity references
that no longer exist in the HA entity registry.

Improvements over v1:
  - Line numbers for every reference
  - Automation alias / script name in results
  - Service calls (button.press, automation.trigger, …) are filtered out
  - Smarter context: shows the parent automation/script name

Usage:
    python ha_orphan_scanner.py --url http://homeassistant.local:8123 --token YOUR_TOKEN
    python ha_orphan_scanner.py --url http://homeassistant.local:8123 --token YOUR_TOKEN \
                                --config ./ha_config --output report.html
"""

import argparse
import json
import os
import re
import sys
import urllib.request
import urllib.error
from pathlib import Path
from typing import NamedTuple, Iterator

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required.  sudo apt install python3-yaml")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

class OrphanRef(NamedTuple):
    entity_id: str
    source_file: str
    source_type: str    # dashboard | automation | script | scene | group
    item_name: str      # automation alias, script key, …
    item_id: str        # raw id for HA edit URL
    line_number: int    # 1-based, 0 = unknown
    context: str        # key: value snippet


# ---------------------------------------------------------------------------
# HA API
# ---------------------------------------------------------------------------

def fetch_ha_entities(base_url: str, token: str) -> set[str]:
    url = base_url.rstrip("/") + "/api/states"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            states = json.loads(resp.read())
        return {s["entity_id"] for s in states}
    except urllib.error.HTTPError as e:
        print(f"ERROR: HA API returned {e.code} – check token and URL.")
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"ERROR: Cannot reach HA at {base_url}: {e.reason}")
        sys.exit(1)


# ---------------------------------------------------------------------------
# Domain / service-call knowledge
# ---------------------------------------------------------------------------

KNOWN_DOMAINS = {
    "alarm_control_panel", "automation", "binary_sensor", "button",
    "calendar", "camera", "climate", "conversation", "counter",
    "cover", "device_tracker", "event", "fan", "group", "humidifier",
    "image", "input_boolean", "input_button", "input_datetime",
    "input_number", "input_select", "input_text", "light", "lock",
    "media_player", "notify", "number", "person", "proximity",
    "remote", "scene", "script", "select", "sensor", "siren",
    "sun", "switch", "tag", "timer", "todo", "update", "vacuum",
    "valve", "wake_word", "water_heater", "weather", "zone",
}

# HA built-in service action names – values like `button.press` or
# `automation.trigger` are service calls, NOT entity references.
KNOWN_SERVICE_ACTIONS = {
    "trigger", "turn_on", "turn_off", "toggle", "press",
    "snapshot", "record", "play_stream",
    "increment", "decrement", "reset",
    "set_value", "set_datetime", "set_level",
    "reload", "reload_config_entry",
    "create", "delete", "update",
    "start", "stop", "pause", "resume", "finish", "cancel",
    "close", "open", "stop",
    "lock", "unlock", "open",
    "enable", "disable",
    "arm_away", "arm_home", "arm_night", "arm_vacation", "arm_custom_bypass", "disarm",
    "play_media", "media_play", "media_pause", "media_stop",
    "media_next_track", "media_previous_track", "media_seek",
    "volume_up", "volume_down", "volume_set", "volume_mute",
    "select_option", "select_next", "select_previous", "select_first", "select_last",
    "set_speed", "oscillate",
    "set_humidity", "set_temperature",
    "set_hvac_mode", "set_preset_mode", "set_swing_mode", "set_fan_mode",
    "turn_aux_heat_on", "turn_aux_heat_off",
    "clean_spot", "locate", "return_to_base", "send_command",
    "speak", "clear_playlist", "shuffle_set", "repeat_set",
    "join", "unjoin", "group",
    "save_persistent_states", "apply",
    "assist", "process",
    "set_motion_detection", "enable_motion_detection", "disable_motion_detection",
}

# Keys whose values are service calls – skip entity extraction here
SERVICE_CALL_KEYS = {"service", "action"}

# Keys whose values are definitely entity IDs
ENTITY_KEYS = {
    "entity_id", "entity", "entities",
    "target_entity_id", "source_entity_id",
    "camera_image",
}

ENTITY_ID_RE = re.compile(r"\b([a-z_]+\.[a-z0-9_]+)\b")

# Patterns for the object_id part that indicate a trigger platform,
# template condition, or state-change event – NOT a real entity reference.
# Examples: light.turned_off, light.is_on, light.brightness_changed
_NON_ENTITY_SUFFIX_RE = re.compile(
    r"^("
    # state / template conditions
    r"is_on|is_off|is_open|is_closed|is_locked|is_unlocked"
    r"|is_available|is_unavailable|is_home|is_not_home"
    # state-change triggers  (turned_on, turned_off, brightness_changed, …)
    r"|turned_on|turned_off|turned_up|turned_down"
    r"|[a-z0-9_]+_changed|[a-z0-9_]+_triggered|[a-z0-9_]+_detected"
    r"|[a-z0-9_]+_cleared|[a-z0-9_]+_exceeded|[a-z0-9_]+_dropped"
    # state-machine events
    r"|opened|closed|locked|unlocked|armed|disarmed|detected|cleared"
    r"|connected|disconnected|charging|not_charging|full|low|critical"
    r"|activated|deactivated|started|stopped|completed|failed|error"
    r")$"
)


def looks_like_entity_id(value: str) -> bool:
    if "." not in value:
        return False
    domain, object_id = value.split(".", 1)
    if domain not in KNOWN_DOMAINS:
        return False
    # Filter explicit service call names (e.g. button.press, automation.trigger)
    if object_id in KNOWN_SERVICE_ACTIONS:
        return False
    # Filter trigger platforms / template conditions (e.g. light.turned_off, light.is_on)
    if _NON_ENTITY_SUFFIX_RE.match(object_id):
        return False
    return True


# ---------------------------------------------------------------------------
# YAML loader that preserves line numbers via the node tree
# ---------------------------------------------------------------------------

def _walk_node(
    node: yaml.Node,
    parent_key: str = "",
    item_name: str = "",
) -> Iterator[tuple[str, int, str]]:
    """
    Recursively walk a PyYAML node tree.
    Yields (entity_id, line_number_1based, context_hint).
    """
    if isinstance(node, yaml.ScalarNode):
        value = node.value
        line = node.start_mark.line + 1

        if parent_key in ENTITY_KEYS:
            # This key explicitly holds entity IDs
            if looks_like_entity_id(value):
                yield value, line, f"{parent_key}: {value}"
        elif parent_key in SERVICE_CALL_KEYS:
            # Skip – this is a service call
            pass
        else:
            # Scan templates and free-form strings
            for m in ENTITY_ID_RE.finditer(value):
                candidate = m.group(1)
                if looks_like_entity_id(candidate):
                    yield candidate, line, f"{parent_key}: …{candidate}…"

    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            if parent_key in ENTITY_KEYS and isinstance(child, yaml.ScalarNode):
                v = child.value
                line = child.start_mark.line + 1
                if looks_like_entity_id(v):
                    yield v, line, f"{parent_key}[]: {v}"
            else:
                yield from _walk_node(child, parent_key, item_name)

    elif isinstance(node, yaml.MappingNode):
        for key_node, val_node in node.value:
            key = key_node.value if isinstance(key_node, yaml.ScalarNode) else ""
            yield from _walk_node(val_node, key, item_name)


def extract_from_node(
    node: yaml.Node,
    item_name: str = "",
) -> list[tuple[str, int, str]]:
    return list(_walk_node(node, item_name=item_name))


def compose_yaml_file(path: Path):
    """Return the PyYAML node tree for a file, or None on error."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.compose(fh)
    except Exception as exc:
        print(f"  WARN: Could not parse {path}: {exc}")
        return None


def load_yaml_file(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except Exception as exc:
        print(f"  WARN: Could not parse {path}: {exc}")
        return None


def find_yaml_files(base: Path, *patterns: str) -> list[Path]:
    results = []
    for pattern in patterns:
        results.extend(sorted(base.rglob(pattern)))
    return results


# ---------------------------------------------------------------------------
# Scanners
# ---------------------------------------------------------------------------

def scan_automations(config_dir: Path) -> list[tuple[str, str, str, str, int, str]]:
    """
    Returns list of (entity_id, file_path, source_type, item_name, line, context).
    item_name is the automation alias or id.
    """
    refs = []
    files = find_yaml_files(config_dir, "automations.yaml", "automation.yaml", "automation/*.yaml")
    for path in files:
        root = compose_yaml_file(path)
        if root is None:
            continue

        # automations.yaml is a list of automation dicts
        entries = root.value if isinstance(root, yaml.SequenceNode) else [root]
        for entry_node in entries:
            if not isinstance(entry_node, yaml.MappingNode):
                continue

            # Extract alias or id for this automation
            item_name = ""
            for k_node, v_node in entry_node.value:
                k = k_node.value if isinstance(k_node, yaml.ScalarNode) else ""
                if k in ("alias", "id") and isinstance(v_node, yaml.ScalarNode):
                    item_name = v_node.value
                    if k == "alias":
                        break

            # Also grab the numeric id for the edit URL
            item_id = ""
            for k_node, v_node in entry_node.value:
                k = k_node.value if isinstance(k_node, yaml.ScalarNode) else ""
                if k == "id" and isinstance(v_node, yaml.ScalarNode):
                    item_id = v_node.value
                    break
            for entity_id, line, context in extract_from_node(entry_node, item_name):
                refs.append((entity_id, str(path), "automation", item_name or path.name, item_id, line, context))

    return refs


def scan_scripts(config_dir: Path) -> list[tuple[str, str, str, str, int, str]]:
    refs = []
    files = find_yaml_files(config_dir, "scripts.yaml", "script.yaml", "scripts/*.yaml")
    for path in files:
        root = compose_yaml_file(path)
        if root is None:
            continue

        # scripts.yaml is a mapping: script_key -> script_def
        if isinstance(root, yaml.MappingNode):
            for key_node, val_node in root.value:
                script_name = key_node.value if isinstance(key_node, yaml.ScalarNode) else ""
                # Try to get the alias inside
                if isinstance(val_node, yaml.MappingNode):
                    for k2, v2 in val_node.value:
                        if isinstance(k2, yaml.ScalarNode) and k2.value == "alias" and isinstance(v2, yaml.ScalarNode):
                            script_name = v2.value
                            break
                for entity_id, line, context in extract_from_node(val_node, script_name):
                    script_key = key_node.value if isinstance(key_node, yaml.ScalarNode) else ""
                    refs.append((entity_id, str(path), "script", script_name, script_key, line, context))
        else:
            # Fallback: list form
            for entity_id, line, context in extract_from_node(root):
                refs.append((entity_id, str(path), "script", path.name, "", line, context))

    return refs


def scan_dashboards(config_dir: Path) -> list[tuple[str, str, str, str, int, str]]:
    refs = []

    def scan_json_storage(fpath: Path):
        try:
            with open(fpath, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            # Use text scan for line numbers in JSON files
            with open(fpath, "r", encoding="utf-8") as fh:
                lines = fh.readlines()
            found = []
            for lineno, line in enumerate(lines, 1):
                for m in ENTITY_ID_RE.finditer(line):
                    candidate = m.group(1)
                    if looks_like_entity_id(candidate):
                        ctx = line.strip()[:100]
                        found.append((candidate, lineno, ctx))
            return found
        except Exception:
            return []

    # .storage/lovelace* files
    storage_dir = config_dir / ".storage"
    if storage_dir.exists():
        for fpath in sorted(storage_dir.glob("lovelace*")):
            for entity_id, line, ctx in scan_json_storage(fpath):
                refs.append((entity_id, str(fpath), "dashboard", fpath.name, "", line, ctx))

    # YAML-mode dashboards
    for path in find_yaml_files(config_dir, "ui-lovelace.yaml", "dashboards/*.yaml", "lovelace/*.yaml"):
        root = compose_yaml_file(path)
        if root is None:
            continue
        for entity_id, line, context in extract_from_node(root):
            refs.append((entity_id, str(path), "dashboard", path.name, "", line, context))

    return refs


def scan_scenes(config_dir: Path) -> list[tuple[str, str, str, str, int, str]]:
    refs = []
    for path in find_yaml_files(config_dir, "scenes.yaml", "scene.yaml", "scenes/*.yaml"):
        root = compose_yaml_file(path)
        if root is None:
            continue
        entries = root.value if isinstance(root, yaml.SequenceNode) else [root]
        for entry_node in entries:
            item_name = ""
            if isinstance(entry_node, yaml.MappingNode):
                for k_node, v_node in entry_node.value:
                    if isinstance(k_node, yaml.ScalarNode) and k_node.value == "name":
                        item_name = v_node.value if isinstance(v_node, yaml.ScalarNode) else ""
                        break
            scene_id = ""
            if isinstance(entry_node, yaml.MappingNode):
                for k_node, v_node in entry_node.value:
                    if isinstance(k_node, yaml.ScalarNode) and k_node.value == "id" and isinstance(v_node, yaml.ScalarNode):
                        scene_id = v_node.value
                        break
            for entity_id, line, context in extract_from_node(entry_node):
                refs.append((entity_id, str(path), "scene", item_name or path.name, scene_id, line, context))
    return refs


def scan_groups(config_dir: Path) -> list[tuple[str, str, str, str, int, str]]:
    refs = []
    config_yaml = config_dir / "configuration.yaml"
    if config_yaml.exists():
        root = compose_yaml_file(config_yaml)
        if isinstance(root, yaml.MappingNode):
            for k_node, v_node in root.value:
                if isinstance(k_node, yaml.ScalarNode) and k_node.value == "group":
                    for entity_id, line, context in extract_from_node(v_node):
                        refs.append((entity_id, str(config_yaml), "group", "configuration.yaml", "", line, context))
    for path in find_yaml_files(config_dir, "groups.yaml", "group.yaml"):
        root = compose_yaml_file(path)
        if root is None:
            continue
        for entity_id, line, context in extract_from_node(root):
            refs.append((entity_id, str(path), "group", path.name, "", line, context))
    return refs


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HA Orphaned Entity Report</title>
<style>
  :root {{
    --bg:#0f1117;--surface:#1a1d27;--surface2:#242736;--border:#2e3247;
    --accent:#6c8dfa;--red:#fa6c8d;--warn:#faad6c;--ok:#6cfaad;
    --text:#e2e6f3;--muted:#7880a0;
    --font:'JetBrains Mono','Fira Code',monospace;
    --sans:system-ui,-apple-system,sans-serif;
  }}
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{background:var(--bg);color:var(--text);font-family:var(--sans);padding:2rem}}
  h1{{font-family:var(--font);font-size:1.5rem;color:var(--accent);margin-bottom:.2rem}}
  .sub{{color:var(--muted);font-size:.8rem;margin-bottom:1.8rem}}
  .stats{{display:flex;gap:1rem;flex-wrap:wrap;margin-bottom:1.8rem}}
  .stat{{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:.9rem 1.4rem;min-width:130px}}
  .sv{{font-size:1.9rem;font-family:var(--font);font-weight:700}}
  .sl{{font-size:.7rem;color:var(--muted);margin-top:.2rem;text-transform:uppercase;letter-spacing:.08em}}
  .sv.red{{color:var(--red)}} .sv.green{{color:var(--ok)}}
  .filters{{display:flex;gap:.5rem;flex-wrap:wrap;margin-bottom:1rem}}
  .fb{{background:var(--surface);border:1px solid var(--border);border-radius:20px;color:var(--text);
       cursor:pointer;font-size:.78rem;padding:.3rem .85rem;transition:all .15s}}
  .fb:hover,.fb.active{{background:var(--accent);border-color:var(--accent);color:#fff}}
  .search{{background:var(--surface);border:1px solid var(--border);border-radius:8px;color:var(--text);
           font-family:var(--font);font-size:.83rem;outline:none;padding:.45rem 1rem;
           width:100%;max-width:420px;margin-bottom:1.2rem;transition:border-color .15s}}
  .search:focus{{border-color:var(--accent)}}
  table{{width:100%;border-collapse:collapse;font-size:.8rem}}
  thead th{{background:var(--surface);border-bottom:2px solid var(--border);color:var(--muted);
            font-family:var(--font);font-size:.68rem;letter-spacing:.08em;padding:.55rem .75rem;
            text-align:left;text-transform:uppercase;position:sticky;top:0;z-index:1;
            cursor:pointer;user-select:none;white-space:nowrap}}
  thead th:hover{{color:var(--text)}}
  thead th.sort-asc::after{{content:' ▲';color:var(--accent)}}
  thead th.sort-desc::after{{content:' ▼';color:var(--accent)}}
  tbody tr{{border-bottom:1px solid var(--border);transition:background .1s}}
  tbody tr:hover{{background:var(--surface)}}
  tbody tr.hidden{{display:none}}
  td{{padding:.5rem .75rem;vertical-align:top}}
  .eid{{font-family:var(--font);color:var(--red);font-size:.8rem}}
  .badge{{display:inline-block;border-radius:4px;font-size:.65rem;font-family:var(--font);
          font-weight:600;letter-spacing:.04em;padding:.12rem .45rem;text-transform:uppercase}}
  .badge-dashboard{{background:#1e2f6e;color:#8ab4f8}}
  .badge-automation{{background:#2d1e6e;color:#c8a8f8}}
  .badge-script{{background:#1e5a2d;color:#8af8b4}}
  .badge-scene{{background:#5a3d1e;color:#f8d08a}}
  .badge-group{{background:#1e4a5a;color:#8ae8f8}}
  .badge-other{{background:#3a3a3a;color:#aaa}}
  .iname{{color:var(--warn);font-family:var(--font);font-size:.78rem}}
  .fp{{color:var(--muted);font-family:var(--font);font-size:.68rem;word-break:break-all}}
  .ln{{color:var(--accent);font-family:var(--font);font-size:.78rem;white-space:nowrap}}
  .ctx{{color:var(--muted);font-family:var(--font);font-size:.68rem;max-width:260px;
        overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
  .ok-banner{{background:#0d2e1a;border:1px solid var(--ok);border-radius:10px;color:var(--ok);
              font-family:var(--font);padding:1.5rem 2rem;text-align:center;font-size:1rem;margin-top:1rem}}
  #no-res{{color:var(--muted);font-size:.9rem;padding:2rem;text-align:center;display:none}}
  .edit-btn{{background:transparent;border:1px solid var(--accent);border-radius:5px;
             color:var(--accent);font-family:var(--font);font-size:.68rem;padding:.18rem .55rem;
             text-decoration:none;white-space:nowrap;transition:all .15s;display:inline-block}}
  .edit-btn:hover{{background:var(--accent);color:#fff}}
  .no-btn{{color:var(--border)}}
</style>
</head>
<body>
<h1>🔍 HA Orphaned Entity Report</h1>
<div class="sub">Generated: {generated_at} &nbsp;·&nbsp; HA: {ha_url} &nbsp;·&nbsp; Config: {config_dir}</div>

<div class="stats">
  <div class="stat"><div class="sv">{total_entities}</div><div class="sl">Active entities</div></div>
  <div class="stat"><div class="sv">{total_refs}</div><div class="sl">References scanned</div></div>
  <div class="stat"><div class="sv {orphan_class}">{total_orphans}</div><div class="sl">Orphaned refs</div></div>
  <div class="stat"><div class="sv">{unique_orphans}</div><div class="sl">Unique orphaned IDs</div></div>
</div>

{content}

<script>
const tbody = document.querySelector('tbody');
let sortCol = -1, sortAsc = true;

function cellText(row, col) {{
  const td = row.querySelectorAll('td')[col];
  return td ? td.textContent.trim().toLowerCase() : '';
}}

function sortTable(col) {{
  const ths = document.querySelectorAll('thead th');
  if (sortCol === col) {{ sortAsc = !sortAsc; }}
  else {{ sortCol = col; sortAsc = true; }}
  ths.forEach((th, i) => th.className = i === col ? (sortAsc ? 'sort-asc' : 'sort-desc') : '');

  // col 3 (Line) is numeric
  const numeric = col === 3;
  const rows = [...tbody.querySelectorAll('tr[data-type]')];
  rows.sort((a, b) => {{
    let va = cellText(a, col), vb = cellText(b, col);
    if (numeric) {{ va = parseInt(va) || 0; vb = parseInt(vb) || 0; return sortAsc ? va-vb : vb-va; }}
    return sortAsc ? va.localeCompare(vb) : vb.localeCompare(va);
  }});
  rows.forEach(r => tbody.appendChild(r));
  applyFilters();
}}

function applyFilters() {{
  const active = [...document.querySelectorAll('.fb.active')].map(b=>b.dataset.type);
  const q = document.getElementById('search').value.toLowerCase();
  let vis = 0;
  tbody.querySelectorAll('tr[data-type]').forEach(r => {{
    const ok = (!active.length || active.includes(r.dataset.type)) &&
               (!q || r.textContent.toLowerCase().includes(q));
    r.classList.toggle('hidden', !ok);
    if(ok) vis++;
  }});
  document.getElementById('no-res').style.display = vis===0 ? 'block' : 'none';
}}

document.querySelectorAll('thead th').forEach((th, i) => th.addEventListener('click', () => sortTable(i)));
document.querySelectorAll('.fb').forEach(b => b.addEventListener('click', () => {{ b.classList.toggle('active'); applyFilters(); }}));
document.getElementById('search').addEventListener('input', applyFilters);
</script>
</body>
</html>"""


# Edit URL patterns per source type
_EDIT_URL_PATTERNS = {
    "automation": "{base}/config/automation/edit/{id}",
    "script":     "{base}/config/script/edit/{id}",
    "scene":      "{base}/config/scene/edit/{id}",
    "dashboard":  "{base}/config/lovelace/dashboards",
}

def build_edit_url(base_url: str, source_type: str, item_id: str) -> str:
    """Return the HA frontend edit URL for an item, or empty string if not available."""
    if not base_url:
        return ""
    pattern = _EDIT_URL_PATTERNS.get(source_type, "")
    if not pattern:
        return ""
    if "{id}" in pattern and not item_id:
        # No id available – link to the overview page instead
        pattern = pattern.split("/edit/")[0]
    return pattern.format(base=base_url.rstrip("/"), id=item_id)


def build_html_report(
    orphans: list[OrphanRef],
    total_entities: int,
    total_refs: int,
    ha_url: str,
    config_dir: str,
    base_url: str = "",
) -> str:
    from datetime import datetime

    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_orphans = len(orphans)
    unique_orphan_ids = len({o.entity_id for o in orphans})
    orphan_class = "red" if total_orphans > 0 else "green"

    if not orphans:
        content = '<div class="ok-banner">✅ No orphaned entity references found. All good!</div>'
    else:
        types_present = sorted({o.source_type for o in orphans})
        filter_btns = "".join(
            f'<button class="fb" data-type="{t}">{t.capitalize()}</button>'
            for t in types_present
        )
        rows = []
        for o in sorted(orphans, key=lambda x: (x.entity_id, x.source_type, x.line_number)):
            ctx = o.context.replace("<", "&lt;").replace(">", "&gt;")
            fp  = o.source_file.replace("<", "&lt;").replace(">", "&gt;")
            ln  = str(o.line_number) if o.line_number else "–"
            edit_url = build_edit_url(base_url, o.source_type, o.item_id)
            btn = (f'<a class="edit-btn" href="{edit_url}" target="_blank">Open ↗</a>'
                   if edit_url else '<span class="no-btn">—</span>')
            rows.append(
                f'<tr data-type="{o.source_type}">'
                f'<td><span class="eid">{o.entity_id}</span></td>'
                f'<td><span class="badge badge-{o.source_type}">{o.source_type}</span></td>'
                f'<td><span class="iname">{o.item_name}</span></td>'
                f'<td class="ln">:{ln}</td>'
                f'<td class="fp">{fp}</td>'
                f'<td class="ctx" title="{ctx}">{ctx}</td>'
                f'<td>{btn}</td>'
                f'</tr>'
            )
        content = f"""
<div class="filters">
  <span style="color:var(--muted);font-size:.78rem;align-self:center;margin-right:.2rem">Filter:</span>
  {filter_btns}
</div>
<input id="search" class="search" placeholder="Search entity, automation name, file …" type="text">
<table>
  <thead><tr>
    <th>Entity ID</th><th>Type</th><th>Name / Alias</th><th>Line</th><th>File</th><th>Context</th><th></th>
  </tr></thead>
  <tbody>{''.join(rows)}</tbody>
</table>
<div id="no-res">No matching results</div>"""

    return HTML_TEMPLATE.format(
        generated_at=generated_at, ha_url=ha_url, config_dir=config_dir,
        total_entities=total_entities, total_refs=total_refs,
        total_orphans=total_orphans, unique_orphans=unique_orphan_ids,
        orphan_class=orphan_class, content=content,
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def detect_source_type(file_path: str) -> str:
    p = file_path.lower()
    if "lovelace" in p or "dashboard" in p or "ui-lovelace" in p: return "dashboard"
    if "automation" in p: return "automation"
    if "script" in p: return "script"
    if "scene" in p: return "scene"
    if "group" in p or "configuration" in p: return "group"
    return "other"


def main() -> None:
    parser = argparse.ArgumentParser(description="Scan HA config for orphaned entity references.")
    parser.add_argument("--url",    required=True, help="HA base URL")
    parser.add_argument("--token",  required=True, help="Long-lived access token")
    parser.add_argument("--config", default="/config", help="Path to HA config directory")
    parser.add_argument("--output", default="orphan_report.html", help="Output HTML file")
    args = parser.parse_args()
    args.base_url = args.url

    config_dir = Path(args.config)
    if not config_dir.exists():
        print(f"ERROR: Config directory not found: {config_dir}")
        sys.exit(1)

    print(f"→ Fetching entity list from {args.url} …")
    active_entities = fetch_ha_entities(args.url, args.token)
    print(f"  {len(active_entities)} active entities.")

    print(f"\n→ Scanning config: {config_dir}")
    all_refs: list[tuple[str, str, str, str, int, str]] = []

    for label, scanner in [
        ("Dashboards",  scan_dashboards),
        ("Automations", scan_automations),
        ("Scripts",     scan_scripts),
        ("Scenes",      scan_scenes),
        ("Groups",      scan_groups),
    ]:
        results = scanner(config_dir)
        print(f"  {label}: {len(results)} references")
        all_refs.extend(results)

    print(f"\n→ Total references: {len(all_refs)}")

    orphans: list[OrphanRef] = []
    seen: set[tuple] = set()
    for entity_id, file_path, source_type, item_name, item_id, line, context in all_refs:
        if entity_id not in active_entities:
            key = (entity_id, file_path, line)
            if key not in seen:
                seen.add(key)
                orphans.append(OrphanRef(entity_id, file_path, source_type, item_name, item_id, line, context))

    unique_ids = {o.entity_id for o in orphans}
    print(f"→ Orphaned: {len(orphans)} refs  ({len(unique_ids)} unique entity IDs)")

    if orphans:
        print("\nOrphaned entities:")
        for eid in sorted(unique_ids):
            occs = [o for o in orphans if o.entity_id == eid]
            print(f"  ✗  {eid}")
            for o in occs:
                print(f"       {o.source_type:12s}  {o.item_name}  line {o.line_number}  ({Path(o.source_file).name})")

    print(f"\n→ Writing report: {args.output}")
    html = build_html_report(orphans, len(active_entities), len(all_refs), args.url, str(config_dir), args.base_url)
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(html)
    print("  Done!")


if __name__ == "__main__":
    main()
