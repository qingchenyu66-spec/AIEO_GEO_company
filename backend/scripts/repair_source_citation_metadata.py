#!/usr/bin/env python3
"""补齐既有引用元数据并重算原业务日；默认只生成备份和预览，不写库。

只按完全相同 URL 合并，禁止带入补录前旧回答的额外引用。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select, update
from app.core.database import SessionLocal
from app.models.monitor import GeoMonitorSourceDaily, GeoMonitorSubtask
from app.services.brand_service import get_brand_asset, active_keyword_groups, brand_exposure_terms, tenant_purchased_platforms
from app.services.citation_page_match import fetch_citation_match_blob
from app.services.monitor_service import invalidate_monitor_summary_cache
from app.services.monitor_source_rollup_service import rebuild_source_daily_for_day
from app.core.read_cache import source_stats_config_fingerprint
from app.services.monitor_stats_service import load_subtasks_for_business_date_range
from app.services.share_page_fetch_service import fetch_share_page


def merge_metadata(current, candidates):
    by_url = {}
    for source in candidates:
        if isinstance(source, dict) and source.get('url'):
            by_url.setdefault(source['url'], []).append(source)
    result = copy.deepcopy(current or [])
    for source in result:
        for candidate in by_url.get(source.get('url'), []):
            for key in ('summary', 'site', 'publishTime'):
                if not source.get(key) and candidate.get(key):
                    source[key] = candidate[key]
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--tenant-id', type=int, required=True)
    p.add_argument('--start', type=date.fromisoformat, required=True)
    p.add_argument('--end', type=date.fromisoformat, required=True)
    p.add_argument('--platform', default='doubao')
    p.add_argument('--backup-dir', type=Path, required=True)
    p.add_argument('--apply', action='store_true')
    args = p.parse_args()
    if not 0 <= (args.end - args.start).days <= 30:
        p.error('仅允许一次处理最多31天')
    args.backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(args.backup_dir, 0o700)
    with SessionLocal() as db:
        rows, _, days = load_subtasks_for_business_date_range(db, args.tenant_id,
            start_date=args.start, end_date=args.end)
        rows = [r for r in rows if r.platform == args.platform]
        original = {r.id: copy.deepcopy(r.reference_list_json or []) for r in rows}
        snapshot = {'tenant_id': args.tenant_id, 'start': str(args.start), 'end': str(args.end),
            'subtasks': [{'id': r.id, 'subtask_id': r.subtask_id, 'updated_at': str(r.updated_at),
                         'references': original[r.id]} for r in rows],
            'daily': [{'stat_date': str(r.stat_date), 'config_fp': r.config_fp,
                       'branded_json': r.branded_json, 'all_json': r.all_json,
                       'daily_branded_count': r.daily_branded_count,
                       'daily_by_platform_json': r.daily_by_platform_json,
                       'updated_at': str(r.updated_at)}
                      for r in db.scalars(select(GeoMonitorSourceDaily).where(
                          GeoMonitorSourceDaily.tenant_id == args.tenant_id,
                          GeoMonitorSourceDaily.stat_date >= args.start,
                          GeoMonitorSourceDaily.stat_date <= args.end))]}
        backup = args.backup_dir / ('before-' + datetime.now().strftime('%Y%m%d%H%M%S') + '.json')
        with backup.open('x') as f:
            os.chmod(backup, 0o600)
            json.dump(snapshot, f, ensure_ascii=False, default=str)
        prepared, targets = {}, {}
        for r in rows:
            raw = r.raw_result_json or {}
            # 只补现有 URL 的字段；绝不恢复旧答案的其他引用。
            prepared[r.id] = merge_metadata(original[r.id], raw.get('referenceList') or [])
            url = str(raw.get('snapshot_url') or '').strip()
            host = urlsplit(url).hostname or ''
            if urlsplit(url).scheme == 'https' and (host == 'doubao.com' or host.endswith('.doubao.com')):
                targets.setdefault(url, []).append(r.id)
        db.rollback()  # 所有慢速外部读取都在事务外进行。

        def fetch(url):
            try:
                return fetch_share_page(url, timeout_ms=15000).references
            except Exception:
                return []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(fetch, url): url for url in targets}
            for future in as_completed(futures):
                url = futures[future]
                refs = future.result()
                for row_id in targets[url]:
                    prepared[row_id] = merge_metadata(prepared[row_id], refs)
                print(json.dumps({'phase': 'share', 'processed': sum(f.done() for f in futures),
                                  'total': len(futures), 'references': len(refs)}, ensure_ascii=False), flush=True)

        # URL 集合来自当前引用；普通正文读取失败不尝试绕过验证。
        urls = {s['url'] for refs in prepared.values() for s in refs
                if isinstance(s.get('url'), str) and s['url'].startswith(('http://', 'https://'))
                and not s.get('summary')}
        with ThreadPoolExecutor(max_workers=3) as pool:
            blobs = {}
            futures = {pool.submit(fetch_citation_match_blob, url, timeout_s=4): url for url in urls}
            for future in as_completed(futures):
                blobs[futures[future]] = future.result()
        for refs in prepared.values():
            for source in refs:
                blob = blobs.get(source.get('url'))
                if not source.get('summary') and blob:
                    source['summary'] = blob[:10000]
                    source['summary_source'] = 'citation_page_excerpt'
        enriched = sum(not s.get('summary') and bool(new.get('summary'))
            for r in rows for s, new in zip(original[r.id], prepared[r.id]))
        print(json.dumps({'phase': 'preview', 'subtasks': len(rows), 'enriched_references': enriched,
                          'unreadable_unique_urls': sum(not v for v in blobs.values()),
                          'apply': args.apply, 'backup': str(backup)}, ensure_ascii=False), flush=True)
        if not args.apply:
            return
        # 启动时只读，写前逐行确认，防止覆盖正在进行的人工补录。
        for r in rows:
            locked = db.scalar(select(GeoMonitorSubtask).where(GeoMonitorSubtask.id == r.id).with_for_update())
            if locked.reference_list_json != original[r.id]:
                raise RuntimeError('引用已被其他操作修改，停止并回滚')
            db.execute(update(GeoMonitorSubtask).where(GeoMonitorSubtask.id == r.id).values(
                reference_list_json=prepared[r.id] or None, updated_at=locked.updated_at))
        db.commit()
        asset = get_brand_asset(db, args.tenant_id)
        terms = brand_exposure_terms(asset, active_keyword_groups(db, args.tenant_id))
        purchased = set(tenant_purchased_platforms(db, args.tenant_id, asset))
        fp = source_stats_config_fingerprint(terms, purchased)
        d = args.start
        totals = Counter()
        while d <= args.end:
            row = rebuild_source_daily_for_day(db, tenant_id=args.tenant_id, stat_date=d,
                purchased_platforms=purchased, exposure_terms=terms, config_fp=fp)
            db.commit()
            for source in (row.all_json or {}).values():
                totals.update((source.get('recognition_by_platform') or {}).get(args.platform, {}))
            print(json.dumps({'phase': 'rebuilt', 'day': str(d),
                'brand_citations': row.daily_by_platform_json.get(args.platform, 0)}, ensure_ascii=False), flush=True)
            d += timedelta(days=1)
        invalidate_monitor_summary_cache(args.tenant_id, bust_overview=False)
        print(json.dumps({'phase': 'complete', 'counts': dict(totals), 'terms': terms}, ensure_ascii=False), flush=True)

if __name__ == '__main__':
    main()
