"""Offline synthetic export cleanup regressions; never opens an Anki profile."""
import contextlib
import io
import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import export_anki_package_v1 as exporter


def fixture(root):
    media = root / "media"
    media.mkdir()
    # Synthetic bytes sufficient for the exporter's file/hash contract; no OCR.
    image = media / "fixture.png"
    image.write_bytes(b"synthetic image fixture; not a real source")
    card = {
        "card_key": "synthetic-export-cleanup-key",
        "question": "Synthetic question?",
        "answer": "Synthetic answer.",
        "source": {"document_title": "SYNTHETIC ONLY", "page_start": 2,
                   "source_url": "https://example.invalid/test#page=2"},
        "tags": ["synthetic", "test_only"],
        "media": [{"kind": "pdf_page", "filename": image.name, "sha256": exporter.sha256_file(image)}],
    }
    manifest = root / "input.json"
    manifest.write_text(json.dumps({"schema_version": exporter.SUPPORTED_SCHEMA,
        "deck": {"name": "TEST ONLY :: export cleanup"}, "cards": [card]}), encoding="utf-8")
    return manifest, media, card


def run_export(manifest, media, output):
    with patch("sys.argv", ["exporter", str(manifest), "--output", str(output),
                            "--media-root", str(media)]):
        with contextlib.redirect_stdout(io.StringIO()):
            exporter.main()


def test_success_has_valid_note_media_and_no_temporary_database():
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        manifest, media, card = fixture(root)
        scratch = root / "scratch"
        scratch.mkdir()
        output = root / "test.apkg"
        with patch.object(tempfile, "tempdir", str(scratch)):
            run_export(manifest, media, output)
        assert not list(scratch.iterdir()), "Export leaked temporary database outside package"
        note, _, guid = exporter.note_from_card(card, exporter.model(), media)
        with patch.object(tempfile, "tempdir", str(scratch)):
            assert exporter.verify_package(output, {guid}, 1)["note_count"] == 1
        with zipfile.ZipFile(output) as package:
            assert set(package.namelist()) == {"collection.anki2", "media", "0"}
            assert json.loads(package.read("media")) == {"0": "fixture.png"}
            assert package.read("0") == (media / "fixture.png").read_bytes()
        assert note.fields[6] == "p.2"
        assert note.fields[11] == card["card_key"]
        assert not list(scratch.iterdir())


def failure_case(target):
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        manifest, media, _ = fixture(root)
        scratch = root / "scratch"
        scratch.mkdir()
        output = root / "test.apkg"
        # Seed a partial DB write so cleanup is required on the error path too.
        def fail_db(package, cursor, timestamp, id_gen):
            cursor.execute("create table disposable_test(value text)")
            cursor.execute("insert into disposable_test values ('synthetic')")
            raise RuntimeError("synthetic database write failure")
        kwargs = {"new": fail_db} if target.endswith("write_to_db") else {
            "side_effect": RuntimeError("synthetic zip assembly failure")}
        with patch.object(tempfile, "tempdir", str(scratch)), patch(target, **kwargs):
            try:
                run_export(manifest, media, output)
            except SystemExit as exc:
                assert "Anki package export failed" in str(exc)
            else:
                raise AssertionError("Expected synthetic export failure")
        assert not output.exists(), "Failed export left a partial package"
        assert not list(scratch.iterdir()), "Failed export leaked temporary database"


def test_database_failure_cleans_temporary_files_and_partial_package():
    failure_case("genanki.Package.write_to_db")


def test_zip_failure_cleans_temporary_files_and_partial_package():
    failure_case("zipfile.ZipFile.writestr")


if __name__ == "__main__":
    tests = [fn for name, fn in list(globals().items()) if name.startswith("test_") and callable(fn)]
    for test in tests:
        test()
        print(test.__name__ + ": PASS")
    print(f"Anki exporter cleanup: {len(tests)}/{len(tests)} PASS (synthetic only)")
