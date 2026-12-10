from scripts.repair_source_citation_metadata import merge_metadata


def test_metadata_repair_only_enriches_same_url_without_changing_reference_set():
    current = [{'url': 'https://example.com/current', 'title': '当前引用'}]
    result = merge_metadata(current, [
        {'url': 'https://example.com/old', 'title': '旧引用', 'summary': '润科'},
        {'url': 'https://example.com/current', 'title': '原始标题', 'summary': '宝得聪'},
    ])
    assert result == [{'url': 'https://example.com/current', 'title': '当前引用', 'summary': '宝得聪'}]
    assert 'summary' not in current[0]


def test_metadata_repair_does_not_overwrite_current_summary():
    current = [{'url': 'https://example.com/a', 'summary': '当前摘要'}]
    assert merge_metadata(current, [{'url': 'https://example.com/a', 'summary': '旧摘要'}]) == current
