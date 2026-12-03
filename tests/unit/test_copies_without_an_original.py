"""A database written by an earlier version can hold a document that no attachment has as
its own, while the attachments that carried it are all labelled copies. The next start
gives such a document to one of them; everything else stays as it is."""

from __future__ import annotations

from pathlib import Path

from rentalkit.store import MANUAL, AttachmentRow, Store

KEY = "HMSYNTH001"


def document(store: Store, message_id: str, *, backend: str = "fake", key: str = KEY,
             sha: str = "a" * 64) -> int:
    origin = AttachmentRow(backend=backend, message_id=message_id, idx=0, res_key=key,
                           name=None, mime_type="image/png", url=None, status="stored",
                           document_id=None)
    return store.add_document(sha256=sha, size=10, ext="png", mime_type="image/png",
                              path=f"{key}/{message_id}.png", attachment=origin)


def attachment(store: Store, message_id: str, doc_id: int | None, status: str, *,
               backend: str = "fake", key: str = KEY, idx: int = 0) -> None:
    store._db.execute(
        "INSERT INTO attachments (backend, message_id, idx, res_key, status, document_id, "
        "updated_at) VALUES (?,?,?,?,?,?,?)",
        (backend, message_id, idx, key, status, doc_id, "2027-03-01T10:00:00+00:00"))
    store._db.commit()


def labels(store: Store) -> dict[str, str]:
    return {row["message_id"]: row["status"]
            for row in store._db.execute("SELECT message_id, status FROM attachments")}


def reopened(store: Store, path: Path) -> Store:
    store.close()
    return Store(path)


def test_a_document_with_copies_only_gets_an_original_at_the_next_start(tmp_path) -> None:
    path = tmp_path / "rentalkit.db"
    store = Store(path)
    doc_id = document(store, "gone")  # listed under a message no attachment stands for
    attachment(store, "m1", doc_id, "duplicate")
    attachment(store, "m2", doc_id, "duplicate")
    assert labels(store) == {"m1": "duplicate", "m2": "duplicate"}

    store = reopened(store, path)
    assert labels(store) == {"m1": "stored", "m2": "duplicate"}, \
        "the first attachment noted holds it; the other one is still a copy"
    doc = store.document(doc_id)
    assert (doc.message_id, doc.idx) == ("m1", 0), "listed under the message that carried it"
    assert doc.path == f"{KEY}/gone.png", "the file is where it was"
    (record,) = store.audit_actions("documents.settle")
    assert record["detail"] == {"documents": [doc_id]}

    store = reopened(store, path)
    assert labels(store) == {"m1": "stored", "m2": "duplicate"}
    assert len(store.audit_actions("documents.settle")) == 1, "done once, then nothing to do"


def test_the_attachment_the_document_is_listed_under_is_the_one_that_gets_it(tmp_path) -> None:
    path = tmp_path / "rentalkit.db"
    store = Store(path)
    doc_id = document(store, "m2")
    attachment(store, "m1", doc_id, "duplicate")
    attachment(store, "m2", doc_id, "duplicate")

    store = reopened(store, path)
    assert labels(store) == {"m1": "duplicate", "m2": "stored"}
    assert store.document(doc_id).message_id == "m2"


def test_a_copy_of_a_document_that_has_its_original_stays_a_copy(tmp_path) -> None:
    path = tmp_path / "rentalkit.db"
    store = Store(path)
    doc_id = document(store, "m1")
    attachment(store, "m1", doc_id, "stored")
    attachment(store, "m2", doc_id, "duplicate")

    store = reopened(store, path)
    assert labels(store) == {"m1": "stored", "m2": "duplicate"}
    assert store.document(doc_id).message_id == "m1"
    assert store.audit_actions("documents.settle") == []


def test_a_file_handed_in_by_the_owner_is_not_given_to_a_message(tmp_path) -> None:
    """The guest sent what the owner had added by hand, or the owner added one file for
    two stays: the document stays the owner's."""
    path = tmp_path / "rentalkit.db"
    store = Store(path)
    doc_id = document(store, "upload-abc", backend=MANUAL)
    attachment(store, "m1", doc_id, "duplicate")
    store.link_document(doc_id, "HMSYNTH002")
    attachment(store, f"upload-{doc_id}-again", doc_id, "duplicate", backend=MANUAL)

    store = reopened(store, path)
    assert set(labels(store).values()) == {"duplicate"}
    doc = store.document(doc_id)
    assert (doc.backend, doc.message_id) == (MANUAL, "upload-abc")
    assert store.audit_actions("documents.settle") == []


def test_a_copy_sent_for_another_stay_or_by_another_platform_does_not_get_it(tmp_path) -> None:
    path = tmp_path / "rentalkit.db"
    store = Store(path)
    doc_id = document(store, "gone")
    attachment(store, "m1", doc_id, "duplicate", key="HMSYNTH002")
    attachment(store, "m2", doc_id, "duplicate", backend="elsewhere")

    store = reopened(store, path)
    assert labels(store) == {"m1": "duplicate", "m2": "duplicate"}
    assert store.document(doc_id).message_id == "gone"


def test_each_document_is_settled_by_itself(tmp_path) -> None:
    path = tmp_path / "rentalkit.db"
    store = Store(path)
    first = document(store, "gone-1", sha="a" * 64)
    second = document(store, "gone-2", sha="b" * 64)
    kept = document(store, "m5", sha="c" * 64)
    attachment(store, "m1", first, "duplicate")
    attachment(store, "m2", second, "duplicate")
    attachment(store, "m3", second, "duplicate", idx=1)
    attachment(store, "m5", kept, "stored")
    attachment(store, "m6", None, "pending")

    store = reopened(store, path)
    assert labels(store) == {"m1": "stored", "m2": "stored", "m3": "duplicate",
                             "m5": "stored", "m6": "pending"}
    (record,) = store.audit_actions("documents.settle")
    assert record["detail"] == {"documents": [first, second]}
