from __future__ import annotations

import json
from pathlib import Path

from scripts import form_worker, merge_feed_shards


def _row(url: str, source: str) -> dict[str, object]:
    return {
        "url": url,
        "source": source,
        "form_verified": True,
    }


def test_merge_feed_drops_tr_sources_and_tr_domains(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(merge_feed_shards.cc_discover, "_keep", lambda _url: True)
    monkeypatch.setattr(merge_feed_shards.easy_score, "from_contact_url", lambda _url: (90, ""))
    feed = tmp_path / "ready_queue.json"
    shards = tmp_path / "shards"
    shards.mkdir()
    feed.write_text(
        json.dumps(
            {
                "urls": [
                    _row("https://old-tr-source.example/contact", "commoncrawl-tr"),
                    _row("https://old-tr-domain.tr/contact", "commoncrawl-global"),
                    _row("https://old-tr-profile.example/contact", "commoncrawl-global")
                    | {"profile": "tr"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (shards / "commoncrawl-tr-0.json").write_text(
        json.dumps(
            {
                "source": "commoncrawl-tr",
                "profile": "tr",
                "urls": [_row("https://tr-source.example/contact", "commoncrawl-tr")],
            }
        ),
        encoding="utf-8",
    )
    (shards / "commoncrawl-global-0.json").write_text(
        json.dumps(
            {
                "source": "commoncrawl-global",
                "profile": "global",
                "urls": [_row("https://global.example/contact", "commoncrawl-global")],
            }
        ),
        encoding="utf-8",
    )

    merged = merge_feed_shards.merge(feed_path=feed, shard_dir=shards, cap=10)

    assert [row["url"] for row in merged["urls"]] == ["https://global.example/contact"]


def test_form_worker_does_not_read_tr_source_shards(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(form_worker, "ROOT", tmp_path)
    feed_dir = tmp_path / "feeds"
    shard_dir = feed_dir / "shards"
    shard_dir.mkdir(parents=True)
    (feed_dir / "ready_queue.json").write_text(
        json.dumps(
            {
                "urls": [
                    _row("https://feed.example/contact", "global") | {"easy_score": 90},
                    _row("https://feed-tr-source.example/contact", "commoncrawl-tr")
                    | {"easy_score": 100},
                ]
            }
        ),
        encoding="utf-8",
    )
    (shard_dir / "commoncrawl-tr-0.json").write_text(
        json.dumps(
            {
                "source": "commoncrawl-tr",
                "profile": "tr",
                "urls": [
                    _row("https://tr-source.example/contact", "commoncrawl-tr")
                    | {"easy_score": 100}
                ],
            }
        ),
        encoding="utf-8",
    )
    (shard_dir / "commoncrawl-global-0.json").write_text(
        json.dumps(
            {
                "source": "commoncrawl-global",
                "profile": "global",
                "urls": [
                    _row("https://global.example/contact", "commoncrawl-global")
                    | {"easy_score": 80}
                ],
            }
        ),
        encoding="utf-8",
    )

    assert form_worker.load_targets(min_score=70, limit=10) == [
        "https://feed.example/contact",
        "https://global.example/contact",
    ]
