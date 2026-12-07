"""Unified CLI entrypoint for updates-notify."""

from __future__ import annotations

import argparse
import sys

from updates_notify import __version__
from updates_notify.config import get_cmd_topic, load_config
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
    parser_listen = subparsers.add_parser("listen", help="Run NTFY command stream listener")
    parser_listen.add_argument("--config", "-c", default=None, help="Path to 99-local.conf")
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
    parser_notify.add_argument("--config", "-c", default=None)

    # Subcommand: hc
    parser_hc = subparsers.add_parser("hc", help="Ping Healthchecks.io monitoring URL")
    parser_hc.add_argument("status", nargs="?", default=None, help="Optional status (e.g. fail)")
    parser_hc.add_argument("--config", "-c", default=None)

    # Subcommand: action-btn
    parser_act = subparsers.add_parser("action-btn", help="Output NTFY action button header")
    parser_act.add_argument("--config", "-c", default=None)

    # Subcommand: topic
    parser_topic = subparsers.add_parser(
        "topic",
        help="Generate or rotate NTFY topics and cryptographic fleet secrets",
    )
    parser_topic.add_argument(
        "--rotate-secret",
        action="store_true",
        help="Perform routine secret rotation (24h grace window)",
    )
    parser_topic.add_argument(
        "--rotate-emergency",
        action="store_true",
        help="Perform emergency secret rotation (immediate revocation & nonce purge)",
    )
    parser_topic.add_argument("arg1", help="System group name")
    parser_topic.add_argument(
        "arg2",
        nargs="?",
        default=None,
        help="NTFY valid user (for generate) or config file path (for rotate)",
    )
    parser_topic.add_argument(
        "arg3",
        nargs="?",
        default=None,
        help="Output configuration file path",
    )

    # Subcommand: set (safe config key writer, no sed metacharacter injection)
    parser_set = subparsers.add_parser(
        "set", help="Set KEY=\"VALUE\" in a config file atomically and safely"
    )
    parser_set.add_argument("--config", "-c", required=True, help="Path to config file")
    parser_set.add_argument("key", help="Configuration key (e.g. NTFY_TOKEN)")
    parser_set.add_argument("value", help="Value to write (treated literally)")

    return parser


def handle_action_btn(config_path: str | None = None) -> int:
    config = load_config(config_path)
    cmd_topic = get_cmd_topic(config)
    if not cmd_topic:
        return 0

    host_tag = get_host_identifier()
    fleet_secret = config.get("FLEET_SECRET", "").strip()
    if fleet_secret:
        body = create_signed_payload(fleet_secret, host_tag)
    else:
        body = f"apply_updates:{host_tag}"

    server = str(config.get("NTFY_URL") or "https://ntfy.sh").rstrip("/")
    action = (
        f"http, 🚀 Apply Updates ({host_tag}), {server}/{cmd_topic}, "
        f"body={body}, clear=true, headers.Priority=1"
    )
    token = str(config.get("NTFY_TOKEN") or "").strip()
    if token and token != "your-token-here":
        action += f", headers.Authorization=Bearer {token}"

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
        return handle_action_btn(args.config)

    if args.subcommand == "topic":
        if args.rotate_emergency or args.rotate_secret:
            group = args.arg1
            config_file = args.arg2
            rotate_secret(
                group,
                config_file=config_file,
                emergency=bool(args.rotate_emergency),
            )
            return 0
        else:
            group = args.arg1
            user = args.arg2
            if not user:
                print(
                    "Error: NTFY valid user is required. Usage: updates-notify topic <group> <user> [output]",
                    file=sys.stderr,
                )
                return 1
            output = args.arg3
            generate_or_update_topic(group, user, output_path=output)
            return 0

    if args.subcommand == "set":
        try:
            set_config_key(args.config, args.key, args.value)
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
