"""把 Tectonic 当成 xelatex 用：一个最小转发器。

## 为什么需要它（而不是一个 `xelatex.cmd`）

上游 `paper_agents/latex.py` 是这样调用引擎的：

```python
subprocess.run(["xelatex", doc_name], cwd=doc_folder, input="\\n", capture_output=True)
subprocess.run(["bibtex", doc_stem], cwd=doc_folder, capture_output=True)
```

本机没有 TeX Live / MiKTeX，只有 **Tectonic**（单个 49 MB 可执行文件，按需
下载宏包，不需要几个 GB 的发行版）。

最直觉的做法是生成一个假 `xelatex.cmd` 丢进 PATH。**这条路在 Windows 上不通**：

    subprocess.run(["xelatex"], shell=False)   # 不会执行 .cmd

Windows 的 `CreateProcess` 只认 `.exe` / `.com`。`.cmd` 得靠 `cmd.exe` 解释，
而 `shell=False` 不会起 shell。实测把 shim 目录加进 PATH 之后，依然
`FileNotFoundError: [WinError 2]`。

所以改成**用 Python 自己转发**：`[sys.executable, 本文件, <tectonic>]`。
跨平台一致，不依赖 shell，不依赖 PATH。

## 两处接口差异，都得处理

**1. 它不认识的参数要剥掉。** 上游会传 `-interaction=nonstopmode`、
`-file-line-error` 之类；Tectonic 对未知参数直接报错退出。

**2. 上游传了 `input="\\n"`，Tectonic 会一直等标准输入。** 所以必须把 stdin
接到空设备，否则整个流程静默挂死（比报错更难查——它只是不返回）。

## 退出码

Tectonic 编译失败时返回非零，本转发器原样透传，上游因此能正常走进它的
错误处理分支（把日志写进 LaTeX log）。**不吞错误**是有意的：假成功比失败更糟。
"""

from __future__ import annotations

import os
import subprocess
import sys

#: Tectonic 不认的参数前缀，直接丢弃
_DROP_PREFIXES = ("-interaction=",)
#: Tectonic 不认的独立参数，直接丢弃
_DROP_EXACT = {
    "-file-line-error",
    "-halt-on-error",
    "-synctex=1",
    "-shell-escape",
    "-no-pdf",
    "-recorder",
}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：tectonic_xelatex.py <tectonic 可执行文件> <xelatex 的参数...>",
              file=sys.stderr)
        return 2

    tectonic = argv[1]
    if not os.path.isfile(tectonic):
        # 也允许通过环境变量传，方便 wincompat.xelatex_env() 的调用方
        tectonic = os.environ.get("TECTONIC_BIN", tectonic)
    if not os.path.isfile(tectonic):
        print(f"找不到 Tectonic：{tectonic}", file=sys.stderr)
        return 2

    passed: list[str] = []
    for a in argv[2:]:
        if a in _DROP_EXACT or a.startswith(_DROP_PREFIXES):
            continue
        passed.append(a)

    cmd = [tectonic, "--keep-logs", "--print", *passed]

    # stdin 必须接空设备：上游传了 input="\n"，Tectonic 会等输入而挂住。
    with open(os.devnull, "rb") as devnull:
        r = subprocess.run(cmd, stdin=devnull, capture_output=True, text=True)

    if r.stdout:
        sys.stdout.write(r.stdout)
    if r.stderr:
        sys.stderr.write(r.stderr)
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
