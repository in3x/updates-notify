"""Unified CLI entrypoint for updates-notify."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from updates_notify import __version__
from updates_notify.config import (
    get_cmd_topic,
    get_config_string,
    load_config,
    render_reboot_config_export,
    render_reboot_timer,
)
from updates_notify.crypto import create_signed_payload
from updates_notify.listener import run_listener
from updates_notify.telemetry import get_host_identifier, ping_hc, send_ntfy
from updates_notify.topic_manager import (
    generate_or_update_topic,
    rotate_secret,
    set_config_key,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="updates-notify",
        description="Automated Security Patching & Reboot Orchestration control plane",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="subcommand", required=False)

    # Subcommand: listen
    parser_listen = subparsers.add_parser(
        "listen", help="Run NTFY command stream listener"
    )
    parser_listen.add_argument(
        "--config", "-c", default=None, help="Path to 99-local.conf"
    )
    parser_listen.add_argument(
        "--no-enforce-perms",
        action="store_true",
        help="Do not enforce root/0600 config file permissions check",
    )

    # Subcommand: notify
    parser_notify = subparsers.add_parser("notify", help="Send NTFY push notification")
    parser_notify.add_argument("channel_pos", nargs="?", default=None)
    parser_notify.add_argument("title_pos", nargs="?", default=None)
    parser_notify.add_argument("message_pos", nargs="?", default=None)
    parser_notify.add_argument("priority_pos", nargs="?", default=None)
    parser_notify.add_argument("actions_pos", nargs="?", default=None)
    parser_notify.add_argument("--channel", default=None)
    parser_notify.add_argument("--title", default=None)
    parser_notify.add_argument("--message", default=None)
    parser_notify.add_argument("--priority", default=None)
    parser_notify.add_argument("--actions", default=None)
    parser_notify.add_argument(
        "--apply-action",
        action="store_true",
        help="Build and attach the signed Apply Updates action inside Python",
    )
    parser_notify.add_argument("--config", "-c", default=None)

    # Subcommand: hc
    parser_hc = subparsers.add_parser("hc", help="Ping Healthchecks.io monitoring URL")
    parser_hc.add_argument(
        "status", nargs="?", default=None, help="Optional status (e.g. fail)"
    )
    parser_hc.add_argument("--config", "-c", default=None)

    # Subcommand: action-btn
    parser_act = subparsers.add_parser(
        "action-btn", help="Output a redacted NTFY action button header"
    )
    parser_act.add_argument("--config", "-c", default=None)
    parser_act.add_argument(
        "--include-token",
        action="store_true",
        help="Include the bearer token (interactive use only; exposes it on stdout)",
    )

    parser_export = subparsers.add_parser(
        "export-reboot-config",
        help="Validate and export reboot settings as safe Bash assignments",
    )
    parser_export.add_argument("--config", "-c", default=None)

    parser_timer = subparsers.add_parser(
        "reboot-timer",
        help="Render a systemd timer for the configured maintenance window",
    )
    parser_timer.add_argument("--config", "-c", default=None)
    parser_timer.add_argument("--template", required=True, help="Timer template path")

    # Subcommand: topic
    parser_topic = subparsers.add_parser(
        "topic",
        help="Generate or rotate NTFY topics and cryptographic group secrets",
        description=(
            "Generate unique 3-channel NTFY topics and cryptographic group secrets,\n"
            "or rotate secrets for an existing configuration.\n\n"
            "Usage Modes:\n"
            "  1. Generate new topics & site config (user is REQUIRED):\n"
            "     updates-notify topic <group> <user> [output]\n"
            "     generate-topic.sh <group> <user> [output]\n\n"
            "  2. Routine secret rotation (24-hour grace window):\n"
            "     updates-notify topic --rotate-secret <group> [config]\n"
            "     generate-topic.sh --rotate-secret <group> [config]\n\n"
            "  3. Emergency secret rotation (immediate revocation & nonce store purge):\n"
            "     updates-notify topic --rotate-emergency <group> [config]\n"
            "     generate-topic.sh --rotate-emergency <group> [config]"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        usage=(
            "%(prog)s <group> <user> [output-file]\n"
            "       %(prog)s (--rotate-secret | --rotate-emergency) <group> [config-file]"
        ),
    )
    rotate_group = parser_topic.add_mutually_exclusive_group()
    rotate_group.add_argument(
        "--rotate-secret",
        action="store_true",
        help="Perform routine secret rotation (keeps prior secret valid for 24h grace window)",
    )
    rotate_group.add_argument(
        "--rotate-emergency",
        action="store_true",
        help="Perform emergency secret rotation (immediate revocation & nonce store wipe)",
    )
    parser_topic.add_argument(
        "group",
        help="System group name (alphanumeric and hyphens, e.g. 'homelab', 'in3x-test')",
    )
    parser_topic.add_argument(
        "user_or_config",
        nargs="?",
        default=None,
        metavar="user | config-file",
        help=(
            "NTFY username/email authorized to trigger remote actions (REQUIRED when generating) "
            "OR path to existing config file (OPTIONAL for --rotate modes)"
        ),
    )
    parser_topic.add_argument(
        "output",
        nargs="?",
        default=None,
        metavar="output-file",
        help=(
            "Output configuration file path (OPTIONAL for generate mode, "
            "defaults to ~/.config/updates-notify/site-conf/<group>/99-local.conf or $XDG_CONFIG_HOME)"
        ),
    )

    # Subcommand: set (safe config key writer, no sed metacharacter injection)
    parser_set = subparsers.add_parser(
        "set", help='Set KEY="VALUE" in a config file atomically and safely'
    )
    parser_set.add_argument("--config", "-c", required=True, help="Path to config file")
    parser_set.add_argument("key", help="Configuration key (e.g. NTFY_TOKEN)")
    parser_set.add_argument("value", help="Value to write (treated literally)")

    return parser


def build_apply_updates_action(
    config: dict[str, Any], include_token: bool = False
) -> str | None:
    """Build an action in memory; callers control whether credentials are exposed."""
    cmd_topic = get_cmd_topic(config)
    if not cmd_topic:
        return None

    host_tag = get_host_identifier()
    group_secret = get_config_string(config, "GROUP_SECRET")
    if group_secret:
        body = create_signed_payload(group_secret, host_tag)
    else:
        body = f"apply_updates:{host_tag}"

    server = str(config.get("NTFY_URL") or "https://ntfy.sh").rstrip("/")
    action = (
        f"http, 🚀 Apply Updates ({host_tag}), {server}/{cmd_topic}, "
        f"body={body}, clear=true, headers.Priority=1"
    )
    token = get_config_string(config, "NTFY_TOKEN")
    if include_token and token and token != "your-token-here":
        action += f", headers.Authorization=Bearer {token}"
    return action


def handle_action_btn(
    config_path: str | None = None, include_token: bool = False
) -> int:
    config = load_config(config_path)
    try:
        action = build_apply_updates_action(config, include_token=include_token)
    except (TypeError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    if action is None:
        return 0
    print(action)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.subcommand:
        parser.print_help()
        return 0

    if args.subcommand == "listen":
        enforce_perms = False if args.no_enforce_perms else None
        run_listener(args.config, enforce_perms=enforce_perms)
        return 0

    if args.subcommand == "notify":
        # Resolve positional vs flag args
        channel = args.channel or args.channel_pos or "alerts"
        title = args.title or args.title_pos or "System Alert"
        message = args.message or args.message_pos or "No message body provided."
        priority = args.priority or args.priority_pos or "default"
        actions = args.actions or args.actions_pos

        config = load_config(args.config)
        if args.apply_action:
            if actions:
                parser.error("--apply-action cannot be combined with --actions")
            try:
                actions = build_apply_updates_action(config, include_token=True)
            except (TypeError, ValueError) as e:
                print(f"Error: {e}", file=sys.stderr)
                return 1
        ok = send_ntfy(
            channel=channel,
            title=title,
            message=message,
            priority=priority,
            actions=actions,
            config=config,
        )
        return 0 if ok else 1

    if args.subcommand == "hc":
        config = load_config(args.config)
        ok = ping_hc(status=args.status, config=config)
        return 0 if ok else 1

    if args.subcommand == "action-btn":
        return handle_action_btn(args.config, include_token=args.include_token)

    if args.subcommand == "export-reboot-config":
        config = load_config(args.config)
        try:
            output = render_reboot_config_export(config)
        except (TypeError, ValueError) as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        print(output, end="")
        return 0

    if args.subcommand == "reboot-timer":
        try:
            config = load_config(args.config)
            template = Path(args.template).read_text(encoding="utf-8")
            output = render_reboot_timer(config, template)
        except (OSError, TypeError, ValueError) as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        print(output, end="")
        return 0

    if args.subcommand == "topic":
        group = args.group
        if args.rotate_emergency or args.rotate_secret:
            config_file = args.user_or_config
            rotate_secret(
                group,
                config_file=config_file,
                emergency=bool(args.rotate_emergency),
            )
            return 0
        else:
            user = args.user_or_config
            if not user:
                print(
                    "Error: NTFY valid user is required when generating topics.\n"
                    "Usage:\n"
                    "  Generate: updates-notify topic <group> <user> [output]\n"
                    "  Rotate:   updates-notify topic (--rotate-secret | --rotate-emergency) <group> [config]\n"
                    f"Example:  updates-notify topic {group} eric@in3x.io",
                    file=sys.stderr,
                )
                return 1
            output = args.output
            generate_or_update_topic(group, user, output_path=output)
            return 0

    if args.subcommand == "set":
        try:
            set_config_key(args.config, args.key, args.value)
        except (TypeError, ValueError) as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        return 0

    parser.error(f"Unknown subcommand: {args.subcommand}")


if __name__ == "__main__":
    sys.exit(main())
