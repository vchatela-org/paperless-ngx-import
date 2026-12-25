"""An accepted upload is not a document yet.

Paperless answers the upload first and consumes the file later. When it was
restarted in between, the consume task failed on a temporary file that was gone,
while the state file said "submitted" and hid the file from every later run.
"""

import datetime

import pytest
from conftest import FakeResponse

PATH = "/mnt/documents/House/quote.pdf"
CHECKSUM = "ab" * 32
GONE = {"error_message": "quote.pdf: Cannot consume /tmp/paperless/x/quote.pdf: File not found."}


class FakePaperless:
    def __init__(self, documents=None, tasks=(), tasks_status=200):
        self.documents, self.tasks, self.tasks_status = documents or {}, list(tasks), tasks_status

    def __call__(self, method, path, **kwargs):
        params = kwargs.get("params") or {}
        if path == "/documents/":
            doc_id = self.documents.get(params["checksum__iexact"])
            found = [{"id": doc_id}] if doc_id else []
            return FakeResponse(200, {"count": len(found), "results": found})
        assert path == "/tasks/"
        if self.tasks_status != 200:
            return FakeResponse(self.tasks_status, text="denied")
        return FakeResponse(200, {"count": len(self.tasks), "results": self.tasks})


@pytest.fixture
def state(importer, monkeypatch, tmp_path):
    monkeypatch.setattr(importer, "tasks_endpoint_denied", None)
    state = importer.ImportState(str(tmp_path / "state.json"))
    state.record(PATH, 10, 1000.0, CHECKSUM, "submitted", task_id="t1", verified_by="uploaded")
    return state


def confirm(importer, monkeypatch, state, **paperless):
    monkeypatch.setattr(importer, "api_request", FakePaperless(**paperless))
    importer.confirm_submissions(state)
    return state.lookup(PATH, 10, 1000.0)


def test_an_upload_paperless_holds_is_confirmed_once(importer, monkeypatch, state):
    entry = confirm(importer, monkeypatch, state, documents={CHECKSUM: 7})
    assert (entry["status"], entry["document_id"]) == ("exists", 7)

    monkeypatch.setattr(importer, "api_request", lambda *a, **kw: pytest.fail("asked twice"))
    importer.confirm_submissions(state)


@pytest.mark.parametrize("task", [
    {"task_id": "t1", "status": "failure", "result_data": GONE},
    {"task_id": "t1", "status": "FAILURE", "result": GONE["error_message"]},
], ids=["current-api", "older-api"])
def test_a_failed_consume_task_makes_the_file_new_again(importer, monkeypatch, state, task):
    assert confirm(importer, monkeypatch, state, tasks=[task]) is None
    assert state.lookup_checksum(CHECKSUM) is None


def test_a_file_that_never_gets_through_is_given_up_loudly(importer, monkeypatch, state):
    task = {"task_id": "t1", "status": "failure", "result_data": GONE}
    uploads = 1
    while confirm(importer, monkeypatch, state, tasks=[task]) is None:
        uploads += 1
        assert uploads <= importer.MAX_CONSUME_ATTEMPTS
        state.record(PATH, 10, 1000.0, CHECKSUM, "submitted", task_id="t1", verified_by="uploaded")

    assert uploads == importer.MAX_CONSUME_ATTEMPTS
    assert state.entries[PATH]["status"] == "rejected"
    assert importer.has_errors


def test_a_split_document_is_not_uploaded_again(importer, monkeypatch, state):
    """Barcode splitting stores other bytes; the task still succeeded."""
    entry = confirm(importer, monkeypatch, state, tasks=[{"task_id": "t1", "status": "success"}])
    assert entry["status"] == "exists"


def test_a_file_refused_as_duplicate_is_not_uploaded_again(importer, monkeypatch, state):
    result = {"error_message": "quote.pdf: Not consuming quote.pdf: It is a duplicate of quote (#7)"}
    entry = confirm(importer, monkeypatch, state,
                    tasks=[{"task_id": "t1", "status": "failure", "result_data": result}])
    assert entry["status"] == "exists"


@pytest.mark.parametrize("paperless", [
    {"tasks": [{"task_id": "t1", "status": "started"}]},
    {"tasks": []},
    {"tasks_status": 403},
], ids=["still-running", "task-unknown", "tasks-denied"])
def test_no_verdict_changes_nothing(importer, monkeypatch, state, paperless):
    """The document may also have been deleted on purpose: never re-upload on absence alone."""
    assert confirm(importer, monkeypatch, state, **paperless)["status"] == "submitted"


@pytest.mark.parametrize("spelling", [str.lower, str.upper], ids=["current-api", "older-api"])
def test_queue_depth_is_read_in_either_spelling(importer, monkeypatch, spelling):
    def tasks(method, path, params):
        status = params["status"]
        if status != spelling(status):
            return FakeResponse(400, text=f"{status} is not one of the available choices.")
        return FakeResponse(200, {"count": 4 if status.upper() == "PENDING" else 1, "results": []})

    monkeypatch.setattr(importer, "task_status_spelling", str.lower)
    monkeypatch.setattr(importer, "tasks_endpoint_denied", None)
    monkeypatch.setattr(importer, "api_request", tasks)

    assert importer.get_queue_depth() == 5


def test_a_copy_waiting_its_turn_does_not_hide_the_one_uploaded_again(importer, monkeypatch, state):
    """Two paths, same bytes, failed task: only one copy is offered again.

    The other keeps its "failed" entry. Once the state is reloaded it must not
    be the one its checksum leads to, or the second copy is uploaded as well.
    """
    copy = "/mnt/documents/House/quote (1).pdf"
    state.record(copy, 10, 1000.0, CHECKSUM, "submitted", verified_by="state-checksum")
    confirm(importer, monkeypatch, state, tasks=[{"task_id": "t1", "status": "failure", "result_data": GONE}])
    state.record(PATH, 10, 1000.0, CHECKSUM, "submitted", task_id="t2", verified_by="uploaded")
    state.save(force=True)

    reloaded = importer.ImportState(state.path)
    reloaded.load()
    assert reloaded.lookup(copy, 10, 1000.0) is None
    assert reloaded.lookup_checksum(CHECKSUM)["task_id"] == "t2"


def test_tasks_that_died_long_ago_do_not_count_as_queue(importer, monkeypatch):
    """A lost broker leaves "pending" rows for ever; they must not stop every later run."""
    asked = []

    def tasks(method, path, params):
        asked.append(params)
        return FakeResponse(200, {"count": 0, "results": []})

    monkeypatch.setattr(importer, "tasks_endpoint_denied", None)
    monkeypatch.setattr(importer, "api_request", tasks)
    importer.get_queue_depth()

    now = datetime.datetime.now(datetime.timezone.utc)
    for params in asked:
        age = now - datetime.datetime.fromisoformat(params["date_created_after"])
        assert datetime.timedelta(hours=23) < age < datetime.timedelta(hours=25)
