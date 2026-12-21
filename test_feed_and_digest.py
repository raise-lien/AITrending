"""Offline checks for feed parsing helpers and optional digest flags."""

import os

from datetime import datetime, timezone

from fetcher import (
    _arxiv_category,
    _extract_summary,
    _looks_like_html,
    _summary_from_html,
    _within_window,
    is_feed_stale,
    stale_after_days,
)
from llm import digest_enabled, public_llm_error


class _Entry(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def test_extract_summary_falls_back_to_description():
    entry = _Entry(description="<p>模型发布了新的推理接口。</p>")
    assert "推理接口" in (_extract_summary(entry) or "")


def test_html_feed_detection():
    assert _looks_like_html("<!DOCTYPE html><html><body>nope</body></html>")
    assert not _looks_like_html("<?xml version='1.0'?><rss></rss>")


def test_arxiv_category_from_rss_url():
    assert _arxiv_category("https://rss.arxiv.org/rss/cs.CL") == "cs.CL"
    assert _arxiv_category("https://export.arxiv.org/rss/cs.AI") == "cs.AI"


def test_page_summary_skips_huggingface_site_tagline():
    html = """
    <html><head>
      <meta property="og:description" content="We’re on a journey to advance and democratize artificial intelligence through open source and open science.">
    </head><body>
      <div class="blog-content">
        <h1>Introducing Diffusers.js</h1>
        <p>Upvote 45 Joshua Follow TL;DR From Transformers.js to Diffusers.js Getting started</p>
        <p>Today we are releasing Diffusers.js, a JavaScript library that runs state-of-the-art diffusion models locally in the browser.</p>
      </div>
    </body></html>
    """
    summary = _summary_from_html(html) or ""
    assert "Diffusers.js" in summary
    assert "democratize artificial intelligence" not in summary
    assert "Upvote" not in summary


def test_stale_feed_uses_newest_item_age():
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    assert is_feed_stale("2026-11-26T00:00:00Z", 14, now=now)
    assert not is_feed_stale("2026-12-18T00:00:00Z", 14, now=now)
    assert stale_after_days({"category": "个人博客"}) == 240
    assert stale_after_days({"category": "开源热榜", "stale_after_days": 14}) == 14


def test_page_summary_skips_generic_blog_meta():
    html = """
    <html><head>
      <meta property="og:description" content="A Blog post by NVIDIA on Hugging Face">
    </head><body>
      <p>Sign up for the newsletter and log in to continue reading more stories today.</p>
      <p>For Arabic transcription, the model word error rate dropped after the prompt language changed.</p>
    </body></html>
    """
    summary = _summary_from_html(html) or ""
    assert "word error rate" in summary
    assert "Blog post by" not in summary


def test_recent_items_stay_inside_age_window():
    assert _within_window("2026-12-01T00:00:00Z", 90)
    assert not _within_window("2018-01-01T00:00:00Z", 90)
    assert _within_window(None, 90)
    assert _within_window("2018-01-01T00:00:00Z", 0)


def test_digest_stays_off_unless_enabled(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.delenv("DIGEST_ENABLED", raising=False)
    assert digest_enabled() is False
    monkeypatch.setenv("DIGEST_ENABLED", "true")
    assert digest_enabled() is True


def test_public_error_hides_upstream_payload():
    message = public_llm_error('LLM HTTP 402: {"error":{"message":"Insufficient Balance"}}')
    assert "余额不足" in message
    assert "Insufficient" not in message
    assert "{" not in message


if __name__ == "__main__":
    test_extract_summary_falls_back_to_description()
    test_html_feed_detection()
    test_arxiv_category_from_rss_url()
    test_page_summary_skips_generic_blog_meta()
    test_page_summary_skips_huggingface_site_tagline()
    test_stale_feed_uses_newest_item_age()
    test_recent_items_stay_inside_age_window()

    class _Patch:
        def setenv(self, key, value):
            os.environ[key] = value

        def delenv(self, key, raising=False):
            os.environ.pop(key, None)

    test_digest_stays_off_unless_enabled(_Patch())
    test_public_error_hides_upstream_payload()
    print("ok")
