# 🔍 HA Orphaned Entity Scanner

A Python script that scans your Home Assistant configuration for **entity references that no longer exist** — and generates an interactive HTML report with direct links into the HA editor.

![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=flat-square)
![Home Assistant](https://img.shields.io/badge/Home%20Assistant-compatible-41BDF5?style=flat-square&logo=home-assistant)
![License](https://img.shields.io/badge/license-MIT-green?style=flat-square)

---

## The Problem

Over time, Home Assistant configurations accumulate references to entities that have since been renamed, deleted, or migrated. These stale references cause silent failures in automations, broken dashboard cards, and scripts that do nothing — and they're tedious to hunt down manually.

## What It Does

- Fetches all **currently active entities** from the HA REST API
- Recursively scans your config directory for entity references in:
  - **Automations** (`automations.yaml`, `automation/*.yaml`)
  - **Scripts** (`scripts.yaml`, `scripts/*.yaml`)
  - **Dashboards** (`.storage/lovelace*`, `ui-lovelace.yaml`, `dashboards/*.yaml`)
  - **Scenes** (`scenes.yaml`, `scenes/*.yaml`)
  - **Groups** (`groups.yaml`, `configuration.yaml`)
- Filters out false positives — service calls (`button.press`), trigger platforms (`light.turned_off`), and template conditions (`light.is_on`) are **not** reported as orphans
- Generates a dark-themed **interactive HTML report** with filtering, search, and sortable columns
- Each row includes a direct **Open ↗** link into the HA editor

## Report Features

| Feature | Details |
|---|---|
| **Sortable columns** | Click any column header to sort (▲/▼), numeric sort on Line column |
| **Type filter** | Filter by `automation`, `script`, `dashboard`, `scene`, `group` |
| **Search** | Live search across entity ID, name, file, and context |
| **Edit links** | Direct links to `/config/automation/edit/{id}` etc. |
| **Line numbers** | Exact line in the YAML file where the reference appears |
| **Automation name** | Shows the `alias` of the automation or key of the script |

---

## Requirements

- Python 3.10+
- PyYAML
- Network access to your HA instance (REST API on port 8123)
- A [Long-Lived Access Token](https://www.home-assistant.io/docs/authentication/#your-account-profile)

Install PyYAML:

```bash
# Debian / Ubuntu
sudo apt install python3-yaml

# Or via pip
pip install pyyaml
```

---

## Usage

### Quick start

```bash
python ha_orphan_scanner.py \
  --url http://homeassistant.local:8123 \
  --token YOUR_LONG_LIVED_TOKEN
```

### With a locally synced config directory

```bash
python ha_orphan_scanner.py \
  --url http://homeassistant.local:8123 \
  --token YOUR_LONG_LIVED_TOKEN \
  --config ./ha_config \
  --output report.html
```

### All options

| Option | Default | Description |
|---|---|---|
| `--url` | *(required)* | HA base URL for the REST API |
| `--token` | *(required)* | Long-lived access token |
| `--config` | `/config` | Path to the HA config directory |
| `--output` | `orphan_report.html` | Output HTML report filename |

---

## Getting the Config Files onto Your Machine

Since Home Assistant OS does not support `scp --exclude`, use `rsync` to copy the config while skipping databases, audio, and image files:

```bash
rsync -av --progress \
  --exclude='*.db' \
  --exclude='*.db-shm' \
  --exclude='*.db-wal' \
  --exclude='*.mp3' --exclude='*.wav' --exclude='*.ogg' --exclude='*.m4a' --exclude='*.flac' \
  --exclude='*.jpg' --exclude='*.jpeg' --exclude='*.png' --exclude='*.gif' --exclude='*.webp' \
  --exclude='*.mp4' --exclude='*.mkv' --exclude='*.mov' \
  -e 'ssh -p 22' \
  root@homeassistant.local:/config/ ./ha_config/
```

If `rsync` is not available on the HA host (common with HAOS), use the tar-over-SSH approach:

```bash
ssh root@homeassistant.local \
  "tar czf - --exclude='*.db' --exclude='*.db-shm' --exclude='*.db-wal' \
              --exclude='*.mp3' --exclude='*.wav' --exclude='*.ogg' \
              --exclude='*.jpg' --exclude='*.jpeg' --exclude='*.png' \
              /config" \
  | tar xzf - -C ./ha_config/
```

Then run the scanner pointing to the local copy:

```bash
export HA_TOKEN="your_token_here"

python ha_orphan_scanner.py \
  --url http://homeassistant.local:8123 \
  --token $HA_TOKEN \
  --config ./ha_config
```

> **Note:** The script still connects to the live HA API for the entity list — only the config files are read locally.

---

## How It Works

### Entity extraction

The scanner uses `yaml.compose()` (PyYAML's node-tree API) instead of `yaml.safe_load()`, which preserves exact **line numbers** for every value in the file.

It walks the node tree and extracts strings that look like entity IDs (`domain.object_id`) from:
- Explicit entity keys: `entity_id:`, `entity:`, `entities:`
- Free-form strings and Jinja2 templates

### False positive filtering

Two layers prevent service calls and trigger expressions from being reported as orphans:

**Exact blocklist** — known HA service action names:
```
trigger, turn_on, turn_off, toggle, press, snapshot, increment,
reload, start, stop, pause, lock, unlock, arm_away, disarm, …
```

**Regex pattern filter** — covers trigger platforms and template conditions by suffix:
```
is_on, is_off, turned_on, turned_off, *_changed, *_triggered,
opened, closed, locked, unlocked, detected, cleared, …
```

### Edit URL construction

| Source type | Edit URL |
|---|---|
| automation | `{base}/config/automation/edit/{id}` |
| script | `{base}/config/script/edit/{id}` |
| scene | `{base}/config/scene/edit/{id}` |
| dashboard | `{base}/config/lovelace/dashboards` |
| group | — *(no HA UI editor)* |

Automation IDs are read from the `id:` field in `automations.yaml` (set automatically by HA). If the field is missing, the button falls back to the automations overview page.

---

## Example Output

```
→ Fetching entity list from http://homeassistant.local:8123 …
  312 active entities.

→ Scanning config: ./ha_config
  Dashboards:  47 references
  Automations: 389 references
  Scripts:     54 references
  Scenes:      12 references
  Groups:       8 references

→ Total references: 510

→ Orphaned: 6 refs  (4 unique entity IDs)

Orphaned entities:
  ✗  light.old_kitchen_lamp
       automation   Morgenroutine         line 47   (automations.yaml)
       automation   Abend Szene           line 112  (automations.yaml)
  ✗  sensor.deprecated_temp
       automation   Heizungssteuerung     line 203  (automations.yaml)
  ✗  switch.legacy_plug
       script       notify_and_switch     line 18   (scripts.yaml)
  ✗  binary_sensor.shelly_blu_motion_flur_motion
       dashboard    lovelace              line 344  (.storage/lovelace)

→ Writing report: orphan_report.html
  Done!
```

---

## Limitations

- **Jinja2 templates** — entity IDs embedded in complex templates (e.g. dynamically constructed strings like `"sensor." ~ room ~ "_temp"`) cannot be statically resolved and will not be detected
- **`!include` directives** — HA's YAML includes are followed by file glob, but deeply nested includes may be missed
- **UI-managed automations** — automations created entirely through the HA UI are stored in `.storage/` as JSON; the scanner reads these but JSON line numbers are less precise than YAML

## Acknowledgement

Code and documentation were written by the AI `Claude Sonnet 4.6 Adaptive`.

The documentation was also checked manually.
