#!/usr/bin/env python3
"""Copy an approved Dev build into the real add-on: app/ and rules.default.yaml, plus any options the Dev
config.yaml has that the real one doesn't (with their schema). Doesn't touch the real add-on's name, slug,
ports, version or changelog: bump those by hand, then commit and push.

    python3 tools/promote_dev.py [--dry-run]
"""
import argparse
import shutil
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEV, MAIN = ROOT / "unifi_fleet_monitor_dev", ROOT / "unifi_fleet_monitor"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    changed = []
    for src in sorted((DEV / "app").glob("*")):
        if src.name == "__pycache__" or src.is_dir():
            continue
        dst = MAIN / "app" / src.name
        if not dst.exists() or dst.read_bytes() != src.read_bytes():
            changed.append(f"app/{src.name}")
            if not a.dry_run:
                shutil.copy2(src, dst)
    for name in ("rules.default.yaml",):
        if (DEV / name).read_bytes() != (MAIN / name).read_bytes():
            changed.append(name)
            if not a.dry_run:
                shutil.copy2(DEV / name, MAIN / name)
    dc, mc = yaml.safe_load((DEV / "config.yaml").read_text()), yaml.safe_load((MAIN / "config.yaml").read_text())
    new = [k for k in dc["options"] if k not in mc["options"]]
    if new:
        changed.append("config.yaml options: " + ", ".join(new))
        if not a.dry_run:
            text = (MAIN / "config.yaml").read_text()
            for k in new:   # insert after daily_digest_hour in both blocks, matching the Dev file
                text = text.replace("  daily_digest_hour: 7\n", f"  daily_digest_hour: 7\n  {k}: {dc['options'][k]}\n", 1)
                text = text.replace("  daily_digest_hour: int(0,23)\n",
                                    f"  daily_digest_hour: int(0,23)\n  {k}: {dc['schema'][k]}\n", 1)
            (MAIN / "config.yaml").write_text(text)
    print(("Would change" if a.dry_run else "Changed") + ":\n  " + "\n  ".join(changed or ["nothing"]))
    print("The real add-on runs main.py's Dev guard only when UFM_DEV is set, so the copied code is safe as-is.")


if __name__ == "__main__":
    main()
