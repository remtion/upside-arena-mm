"""Read-only account and market checks for Arena."""

import re

MAX_MD = 16
U64_MAX = (1 << 64) - 1
I64_MAX = (1 << 63) - 1
DOMAIN_TYPE = "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"


class ProofError(ValueError):
    """Only a fixed reason. Never carries a credential or a wire body."""


def _require(value, reason):
    if not value:
        raise ProofError(reason)


def _uint(value, limit=U64_MAX):
    if isinstance(value, str) and len(value) <= 20 and re.fullmatch(r"[0-9]+", value):
        value = int(value)
    _require(type(value) is int and 0 <= value <= limit, "invalid_unsigned_value")
    return value


def _address(value):
    _require(isinstance(value, str) and re.fullmatch(r"0x[0-9a-fA-F]{40}", value), "invalid_address")
    _require(int(value, 16) != 0, "zero_address")
    return value.lower()


def _word(value):
    return value.to_bytes(32, "big")


def _no_duplicate_keys(fields):
    out = {}
    for key, value in fields:
        _require(key not in out, "duplicate_body_field")
        out[key] = value
    return out


def _rows(body, field):
    rows = body.get(field)
    _require(isinstance(rows, list), "missing_array")
    return rows


def _binding(query, address):
    row = query("accountByAddress", address=address)
    _require(
        row.get("type") == "accountByAddress" and _address(row.get("address")) == address,
        "address_echo_mismatch",
    )
    return row


def _markets(query, account):
    row = query("userMarketDeployers", accountId=str(account))
    _require(
        row.get("type") == "userMarketDeployers" and _uint(row.get("accountId")) == account,
        "market_owner_echo",
    )
    values = _rows(row, "marketDeployerIds")
    _require(len(values) <= MAX_MD, "market_coverage_limit")
    markets = tuple(sorted(_uint(md, 65_535) for md in values))
    _require(0 not in markets and len(set(markets)) == len(markets), "invalid_market_membership")
    return markets
