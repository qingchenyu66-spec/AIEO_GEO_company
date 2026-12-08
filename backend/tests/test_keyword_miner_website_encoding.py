import ast
import codecs
import gzip
import html
import io
import re
import zlib
from pathlib import Path

import pytest


def decoder():
    path = Path(__file__).resolve().parents[2] / "services/keyword-miner/app.py"
    tree = ast.parse(path.read_text())
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "decode_website_response")
    scope = dict(codecs=codecs, gzip=gzip, html=html, io=io, re=re, zlib=zlib)
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), scope)
    return scope["decode_website_response"]


@pytest.mark.parametrize("compression", ["gzip", "deflate", "identity"])
@pytest.mark.parametrize("charset", ["utf-8", "gb2312"])
def test_compressed_chinese_webpage_decodes_before_reading(compression, charset):
    raw = '<html><meta charset="{}"><p>企业产品服务介绍</p></html>'.format(charset).encode(charset)
    if compression == "gzip":
        raw = gzip.compress(raw)
    elif compression == "deflate":
        raw = zlib.compress(raw)
    result = decoder()(raw, compression, "text/html; charset=" + charset)
    assert "企业产品服务介绍" in result


def test_gzip_without_encoding_header():
    assert decoder()(gzip.compress("官网中文".encode())) == "官网中文"


def test_unknown_charset_falls_back_to_actual_encoding():
    assert decoder()("官网中文".encode(), "", "text/html; charset=invalid") == "官网中文"
