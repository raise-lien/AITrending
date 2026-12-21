"""Offline checks for feed parsing helpers and optional digest flags."""

import os

from fetcher import (
    _arxiv_category,
    _extract_summary,
    _looks_like_html,
    _summary_from_html,
    _within_window,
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
    test_recent_items_stay_inside_age_window()

    class _Patch:
        def setenv(self, key, value):
            os.environ[key] = value

        def delenv(self, key, raising=False):
            os.environ.pop(key, None)

    test_digest_stays_off_unless_enabled(_Patch())
    test_public_error_hides_upstream_payload()
    print("ok")
