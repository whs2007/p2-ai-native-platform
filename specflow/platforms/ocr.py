"""可插拔 OCR adapter（B1 / 矩阵 #35）。

三层解析顺序，缺一层就明确说缺，不静默伪造文本：

1. sidecar（`<image>.ocr.txt`）——离线可复跑的既有机制，永远最优先；
2. `SPECFLOW_OCR_CMD` 自定义命令模板——`{image}` 占位符，JSON 数组形式最稳
   （跨平台没有 shell 引号歧义）；为空时尝试 tesseract / paddleocr；
3. 都没有 → `status="unsupported"`，`provider="none"`，附原因。

所有外部 OCR 进程统一走 ExecutionGateway（ADR-023）：OCR 不是策略旁路。
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from specflow.execution.gateway import ExecutionGateway, ExecutionRequest

__all__ = ["OcrResult", "resolve_ocr_command", "run_ocr"]

OCR_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class OcrResult:
    """单张图片的 OCR 结果。`status` 三态：ok / unsupported / failed。"""

    status: str
    provider: str
    text: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "provider": self.provider, "text": self.text, "detail": self.detail}


def resolve_ocr_command(image: Path, env: dict[str, str] | None = None) -> list[str] | None:
    """解析出 OCR 命令 argv；检测不到任何提供方时返回 None（上层转 unsupported）。

    `SPECFLOW_OCR_CMD` 支持 JSON 数组（推荐）与空格分隔两种写法，
    `{image}` 占位符替换为图片绝对路径。
    """
    environ = env if env is not None else os.environ
    raw = str(environ.get("SPECFLOW_OCR_CMD", "")).strip()
    if raw:
        return _expand_template(raw, image)
    if shutil.which("tesseract"):
        return ["tesseract", str(image), "stdout", "-l", "chi_sim+eng"]
    if shutil.which("paddleocr"):
        return ["paddleocr", "--image", str(image)]
    return None


def _expand_template(raw: str, image: Path) -> list[str]:
    expanded = raw.replace("{image}", str(image))
    if raw.lstrip().startswith("["):
        try:
            argv = json.loads(expanded)
        except ValueError:
            argv = None
        if isinstance(argv, list) and all(isinstance(part, str) for part in argv) and argv:
            return argv
    return expanded.split()


def run_ocr(
    image: Path,
    *,
    timeout_s: float = OCR_TIMEOUT_S,
    gateway: ExecutionGateway | None = None,
    env: dict[str, str] | None = None,
) -> OcrResult:
    """对单张图片跑外部 OCR；命令经 ExecutionGateway，策略拒绝即失败。"""
    command = resolve_ocr_command(image, env=env)
    if command is None:
        return OcrResult(
            status="unsupported",
            provider="none",
            detail="未检测到 tesseract/paddleocr，也未设置 SPECFLOW_OCR_CMD——OCR 明确不可用，不伪造文本",
        )
    provider = Path(command[0]).name.lower()
    gw = gateway or ExecutionGateway()
    try:
        result = gw.run(
            ExecutionRequest(
                command=command,
                cwd=Path(image).parent,
                timeout_s=timeout_s,
                description=f"OCR: {Path(image).name}",
            )
        )
    except Exception as exc:  # GatewayDenied / 策略异常：fail-closed，不伪造文本
        return OcrResult(status="failed", provider=provider, detail=f"OCR 执行被拒绝或异常：{exc}")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-300:]
        return OcrResult(
            status="failed",
            provider=provider,
            detail=f"OCR 退出码 {result.returncode}：{detail}"
            if detail
            else f"OCR 退出码 {result.returncode}",
        )
    text = result.stdout.strip()
    if not text:
        return OcrResult(status="failed", provider=provider, detail="OCR 输出为空")
    return OcrResult(status="ok", provider=provider, text=text)
