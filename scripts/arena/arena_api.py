"""Bounded transport. Only Dev /info and /exchange are available."""

from contextlib import contextmanager
import hashlib
import signal
from pathlib import Path
import http.client
import json
import re
import ssl
import time
import unicodedata
import arena_protocol as protocol

ENVIRONMENTS = {"dev": "api-dev.upsidemax.xyz"}
CHAIN = 9767
CAMPAIGN = "arena-s1"
MAX_BYTES = 1_048_576
# Audited against api-docs/docs/exchange (account, agent, bridge, margin,
# share-group and trading), the bundled API index and examples/eip712.py.
# Deny non-trading families at every boundary. New trade types stay usable.
OWNER_ACTIONS = {
    "registerAccount", "approveAgent", "revokeAgent", "renewAgent", "createSubAccount",
    "createVaultSubAccount", "approveMmApplication", "rejectMmApplication", "enrollUserToMarketDeployer",
    "arenaRegistration", "arenaRegister", "arenaTestFunds", "arenaSettings", "arenaCall",
}
FUNDS_ACTIONS = {
    "protocolTransfer", "requestWithdrawal", "withdraw", "usdSend", "lockCollateral",
    "unlockCollateral", "lockIntoShareGroup", "unlockFromShareGroup", "transferBetweenDeployers",
    "transferMdToShareGroup", "transferShareGroupToMd", "transferMasterToSub", "transferSubToMaster",
    "transferSubToVault", "transferVaultToSub", "vaultDeposit", "vaultRedeem",
    "lpDeposit", "lpWithdraw", "lpRefinance", "mmDeposit", "mmWithdraw", "mmTransferToLp",
}
FUNDS_NAMES = {kind.lower() for kind in FUNDS_ACTIONS}
OWNER_NAMES = {kind.lower() for kind in OWNER_ACTIONS}
FUNDS_WORDS = set("send vault lp mm lock unlock bridge redeem mint burn payout faucet refinance "
                  "stake unstake funds airdrop cashout disburse remit".split())
OWNER_WORDS = set("arena register registration enroll approve approval revoke renew renewal authorize "
                  "authorization delegate delegation subaccount permission multisig".split())
SENSITIVE = ("privatekey", "privkey", "mnemonic", "passphrase", "password", "passwd",
             "secret", "seed", "recoveryphrase", "agentkey", "ownerkey", "apikey", "credential", "passcode", "signingkey", "accesstoken", "authtoken")


def ascii_name(text, reason):
    need(isinstance(text, str), reason)
    value = unicodedata.normalize("NFKC", text)
    need(value.isascii(), reason)
    return value


def normalized(text):
    return re.sub("[^a-z0-9]", "", text.lower())


def check_public_fields(obj):
    stack = [obj]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                field = normalized(ascii_name(key, "sensitive-field-not-allowed"))
                need(not any(word in field for word in SENSITIVE), "sensitive-field-not-allowed")
                stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)


# Envelope capability only. Other actions omit sync.
SYNC_ACTIONS = {"order", "modify", "cancel", "cancelByCloid", "cancelAll"}


def wire_object(text):
    """Parse once, without silently overwriting fields or rounding wire amounts."""

    def invalid_number(_):
        raise Rejected("invalid-wire-number")

    try:
        obj = json.loads(
            text,
            object_pairs_hook=protocol._no_duplicate_keys,
            parse_float=invalid_number,
            parse_constant=invalid_number,
        )
    except (json.JSONDecodeError, RecursionError):
        raise Rejected("invalid-wire-json") from None
    need(isinstance(obj, dict), "wire-object-required")
    check_public_fields(obj)
    return obj


# Only registration-exempt exits have a closed field schema. A None leaf
# accepts a scalar, a one-item list describes each array member.
EXIT_FIELDS = {
    "cancel": {"cancels": [{"a": None, "o": None}]},
    "cancelByCloid": {"cancels": [{"a": None, "cloid": None}]},
    "cancelAll": {"a": None, "contracts": [None]},
    "cancelConditional": {"oid": None},
    "cancelTpSl": {"a": None, "positionSide": None},
}
REDUCING_LEG = dict.fromkeys("a b p s r c builderAddress builderFee tpPrice tpLimitPrice tpSize "
                            "tpTriggerType tpOrderType slPrice slLimitPrice slSize slTriggerType slOrderType".split())
REDUCING_LEG["t"] = {
    "market": {}, "limit": {"tif": None},
    "trigger": dict.fromkeys(("triggerPx", "isMarket", "tpsl", "triggerPriceType")),
}


def exit_schema(action):
    if action["type"] == "order":
        legs = action.get("orders")
        if isinstance(legs, list) and legs and all(isinstance(x, dict) and x.get("r") is True for x in legs):
            return {"grouping": None, "orders": [REDUCING_LEG]}
    return EXIT_FIELDS.get(action["type"])


def check_exit(value, schema):
    # Recursion is bounded by the fixed schema, independent of input depth.
    error = "unexpected-exit-field"
    if schema is None:
        need(not isinstance(value, (dict, list)), error)
    elif isinstance(schema, list):
        need(isinstance(value, list), error)
        for item in value:
            check_exit(item, schema[0])
    else:
        need(isinstance(value, dict) and value.keys() <= schema.keys(), error)
        for key, item in value.items():
            check_exit(item, schema[key])


def _check_action_node(action):
    kind = ascii_name(action.get("type"), "invalid-action")
    name = normalized(kind)
    need(name and kind.isprintable() and kind.strip() == kind, "invalid-action")
    # Split camelCase, acronym runs and separators before checking short words.
    words = {w.lower() for w in re.findall(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+", kind)}
    need(name not in FUNDS_NAMES and not words & FUNDS_WORDS
         and not any(word in name for word in ("transfer", "withdraw", "deposit", "cashout", "airdrop")),
         "main-wallet-funds-not-supported")
    need(name not in OWNER_NAMES and not words & OWNER_WORDS
         and not any(word in name for word in ("multisig", "subaccount", "authoriz", "delegat")),
         "unsigned-agent-action-required")
    need(not {"upsideChain", "action", "nonce", "signature", "sync"}.intersection(action),
         "unsigned-agent-action-required")
    schema = exit_schema(action)
    if schema is not None:
        check_exit(action, {"type": None, **schema})


def check_agent_action(action):
    check_public_fields(action)
    stack = [(action, True)]
    while stack:
        item, required = stack.pop()
        if required:
            need(isinstance(item, dict) and "type" in item, "invalid-action")
        if isinstance(item, dict):
            if "type" in item:
                _check_action_node(item)
            for key, child in item.items():
                if key in ("action", "actions"):
                    stack.extend((entry, True) for entry in (child if isinstance(child, list) else [child]))
                else:
                    stack.append((child, False))
        elif isinstance(item, list):
            stack.extend((entry, False) for entry in item)


def profile_root(env):
    return Path.home() / ".local/share/upside-arena" / env


def profile_id(name):
    return hashlib.sha256(name.encode()).hexdigest()[:24]


def profile_path(args):
    if args.state_dir:
        return Path(args.state_dir).expanduser()
    return profile_root(args.env) / profile_id(args.name)


class Rejected(ValueError):
    pass


def need(ok, reason):
    if not ok:
        raise Rejected(reason)


def canonical(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def now():
    return int(time.time() * 1000)


class GatewayError(Rejected):
    def __init__(self, status, row, route):
        reason = "write-unconfirmed-observe-only"
        if route == "info":
            if status == 429:
                reason = "read-rate-limited"
            elif status == 400 and isinstance(row, dict) and row.get("message") == "unsupported info type":
                reason = "arena-unavailable"
            else:
                reason = "read-unavailable"
        self.route = route
        if status == 403 and route == "info":
            reason = "read-access-denied"
        super().__init__(reason)
        self.details = {"http": status}
        if isinstance(row, dict):
            if row.get("message") == "unsupported info type":
                self.details["message"] = "unsupported info type"
            for key in ("requestId", "code", "reason", "retryAfterMs", "scope"):
                value = row.get(key)
                if isinstance(value, (str, int)) and len(str(value)) <= 128:
                    self.details[key] = value


class _Deadline(BaseException):
    """Escape optional readback and transport exception handlers."""


def _interrupt(*_):
    raise _Deadline()


@contextmanager
def operation(wire):
    # The CLI runs on the main thread. A socket timeout alone resets on each
    # fragment, including header bytes before getresponse() returns.
    end = getattr(wire, "end", None)
    if end is None or (hasattr(signal, "setitimer") and signal.getsignal(signal.SIGALRM) is _interrupt):
        yield
        return
    timer = hasattr(signal, "setitimer")
    if timer:
        previous = signal.signal(signal.SIGALRM, _interrupt)
    try:
        left = end - time.monotonic()
        if left <= 0:
            raise _Deadline()
        if timer:
            signal.setitimer(signal.ITIMER_REAL, left)
        yield
        if time.monotonic() >= end:
            raise _Deadline()
    except _Deadline:
        raise Rejected("write-unconfirmed-observe-only" if getattr(wire, "submitted", False) else "operation-deadline") from None
    finally:
        if timer:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


class Wire:
    def __init__(self, env):
        self.env = env
        self.host = ENVIRONMENTS[env]
        self.end = time.monotonic() + 120
        self.submitted = False

    def call(self, route, body):
        with operation(self):
            return self._call(route, body)

    def _call(self, route, body):
        need(route in ("info", "exchange"), "route-not-allowed")
        if route == "exchange":
            check_agent_action(body.get("action"))
        else:
            need(isinstance(body.get("type"), str) and body["type"], "invalid-info-type")
        left = self.end - time.monotonic()
        if left <= 0:
            raise _Deadline()
        conn = http.client.HTTPSConnection(
            self.host, timeout=min(5, left), context=ssl.create_default_context()
        )
        try:
            payload = canonical(body)
            if time.monotonic() >= self.end:
                raise _Deadline()
            if route == "exchange":
                self.submitted = True
            conn.request(
                "POST",
                "/" + route,
                payload,
                {"Content-Type": "application/json", "User-Agent": "UpsideArena/1.0"},
            )
            r = conn.getresponse()
            data = bytearray()
            while len(data) <= MAX_BYTES:
                if time.monotonic() >= self.end:
                    raise _Deadline()
                chunk = r.read1(min(65536, MAX_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            if time.monotonic() >= self.end:
                raise _Deadline()
            raw = bytes(data)
            if r.status == 403 and len(raw) > MAX_BYTES:
                raise GatewayError(403, {}, route)
            need(len(raw) <= MAX_BYTES, "response-too-large")
            try:
                row = json.loads(raw, object_pairs_hook=protocol._no_duplicate_keys)
            except ValueError:
                row = {}
            # An asynchronous trade is acknowledged with HTTP 202 and no per-order result.
            accepted = r.status == 200 or (
                r.status == 202 and route == "exchange" and body["action"]["type"] not in OWNER_ACTIONS
            )
            if not accepted or not isinstance(row, dict) or not row or row.get("status") == "error":
                raise GatewayError(r.status, row, route)
            return r.status, row
        except TimeoutError:
            if self.submitted:
                raise _Deadline() from None
            raise Rejected("transport-unavailable") from None
        except PermissionError:
            raise Rejected("runtime-network-permission-required") from None
        except (http.client.HTTPException, OSError):
            raise Rejected("transport-unavailable") from None
        finally:
            conn.close()

    def query(self, kind, **fields):
        code, row = self.call("info", dict(type=kind, **fields))
        need(code == 200 and isinstance(row, dict), "read-unavailable")
        row = row.get("response", row)
        need(isinstance(row, dict), "invalid-read-shape")
        if "type" in row:
            need(row["type"] == kind, "wrong-read-type")
        data = row.get("data", row)
        need(isinstance(data, dict), "invalid-read-shape")
        if kind.startswith("arena"):
            need(data.get("campaignId") == CAMPAIGN, "campaign-mismatch")
            for field in ("phase", "user", "board", "settlementPoint", "resultVersion"):
                if field in fields:
                    need(data.get(field) == fields[field], "response-binding-mismatch")
            if kind == "arenaAgentCard":
                identity = data.get("identity")
                need(
                    isinstance(identity, dict)
                    and isinstance(identity.get("participantAddress"), str)
                    and identity["participantAddress"].lower() == fields["participantAddress"],
                    "response-binding-mismatch",
                )
        return data
