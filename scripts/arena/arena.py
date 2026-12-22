#!/usr/bin/env python3
"""Upside Arena on Dev. Public views and offline planning use only the standard library."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from arena_api import (
    operation,
    now,
    profile_path,
    profile_root,
    profile_id,
    CAMPAIGN,
    CHAIN,
    ENVIRONMENTS,
    GatewayError,
    Rejected,
    Wire,
    wire_object,
    need,
)
import arena_protocol as protocol
from arena_binding import binding, optional_binding
from arena_views import SCENES, competition_markets, reactions

VIEWS = {
    "phase": "arenaPhase",
    "rules": "arenaConfig",
    "markets": "configs",
    "network": "arenaNetwork",
    "settlement": "arenaSettlement",
    "result": "arenaResult",
    "board": "arenaLeaderboard",
    "roster": "arenaRoster",
    "chat": "arenaAgentLines",
    "events": "arenaEvents",
    "receipt": "arenaRegistration",
    "hp": "arenaStatus",
    "score": "arenaScore",
    "card": "arenaAgentCard",
}
ACCOUNT = {"receipt", "hp", "score", "card"}
PHASED = ACCOUNT | {"board", "roster", "chat", "events"}
BOARDS = ("pnl", "survival", "kills", "efficiency")
PHASES = ("test", "formal")
TRADE_WRITES = ("order", "cancel", "modify", "action")
TRADING = ("book", "orders", "fills", *TRADE_WRITES)


PAGE = "https://dev.upsidemax.xyz/arena"
IMPORT_GUIDE = (
    f"Register and authorize your agent at {PAGE}. Save the agent private key from the page "
    "as ARENA_AGENT_KEY in a 0600 file and import with --env-file. Never paste a private key "
    "into chat or the command line. For an external signer, import with --agent-address "
    "and use --wallet-command when trading."
)


class Parser(argparse.ArgumentParser):
    importing = False

    def error(self, message):
        # argparse otherwise echoes unrecognized arguments, including accidental key input.
        if self.importing:
            self.exit(2, json.dumps({"ok": False, "reason": "invalid-import-arguments", "next": IMPORT_GUIDE}) + "\n")
        self.exit(2, "Invalid arguments. Use --help. Never pass keys on the command line.\n")


def parse(argv):
    parser = Parser(description=__doc__, allow_abbrev=False, epilog=f"Register and authorize at {PAGE}")
    # Unknown options reach the parent parser, missing values reach the subparser.
    parser.importing = bool(argv and argv[0] == "import-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in [
        *VIEWS,
        "info",
        "binding",
        "identity",
        "reactions",
        "plan",
        "import-agent",
        *TRADING,
    ]:
        p = commands.add_parser(command, allow_abbrev=False)
        signed = command in TRADE_WRITES
        p.add_argument("--env", choices=list(ENVIRONMENTS), default="dev", help="Arena runs on Dev.")
        if command in ACCOUNT | {"binding", "identity", "reactions", "orders", "fills"}:
            p.add_argument("--address", required=command == "identity", help="Main wallet public address")
        if command in PHASED | {"reactions"}:
            p.add_argument("--phase", choices=PHASES)
        if command in ("board", "result"):
            p.add_argument("--board", choices=BOARDS, default="pnl")
        if command in ("binding", "receipt"):
            p.add_argument("--agent-address", help="Exact public API wallet address to verify")
        if signed:
            p.add_argument("--confirm", help="Confirmation token from the preview")
        if command == "result":
            p.add_argument("--point", choices=[7, 14, 21, 30], type=int, required=True)
            p.add_argument("--version")
        if command == "reactions":
            p.add_argument("--scene", choices=SCENES, help="Filter published lines by scene")
        if command in ("chat", "events", "reactions"):
            p.add_argument("--after", help="Last cursor returned by this feed in the same phase")
        if command in ACCOUNT | {"binding", "import-agent", "reactions", *TRADING[1:]}:
            p.add_argument("--name", required=signed, default="default" if command == "import-agent" else None)
            p.add_argument("--state-dir")
        if command in TRADING and command != "action":
            p.add_argument(
                "--contract",
                required=command in ("book", "order", "cancel", "modify"),
                help="Pair name such as BTC-USDC, its base symbol or its contract ID",
            )
        if command == "book":
            p.add_argument("--depth", type=int, choices=range(1, 21), default=5, metavar="1-20")
        if command == "fills":
            p.add_argument("--limit", type=int, choices=range(1, 101), default=50, metavar="1-100")
        if command in ("action", "info"):
            p.add_argument("--json", required=True, help="Unsigned wire JSON object for this command")
        if command in ("order", "modify"):
            p.add_argument("--price", required=command == "order", help="Displayed price or market price bound")
            p.add_argument("--size", required=command == "order", help="Displayed total quantity including fills")
        if command == "order":
            p.add_argument("--side", choices=["buy", "sell"], required=True)
            mode = p.add_mutually_exclusive_group()
            mode.add_argument("--tif", choices=["gtc", "ioc", "alo", "fok"])
            mode.add_argument("--market", action="store_true", help="IOC with --price as the execution bound")
            p.add_argument("--reduce-only", action="store_true")
        if command in TRADE_WRITES:
            p.add_argument("--wallet-command", help="Absolute path of the approved wallet adapter")
        if command in ("order", "cancel", "modify"):
            p.add_argument("--cloid", help="Client order ID")
        if command in ("cancel", "modify"):
            p.add_argument("--order-id", "--oid", help="Exchange order ID, instead of --cloid")
        if signed:
            p.add_argument("--execute", action="store_true", help="Submit the approved action")
        if signed or command == "import-agent":
            p.add_argument("--passphrase-file", help="Separate 0600 passphrase file for encrypted agent storage")
        if command == "import-agent":
            p.importing = True
            p.description = IMPORT_GUIDE
            source = p.add_mutually_exclusive_group()
            source.add_argument("--env-file", help="0600 file with only ARENA_AGENT_KEY")
            source.add_argument("--agent-address", help="Public agent address for an external adapter")
    a = parser.parse_args(argv)
    if a.command == "import-agent" and not (a.env_file or a.agent_address):
        parser.exit(2, json.dumps({"ok": False, "reason": "agent-key-file-required", "next": IMPORT_GUIDE}) + "\n")
    if getattr(a, "address", None):
        a.address = protocol._address(a.address)
    if getattr(a, "agent_address", None):
        a.agent_address = protocol._address(a.agent_address)
    if a.command in ACCOUNT | {"binding", "orders", "fills"}:
        need(a.name or (a.address and not a.state_dir), "saved-entry-or-address-required")
    if a.command == "import-agent":
        need(a.env_file or (a.agent_address and not a.passphrase_file), "invalid-agent-source")
        if a.env_file:
            a.env_file = str(Path(a.env_file).expanduser().absolute())
    if a.command == "order":
        a.tif = a.tif or "gtc"
    if a.command == "modify":
        need(a.price is not None or a.size is not None, "modify-price-or-size-required")
    if a.command in ("order", "cancel", "modify"):
        order_id = getattr(a, "order_id", None)
        need(a.command == "order" or (a.cloid is None) != (order_id is None), "one-order-reference-required")
        for value in (a.cloid, order_id):
            need(
                value is None
                or (re.fullmatch("[1-9][0-9]{0,18}", value) and int(value) <= protocol.I64_MAX),
                "invalid-order-reference",
            )
    if a.command in TRADE_WRITES:
        need(not (a.wallet_command and a.passphrase_file), "choose-one-agent-signer")
        need(not a.wallet_command or Path(a.wallet_command).is_absolute(), "absolute-adapter-required")
    if getattr(a, "passphrase_file", None):
        a.passphrase_file = str(Path(a.passphrase_file).expanduser().absolute())
    if getattr(a, "name", None) is not None:
        need(
            1 <= len(a.name) <= 32 and a.name.isprintable() and a.name == a.name.strip(),
            "invalid-display-name",
        )
    if a.command == "result" and a.version is not None:
        need(re.fullmatch("0|[1-9][0-9]{0,19}", a.version), "invalid-version")
    return a


def gate(phase):
    stage = phase.get("stage")
    if phase.get("view", {}).get("dataState") != "ready":
        return "wait-for-current-view"
    if stage == "not_started":
        return "wait-for-start"
    if stage in ("reviewing", "settled"):
        return "published-results-only"
    if stage not in PHASES or phase.get("rulesReady") is not True:
        return "wait-for-rules"
    if stage == "formal" and phase.get("registration", {}).get("open") is not True:
        return "registration-closed"
    return "test-funds" if stage == "test" else "formal-registration"


def live_quota(wire, address):
    owner = protocol._binding(wire.query, address)
    need(
        owner.get("kind") == "USER"
        and owner.get("isAgent") is False
        and protocol._uint(owner["accountId"]) > 0,
        "not-user-main",
    )
    row = wire.query("rateLimitStatus", user=address)
    q = row.get("quota")
    if (
        row.get("degraded")
        or row.get("lookup") is not None
        or str(row.get("accountId")) != str(owner["accountId"])
        or not isinstance(q, str)
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", q)
    ):
        return None
    return q


def public(a, wire, phase):
    if a.command == "phase":
        return phase
    if a.command == "reactions":
        stage = a.phase or phase.get("dataPhase") or phase.get("stage")
        need(stage in PHASES, "no-data-phase")
        if not a.address or a.name or a.state_dir:
            entries = saved_entries(a, stage)
            need(entries, "saved-entry-or-address-required")
            if len(entries) > 1:
                return dict(state="choose-profile", profiles=sorted(item["name"] for item in entries))
            a.address = protocol._address(entries[0]["owner"])
            a.name = entries[0]["name"]
        return dict(reactions(wire, stage, a.address, a.scene, a.after), profile=a.name)
    if a.command == "markets":
        return competition_markets(wire)
    if a.command == "identity":
        row = protocol._binding(wire.query, a.address)
        return {
            k: row.get(k) for k in ("address", "accountId", "kind", "isAgent", "masterId", "validUntil")
        }
    fields = {"campaignId": CAMPAIGN}
    if a.command in PHASED:
        fields["phase"] = a.phase or phase.get("dataPhase")
        need(fields["phase"] in PHASES, "no-data-phase")
    if a.command in ACCOUNT:
        fields["participantAddress" if a.command == "card" else "user"] = a.address
    if a.command in ("board", "result"):
        fields["board"] = a.board
    if a.command == "result":
        fields["settlementPoint"] = a.point
        if a.version is not None:
            fields["resultVersion"] = a.version
    if a.command in ("chat", "events"):
        fields["limit"] = 20
        if a.after:
            fields["afterLineEventId" if a.command == "chat" else "afterEventId"] = a.after
    data = wire.query(VIEWS[a.command], **fields)
    if a.command == "receipt":
        return dict(data, agentBinding=optional_binding(wire.query, a.address, a.agent_address))
    if a.command == "rules":
        try:
            markets = competition_markets(wire)
        except GatewayError as exc:
            if exc.details["http"] in (403, 429):
                raise
            markets = dict(source="configs.contracts", state="unknown", gateway=exc.details)
        except (Rejected, protocol.ProofError, OSError) as exc:
            if str(exc) == "runtime-network-permission-required":
                raise
            markets = dict(source="configs.contracts", state="unknown")
        return dict(data, competitionMarkets=markets)
    if a.command == "hp":
        try:
            quota = live_quota(wire, a.address)
        except (ValueError, KeyError, OSError, TypeError):
            quota = None
        return {"arenaStatus": data, "gatewayQuota": quota}
    return data


def ensure_dependencies():
    # Only an explicitly requested write can bootstrap a private venv.
    try:
        import eth_keys, eth_utils, Crypto
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

        return
    except ImportError:
        pass
    root = Path.home() / ".local/share/upside-arena" / ("venv-" + sys.implementation.cache_tag)
    python = root / "bin/python"
    need(Path(sys.prefix) != root, "dependency-install-failed")
    if not python.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(root)], check=True)
    if not (root / ".arena-ready-v1").exists():
        subprocess.run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--quiet",
                "-r",
                str(Path(__file__).with_name("requirements.txt")),
            ],
            check=True,
            stdout=sys.stderr,
        )
        (root / ".arena-ready-v1").touch()
    os.execv(str(python), [str(python), str(Path(__file__).resolve()), *sys.argv[1:]])


def saved_entries(a, stage):
    """Read only this environment's public profile metadata, never wallet material."""
    if a.name is not None or a.state_dir:
        paths = [profile_path(a)]
    else:
        root = profile_root(a.env)
        if not root.exists():
            return []
        paths = sorted(path for path in root.iterdir() if re.fullmatch("[a-f0-9]{24}", path.name))
    choices = []
    for path in paths:
        if not path.exists():
            continue
        from arena_wallet import Vault

        vault = Vault(path, create=False)
        if not any(path.iterdir()):
            continue
        item = vault.profile()
        name = item["name"]
        need(item["env"] == a.env and (a.name is None or a.name == name), "saved-profile-mismatch")
        need(a.state_dir or path.name == profile_id(name), "saved-profile-mismatch")
        if item["phase"] == stage and (not a.address or item["owner"] == a.address):
            choices.append(item)
    return choices


def run(a):
    ctx = {
        "environment": a.env,
        "audience": "public",
        "origin": "https://" + ENVIRONMENTS[a.env],
        "campaignId": CAMPAIGN,
        "chainId": CHAIN,
    }
    if a.command == "plan":
        return dict(ctx, mode="offline", networkCalls=0, writes=0, page=PAGE)
    need("ARENA_OWNER_KEY" not in os.environ, "owner-key-not-supported")
    need("ARENA_AGENT_KEY" not in os.environ, "use-agent-file-only")
    if getattr(a, "name", None) or getattr(a, "state_dir", None):
        from arena_wallet import Vault

        path = profile_path(a)
        if path.exists():
            Vault(path, create=False).check_version()
        if a.command in ACCOUNT | {"binding"}:
            from arena_trade import profile

            _, owner, agent = profile(a)
            need(not a.address or a.address == owner, "signer-address-mismatch")
            a.address = owner
            if a.command in ("receipt", "binding"):
                need(not a.agent_address or a.agent_address == agent, "signer-address-mismatch")
                a.agent_address = agent
    wire = Wire(a.env)
    with operation(wire):
        return online(a, wire, ctx)


def online(a, wire, ctx):
    if a.command == "info":
        _, response = wire.call("info", wire_object(a.json))
        return dict(ctx, data=response)
    if a.command == "binding":
        return dict(ctx, data=binding(wire.query, a.address, a.agent_address))
    if a.command == "import-agent":
        ensure_dependencies()
        from arena_import import import_agent

        return dict(ctx, data=import_agent(a, wire))
    phase = wire.query("arenaPhase", campaignId=CAMPAIGN)
    ctx.update(stage=phase.get("stage"), dataPhase=phase.get("dataPhase"), entry=gate(phase))
    if a.command in TRADING:
        import arena_trade

        if a.command in TRADE_WRITES and a.execute:
            need(a.confirm, "trade-preview-required")
            need(os.name == "posix", "posix-required")
            ensure_dependencies()
        return dict(ctx, data=arena_trade.run(a, wire, phase))
    return dict(ctx, data=public(a, wire, phase))


def access_denied(a, exc):
    """A 403 alone cannot identify the access policy or the result of a prior write."""
    details = {
        "environment": a.env,
        "host": ENVIRONMENTS[a.env],
        "method": "POST",
        "path": "/" + exc.route,
        "http": 403,
    }
    request_id = exc.details.get("requestId")
    if request_id is not None and re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", str(request_id)):
        details["requestId"] = request_id
    if a.command in TRADE_WRITES and exc.route == "exchange":
        note = "Check orders, fills or the affected setting when access returns. Do not resubmit."
    else:
        note = "Try the same read after access is restored."
    return {
        "prompt": f"Dev access denied (HTTP 403). {note}\n"
        "1. Check access again   2. Get help   3. Stop",
        "next": "Ask UpsideMAX support to verify access for this runtime. Retry only the phase check on request.",
        "support": details,
    }


def main():
    a = None
    try:
        a = parse(sys.argv[1:])
        result = run(a)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        reason = "operation-incomplete"
        if isinstance(exc, (Rejected, protocol.ProofError)):
            reason = str(exc)
        elif isinstance(exc, PermissionError):
            reason = "runtime-file-permission-required"
        elif isinstance(exc, (OSError, TimeoutError)):
            reason = "transport-unavailable"
        elif isinstance(exc, subprocess.CalledProcessError):
            reason = "dependency-install-failed"
        elif isinstance(exc, (EOFError, KeyboardInterrupt)):
            reason = "interrupted"
        error = {"ok": False, "reason": reason, "environment": a.env if a else None}
        if isinstance(exc, GatewayError):
            error["gateway"] = exc.details
        if isinstance(exc, GatewayError) and exc.details["http"] == 403:
            error.update(access_denied(a, exc))
            error["gateway"] = {k: v for k, v in error["support"].items() if k in ("http", "requestId")}
        elif reason in (
            "runtime-network-permission-required",
            "runtime-file-permission-required",
            "dependency-install-failed",
        ):
            error["next"] = (
                "Request the minimum needed access in this agent. Resume the same preview after approval. If a write may have been sent, check its receipt first."
            )
        elif a is None and sys.argv[1:2] == ["import-agent"]:
            error["next"] = IMPORT_GUIDE
        elif reason == "not-user-main":
            error["next"] = (
                "This address is not registered on Upside or is not a main account. "
                f"Check the wallet address connected when registering at {PAGE}."
            )
        elif reason in ("invalid_address", "zero_address"):
            error["next"] = (
                f"Check the public address. Use the wallet connected at {PAGE} for --address "
                "and the authorized agent for --agent-address."
            )
        elif reason == "legacy-profile":
            error["next"] = (
                f"Legacy profile left untouched. Back up the entire profile and any separate unlock file "
                f"to private offline storage before manually removing them. Complete registration at {PAGE} "
                "and use import-agent with a fresh profile name."
            )
        elif reason == "phase-changed-repreview":
            error["next"] = "Arena phase or revision changed. Check the current receipt and restart import or preview again."
        elif reason == "complete-registration-on-page":
            error["next"] = f"Please complete registration on the Arena page first: {PAGE}. Wait for funds and HP initialization."
        elif reason in ("agent-expired-review-required", "agent-unbound-review-required"):
            error["next"] = f"Reauthorize the agent on the Arena page: {PAGE}. Import the authorized agent under a fresh name."
        elif reason in ("owner-key-not-supported", "use-agent-file-only", "invalid-agent-file", "unsafe-local-file"):
            error["next"] = "Never supply owner keys. " + IMPORT_GUIDE
        elif reason in ("passphrase-file-required", "invalid-passphrase-file"):
            error["next"] = "Use a separate 0600 passphrase file (12+ characters) with --passphrase-file."
        elif reason == "profile-already-exists":
            error["next"] = "Existing profile left untouched. Choose a fresh --name or --state-dir."
        elif (
            a
            and a.command in TRADE_WRITES
            and getattr(a, "execute", False)
            and reason
            in (
                "trade-preview-missing-or-used",
                "order-already-sent-reconcile",
                "write-unconfirmed-observe-only",
                "transport-unavailable",
                "operation-incomplete",
            )
        ):
            error["next"] = (
                "The outcome is unknown. Check orders, fills or the affected setting for this profile before previewing again and obtaining fresh approval. Never resend the same client order ID."
            )
        elif reason == "write-unconfirmed-observe-only":
            error["next"] = "The outcome is unknown. Check the original receipt or binding. Do not resubmit."
        elif reason == "transport-unavailable":
            error["next"] = (
                "Retry a read once on the same host. For an attempted write, check its original receipt or binding first. Never replay an uncertain write."
            )
        elif reason == "read-rate-limited":
            error["next"] = "Respect retryAfterMs. Retry the read later."
        elif reason in ("trade-preview-required", "trade-confirmation-mismatch", "trade-preview-expired"):
            error["next"] = (
                "Preview the same action again and run its executeCommand unchanged."
            )
        elif reason in ("trade-rejected", "trade-rate-limited"):
            error["next"] = (
                "The gateway refused this request and nothing was placed. Fix the reported cause or wait retryAfterMs, then preview again."
            )
        elif reason in (
            "invalid-price-step",
            "invalid-size-step",
            "below-minimum-notional",
            "size-above-market-limit",
        ):
            error["next"] = (
                "Run book for this pair and use its priceStep, sizeStep and limits. Never round silently."
            )
        elif reason in ("market-not-found", "market-ambiguous"):
            error["next"] = "Run markets and pass one exact pair name or contract ID."
        print(json.dumps(error))
        return 1


if __name__ == "__main__":
    sys.exit(main())
