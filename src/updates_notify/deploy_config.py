"""Config merge core for deploy.sh, ported to Python.

Implements the same merge semantics as the historical bash
``merge_config_settings``: preserve host credentials, stamp SCHEMA_VERSION at
the top, place ``# Default:`` reference lines above differing local values,
and rotate timestamped backups. Pure text/file manipulation lives here so it
is unit-testable without shelling out; deploy.sh calls it via
``python3 -m updates_notify.deploy_config merge``.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

from .storage import atomic_write

# Site/host-specific settings that must never be overwritten by source values.
PRESERVED_KEYS = frozenset(
    {
        "NTFY_ALERTS_TOPIC",
        "NTFY_REBOOT_TOPIC",
        "NTFY_CONTROL_TOPIC",
        "NTFY_TOPIC",
        "NTFY_CMD_TOPIC",
        "GROUP_SECRET",
        "GROUP_SECRET_CREATED_DATE",
        "GROUP_SECRET_PREVIOUS",
        "NTFY_VALID_USER",
        "NTFY_TOKEN",
        "HC_PING_URL",
        "SCHEMA_VERSION",
    }
)

PLACEHOLDER_VALUES = frozenset(
    {
        "",
        "your-token-here",
        "your-uuid-here",
        "https://hc-ping.com/your-uuid-here",
        "your-topic-here",
        "your-ntfy-username",
        "your-32-byte-hex-secret-here",
        "your-alerts-topic",
        "your-reboot-topic",
        "your-control-topic",
    }
)

_RE_COMMENTED_ASSIGN = re.compile(r"^[ \t]*#[ \t]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_RE_ASSIGN = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_RE_COMMENT = re.compile(r"^[ \t]*#")
_RE_BLANK = re.compile(r"^[ \t]*$")
_RE_MALFORMED_DEFAULT = re.compile(r"^[ \t]*Default:[ \t]*")
_RE_ARRAY_SPACE = re.compile(r"^([ \t]*[A-Za-z_][A-Za-z0-9_]*=)[ \t]+\((.*)$")
_RE_DEFAULT_LINE = re.compile(
    r"^[ \t]*#[ \t]*Default:[ \t]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$"
)


def is_placeholder_value(val: str) -> bool:
    """Return True if a raw config value is a template placeholder."""
    clean = val.replace('"', "").replace("'", "").strip()
    return clean in PLACEHOLDER_VALUES


def _parse_source(
    source_conf: Path,
) -> tuple[list[str], dict[str, str], dict[str, str], dict[str, bool], dict[str, str]]:
    """Parse the source template into ordered vars and their raw assignments."""
    src_vars: list[str] = []
    src_assign: dict[str, str] = {}
    src_val: dict[str, str] = {}
    src_optional: dict[str, bool] = {}
    src_comments: dict[str, str] = {}

    pending_comment = ""
    for raw_line in source_conf.read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip("\r")

        m = _RE_COMMENTED_ASSIGN.match(line)
        if m:
            vname, val = m.group(1), m.group(2)
            raw_assign = re.sub(r"^[ \t]*#[ \t]*", "", line)
            src_vars.append(vname)
            src_assign[vname] = raw_assign
            src_val[vname] = val
            src_optional[vname] = True
            src_comments[vname] = pending_comment
            pending_comment = ""
            continue

        m = _RE_ASSIGN.match(line)
        if m:
            vname, val = m.group(1), m.group(2)
            raw_assign = re.sub(r"^[ \t]*", "", line)
            src_vars.append(vname)
            src_assign[vname] = raw_assign
            src_val[vname] = val
            src_optional[vname] = False
            src_comments[vname] = pending_comment
            pending_comment = ""
            continue

        if _RE_COMMENT.match(line):
            pending_comment = (
                line if not pending_comment else f"{pending_comment}\n{line}"
            )
        elif _RE_BLANK.match(line):
            pending_comment = ""

    return src_vars, src_assign, src_val, src_optional, src_comments


def backup_and_rotate_config(
    target_file: str | Path, max_backups: int = 3
) -> Path | None:
    """Create a timestamped 0600 backup of target_file and rotate old backups."""
    target = Path(target_file)
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    backup_file = target.with_name(f"{target.name}.{timestamp}.bak")
    backup_file.write_bytes(target.read_bytes())
    os.chmod(backup_file, 0o600)
    if os.geteuid() == 0:
        os.chown(backup_file, 0, 0)
    print(f"   [BACKUP] Saved backup copy: {backup_file}")

    backups = sorted(
        target.parent.glob(f"{target.name}.*.bak"),
        key=lambda p: p.name,
    )
    total = len(backups)
    if total > max_backups:
        num_to_remove = total - max_backups
        for i in range(num_to_remove):
            print(
                f"   [ROTATE] Removing old backup ({i + 1}/{num_to_remove}): {backups[i]}"
            )
            backups[i].unlink()
    return backup_file


def merge_config_settings(
    source_conf: str | Path,
    dest: str | Path,
    max_backups: int = 3,
) -> bool:
    """Merge source template into dest, preserving host credentials.

    Returns True if dest was modified (and backed up), False if unchanged.
    """
    source_path = Path(source_conf)
    dest_path = Path(dest)
    if not source_path.is_file() or not dest_path.is_file():
        return False

    src_vars, src_assign, src_val, src_optional, src_comments = _parse_source(
        source_path
    )

    new_dest_lines: list[str] = []
    seen_in_dest: set[str] = set()
    prev_was_default_for = ""

    for raw_line in dest_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip("\r")

        # Sanitize malformed lines (missing '#' before 'Default:' comment)
        if _RE_MALFORMED_DEFAULT.match(line):
            line = f"# {line}"
        # Sanitize space between '=' and '(' in array assignments
        m_arr = _RE_ARRAY_SPACE.match(line)
        if m_arr:
            line = f"{m_arr.group(1)}({m_arr.group(2)}"

        # 1. Existing '# Default: VAR=...' line
        m = _RE_DEFAULT_LINE.match(line)
        if m:
            vname, _def_val = m.group(1), m.group(2)
            if vname in PRESERVED_KEYS:
                prev_was_default_for = ""
                continue
            if src_assign.get(vname):
                expected_default = f"# Default: {src_assign[vname]}"
                if line != expected_default:
                    new_dest_lines.append(expected_default)
                    print(f"   [UPDATE] Updated reference default for '{vname}'.")
                else:
                    new_dest_lines.append(line)
                    print(
                        f"   [UNCHANGED] Reference default for '{vname}' is unchanged."
                    )
                prev_was_default_for = vname
                continue

        # 2. Active assignment: VAR=...
        m = _RE_ASSIGN.match(line)
        if m:
            vname, cur_val = m.group(1), m.group(2)
            seen_in_dest.add(vname)

            # Special case: SCHEMA_VERSION
            if vname == "SCHEMA_VERSION":
                if src_assign.get("SCHEMA_VERSION"):
                    new_dest_lines.append(src_assign["SCHEMA_VERSION"])
                    if line != src_assign["SCHEMA_VERSION"]:
                        print(
                            f"   [UPDATE] Updated 'SCHEMA_VERSION' to {src_val['SCHEMA_VERSION']}."
                        )
                    else:
                        print("   [UNCHANGED] 'SCHEMA_VERSION' is up to date.")
                else:
                    new_dest_lines.append(line)
                new_dest_lines.append("")
                prev_was_default_for = ""
                continue

            if src_assign.get(vname):
                # Protection: never overwrite a working live value with a placeholder
                if is_placeholder_value(
                    src_val.get(vname, "")
                ) and not is_placeholder_value(cur_val):
                    new_dest_lines.append(line)
                    print(
                        f"   [PRESERVED] Preserved working '{vname}' (ignored placeholder from source)."
                    )
                    new_dest_lines.append("")
                    prev_was_default_for = ""
                    continue

                # If destination has a placeholder but source has a real value, populate it
                if is_placeholder_value(cur_val) and not is_placeholder_value(
                    src_val.get(vname, "")
                ):
                    new_dest_lines.append(src_assign[vname])
                    print(
                        f"   [UPDATE] Populated '{vname}' from source (replaces placeholder)."
                    )
                    new_dest_lines.append("")
                    prev_was_default_for = ""
                    continue

                if vname in PRESERVED_KEYS:
                    new_dest_lines.append(line)
                    print(f"   [PRESERVED] Preserved local '{vname}'.")
                else:
                    if cur_val != src_val[vname] and prev_was_default_for != vname:
                        new_dest_lines.append(f"# Default: {src_assign[vname]}")
                        print(f"   [MERGE] Placed reference default above '{vname}'.")
                    new_dest_lines.append(line)
                    print(f"   [UNCHANGED] '{vname}' is unchanged.")
            else:
                new_dest_lines.append(line)
                print(f"   [UNCHANGED] '{vname}' is unchanged.")

            new_dest_lines.append("")
            prev_was_default_for = ""
            continue

        # 3. Commented assignment: # VAR=...
        m = _RE_COMMENTED_ASSIGN.match(line)
        if m:
            vname = m.group(1)
            seen_in_dest.add(vname)
            print(f"   [UNCHANGED] '{vname}' (optional) is unchanged.")

        # Avoid consecutive redundant blank lines
        if _RE_BLANK.match(line):
            if new_dest_lines and new_dest_lines[-1] == "":
                continue
            new_dest_lines.append("")
            continue

        new_dest_lines.append(line)
        prev_was_default_for = ""

    # Prepend SCHEMA_VERSION at the top of dest if it was missing from dest
    if src_assign.get("SCHEMA_VERSION") and "SCHEMA_VERSION" not in seen_in_dest:
        print("   [ADDED] Placed 'SCHEMA_VERSION' at top of configuration...")
        schema_header: list[str] = []
        comment = src_comments.get("SCHEMA_VERSION", "")
        if comment:
            schema_header.extend(comment.splitlines())
        else:
            schema_header.append(
                f"# Configuration Schema Version: {src_val['SCHEMA_VERSION']}"
            )
        schema_header.append(src_assign["SCHEMA_VERSION"])
        schema_header.append("")
        new_dest_lines = schema_header + new_dest_lines
        seen_in_dest.add("SCHEMA_VERSION")

    # 4. Check for any source variables missing from dest
    for vname in src_vars:
        if vname not in seen_in_dest:
            print(f"   [ADDED] Adding new setting '{vname}'...")
            if new_dest_lines and new_dest_lines[-1] != "":
                new_dest_lines.append("")
            comment = src_comments.get(vname, "")
            if comment:
                new_dest_lines.extend(comment.splitlines())
            if src_optional.get(vname):
                new_dest_lines.append(f"# {src_assign[vname]}")
            else:
                new_dest_lines.append(src_assign[vname])
            new_dest_lines.append("")

    # 5. Save changes safely if modified
    new_content = "\n".join(new_dest_lines) + "\n"
    if new_content != dest_path.read_text(encoding="utf-8"):
        backup_and_rotate_config(dest_path, max_backups)
        atomic_write(dest_path, new_content)
        print("   [MERGED] Configuration file updated (backup created).")
        return True
    print("   [UNCHANGED] All configuration values and defaults are up to date.")
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="updates-notify-deploy-config",
        description="Merge a site profile template into an operational config file.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    merge = sub.add_parser("merge", help="merge source template into dest config")
    merge.add_argument("source_conf", help="path to source/template .conf")
    merge.add_argument("dest", help="path to operational .conf to update in place")
    merge.add_argument(
        "--max-backups", type=int, default=3, help="number of .bak backups to retain"
    )
    args = parser.parse_args(argv)

    if args.command == "merge":
        merge_config_settings(args.source_conf, args.dest, args.max_backups)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
