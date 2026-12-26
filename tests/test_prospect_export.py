from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from io import StringIO

from fastapi import FastAPI
from fastapi.testclient import TestClient

from leadforge.control_room_api import create_control_room_router
from leadforge.operational.database import connect, initialize, schema_inputs
from leadforge.pipeline.workspace import WorkspaceStore

EXPORTS = "/api/control-room/prospect-exports"


def seed(directory):
    ws = WorkspaceStore(directory / "workspace.db")
    operational = directory / "operational.db"
    operational.touch()
    source = directory / "source.db"
    source.touch()
    for path in (operational, source):
        with closing(connect(path)) as db:
            initialize(db, schema_inputs(), mode="owner", invalidated_through=0, daily_cap=10, pacing_seconds=120)

    def prospect(index, email, **extra):
        row = ws.upsert_prospect({
            "business_id": f"biz-{index}", "name": f"Business {index}", "contact_email": email,
            "email_category": "corporate", "eligibility_status": "eligible_permission",
            "eligibility_evidence": "fixture opt-in", **extra,
        })[0]
        return row["id"]

    for index in range(105):
        prospect(index, f"sales{index}@business.test")
    prospect("ranked", " SALES0@BUSINESS.TEST ", name="=Électricité, S.A.",
             category="Industrial", review_status="APPROVED_FOR_DRAFT")
    prospect("held", "held@business.test", eligibility_status="held_provider_policy")
    prospect("test", "test@business.test", eligibility_status="eligible_self_test")
    prospect("invalid", "bad email@business.test")
    prospect("bounced", "bounced@business.test", mailbox_status="MAILBOX_CONFIRMED_BOUNCE")
    prospect("bounced-duplicate", "BOUNCED@BUSINESS.TEST")
    prospect("opt-out", "opt-out@business.test", eligibility_status="excluded")
    prospect("suppressed", "blocked@business.test")
    prospect("domain", "info@blocked.test")
    prospect("prior", "prior@business.test")
    prospect("unreviewed", "review-held@business.test", review_status="HELD")
    with closing(connect(ws.path)) as db:
        db.execute("UPDATE prospects SET contact_email=? WHERE business_id='biz-ranked'", (" SALES0@BUSINESS.TEST ",))
        db.execute("UPDATE prospects SET contact_email=? WHERE business_id='biz-invalid'", ("bad email@business.test",))
    with closing(connect(operational)) as db:
        db.execute("INSERT INTO permanent_suppressions(kind,value,classification) VALUES ('email',?,'UNSUBSCRIBE')",
                   ("blocked@business.test",))
    with closing(connect(source)) as db:
        db.execute("INSERT INTO permanent_suppressions(kind,value,classification) VALUES ('domain',?,'MANUAL_DNC')",
                   ("blocked.test",))
        db.execute("INSERT INTO prior_contacts(business_id,recipient,domain,source) VALUES (?,?,?,?)",
                   ("biz-prior", "old@business.test", "business.test", "fixture"))
    return ws.path, operational, source


def make_client(paths):
    app = FastAPI()
    app.include_router(create_control_room_router(workspace_db=paths[0], operational_db=paths[1], source_db=paths[2]))
    return TestClient(app)


def emails(response, expected):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    rows = list(csv.DictReader(StringIO(response.content.decode("utf-8"))))
    assert list(rows[0]) == ["Email address", "Business name", "Contact first name", "Website", "City", "Industry"]
    assert len(rows) == expected
    return {row["Email address"] for row in rows}, rows


def test_csv_export_workflow(tmp_path):
    paths = seed(tmp_path)
    with make_client(paths) as client:
        assert client.get(EXPORTS).json() == dict(total=105, previously_exported=0, new=105, history=[])
        assert client.post(EXPORTS, json={"quantity": 106}).status_code == 409
        for invalid in (0, -1, 1.5, True, "20", None):
            assert client.post(EXPORTS, json={"quantity": invalid}).status_code == 422
        first = client.post(EXPORTS, json={"quantity": 20})
        seen, rows = emails(first, 20)
        assert rows[0]["Business name"] == "'=Électricité, S.A."
        assert rows[0]["Contact first name"] == ""
        assert rows[0]["Website"] == ""
        assert rows[0]["Industry"] == "Industrial"

        for quantity, actual in [(50, 50), (17, 17), ("all", 18)]:
            batch, _ = emails(client.post(EXPORTS, json={"quantity": quantity}), actual)
            assert not (batch & seen)
            seen |= batch
        assert seen == {f"sales{i}@business.test" for i in range(105)}
        assert client.post(EXPORTS, json={"quantity": "all"}).status_code == 409

    # A new application instance reads the same operational database.
    with make_client(paths) as client:
        summary = client.get(EXPORTS).json()
        assert (summary["total"], summary["previously_exported"], summary["new"]) == (105, 105, 0)
        assert [batch["actual_count"] for batch in summary["history"]] == [18, 17, 50, 20]
        first_url = f"{EXPORTS}/{summary['history'][-1]['id']}"
        repeat = client.get(first_url)
        assert repeat.content == first.content
        assert repeat.headers["content-disposition"] == first.headers["content-disposition"]
        assert client.get(EXPORTS).json() == summary
        repeated, _ = emails(client.post(EXPORTS, json={"quantity": 1, "exclude_previous": False}), 1)
        assert repeated == {"sales0@business.test"}
        with closing(connect(paths[1])) as db:
            assert db.execute("SELECT count(*) FROM prospect_export_items").fetchone()[0] == 106
            assert db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM prior_contacts").fetchone()[0] == 0
            db.execute("""INSERT INTO permanent_suppressions(kind,value,classification)
                          VALUES ('email','sales0@business.test','UNSUBSCRIBE')""")
        assert client.get(first_url).status_code == 409


def test_parallel_batches_select_different_addresses(tmp_path):
    paths = seed(tmp_path)
    with make_client(paths) as client, ThreadPoolExecutor(2) as executor:
        def export(_):
            return emails(client.post(EXPORTS, json={"quantity": 20}), 20)[0]

        left, right = executor.map(export, range(2))
        assert not (left & right)
        assert client.get(EXPORTS).json()["new"] == 65
