"""Plan procurement meeting appointments robust to pending agreement ratification.

A meeting plan invites as few suppliers as possible while guaranteeing that, for
every validation outcome of the pending supplementary agreements, at least one
invited supplier holds the shortest termination notice period. Each agreement
stands or falls as a whole, and only clauses visible to the desk are used.
Signed appointments keep their slots and keep counting toward coverage even
when late ratification records shrink the feasible scenarios; ratification and
sign-off are serialized by commit order. Recommendations that no longer match
live state are refused at sign-off, and readback hides clause terms once the
desk access is revoked.
"""

from decimal import Decimal
from hashlib import sha256
import itertools
import json

from ..errors import ServiceError
from . import buyer_access, clause_editions, term_comparison
from .clause_editions import identifier, integer

OUTCOMES = {"ratified", "rejected"}
MAX_AGREEMENTS = 8
MAX_CAPACITY = 64


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS meeting_plan(
            meeting TEXT PRIMARY KEY,
            desk TEXT NOT NULL,
            capacity INTEGER NOT NULL CHECK(capacity > 0),
            as_of TEXT NOT NULL,
            candidates TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS meeting_agreement(
            meeting TEXT NOT NULL,
            agreement TEXT NOT NULL,
            sources TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','ratified','rejected')),
            decided_at INTEGER,
            PRIMARY KEY(meeting,agreement),
            FOREIGN KEY(meeting) REFERENCES meeting_plan(meeting)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS meeting_recommendation(
            meeting TEXT NOT NULL,
            recommendation TEXT NOT NULL,
            suppliers TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            basis TEXT NOT NULL,
            issued_at INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('open','signed')),
            signed_at INTEGER,
            PRIMARY KEY(meeting,recommendation),
            FOREIGN KEY(meeting) REFERENCES meeting_plan(meeting)
        )
    """)


def get_meeting(db, desk, meeting):
    row = db.execute("SELECT * FROM meeting_plan WHERE meeting=?", (meeting,)).fetchone()
    if row is None or row["desk"] != desk:
        raise ServiceError(404, "meeting_missing", "No meeting plan in this desk")
    return row


def agreements(db, meeting):
    rows = db.execute(
        "SELECT * FROM meeting_agreement WHERE meeting=? ORDER BY agreement", (meeting,))
    return {row["agreement"]: {"sources": json.loads(row["sources"]),
                               "state": row["state"], "decided_at": row["decided_at"]}
            for row in rows}


def signed_batches(db, meeting):
    return [dict(row) for row in db.execute(
        "SELECT * FROM meeting_recommendation WHERE meeting=? AND state='signed'"
        " ORDER BY signed_at,recommendation", (meeting,))]


def scenario_winners(entries, candidates, as_of):
    # Suppliers whose winning termination clause is a measurable day count.
    query = {"kind": "termination", "as_of": as_of}
    measurable = []
    for supplier in candidates:
        group = term_comparison.clause_group(entries, supplier, query)
        report = term_comparison.row_report(supplier, group)
        if report["state"] == "comparable" and report["unit"] == "days":
            measurable.append((supplier, Decimal(report["amount"]), group))
    if not measurable:
        return [], [], None
    lowest = min(amount for _, amount, _ in measurable)
    winners = sorted(supplier for supplier, amount, _ in measurable if amount == lowest)
    evidence = [entry for supplier, amount, group in measurable if amount == lowest
                for entry in group]
    terms = {"unit": "days", "amount": format(lowest.normalize(), "f")}
    return winners, evidence, terms


def minimal_cover(constraints, already):
    # Smallest supplier set meeting every winner set not already covered. The
    # candidate pool is bounded, so exhaustive search stays cheap and exact.
    uncovered = [set(group) for group in constraints if not set(group) & already]
    if not uncovered:
        return []
    pool = sorted(set().union(*uncovered))
    for size in range(1, len(pool) + 1):
        for combo in itertools.combinations(pool, size):
            if all(set(combo) & group for group in uncovered):
                return list(combo)
    return None


def live_plan(db, meeting_row, at):
    # Recompute the feasible scenarios and the coverage they require. Access or
    # evidence changes surface here, so callers always see the current basis.
    desk = meeting_row["desk"]
    policy = buyer_access.effective(db, desk, at)
    entries = clause_editions.eligible(db, policy["audiences"], at)
    candidates = json.loads(meeting_row["candidates"])
    as_of = meeting_row["as_of"]
    registry = agreements(db, meeting_row["meeting"])
    registered = {source: name for name, item in registry.items() for source in item["sources"]}
    base = [entry for entry in entries if entry["source"] not in registered]
    bundled = {name: [] for name in registry}
    for entry in entries:
        name = registered.get(entry["source"])
        if name is not None:
            bundled[name].append(entry)
    ratified = {name for name, item in registry.items() if item["state"] == "ratified"}
    pending = sorted(name for name, item in registry.items() if item["state"] == "pending")
    batches = signed_batches(db, meeting_row["meeting"])
    prior = sorted({supplier for row in batches for supplier in json.loads(row["suppliers"])})
    used = sum(len(json.loads(row["suppliers"])) for row in batches)
    constraints = set()
    winners = {}
    citations = {}
    uncoverable = False
    scenarios = 0
    for bits in range(1 << len(pending)):
        scenarios += 1
        chosen = {pending[index] for index in range(len(pending)) if bits & (1 << index)}
        visible = base + [entry for name in ratified | chosen for entry in bundled[name]]
        suppliers, evidence, terms = scenario_winners(visible, candidates, as_of)
        if not suppliers:
            uncoverable = True
            continue
        constraints.add(frozenset(suppliers))
        key = (tuple(suppliers), terms["amount"])
        winners.setdefault(key, {"suppliers": suppliers, "terms": terms})
        for entry in evidence:
            citations[entry["source"]] = clause_editions.citation(entry)
    needed = None if uncoverable else minimal_cover(constraints, set(prior))
    basis = {
        "scenarios": scenarios,
        "winners": sorted(winners.values(), key=lambda item: (item["suppliers"],
                                                              item["terms"]["amount"])),
        "prior_signed": prior,
        "remaining": meeting_row["capacity"] - used,
        "agreements": {name: item["state"] for name, item in registry.items()},
        "policy_revision": policy["revision"],
        "citations": sorted(citations.values(), key=lambda item: item["id"]),
    }
    canonical = json.dumps(basis, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return basis, needed, sha256(canonical.encode()).hexdigest()


def present_agreement(name, item):
    return {"agreement": name, "state": item["state"],
            "sources": item["sources"], "decided_at": item["decided_at"]}


def present_meeting(db, row):
    return {
        "meeting": row["meeting"],
        "desk": row["desk"],
        "capacity": row["capacity"],
        "as_of": row["as_of"],
        "candidates": json.loads(row["candidates"]),
        "created_at": row["created_at"],
        "agreements": [present_agreement(name, item)
                       for name, item in agreements(db, row["meeting"]).items()],
    }


def masked(basis):
    # Signed-off coverage stays auditable, but revoked desks no longer see the
    # original clause terms behind it.
    return {**basis, "winners": [{**item, "terms": None} for item in basis["winners"]]}


def present_recommendation(row, hide_terms=False):
    basis = json.loads(row["basis"])
    return {
        "recommendation": row["recommendation"],
        "state": row["state"],
        "suppliers": json.loads(row["suppliers"]),
        "fingerprint": row["fingerprint"],
        "issued_at": row["issued_at"],
        "signed_at": row["signed_at"],
        "basis": masked(basis) if hide_terms else basis,
    }


def find_recommendation(db, meeting, recommendation):
    row = db.execute(
        "SELECT * FROM meeting_recommendation WHERE meeting=? AND recommendation=?",
        (meeting, recommendation)).fetchone()
    if row is None:
        raise ServiceError(404, "recommendation_missing", "No such recommendation in this meeting")
    return row


def create(db, data):
    desk = identifier(data["desk"])
    meeting = identifier(data["meeting"])
    capacity = integer(data["capacity"], "capacity", 1, MAX_CAPACITY)
    as_of = term_comparison.date_value(data["as_of"])
    candidates = term_comparison.identifiers(data["candidates"], "candidates", 8)
    if not candidates:
        raise ValueError("List at least one candidate supplier")
    at = integer(data["at"], "at")
    buyer_access.effective(db, desk, at)
    raw = data.get("agreements", [])
    if not isinstance(raw, list) or len(raw) > MAX_AGREEMENTS:
        raise ValueError(f"agreements must be an array of at most {MAX_AGREEMENTS} entries")
    bundles = {}
    names = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Each agreement must be an object")
        name = identifier(item["agreement"])
        sources = term_comparison.identifiers(item["sources"], "sources", 16)
        if not sources:
            raise ValueError("Each agreement needs at least one source")
        for source in sources:
            if source in bundles:
                raise ValueError(f"Source {source} appears in two agreements")
            known = db.execute("SELECT 1 FROM source_revision WHERE source=? LIMIT 1",
                               (source,)).fetchone()
            if known is None:
                raise ServiceError(422, "source_missing", f"Unknown source: {source}")
            bundles[source] = name
        names.append(name)
    if len(set(names)) != len(names):
        raise ValueError("Agreement names must be unique")
    db.execute("INSERT INTO meeting_plan VALUES(?,?,?,?,?,?)",
               (meeting, desk, capacity, as_of, json.dumps(candidates), at))
    for item in raw:
        sources = sorted(term_comparison.identifiers(item["sources"], "sources", 16))
        db.execute("INSERT INTO meeting_agreement(meeting,agreement,sources,state,decided_at)"
                   " VALUES(?,?,?,'pending',NULL)", (meeting, item["agreement"],
                                                    json.dumps(sources)))
    return present_meeting(db, get_meeting(db, desk, meeting))


def ratify(db, data):
    desk = identifier(data["desk"])
    meeting = identifier(data["meeting"])
    name = identifier(data["agreement"])
    outcome = term_comparison.enum(data["outcome"], OUTCOMES, "outcome")
    at = integer(data["at"], "at")
    buyer_access.effective(db, desk, at)
    get_meeting(db, desk, meeting)
    row = db.execute("SELECT * FROM meeting_agreement WHERE meeting=? AND agreement=?",
                     (meeting, name)).fetchone()
    if row is None:
        raise ServiceError(404, "agreement_missing", "No such agreement in this meeting")
    item = {"sources": json.loads(row["sources"]), "state": row["state"],
            "decided_at": row["decided_at"]}
    if row["state"] != "pending":
        if row["state"] == outcome:
            return present_agreement(name, item)
        raise ServiceError(409, "agreement_decided", "Agreement already has a decision")
    db.execute("UPDATE meeting_agreement SET state=?,decided_at=? WHERE meeting=? AND agreement=?",
               (outcome, at, meeting, name))
    return present_agreement(name, {**item, "state": outcome, "decided_at": at})


def recommend(db, data):
    desk = identifier(data["desk"])
    meeting = identifier(data["meeting"])
    recommendation = identifier(data["recommendation"])
    at = integer(data["at"], "at")
    meeting_row = get_meeting(db, desk, meeting)
    basis, needed, fingerprint = live_plan(db, meeting_row, at)
    if needed is None:
        raise ServiceError(409, "scenario_uncoverable",
                           "Some ratification outcome leaves no measurable shortest supplier")
    if not needed:
        return {"meeting": meeting, "state": "covered", "suppliers": [],
                    "remaining": basis["remaining"]}
    if len(needed) > basis["remaining"]:
        raise ServiceError(409, "slots_insufficient",
                           "Remaining slots cannot fit the suppliers needed for coverage")
    existing = db.execute(
        "SELECT * FROM meeting_recommendation WHERE meeting=? AND recommendation=?",
        (meeting, recommendation)).fetchone()
    if existing is not None:
        if existing["state"] == "open" and existing["fingerprint"] == fingerprint:
            return present_recommendation(existing)
        raise ServiceError(409, "recommendation_conflict",
                           "Recommendation identifier was already used")
    db.execute(
        "INSERT INTO meeting_recommendation"
        "(meeting,recommendation,suppliers,fingerprint,basis,issued_at,state,signed_at)"
        " VALUES(?,?,?,?,?,?,'open',NULL)",
        (meeting, recommendation, json.dumps(needed), fingerprint,
         json.dumps(basis, sort_keys=True), at))
    return present_recommendation(find_recommendation(db, meeting, recommendation))


def sign(db, data):
    desk = identifier(data["desk"])
    meeting = identifier(data["meeting"])
    recommendation = identifier(data["recommendation"])
    at = integer(data["at"], "at")
    meeting_row = get_meeting(db, desk, meeting)
    row = find_recommendation(db, meeting, recommendation)
    if row["state"] == "signed":
        return present_recommendation(row)
    _, _, fingerprint = live_plan(db, meeting_row, at)
    if fingerprint != row["fingerprint"]:
        raise ServiceError(410, "recommendation_stale",
                           "Ratification or evidence changed; request a fresh recommendation")
    db.execute("UPDATE meeting_recommendation SET state='signed',signed_at=?"
               " WHERE meeting=? AND recommendation=?", (at, meeting, recommendation))
    return present_recommendation(find_recommendation(db, meeting, recommendation))


def read(db, data):
    desk = identifier(data["desk"])
    meeting = identifier(data["meeting"])
    at = integer(data["at"], "at")
    meeting_row = get_meeting(db, desk, meeting)
    try:
        buyer_access.effective(db, desk, at)
        revoked = False
    except ServiceError as exc:
        if exc.status != 403:
            raise
        revoked = True
    batches = signed_batches(db, meeting)
    used = sum(len(json.loads(row["suppliers"])) for row in batches)
    open_rows = [dict(row) for row in db.execute(
        "SELECT * FROM meeting_recommendation WHERE meeting=? AND state='open'"
        " ORDER BY issued_at,recommendation", (meeting,))]
    capacity = meeting_row["capacity"]
    return {
        "meeting": meeting,
        "desk": desk,
        "capacity": capacity,
        "as_of": meeting_row["as_of"],
        "candidates": json.loads(meeting_row["candidates"]),
        "access": "revoked" if revoked else "active",
        "slots": {"capacity": capacity, "used": used, "remaining": capacity - used},
        "agreements": [present_agreement(name, item)
                       for name, item in agreements(db, meeting).items()],
        "signed": [present_recommendation(row, revoked) for row in batches],
        "open": [present_recommendation(row, revoked) for row in open_rows],
    }
