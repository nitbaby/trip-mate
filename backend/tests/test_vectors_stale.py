import subprocess
import sys

from app import vectors


def _rows(trip, n=3):
    return [{"id": f"{trip}-{i}", "text": f"check-in time is {i} PM at hotel {trip}", "trip_id": trip,
             "doc_type": "confirmation", "document_id": f"doc-{trip}"} for i in range(n)]


def test_query_survives_vectors_added_by_another_process(client):
    """Found live: the long-running tool server queried a trip uploaded (by the backend process) after its Chroma index was
    loaded, and every search_docs for that trip failed with 'Error finding id'."""
    vectors.add_chunks(_rows("t1"))
    assert len(vectors.query("t1", "check-in time")) == 3  # this process loads its index
    code = ("import sys; sys.path.insert(0, %r); from app import vectors; vectors.add_chunks(%r)"
            % (str(__import__("pathlib").Path(vectors.__file__).resolve().parent.parent), _rows("t2")))
    subprocess.run([sys.executable, "-c", code], check=True)  # another process ingests a second trip
    assert len(vectors.query("t2", "check-in time")) == 3  # used to raise chromadb.errors.InternalError
    assert len(vectors.query("t1", "check-in time")) == 3
