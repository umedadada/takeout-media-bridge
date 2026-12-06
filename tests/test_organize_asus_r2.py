"""Unit tests for organize_asus_r2."""

from organize_asus_r2 import (
    MULTIPART_COPY_THRESHOLD,
    build_folder_tree,
    build_sorted_mappings,
    build_structure_snapshot,
    copy_and_verify_item,
    normalize_extension,
)


def test_normalize_extension():
    assert normalize_extension("IMG_001.JPG") == "jpg"
    assert normalize_extension("photo.jpeg") == "jpeg"
    assert normalize_extension("photo.jpeg", merge_jpeg=True) == "jpg"
    assert normalize_extension("README") == "no_ext"
    assert normalize_extension("archive.tar.gz") == "gz"


def test_build_sorted_mappings_flat_handles_collisions():
    items = [
        {"r2_key": "asus_webstorage/a/photo.JPG", "rel_path": "a/photo.JPG", "folder": "a", "filename": "photo.JPG", "ext": "jpg", "size_bytes": 100, "etag": "e1"},
        {"r2_key": "asus_webstorage/b/photo.jpg", "rel_path": "b/photo.jpg", "folder": "b", "filename": "photo.jpg", "ext": "jpg", "size_bytes": 200, "etag": "e2"},
        {"r2_key": "asus_webstorage/README", "rel_path": "README", "folder": "", "filename": "README", "ext": "no_ext", "size_bytes": 50, "etag": "e3"},
    ]
    mappings = build_sorted_mappings(items, dest_prefix="asus_webstorage_by_ext/", layout="flat")
    dests = [m["dest_key"] for m in mappings]

    assert dests[0] == "asus_webstorage_by_ext/jpg/photo.JPG"
    assert dests[1].startswith("asus_webstorage_by_ext/jpg/photo__")
    assert dests[1].endswith(".jpg")
    assert dests[2] == "asus_webstorage_by_ext/no_ext/README"
    assert len({d.lower() for d in dests}) == 3


def test_build_sorted_mappings_preserve_layout():
    items = [
        {"r2_key": "asus_webstorage/a/photo.JPG", "rel_path": "a/photo.JPG", "folder": "a", "filename": "photo.JPG", "ext": "jpg", "size_bytes": 100, "etag": "e1"},
        {"r2_key": "asus_webstorage/b/photo.jpg", "rel_path": "b/photo.jpg", "folder": "b", "filename": "photo.jpg", "ext": "jpg", "size_bytes": 200, "etag": "e2"},
    ]
    mappings = build_sorted_mappings(items, dest_prefix="asus_webstorage_by_ext/", layout="preserve")
    assert mappings[0]["dest_key"] == "asus_webstorage_by_ext/jpg/a/photo.JPG"
    assert mappings[1]["dest_key"] == "asus_webstorage_by_ext/jpg/b/photo.jpg"


def test_build_structure_snapshot_and_tree():
    items = [
        {"r2_key": "asus_webstorage/doc/a.pdf", "rel_path": "doc/a.pdf", "folder": "doc", "filename": "a.pdf", "ext": "pdf", "size_bytes": 1024, "etag": "e1", "last_modified": "2026-12-06T00:00:00Z"},
        {"r2_key": "asus_webstorage/root.zip", "rel_path": "root.zip", "folder": "", "filename": "root.zip", "ext": "zip", "size_bytes": 2048, "etag": "e2", "last_modified": "2026-12-06T00:00:00Z"},
    ]
    snap = build_structure_snapshot(items, bucket_name="takeout-archive", source_prefix="asus_webstorage/")
    assert snap["summary"]["total_files"] == 2
    assert snap["summary"]["total_bytes"] == 3072
    tree = build_folder_tree(items)
    assert tree["file_count"] == 2
    assert tree["children"]["doc"]["file_count"] == 1


def test_copy_and_verify_item_uses_multipart_for_large_files():
    calls = []

    class FakeClient:
        def head_object(self, Bucket, Key):
            if Key == "dest/big.zip" and any(c[0] == "complete" for c in calls):
                return {"ContentLength": MULTIPART_COPY_THRESHOLD + 10}
            raise RuntimeError("not found")

        def create_multipart_upload(self, Bucket, Key):
            calls.append(("create", Key))
            return {"UploadId": "u1"}

        def upload_part_copy(self, Bucket, CopySource, CopySourceRange, Key, PartNumber, UploadId):
            calls.append(("part", PartNumber, CopySourceRange))
            return {"CopyPartResult": {"ETag": f'"etag-{PartNumber}"'}}

        def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload):
            calls.append(("complete", len(MultipartUpload["Parts"])))

    item = {
        "source_key": "asus_webstorage/000/big.zip",
        "dest_key": "dest/big.zip",
        "size_bytes": MULTIPART_COPY_THRESHOLD + 10,
    }
    ok, msg = copy_and_verify_item(FakeClient(), "takeout-archive", item)
    assert ok
    assert msg == "copied_multipart"
    assert any(c[0] == "create" for c in calls)
    assert any(c[0] == "complete" for c in calls)
