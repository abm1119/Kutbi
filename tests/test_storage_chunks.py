from backend.services.storage_service import StorageService


def test_save_transcript_chunks_appends_readable_local_log(monkeypatch, tmp_path):
    log_path = tmp_path / "logs" / "transcript_chunks.log"
    monkeypatch.setattr(
        "backend.services.storage_service.TRANSCRIPT_CHUNKS_LOG", log_path
    )
    storage = StorageService(tmp_path / "app_data.db")
    storage.save_video_metadata(
        {
            "video_id": "video-123",
            "title": "Test video",
            "url": "https://example.test/video-123",
        }
    )

    storage.save_transcript_chunks(
        "video-123", ["First transcript chunk.", "Second transcript chunk."]
    )

    log = log_path.read_text(encoding="utf-8")
    assert "video_id=video-123" in log
    assert "source=transcript_chunker chunks=2" in log
    assert "--- chunk 1/2" in log
    assert "First transcript chunk." in log
    assert "--- chunk 2/2" in log
    assert "Second transcript chunk." in log
