# 岗位招聘状态检测（最终集成）

本功能贯穿 Agent 的 `search_jobs` → `match_jobs` → `explain_job_match`、Web 岗位探索的搜索 / 批量匹配 / 收藏，以及岗位详情中的用户主动浏览器深度验证。所有检测只读公开页面或公开接口，不自动投递、不点击申请、不处理验证码，不修改岗位身份、原始快照、收藏、投递、授权或历史会话数据。

## 1. 开关与配置

> 以下变量从后端进程环境读取（PowerShell 用 `$env:NAME = "..."`，bash 用 `export NAME=...`），不从设置页或 `.env` 读取。修改后需重启后端。

| 环境变量 | 取值 / 默认 | 说明 |
| --- | --- | --- |
| `OFFERPILOT_JOB_CHECK` | `off` / `local`（默认）/ `online` | `off` 恢复原有岗位逻辑；`local` 只按来源状态和截止日期判断；`online` 才允许联网验证。非法值回落 `local` |
| `OFFERPILOT_JOB_HOSTS` | 空 | 逗号分隔的精确主机名。精确匹配，不支持协议、路径、通配符、IP 或 localhost |
| `OFFERPILOT_JOB_HOSTS_FILE` | 空 | 每行一个精确主机名，支持 `#` 注释；相对路径按项目根目录解析。仓库提供 `configs/job_hosts.txt`（真实快照未关闭未过期岗位 TOP 50 精确主机），需显式设置才会生效 |
| `OFFERPILOT_JOB_PLATFORM_ENABLED` | 关闭 | 启用北森（`zhiye.com` 及白标形态）与 Hotjob 新版门户适配器；默认关闭 |
| `OFFERPILOT_JOB_BROWSER_ENABLED` | 关闭 | 启用岗位详情中的浏览器深度验证按钮能力；默认关闭；仅在 `online` 下有效 |
| `OFFERPILOT_BROWSER_EXECUTABLE` | 空 | 可选：指定本机 Edge / Chromium 可执行文件；否则自动查找本机 Edge / Chromium，最后才尝试 Playwright 自带 Chromium |

`configs/job_hosts.txt` 不自动加载，也不会因为 URL 出现在 Job Radar 数据库中就自动信任。完整快照共 1,627 个主机、TOP 50 覆盖约 60.2% 候选岗位；其余主机保持不联网的 `unverified`。按需从文件中删减或分批启用即可。

## 2. 统一调度顺序

`career/jobs/availability.py:assess_jobs` 返回固定短码 `{state, link, reason}`，沿用既有公共接口：

1. 本地状态判断：来源 `closed` 或明确早于 `today` 的截止日期优先排除；截止日当天仍保留。
2. 数据来源判断：只有未排除、带 `source_url` 的 `job_radar` 岗位进入联网；OfferDao、手动导入保持独立策略，无 URL 不当成关闭。
3. 缓存查询：`online` 模式下只读进程内 TTL/LRU 缓存；不同检测方法使用不同缓存键。明确结论（`closed` / `open` / `suspect`）可跨已启用的探测方法复用；弱提示不会阻断其他方法。
4. 平台优先：`OFFERPILOT_JOB_PLATFORM_ENABLED` 开启时，北森 / Hotjob 且链接与主机合格者调用平台适配器；其他岗位回落通用 HTTP。
5. 通用 HTTP：静态受控 GET，使用同一份精确域名白名单、HTTPS 默认端口、固定公网 IP、禁止重定向 / 环境代理 / Cookie、512 KiB 上限。
6. 浏览器深度验证：仅当用户明确点击、`OFFERPILOT_JOB_CHECK=online` 且 `OFFERPILOT_JOB_BROWSER_ENABLED` 开启时执行；不进入普通同步匹配或 Agent 自动流程。
7. 保存验证结果：成功结论按 TTL 写入缓存；仍在有效期内的强证据不会被后续弱结果覆盖；`skipped` 不缓存。
8. 返回统一结果：仅本批合法身份生效；异常只记录类别，不泄露 URL / 页面正文 / 堆栈。

普通批量最多 6 个岗位；平台与静态探测并发执行并共享同一个 2 秒截止时间（后续组只拿剩余预算，不会串联多个 2 秒）。显式浏览器使用独立 8 秒预算。

## 3. 结果语义

| state | link / reason | 含义 |
| --- | --- | --- |
| `closed` | `reachable` / `page_closed`，或 `source_closed` | 平台业务字段或页面明确停招；`closed/expired` 才排除匹配 |
| `expired` | `deadline_passed` | 来源过期或明确早于参照日的截止日期 |
| `open` | `reachable` / `source_open` | 仅平台接口明确返回开放且目标岗位 ID 与业务字段可靠时出现；前端显示“来源显示在招”，不等于确认可投递 |
| `suspect` | `broken` / `http_404` 或 `http_410` | 仅链接异常，保留匹配资格，不推断企业停招 |
| `unknown` | `no_url`、`unverified`、`restricted`、`probe_error`、`skipped` | 未核实或本次未执行，保留匹配资格 |

HTTP 200 不等于在招；北森 `Data.Status=1` 仅在响应 `Id` / `JobAdId` 明确匹配目标岗位时返回 `open/source_open`，缺少或冲突的身份不会产生开放结论。北森旧版 HTML 开放页与 Hotjob 缺少目标 `postId` 的响应仍保持 `unknown/unverified`。

## 4. 缓存

- 进程内 LRU（容量 2000）+ TTL；键包含来源、来源岗位 ID、目标 URL、岗位内容指纹、检测方法和规则版本（当前 `job-validation-v2`）。
- 同一岗位内容或链接变化、规则版本变化都会重新验证；不同来源和 OfferDao 子岗位互不串用。
- 平台与静态共享单飞并发去重；浏览器显式刷新也复用进行中的同一键请求，但不读取旧缓存。
- 弱结果不会覆盖仍在有效期内的强证据；缓存异常记录类别后降级为真实探测。
- `off` / `local` 或 `online=False` 不读缓存，本地明确关闭 / 过期不会被旧缓存覆盖；关闭联网能力后不会用旧缓存冒充实时结果。
- TTL：页面关闭 6 小时；来源在招 10 分钟；链接 404/410 30 分钟；网络错误 5 分钟；未核实 / 受限 15 分钟；`skipped` 不缓存。

## 5. 平台适配器

- 北森新门户：`GET https://{host}/api/JobAd/GetJobAdInfo?jobAdId=...`；`Code=200` 且 `Data.Status=2` → 关闭；`Status=1` 且目标 ID 匹配 → 来源开放；身份冲突 / 畸形响应 → `probe_error`；旧版 HTML 仅明确停用文案才判关闭。
- Hotjob 新版：`GET https://{host}/wecruit/positionInfo/listPositionDetail/{tenant}`；`state=1017` 且明确关闭文案（或仅状态码）→ 关闭；`state=200` 且 `data.postId` 匹配目标 → 来源开放；`state=500` 是站点整体关闭，不判单个岗位停招。
- `/socialxq`、`/campusxq`、`/internxq`、CmsPortal6 `/zwxq`、Hotjob 老版 `/wt/...` 等无法可靠判断的形态明确 `skipped`，不回退猜测。
- 飞书适配器未实现；飞书岗位保持通用 HTTP 或 `unverified`。

## 6. 浏览器深度验证

- 安装可选依赖：`uv sync --extra browser --locked`；随后安装 Chromium（`uv run playwright install chromium`）或复用本机 Edge / Chromium。不安装时主应用、默认依赖安装与本地 / 静态 / 平台检测均不受影响。
- 前端入口：岗位探索 → 岗位详情底部“浏览器深度验证”（仅 Job Radar 且带原始链接的岗位，已关闭 / 已过期 / Mock 模式禁用）。
- 未开启 `online` 或 `OFFERPILOT_JOB_BROWSER_ENABLED` 时点击会返回明确的未启用提示，不会静默失败；未安装依赖或浏览器时同样保留原状态。
- 接口：`POST /api/jobs/availability/browser`，请求体仅 `{job_identity, snapshot_hash}`；服务端从可信岗位登记表取岗位并校验快照，不接受客户端 URL。
- 返回 `{item, updated, message}`；`updated=false` 表示未执行、缺少依赖或探测失败，前端保留原有状态并提示原因；`updated=true` 才更新当前列表项。
- 验证期间按钮显示加载态，不阻塞其他岗位浏览 / 搜索 / 匹配；状态变化会使旧的当前匹配批次失效，提示重新匹配。
- 浏览器无登录态、独立上下文、禁用下载、拦截图片 / 字体 / 媒体，仅访问用户主动选择的单个岗位。
- 资源释放：每页任务 `finally` 关闭上下文；浏览器跨批次复用，空闲 120 秒后自动关闭；FastAPI lifespan 退出与进程 `atexit` 均调用 `shutdown_browser_probe()` 释放事件循环、浏览器与计时器。

## 7. 回退与回滚

```powershell
# 关闭全部岗位状态检测，恢复原有岗位搜索 / 匹配 / 解释 / 页面行为
$env:OFFERPILOT_JOB_CHECK = "off"
# 或仅关闭新增能力，保留本地规则
$env:OFFERPILOT_JOB_CHECK = "local"
$env:OFFERPILOT_JOB_PLATFORM_ENABLED = "0"
$env:OFFERPILOT_JOB_BROWSER_ENABLED = "0"
```

重启后端即可；无需数据库迁移或删除数据。已有岗位、收藏、投递、会话和可信岗位登记不受影响。

## 8. 已知边界

- 平台开放状态只表示来源当前公开字段显示开放，不构成“确认可投递”；仍受简历匹配、截止日期和用户判断约束。
- 精确域名白名单是有意限制，长尾主机未配置时不会联网；不提供无条件通配符。
- 平台适配器只覆盖已确认结构的北森 / Hotjob 形态；不支持形态和飞书保持保守未知。
- 普通批次预算下慢站点可能返回 `probe_error` / `skipped`；不会误判为关闭。
- 浏览器依赖 Playwright 与本机浏览器；未安装时按钮点击会得到“未执行”提示而非异常退出。

## 9. 测试

```powershell
uv run python -m unittest tests.test_day_job_rules tests.test_validation_cache tests.test_platform_probe tests.test_browser_probe tests.test_day_job_integration tests.test_job_exploration_availability tests.test_final_job_validation_integration -v
uv run python -m unittest discover -s tests -q
```

真实网页验证脚本仍为 `scripts/acceptance/job_probe_real_validation.py` 与 `scripts/acceptance/job_browser_validation.py`；真实结果与最终验收数据见最终集成报告。
