"""生成墨刀原型所需的静态 HTML 页面。

    python -m tools.gen_prototype_pages

页面编号 = 学习流程顺序，便于导入后按序连跳转。

前台（02-13）：
  02 章节列表 → 03 本轮计划 → 04 阅读
  04 分支：我懂了 → 06 复述 → 07 判定
          我不确定 → 05 换种讲法 → 06 复述
  07 分支：有缺口 → 08 追问 → 10 小结
          全讲清 → 09 通过 → 10 小结
  任意 → 11 暂停
  12 章节总览 · 13 结构导图
后台（14-19）：看板 / 学生 / 知识点 / 教材 / 评测 / 配置
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "prototype"

CSS = """
  :root{--ink:#1a1f36;--sub:#6b7280;--line:#e6e8ef;--brand:#3b5bdb;--warn:#f76707;--bg:#f7f8fb;
    --ok:#12b76a}
  *{box-sizing:border-box}
  body{margin:0;font-family:"Microsoft YaHei",system-ui,sans-serif;background:var(--bg);color:var(--ink)}
  .wrap{max-width:760px;margin:0 auto;padding:28px 20px 80px}
  .wrap.wide{max-width:1080px}
  h1{font-size:19px;margin:0 0 4px}
  .sub{color:var(--sub);font-size:13px;margin-bottom:22px}
  .card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:24px;margin-bottom:14px}
  .badge{display:inline-block;font-size:12px;padding:2px 9px;border-radius:999px;background:#eef2ff;color:var(--brand);margin-bottom:14px}
  .kp-name{font-size:21px;font-weight:600;margin:0 0 12px}
  .brief{font-size:15px;line-height:1.85;color:#374151;white-space:pre-wrap}
  .src{margin-top:18px;border-left:3px solid var(--line);padding-left:14px;color:var(--sub);font-size:13px;line-height:1.8}
  .src b{color:var(--brand);font-weight:600}
  .row{display:flex;gap:10px;flex-wrap:wrap;margin-top:20px}
  button{font:inherit;border-radius:10px;padding:11px 18px;border:1px solid var(--line);background:#fff;cursor:pointer}
  button.primary{background:var(--brand);border-color:var(--brand);color:#fff}
  button.warn{border-color:var(--warn);color:var(--warn)}
  textarea{width:100%;min-height:96px;font:inherit;padding:12px;border:1px solid var(--line);border-radius:10px;resize:vertical;line-height:1.7}
  input[type=text],select{font:inherit;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:#fff}
  .q{font-size:16px;line-height:1.8;background:#fff8f0;border:1px solid #ffe0c2;border-radius:12px;padding:16px;margin:14px 0}
  .banner{background:#fff8f0;border:1px solid #ffd8a8;border-left:4px solid var(--warn);border-radius:10px;
    padding:12px 14px;font-size:13px;line-height:1.8;margin-bottom:16px}
  .fb{font-size:14px;line-height:1.8;background:#fafbfc;border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-top:10px}
  .fb.ok{border-left:3px solid var(--ok)}
  .fb.warn{border-left:3px solid var(--warn)}
  .hint{font-size:13px;color:var(--sub);margin-top:8px}
  .seg-btn{font-size:12px;padding:6px 10px;border-radius:8px;border:1px solid var(--line);background:#fff;cursor:pointer;color:var(--sub)}
  .muted{color:var(--sub);font-size:13px}
  .tag{font-size:12px;padding:1px 8px;border-radius:6px;background:#f3f4f6;color:var(--sub);margin-left:6px}
  .tag.clear{background:#e7f7ee;color:#0f8a4d}
  .tag.needs_review{background:#fff4e6;color:var(--warn)}
  .tag.prac{background:#e8f0ff;color:#3b5bdb}
  .plan-list{margin:16px 0 2px}
  .plan-item{display:flex;align-items:center;gap:10px;padding:9px 0;border-bottom:1px dashed var(--line);font-size:14px}
  .plan-idx{width:20px;height:20px;line-height:20px;text-align:center;border-radius:50%;background:#eef2ff;color:var(--brand);font-size:12px;flex:none}
  .plan-name{flex:1}
  .ring{width:96px;height:96px;border-radius:50%;background:conic-gradient(#12b76a 0 4%, #e6e8ef 4% 100%);
    display:flex;align-items:center;justify-content:center;margin:0 auto}
  .ring b{width:72px;height:72px;border-radius:50%;background:#fff;display:flex;align-items:center;justify-content:center;font-size:18px}
  .stat{display:flex;gap:10px;flex-wrap:wrap;margin-top:16px}
  .stat .s{flex:1;min-width:110px;background:#fafbfc;border:1px solid var(--line);border-radius:10px;padding:10px 12px;text-align:center}
  .stat .s b{display:block;font-size:20px}
  .stat .s span{font-size:12px;color:var(--sub)}
  .grp{border:1px solid var(--line);border-radius:10px;margin-bottom:8px;background:#fff;overflow:hidden}
  .grp-h{display:flex;align-items:center;gap:8px;padding:10px 14px;cursor:pointer;font-size:14px}
  .grp-b{padding:4px 14px 10px}
  .item{display:flex;align-items:center;gap:8px;padding:7px 0;border-bottom:1px dashed var(--line);font-size:14px}
  .item:last-child{border-bottom:none}
  .dot{width:8px;height:8px;border-radius:50%;flex:none}
  .dot.clear{background:#12b76a}
  .dot.needs_review{background:var(--warn)}
  .dot.unread{background:#c9cdd6}
  .tree{font-size:14px;line-height:2}
  .tree .lv1{font-weight:600;margin-top:6px}
  .tree .lv2{padding-left:22px;color:#374151}
  .tree .lv3{padding-left:44px;color:var(--sub)}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{background:#f3f4f6;text-align:left;padding:9px 12px;border-bottom:1px solid var(--line)}
  td{padding:9px 12px;border-bottom:1px solid var(--line)}
  .navbar{display:flex;gap:4px;background:#fff;border:1px solid var(--line);border-radius:12px;padding:6px;margin-bottom:16px}
  .navbar a{flex:1;text-align:center;padding:9px 6px;border-radius:8px;font-size:13px;color:var(--sub);text-decoration:none}
  .navbar a.on{background:#eef2ff;color:var(--brand);font-weight:600}
  .cards4{display:flex;gap:12px;margin-bottom:14px}
  .cards4 .c{flex:1;background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px}
  .cards4 .c b{font-size:24px;display:block}
  .cards4 .c span{font-size:12px;color:var(--sub)}
  .form-row{display:flex;align-items:center;gap:12px;margin-bottom:14px}
  .form-row label{width:140px;font-size:14px;color:var(--sub);flex:none}
  .form-row input[type=text],.form-row select{flex:1}
  .note{background:#fffbe6;border:1px solid #ffe58f;border-radius:10px;padding:10px 14px;font-size:12px;color:#8c6d1f;margin-top:14px}
  /* 管理工作台：左侧导航 */
  .layout{display:flex;gap:16px;align-items:flex-start}
  .side{width:200px;flex:none;background:#fff;border:1px solid var(--line);border-radius:14px;padding:12px;position:sticky;top:20px}
  .side-title{font-size:13px;font-weight:600;padding:6px 10px 10px;color:var(--ink)}
  .side a{display:block;padding:9px 10px;border-radius:8px;font-size:13px;color:var(--sub);text-decoration:none;margin-bottom:2px}
  .side a.on{background:#eef2ff;color:var(--brand);font-weight:600}
  .content{flex:1;min-width:0}
  /* 状态标记：已实现 / 数据已具备·UI规划中 / 设计规划 */
  .status{display:inline-block;font-size:11px;padding:2px 8px;border-radius:6px;margin-left:8px;vertical-align:2px;font-weight:400}
  .status.done{background:#e7f7ee;color:#0f8a4d}
  .status.plan{background:#e8f0ff;color:#3b5bdb}
  .status.design{background:#f3f4f6;color:#6b7280}
"""


def page(fname: str, title: str, body: str, wide: bool = False) -> None:
    html = f"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title} · 书脉伴读</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap{' wide' if wide else ''}">
{body}
</div>
</body>
</html>
"""
    (OUT / fname).write_text(html, encoding="utf-8")
    print(f"  {fname:28s} {len(html) // 1024:4d} KB  {title}")


# ================================================================ 前台

def p_chapters() -> None:
    page("02-chapters.html", "章节列表", """
  <div class="row" style="margin-top:0;margin-bottom:14px">
    <button>← 书架</button>
    <span class="muted" style="align-self:center">智能计算系统</span>
  </div>
  <div class="card">
    <div class="muted" style="margin-bottom:10px">② 选一章开始。章节来自 EPUB 自带的目录结构。</div>
    <div class="row" style="margin-top:0">
      <button>第1章 人工智能</button>
      <button class="primary">第2章 机器学习</button>
      <button>第3章 深度学习</button>
      <button>第4章 神经网络</button>
      <button>第7章 智能计算系统</button>
    </div>
    <div class="muted" style="margin-top:12px">已学过的章节会显示进度，点开时问你要「清零重学」还是「接着学」。</div>
  </div>
""")


def p_plan() -> None:
    page("03-plan.html", "本轮计划", """
  <span class="badge">本轮计划</span>
  <div class="card">
    <div class="kp-name">第2章 机器学习 · 44 个核心知识点</div>
    <div class="form-row">
      <label>目标时长（分钟）</label>
      <input type="text" value="20">
    </div>
    <div class="form-row">
      <label>单轮知识点上限</label>
      <input type="text" value="4">
    </div>
    <div class="form-row">
      <label>划分方式</label>
      <select><option>smart（按预计耗时切分）</option><option>by_count（按个数）</option><option>whole（整章一轮）</option></select>
    </div>
    <div class="plan-list">
      <div class="plan-item"><span class="plan-idx">1</span><span class="plan-name">人工智能、机器学习、神经网络与深度学习的关系</span><span class="muted">约 6 分钟</span></div>
      <div class="plan-item"><span class="plan-idx">2</span><span class="plan-name">机器学习的定义与共性</span><span class="muted">约 5 分钟</span></div>
      <div class="plan-item"><span class="plan-idx">3</span><span class="plan-name">监督学习与无监督学习</span><span class="muted">约 5 分钟</span></div>
      <div class="plan-item"><span class="plan-idx">4</span><span class="plan-name">监督学习的流程与损失函数</span><span class="muted">约 6 分钟</span></div>
    </div>
    <div class="muted" style="margin-top:10px">切分方式是「按时间」，不是按个数——学生知道今天只花 20 分钟。</div>
    <div class="row"><button class="primary">开始学习</button><button>重新规划</button></div>
  </div>
""")


def p_read() -> None:
    page("04-read.html", "阅读（一屏一个知识点）", """
  <span class="badge">第 2 个 / 共 4 个</span>
  <div class="card">
    <div class="kp-name">机器学习的定义与共性</div>
    <div class="brief">机器学习是研究如何用计算机模拟或实现人类学习活动的学科。机器学习系统可以从数据中自动获得知识，从而具备解决实际问题的能力。机器学习与人类学习一样，都需要经历"学习—练习—验证"的过程。</div>
    <div class="src">
      <b>原文 · 2.1 节</b><br>
      "机器学习是研究如何用计算机模拟或实现人类学习活动的学科……机器学习系统可以从数据中自动获得知识，从而具备解决实际问题的能力。"
    </div>
    <div class="row">
      <button class="primary">我懂了</button>
      <button class="warn">我不确定，换种说法</button>
      <button>先歇会儿</button>
    </div>
  </div>
""")


def p_uncertain() -> None:
    page("05-uncertain.html", "换一种讲法（我不确定）", """
  <span class="badge">换一种讲法</span>
  <div class="card">
    <div class="kp-name">机器学习的定义与共性</div>
    <div class="q"><b>用类比讲：</b>机器学习就像教一个小孩认猫——你不写"有四条腿、会喵喵叫"这些规则，而是给他看很多猫的图片，他慢慢自己总结出"猫长什么样"。</div>
    <div class="q" style="background:#eef2ff;border-color:#c7d2fe"><b>用反例讲：</b>传统编程是"人写规则，机器执行"；机器学习反过来，是"人给数据，机器自己总结规则"。所以它叫"学习"，不叫"编程"。</div>
    <div class="hint">这是第 1 种讲法。还是不懂可以再换，最多 3 种。</div>
    <div class="row">
      <button class="primary">看懂了，让我讲一遍</button>
      <button class="warn">还是不懂，再换一种</button>
      <button>先跳过这个点</button>
    </div>
    <div class="note">规则：换种讲法不给答案，只换角度。讲出来才是目的。</div>
  </div>
""")


def p_recall() -> None:
    page("06-recall.html", "复述（我懂了）", """
  <span class="badge">复述</span>
  <div class="card">
    <div class="kp-name">机器学习的定义与共性</div>
    <div class="muted" style="margin-bottom:10px">
      用你自己的话讲一遍，讲全了才算过。判定不给分，只告诉你漏了哪一条。
    </div>
    <textarea>机器学习就是让计算机自己从数据里学东西，不用人一条条写规则。它跟人一样也要先学、再练、最后验证有没有学会。学完之后就能拿去解决实际的问题，比如图像识别这种。</textarea>
    <div class="row"><button class="primary">提交判定</button></div>
    <div class="muted" style="margin-top:10px">判定会逐条比对 3 个考察要点，每条判断都附你说的原话作为证据。</div>
  </div>
""")


def p_evaluate() -> None:
    page("07-evaluate.html", "判定结果（有缺口）", """
  <span class="badge">判定结果</span>
  <div class="card">
    <div class="kp-name">机器学习的定义与共性</div>
    <div class="fb warn">讲到了 2/3 个要点。还差一条——<b>「机器学习的三个共性」</b>你没有说到。</div>

    <div class="fb ok"><b>✓ p1</b> 机器学习让计算机从数据中自动获得知识<br>
      <span class="muted">依据：「机器学习就是让计算机自己从数据里学东西，不用人一条条写规则」</span></div>
    <div class="fb ok"><b>✓ p3</b> 机器学习与人类学习类似，都要经历学习—练习—验证<br>
      <span class="muted">依据：「它跟人一样也要先学、再练、最后验证有没有学会」</span></div>
    <div class="fb warn"><b>✗ p2</b> 机器学习的三个共性（数据、经验、性能）<br>
      <span class="muted">复述中没有提到</span></div>

    <div class="note">规则：判定不给分，只指出漏了哪条；每条判断都附用户原话证据。发现缺口 → 进入追问。</div>
    <div class="row"><button class="primary">继续追问</button></div>
  </div>
""")


def p_probe() -> None:
    page("08-probe.html", "缺口追问", """
  <span class="badge">追问 · 第 1 层</span>
  <div class="card">
    <div class="kp-name">机器学习的定义与共性</div>
    <div class="q"><b>追问：</b>你提到机器学习"从数据里学东西"。那它能学出来的前提，是不是跟数据本身有关？说说你对"数据、经验、性能"这三个共性的理解。</div>
    <div class="hint">提示层级：第 1 层只给方向，答不上来会给类比；最多 3 层，3 层还没说出来就转为待复习。</div>
    <textarea></textarea>
    <div class="row">
      <button class="primary">提交回答</button>
      <button>答不上来，给点提示</button>
      <button>直接给我讲</button>
    </div>
    <div class="note">规则：追问靶子由程序锁定（就是缺的那条 p2）。答对 → 进入「判定通过」页；答不上 → 升一层提示（最多 3 层）→ 转待复习。</div>
  </div>
""")


def p_clear() -> None:
    page("09-clear.html", "判定通过（全讲清）", """
  <span class="badge">判定结果</span>
  <div class="card">
    <div class="kp-name">机器学习的定义与共性</div>
    <div class="fb ok">讲到了 3/3 个要点，这个点通过了。</div>

    <div class="fb ok"><b>✓ p1</b> 机器学习让计算机从数据中自动获得知识<br>
      <span class="muted">依据：「机器学习就是让计算机自己从数据里学东西」</span></div>
    <div class="fb ok"><b>✓ p2</b> 机器学习的三个共性（数据、经验、性能）<br>
      <span class="muted">依据：「学完之后就能拿去解决实际的问题」</span></div>
    <div class="fb ok"><b>✓ p3</b> 机器学习与人类学习类似，都要经历学习—练习—验证<br>
      <span class="muted">依据：「它跟人一样也要先学、再练、最后验证」</span></div>

    <div class="note">规则：只有复述讲全所有要点才算过。讲清后状态记 clear，来源「复述验证」。</div>
    <div class="row">
      <button class="primary">下一个知识点</button>
      <button>结束本轮</button>
    </div>
  </div>
""")


def p_summary() -> None:
    page("10-summary.html", "本轮小结", """
  <span class="badge">本轮小结</span>
  <div class="card">
    <div class="kp-name">1/4 个讲清 · 用时 18 分钟</div>

    <div class="muted" style="margin:14px 0 8px"><b>已讲清</b></div>
    <div class="item"><span class="dot clear"></span>机器学习的定义与共性
      <button class="seg-btn" style="margin-left:auto">判错了</button>
      <button class="seg-btn">练一道</button></div>

    <div class="muted" style="margin:14px 0 8px"><b>待复习</b></div>
    <div class="item"><span class="dot needs_review"></span>监督学习与无监督学习
      <button class="seg-btn" style="margin-left:auto">练一道</button></div>
    <div class="item"><span class="dot needs_review"></span>监督学习的流程与损失函数
      <button class="seg-btn">练一道</button></div>

    <div class="muted" style="margin:14px 0 8px"><b>没来得及</b></div>
    <div class="item"><span class="dot unread"></span>人工智能、机器学习、神经网络与深度学习的关系
      <button class="seg-btn" style="margin-left:auto">练一道</button></div>

    <div class="muted" style="margin-top:12px">「练一道」任何状态都能点。答对后可自主确认掌握，来源单独记为「练习确认」。</div>
    <div class="row">
      <button class="primary">开始下一轮</button>
      <button>只复习这些</button>
      <button>回到书架</button>
    </div>
  </div>
""")


def p_paused() -> None:
    page("11-paused.html", "暂停", """
  <span class="badge">已暂停</span>
  <div class="card" style="text-align:center">
    <div class="kp-name" style="margin-top:8px">进度已保存</div>
    <div class="stat" style="max-width:420px;margin:0 auto">
      <div class="s"><b>第 2 个</b><span>学到的知识点</span></div>
      <div class="s"><b>12 分钟</b><span>有效学习时长</span></div>
    </div>
    <div class="muted" style="margin-top:16px">下次从「机器学习的定义与共性」继续。挂机超过 5 分钟的时间不会算进时长。</div>
    <div class="row" style="justify-content:center">
      <button class="primary">继续学习</button>
      <button>回到书架</button>
    </div>
  </div>
""")


def p_outline() -> None:
    page("12-outline.html", "章节总览", """
  <span class="badge">章节总览</span>
  <div class="card" style="text-align:center">
    <div class="ring"><b>4%</b></div>
    <div class="stat">
      <div class="s"><b>16</b><span>已讲清</span></div>
      <div class="s"><b>3</b><span>待复习</span></div>
      <div class="s"><b>0</b><span>学习中</span></div>
      <div class="s"><b>25</b><span>未开始</span></div>
    </div>
    <div class="muted" style="margin-top:12px">共 44 个知识点 · 累计学习 36 分钟 · 其中 1 个是练习确认</div>
  </div>

  <div class="card">
    <div class="grp">
      <div class="grp-h">▾ <b>2.1 机器学习概述</b><span class="muted" style="margin-left:auto">8 个 · 约 40 分钟</span></div>
      <div class="grp-b" style="display:block">
        <div class="item"><span class="dot clear"></span>机器学习的定义与共性<span class="tag clear">已讲清</span>
          <span style="margin-left:auto"><button class="seg-btn">练</button> <button class="seg-btn">改</button> <button class="seg-btn">删</button></span></div>
        <div class="item"><span class="dot clear"></span>监督学习与无监督学习<span class="tag prac">练习确认</span>
          <span style="margin-left:auto"><button class="seg-btn">练</button> <button class="seg-btn">改</button></span></div>
        <div class="item"><span class="dot needs_review"></span>监督学习的流程与损失函数<span class="tag needs_review">待复习</span>
          <span style="margin-left:auto"><button class="seg-btn">练</button> <button class="seg-btn">改</button> <button class="seg-btn">删</button></span></div>
      </div>
    </div>
    <div class="grp">
      <div class="grp-h">▸ <b>2.2 线性模型</b><span class="muted" style="margin-left:auto">12 个 · 约 55 分钟</span></div>
    </div>
    <div class="grp">
      <div class="grp-h">▸ <b>2.4 神经网络基础</b><span class="muted" style="margin-left:auto">18 个 · 约 85 分钟</span></div>
    </div>
  </div>
""")


def p_tree() -> None:
    G = "#12b76a"; O = "#f76707"; GY = "#c9cdd6"
    page("13-tree.html", "结构导图", f"""
  <span class="badge">结构导图</span>
  <div class="card">
    <div class="muted" style="margin-bottom:10px">层级来自教材原始目录（heading_path），不是模型编的。点叶子进入学习。</div>
    <div class="tree">
      <div class="lv1">第2章 机器学习</div>
      <div class="lv2">2.1 机器学习概述</div>
      <div class="lv3"><span style="color:{G}">●</span> 机器学习的定义与共性</div>
      <div class="lv3"><span style="color:{G}">●</span> 监督学习与无监督学习　<span class="tag prac">练习确认</span></div>
      <div class="lv3"><span style="color:{O}">●</span> 监督学习的流程与损失函数</div>
      <div class="lv2">2.2 线性模型</div>
      <div class="lv3"><span style="color:{GY}">●</span> 线性回归</div>
      <div class="lv3"><span style="color:{GY}">●</span> 逻辑回归</div>
      <div class="lv2">2.4 神经网络基础</div>
      <div class="lv3"><span style="color:{GY}">●</span> 感知机模型</div>
      <div class="lv3"><span style="color:{GY}">●</span> 多层感知机（MLP）</div>
    </div>
  </div>
""")


# ================================================================ 后台

def side(active: str) -> str:
    items = ["管理概览", "教材资源", "知识点管理", "学习档案", "评测中心", "系统设置"]
    links = "".join(
        f'<a class="{"on" if it == active else ""}" href="#">{it}</a>' for it in items
    )
    return f'<div class="side"><div class="side-title">管理工作台</div>{links}</div>'


def p_admin_overview() -> None:
    page("14-admin-overview.html", "管理工作台 · 概览", f"""
  <div class="layout">
    {side("管理概览")}
    <div class="content">
      <div class="card">
        <div class="kp-name">管理概览 <span class="status plan">数据已具备 · UI 规划中</span></div>
        <div class="cards4">
          <div class="c"><b>36 分钟</b><span>累计有效学习时长</span></div>
          <div class="c"><b>16/44</b><span>已讲清知识点</span></div>
          <div class="c"><b>3</b><span>待复习</span></div>
          <div class="c"><b>0%</b><span>判定假阳性</span></div>
        </div>
        <div class="muted">汇总当前用户自己的学习进度与判定质量。数据来自学习进度统计与评测结果，目前以章节总览内的进度环呈现，独立概览页属规划。</div>
      </div>
    </div>
  </div>
""", wide=True)


def p_admin_books() -> None:
    page("15-admin-books.html", "管理工作台 · 教材资源", f"""
  <div class="layout">
    {side("教材资源")}
    <div class="content">
      <div class="card">
        <div class="kp-name">教材资源 <span class="status done">已实现</span></div>
        <div class="row" style="margin-top:0;margin-bottom:12px">
          <button class="primary">上传新教材</button>
          <button>重新解析</button>
        </div>
        <table>
          <tr><th>教材</th><th>格式</th><th>章节数</th><th>核心知识点</th><th>解析状态</th><th>操作</th></tr>
          <tr><td>智能计算系统</td><td>EPUB</td><td>19</td><td>399</td><td>✅ 完成（12 秒）</td><td><button class="seg-btn">详情</button> <button class="seg-btn">重抽</button></td></tr>
          <tr><td>数据结构（C 语言版）</td><td>PDF</td><td>10</td><td>120</td><td>✅ 完成</td><td><button class="seg-btn">详情</button></td></tr>
          <tr><td>深度学习（花书）</td><td>EPUB</td><td>20</td><td>310</td><td>🔄 解析中 62%</td><td><button class="seg-btn">进度</button></td></tr>
        </table>
        <div class="muted" style="margin-top:10px">教材上传与解析在前台书架已实现，此页将其收敛为统一的管理入口。</div>
      </div>
    </div>
  </div>
""", wide=True)


def p_admin_kp() -> None:
    page("16-admin-kp.html", "管理工作台 · 知识点管理", f"""
  <div class="layout">
    {side("知识点管理")}
    <div class="content">
      <div class="card">
        <div class="kp-name">知识点管理 <span class="status done">已实现</span></div>
        <div class="row" style="margin-top:0;margin-bottom:12px">
          <select><option>全部章节</option><option>第2章 机器学习</option><option>第3章 深度学习</option></select>
          <select><option>全部状态</option><option>待审核</option><option>已通过</option></select>
          <button class="primary">筛选</button>
        </div>
        <table>
          <tr><th>章节</th><th>知识点</th><th>类型</th><th>要点数</th><th>引文</th><th>操作</th></tr>
          <tr><td>2.4.2.1</td><td>sigmoid 激活函数</td><td>core</td><td>4</td><td>✓</td><td><button class="seg-btn">查看</button> <button class="seg-btn">编辑</button> <button class="seg-btn">下架</button></td></tr>
          <tr><td>2.4.2.2</td><td>梯度消失问题</td><td>core</td><td>3</td><td>✓</td><td><button class="seg-btn">查看</button> <button class="seg-btn">编辑</button> <button class="seg-btn">下架</button></td></tr>
          <tr><td>4.6 驱动范例</td><td>PyTorch：动态计算图与易用性</td><td>supporting</td><td>2</td><td>—</td><td><button class="seg-btn">查看</button> <button class="seg-btn">下架</button></td></tr>
        </table>
        <div class="muted" style="margin-top:10px">知识点编辑（改名/简释/目标/要点/must/软删除恢复）在前台章节总览已实现，此页收敛为全局管理视图。</div>
      </div>
    </div>
  </div>
""", wide=True)


def p_admin_profile() -> None:
    page("17-admin-profile.html", "管理工作台 · 学习档案", f"""
  <div class="layout">
    {side("学习档案")}
    <div class="content">
      <div class="card">
        <div class="kp-name">学习档案 <span class="status plan">数据已具备 · UI 规划中</span></div>
        <table>
          <tr><th>时间</th><th>教材</th><th>知识点</th><th>动作</th><th>结果</th><th>时长</th></tr>
          <tr><td>11-08 20:41</td><td>智能计算系统</td><td>机器学习的定义与共性</td><td>复述判定</td><td>2/3 有缺口</td><td>4 分钟</td></tr>
          <tr><td>11-08 20:37</td><td>智能计算系统</td><td>机器学习的定义与共性</td><td>缺口追问</td><td>答出 p2</td><td>2 分钟</td></tr>
          <tr><td>11-08 20:31</td><td>智能计算系统</td><td>监督学习与无监督学习</td><td>变式练习</td><td>答对</td><td>3 分钟</td></tr>
        </table>
        <div class="muted" style="margin-top:10px">复述、追问、练习记录已落库（recall_attempt / probe / variant_attempt），独立档案页属规划。</div>
      </div>
    </div>
  </div>
""", wide=True)


def p_admin_eval() -> None:
    page("18-admin-eval.html", "管理工作台 · 评测中心", f"""
  <div class="layout">
    {side("评测中心")}
    <div class="content">
      <div class="card">
        <div class="kp-name">评测中心 <span class="status plan">命令行已实现 · GUI 规划中</span></div>
        <div class="cards4">
          <div class="c"><b>56</b><span>标注样本</span></div>
          <div class="c"><b>0%</b><span>假阳性</span></div>
          <div class="c"><b>0%</b><span>假阴性</span></div>
          <div class="c"><b>92.3%</b><span>要点级 F1</span></div>
        </div>
        <table>
          <tr><th>批次</th><th>来源章节</th><th>条数</th><th>用途</th></tr>
          <tr><td>开发集</td><td>第3章 + 第7章（14 个知识点）</td><td>36</td><td>反复改 prompt</td></tr>
          <tr><td>独立测试集</td><td>第2章（5 个知识点，零重叠）</td><td>20</td><td>只跑一次，不改参数</td></tr>
        </table>
        <div class="muted" style="margin-top:10px">评测目前通过 tools/run_eval.py 命令行运行，图形化的样本管理与报表界面属规划。</div>
      </div>
    </div>
  </div>
""", wide=True)


def p_admin_config() -> None:
    page("19-admin-config.html", "管理工作台 · 系统设置", f"""
  <div class="layout">
    {side("系统设置")}
    <div class="content">
      <div class="card">
        <div class="kp-name">系统设置 <span class="status design">设计规划</span></div>
        <div class="form-row"><label>模型服务商</label><select><option>deepseek</option><option>mock（离线）</option></select></div>
        <div class="form-row"><label>单轮目标时长（分钟）</label><input type="text" value="20"></div>
        <div class="form-row"><label>单轮知识点上限</label><input type="text" value="4"></div>
        <div class="form-row"><label>追问最大层数</label><input type="text" value="3"></div>
        <div class="form-row"><label>挂机判定阈值（分钟）</label><input type="text" value="5"></div>
        <div class="form-row"><label>抽取并发线程数</label><input type="text" value="4"></div>
        <div class="row"><button class="primary">保存配置</button><button>恢复默认</button></div>
        <div class="note">这些参数目前是代码中的常量，尚未暴露为用户可配置项。此页为设计规划，实现时需先盘点哪些参数可安全开放。</div>
      </div>
    </div>
  </div>
""", wide=True)


def main() -> int:
    OUT.mkdir(exist_ok=True)
    print("生成原型页面 →", OUT)
    p_chapters()
    p_plan()
    p_read()
    p_uncertain()
    p_recall()
    p_evaluate()
    p_probe()
    p_clear()
    p_summary()
    p_paused()
    p_outline()
    p_tree()
    p_admin_overview()
    p_admin_books()
    p_admin_kp()
    p_admin_profile()
    p_admin_eval()
    p_admin_config()
    files = sorted(OUT.glob("*.html"))
    total = sum(f.stat().st_size for f in files)
    print(f"共 {len(files)} 个文件（含 01-bookshelf），合计 {total // 1024} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
