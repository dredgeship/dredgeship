# 书脉 · AI 专注伴读助手

把一本书拆成"一屏一个知识点 → 读完讲给我听 → 我告诉你漏了什么 → 再下一个"。

> 不承诺让人进入心流。只做四件可控的事：降低开始的门槛、降低一次要处理的信息量、明确当前该干什么、及时给反馈。

## 快速开始

```bash
pip install -r requirements.txt

# 离线跑通一轮（不需要 API Key）
python -m app.demo

# 接口冒烟测试（8 项）
python -m tests.smoke_test

# 极简界面：http://127.0.0.1:8000
python run.py
```

> **不要用 `uvicorn app.server:app` 直接启动。** Windows 下 uvicorn 是命令行脚本，
> `sys.path[0]` 指向 Scripts 目录而不是项目根目录，会报 `ModuleNotFoundError: No module named 'app'`，
> 而且 `--reload` 的 spawn 子进程继承同样的错误路径。
> 用 `python run.py`，或 `python -m uvicorn app.server:app --reload --port 8000`。

## 导入自己的教材

页面顶部直接选文件上传，支持 **pdf / txt / md / epub / docx**，单文件 ≤ 200MB。

> **有 epub 就传 epub。** 它自带章节结构（spine），比转成 txt 再用正则猜标题准得多；
> 而且 epub 的体积几乎全是插图，我们只取文字，100MB 的书解析后文本往往只有几 MB。

| 格式 | 章节从哪来 | 页码 |
|---|---|---|
| epub | **spine 顺序**（出版结构） | spine 序号 + 章节名 |
| docx | **Heading 样式**（同理） | 章节序号 + 标题 |
| pdf | 正则匹配"第X章 / Chapter N"，识别不到就整本一章 | 物理页 |
| txt / md | 同上 | 按 40 行虚拟分页 |

正则切分对付三种真实教材噪声：

1. **习题区**：出现"习题 / 练习 / 思考题"后，到下一个一级标题前不再识别小节
2. **跨章编号**：第 2 章里出现 1.1 多半是习题或引用，不算小节
3. **标题形态**：以句号问号结尾、或以"简述 / 计算 / 什么是"开头的是题目，不是标题

前置内容（版权、序言、目录）和附录会被标记出来，列表里默认折叠，避免点进"版权信息"开始学习。

epub 是流式排版，没有真正页码，所以溯源显示成"第 3 节《平衡二叉树》"，不假装有页码。

## 测试

```bash
python -m tests.smoke_test     # 主链路 + 敷衍输入防护
python -m tests.test_upload    # txt/epub/docx 上传与解析
python -m tests.test_chapters  # 章节切分（习题、前置内容、跨章编号）
python -m tests.test_planning  # 轮次划分算法（纯函数）
python -m tools.check_page     # 前端内嵌脚本语法
```

## 学习闭环

```
书架 → 选书 → 选章节 → 本轮计划（可调目标时长/上限/划分方式）
  → 一屏一个知识点 → 复述 → 判定 → 追问 / 待复习
  → 本轮小结 → 下一轮 / 只复习待复习的点
```

- **书架**：上传过的书保存在 `data/`，刷新页面不用重传，显示每本书学了多少个知识点
- **重学本章**：点章节时若已有进度，会问"清零重学还是接着学"
- **下一轮**：小结页直接开下一轮，只排没读过的点，轮次号递增
- **复习轮**：把标记为「待复习」的知识点单独排一轮，不用整章重来
- **判定可推翻**：摘"已讲清"之后会展示判定依据（引用了你的哪句话），小结里可以改回「待复习」

## 对外演示（内网穿透）

**已实测通过**（2026-11-03）。两步，两个终端：

```powershell
# 终端 1：跑服务。加 RELOAD=0 关掉热重载，否则隧道会断
$env:RELOAD="0"
python run.py

# 终端 2：开隧道
.\cloudflared.exe tunnel --url http://localhost:8000 --no-autoupdate
```

隧道启动后终端会打印 `https://xxx-xxx-xxx.trycloudflare.com`，那就是公网地址。

### cloudflared 怎么装

`winget install Cloudflare.cloudflared` 在国内经常下载失败（GitHub 连不上）。可行做法：

```powershell
# 用镜像下（官方是 55MB，注意确认下完整了再运行）
curl.exe -L -C - --max-time 600 -o cloudflared.exe `
  "https://ghproxy.net/https://github.com/cloudflare/cloudflared/releases/download/2026.10.7/cloudflared-windows-amd64.exe"

# 校验：必须能输出版本号，否则说明文件不完整
.\cloudflared.exe --version
```

> 踩过的坑：`Invoke-WebRequest` 下载会被截断成 28MB（实际 55MB）。文件头 `MZ` 看起来正常，
> 但签名状态是 `NotSigned`，运行时报「不是此操作系统平台的有效应用程序」。
> **用 `curl.exe` 下，并核对文件大小**。

### 答辩前必查

| 项 | 说明 |
|---|---|
| 机器不能休眠 | 电源设置改成「从不」，否则老师打开就是超时 |
| **域名每次重启都变** | 开好就不要关；提前 5 分钟开，别等老师来了再开 |
| **服务端无鉴权** | 任何人拿到链接都能删书、改知识点。演示期间保持关注，**结束后立刻关隧道** |
| 数据别带草稿 | `data/app.db` 里只留要演示的书 |
| 先自测一遍 | 用手机流量（不是同一 WiFi）打开链接，确认真的能从外网访问 |

## 接真实模型

```bash
# PowerShell
$env:LLM_PROVIDER="deepseek"
$env:DEEPSEEK_API_KEY="sk-..."
```

`LLM_PROVIDER=mock` 时不联网，判定规则写死，**只用于验证流程，不能用来评估判定质量**。

## 目录

```
app/
  schema.sql       11 张表：book/chapter/source_chunk/knowledge_point/key_point/
                   kp_chunk/reading_session/session_step/recall_attempt/probe/model_call
  contracts.py     模型输出的结构化契约 + 校验（不用 assert）
  statemachine.py  状态与转移表
  session.py       会话编排：事件 → 状态 → 该给人看什么
  pipeline.py      extract / evaluate / probe / judge / summary 五段调用
  ingest.py        pdf / txt / md → 页 → 章节 → 原文片段
  llm.py           mock（离线）+ deepseek，含调用日志
  server.py        极简评估页（FastAPI 单页）
  demo.py          离线演示：打印完整状态轨迹
tests/smoke_test.py
docs/
  技术规格-定稿.md   冻结的约定，改设计先改这里
  答辩PPT大纲与讲稿.md
  博客草稿.md
```

## 三条不能破的规则

1. **模型不评价人，只决定下一步。** `evaluate` 的输出只用于路由；`explain_level` 只由交互结果写入。
2. **模型不生成 ID。** 只能引用后端给的短 ref（`p1` / `c1`），映射由后端做。
3. **校验失败不得判定"讲清"。** 一律转澄清追问或给讲解。

## 当前进度

**已完成**

- 核心链路：导入 → 抽取 → 读 → 复述 → 判定 → 追问 → 小结 → 断点续读
- 教材解析：pdf / txt / md / **epub**（按 spine + 原文小节切分）/ docx，保留 `heading_path`
- 知识点分类：`core` / `supporting` / 非知识性内容，引文需通过原文比对
- 轮次规划：按预计耗时切分（smart / by_count / whole），可调
- 章节总览：**学习总览**（进度环、主题状态）与**结构导图**（教材目录树）两种视图
- 学习进度：已讲清 / 待复习 / 学习中 / 未开始，含有效时长与里程碑
- 知识点编辑：改名 / 简释 / 目标 / 要点，软删除与恢复
- 并发抽取 + 进度轮询（一章 36 批从十几分钟降到约 3 分钟）

**未做**

| 项 | 状态 | 说明 |
|---|---|---|
| 评测集 | ❌ | 人工标注 10~20 条复述，测判定的假阴性率。**这是最有说服力的答辩材料**，比口头说"准"强 |
| 变式出题 | ❌ | 基于 `key_points` 生成改数值/改条件/反向提问，答错回写待复习 |
| 内网穿透上线 | ❌ | `cloudflared` 流程写在下面，但没实测过 |
| 答辩材料 | ⚠️ | `docs/` 里三份还是早期版本，EPUB 结构、并发抽取、进度口径都没写进去 |
| 全书视图 | ❌ | 只在章节维度统计，没有整本书的进度 |
| 概念关系图 | ❌ | 需要真实的概念前置/因果关系，不能靠模型联想编 |
| 遗忘曲线 | ❌ | 明确不做：没有复习数据支撑，做出来只是装饰 |
