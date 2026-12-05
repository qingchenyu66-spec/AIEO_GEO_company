"""Exercise standalone keyword-miner helpers without starting its service."""
import ast
import re
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch
import json


def helpers():
    path = Path(__file__).resolve().parents[2] / "services/keyword-miner/app.py"
    tree = ast.parse(path.read_text())
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {"normalize_website_url", "call_llm"}]
    scope = {
        "re": re, "urllib": urllib, "json": json,
        "LLM_API_KEY": "test", "LLM_BASE_URL": "https://api.deepseek.com/v1",
        "LLM_MODEL": "deepseek-chat", "LLM_TEMPERATURE": 0.7,
    }
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), scope)
    return scope


def test_website_url_accepts_bare_domain_and_preserves_explicit_schemes():
    normalize = helpers()["normalize_website_url"]
    for raw, expected in [
        (" example.com ", "https://example.com"),
        ("www.example.com/about?q=1", "https://www.example.com/about?q=1"),
        ("//example.com/about", "https://example.com/about"),
        ("https://example.com", "https://example.com"),
        ("http://example.com", "http://example.com"),
        ("file:///etc/passwd", "file:///etc/passwd"),
        ("javascript:alert(1)", "javascript:alert(1)"),
        ("", ""),
    ]:
        assert normalize(raw) == expected


def test_payment_error_explains_model_balance_without_server_details():
    call = helpers()["call_llm"]
    error = urllib.error.HTTPError("https://api.deepseek.com/v1/chat/completions", 402, "Payment Required", {}, None)
    with patch("urllib.request.urlopen", side_effect=error):
        result = call("system", "user")
    assert result.startswith("ERROR:")
    assert "余额不足" in result
