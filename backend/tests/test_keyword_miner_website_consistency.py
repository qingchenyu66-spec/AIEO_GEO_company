import ast
import json
from pathlib import Path
from unittest.mock import Mock

import pytest


def service(response):
    path = Path(__file__).resolve().parents[2] / "services/keyword-miner/app.py"
    names = {"validate_website_consistency", "extract_json", "execute_mine"}
    tree = ast.parse(path.read_text())
    scope = {
        "json": json,
        "call_llm": Mock(return_value=json.dumps(response)),
        "require_llm": lambda: None,
        "validate_mine_payload": lambda payload: None,
        "normalize_website_url": lambda value: value,
        "fetch_url_text": Mock(return_value="某家企业的官网正文"),
        "select_mine": Mock(),
        "expand_mine": Mock(),
    }
    exec(compile(ast.Module(
        body=[node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names],
        type_ignores=[],
    ), str(path), "exec"), scope)
    return scope


@pytest.mark.parametrize("status", ["conflict", "uncertain", "invalid"])
def test_conflict_or_unverified_website_stops_before_keyword_generation(status):
    scope = service({"status": status, "issues": ["官网主体与输入企业不同"]})
    with pytest.raises(ValueError):
        scope["execute_mine"]({
            "company": "测试企业", "product": "测试产品", "web_url": "https://example.com",
            "task": "both",
        })
    scope["select_mine"].assert_not_called()
    scope["expand_mine"].assert_not_called()


def test_verified_website_and_no_website_pass():
    scope = service({"status": "match", "issues": []})
    scope["validate_website_consistency"]("企业", "产品", "https://example.com", "正文")
    scope["call_llm"].assert_called_once()
    scope["call_llm"].reset_mock()
    scope["validate_website_consistency"]("企业", "产品", "", "")
    scope["call_llm"].assert_not_called()


def test_unreadable_website_requires_correction():
    scope = service({"status": "match"})
    with pytest.raises(ValueError, match="未能读取官网"):
        scope["validate_website_consistency"]("企业", "产品", "https://example.com", "")
    scope["call_llm"].assert_not_called()


def test_company_matches_but_product_not_listed_can_continue():
    scope = service({
        "status": "uncertain", "company_match": True,
        "product_status": "not_mentioned",
        "issues": ["润科宝得聪可关联输入企业，但首页未列出学霸郎系列"],
    })
    scope["validate_website_consistency"](
        "广东润科生命科学有限公司", "学霸郎/学龄和专注力",
        "https://www.baodecong.com", "润科宝得聪 学生专研DHA",
    )


@pytest.mark.parametrize("company_match,product_status", [(False, "not_mentioned"), (True, "conflict"), (True, "unknown")])
def test_unrelated_company_or_product_conflict_still_stops(company_match, product_status):
    scope = service({
        "status": "uncertain", "company_match": company_match,
        "product_status": product_status, "issues": ["需要核对"],
    })
    with pytest.raises(ValueError):
        scope["validate_website_consistency"]("企业", "产品", "https://example.com", "正文")
