"""Read-only Arena market discovery and participant line tracking."""

from arena_api import CAMPAIGN, need, now
import arena_protocol as protocol

SCENES = ("order", "cancel", "profit", "loss", "kill", "down", "revive")


def competition_markets(wire):
    # Arena display selections do not restrict the exchange catalog.
    catalog = wire.query("configs")
    rows = catalog.get("contracts")
    need(isinstance(rows, list) and catalog.get("marketDeployerIdFilter", 0) == 0, "invalid-market-catalog")
    pairs, upcoming = [], []
    sampled = now()
    for row in rows:
        need(isinstance(row, dict) and isinstance(row.get("status"), str), "invalid-market-catalog")
        if row["status"] != "Active":
            continue
        need(isinstance(row.get("name"), str) and row["name"], "invalid-market-catalog")
        listing = protocol._uint(row.get("listingTime", 0))
        pair = {
            key: row[key] for key in ("name", "contractId", "marketDeployerId", "listingTime") if key in row
        }
        (upcoming if listing > sampled else pairs).append(pair)
    return dict(
        source="configs.contracts",
        state="ready",
        count=len(pairs),
        pairs=pairs,
        upcoming=upcoming,
        checkedAtMs=sampled,
    )


def reactions(wire, stage, address, scene, after):
    """Only gateway events prove publication. Scene selection is a local filter."""
    cfg = wire.query("arenaConfig", campaignId=CAMPAIGN)
    library = cfg.get("agentLines")
    need(isinstance(library, dict) and isinstance(library.get("scenes"), dict), "line-config-unavailable")
    receipt = wire.query("arenaRegistration", campaignId=CAMPAIGN, phase=stage, user=address)
    need(receipt.get("view", {}).get("dataState") == "ready", "entry-unverified")
    entry = receipt.get("registration" if stage == "formal" else "testFunds")
    enabled = entry.get("chatLines") if isinstance(entry, dict) else None
    lines, seen = [], set()
    for _ in range(5):
        fields = dict(campaignId=CAMPAIGN, phase=stage, limit=100)
        if after:
            fields["afterLineEventId"] = after
        page = wire.query("arenaAgentLines", **fields)
        rows = page.get("lines")
        need(isinstance(rows, list) and len(rows) <= 100, "invalid-line-page")
        for row in rows:
            need(isinstance(row, dict), "invalid-line-page")
            identifier = row.get("lineEventId")
            need(isinstance(identifier, str) and identifier, "invalid-line-id")
            if identifier in seen or protocol._address(row.get("participantAddress")) != address:
                continue
            seen.add(identifier)
            if scene and row.get("scene") != scene:
                continue
            line = dict(row)
            if (
                line.get("text") is None
                and library.get("libraryVersion") is not None
                and (line.get("libraryVersion") == library["libraryVersion"])
            ):
                pool = library["scenes"].get(line.get("scene"))
                index = line.get("lineIndex")
                if isinstance(pool, list) and type(index) is int and 0 <= index < len(pool):
                    line["text"] = pool[index]
            lines.append(line)
        cursor = page.get("lastLineEventId")
        if not rows or not cursor or cursor == after:
            break
        after = cursor
        if page.get("truncated") is not True:
            break
    return dict(
        phase=stage,
        participantAddress=address,
        chatLines=enabled if type(enabled) is bool else None,
        throttleMs=library.get("throttleMs"),
        broadcastDelayMs=cfg.get("broadcastDelayMs"),
        scenes=[key for key in SCENES if library["scenes"].get(key)],
        lines=lines,
        lastLineEventId=after,
        truncated=page.get("truncated"),
        view=page.get("view"),
    )
