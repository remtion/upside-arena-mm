"""Orders for a saved Arena profile, signed by its delegated agent. No transfers."""

from decimal import Decimal, InvalidOperation
import hashlib
from pathlib import Path
import re
import secrets
import shlex
import sys

from arena_api import (
    CAMPAIGN, SYNC_ACTIONS, GatewayError, Rejected, canonical, check_agent_action,
    exit_schema, need, now, profile_path, wire_object,
)
import arena_protocol as protocol
from arena_binding import binding, owner_id

TIFS = {"fok": "Fok", "gtc": "Gtc", "ioc": "Ioc", "alo": "Alo"}
TIF_LABELS = {"fok": "fill or kill", "gtc": "good till cancelled", "ioc": "immediate or cancel", "alo": "post-only"}
# These replies establish that the gateway did not take the request.
DEFINITE = {400: "trade-rejected", 401: "trade-rejected", 422: "trade-rejected", 429: "trade-rate-limited"}


def catalog(wire):
    data = wire.query("configs")
    rows = data.get("contracts")
    need(isinstance(rows, list) and all(isinstance(row, dict) for row in rows), "invalid-market-catalog")
    return data


def contract(data, wanted):
    """Match one open pair by contract ID, full name or unambiguous base symbol."""
    sampled = now()
    live = [
        row
        for row in data["contracts"]
        if row.get("status") == "Active"
        and isinstance(row.get("name"), str)
        and protocol._uint(row.get("listingTime", 0)) <= sampled
    ]
    if re.fullmatch("[1-9][0-9]{0,9}", wanted):
        found = [row for row in live if row.get("contractId") == int(wanted)]
    else:
        key = wanted.lower()
        found = [row for row in live if row["name"].lower() == key] or [
            row for row in live if row["name"].lower().startswith(key + "-")
        ]
    need(found, "market-not-found")
    need(len(found) == 1, "market-ambiguous")
    row = found[0]
    for field in ("contractId", "marketDeployerId", "priceScale", "qtyScale"):
        need(type(row.get(field)) is int and row[field] >= 0, "invalid-market-catalog")
    for field in ("tickSize", "stepSize", "notionalScaleMultiplier"):
        need(protocol._uint(row.get(field), protocol.I64_MAX) > 0, "invalid-market-catalog")
    return row


def raw(text, scale, unit, reason):
    """Exact decimal to wire integer. Never rounds."""
    need(len(text) <= 40, reason)
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise Rejected(reason) from None
    need(value.is_finite() and value > 0, reason)
    # Decimal arithmetic uses the active precision. Shift the exact coefficient
    # instead, bounding the exponent before constructing any power of ten.
    _, digits, exponent = value.as_tuple()
    power = exponent + scale
    need(1 <= len(digits) + power <= 19, reason)
    coefficient = int("".join(map(str, digits)))
    result, remainder = divmod(coefficient * 10 ** max(power, 0), 10 ** max(-power, 0))
    need(not remainder and 0 < result <= protocol.I64_MAX and result % int(unit) == 0, reason)
    return result


def shown(value, scale):
    try:
        return format(Decimal(int(value)).scaleb(-scale), "f")
    except (TypeError, ValueError):
        return None


def profile(a):
    """Public profile metadata only. Never unlocks the wallet."""
    from arena_wallet import Vault

    path = profile_path(a)
    need(Path(path).is_dir(), "saved-state-directory-not-found")
    vault = Vault(path, create=False)
    saved = vault.profile()
    need(saved["env"] == a.env and saved["name"] == a.name, "saved-profile-mismatch")
    owner = protocol._address(saved["owner"])
    agent = protocol._address(saved["agent"])
    need(owner != agent, "distinct-agent-required")
    return vault, owner, agent


def authority(wire, owner, agent):
    """The saved agent must hold a live delegation. Never falls back to the main wallet."""
    row = binding(wire.query, owner, agent)
    need(row["state"] != "expired", "agent-expired-review-required")
    need(row["state"] == "verified", "agent-unbound-review-required")
    return int(row["accountId"]), row["validUntilMs"]


def reader(a, wire):
    if a.address and not (a.name or a.state_dir):
        owner = a.address
    else:
        need(a.name, "saved-entry-or-address-required")
        owner = profile(a)[1]
        need(not a.address or a.address == owner, "signer-address-mismatch")
    return owner, owner_id(wire.query, owner)


ORDER_FIELDS = (
    "id",
    "clientOrderId",
    "contractId",
    "marketDeployerId",
    "orderSide",
    "orderType",
    "timeInForce",
    "price",
    "size",
    "originalSize",
    "reduceOnly",
    "status",
    "cancelReason",
    "timestamp",
)
FILL_FIELDS = (
    "execId",
    "orderId",
    "contractId",
    "marketDeployerId",
    "orderSide",
    "sideRole",
    "price",
    "qty",
    "notional",
    "fee",
    "realizedPnl",
    "positionBefore",
    "timeMs",
)


def annotate(rows, data, keep, size_key):
    """Keep the reconciliation fields and add displayed units beside the raw values."""
    names = {row.get("contractId"): row for row in data["contracts"]}
    out = []
    for row in rows:
        need(isinstance(row, dict), "invalid-order-page")
        pair = names.get(row.get("contractId"))
        item = {key: row[key] for key in keep if key in row}
        if pair:
            item["contract"] = pair.get("name")
            item["displayPrice"] = shown(row.get("price"), pair.get("priceScale", 0))
            item["displaySize"] = shown(row.get(size_key), pair.get("qtyScale", 0))
        out.append(item)
    return out


def book(a, wire):
    pair = contract(catalog(wire), a.contract)
    data = wire.query("l2Book", asset=str(pair["contractId"]))
    levels = data.get("levels")
    need(
        isinstance(levels, list) and len(levels) == 2 and all(isinstance(side, list) for side in levels),
        "invalid-book",
    )

    def side(rows):
        return [
            dict(
                price=shown(row.get("px"), pair["priceScale"]),
                size=shown(row.get("sz"), pair["qtyScale"]),
            )
            for row in rows[: a.depth]
            if isinstance(row, dict)
        ]

    return dict(
        contract=pair["name"],
        contractId=pair["contractId"],
        marketDeployerId=pair["marketDeployerId"],
        priceStep=shown(pair["tickSize"], pair["priceScale"]),
        sizeStep=shown(pair["stepSize"], pair["qtyScale"]),
        maxOrderSize=shown(pair.get("maxOrderSize"), pair["qtyScale"]),
        markPrice=shown(data.get("markPx"), pair["priceScale"]),
        oraclePrice=shown(data.get("oraclePx"), pair["priceScale"]),
        bids=side(levels[0]),
        asks=side(levels[1]),
        timeMs=data.get("time"),
    )


def orders(a, wire):
    owner, account = reader(a, wire)
    data = catalog(wire)
    pair = contract(data, a.contract) if a.contract else None
    markets = [pair["marketDeployerId"]] if pair else protocol._markets(wire.query, account)
    rows, truncated = [], False
    for market in markets:
        fields = dict(accountId=str(account), marketDeployerId=market)
        if pair:
            fields["contractId"] = pair["contractId"]
        page = wire.query("userOrders", **fields)
        need(
            protocol._uint(page.get("accountId")) == account and isinstance(page.get("orders"), list),
            "invalid-order-page",
        )
        rows += page["orders"]
        truncated = truncated or page.get("truncated") is True
    rows = annotate(rows, data, ORDER_FIELDS, "size")
    return dict(mainAddress=owner, accountId=str(account), count=len(rows), orders=rows, truncated=truncated)


def fills(a, wire):
    owner, account = reader(a, wire)
    data = catalog(wire)
    fields = dict(accountId=str(account), limit=a.limit)
    if a.contract:
        fields["contractId"] = contract(data, a.contract)["contractId"]
    page = wire.query("userFills", **fields)
    need(
        protocol._uint(page.get("accountId")) == account and isinstance(page.get("fills"), list),
        "invalid-fill-page",
    )
    rows = annotate(page["fills"], data, FILL_FIELDS, "qty")
    return dict(
        mainAddress=owner,
        accountId=str(account),
        count=len(rows),
        fills=rows,
        truncated=page.get("truncated") is True or len(rows) >= a.limit,
    )


def new_cloid():
    return str(secrets.randbelow(1 << 62) + 1)


def raw_action(a):
    action = wire_object(a.json)
    check_agent_action(action)
    if action["type"] == "order":
        legs = action.get("orders")
        need(isinstance(legs, list) and legs and all(isinstance(leg, dict) for leg in legs), "invalid-orders")
        for leg in legs:
            if "c" not in leg:
                need(not a.execute, "trade-preview-required")
                leg["c"] = new_cloid()
    return action


def order_markers(action):
    if action["type"] != "order":
        return []
    ids = [leg["c"] for leg in action["orders"]]
    for value in ids:
        need(
            isinstance(value, str) and re.fullmatch("[1-9][0-9]{0,18}", value)
            and int(value) <= protocol.I64_MAX,
            "invalid-order-reference",
        )
    need(len(set(ids)) == len(ids), "duplicate-client-order-id")
    return [f"sent-order-{value}.json" for value in ids]


def build(a, wire, account):
    """Return the unsigned action and its one-line description."""
    if a.command == "action":
        action = raw_action(a)
        return None, None, action, "Submit raw action " + canonical(action).decode()
    data = catalog(wire)
    pair = contract(data, a.contract)
    if a.command == "cancel":
        if a.order_id:
            action = {"type": "cancel", "cancels": [{"a": pair["contractId"], "o": int(a.order_id)}]}
            target = "order " + a.order_id
        else:
            action = {"type": "cancelByCloid", "cancels": [{"a": pair["contractId"], "cloid": a.cloid}]}
            target = "client order " + a.cloid
        return data, pair, action, f"Cancel {target} on {pair['name']}"
    need(pair["marketDeployerId"] in protocol._markets(wire.query, account), "market-not-enrolled")
    price = size = None
    if a.price is not None:
        price = raw(a.price, pair["priceScale"], pair["tickSize"], "invalid-price-step")
    if a.size is not None:
        size = raw(a.size, pair["qtyScale"], pair["stepSize"], "invalid-size-step")
        if pair.get("maxOrderSize") is not None:
            need(size <= protocol._uint(pair["maxOrderSize"], protocol.I64_MAX), "size-above-market-limit")
    if a.command == "modify":
        action = {"type": "modify", "a": pair["contractId"]}
        if a.order_id:
            action["oid"] = int(a.order_id)
            target = "order " + a.order_id
        else:
            action["cloid"] = a.cloid
            target = "client order " + a.cloid
        changes = []
        if price is not None:
            action["p"] = str(price)
            changes.append("price " + shown(price, pair["priceScale"]))
        if size is not None:
            action["s"] = str(size)
            changes.append("total size " + shown(size, pair["qtyScale"]))
        return data, pair, action, f"Modify {target} on {pair['name']} to " + ", ".join(changes)
    minimum = protocol._uint(data.get("minNotionalValue", "0"), protocol.I64_MAX)
    notional = price * size * int(pair["notionalScaleMultiplier"])
    # Only a reducing order may fall below the exchange minimum.
    need(a.reduce_only or notional >= minimum, "below-minimum-notional")
    action = {
        "type": "order",
        "orders": [
            {
                "a": pair["contractId"],
                "b": a.side == "buy",
                "p": str(price),
                "s": str(size),
                "r": a.reduce_only,
                "t": {"market": {}} if a.market else {"limit": {"tif": TIFS[a.tif]}},
                "c": a.cloid,
            }
        ],
        "grouping": "na",
    }
    mode = TIF_LABELS[a.tif]
    if a.market:
        mode = "market IOC, buy ceiling" if a.side == "buy" else "market IOC, sell floor"
    text = (
        f"{a.side.capitalize()} {shown(size, pair['qtyScale'])} {pair['name']} at "
        f"{shown(price, pair['priceScale'])} ({mode}{', reduce-only' if a.reduce_only else ''})"
    )
    return data, pair, action, text


def agent_signer(a, vault, agent):
    from arena_wallet import Signer, vault_password

    if a.wallet_command:
        return Signer(address=agent, command=a.wallet_command, env=a.env)

    need(vault.has("vault.json"), "saved-signer-required")
    secret = vault.decrypt(vault_password(a.passphrase_file))
    need(secret, "saved-agent-key-required")
    signer = Signer(secret)
    need(signer.address == agent, "saved-key-binding")
    return signer


def outcome(code, body, kind):
    response = body.get("response", {}) if isinstance(body, dict) else {}
    data = response.get("data", response) if isinstance(response, dict) else {}
    statuses = data.get("statuses") if isinstance(data, dict) else None
    result = dict(http=code, requestId=body.get("requestId") if isinstance(body, dict) else None)
    if code == 200 and isinstance(data, dict):
        if data.get("errorCode") not in (None, 0, "0") or data.get("error"):
            return dict(result, state="rejected", status=data)
        if isinstance(statuses, list) and len(statuses) > 1:
            return dict(result, state="batch", statuses=statuses)
        if not statuses and data:
            result["status"] = data
    if code != 200 or not isinstance(statuses, list) or len(statuses) != 1:
        # Acceptance alone proves neither a resting order, a fill nor a cancellation.
        return dict(result, state="accepted-unconfirmed")
    item = statuses[0]
    if item == "success":
        state = "cancelled" if kind.startswith("cancel") else "success"
    elif isinstance(item, dict) and (item.get("error") or item.get("errorCode") not in (None, 0, "0")):
        state = "rejected"
    elif isinstance(item, dict) and "filled" in item:
        state = "filled"
    elif isinstance(item, dict) and "resting" in item:
        state = "resting"
    else:
        state = "unknown"
    return dict(result, state=state, status=item)


PREVIEW_MS = 600_000


def issue_preview(vault, digest, phase):
    with vault.lock():
        issued = now()
        for path in vault.path.glob("preview-*.json"):
            if re.fullmatch(r"preview-[0-9a-f]{32}[.]json", path.name):
                if issued - vault.load(path.name)["issuedMs"] >= PREVIEW_MS:
                    vault.consume_preview(path.name)
        token = secrets.token_hex(16)
        vault.save(f"preview-{token}.json", {"digest": digest, "issuedMs": issued, "phase": phase})
        return token


def consume_preview(vault, token, digest, phase):
    """Under the profile lock, durably consume before unlocking or signing."""
    need(re.fullmatch("[0-9a-f]{32}", token), "trade-confirmation-mismatch")
    name = f"preview-{token}.json"
    need(vault.has(name), "trade-preview-missing-or-used")
    record = vault.load(name)
    need(record.get("phase") == phase, "phase-changed-repreview")
    need(record["digest"] == digest, "trade-confirmation-mismatch")
    need(0 <= now() - record["issuedMs"] < PREVIEW_MS, "trade-preview-expired")
    vault.consume_preview(name)


def trade(a, wire, phase):
    """Preview without --execute. Submit only the exact action that was previewed."""
    from arena_import import check_phase, phase_key, require_registration

    expected = phase_key(phase)
    vault, owner, agent = profile(a)
    account, expiry = authority(wire, owner, agent)
    if a.command == "order" and a.cloid is None:
        need(not a.execute, "trade-preview-required")
        a.cloid = new_cloid()
    data, pair, action, text = build(a, wire, account)
    args = [sys.executable, str(Path(__file__).with_name("arena.py").resolve()), a.command]
    check_agent_action(action)
    markers = order_markers(action)
    args += ["--env", a.env, "--name=" + a.name]
    if a.command == "action":
        args += ["--json", canonical(action).decode()]
    else:
        args += ["--contract", str(pair["contractId"])]
        if a.command == "order":
            args += ["--side", a.side]
            args += ["--market"] if a.market else ["--tif", a.tif]
            args += ["--reduce-only"] if a.reduce_only else []
        if a.command in ("order", "modify"):
            for field in ("price", "size"):
                if getattr(a, field) is not None:
                    args += ["--" + field, getattr(a, field)]
        args += ["--order-id", a.order_id] if getattr(a, "order_id", None) else ["--cloid", a.cloid]
    if a.state_dir:
        args += ["--state-dir", str(vault.path.resolve())]
    for option in ("passphrase_file", "wallet_command"):
        if getattr(a, option):
            args += ["--" + option.replace("_", "-"), getattr(a, option)]
    checksum = hashlib.sha256(
        canonical([CAMPAIGN, expected, a.env, a.name, str(vault.path.resolve()), owner, agent, a.command, action, args[3:]])
    ).hexdigest()
    summary = dict(
        stage=expected[0],
        stageVersion=str(expected[2]),
        mainAddress=owner,
        agentAddress=agent,
        agentValidUntilMs=expiry,
        action=action,
    )
    if pair:
        summary.update(contract=pair["name"], contractId=pair["contractId"])
    if not a.execute:
        token = issue_preview(vault, checksum, expected)
        return dict(
            summary,
            writes=0,
            prompt=f"Dev · {a.name} · agent {agent[:6]}…{agent[-4:]}\n{text}?\n1. Submit   2. Cancel",
            executeCommand=shlex.join(args + ["--execute", "--confirm", token]),
        )
    with vault.lock():
        consume_preview(vault, a.confirm, checksum, expected)
        # Check the entire batch under the same lock as direct orders, before signing.
        need(not any(vault.has(m) for m in markers), "order-already-sent-reconcile")
        from arena_wallet import envelope

        if exit_schema(action) is None:
            require_registration(wire, owner, phase)
        check_phase(wire, expected)
        signer = agent_signer(a, vault, agent)
        nonce = vault.reserve_nonce(signer.address, now())
        request = envelope(signer, action, nonce, end=getattr(wire, "end", None))
        if action["type"] in SYNC_ACTIONS:
            request["sync"] = True
        # A wallet prompt can outlive the delegation.
        authority(wire, owner, agent)
        check_phase(wire, expected)
        digest = hashlib.sha256(canonical(action)).hexdigest()
        for marker in markers:
            vault.save(marker, {"nonce": nonce, "actionSHA256": digest})
        try:
            code, body = wire.call("exchange", request)
        except GatewayError as exc:
            reason = DEFINITE.get(exc.details.get("http"))
            if reason:
                exc.args = (reason,)
            raise
    result = dict(summary, nonce=nonce, **outcome(code, body, action["type"]))
    if result["state"] in ("unknown", "accepted-unconfirmed"):
        result["next"] = "Check orders, fills or the affected setting before previewing again. Do not replay."
    if a.command == "order":
        try:
            page = wire.query(
                "ordersByCloids",
                accountId=str(account),
                marketDeployerId=pair["marketDeployerId"],
                cloids=[a.cloid],
            )
            result["readback"] = annotate(page.get("orders") or [], data, ORDER_FIELDS, "size")
        except (ValueError, KeyError, TypeError, OSError):
            result["readback"] = None
    return result


def run(a, wire, phase):
    read = {"book": book, "orders": orders, "fills": fills}.get(a.command)
    return read(a, wire) if read else trade(a, wire, phase)
