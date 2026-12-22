"""Resolve exchange delegation independently of Arena registration."""

from arena_api import need, now
import arena_protocol as protocol


def owner_id(query, owner):
    row = protocol._binding(query, owner)
    account = protocol._uint(row.get("accountId"))
    need(row.get("kind") == "USER" and row.get("isAgent") is False and account > 0, "not-user-main")
    return account


def slots(query, account):
    data = query("userAgents", accountId=str(account))
    need(
        protocol._uint(data.get("accountId")) == account and isinstance(data.get("agents"), list),
        "agent-list-unverified",
    )
    entries = []
    for item in data["agents"]:
        need(isinstance(item, dict), "agent-list-unverified")
        address = protocol._address(item.get("address"))
        expiry = protocol._uint(item.get("validUntil"), protocol.I64_MAX)
        entries.append(
            dict(
                agentAddress=address,
                name=item.get("name"),
                validUntilMs=expiry,
                expired=0 < expiry <= now(),
            )
        )
    return entries


def binding(query, owner, agent=None):
    account = owner_id(query, owner)
    if not agent:
        # A registry slot, even a uniquely named one, is not evidence of the
        # agent supplied at registration.
        return dict(
            state="agent-address-required",
            accountId=str(account),
            validUntilMs=None,
            slots=slots(query, account),
        )
    row = protocol._binding(query, agent)
    result = dict(accountId=str(account), agentAddress=agent, validUntilMs=None)
    if row.get("isAgent") is True:
        if (
            row.get("kind") != "USER"
            or protocol._uint(row.get("accountId")) != account
            or protocol._uint(row.get("masterId")) != account
        ):
            return dict(result, state="mismatch")
        expiry = protocol._uint(row.get("validUntil"), protocol.I64_MAX)
        return dict(
            result,
            state="expired" if 0 < expiry <= now() else "verified",
            validUntilMs=expiry,
            expires=expiry != 0,
            source="accountByAddress",
        )
    # Unbound addresses also echo zero. Only a matching retained slot can
    # establish a historical expiry.
    if row.get("isAgent") is not False or protocol._uint(row.get("accountId")) != 0:
        return dict(result, state="mismatch")
    matches = [slot for slot in slots(query, account) if slot["agentAddress"] == agent]
    if not matches:
        return dict(result, state="unbound")
    if len(matches) == 1 and matches[0]["expired"]:
        return dict(
            result,
            state="expired",
            validUntilMs=matches[0]["validUntilMs"],
            expires=True,
            source="userAgents",
        )
    return dict(result, state="unknown")


def optional_binding(query, owner, agent):
    try:
        return binding(query, owner, agent)
    except (KeyError, ValueError, TypeError, OSError):
        # Keep the entry receipt available even if the independent read fails.
        return dict(state="unknown", validUntilMs=None)
