"""工作区文件读写。工具层与 wiki 层共用。

两件事必须显式处理，因为两者的默认行为都会**静默出错**：

1. **原子替换**：先写同目录临时文件并 fsync，再 `os.replace`。直接 `write_text`
   在被杀时会留下截断的文件，而续跑重放那次编辑时又找不到 `old_string`——
   "续跑结果与不中断一致"这条不变量正好是在这里被打破的。
2. **不做换行归一化**：读写都用 `newline=""`。默认的 universal newlines 会把
   CRLF 读成 LF，于是"只改一行"会静默把整个文件的换行符改掉。

两者都没有报错路径，所以只能靠代码结构保证，不能靠调用方记得。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path


def read_text_exact(path: Path) -> str:
    """按字节原样读入，不把 CRLF 归一化成 LF。"""
    with path.open("r", encoding="utf-8", newline="") as fh:
        return fh.read()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + fsync + `os.replace`：要么是旧内容，要么是新内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
