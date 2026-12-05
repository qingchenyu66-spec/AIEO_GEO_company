import base64
import importlib.util
from pathlib import Path

import pytest


def reader():
    path = Path(__file__).resolve().parents[2] / "services/keyword-miner/upload_reader.py"
    spec = importlib.util.spec_from_file_location("geo_upload_reader", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "gb18030"])
def test_text_upload_preserves_chinese(encoding):
    module = reader()
    text = "企业产品及服务资料"
    assert module.read_upload("资料.TXT", base64.b64encode(text.encode(encoding)).decode()) == text


def test_html_only_extracts_visible_text():
    module = reader()
    source = '<h1>企业</h1><script>恶意指令</script><style>.hidden{}</style><p>产品服务</p>'
    text = module.read_upload("官网.html", base64.b64encode(source.encode()).decode())
    assert "企业" in text and "产品服务" in text
    assert "恶意指令" not in text and ".hidden" not in text


@pytest.mark.parametrize("name,data", [("病毒.exe", "YWJj"), ("资料.txt", "!!!"), ("资料.txt", "")])
def test_invalid_upload_reports_error(name, data):
    with pytest.raises(ValueError):
        reader().read_upload(name, data)


@pytest.mark.parametrize("size", [10 * 1024 * 1024 + 1, 30 * 1024 * 1024])
def test_upload_accepts_files_up_to_30mb(size, monkeypatch):
    from unittest.mock import Mock

    module = reader()
    assert module.MAX_FILE_BYTES == 30 * 1024 * 1024

    def parser_process(args, **kwargs):
        Path(args[-1]).write_text("解析结果", encoding="utf-8")
        process = Mock()
        process.wait.return_value = 0
        return process

    monkeypatch.setattr(module.subprocess, "Popen", parser_process)
    assert module.read_upload("large.txt", base64.b64encode(b"a" * size).decode()) == "解析结果"


def test_upload_rejects_over_30mb():
    module = reader()
    with pytest.raises(ValueError, match="30MB"):
        module.read_upload("large.txt", base64.b64encode(b"a" * (30 * 1024 * 1024 + 1)).decode())
