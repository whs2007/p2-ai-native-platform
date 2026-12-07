"""`auth issue` 的终端回显契约：令牌默认只落盘，明文必须显式 `--show-token`。

矩阵 #31「密钥/权限收敛」曾把「auth issue 打印 token」记为声明保留项，代码其实
已收敛（默认不回显 + 0600），但这条行为此前没有任何测试保护——一次「顺手加个
print 方便调试」就能悄悄回退。这里把输出形状钉住：

- 默认：终端无 token 串，提示去哪看，文件里有 token；
- `--show-token`：终端才有 token 串。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from specflow import auth
from specflow.cli import main


def test_auth_issue_does_not_echo_token_by_default(settings, repo: Path, capsys) -> None:
    """默认签发：令牌落盘（仅本人可读），终端不出现明文。"""
    code = main(["auth", "issue", "--as", "tester"], settings=settings)
    assert code == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    path = auth.identity_path(settings)
    assert path.is_file(), "令牌必须落盘，否则用户拿不到身份"
    body = json.loads(path.read_text(encoding="utf-8"))
    token = body["token"]
    assert token and isinstance(token, str)

    assert token not in combined, "默认回显了令牌明文"
    assert "PLATFORM_TOKEN=" not in combined
    assert str(path) in combined, "没告诉用户令牌写去哪了"
    assert "--show-token" in combined, "没告诉用户怎么取明文"
    if os.name != "nt":  # Windows 的 chmod 语义不同，交给 CI 的 Linux 矩阵覆盖
        assert os.stat(path).st_mode & 0o077 == 0, "身份令牌文件不该对组/其他人可读"


def test_auth_issue_echoes_token_only_with_flag(settings, repo: Path, capsys) -> None:
    """显式 `--show-token` 时才回显——便利与风险都由调用方主动选择。"""
    code = main(["auth", "issue", "--as", "tester", "--show-token"], settings=settings)
    assert code == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    token = json.loads(auth.identity_path(settings).read_text(encoding="utf-8"))["token"]
    assert f"PLATFORM_TOKEN={token}" in combined
