"""`stub_server`：本地 HTTP stub 的契约单测（docs/07 §5.9）。

只监听 127.0.0.1 随机端口（port=0），不访问任何外部地址。
"""

from __future__ import annotations

import contextlib
import json
import threading
import typing
import urllib.error
import urllib.request

import pytest

from specflow.platforms.stub_server import _read, _slugify, make_server

TOKEN = "dev-token"


# ---------------------------------------------------------------------- #
# 工具
# ---------------------------------------------------------------------- #
@contextlib.contextmanager
def running_stub(token: str = TOKEN) -> typing.Iterator[tuple[object, str]]:
    server = make_server(port=0, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def request(
    base: str,
    path: str,
    *,
    token: str | None = TOKEN,
    method: str = "GET",
    payload: dict | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, dict | bytes]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data: bytes | None = None
    if raw_body is not None:
        data = raw_body
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, _decode(response)
    except urllib.error.HTTPError as exc:  # 4xx/5xx 走这里
        return exc.code, _decode_body(exc.read())


def _decode(response: typing.Any) -> dict | bytes:
    body = response.read()
    if response.headers.get("Content-Type", "").startswith("application/json"):
        return json.loads(body.decode("utf-8"))
    return body


def _decode_body(body: bytes) -> dict | bytes:
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body


# ---------------------------------------------------------------------- #
# 纯函数与数据加载
# ---------------------------------------------------------------------- #
def test_slugify_rules() -> None:
    assert _slugify("Excel Export Tool") == "excel-export-tool"
    assert _slugify("  中文 标题!!  ") == "feature"  # 非拉丁字符全被替换
    assert _slugify("") == "feature"


def test_read_missing_mock_data_raises() -> None:
    with pytest.raises(RuntimeError, match="stub 数据缺失"):
        _read("no-such-fixture")


def test_stub_state_initialized_without_network() -> None:
    server = make_server(port=0, token=TOKEN)
    try:
        assert server.token == TOKEN
        assert {doc["doc_id"] for doc in server._documents()} == {"DOC-2041", "DOC-2042"}
        assert server.next_feature_id() == "FEAT-1026"  # 现有最大 FEAT-1025
        assert server.claimed["DOC-2041"] is None
        assert server.bindings == [] and server.requests == []
        assert server.feature("FEAT-1024")["branch"] == "feature/visit-import"
        with pytest.raises(KeyError):
            server.feature("FEAT-9999")
        with pytest.raises(KeyError):
            server.document("DOC-9999")
    finally:
        server.server_close()


# ---------------------------------------------------------------------- #
# HTTP：鉴权
# ---------------------------------------------------------------------- #
def test_requests_without_or_with_wrong_token_are_rejected() -> None:
    with running_stub() as (_server, base):
        status, payload = request(base, "/api/v1/sso/whoami", token=None)
        assert status == 401 and payload["error"] == "unauthorized"

        status, payload = request(base, "/api/v1/sso/whoami", token="wrong-token")
        assert status == 401 and "Bearer Token" in payload["message"]


# ---------------------------------------------------------------------- #
# HTTP：SSO / 文档
# ---------------------------------------------------------------------- #
def test_whoami_docs_list_and_doc_detail() -> None:
    with running_stub() as (_server, base):
        status, who = request(base, "/api/v1/sso/whoami")
        assert status == 200 and who["user_id"] == "U-1001" and who["name"] == "lin.xu"

        status, docs = request(base, "/api/v1/docs")
        assert status == 200
        assert {item["doc_id"] for item in docs["items"]} == {"DOC-2041", "DOC-2042"}

        status, doc = request(base, "/api/v1/docs/DOC-2041")
        assert status == 200
        assert "拜访计划导入" in doc["title"]
        assert "store_code" in doc["text"]
        assert len(doc["images"]) == 2 and doc["claimed_by"] is None

        status, payload = request(base, "/api/v1/docs/DOC-9999")
        assert status == 404 and payload["error"] == "not_found"


def test_doc_download_returns_markdown_attachment() -> None:
    with running_stub() as (_server, base):
        req = urllib.request.Request(
            base + "/api/v1/docs/DOC-2041/download",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            body = response.read().decode("utf-8")
            assert response.headers["Content-Type"].startswith("text/markdown")
            assert 'filename="DOC-2041.md"' in response.headers["Content-Disposition"]
        assert "拜访计划导入" in body


# ---------------------------------------------------------------------- #
# HTTP：认领（先到先得）
# ---------------------------------------------------------------------- #
def test_doc_claim_first_wins() -> None:
    with running_stub() as (_server, base):
        status, first = request(
            base, "/api/v1/docs/DOC-2041/claim", method="POST", payload={"owner": "lin.xu"}
        )
        assert status == 200 and first["claimed"] is True and first["claimed_by"] == "lin.xu"

        status, second = request(
            base, "/api/v1/docs/DOC-2041/claim", method="POST", payload={"owner": "chen.yu"}
        )
        assert status == 200
        assert second["claimed"] is False and "已被 lin.xu" in second["reason"]

        # 同一 owner 重复认领仍然成功（幂等）
        status, again = request(
            base, "/api/v1/docs/DOC-2041/claim", method="POST", payload={"owner": "lin.xu"}
        )
        assert again["claimed"] is True

        status, _missing = request(
            base, "/api/v1/docs/DOC-9999/claim", method="POST", payload={"owner": "lin.xu"}
        )
        assert status == 404


def test_doc_ocr_returns_image_texts() -> None:
    with running_stub() as (_server, base):
        status, payload = request(base, "/api/v1/docs/DOC-2041/ocr", method="POST", payload={})
        assert status == 200
        assert payload["count"] == 2
        assert "ST-001,望京门店" in payload["text"]


# ---------------------------------------------------------------------- #
# HTTP：feature 创建 / 绑定 / 契约
# ---------------------------------------------------------------------- #
def test_feature_create_is_idempotent_by_name_and_supports_bind() -> None:
    with running_stub() as (_server, base):
        status, created = request(
            base, "/api/v1/features", method="POST", payload={"name": "Excel Export", "owner": "lin.xu"}
        )
        assert status == 200 and created["created"] is True
        assert created["feature_id"] == "FEAT-1026"
        assert created["branch"] == "feature/excel-export"

        status, duplicate = request(
            base, "/api/v1/features", method="POST", payload={"name": "Excel Export", "owner": "chen.yu"}
        )
        assert duplicate["created"] is False and duplicate["feature_id"] == "FEAT-1026"

        status, bound = request(
            base,
            "/api/v1/features/FEAT-1026/bind",
            method="POST",
            payload={"task_id": "T9", "branch": "feature/excel-export-t9"},
        )
        assert status == 200 and bound["bound"] is True and bound["task_id"] == "T9"

        status, contract = request(base, "/api/v1/features/FEAT-1024/contract")
        assert status == 200
        assert contract["branch"] == "feature/visit-import"
        assert "python -m pytest -q" in contract["required_checks"]

        status, _missing = request(base, "/api/v1/features/FEAT-9999/contract")
        assert status == 404


# ---------------------------------------------------------------------- #
# HTTP：流水线与 RPC
# ---------------------------------------------------------------------- #
def test_pipeline_get_post_and_rpc_dispatch() -> None:
    with running_stub() as (_server, base):
        status, run = request(base, "/api/v1/pipelines/RUN-2031")
        assert status == 200 and run["status"] == "passed" and run["duration_s"] == 42

        status, _missing_run = request(base, "/api/v1/pipelines/RUN-0000")
        assert status == 404

        status, started = request(
            base, "/api/v1/pipelines", method="POST", payload={"branch": "feature/excel-export"}
        )
        assert status == 200 and started["run_id"] == "RUN-2031"
        assert started["branch"] == "feature/excel-export"

        status, rpc = request(base, "/api/v1/rpc/visit.import.validate", method="POST", payload={})
        assert status == 200 and rpc["ok"] is True
        assert rpc["result"]["valid"] is True

        status, unknown_rpc = request(base, "/api/v1/rpc/no.such.method", method="POST", payload={})
        assert status == 404 and "未知 rpc 方法" in unknown_rpc["message"]


# ---------------------------------------------------------------------- #
# HTTP：未知路径 / 非法请求体 / 请求留痕
# ---------------------------------------------------------------------- #
def test_unknown_path_bad_json_body_and_request_log() -> None:
    with running_stub() as (server, base):
        status, payload = request(base, "/api/v1/unknown")
        assert status == 404 and payload["message"] == "/api/v1/unknown"

        status, payload = request(
            base,
            "/api/v1/docs/DOC-2041/claim",
            method="POST",
            raw_body=b"not json",
            token=TOKEN,
        )
        assert status == 400 and payload["error"] == "bad_request"
        assert "不是合法 JSON" in payload["message"]

        logged = {(item["method"], item["path"]) for item in server.requests}
        assert ("GET", "/api/v1/unknown") in logged
        assert ("POST", "/api/v1/docs/DOC-2041/claim") in logged


def test_download_path_without_trailing_segment_falls_to_doc_detail() -> None:
    """`/download` 后缀剥离逻辑：doc_id 为空时按普通 doc 详情处理 → 404。"""
    with running_stub() as (_server, base):
        status, _payload = request(base, "/api/v1/docs//download")
        assert status == 404
