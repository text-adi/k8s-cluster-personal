#!/usr/bin/env python3
"""Check inventory variables against the installed kubespray collection.

Kubespray silently ignores variables it does not know, so a typo is a no-op.
For every variable that `ansible-inventory` resolves for the hosts, report:

  UNKNOWN  - not referenced anywhere in kubespray roles/playbooks (no effect)
  DEFAULT  - equal to kubespray's default value (safe to remove)
  OK       - known and overrides the default
  LOCAL    - not kubespray's, but used by this repo's own roles/playbooks

Usage:
  scripts/check_kubespray_vars.py [-i INVENTORY] [--kubespray PATH] [--all]
  docker compose run --rm ansible python scripts/check_kubespray_vars.py -i /inventory
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
DEFAULT_KUBESPRAY = (
    Path.home() / ".ansible/collections/ansible_collections/kubernetes_sigs/kubespray"
)
TEXT_SUFFIXES = {".yml", ".yaml", ".j2", ".py", ".sh", ".json", ".toml", ".cfg"}
# Ansible connection/magic variables: never kubespray's concern.
IGNORED_PREFIXES = ("ansible_",)
IGNORED = {"inventory_file", "inventory_dir", "groups", "group_names", "omit"}


class _AnsibleLoader(yaml.SafeLoader):
    """SafeLoader that tolerates Ansible tags like !unsafe / !vault."""


_AnsibleLoader.add_multi_constructor(
    "!", lambda loader, suffix, node: loader.construct_scalar(node)
    if isinstance(node, yaml.ScalarNode) else None
)


def read_corpus(paths: list[Path]) -> str:
    chunks = []
    for root in paths:
        if not root.exists():
            continue
        files = [root] if root.is_file() else root.rglob("*")
        for f in files:
            if f.is_file() and f.suffix in TEXT_SUFFIXES:
                try:
                    chunks.append(f.read_text(errors="ignore"))
                except OSError:
                    pass
    return "\n".join(chunks)


def load_defaults(kubespray: Path) -> dict[str, list]:
    """var name -> list of default values found in roles/**/defaults|vars."""
    found: dict[str, list] = defaultdict(list)
    for f in (kubespray / "roles").rglob("*"):
        if not (f.is_file() and f.suffix in {".yml", ".yaml"}):
            continue
        if "defaults" not in f.parts and "vars" not in f.parts:
            continue
        try:
            data = yaml.load(f.read_text(), Loader=_AnsibleLoader)
        except yaml.YAMLError:
            continue
        if isinstance(data, dict):
            for k, v in data.items():
                found[k].append(v)
    return found


def is_templated(value) -> bool:
    return "{{" in json.dumps(value, default=str)


def normalize(value):
    # ansible-inventory leaves ini values as strings in some cases ("False").
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    return value


# Kubespray builds k8s_cluster at runtime (roles/dynamic_groups, group_by), so
# a plain `ansible-inventory` would not apply group_vars/k8s_cluster/*.
DYNAMIC_GROUPS = "[k8s_cluster:children]\nkube_control_plane\nkube_node\ncalico_rr\n"


def inventory_vars(inventory: str) -> dict[str, dict]:
    """var name -> {json(value): [hosts]} as resolved by ansible-inventory."""
    with tempfile.NamedTemporaryFile("w", suffix=".ini") as extra:
        extra.write(DYNAMIC_GROUPS)
        extra.flush()
        out = subprocess.run(
            ["ansible-inventory", "-i", inventory, "-i", extra.name, "--list"],
            check=True, capture_output=True, text=True,
        ).stdout
    hostvars = json.loads(out).get("_meta", {}).get("hostvars", {})
    result: dict[str, dict] = defaultdict(lambda: defaultdict(list))
    for host, hvars in hostvars.items():
        for k, v in hvars.items():
            if k in IGNORED or k.startswith(IGNORED_PREFIXES):
                continue
            result[k][json.dumps(v, sort_keys=True, default=str)].append(host)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-i", "--inventory", default=str(REPO / "inventory"))
    ap.add_argument("--kubespray", default=os.environ.get("KUBESPRAY_PATH", DEFAULT_KUBESPRAY))
    ap.add_argument("--all", action="store_true", help="also print OK/LOCAL lines")
    args = ap.parse_args()

    kubespray = Path(args.kubespray)
    if not (kubespray / "roles").is_dir():
        print(f"kubespray not found at {kubespray} (use --kubespray or KUBESPRAY_PATH)", file=sys.stderr)
        return 2

    ks_corpus = read_corpus([kubespray / "roles", kubespray / "playbooks"])
    local_corpus = read_corpus([REPO / "roles", REPO / "playbook"] + list(REPO.glob("*.yml")))
    defaults = load_defaults(kubespray)
    variables = inventory_vars(args.inventory)

    counts: dict[str, int] = defaultdict(int)
    for name in sorted(variables):
        pattern = re.compile(rf"(?<![\w.]){re.escape(name)}(?!\w)")
        values = variables[name]

        if pattern.search(ks_corpus):
            plain = [d for d in defaults.get(name, []) if not is_templated(d)]
            same = plain and all(
                normalize(json.loads(v)) == normalize(d) for v in values for d in plain
            )
            status = "DEFAULT" if same else "OK"
        elif pattern.search(local_corpus):
            status = "LOCAL"
        else:
            status = "UNKNOWN"

        counts[status] += 1
        if status in {"UNKNOWN", "DEFAULT"} or args.all:
            hosts = sorted({h for hs in values.values() for h in hs})
            shown = ", ".join(hosts[:4]) + (f" +{len(hosts) - 4}" if len(hosts) > 4 else "")
            default = defaults.get(name)
            extra = f"  default={json.dumps(default[0], default=str)}" if default else ""
            print(f"{status:8} {name}  [{shown}]{extra}")

    print("\n" + "  ".join(f"{k}={counts[k]}" for k in ("OK", "DEFAULT", "LOCAL", "UNKNOWN")))
    return 1 if counts["UNKNOWN"] else 0


if __name__ == "__main__":
    sys.exit(main())
