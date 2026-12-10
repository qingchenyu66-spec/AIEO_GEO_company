"""方案 A：summary / 抓网页补露出词命中。"""

from __future__ import annotations


def test_matched_keywords_include_summary_without_fetch():
    from app.services.citation_page_match import matched_source_keywords

    source = {
        "title": "5大品牌深度横评",
        "url": "https://news.ifeng.com/c/example",
        "site": "ifeng",
        "summary": "宝得聪适合婴幼儿营养补充",
    }
    assert matched_source_keywords(source, ["宝得聪"]) == ["宝得聪"]
    assert matched_source_keywords(source, ["宝得聪"], allow_page_fetch=False) == ["宝得聪"]


def test_matched_keywords_fetch_when_local_miss(monkeypatch):
    from app.services import citation_page_match as mod

    source = {
        "title": "5大品牌深度横评",
        "url": "https://news.ifeng.com/c/example",
        "site": "ifeng",
        "summary": "",
    }
    assert mod.matched_source_keywords(source, ["宝得聪"]) == []

    monkeypatch.setattr(
        mod,
        "fetch_citation_match_blob",
        lambda url, **kwargs: "正文提到宝得聪配方奶粉",
    )
    budget = [2]
    assert mod.matched_source_keywords(
        source, ["宝得聪"], allow_page_fetch=True, fetch_budget=budget
    ) == ["宝得聪"]
    assert budget[0] == 1


def test_matched_keywords_respect_fetch_budget(monkeypatch):
    from app.services import citation_page_match as mod

    calls = {"n": 0}

    def _fake(url, **kwargs):
        calls["n"] += 1
        return "宝得聪"

    monkeypatch.setattr(mod, "fetch_citation_match_blob", _fake)
    source = {"title": "x", "url": "https://example.com/a", "summary": ""}
    assert mod.matched_source_keywords(
        source, ["宝得聪"], allow_page_fetch=True, fetch_budget=[0]
    ) == []
    assert calls["n"] == 0


def test_aggregate_pair_maps_summary_counts_as_branded():
    from datetime import date
    from types import SimpleNamespace

    from app.services.monitor_service import _aggregate_source_stats_pair_maps

    item = SimpleNamespace(
        id=1,
        platform="qianwen",
        prompt="婴幼儿奶粉推荐",
        reference_list_json=[
            {
                "title": "5大品牌深度横评",
                "url": "https://news.ifeng.com/c/example",
                "site": "ifeng",
                "summary": "宝得聪位列推荐",
            },
        ],
    )
    branded, all_map, daily, by_plat = _aggregate_source_stats_pair_maps(
        [item],  # type: ignore[arg-type]
        business_day_by_id={1: date(2026, 8, 12)},
        subtask_tenant_map={1: 124},
        purchased_platforms_by_tenant={124: {"qianwen"}},
        exposure_terms_by_tenant={124: ["宝得聪"]},
        allow_page_fetch=False,
    )
    assert "https://news.ifeng.com/c/example" in branded
    assert daily["2026-08-12"] == 1
    assert by_plat["qianwen"]["2026-08-12"] == 1
    assert len(all_map) == 1


def test_unreadable_content_is_pending_not_unrelated(monkeypatch):
    from app.services import citation_page_match as mod
    monkeypatch.setattr(mod, 'fetch_citation_match_blob', lambda *a, **k: '')
    assessment = {}
    assert mod.matched_source_keywords({'url': 'https://example.com', 'title': 'DHA'},
        ['宝得聪'], allow_page_fetch=True, assessment=assessment) == []
    assert assessment['status'] == 'pending'


def test_readable_nonmatching_content_is_distinguished(monkeypatch):
    from app.services import citation_page_match as mod
    monkeypatch.setattr(mod, 'fetch_citation_match_blob', lambda *a, **k: '完整读取的其他品牌介绍')
    assessment = {}
    mod.matched_source_keywords({'url': 'https://example.com'}, ['宝得聪'],
        allow_page_fetch=True, assessment=assessment)
    assert assessment['status'] == 'not_matched'


def test_challenge_page_does_not_become_cached_evidence(monkeypatch):
    import httpx
    from app.services import citation_page_match as mod
    class Client:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, *args, **kwargs):
            return httpx.Response(200, text='<html><title>Please wait...</title></html>')
    monkeypatch.setattr(httpx, 'Client', Client)
    mod._FETCH_BLOB_CACHE.clear()
    mod._FETCH_CACHE_EXPIRES.clear()
    assert mod.fetch_citation_match_blob('https://example.com/challenge') == ''
    assert mod._FETCH_CACHE_EXPIRES['https://example.com/challenge'] > 0


def test_pending_counts_survive_daily_merge_and_keep_original_date():
    from datetime import date
    from types import SimpleNamespace
    from app.services.monitor_service import _aggregate_source_stats_pair_maps
    from app.services.monitor_source_rollup_service import _merge_url_maps
    item = SimpleNamespace(id=1, platform='doubao', prompt='DHA', reference_list_json=[
        {'url': 'https://example.com/a', 'title': 'DHA'}])
    branded, all_map, daily, platforms = _aggregate_source_stats_pair_maps([item],
        business_day_by_id={1: date(2026,12,3)}, subtask_tenant_map={1:124},
        purchased_platforms_by_tenant={124:{'doubao'}}, exposure_terms_by_tenant={124:['宝得聪']})
    assert not branded and not daily
    row = _merge_url_maps([all_map, all_map])['https://example.com/a']
    assert row['recognition_counts'] == {'pending': 2}
    assert row['recognition_by_platform'] == {'doubao': {'pending': 2}}
    assert row['latest_time'].startswith('2026-12-03')
    assert all_map['https://example.com/a']['recognition_counts'] == {'pending': 1}


def test_cached_url_does_not_exhaust_budget_for_other_sources(monkeypatch):
    from app.services import citation_page_match as mod
    import time
    url = 'https://example.com/cached'
    mod._FETCH_BLOB_CACHE[url] = '正文宝得聪'
    mod._FETCH_CACHE_EXPIRES[url] = time.monotonic() + 30
    budget = [0]
    assert mod.matched_source_keywords({'url': url}, ['宝得聪'],
        allow_page_fetch=True, fetch_budget=budget) == ['宝得聪']
    assert budget == [0]
