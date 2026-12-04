"""验证 Reviewer 新增的「论文引用自洽」检查（用真实运行的真实文件）。

不调模型。分两部分：
  1. 用 run-4a9e193c5417 那次运行的真实 paper_v4.tex + refs.bib 跑检查
     → 必须**失败**并指出"只有 1 条参考文献"
  2. 篡改输入做反向验证（引 0 次、悬空 key、来源充足三种情况）
     → 每条分支都真的会走到，不是写着好看

新增的检查如果永远返回同一个结果，它就不是检查。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, ".")
sys.stdout.reconfigure(encoding="utf-8")

from researchflow.agents.reviewer import _check_paper_citations  # noqa: E402

PROJ = Path("web_projects/污染物迁移_E2E")
TEX = PROJ / "paper" / "paper_v4.tex"

FAILS: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"  {'✓' if cond else '✗'} {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        FAILS.append(label)


def main() -> int:
    tex = TEX.read_text(encoding="utf-8", errors="replace")
    print("=" * 78)
    print("「论文引用自洽」检查 —— 反向验证")
    print("=" * 78)

    # --- 1. 真实数据：应当判失败 ---
    print("\n[1] 真实运行的文件（refs.bib 只有 1 条、正文 5 处引用）")
    r = _check_paper_citations({"paper_tex": tex}, PROJ)
    print(f"    ok={r['ok']}  {r['detail']}")
    check("真实数据的 5 处引用被判为不合格", r["ok"] is False)
    check("指出了参考文献只有 1 条", r.get("n_bib_entries") == 1,
          f"n_bib_entries={r.get('n_bib_entries')}")
    check("给出了原因说明", bool(r.get("note")), r.get("note", ""))

    # --- 2. 正文完全没有引用 ---
    print("\n[2] 正文里没有任何 \\cite")
    r2 = _check_paper_citations({"paper_tex": "\\section{X}\n没有引用的正文。"}, PROJ)
    print(f"    ok={r2['ok']}  {r2['detail']}")
    check("零引用被判失败", r2["ok"] is False and "没有任何引用命令" in r2["detail"])

    # --- 3. 悬空引用：cite 了 refs.bib 里没有的 key ---
    print("\n[3] 引用了 refs.bib 里不存在的 key")
    r3 = _check_paper_citations(
        {"paper_tex": "\\citep{boss2015hydrogeological,ghost2099fake}"}, PROJ
    )
    print(f"    ok={r3['ok']}  {r3['detail']}")
    check("悬空 key 被判失败", r3["ok"] is False)
    check("列出了悬空的 key", r3.get("dangling_keys") == ["ghost2099fake"],
          str(r3.get("dangling_keys")))

    # --- 4. 没有论文阶段 → 跳过且不判失败 ---
    print("\n[4] 本次运行没有论文成品阶段")
    r4 = _check_paper_citations({}, PROJ)
    print(f"    ok={r4['ok']}  skipped={r4.get('skipped')}  {r4['detail']}")
    check("没有论文阶段时跳过、不误判为失败",
          r4["ok"] is True and r4.get("skipped") is True)

    # --- 5. 正常的充足引用 → 通过 ---
    print("\n[5] 引用来源充足（伪造一个 3 条的 refs.bib 做对照）")
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="rf-cite-"))
    (tmp / "paper").mkdir(parents=True)
    (tmp / "paper" / "refs.bib").write_text(
        "@article{a1,title={A}}\n\n@article{a2,title={B}}\n\n@article{a3,title={C}}\n",
        encoding="utf-8",
    )
    r5 = _check_paper_citations(
        {"paper_tex": "\\citep{a1} \\citep{a2} \\citet{a3}"}, tmp
    )
    print(f"    ok={r5['ok']}  {r5['detail']}")
    check("来源充足时通过", r5["ok"] is True, f"n_bib_entries={r5.get('n_bib_entries')}")
    check("读到了磁盘上的 3 条条目", r5.get("n_bib_entries") == 3)

    print("\n" + "=" * 78)
    if FAILS:
        print(f"✗ {len(FAILS)} 项未通过：")
        for f in FAILS:
            print(f"    - {f}")
        return 1
    print("✓ 5 种情况的分支都真的走到了，真实数据被判为不合格")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
