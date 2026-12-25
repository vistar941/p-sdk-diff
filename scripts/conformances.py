"""Policy for unstable Swift conformances on imported Objective-C classes."""

import os

SENDABLE_PROTOCOLS = {"s:s8SendableP", "s:s16SendableMetatypeP"}


def exclude_objc_sendable():
    value = os.environ.get("EXCLUDE_OBJC_SENDABLE", "true").strip().lower()
    if value not in {"true", "false"}:
        raise ValueError("EXCLUDE_OBJC_SENDABLE must be true or false")
    return value == "true"


def without_objc_sendable(records):
    # Only Swift graphs are passed here. Keep declarations and constraints intact.
    result = records.copy()
    for usr, row in records.items():
        if not usr.startswith("c:objc(cs)"):
            continue
        edges = [
            edge
            for edge in row["relationships"]
            if not (edge["kind"] == "conformsTo" and edge["target"] in SENDABLE_PROTOCOLS)
        ]
        if len(edges) == len(row["relationships"]):
            continue
        if row["symbols"] or edges:
            result[usr] = {**row, "relationships": edges}
        else:
            # Do not leave a synthetic record for an external, edge-only source.
            del result[usr]
    return result
