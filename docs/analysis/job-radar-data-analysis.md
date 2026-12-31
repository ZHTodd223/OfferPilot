# Job Radar 真实快照数据质量与域名分析

- 分析基线：`integration/day-job-check` @ `2f41d40ca27952e9fe0b981921355220b0c1a526`
- 分析分支：`feat/day-job-data-analysis`
- 可重复脚本：[job_radar_data_analysis.py](../../scripts/analysis/job_radar_data_analysis.py)
- 约束：只读访问本地快照，不修改生产代码、不修改数据库、不发起任何外网请求；原始样本和完整统计结果保存在本地 `.runtime` 临时目录，未提交真实数据库、完整数据集、敏感信息或带凭据链接。

## 一、数据源定位

### 1.1 生产路径与访问方式

沿用现有 `config.py` / `.env` 与 `career.jobs.job_radar` 的快照解析机制：

1. 主工作区 `.env` 中 `JOBRADAR_HOME=F:\杂项临时文件\P2-02-A真实岗位数据源技术预研\radar-data`。
2. 根目录 `.active.json` 指向活动快照目录 `snapshots/b10bdd860b434109984b0ad8868e2401`。
3. 分析脚本使用官方 `official_jobradar_environment()` + `jobradar.local.snapshot()` 获取当前活动快照读租约，再以 SQLite URI `mode=ro` 与 `PRAGMA query_only=ON` 只读打开 `jobs.db` / `jd_text.db`，不写入数据库。
4. 脚本以快照 `source_run` 中 `status='ok'` 的最新时间作为 `data_as_of`，并以该时间（北京时间 `2026-12-30`）作为过期判断的 `today`，保证重复执行结果可复现。

复现命令：

```powershell
uv run python scripts/analysis/job_radar_data_analysis.py `
  --home "F:\杂项临时文件\P2-02-A真实岗位数据源技术预研\radar-data" `
  --output-dir "D:\desktop\zht\development\agent\CareerFlow\.runtime\job-data-analysis"
```

### 1.2 实际快照版本与更新时间

| 项目 | 结果 |
|---|---|
| `.active.json` | `{"version": 1, "directory": "snapshots/b10bdd860b434109984b0ad8868e2401"}` |
| 活动快照版本 | `b10bdd860b434109984b0ad8868e2401` |
| `source_run` 最新成功时间（`data_as_of`） | `2026-12-30T01:47:00Z` |
| 更新状态 `job_radar_update_state.json` | `last_run`: `outcome=no_update`，`started_at=2026-12-30T13:15:46Z`，`finished_at=2026-12-30T13:16:05Z`，`active_version` 同上，`remote_version=6d0b0180b4e51ac28b17` |
| `jobs.db` | 423.14 MB，文件 mtime `2026-12-30T12:58:11Z` |
| `jd_text.db` | 247.72 MB，文件 mtime `2026-12-30T12:58:29Z` |
| `calendar.db` | 9.32 MB，文件 mtime `2026-12-30T12:56:40Z` |
| `.sync.json` | 570 B，包含 `jobs.db.gz` / `jd_text.db.gz` / `calendar.db.gz` 的 SHA-256 校验值 |

说明：`data_as_of` 是数据源批次时间（`2026-12-30T01:47:00Z`）；本地文件 mtime 与更新检查时间更晚。分析统一以 `data_as_of` 作为时钟锚点，避免本地运行时刻变化导致统计漂移。

### 1.3 数据库版本、表结构与字段格式

- SQLite：`user_version=2`，`schema_version=6`。
- `jobs.db` 表：`company`（2,354 行）、`job`（386,480 行）、`source_run`（142,906 行）、`job_event`（1,099,154 行）。
- `jd_text.db` 表/视图：`jd_body`、`jd_ref`（377,645 行）、`job_text` 视图。

`jobs.db` 关键字段：

| 表 | 字段 |
|---|---|
| `job` | `id TEXT PK`、`company_id INTEGER`、`source_id TEXT`、`source_job_id TEXT`、`url TEXT`、`title TEXT`、`category TEXT`、`subcategory TEXT`、`recruit_type TEXT`、`grad_year INTEGER`、`batch TEXT`、`cities TEXT`、`degree_min TEXT`、`department TEXT`、`first_seen TEXT`、`last_seen TEXT`、`closed_at TEXT`、`miss_count INTEGER`、`content_hash TEXT`、`apply_end TEXT`、`publish_at TEXT` |
| `company` | `id INTEGER PK`、`name TEXT` |
| `source_run` | `id INTEGER PK`、`source_id TEXT`、`ts TEXT`、`status TEXT`、`job_count INTEGER`、`duration_s REAL`、`error TEXT` |
| `job_event` | `id INTEGER PK`、`job_id TEXT`、`ts TEXT`、`type TEXT`、`diff TEXT` |

字段格式实测：

- `first_seen`、`last_seen`、`closed_at`、`source_run.ts`：UTC ISO-8601 文本，形如 `2026-12-30T01:47:00Z`；`last_seen` 全部符合该格式。
- `apply_end`、`publish_at`：`YYYY-MM-DD` 日期文本。
- `cities`：JSON 字符串数组（例如 `["北京", "上海"]`），全量均可被 JSON 解析；`cities_empty` 为 `[]` 或空串。
- `recruit_type`：仅 `social` / `campus` / `intern`。
- `miss_count`：整数，范围 `0..3`。
- `grad_year`：整数，范围 `2023..2028`。
- `degree_min`：中文学历文本（如 `本科`、`硕士`、`不限`）。
- `job.id`：`<source_id>:<source_job_id>` 复合主键。当前适配器 `row_to_job` 将官方返回的 `id` 直接写入统一 Job 的 `source_job_id`，因此统一模型里 `source_job_id` 仍带 `source_id:` 前缀，而实际上游 `source_id` 未作为独立 Job 字段保留。

## 二、数据质量统计

除特别注明外，本报告“全量”分母均为 `job` 表 **386,480** 条；“未关闭且未过期”分母为 **300,927** 条。

### 2.1 总体规模

| 指标 | 数值 | 说明 |
|---|---:|---|
| 岗位总数 | 386,480 | `job` 表行数 |
| 公司总数 | 2,354 | `company` 表行数；被 `job` 实际引用 2,352 家 |
| 来源总数 | 2,229 | `job.source_id` 去重数；官方 `source_catalog` 登记 2,271 个来源配置 |
| 未关闭且未过期岗位的来源数 | 2,180 | 仅未关闭且未过期子集去重 |
| 未关闭且未过期岗位的公司数 | 2,259 | 仅未关闭且未过期子集去重 |

### 2.2 关闭、过期与可用性

| 指标 | 数量 | 占全量比例 | 判定口径 |
|---|---:|---:|---|
| 已关闭 | 82,730 | 21.41% | `closed_at IS NOT NULL` |
| 已过期 | 2,823 | 0.73% | 未关闭且 `apply_end < '2026-12-30'` |
| 未关闭且未过期 | 300,927 | 77.86% | 上述两类之外 |
| 合计 | 386,480 | 100.00% | 互斥且覆盖全量 |

边界说明：`apply_end = 2026-12-30` 的岗位按本地规则“截止当天保留”仍算未过期；若改用运行日期 `2026-12-31` 计算，将有额外 716 条于 `2026-12-30` 截止的岗位变为过期，即过期约 3,539 条（0.92%）、未关闭未过期约 300,211 条（77.68%）。

按官方 `availability` 公式（锚定 `data_as_of`，48 小时过期阈值，官方 `source_catalog.enabled`）分解：

| `availability` | 全量 | 占全量 | 未关闭未过期 | 占未关闭未过期 |
|---|---:|---:|---:|---:|
| `observed_recently` | 276,279 | 71.49% | 276,279 | 91.81% |
| `unconfirmed_stale` | 13,544 | 3.50% | 13,544 | 4.50% |
| `unconfirmed_disabled` | 7,286 | 1.89% | 7,286 | 2.42% |
| `unconfirmed_not_seen` | 3,818 | 0.99% | 3,818 | 1.27% |
| `closed` | 82,730 | 21.41% | 0 | 0.00% |
| `expired` | 2,823 | 0.73% | 0 | 0.00% |

统一 Job 适配器映射后的 `status` 分布：

| `status` | 全量 | 占全量 | 未关闭未过期 | 占未关闭未过期 |
|---|---:|---:|---:|---:|
| `listed` | 293,641 | 75.98% | 293,641 | 97.58% |
| `closed` | 82,730 | 21.41% | 0 | 0.00% |
| `unknown` | 7,286 | 1.89% | 7,286 | 2.42% |
| `expired` | 2,823 | 0.73% | 0 | 0.00% |

要点：`listed` 不等于已验证在招，其中包含 `unconfirmed_stale` / `unconfirmed_not_seen`；`unconfirmed_disabled` 在适配器中映射为 `UNKNOWN`。

### 2.3 URL 质量与共享 URL

| 指标 | 数量/比例 | 分母 |
|---|---:|---|
| URL 为空 | 0 | 386,480 |
| URL 非法（按适配器 `_http_url` 口径） | 0 | 386,480 |
| HTTP | 0 | 386,480 |
| HTTPS | 386,480（100.00%） | 386,480 |
| 不重复非空 URL | 385,531 | — |
| 被 ≥2 个岗位共用的 URL 组数 | 789 | 385,531 个不重复 URL（0.20%） |
| 处于共用 URL 组内的岗位数 | 1,738 | 386,480（0.45%） |
| 含凭据或敏感 query 参数名的 URL | 0 | 386,480 |
| 通过 B 链接形状检查（HTTPS、默认端口、无凭据、主机名合法） | 386,480（100.00%） | 386,480 |

共用 URL 主要来源（按主机聚合，注意同一主机可能有多个共享 URL 组）：

| 主机 | 共享岗位数 | 共享 URL 组数 | 典型原因 |
|---|---:|---:|---|
| `k11pnjpvz1.jobs.feishu.cn` | 628 | 314 | 同一岗位被两个 `source_id` 别名重复采集（如 `genki-forest` 与 `k11pnjpvz1`） |
| `www.shixiseng.com` | 508 | 254 | 同一实习链接被不同 `shixiseng-*` 来源重复采集 |
| `vrfi1sk8a0.jobs.feishu.cn` | 376 | 188 | 同上，飞书租户别名重复 |
| `campus.163.com` | 81 | 1 | 项目列表 URL 被多个网易岗位共用 |
| `campus.game.163.com` | 38 | 1 | 项目列表 URL 被多个岗位共用 |
| `j8fq0c3gg7.jobs.feishu.cn` | 26 | 13 | 飞书重复 |
| `careers.arkread.com` | 22 | 1 | 招聘首页被多个岗位共用 |
| `tianzhulingshan.jobs.feishu.cn` | 16 | 8 | 飞书重复 |
| `www.ht-hvaton.cn` | 12 | 1 | 招聘落地页被多个岗位共用 |
| `join.fanruan.com` | 10 | 1 | 项目/训练营列表页被多个岗位共用 |

结论：0.45% 的岗位存在共用 URL，但不是单一“重复岗位”问题；其中相当一部分是**列表页/首页/项目页**被多岗位复用，另有 Feishu/实习僧的 `source_id` 别名重复。验证时不能把“同一 URL 返回页面标题不匹配”直接当成单个岗位关闭，也不能把列表页当作岗位详情页。

### 2.4 `recruit_type` 分布

| `recruit_type` | 数量 | 占全量 |
|---|---:|---:|
| `social` | 262,697 | 67.97% |
| `campus` | 93,753 | 24.26% |
| `intern` | 30,030 | 7.77% |

### 2.5 `last_seen` 时间窗口

参考时间 `data_as_of = 2026-12-30T01:47:00Z`，窗口按 `0 <= 距今天数 <= N` 计算，避免把未来时间算入。

| 窗口 | 全量岗位数 | 占全量 386,480 | 未关闭未过期岗位数 | 占未关闭未过期 300,927 |
|---|---:|---:|---:|---:|
| ≤ 1 天 | 279,988 | 72.45% | 276,964 | 92.04% |
| ≤ 3 天 | 281,652 | 72.88% | 278,434 | 92.53% |
| ≤ 7 天 | 284,307 | 73.56% | 278,706 | 92.62% |
| ≤ 15 天 | 292,632 | 75.72% | 279,823 | 92.99% |
| ≤ 30 天 | 313,470 | 81.11% | 282,410 | 93.85% |

说明：未关闭未过期岗位中 92.04% 在最近 1 天内被采集到，但快照整体只有约 71 天历史（`first_seen` 最早 `2026-10-20`），不能把 `last_seen` 当作岗位真实更新时间；它受采集频率与来源开关影响。

### 2.6 `miss_count` 分布

| `miss_count` | 岗位数 | 占全量 | 其中已关闭 | 该档关闭比例 |
|---:|---:|---:|---:|---:|
| 0 | 303,697 | 78.58% | 4,063 | 1.34% |
| 1 | 8,018 | 2.07% | 6,200 | 77.33% |
| 2 | 3,056 | 0.79% | 758 | 24.80% |
| 3 | 71,709 | 18.55% | 71,709 | 100.00% |

要点：`miss_count=3` 完全由已关闭岗位构成，属于归档/关闭沉淀桶；`miss_count=1` 中也有 77.33% 已关闭。`miss_count` 不能作为“仍有效”或“已关闭”的独立依据，验证仍应以结构化 `closed_at`、`apply_end` 与统一 `status` 为准。

### 2.7 字段缺失率

分母均为全量 386,480 条；空字符串与空 JSON 数组计为缺失。

| 字段/口径 | 缺失数 | 缺失率 |
|---|---:|---:|
| `url` 为空 | 0 | 0.00% |
| `apply_end` | 320,395 | 82.90% |
| `publish_at` | 41,009 | 10.61% |
| `grad_year` | 352,215 | 91.13% |
| `degree_min` | 111,694 | 28.90% |
| `department` | 321,030 | 83.07% |
| `batch` | 383,883 | 99.33% |
| `category` | 180,451 | 46.69% |
| `subcategory` | 181,282 | 46.91% |
| `cities` 为空数组/空串 | 31,648 | 8.19% |
| `closed_at` | 303,750 | 78.59%（未关闭岗位的预期缺失） |
| `first_seen` | 0 | 0.00% |
| `last_seen` | 0 | 0.00% |

补充：未关闭未过期岗位中 `apply_end` 有值 41,186 条（13.69%），缺失 259,741 条（86.31%）。说明 **绝大多数岗位没有明确截止日期**，不能因 `apply_end` 缺失就推断过期或有效。

### 2.8 统一 Job 模型实际可获得的验证字段

依据 `career/jobs/job_radar.py` 的 `row_to_job` 与 `career/jobs/models.py`：

| 统一 Job 字段 | Job Radar 可获得 | 来源/缺口 |
|---|---|---|
| `source` | 是 | 固定 `job_radar` |
| `source_job_id` | 是 | 官方 `row["id"]`，即 DB 复合 `job.id`（含 `source_id:` 前缀） |
| 实际上游 `source_id` | 仅间接 | 未单独保留，仅在 `source_job_id` 前缀中可拆出 |
| `title`、`company` | 是 | `job.title` / `company.name` |
| `cities`、`recruit_types`、`recruit_labels` | 是 | `cities` JSON / `recruit_type` |
| `description`、`requirements` | 有条件 | 来自 `jd_text.db` 的 `job_text` 视图；`jd_ref` 377,645 行，覆盖约 97.7% 岗位，本轮未分析正文 |
| `degree_min`、`grad_year`、`published_at` | 是 | `degree_min`、`grad_year`、`publish_at` |
| `deadline` | 是（稀疏） | `apply_end`；全量有值率 17.10%，未关闭未过期有值率 13.69% |
| `observed_at` | 是 | `last_seen`，全量有值 |
| `freshness` | 是（派生） | 由 `availability` 映射：`observed_recently→recent`，`unconfirmed_stale→stale`，`unconfirmed_not_seen→not_seen`，其余/未知为 `unknown` |
| `status` | 是（派生） | `closed_at` / `apply_end` / `availability` 映射为 `closed` / `expired` / `listed` / `unknown` |
| `source_url` | 是 | `url`（全部为合法 HTTPS） |
| `validity_note` | 否 | Job Radar 不提供 |
| `detail_url` | 否 | 适配器留空 |
| `apply_url` | 否 | 适配器留空 |
| `url_scope` | 否 | 官方 `jobradar` 注解有 `project_listing` / `source_notice`，但统一 Job 未携带，需要重新从 `source_id`/URL 派生 |

## 三、域名分析（未关闭且未过期岗位）

分母：未关闭且未过期 **300,927** 条；其中有可解析主机名 300,927 条，共 **1,627** 个不重复完整域名。

### 3.1 域名集中度与覆盖率

| 排名口径 | 岗位数 | 占 300,927 | 累计覆盖 |
|---|---:|---:|---:|
| TOP 5 | 92,611 | 30.78% | 30.78% |
| TOP 10 | 114,594 | 38.08% | 38.08% |
| TOP 20 | 141,698 | 47.09% | 47.09% |
| TOP 50 | 181,158 | 60.20% | 60.20% |

结论：单个最大主机 `wecruit.hotjob.cn` 覆盖 14.79%，TOP 20 覆盖 47.09%，但 TOP 50 也只有 60.20%；长尾主要来自北森（Beisen）按企业分配的 `*.zhiye.com` 租户子域名（1,335 个主机）。

### 3.2 完整域名 TOP 50

| 排名 | 完整域名 | 未关闭未过期岗位数 | 占比 | 累计占比 |
|---:|---|---:|---:|---:|
| 1 | `wecruit.hotjob.cn` | 44,497 | 14.79% | 14.79% |
| 2 | `5i5j.zhiye.com` | 29,042 | 9.65% | 24.44% |
| 3 | `laiyifen.zhiye.com` | 7,216 | 2.40% | 26.84% |
| 4 | `jobs.bytedance.com` | 6,319 | 2.10% | 28.94% |
| 5 | `chery1.zhiye.com` | 5,537 | 1.84% | 30.78% |
| 6 | `heytea.zhiye.com` | 5,177 | 1.72% | 32.50% |
| 7 | `yumccrewtas.zhiye.com` | 4,289 | 1.43% | 33.92% |
| 8 | `xdf.zhiye.com` | 4,282 | 1.42% | 35.34% |
| 9 | `zhaopin.xdf.cn` | 4,282 | 1.42% | 36.77% |
| 10 | `careersite.tupu360.com` | 3,953 | 1.31% | 38.08% |
| 11 | `asiacom.zhiye.com` | 3,679 | 1.22% | 39.30% |
| 12 | `zhaopin.meituan.com` | 3,317 | 1.10% | 40.41% |
| 13 | `starbucks.zhiye.com` | 3,231 | 1.07% | 41.48% |
| 14 | `www.shixiseng.com` | 2,921 | 0.97% | 42.45% |
| 15 | `ccccltd.zhiye.com` | 2,738 | 0.91% | 43.36% |
| 16 | `cxmt.zhiye.com` | 2,279 | 0.76% | 44.12% |
| 17 | `picc.zhiye.com` | 2,274 | 0.76% | 44.87% |
| 18 | `picc1.zhiye.com` | 2,274 | 0.76% | 45.63% |
| 19 | `kunlunxin.zhiye.com` | 2,215 | 0.74% | 46.36% |
| 20 | `dreame.zhiye.com` | 2,176 | 0.72% | 47.09% |
| 21 | `hilton.zhiye.com` | 2,039 | 0.68% | 47.76% |
| 22 | `careers.tencent.com` | 1,989 | 0.66% | 48.43% |
| 23 | `zhaopin.gwm.cn` | 1,856 | 0.62% | 49.04% |
| 24 | `genomics.zhiye.com` | 1,849 | 0.61% | 49.66% |
| 25 | `norincogroupzhaopin.zhiye.com` | 1,801 | 0.60% | 50.26% |
| 26 | `jobtaikang.zhiye.com` | 1,758 | 0.58% | 50.84% |
| 27 | `faw-zhaopin.hotjob.cn` | 1,732 | 0.58% | 51.42% |
| 28 | `dzwy.zhiye.com` | 1,554 | 0.52% | 51.93% |
| 29 | `cnnc.zhiye.com` | 1,478 | 0.49% | 52.42% |
| 30 | `yuhongzp.zhiye.com` | 1,441 | 0.48% | 52.90% |
| 31 | `cntaiping.zhiye.com` | 1,357 | 0.45% | 53.35% |
| 32 | `cntp.zhiye.com` | 1,357 | 0.45% | 53.80% |
| 33 | `capitaland.zhiye.com` | 1,267 | 0.42% | 54.22% |
| 34 | `genertec.zhiye.com` | 1,243 | 0.41% | 54.64% |
| 35 | `innoventbio.zhiye.com` | 1,231 | 0.41% | 55.05% |
| 36 | `campus.zhiye.com` | 1,216 | 0.40% | 55.45% |
| 37 | `sunwodacampus.zhiye.com` | 1,152 | 0.38% | 55.83% |
| 38 | `cyys.zhiye.com` | 1,140 | 0.38% | 56.21% |
| 39 | `koithe.zhiye.com` | 1,103 | 0.37% | 56.58% |
| 40 | `cttq.zhiye.com` | 1,072 | 0.36% | 56.94% |
| 41 | `campus-talent.alibaba.com` | 1,052 | 0.35% | 57.28% |
| 42 | `mainto.zhiye.com` | 1,037 | 0.34% | 57.63% |
| 43 | `leapmotor1.zhiye.com` | 1,036 | 0.34% | 57.97% |
| 44 | `jobs.sanofi.cn` | 1,008 | 0.34% | 58.31% |
| 45 | `hspharm.zhiye.com` | 1,006 | 0.33% | 58.64% |
| 46 | `uniqlo.zhiye.com` | 966 | 0.32% | 58.96% |
| 47 | `sinochem.hotjob.cn` | 947 | 0.31% | 59.28% |
| 48 | `chinalife.zhiye.com` | 944 | 0.31% | 59.59% |
| 49 | `gotion.zhiye.com` | 925 | 0.31% | 59.90% |
| 50 | `transsion.zhiye.com` | 904 | 0.30% | 60.20% |

完整机器可读数据：`domain_coverage_top50.csv`（临时目录）。

### 3.3 `source_id` 与域名关系

- 未关闭未过期岗位涉及 2,180 个 `source_id`；其中 2,179 个来源仅对应 1 个域名，1 个来源对应多域名：`tencent` 同时使用 `careers.tencent.com` 与 `tencent.wd1.myworkdayjobs.com`（岗位数 2,325）。
- 一个来源通常绑定一个企业域名，但一个域名可能被多个来源共用，尤其是平台型来源和高校就业网：
  - `wecruit.hotjob.cn`：44,497 个岗位、269 个 `source_id`、268 家企业共用同一精确主机。
  - `www.shixiseng.com`：2,921 个岗位、95 个 `source_id`、95 家企业共用。
  - `careersite.tupu360.com`：3,953 个岗位、31 个 `source_id`、31 家企业共用。
  - 高校就业网：如 `career.nankai.edu.cn` 30 个来源/30 家企业、`jobs.tiangong.edu.cn` 30 个来源、`career.hebut.edu.cn` 28 个来源，均为公告/就业网域名。
- `source_id` 不一定等于“一家公司”：`jsonportal-cec` 一个来源覆盖 128 家企业（`campus.cec.com.cn`），`tencent` 一个来源覆盖 2 个域名。
- 6 个 `source_id` 不在官方 `source_catalog` 中（1,208 个未关闭未过期岗位，0.40%），但通过域名后缀仍可识别为北森/飞书等平台，例如 `changanqiche.zhiye.com`、`k11pnjpvz1.jobs.feishu.cn`；分析脚本保留 `unknown` 兜底，不臆测未登记来源的语义。

TOP 来源（未关闭未过期岗位数前 12）：

| `source_id` | 岗位数 | 域名 | 适配器 |
|---|---:|---|---|
| `beisen-5i5j` | 29,042 | `5i5j.zhiye.com` | `beisen` |
| `beisen-laiyifen` | 7,216 | `laiyifen.zhiye.com` | `beisen` |
| `bytedance` | 6,319 | `jobs.bytedance.com` | `bytedance` |
| `beisen-chery1` | 5,537 | `chery1.zhiye.com` | `beisen` |
| `beisen-heytea` | 5,177 | `heytea.zhiye.com` | `beisen` |
| `beisen-yumccrewtas` | 4,289 | `yumccrewtas.zhiye.com` | `beisen` |
| `beisen-xdf` | 4,282 | `xdf.zhiye.com` | `beisen` |
| `beisen-xdfqt` | 4,282 | `zhaopin.xdf.cn` | `beisen` |
| `beisen-asiacom` | 3,679 | `asiacom.zhiye.com` | `beisen` |
| `meituan` | 3,317 | `zhaopin.meituan.com` | `meituan` |
| `beisen-starbucks` | 3,231 | `starbucks.zhiye.com` | `beisen` |
| `beisen-ccccltd` | 2,738 | `ccccltd.zhiye.com` | `beisen` |

### 3.4 招聘平台与共享招聘系统

分类依据严格来自官方 `jobradar.source_catalog` 的 `adapter` / `record_kind` 与明确域名后缀，未命中的标为 `unknown`；不把“大易云 hotjob”误标为北森（官方包中 `hotjob` 对应大易云，`beisen` 对应北森）。

| 平台/系统 | 岗位数 | 占未关闭未过期 | 来源数 | 不同企业数 | 域名数 | 判定依据 |
|---|---:|---:|---:|---:|---:|---|
| 北森（Beisen） | 210,113 | 69.82% | 1,337 | 1,312 | 1,335 | `adapter=beisen/beisen_legacy` 或 `*.zhiye.com` |
| 大易云 hotjob（Dayee Cloud） | 53,529 | 17.79% | 308 | 307 | 34 | `adapter=hotjob/hotjob_legacy` 或 `*.hotjob.cn` |
| 飞书招聘（Feishu ATS） | 9,710 | 3.23% | 144 | 140 | 140 | `adapter=feishu_atsx` 或 `*.jobs.feishu.cn` |
| tupu360 招聘系统 | 3,987 | 1.32% | 32 | 32 | 2 | `adapter=tupu360` |
| Workday | 2,983 | 0.99% | 40 | 40 | 38 | `adapter=workday` 或 `*.myworkdayjobs.com` |
| 实习僧 Shixiseng（聚合） | 2,921 | 0.97% | 95 | 95 | 1 | `adapter=shixiseng` 或 `www.shixiseng.com` |
| 高校就业网/招聘公告（campus/jysd） | 291 | 0.10% | 143 | 141 | 10 | `adapter=campus/jysd` 或 `record_kind=recruitment_notice` |
| 云就业 bysjy | 168 | 0.06% | 63 | 63 | 48 | `adapter=yunjiuye` 或 `*.bysjy.com.cn` |
| 来源专属适配器（其它） | 其余 | — | 1~128 | 1~128 | 1~2 | 官方不同 adapter（如 bytedance、tencent、meituan、alibaba、radancy、jsonportal 等） |

疑似系统专项统计：

- **飞书**：9,710 个岗位（3.23%），144 个 `source_id`、140 家企业、140 个租户子域名；典型域名为 `anker-in.jobs.feishu.cn`、`li.jobs.feishu.cn`。
- **北森**：210,113 个岗位（69.82%），1,337 个 `source_id`、1,312 家企业、1,335 个主机；包含 112 个 `beisen_legacy` 来源，以及 6 个未登记但命中 `*.zhiye.com` 的来源。
- **Moka**：**0 个岗位、0 个域名、0 个 source**；当前快照中未发现 `moka` / `mokahr` 域名或 `moka` adapter 来源，不能确认存在，不把其它系统猜测为 Moka。
- **大易云 hotjob**：53,529 个岗位（17.79%），308 个来源、307 家企业、34 个主机；其中 `wecruit.hotjob.cn` 单主机服务 268 家企业，是最强的共享招聘系统证据。
- **Workday**：2,983 个岗位，40 个来源、40 家企业、38 个主机，各企业独立租户子域但同一套系统。
- **tupu360**：3,987 个岗位，32 个来源、32 家企业，31 家企业集中在 `careersite.tupu360.com`。

结论：**存在大量不同企业共用同一招聘系统**。北森服务 1,312 家企业、大易云 307 家、飞书 140 家、实习僧 95 家、Workday 40 家、tupu360 32 家；且共享不仅发生在平台统一域名（`wecruit.hotjob.cn`、`careersite.tupu360.com`、`www.shixiseng.com`），也发生在同一平台的不同租户子域名（`*.zhiye.com`、`*.jobs.feishu.cn`、`*.myworkdayjobs.com`）。

### 3.5 URL 路径结构与类型

先按官方 `url_scope` 规则（与 `jobradar.core.queries._annotate_url` 一致）：

| 官方 `url_scope` | 数量 | 占未关闭未过期 |
|---|---:|---:|
| `unknown` | 299,702 | 99.59% |
| `project_listing` | 934 | 0.31% |
| `source_notice` | 291 | 0.10% |

在官方范围之上补充路径/查询参数结构启发式（含 hash 路由、Workday/Radancy/Beisen legacy 等模式），无法识别时保持 `unknown`：

| 启发式类型 | 数量 | 占未关闭未过期 | 判定依据示例 |
|---|---:|---:|---|
| `detail_like` | 299,645 | 99.57% | 路径含 `detail`/`jobdesc`/`posDetail`/`job_show`、Workday `/job/<地点>/<slug>`、职位 ID 路径段、强 detail 查询键（`jobAdId`/`postId`/`positionId`/`jobId` 等）、`/工作/.../<数字>/<数字>` |
| `project_listing` | 934 | 0.31% | 官方 `url_scope=project_listing`（网易 `campus.163.com/app/job/position?id=...`、CEC `campus.cec.com.cn/position/...`） |
| `notice_like` | 291 | 0.10% | 官方 `source_notice`（高校就业网/招聘公告 `record_kind=recruitment_notice`） |
| `homepage_like` | 43 | 0.01% | 根路径、`/index`、`/join-us/` 等 |
| `listing_like` | 14 | <0.01% | `/trainee` 等少量列表/项目页 |
| `unknown` | 0 | 0.00% | 规则未命中时保留 `unknown`；本快照启发式规则全部覆盖 |

各平台 URL 类型（主要平台均以详情型为主，但项目列表/公告存在明确例外）：

- 北森 210,113 条全部 `detail_like`（含 legacy `/job_show/{id}` 已纳入规则）；
- 大易云 53,529 条全部 `detail_like`；
- 飞书 9,710 条全部 `detail_like`；
- Workday 2,979 条 `detail_like`、4 条 `listing_like`；
- 网易项目列表 934 条单独标记为 `project_listing`；
- 高校就业网公告 291 条单独标记为 `notice_like`。

注意：启发式 `detail_like` 只表示 URL 结构像详情页，不等于页面一定可读或一定包含岗位标题；JS 动态壳、登录墙、验证码等仍需真实探测验证。

## 四、真实测试样本

随机种子 `20261230`，脚本固定排序与抽样规则；样本仅写入本地临时目录，不提交仓库。样本中 200 条 `source_job_id` 全部唯一；所有 URL 均通过“HTTPS + 默认端口 + 无凭据 + 无敏感 query 参数名 + 合法主机名”检查。

### 4.1 分层样本（200 条）

| 分层 | 条数 | 抽样范围与规则 | 与其它层重复 |
|---|---:|---|---|
| `main_domain` 主要域名 | 100 | 未关闭未过期、URL 安全、完整域名在 TOP 20；TOP 20 每域至少 2 条，其余按该域岗位数比例分配（最大余数法） | 0 |
| `long_tail_domain` 长尾域名 | 30 | 未关闭未过期、完整域名在 TOP 50 之外，优先 30 个不同长尾域名各 1 条 | 0 |
| `recent_1d` 最近采集 | 20 | 未关闭未过期且距 `data_as_of` ≤ 1 天 | 0 |
| `stale_or_missing` 长期未更新/连续缺失 | 20 | 10 条未关闭未过期且 `miss_count >= 2`；10 条未关闭未过期且 `last_seen` 距 `data_as_of` ≥ 30 天 | 0 |
| `historical_closed_or_expired` 历史关闭或过期 | 20 | 10 条 `closed_at` 非空；10 条未关闭且 `apply_end < 2026-12-30` | 0 |
| `shared_or_no_url` 特殊岗位 | 10 | 5 个共享 URL 组 × 每组 2 条（覆盖项目列表、招聘首页/落地页、训练营列表等）；当前快照 URL 为空岗位为 0，因此无“无链接”样本，无补位 | 0（与其它层不重复） |

合计：**200** 条唯一岗位，覆盖 **85** 个域名、**195** 个唯一 URL（特殊层 5 组共享 URL 使 10 条岗位共享 5 个 URL）。

样本可观测分布（按 `data_as_of` 计算的 `status`）：

| `status` | 数量 |
|---|---:|
| `listed` | 172 |
| `closed` | 10 |
| `expired` | 10 |
| `unknown` | 8 |

URL 类型分布：`detail_like` 184、`project_listing` 10、`homepage_like` 4、`listing_like` 2。

字段（JSON 为 `samples` 数组对象；CSV 为平铺表头）：

- B 必要字段：`source`、`source_job_id`、`title`、`company`、`source_url`、`status`、`deadline`、`observed_at`、`domain`（所属域名）。
- 字段语义：`source="job_radar"`；`source_job_id` 使用当前适配器语义的 DB `job.id`（`source_id:source_job_id`）；`status` 按适配器 `row_to_job` 映射；`deadline` 来自 `apply_end`（`YYYY-MM-DD` 或 `null`）；`observed_at` 来自 `last_seen`（UTC ISO-8601）；`domain` 为小写完整主机名。
- 辅助字段：`identity`、`source_id`、`cities`、`recruit_type`、`freshness`、`availability`、`miss_count`、`closed_at`、`url_scope`、`url_type`、`platform`、`stratum`、`domain_rank`、`selection_reason`、`shared_url_group_size`。

样本绝对路径：

- 分层 200 条 JSON：`D:\desktop\zht\development\agent\CareerFlow\.runtime\job-data-analysis\job_radar_samples_200.json`
- 分层 200 条 CSV：`D:\desktop\zht\development\agent\CareerFlow\.runtime\job-data-analysis\job_radar_samples_200.csv`

### 4.2 业务专项样本（Java 后端实习 / 成都 / 重庆）

筛选未关闭未过期、URL 安全、标题包含 `Java`/`后端`/`服务端`（不区分大小写）且 `cities` 包含成都或重庆的岗位：

| 子组 | 可用数 | 选取数 | 口径 |
|---|---:|---:|---|
| `business_exact_intern` | 24 | 24 | 标题命中 Java/后端/服务端，且 `recruit_type=intern` 或标题含“实习”，城市含成都/重庆 |
| `business_related` | 112 | 26 | 标题命中 Java/后端/服务端，城市含成都/重庆，但非实习类（补充 Java 检索覆盖） |
| 合计 | — | 50 | 全部为 `listed`、`detail_like`、50 个唯一 URL；覆盖 19 个域名 |

说明：当前快照中“标题含 Java + 实习 + 成都/重庆”的精确交集为 0，因此精确组主要由“后端 + 实习 + 成都/重庆”构成（24 条中 22 条含成都、2 条含重庆）；相关候选中标题含 Java 的有 41 条（均非实习），本次 `business_related` 抽取 26 条，其中 8 条标题含 Java，其余覆盖后端/服务端，便于 B 验证 Java 相关检索与页面标题匹配。

样本绝对路径：

- 业务样本 JSON：`D:\desktop\zht\development\agent\CareerFlow\.runtime\job-data-analysis\job_radar_business_java_cd_cq.json`
- 业务样本 CSV：`D:\desktop\zht\development\agent\CareerFlow\.runtime\job-data-analysis\job_radar_business_java_cd_cq.csv`

### 4.3 其他输出文件（本地临时目录）

- 统计汇总 JSON：`job_radar_analysis_summary.json`
- 域名覆盖率 TOP50 CSV：`domain_coverage_top50.csv`
- 推荐精确主机清单 JSON/TXT：`recommended_probe_hosts.json`、`recommended_probe_hosts.txt`
- 目录：`D:\desktop\zht\development\agent\CareerFlow\.runtime\job-data-analysis\`

## 五、推荐优先验证的精确域名清单

当前 `career/jobs/link_probe.py` 的 `OFFERPILOT_JOB_HOSTS` 是**精确主机名匹配，不支持通配符**（空值拒绝外网请求）。下面按未关闭未过期岗位数给出精确主机建议；完整 50 个在 `recommended_probe_hosts.txt`。

- **P1（TOP 10，累计覆盖 38.08%）**：
  `wecruit.hotjob.cn, 5i5j.zhiye.com, laiyifen.zhiye.com, jobs.bytedance.com, chery1.zhiye.com, heytea.zhiye.com, yumccrewtas.zhiye.com, xdf.zhiye.com, zhaopin.xdf.cn, careersite.tupu360.com`
- **P2（TOP 11–20，累计覆盖 47.09%）**：
  `asiacom.zhiye.com, zhaopin.meituan.com, starbucks.zhiye.com, www.shixiseng.com, ccccltd.zhiye.com, cxmt.zhiye.com, picc.zhiye.com, picc1.zhiye.com, kunlunxin.zhiye.com, dreame.zhiye.com`
- **P3（TOP 21–50，累计覆盖 60.20%）**：见 `recommended_probe_hosts.txt` 剩余 30 个精确主机，或 `domain_coverage_top50.csv` 第 21–50 行。

完整 TOP 50 精确主机（可直接拆分配置为逗号分隔环境变量）：

```text
wecruit.hotjob.cn,5i5j.zhiye.com,laiyifen.zhiye.com,jobs.bytedance.com,chery1.zhiye.com,heytea.zhiye.com,yumccrewtas.zhiye.com,xdf.zhiye.com,zhaopin.xdf.cn,careersite.tupu360.com,asiacom.zhiye.com,zhaopin.meituan.com,starbucks.zhiye.com,www.shixiseng.com,ccccltd.zhiye.com,cxmt.zhiye.com,picc.zhiye.com,picc1.zhiye.com,kunlunxin.zhiye.com,dreame.zhiye.com,hilton.zhiye.com,careers.tencent.com,zhaopin.gwm.cn,genomics.zhiye.com,norincogroupzhaopin.zhiye.com,jobtaikang.zhiye.com,faw-zhaopin.hotjob.cn,dzwy.zhiye.com,cnnc.zhiye.com,yuhongzp.zhiye.com,cntaiping.zhiye.com,cntp.zhiye.com,capitaland.zhiye.com,genertec.zhiye.com,innoventbio.zhiye.com,campus.zhiye.com,sunwodacampus.zhiye.com,cyys.zhiye.com,koithe.zhiye.com,cttq.zhiye.com,campus-talent.alibaba.com,mainto.zhiye.com,leapmotor1.zhiye.com,jobs.sanofi.cn,hspharm.zhiye.com,uniqlo.zhiye.com,sinochem.hotjob.cn,chinalife.zhiye.com,gotion.zhiye.com,transsion.zhiye.com
```

补充建议：若使用本报告的分层样本做 online 联调，样本还包含 `campus.163.com`、`campus.game.163.com`、`careers.arkread.com`、`www.ht-hvaton.cn`、`join.fanruan.com`、`k11pnjpvz1.jobs.feishu.cn` 等主机；它们不在 TOP 50 清单内，只有显式加入 `OFFERPILOT_JOB_HOSTS` 才会真正发请求，否则 B 会按设计返回 `unknown/unchecked/skipped`，可用于验证拒绝/未执行逻辑。

## 六、验证方案技术建议

1. **保持 A 的本地规则边界，不把采集信号当验证结论。**
   - 已关闭 82,730（21.41%）与已过期 2,823（0.73%）应直接排除，合计 22.14%；剩余 300,927（77.86%）继续匹配。
   - `listed` 中包含 `unconfirmed_stale` 13,544、`unconfirmed_not_seen` 3,818、`unconfirmed_disabled` 7,286；`miss_count=3` 100% 已关闭、`miss_count=1` 77% 已关闭，因此既不能用 `miss_count` 判失效，也不能用 `listed`/`last_seen` 近期判在招。
   - `apply_end` 全量有值率仅 17.10%（未关闭未过期仅 13.69%），缺失绝对不能推断过期；截止当天保留规则与生产一致。

2. **只对详情页结构使用“停招/404 关闭结论”，列表/公告/首页应降级。**
   - 官方 `url_scope` 标记出 934 条项目列表（网易/CEC）与 291 条招聘公告（高校就业网）；启发式另识别 43 条首页、14 条列表页。这些 URL 共用标题或页面文案不代表单个岗位停招。
   - 当前统一 Job 未携带 `url_scope`，建议后续在适配器保留或在 A/B 探测前依据 `source_id` + URL 规则过滤/标记；在改动前，至少不要把项目列表中的“标题不匹配”当作关闭。
   - 本报告分层样本的 `shared_or_no_url` 层专门包含项目列表、首页/落地页各共享 URL 组，便于验证 B 不会因共用页面误判。

3. **共享 URL 去重与身份映射。**
   - B 已按完全相同 URL 合并网络读取并按每个岗位身份独立判断页面归属，这一设计应保留；需要回归测试 5 组共享 URL 样本（每组 2 条不同标题/身份），确保结果按身份返回且不把列表页内容套给同组所有岗位。
   - 飞书、实习僧的共享 URL 多来自 `source_id` 别名重复采集（同一来源岗位两个 `source_id` 前缀）；A/B 应保持 `source_job_id` 复合 ID 语义，不按标题/URL 合并身份。

4. **精确主机白名单的覆盖天花板与后续演进。**
   - 精确主机 TOP 10 覆盖 38.08%、TOP 20 覆盖 47.09%、TOP 50 仅 60.20%；北森单一平台就有 1,335 个租户主机（占未关闭未过期 69.82%），靠穷举精确主机无法覆盖长尾。
   - 短期建议：按 `recommended_probe_hosts.txt` 的 P1→P2→P3 分批配置，并先验收热门前 10/20 主机的命中、预算与拒答行为；用样本中显式加入的主机验证 allowed/skipped 双路径。
   - 中期建议（需另立任务评审）：为白名单增加受控的“后缀规则”或平台租户清单（如 `.zhiye.com`、`.jobs.feishu.cn`、`.hotjob.cn`、`.myworkdayjobs.com`），同时保留现有 `_valid_hostname`、公网 IP 解析校验与拒绝重定向等安全边界；不要直接放开任意子域。

5. **批处理吞吐与同域并发。**
   - 当前 A 按输入顺序取最多 6 个合格岗位，B `MAX_BATCH=6`、`MAX_PER_HOST=1`、总预算 2 秒；单主机 `wecruit.hotjob.cn` 占 14.79%、`5i5j.zhiye.com` 占 9.65%，搜索结果排序可能让一批 6 个目标集中在同一主机，受同域并发 1 限制，2 秒预算内完成数会偏低。
   - 建议验收时统计不同主机组合与同主机组合的完成率；如需优化，优先在候选选择层做主机多样性排序或调整同域并发/预算（需压测后评估对外部站点的影响），不要只提高预算掩盖排队。

6. **快照时效与冷却策略。**
   - 快照 `data_as_of=2026-12-30T01:47:00Z`，本次分析按上海日期 `2026-12-30` 判过期；运行日 `2026-12-31` 会额外让 716 条于 12-30 截止的岗位转为过期，`unconfirmed_stale` 也会随 48 小时源失败阈值移动。
   - 验证结果如要缓存/复用，建议记录所用 `data_as_of`、`today` 与样本快照版本；跨日复跑或更新快照后需重新计算本地状态，不能把旧 `probe_error`/`skipped` 永久当成关闭。

7. **测试与真实探测边界。**
   - 本轮未发起任何外网请求，无法确认各主机实际返回 200/登录墙/验证码/动态壳的比例；建议下一轮先在小规模允许主机采样上记录 `unverified`/`restricted`/`probe_error` 分布，再决定扩大主机白名单。
   - 样本中公开岗位 URL 均无凭据与敏感参数；但真实联调日志仍应遵守 B 现有规则，不输出带 query 的完整链接、网页正文或异常堆栈。

## 七、限制与后续

- 本报告全部统计基于当前活动快照 `b10bdd860b434109984b0ad8868e2401`，数据截止 `2026-12-30T01:47:00Z`；不作为永久结论，快照更新后应重跑脚本。
- URL 类型中的 `detail_like` 等为结构启发式，不等于页面内容已验证；官方 `url_scope` 是更保守的范围标注，但只覆盖少量来源。
- 未分析 `jd_text.db` 正文内容质量（仅确认存在 `jd_body` / `jd_ref` / `job_text`，`jd_ref` 377,645 行），也未进行任何真实 HTTP 探测。
- 本轮仅新增独立分析脚本与本分析文档，未修改 A/B/C 上轮生产代码，未改动数据库，未合并 `main`，未推送远端。
