#!/usr/bin/env python3
"""Merge new pages/line_positions entries from repo layout into install dir layout.

Adds only keys that are absent — never overwrites existing user-edited positions.
Called by the deploy script: merge_layout.py <repo_layout> <install_layout>
"""
import json
import os
import sys

if len(sys.argv) != 3:
    print("Usage: merge_layout.py <repo_layout> <install_layout>", file=sys.stderr)
    sys.exit(1)

repo_path, inst_path = sys.argv[1], sys.argv[2]

if not os.path.exists(inst_path):
    sys.exit(0)

with open(repo_path) as f:
    repo = json.load(f)
with open(inst_path) as f:
    inst = json.load(f)

changed = False

# The calendar page gained a location line in the middle. An older four-entry
# layout ends with the "Then: …" line, so insert rather than append.
cal_repo = repo.get("line_positions", {}).get("calendar")
cal_inst = inst.get("line_positions", {}).get("calendar")
if (isinstance(cal_repo, list) and isinstance(cal_inst, list)
        and len(cal_repo) == 5 and len(cal_inst) == 4):
    cal_inst.insert(3, cal_repo[3])
    changed = True
    print("  Added the location line to line_positions.calendar")

for section in ("pages", "line_positions"):
    for key, val in repo.get(section, {}).items():
        if key not in inst.get(section, {}):
            inst.setdefault(section, {})[key] = val
            changed = True
            print(f"  Added {section}.{key}")
        elif (section == "line_positions"
              and isinstance(val, list)
              and isinstance(inst[section][key], list)
              and len(val) > len(inst[section][key])):
            # Repo added more lines to an existing page — append only the new
            # entries so user-edited positions for existing lines are preserved.
            new_entries = val[len(inst[section][key]):]
            inst[section][key].extend(new_entries)
            changed = True
            print(f"  Extended {section}.{key} with {len(new_entries)} new line(s)")

if changed:
    tmp = inst_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(inst, f, indent=2)
        f.flush()
        os.fsync(f.fileno())   # on the card before it replaces the old one
    os.replace(tmp, inst_path)
    print("  work_layout.json updated.")
else:
    print("  work_layout.json already up to date.")
