PRAGMA foreign_keys = ON;

-- ============ 书 ============
CREATE TABLE IF NOT EXISTS book (
  id          TEXT PRIMARY KEY,
  title       TEXT NOT NULL,
  format      TEXT NOT NULL CHECK (format IN ('pdf','txt','md','epub','docx')),
  rel_path    TEXT NOT NULL,              -- 相对 data/books/ ，不存绝对路径
  page_count  INTEGER,
  status      TEXT NOT NULL DEFAULT 'pending'
              CHECK (status IN ('pending','parsing','parsed','failed')),
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ============ 章节（parent_id 构成树，order_no 决定阅读顺序）============
CREATE TABLE IF NOT EXISTS chapter (
  id          TEXT PRIMARY KEY,
  book_id     TEXT NOT NULL REFERENCES book(id) ON DELETE CASCADE,
  parent_id   TEXT REFERENCES chapter(id) ON DELETE CASCADE,
  title       TEXT NOT NULL,
  level       INTEGER NOT NULL,
  order_no    INTEGER NOT NULL,
  page_start  INTEGER,
  page_end    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_chapter_book ON chapter(book_id, order_no);

-- ============ 原文片段：溯源与模型输入范围的唯一来源 ============
CREATE TABLE IF NOT EXISTS source_chunk (
  id            TEXT PRIMARY KEY,
  book_id       TEXT NOT NULL REFERENCES book(id) ON DELETE CASCADE,
  chapter_id    TEXT REFERENCES chapter(id) ON DELETE SET NULL,
  page_index    INTEGER NOT NULL,         -- PDF 物理页（0-based）
  page_label    TEXT,                     -- 书上印刷页码，可空
  paragraph_no  INTEGER NOT NULL,
  -- 原文小节路径（JSON 数组），如 ["1.1 人工智能","1.1.3 …","1.1.3.1 第一次热潮"]
  -- 只用于定位、给模型提供结构线索，**不代表知识点边界**
  heading_path  TEXT,
  char_start    INTEGER,
  char_end      INTEGER,
  content       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunk_page ON source_chunk(book_id, page_index);

-- ============ 知识点 ============
CREATE TABLE IF NOT EXISTS knowledge_point (
  id             TEXT PRIMARY KEY,
  book_id        TEXT NOT NULL REFERENCES book(id) ON DELETE CASCADE,
  chapter_id     TEXT NOT NULL REFERENCES chapter(id) ON DELETE CASCADE,
  name           TEXT NOT NULL,
  brief          TEXT NOT NULL,           -- 3 行以内简释，一屏只显示这个
  check_question TEXT,
  -- core = 核心知识点（进伴读与考核）；supporting = 案例/图表等辅助材料（入库但不考核）
  kind           TEXT NOT NULL DEFAULT 'core',
  learning_objective TEXT,                -- 「学完能讲清什么」，判断是不是知识点的实用标准
  facts_json     TEXT,                    -- 抽取时先列出的事实清单，用于审计"目标与内容是否一致"
  -- 知识主题：原文小节标题，仅用于导航分组，**不等于学习单元**
  topic          TEXT,
  -- 软删除：kind 置为 'deleted'，这里存原类型用于恢复
  deleted_from   TEXT,
  -- 考察配置版本：改要点 / must / 增删要点都会 +1。
  -- 评测样本记下当时的版本，版本不一致就标为待重新审核。
  content_version INTEGER NOT NULL DEFAULT 1,
  -- clear 的来源：recall（复述/追问验证通过）/ practice（练习后用户自主确认）。
  -- 两类证据不互相推翻，也不互相冒充。
  clear_source   TEXT,
  order_no       INTEGER NOT NULL,
  -- 只表示"本轮交互的证据状态"，不是对用户能力的判定
  explain_level  TEXT NOT NULL DEFAULT 'unread'
                 CHECK (explain_level IN ('unread','needs_review','clear')),
  created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_kp_order ON knowledge_point(chapter_id, order_no);

-- ============ 参考要点（3~5 条）============
CREATE TABLE IF NOT EXISTS key_point (
  id        TEXT PRIMARY KEY,             -- 形如 kp_xxx#p1
  kp_id     TEXT NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  ref       TEXT NOT NULL,                -- 'p1' —— 只把这个交给模型
  order_no  INTEGER NOT NULL,             -- 解释顺序：先基础后进阶，PROBE 挑缺口用
  content   TEXT NOT NULL,
  must      INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_keypoint_ref ON key_point(kp_id, ref);

-- ============ 脚手架内容：「我不确定」时真正给出来的东西 ============
-- 不是提示语，是可以直接读的内容：
--   analogy      生活类比 + 与教材概念的对应关系（抽取时一并生成，点击零延迟）
--   prerequisite 一个具体前置概念的解释（按需生成，因为依赖用户卡在哪）
--   explain      第三次兜底讲解（复用 brief + 原文，不调模型）
CREATE TABLE IF NOT EXISTS kp_hint (
  id           TEXT PRIMARY KEY,
  kp_id        TEXT NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL CHECK (kind IN ('analogy','prerequisite','explain')),
  title        TEXT,                      -- 前置概念名 / 类比标题
  content      TEXT NOT NULL,             -- 主体解释
  relation     TEXT,                      -- "例子里的 X 对应教材里的 Y"
  cite_chunk_id TEXT REFERENCES source_chunk(id) ON DELETE SET NULL,
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_hint_kp ON kp_hint(kp_id, kind);

-- ============ 知识点 ↔ 原文片段（多对多）============
CREATE TABLE IF NOT EXISTS kp_chunk (
  kp_id       TEXT NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  chunk_id    TEXT NOT NULL REFERENCES source_chunk(id) ON DELETE CASCADE,
  quote       TEXT,                -- 模型摘的原文句子，溯源优先展示它
  quote_start INTEGER,
  quote_end   INTEGER,
  is_primary  INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (kp_id, chunk_id)
);

-- ============ 阅读会话（状态机落库，后端权威）============
CREATE TABLE IF NOT EXISTS reading_session (
  id           TEXT PRIMARY KEY,
  book_id      TEXT NOT NULL REFERENCES book(id) ON DELETE CASCADE,
  chapter_id   TEXT NOT NULL REFERENCES chapter(id) ON DELETE CASCADE,
  state        TEXT NOT NULL DEFAULT 'PLAN'
               CHECK (state IN ('PLAN','READ','RECALL','EVALUATE','PROBE',
                                'FALLBACK','SUMMARY','PAUSED','COMPLETED')),
  prev_state   TEXT,
  cursor_kp_id TEXT REFERENCES knowledge_point(id),
  kp_total     INTEGER NOT NULL DEFAULT 0,
  kp_done      INTEGER NOT NULL DEFAULT 0,
  retell_count INTEGER NOT NULL DEFAULT 0,  -- 当前知识点"我不确定"次数
  started_at   TEXT,
  ended_at     TEXT,
  updated_at   TEXT
);

-- ============ 轮次规划 ============
-- 一轮不是"固定 N 个知识点"，而是"约 20 分钟能走完的一段"。
CREATE TABLE IF NOT EXISTS session_plan (
  session_id     TEXT PRIMARY KEY REFERENCES reading_session(id) ON DELETE CASCADE,
  mode           TEXT NOT NULL DEFAULT 'smart'
                 CHECK (mode IN ('smart','by_count','whole')),
  target_minutes INTEGER NOT NULL DEFAULT 20,
  max_kp         INTEGER NOT NULL DEFAULT 4,
  round_no       INTEGER NOT NULL DEFAULT 1,   -- 当前进行到第几轮
  updated_at     TEXT
);

CREATE TABLE IF NOT EXISTS session_round_item (
  session_id      TEXT NOT NULL REFERENCES reading_session(id) ON DELETE CASCADE,
  kp_id           TEXT NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  round_no        INTEGER NOT NULL,
  order_in_round  INTEGER NOT NULL,
  planned_minutes REAL NOT NULL,
  read_chars      INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (session_id, kp_id)
);
CREATE INDEX IF NOT EXISTS idx_round_item ON session_round_item(session_id, round_no, order_in_round);

-- ============ 步骤流水（断点续读 + 复盘）============
CREATE TABLE IF NOT EXISTS session_step (
  id           TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL REFERENCES reading_session(id) ON DELETE CASCADE,
  seq          INTEGER NOT NULL,
  from_state   TEXT,
  to_state     TEXT NOT NULL,
  event        TEXT,
  kp_id        TEXT,
  payload_json TEXT,
  user_input   TEXT,
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_step_seq ON session_step(session_id, seq);

-- ============ 复述判定记录 ============
CREATE TABLE IF NOT EXISTS recall_attempt (
  id                   TEXT PRIMARY KEY,
  session_id           TEXT NOT NULL REFERENCES reading_session(id) ON DELETE CASCADE,
  kp_id                TEXT NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  user_text            TEXT NOT NULL,
  covered_refs_json    TEXT,
  missed_refs_json     TEXT,
  evidence_json        TEXT,
  -- 两个独立标记：引文是否真的存在于用户回答 / 是否真的表达了该要点
  evidence_present_ok  INTEGER NOT NULL DEFAULT 0,
  evidence_aligned     INTEGER,           -- NULL = 待人工核，不自动判定
  needs_clarification  INTEGER NOT NULL DEFAULT 0,
  conflict_note        TEXT,
  judge_status         TEXT NOT NULL DEFAULT 'ok'
                       CHECK (judge_status IN ('ok','retry_ok','degraded')),
  correction_used      INTEGER NOT NULL DEFAULT 0,  -- 用户"我说的其实是"是否已用掉
  appealed             INTEGER NOT NULL DEFAULT 0,  -- 是否申诉"这条其实讲到了"
  appeal_reason        TEXT,                        -- 申诉说明
  appeal_verdict       TEXT,                        -- 复核结果：upheld / overturned / pending
  self_confidence      TEXT,                        -- 复述前自评：confident / unsure / guessing
  model_raw            TEXT,
  created_at           TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_recall_kp ON recall_attempt(kp_id, created_at);

-- ============ 追问记录 ============
CREATE TABLE IF NOT EXISTS probe (
  id                 TEXT PRIMARY KEY,
  recall_attempt_id  TEXT NOT NULL REFERENCES recall_attempt(id) ON DELETE CASCADE,
  kp_id              TEXT NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  depth              INTEGER NOT NULL,
  probe_type         TEXT NOT NULL
                     CHECK (probe_type IN ('clarify','basics','dig_deeper')),
  question           TEXT NOT NULL,
  targeted_refs_json TEXT,
  user_answer        TEXT,
  verdict            TEXT CHECK (verdict IN ('expressed','partial','failed')),
  created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ============ 模型调用日志：成本与失败率靠实测，不靠估算 ============
CREATE TABLE IF NOT EXISTS model_call (
  id            TEXT PRIMARY KEY,
  session_id    TEXT,
  stage         TEXT NOT NULL,            -- extract / evaluate / probe / summary
  model         TEXT,
  ok            INTEGER NOT NULL,
  input_tokens  INTEGER DEFAULT 0,
  output_tokens INTEGER DEFAULT 0,
  retries       INTEGER NOT NULL DEFAULT 0,
  json_invalid  INTEGER NOT NULL DEFAULT 0,
  latency_ms    INTEGER,
  error         TEXT,
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_call_session ON model_call(session_id, stage);

-- ---------------------------------------------------------------- 变式出题
-- 独立模块：不参与 READ/RECALL/EVALUATE/PROBE 的主流程，
-- 只在小结页提供"换个角度再问一道"，答错的知识点退回待复习。

CREATE TABLE IF NOT EXISTS variant_question (
  id            TEXT PRIMARY KEY,
  kp_id         TEXT NOT NULL REFERENCES knowledge_point(id) ON DELETE CASCADE,
  question      TEXT NOT NULL,
  answer        TEXT NOT NULL,          -- 参考答案要点，判题时用
  vtype         TEXT,                   -- numeric / condition / reverse
  target_ref    TEXT,                   -- 定向考察哪个要点（p1/p2），空=整体出题
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_variant_kp ON variant_question(kp_id);

CREATE TABLE IF NOT EXISTS variant_attempt (
  id            TEXT PRIMARY KEY,
  question_id   TEXT NOT NULL REFERENCES variant_question(id) ON DELETE CASCADE,
  user_answer   TEXT,
  verdict       TEXT,                   -- correct / partial / wrong
  feedback      TEXT,
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_vattempt_q ON variant_attempt(question_id);
