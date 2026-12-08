import ast
import json
import re
from pathlib import Path
from unittest.mock import Mock

import pytest


def service(response):
    path = Path(__file__).resolve().parents[2] / "services/keyword-miner/app.py"
    names = {"validate_website_consistency", "extract_json", "execute_mine"}
    tree = ast.parse(path.read_text())
    scope = {
        "json": json, "re": re,
        "call_llm": Mock(return_value=json.dumps(response)),
        "require_llm": lambda: None,
        "validate_mine_payload": lambda payload: None,
        "normalize_website_url": lambda value: value,
        "fetch_url_text": Mock(return_value="某家企业的官网正文"),
        "select_mine": Mock(), "expand_mine": Mock(),
    }
    exec(compile(ast.Module(
        body=[node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names],
        type_ignores=[],
    ), str(path), "exec"), scope)
    return scope


@pytest.mark.parametrize("web,materials,field", [
    ("润科宝得聪", "", "润科"),
    ("其他企业的官网", "学霸郎儿童营养产品介绍", "学霸郎"),
    ("学霸郎品牌介绍", "", "学霸郎"),
    ("", "润科企业资料", "润科"),
])
def test_any_company_or_product_field_in_either_source_passes(web, materials, field):
    scope = service({"matches": [field], "issues": []})
    scope["validate_website_consistency"](
        "广东润科生命科学有限公司", "学霸郎/学龄和专注力",
        "https://example.com", web, materials,
    )


@pytest.mark.parametrize("matches", [[], ["不存在的品牌"], ["企"]])
def test_no_verified_match_stops_before_generation(matches):
    scope = service({"matches": matches, "issues": ["名称均无法对应"]})
    with pytest.raises(ValueError):
        scope["execute_mine"]({
            "company": "测试企业", "product": "测试产品", "web_url": "https://example.com",
            "task": "both",
        })
    scope["select_mine"].assert_not_called()
    scope["expand_mine"].assert_not_called()


def test_no_reference_keeps_existing_input_only_flow():
    scope = service({"matches": []})
    scope["validate_website_consistency"]("企业", "产品", "", "")
    scope["call_llm"].assert_not_called()


def test_unreadable_website_without_materials_requires_correction():
    scope = service({"matches": []})
    with pytest.raises(ValueError, match="未能读取官网"):
        scope["validate_website_consistency"]("企业", "产品", "https://example.com", "")
    scope["call_llm"].assert_not_called()


def test_uploaded_materials_are_passed_from_normal_generation_entry():
    scope = service({"matches": [], "issues": []})
    with pytest.raises(ValueError):
        scope["execute_mine"]({
            "company": "测试企业", "materials": "上传的客户资料",
            "web_url": "", "task": "both",
        })
    sent = json.loads(scope["call_llm"].call_args.args[1])
    assert sent["customer_materials"] == "上传的客户资料"
    scope["expand_mine"].assert_not_called()
