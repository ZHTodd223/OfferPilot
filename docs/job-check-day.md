# 岗位招聘状态检测（单日交付）

本次交付打通 AI 助手的 `search_jobs` → `match_jobs` → `explain_job_match`，只排除明确关闭或已过期的岗位；不修改岗位原文、岗位身份、授权、数据库结构或历史会话数据。

## 开关与域名配置

| 环境变量 | 取值 | 说明 |
|---|---|---|
| `OFFERPILOT_JOB_CHECK` | `off` / `local`（默认） / `online` | `off` 走原有逻辑；`local` 只读来源状态与截止日期；`online` 才允许对白名单域名做网页探测；其他非法值统一回落 `local` |
| `OFFERPILOT_JOB_HOSTS` | 英文逗号分隔的精确主机名，如 `www.example.com,jobs.example.org` | 仅 `online` 模式的外部网页探测使用；空值拒绝任何外部请求 |

注意：`OFFERPILOT_JOB_HOSTS` 为精确主机名匹配，不写协议、路径或通配符。

## 工具行为

- `search_jobs`：始终不发额外网络请求；启用后用本地结论在 `summary` / `message` 提示状态，不覆盖来源 `status`，不把 `detail_url` 改成投递入口，不输出未清洗的网页原文。
- `match_jobs`：在身份、简历、授权、交接快照校验完成后、调用匹配器前调用一次 `assess_jobs`（复用同一次 `as_of` 参照日，按 `identity` 对齐结果）。
  - 只排除 `closed` / `expired`；保留 `suspect` / `unknown`，并按原顺序送入匹配器。
  - `missing_identities` 仍只表示“当前会话查无此岗”；被排除岗位单独列在 `skipped_jobs`，数量为 `skipped_count`，与 `requested_count`、`matched_count` 对齐。
  - 跳过项不计入 `hard_fail_count`；全部被排除时不调用空列表匹配器、不调用模型，返回明确的空结果。
- `explain_job_match`：保留原有会话、授权与交接快照校验；在真正调用解释服务前核实选定岗位。明确关闭或过期时说明原因并停止调用；缺少来源链接或状态未核实（`suspect` / `unknown`）时仍可分析，并提示“在招情况待核实”，不触发额外模型请求。
- 依赖模块意外不可用或抛错时保留原业务，并在结果中明确提示“本次未核实”，不伪造已验证状态。

招聘状态检测不会把 `hard_pass=True` 变成“确认在招”；硬条件通过仍只表示未发现明确不符合的硬条件。

## 可重复演示

仓库统一使用 unittest。A、B 尚未合并时，C 侧离线替身测试可独立运行：

```powershell
uv run python -m unittest tests.test_day_job_agent -v
```

其中 `DayJobAcceptanceWithFakeTests` 固定 `today=2026-12-30` 演示共同样例：`local` 有 5 条进入匹配器，`online` 模拟结果有 4 条，J3 不进入解释服务。

A、B 合并到集成分支后，必须再运行真实调用 A、B（只替换 HTTP 传输与必要外部服务）的联调测试：

```powershell
uv run python -m unittest tests.test_day_job_integration -v
```

演示样例 J1~J7 的网址均为合成示例域名（`*.example.invalid`），仅由测试内 HTTP 替身响应，不会访问真实网站，也不代表已实测站点。

手工在应用中演示：

```powershell
$env:OFFERPILOT_JOB_CHECK = "local"
# 启动应用，在助手对话中先 search_jobs 再 match_jobs
$env:OFFERPILOT_JOB_CHECK = "online"
$env:OFFERPILOT_JOB_HOSTS = "允许探测的主机名"
# 重新运行同一会话/流程，查看 summary/message 中的状态与“本次未核实”提示
```

## 回退到 off

```powershell
$env:OFFERPILOT_JOB_CHECK = "off"
```

重启应用即可恢复原有岗位搜索、匹配与解释行为。无需删除任何数据、无需数据库迁移；已查询岗位、会话历史与交接快照均保留，不会被修改或从历史会话中删除。

## 已知边界

- `local` 不联网，只依据来源状态与截止日期，不能确认岗位仍在招。
- `online` 仅对存在 `source_url` 且未被本地排除的 Job Radar 岗位做网页探测；OfferDao、手动导入等来源只做本地判断。
- HTTP 404 只说明链接异常，不能单凭它推断停招；此类岗位记为 `suspect` 并保留。
- 不实现全库扫描、自动跨页补位、数据库迁移、LLM 判定或后台调度。
