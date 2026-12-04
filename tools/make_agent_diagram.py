"""把 Agent 模式画成一张 PNG。**不依赖 graphviz / mermaid-cli**（这台机器上没有）。

## 为什么手绘而不是用图工具

* mermaid-cli（`mmdc`）需要 node + 联网装包，这里都没有
* graphviz 没装
* 更重要的：自动布局会把**语义**丢掉 —— 而这张图的价值恰在语义：
  哪个菱形是条件、返工走的是独立通道、Agent 与上游能力是委派关系。
  自动出图给不出这些区分。

## 为什么写成一个"带原语的绘图工具"

因为第一版是照着一张已经想好的图硬排坐标的，改一处就要重算一片。
重构成 `box()` / `arrow()` / `label()` 这类原语之后，布局意图直接写在调用里
（"这个框在那个框右边 24px"），而不是一堆魔数。

## 中文字体

必须在每次 `ImageFont.truetype` 时显式指定字体文件，否则中文会变成方框。
本机可用：`msyh.ttc`（雅黑，正文）、`msyhbd.ttc`（雅黑粗体，标题）、
`consola.ttf`（等宽，代码）。**找不到就报错，不静默降级** ——
画出一堆方框比直接失败更浪费时间。

用法：
    python tools/make_agent_diagram.py                 # 输出 docs/assets/agent_pattern.png
    python tools/make_agent_diagram.py --out 别的.png
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

FONT_DIR = Path("C:/Windows/Fonts")

#: 字体候选。
#:
#: ## 为什么等宽字体要用雅黑而不是 Consolas
#:
#: 第一版给"代码/命令"这类文字用了 `consola.ttf`，结果**中文全变成方框** ——
#: Consolas 只有拉丁字形，没有汉字。而这张图里绝大多数"代码行"其实是
#: 中英混排的（例如主循环那五行、委派表里的说明），拿它当等宽字体用必然翻车。
#:
#: 教训：**"等宽"这个诉求在中文语境里要让位于"能显示汉字"。**
#: 所以 mono 也走雅黑（它对 ASCII 是比例字体，但清晰可读），
#: 并在 `Canvas.font()` 里加一道汉字覆盖检测作为兜底。
FONTS: dict[str, tuple[str, ...]] = {
    "regular": ("msyh.ttc", "Deng.ttf", "simhei.ttf"),
    "bold": ("msyhbd.ttc", "Dengb.ttf", "simhei.ttf"),
    "mono": ("msyh.ttc", "Deng.ttf", "simhei.ttf"),
}

#: 每个字体槽位必须能画出这些字，否则视为不合格并换下一个候选。
#: 少了这道检查，字体选错的表现是"图能生成、但内容是方框"——
#: 那种失败**看起来像成功**，最坏的一种。
_PROBE = "确定性主循环返工条件节点级联跳过"

# ---- 配色（同一含义全图同色）----------------------------------------------
C_BG = (255, 255, 255)
C_INK = (28, 32, 38)          # 正文
C_DIM = (108, 118, 132)       # 次要文字
C_LINE = (176, 186, 198)      # 普通连线

C_ORCH_FILL = (235, 244, 255)  # 编排层：蓝
C_ORCH_EDGE = (31, 111, 200)
C_DAG_FILL = (240, 248, 240)   # 计划层：绿
C_DAG_EDGE = (46, 132, 74)
C_AGENT_FILL = (255, 248, 232)  # Agent：橙
C_AGENT_EDGE = (204, 122, 24)
C_COND_FILL = (255, 232, 204)   # 条件节点：深橙
C_COND_EDGE = (232, 89, 12)
C_UP_FILL = (231, 245, 255)     # 上游能力：浅蓝
C_UP_EDGE = (25, 113, 194)
C_FB_FILL = (255, 214, 214)     # 返工：红
C_FB_EDGE = (201, 42, 42)
C_INERT_FILL = (238, 238, 238)  # 不生效：灰
C_INERT_EDGE = (140, 140, 140)


class Canvas:
    """一个极简的绘图画布：只提供这张图需要的原语。

    **为什么不用 matplotlib**：它是为数据可视化设计的，
    画结构图的坐标语义很别扭；而 PIL 的 Draw 原语够用且完全可控。
    """

    def __init__(self, w: int, h: int) -> None:
        self.img = Image.new("RGB", (w, h), C_BG)
        self.d = ImageDraw.Draw(self.img)
        self._cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
        #: 排队等待最后统一绘制的文字（见 `defer` 的说明）
        self._deferred: list[tuple] = []

    def font(self, style: str = "regular", size: int = 14) -> ImageFont.FreeTypeFont:
        key = (style, size)
        if key in self._cache:
            return self._cache[key]
        tried: list[str] = []
        for name in FONTS[style]:
            p = FONT_DIR / name
            if not p.is_file():
                tried.append(f"{name}(不存在)")
                continue
            f = ImageFont.truetype(str(p), size)
            if self._covers_cjk(f):
                self._cache[key] = f
                return f
            tried.append(f"{name}(无汉字字形)")
        raise SystemExit(
            f"没有可用于 {style!r} 的中文字体（试过：{', '.join(tried)}）。\n"
            f"  必须显式失败：字体选错时图照样能生成，只是内容变成方框 ——\n"
            f"  那种失败看起来像成功，比直接报错危险得多。"
        )

    @staticmethod
    def _covers_cjk(f: ImageFont.FreeTypeFont) -> bool:
        """字体是否真的能画出汉字。

        用 `getmask` 判断：缺字形时 PIL 会给出一个空白（全 0）的位图，
        而正常字形一定有非零像素。这比查 `font.getname()` 可靠 ——
        字体名里带什么跟它有没有汉字没关系。
        """
        try:
            for ch in _PROBE:
                mask = f.getmask(ch)
                if mask.size[0] == 0 or mask.size[1] == 0:
                    return False
                if not any(mask):  # 全 0 = 空白 = 缺字形
                    return False
        except Exception:  # noqa: BLE001 - 取不到就当作不可用
            return False
        return True

    def text(
        self,
        xy: tuple[float, float],
        s: str,
        *,
        style: str = "regular",
        size: int = 14,
        fill: tuple[int, int, int] = C_INK,
        anchor: str = "la",
    ) -> None:
        self.d.text(xy, s, font=self.font(style, size), fill=fill, anchor=anchor)

    def measure(self, s: str, *, style: str = "regular", size: int = 14) -> tuple[int, int]:
        box = self.d.textbbox((0, 0), s, font=self.font(style, size))
        return box[2] - box[0], box[3] - box[1]

    def box(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        *,
        fill: tuple[int, int, int],
        edge: tuple[int, int, int],
        radius: int = 8,
        width: int = 2,
        dashed: bool = False,
    ) -> None:
        if dashed:
            self._dashed_rect(x, y, w, h, edge=edge, radius=radius, width=width)
        else:
            self.d.rounded_rectangle(
                [x, y, x + w, y + h], radius=radius, fill=fill, outline=edge, width=width
            )

    def _dashed_rect(
        self, x: float, y: float, w: float, h: float, *,
        edge: tuple[int, int, int], radius: int, width: int,
    ) -> None:
        """虚线圆角矩形：用短线段拼四条边（PIL 不原生支持虚线）。"""
        self.d.rounded_rectangle([x, y, x + w, y + h], radius=radius, fill=C_BG)
        seg, gap = 7, 5
        for x0 in range(int(x) + radius, int(x + w) - radius, seg + gap):
            self.d.line([x0, y, min(x0 + seg, x + w - radius), y], fill=edge, width=width)
            self.d.line([x0, y + h, min(x0 + seg, x + w - radius), y + h], fill=edge, width=width)
        for y0 in range(int(y) + radius, int(y + h) - radius, seg + gap):
            self.d.line([x, y0, x, min(y0 + seg, y + h - radius)], fill=edge, width=width)
            self.d.line([x + w, y0, x + w, min(y0 + seg, y + h - radius)], fill=edge, width=width)
        for cx, cy, st in (
            (x + radius, y + radius, 180), (x + w - radius, y + radius, 270),
            (x + w - radius, y + h - radius, 0), (x + radius, y + h - radius, 90),
        ):
            self.d.arc(
                [cx - radius, cy - radius, cx + radius, cy + radius],
                start=st, end=st + 90, fill=edge, width=width,
            )

    def diamond(
        self, cx: float, cy: float, hw: float, hh: float,
        *, fill: tuple[int, int, int], edge: tuple[int, int, int], width: int = 2,
    ) -> None:
        self.d.polygon(
            [(cx, cy - hh), (cx + hw, cy), (cx, cy + hh), (cx - hw, cy)],
            fill=fill, outline=edge, width=width,
        )

    def arrow(
        self,
        pts: list[tuple[float, float]],
        *,
        color: tuple[int, int, int] = C_LINE,
        width: int = 2,
        head: int = 9,
        dashed: bool = False,
    ) -> None:
        """折线箭头。`pts` 至少两个点，最后一个点处画箭头。"""
        if dashed:
            for a, b in zip(pts, pts[1:]):
                self._dashed_line(a, b, color=color, width=width)
        else:
            self.d.line(pts, fill=color, width=width, joint="curve")
        (x1, y1), (x2, y2) = pts[-2], pts[-1]
        self._head(x1, y1, x2, y2, color=color, size=head)

    def _dashed_line(self, a, b, *, color, width, seg=7, gap=5) -> None:
        import math

        dx, dy = b[0] - a[0], b[1] - a[1]
        dist = math.hypot(dx, dy)
        if dist == 0:
            return
        ux, uy = dx / dist, dy / dist
        t = 0.0
        while t < dist:
            t2 = min(t + seg, dist)
            self.d.line(
                [a[0] + ux * t, a[1] + uy * t, a[0] + ux * t2, a[1] + uy * t2],
                fill=color, width=width,
            )
            t = t2 + gap

    def _head(self, x1, y1, x2, y2, *, color, size) -> None:
        import math

        ang = math.atan2(y2 - y1, x2 - x1)
        for sign in (0.45, -0.45):
            self.d.line(
                [x2, y2,
                 x2 - size * math.cos(ang + sign), y2 - size * math.sin(ang + sign)],
                fill=color, width=max(2, size // 3),
            )

    def label(
        self, x: float, y: float, s: str, *,
        size: int = 12, style: str = "regular",
        fill: tuple[int, int, int] = C_DIM,
        bg: tuple[int, int, int] = C_BG,
    ) -> None:
        """带底色的说明文字（底色是为了压在连线上也看得清）。"""
        w, h = self.measure(s, style=style, size=size)
        self.d.rectangle([x - 3, y - 2, x + w + 3, y + h + 3], fill=bg)
        self.text((x, y), s, style=style, size=size, fill=fill)

    def save(self, p: Path) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        self.img.save(p, "PNG", optimize=True)

    def content_bottom(self) -> int:
        """最下方非白像素的 y 坐标（用来自检有没有画到画布外）。"""
        g = self.img.convert("L")
        w, h = g.size
        px = g.load()
        for y in range(h - 1, -1, -1):
            for x in range(0, w, 3):        # 每 3 像素抽样，够用且快
                if px[x, y] < 250:
                    return y
        return 0

    def required_height(self) -> int:
        """底部留白之后建议的画布高度。"""
        return self.content_bottom() + 40

    # ---- 顶层文字层 -------------------------------------------------------
    #
    # ## 为什么需要它
    #
    # 画结构图的绘制顺序天然是"先结构、后标注"。但如果标注直接画在结构上，
    # 之后绘制的任何节点/菱形都会**盖住它** —— 第一版就出现了
    # "check_data 无下游"被 literature 框压掉一半、
    # "methods 也喂给 reviewer"被 needs_code 菱形压掉的情况。
    #
    # 正确做法是**分两层**：结构层先画完，文字层最后统一画。
    # 所以这里把待画文字排队，由 `flush()` 在最后一次性输出。
    def defer(
        self, xy: tuple[float, float], s: str, *,
        style: str = "regular", size: int = 14,
        fill: tuple[int, int, int] = C_INK, anchor: str = "la",
    ) -> None:
        self._deferred.append((xy, s, style, size, fill, anchor))

    def _flush(self) -> None:
        for xy, s, style, size, fill, anchor in self._deferred:
            self.d.text(xy, s, font=self.font(style, size), fill=fill, anchor=anchor)
        self._deferred.clear()


# ---- 图本身 ---------------------------------------------------------------
#
# ## 布局原则
#
# 第一版是"照着一张想好的图硬排坐标"，结果标题压在 DAG 上、说明标签压在节点上。
# 重排时改成两条硬规则：
#
#   1. **纵向分区**：全图切成若干条横带，每条带先算出自己的 y 范围，
#      带内元素只在这个范围里排。带与带之间留固定间隙。这样加内容只会
#      让某条带变高，不会挤到邻居。
#   2. **标签让位于节点**：说明文字要么放进框里，要么放在**节点行之间的空白带**
#      （行距特意留到 78px 就是为了塞下标签），不直接压在节点上。

W, H = 1680, 1150

M = 44            # 左右外边距
BW, BH = 168, 42  # 节点框尺寸
FONT_T = 27       # 主标题
FONT_S = 17       # 分区标题
FONT_B = 14       # 正文
FONT_M = 11.5     # 小字
FONT_XS = 10.5    # 注释


def assert_matches_code() -> None:
    """核对图里画的 DAG 与**代码里的真实结构**一致。

    ## 为什么必须有这一步

    图里的节点位置是硬编码的（`n_plan`、`n_cd`…）。一旦有人给
    `default_research_workflow()` 加了节点或改了依赖，**图不会报错，
    只会继续画那张过时的图** —— 而架构图恰恰是最容易被信任、
    也最难被质疑的一类文档。

    所以这里读一遍真实工作流，把三个关键事实钉住：
    节点集合、依赖关系、返工规则。对不上就**拒绝出图**。
    """
    sys.path.insert(0, str(ROOT))
    from researchflow.orchestrator.workflows import default_research_workflow

    wf = default_research_workflow()
    # 注意：`default_research_workflow()` 返回的**就是 TaskPlan 本身**
    # （字段：nodes / feedback / source / rationale），不是"含 .plan 的模板"。
    # 我第一版写成 `wf.plan.nodes`，直接 AttributeError。
    real = {n.id: list(n.depends_on) for n in wf.nodes}

    # 图里画的 10 个节点及其依赖
    drawn = {
        "plan": [],
        "check_data": ["plan"],
        "researcher": ["plan"],
        "literature": ["researcher"],
        "methods": ["literature"],
        "needs_code": ["methods"],
        "engineer": ["needs_code"],
        "analyst": ["engineer"],
        "reviewer": ["analyst", "methods"],
        "writer": ["reviewer"],
    }

    if real != drawn:
        only_code = sorted(set(real) - set(drawn))
        only_draw = sorted(set(drawn) - set(real))
        diffs = [
            f"      {k}: 代码={real.get(k)} 图={drawn.get(k)}"
            for k in sorted(set(real) & set(drawn))
            if real[k] != drawn[k]
        ]
        raise SystemExit(
            "图与代码不一致，拒绝出图：\n"
            + (f"  只在代码里的节点: {only_code}\n" if only_code else "")
            + (f"  只在图里的节点: {only_draw}\n" if only_draw else "")
            + ("  依赖不同：\n" + "\n".join(diffs) + "\n" if diffs else "")
            + "  请同步更新 tools/make_agent_diagram.py 的 drawn 与画图坐标。"
        )

    rules = [(r.from_node, r.to_node, tuple(r.on_verdicts), r.max_iterations)
             for r in wf.feedback]
    if rules != [("reviewer", "analyst", ("revise", "fail"), 2)]:
        raise SystemExit(
            f"返工规则与图不一致（图上是 reviewer→analyst，revise/fail，上限 2）："
            f"\n  代码里是 {rules}"
        )

    # 图里靠"没有下游"来表达 D39，这个事实也要钉住
    consumers = [n for n, deps in real.items() if "check_data" in deps]
    if consumers:
        raise SystemExit(
            f"check_data 现在有下游了（{consumers}）。\n"
            f"  D39 已被修复 —— 请删掉图上的 ① 注释与灰底菱形，并同步：\n"
            f"    researchflow/orchestrator/workflows.py 开头一节\n"
            f"    tools/verify_agents.py 的『已知路由缺口』检查\n"
            f"    docs/12_Agent_Pattern.md 的 §1.3\n"
            f"    docs/10_Limitations.md §4.10\n"
            f"    IMPLEMENTATION_STATUS.md 的 D39"
        )


def draw() -> Canvas:
    c = Canvas(W, H)

    # ================= 带 0：标题 =================
    c.text((M, 24), "ResearchFlow AI —— Agent 模式", style="bold", size=FONT_T)
    c.text((M, 62), "确定性主循环（外层）+ 单次调用式 Agent（内层）："
                    "LLM 出计划与干活，但不决定下一步走哪。", size=FONT_B, fill=C_DIM)
    c.text((M, 84), "全部结构从代码读出，可用 python tools/show_workflow.py 复算。",
           size=FONT_M, fill=C_DIM)

    # ================= 带 1：Orchestrator（左） + 返工通道（右） =================
    B1_Y, B1_H = 116, 252

    # ---- Orchestrator ----
    ox, ow = M, 872
    c.box(ox, B1_Y, ow, B1_H, fill=C_ORCH_FILL, edge=C_ORCH_EDGE, radius=12, width=2)
    c.text((ox + 16, B1_Y + 12), "Orchestrator —— 确定性主循环", style="bold",
           size=FONT_S, fill=C_ORCH_EDGE)
    c.text((ox + 16, B1_Y + 38),
           "不是 LLM。控制流在程序手里：模型跑偏不会让流程跑偏。",
           size=FONT_M, fill=C_DIM)

    # generate_plan
    gx, gy, gw, gh = ox + 16, B1_Y + 62, 244, 74
    c.box(gx, gy, gw, gh, fill=(255, 255, 255), edge=C_ORCH_EDGE, radius=8)
    c.text((gx + 12, gy + 9), "generate_plan()", style="bold", size=13.5,
           fill=C_ORCH_EDGE)
    c.text((gx + 12, gy + 32), "先调 Planner 出计划；", size=FONT_XS, fill=C_INK)
    c.text((gx + 12, gy + 50), "失败则回退模板（回退可见）", size=FONT_XS, fill=C_INK)

    # 用户需求
    ux, uy = ox + 16, gy + gh + 16
    c.box(ux, uy, 244, 28, fill=(255, 255, 255), edge=C_ORCH_EDGE, radius=6)
    c.text((ux + 12, uy + 6), "用户需求（自然语言）", size=FONT_XS, fill=C_INK)
    c.arrow([(ux + 122, uy + 28), (ux + 122, uy + 46)], color=C_ORCH_EDGE, width=2)

    # 主循环
    lx, ly, lw, lh = gx + gw + 18, B1_Y + 62, 578, 176
    c.box(lx, ly, lw, lh, fill=(255, 255, 255), edge=C_ORCH_EDGE, radius=8)
    c.text((lx + 12, ly + 9),
           "主循环 while True：  engine.py:1330-1388", style="bold", size=13,
           fill=C_ORCH_EDGE)
    steps = [
        ("①", "_check_termination()", "预算 / 超时 / 取消 / 失败数"),
        ("②", "_cascade_conditional_skips()", "条件为假 → 级联跳过（要带原因）"),
        ("③", "dag.ready_nodes()", "无就绪且未结束 → UNRECOVERABLE"),
        ("④", "并行跑就绪节点", "ThreadPoolExecutor，受 max_parallel 限制"),
        ("⑤", "_apply_review()", "触发返工 → 重置节点并 continue"),
    ]
    for i, (num, fn, note) in enumerate(steps):
        yy = ly + 34 + i * 27
        c.text((lx + 14, yy), num, style="bold", size=FONT_B, fill=C_ORCH_EDGE)
        c.text((lx + 34, yy), fn, style="bold", size=FONT_M, fill=C_INK)
        c.text((lx + 240, yy), note, size=FONT_M, fill=C_DIM)

    # ---- 返工通道 ----
    fx, fw = ox + ow + 18, W - M - (ox + ow + 18)
    c.box(fx, B1_Y, fw, B1_H, fill=C_FB_FILL, edge=C_FB_EDGE, radius=12, width=3)
    c.text((fx + 16, B1_Y + 12), "返工通道 FeedbackRule", style="bold", size=FONT_S,
           fill=C_FB_EDGE)
    c.text((fx + 16, B1_Y + 40), "刻意不进 depends_on", style="bold", size=FONT_B,
           fill=C_FB_EDGE)
    c.text((fx + 16, B1_Y + 64), "若写成普通依赖边，analyst → reviewer →", size=FONT_XS,
           fill=C_INK)
    c.text((fx + 16, B1_Y + 81), "analyst 就是一个环，拓扑排序直接死掉。",
           size=FONT_XS, fill=C_INK)

    facts = [
        ("触发条件", "verdict ∈ {revise, fail}"),
        ("次数上限", "max_iterations = 2"),
        ("实现方式", "目标节点 + 其下游重置为 PENDING"),
        ("同时重置", "reviewer 自身（否则只回环一次）"),
        ("反馈传递", "__feedback__ 注入被返工节点"),
    ]
    for i, (k, v) in enumerate(facts):
        yy = B1_Y + 108 + i * 26
        c.text((fx + 16, yy), f"· {k}", style="bold", size=FONT_M, fill=C_FB_EDGE)
        c.text((fx + 104, yy), v, size=FONT_M, fill=C_INK)
    c.text((fx + 16, B1_Y + B1_H - 22),
           "实测：那次真实 E2E 触发过 3 次回环，上限生效后放行", size=FONT_XS,
           fill=C_DIM)

    # ================= 带 2：TaskPlan DAG =================
    B2_Y = B1_Y + B1_H + 26
    c.text((M, B2_Y), "TaskPlan —— 结构化 DAG（默认模板 10 个节点）", style="bold",
           size=FONT_S, fill=C_DAG_EDGE)

    # 三行节点。行距 88px：中间留出 46px 空白带专门放说明标签。
    # （第一版用 76px，结果"无下游"和"methods 也喂给 reviewer"两处标签
    #   同时压到了 methods 节点上。空白带要留够，标签才有地方放。）
    ROW_GAP = 88
    r1 = B2_Y + 52
    r2 = r1 + ROW_GAP
    r3 = r2 + ROW_GAP

    def agent_node(cx, cy, title, sub, *, fill=C_AGENT_FILL, edge=C_AGENT_EDGE):
        c.box(cx - BW / 2, cy - BH / 2, BW, BH, fill=fill, edge=edge, radius=8)
        c.text((cx, cy - 17), title, style="bold", size=12.5, fill=edge, anchor="ma")
        c.text((cx, cy + 1), sub, size=FONT_XS, fill=C_INK, anchor="ma")
        return (cx, cy)

    def cond_node(cx, cy, title, sub, *, active=True):
        fill = C_COND_FILL if active else C_INERT_FILL
        edge = C_COND_EDGE if active else C_INERT_EDGE
        c.diamond(cx, cy, BW / 2 + 20, BH / 2 + 14, fill=fill, edge=edge)
        c.text((cx, cy - 18), title, style="bold", size=12.5, fill=edge, anchor="ma")
        c.text((cx, cy - 1), sub, size=FONT_XS, fill=C_INK, anchor="ma")
        return (cx, cy)

    # 第一行
    n_plan = agent_node(M + 96, r1, "plan", "planner 出计划",
                        fill=C_ORCH_FILL, edge=C_ORCH_EDGE)
    n_cd = cond_node(M + 356, r1, "check_data", "条件 has_data", active=False)
    n_rs = agent_node(M + 700, r1, "researcher", "研究想法 stage=idea")

    # 第二行
    n_lit = agent_node(M + 200, r2, "literature", "文献调研（内部自带循环）")
    n_meth = agent_node(M + 470, r2, "methods", "方案设计 researcher")
    n_nc = cond_node(M + 760, r2, "needs_code", "条件 needs_code")

    # 第三行
    n_eng = agent_node(M + 230, r3, "engineer", "代码执行（唯一会跑代码）")
    n_ana = agent_node(M + 500, r3, "analyst", "数据分析（单次调用）")
    n_rev = agent_node(M + 780, r3, "reviewer", "质量审核（8 项确定性检查）")
    n_wri = agent_node(M + 1080, r3, "writer", "论文撰写")

    # --- 连线 ---
    # plan → check_data（灰色虚线：这条边没有实际效果，见①②③④说明）
    c.arrow([(n_plan[0] + BW / 2, r1), (n_cd[0] - (BW / 2 + 20), r1)],
            color=C_INERT_EDGE, dashed=True)
    c.arrow([(n_cd[0] + (BW / 2 + 20), r1), (n_rs[0] - BW / 2, r1)], color=C_LINE)
    c.arrow([(n_rs[0], r1 + BH / 2), (n_rs[0], r2 - 30), (n_lit[0] + BW / 2, r2 - 30),
             (n_lit[0] + BW / 2, r2)], color=C_DAG_EDGE)
    c.arrow([(n_lit[0] + BW / 2, r2), (n_meth[0] - BW / 2, r2)], color=C_DAG_EDGE)
    c.arrow([(n_meth[0] + BW / 2, r2), (n_nc[0] - (BW / 2 + 20), r2)], color=C_DAG_EDGE)
    c.arrow([(n_nc[0] - 70, r2 + BH / 2 + 14), (n_nc[0] - 70, r3 - 40),
             (n_eng[0], r3 - 40), (n_eng[0], r3 - BH / 2)],
            color=C_COND_EDGE, width=3)
    c.arrow([(n_eng[0] + BW / 2, r3), (n_ana[0] - BW / 2, r3)], color=C_DAG_EDGE)
    c.arrow([(n_ana[0] + BW / 2, r3), (n_rev[0] - BW / 2, r3)], color=C_DAG_EDGE)
    c.arrow([(n_rev[0] + BW / 2, r3), (n_wri[0] - BW / 2, r3)], color=C_DAG_EDGE)
    # methods → reviewer
    c.arrow([(n_meth[0] + 54, r2 + BH / 2), (n_meth[0] + 54, r3 - 62),
             (n_rev[0], r3 - 62), (n_rev[0], r3 - BH / 2)], color=C_LINE, dashed=True)
    # 返工箭头（reviewer → analyst，粗红线）
    c.arrow([(n_rev[0], r3 - BH / 2), (n_rev[0], r3 - 50),
             (n_ana[0], r3 - 50), (n_ana[0], r3 - BH / 2)],
            color=C_FB_EDGE, width=4, head=13)
    # check_data 那条"无下游"的断头竖线
    c.arrow([(n_cd[0] - 30, r1 + BH / 2 + 14), (n_cd[0] - 30, r1 + 40)],
            color=C_INERT_EDGE, dashed=True, width=2)

    # --- DAG 上的编号标记 -------------------------------------------------
    #
    # 第一版把说明文字直接写在 DAG 里，结果"check_data 无下游"被 literature
    # 框压掉一半、"methods 也喂给 reviewer"被 needs_code 菱形压掉一半。
    # 十个节点的图里**已经没有足够空隙塞下长句**了。
    #
    # 改成：图上只放圆圈编号，说明统一放到下面的注释条（callout band）。
    # 这是排版上的退让，但读起来反而更清楚。
    def badge(cx: float, cy: float, num: str, *, color) -> None:
        r = 11
        c.d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255),
                    outline=color, width=2)
        c.text((cx, cy), num, style="bold", size=FONT_M, fill=color, anchor="mm")

    badges: list[tuple[float, float, str, tuple[int, int, int]]] = [
        (n_cd[0] - 30, r1 + 54, "1", C_INERT_EDGE),
        # ②③ 都要避开它们各自说明的那条线（第一版圆点正压在线上，把线挡断了）
        (M + 640, r3 - 88, "2", C_LINE),
        (n_ana[0] + 26, r3 - 26, "3", C_FB_EDGE),
        (n_rev[0] + BW / 2 + 18, r2 + 34, "4", C_COND_EDGE),
    ]
    for bx_, by_, num, col in badges:
        badge(bx_, by_, num, color=col)

    # ================= 带 2b：DAG 注释条 =================
    B2B_Y = r3 + BH / 2 + 30
    notes = [
        ("1", C_INERT_EDGE,
         "check_data 无下游、且谓词恒为真 —— 它不控制任何节点（D39）。"
         "真正把关的是 needs_code。"),
        ("2", C_LINE,
         "methods 也喂给 reviewer：审核要对着研究方案，而不是只看数据。"),
        ("3", C_FB_EDGE,
         "返工通道：verdict ∈ {revise, fail} 时重置 analyst 及其下游，最多 2 次"
         "（不进 depends_on，否则成环）。"),
        ("4", C_COND_EDGE,
         "needs_code 为假时级联跳过 engineer / analyst / reviewer / writer，"
         "且每个被跳过的节点都必须带 skip_reason。"),
    ]
    for i, (num, col, txt) in enumerate(notes):
        yy = B2B_Y + i * 21
        badge(M + 11, yy + 8, num, color=col)
        c.text((M + 30, yy), txt, size=FONT_M, fill=C_INK)
    B2B_END = B2B_Y + len(notes) * 21

    # ================= 带 3：Agent 内层 + 委派 =================
    # 起点接在注释条之后，而不是接在 DAG 之后 —— 否则会与注释条重叠
    B3_Y = B2B_END + 40
    c.text((M, B3_Y), "内层：一个 Agent 长什么样（七个都是这个形状）",
           style="bold", size=FONT_S, fill=C_AGENT_EDGE)

    bx, by, bw2, bh2 = M, B3_Y + 26, 812, 116
    c.box(bx, by, bw2, bh2, fill=C_AGENT_FILL, edge=C_AGENT_EDGE, radius=10)
    c.text((bx + 16, by + 12),
           "AgentSpec（12 字段）  +  _handler(inp, runtime) → AgentOutput",
           style="bold", size=13.5, fill=C_AGENT_EDGE)
    c.text((bx + 16, by + 40),
           "AgentInput → [按 input_schema 裁剪上下文] → [调上游 run_*() 或 "
           "backend.chat()] → [解析核对] → AgentOutput",
           size=FONT_M, fill=C_INK)
    c.text((bx + 16, by + 64),
           "实测：researcher._handler 69 行，里面一个 for / while 都没有"
           " → 做一次就返回，内层无自主循环。",
           size=FONT_M, fill=C_INK)
    c.text((bx + 16, by + 86),
           "但上游模块内部可能有循环（literature 的检索迭代）→ 整体是两层循环。",
           size=FONT_M, fill=C_INK)

    tx = bx + bw2 + 26
    c.text((tx, B3_Y), "能力委派（Agent 自己不含业务逻辑）", style="bold", size=13.5,
           fill=C_UP_EDGE)
    pairs = [
        ("literature", "…literature.run_literature() ← 内部自带迭代"),
        ("researcher", "…idea / methods"),
        ("engineer", "…analysis.run_analysis()"),
        ("writer", "…paper.run_paper()"),
        ("analyst", "backend.chat(role=researcher) 单次调用"),
        ("reviewer", "backend.chat(role=referee) 单次调用"),
    ]
    for i, (a, b) in enumerate(pairs):
        yy = B3_Y + 28 + i * 25
        c.box(tx, yy - 3, 66, 21, fill=C_UP_FILL, edge=C_UP_EDGE, radius=5)
        c.text((tx + 33, yy + 7), a, style="bold", size=FONT_XS, fill=C_UP_EDGE,
               anchor="mm")
        c.text((tx + 76, yy), b, size=FONT_XS, fill=C_INK)

    # ================= 带 4：与常见方案的区别 =================
    B4_Y = by + bh2 + 34
    c.text((M, B4_Y), "与常见方案的区别", style="bold", size=FONT_B, fill=C_INK)
    colx = [M, M + 236, M + 396, M + 512]
    for j, h in enumerate(("方案", "控制流在哪", "本仓库", "评价")):
        c.text((colx[j], B4_Y + 26), h, style="bold", size=FONT_M, fill=C_DIM)
    rows = [
        ("LangGraph / AutoGen", "框架的图执行器", "不用", "依赖重、控制流隐式、难复现"),
        ("纯 ReAct / 单 Agent", "模型自己", "不用", "无法做对照实验，无可检验的中间结构"),
        ("静态 DAG（固定流水线）", "程序", "对照组基线", "即 single_agent_baseline_workflow"),
        ("本仓库", "程序（手写循环）", "采用", "计划由 LLM 出，执行由程序控"),
    ]
    for i, r in enumerate(rows):
        yy = B4_Y + 48 + i * 23
        if i == len(rows) - 1:
            c.d.rectangle([M - 8, yy - 4, W - M + 8, yy + 19], fill=(232, 245, 233))
        for j, cell in enumerate(r):
            st = "bold" if (j == 2 and i == len(rows) - 1) else "regular"
            c.text((colx[j], yy), cell, size=FONT_M, style=st, fill=C_INK)

    return c


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/assets/agent_pattern.png")
    a = ap.parse_args()

    out = ROOT / a.out
    # 先核对图与代码一致，再画（画错了的图还不如不画）
    assert_matches_code()
    c = draw()
    # 最后统一画顶层文字，保证它不被任何节点/菱形覆盖
    c._flush()

    # 自检：内容有没有被画布裁掉。
    #
    # 这个检查是必要的 —— 第一次生成时注释条把内容推到了画布外，
    # 图**照样生成成功**，只是底部整段没了。裁切是最容易漏掉的一种失败：
    # 文件存在、尺寸正常、打开也有内容，只有仔细看才发现少了一块。
    bottom = c.content_bottom()
    if bottom >= H - 6:
        raise SystemExit(
            f"内容被画布裁掉了：最下方内容在 y={bottom}，画布高度只有 {H}。\n"
            f"  把 H 加到至少 {c.required_height()}，或减少内容。\n"
            f"  不要忽略这个错误 —— 裁切后的图看起来是正常的。"
        )
    c.save(out)

    from PIL import Image as I

    im = I.open(out)
    print("=" * 78)
    print("Agent 模式图已生成")
    print("=" * 78)
    print(f"  文件: {out.relative_to(ROOT)}")
    print(f"  尺寸: {im.size[0]} × {im.size[1]} px")
    print(f"  体积: {out.stat().st_size / 1024:.1f} KB")
    print()
    print("  图里画了什么：")
    print("   ① Orchestrator 主循环（5 步）与 generate_plan 的回退语义")
    print("   ② 默认工作流 10 节点 DAG：条件菱形、返工粗箭头、级联跳过范围")
    print("   ③ check_data 无下游且恒为真（D39，灰色虚线标出）")
    print("   ④ 返工通道为什么不进 depends_on（否则成环）")
    print("   ⑤ 一个 Agent 的内层形状，以及七个 Agent 各自委派给谁")
    print("   ⑥ 与 LangGraph / ReAct / 静态 DAG 的对比")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
