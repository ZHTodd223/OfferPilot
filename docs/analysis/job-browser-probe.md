# 可选 Playwright 浏览器岗位状态检测说明与真实对照报告

## 1. 范围与结论

本轮在 `integration/day-job-check`（`2f41d40ca27952e9fe0b981921355220b0c1a526`）基础上新增可选的浏览器渲染检测器，用于静态 HTTP 无法判断的 JavaScript 空壳岗位页。

结论先行：

- 7 条上一轮人工对照确认的漏判案例全部修复：6 条停招/下线（C001–C004、C009、L041）被判为 `closed/reachable/page_closed`，C012 页面不存在被判为 `suspect/broken/http_404`。
- 20 条正常岗位样本中，错误关闭数量为 **0**；无法确认的页面保持 `unknown/reachable/unverified`。
- 严格 8 秒整批预算、每批最多 6 条、最多 2 个并发页面下，36 条样本均返回固定短码，33 条得到有效结论（91.7% 完成率），3 条因慢页面/排队触达单页上限返回 `probe_error`。
- 浏览器实例跨批次复用，冷启动约 500ms；浏览器进程树工作集约 328–371MB，批次间页面 6/6 全部关闭、进程数稳定，脚本结束关闭浏览器后进程与内存归零。
- 浏览器能力为**可选、显式调用**：未修改 `availability.py`、`link_probe.py`、平台适配器、Web 页面和 Agent 工具；默认 OfferPilot 启动与静态检测流程完全不受影响。未安装 Playwright 或无可用 Edge/Chromium 时自动返回 `skipped`。
- 鉴于常驻浏览器内存占用约 330–370MB 且慢站点在 8 秒预算下存在少量 `probe_error`，本轮**不开启默认验证**，保持 opt-in。

## 2. 交付文件

| 文件 | 说明 |
| --- | --- |
| `career/jobs/browser_probe.py` | 可选 Playwright 浏览器检测实现与冻结接口 `probe_browser_jobs(jobs, *, budget_s=8.0)` |
| `tests/test_browser_probe.py` | 39 项离线自动化测试（Fake Playwright、合成页面、受控 DNS） |
| `scripts/acceptance/job_browser_validation.py` | 真实样本对照验证脚本，支持 JSON/CSV、样本 ID、允许名单、分批、断点、统计与脱敏输出 |
| `docs/analysis/job-browser-probe.md` | 设计、安全约束、真实对照与性能报告、使用说明 |
| `pyproject.toml` / `uv.lock` | 新增可选依赖组 `browser = ["playwright>=1.50,<2"]`；锁定 Playwright 1.66.1 |

未新增任何默认依赖安装；默认环境不安装 Playwright 也可正常导入模块和启动项目。允许范围外的生产文件均未修改。

## 3. 接口与结果语义

```python
from career.jobs.browser_probe import probe_browser_jobs

results = probe_browser_jobs(jobs, budget_s=8.0)
# {job.identity: {"state": "...", "link": "...", "reason": "..."}}
```

返回格式与 `probe_jobs` 一致，沿用现有固定短码语义：

| 场景 | state | link | reason |
| --- | --- | --- | --- |
| 目标岗位明确停止招聘/下线/关闭 | `closed` | `reachable` | `page_closed` |
| 明确页面不存在（HTTP 404/410 或渲染后不存在提示） | `suspect` | `broken` | `http_404` / `http_410` |
| 登录/验证码/访问受限 | `unknown` | `restricted` | `restricted` |
| 页面可打开但证据不足以确认 | `unknown` | `reachable` | `unverified` |
| 导航/页面超时或浏览器异常 | `unknown` | `error` | `probe_error` |
| 不满足执行条件（非 Job Radar、非允许域名、预算无效、缺少依赖/浏览器、无法建立网络约束、预算内未启动） | `unknown` | `unchecked` | `skipped` |

每批最多处理 6 条合格岗位；第 7 条及之后返回 `skipped`。空输入返回 `{}`。

## 4. 安全与隔离实现

- **主文档白名单**：仅检测 `job_radar` 且通过 `link_probe._check_target` 的岗位；主文档只允许 `OFFERPILOT_JOB_HOSTS` 中的精确主机名，HTTPS、无凭据、默认 443、合法主机名。
- **请求级网络约束**：每个浏览器上下文注册 `route("**/*")` 与 `route_web_socket("**/*")`；无法同时建立这两类路由时直接返回 `skipped`，默认关闭验证（测试覆盖路由注册失败）。
- **地址约束**：拒绝非 HTTPS（含 `file://`、`data:`、`ftp:`、`javascript:`）、URL 凭据、非默认端口、IP 字面量、`localhost`、私网地址；所有请求主机还需通过 `link_probe._resolve_public_ips` 公网解析校验（带缓存与超时）。校验失败或超时一律阻断。
- **子资源约束**：阻止 `image`、`font`、`media` 资源类型；保留脚本、样式、XHR/fetch 数据请求。为渲染 JavaScript 单页，非文档子资源允许访问公网 HTTPS 主机（真实页面需要 CDN/API 域名）；文档请求（含 iframe）仍严格要求命中允许名单。WebSocket 全部关闭。
- **独立无登录态环境**：同一浏览器进程下每个岗位创建全新非持久化 `browser.new_context()`，设置 `service_workers="block"`、`accept_downloads=False`；不读取个人浏览器配置、Cookie、账号信息，不加载存储状态。Playwright 启动时使用独立临时用户目录。
- **无交互操作**：不点击申请、不提交表单、不绕过登录/验证码/访问限制；仅导航到原始岗位详情地址并读取渲染结果。页面跳转/重定向目标同样经过主文档白名单与最终 URL 校验。
- **不泄露页面内容**：模块日志只输出耗时、结果短码、页面打开/关闭数量等；验证脚本只保存样本编号、域名、结果短码与性能数据，不保存 URL、标题、HTML 或完整页面文案。

残留边界：网络约束是浏览器请求拦截层而非操作系统防火墙，无法提供 TLS 证书固定；DNS 校验与实际浏览器解析之间理论上存在极短 DNS 重绑定窗口。当前实现以请求拦截 + 公网 DNS 校验 + 禁止非 HTTPS + 禁用 WebSocket 作为可控边界，并在路由能力不可用时默认关闭。

**最终整改后的默认策略（2026-12-31）**：上述预解析不能被当作实际网络出口已固定的证明。浏览器探测默认拒绝执行，只有显式设置 `OFFERPILOT_JOB_BROWSER_UNPINNED_NETWORK_ACK=1`（用户明确接受该残余风险）后才允许启动；关闭岗位的主动复检优先使用平台适配器，不依赖浏览器。

## 5. 岗位识别逻辑

实现优先复用 `link_probe` 的解析、可见文本、忽略节点（导航/页脚/隐藏/推荐位）、标题匹配、目标区域定位与停招短语规则；在渲染后的 DOM 和浏览器可见 `innerText` 上运行。

1. **HTTP 状态优先**：401/403/429 → `restricted`；404/410 → `suspect` 对应 `http_404`/`http_410`；其他非 2xx → `probe_error`。
2. **受限页面**：可见密码输入框，或可见的登录/验证码/访问受限短语（需同时出现在解析可见文本与浏览器可见文本中）→ `restricted`。
3. **目标区域停招**：复用 `_locate_target_region` 定位目标岗位区域，区域内出现停招短语且浏览器可见文本同样包含 → `closed`。
4. **通用停招/下线页（无岗位标题）**：满足以下条件才判 `closed`：
   - 停招短语位于非推荐/非导航/非页脚/非隐藏的可见内容中，且浏览器可见文本确认可见；
   - 原始 URL 具有岗位详情引用（`detail`/`position`/`posting`/`job/` 路径，或 `jobId`/`jobAdId`/`positionId` 等标识），或页面可见目标岗位标题；
   - 原始与最终 URL 的岗位标识不冲突（跳转到另一岗位标识时保持 `unknown`）；
   - 同一主内容区域内不存在冲突的其它岗位 `h1/h2` 标题（页面级站点标题如“校园招聘”位于 `main` 之外时不否决，如字节跳动案例）。
5. **页面不存在提示**：可见内容出现“无法找到您要查找的内容/页面不存在/职位不存在”等短语，目标标题未出现且原始 URL 具岗位引用 → `suspect/broken/http_404`（覆盖 Sanofi C012 的渲染提示及 200 包装错误页）。
6. **推荐岗位与弹窗**：不通过“出现投递/申请按钮”反推目标岗位正常；推荐区内的停招文案被忽略。目标页先出现正文时，额外等待一个短窗口（约 0.3s）捕获稍后弹出的通用停招/下线提示；证据不足保持 `unverified`。
7. **页面稳定性**：等待关键业务元素信号（停招/受限/不存在短语、目标标题、详情章节标题）连续两次轮询（100ms）命中，避免加载中/React 重渲染瞬态文案；JS 跳转销毁上下文时在预算内重试；HTML 与可见文本短暂不一致时最多重读 3 次。

## 6. 性能与资源实现

- **复用浏览器实例**：独立事件循环线程中维护单例 `_BrowserManager`，跨 `probe_browser_jobs` 调用复用同一 Playwright/浏览器进程；进程退出时 `atexit` 关闭浏览器与事件循环。
- **并发与批量**：每批上限 6 条（`MAX_BATCH = 6`），全局页面信号量上限 2（`MAX_PAGES = 2`）；同一时刻最多 2 个独立上下文/页面。
- **等待策略**：`goto(wait_until="commit")` 先拿到最终状态码，404/403 无需等待整页资源；随后用 `wait_for_function` 等待关键业务元素信号出现并稳定，不依赖固定长时间 `sleep`（仅上下文销毁重试、提取重试和弹窗短窗口使用 50–300ms 短间隔）。
- **整批预算**：默认 `budget_s=8.0`；整批预留约 0.35s 清理时间；单页上限 `MAX_TARGET_SECONDS=3.4`，避免慢页面长期占用并发槽位；超时取消任务并关闭上下文。
- **资源阻止**：路由层直接阻断图片、字体、视频，不产生 DNS 查询；保留页面脚本与数据请求。
- **可靠清理**：每个任务在 `finally` 中关闭上下文（带超时），批次超时取消等待任务后仍等待清理窗口；关闭数量记入日志。
- **冷/热启动记录**：批次日志输出 `startup_kind=cold|warm`、`startup_ms`（冷启动耗时，热启动 0）、`first_page_ms`（首个页面上下文创建耗时）、`pages_opened`、`pages_closed`；单项日志输出耗时与结果短码。

## 7. 真实对照测试设置

- 环境：Windows，Python 3.12.13，可选依赖 Playwright 1.66.1，复用本机 Microsoft Edge 159.0.4402.78（无额外浏览器下载）。
- 样本：上一轮相同的 36 条人工浏览器对照样本（脱敏编号 C001–C014 及 L001–L127 中 22 条），使用上一轮 `human_check.json` 的人工浏览器结论与静态 `probe_jobs` 结果作对照。
- 顺序：已知漏判优先复测（C001–C004、C009、C012、L041 安排在前两批），其余样本按域名分散编排，减少同批同域重叠；批次间冷却 1 秒，批次后等待 0.6 秒采集资源。
- 允许名单：16 个公开域名精确主机名，通过 `OFFERPILOT_JOB_HOSTS` 注入；未扩大到全库。结果文件仅保存在本地临时目录，未提交真实 URL、标题或页面内容。

### 7.1 总体统计（最终一轮正式运行）

| 指标 | 结果 |
| --- | --- |
| 样本数 | 36 |
| 已知停招/下线案例正确识别（人工 `closed_phrase`：C001–C004、C009、L041） | **6 / 6** |
| 已知页面不存在案例正确识别（C012、L103） | **2 / 2**（`http_404`） |
| 上一轮人工漏判案例修复 | **7 / 7** |
| 正常岗位错误关闭 | **0 / 20** |
| 无法确认（`state=unknown`） | 28（`unverified` 25、`probe_error` 3、`skipped` 0、`restricted` 0） |
| 动态渲染成功率（非 `probe_error`/`skipped`） | 33 / 36 = **91.7%** |
| 有效结论数（`closed` / `suspect` / `unverified` / `restricted`） | 33 / 36 = **91.7%** |
| 8 秒预算内返回短码 | 36 / 36 = **100%**（skipped=0） |
| 批次平均耗时 | 7.104s |
| 批次 P95 / 最大耗时 | 7.703s / 7.703s |
| 单项平均耗时（成功启动的 34 项日志） | 2253.4ms |
| 单项 P95 / 最大耗时 | 3500.0ms / 3530.0ms |
| 浏览器冷启动耗时 | 500.0ms（首个页面上下文 516.0ms） |
| 浏览器热启动开销 | 0.0ms（复用浏览器；首个页面上下文 15–16ms） |
| 浏览器进程树工作集（批次 1 → 6） | 327.7MB → 371.2MB（峰值 371.2MB） |
| 浏览器进程树进程数（批次 1 → 6） | 稳定 6 个进程（1 个根进程 + 子进程） |
| 页面关闭 | 每批 `pages_opened=6 / pages_closed=6`，累计 36/36 |
| 关闭浏览器后进程树 | 0 根进程 / 0 进程 / 0.0MB |

### 7.2 已知漏判复测结果

| 样本 | 平台/域名 | 静态 HTTP 结果 | 浏览器渲染结果 | 人工浏览器结论 | 判定 |
| --- | --- | --- | --- | --- | --- |
| C001 | 北森 5i5j.zhiye.com | `unknown/unverified` | `closed/reachable/page_closed` | 当前职位已停止招聘 | 修复 |
| C002 | 北森 starbucks.zhiye.com | `unknown/unverified` | `closed/reachable/page_closed` | 当前职位已停止招聘 | 修复 |
| C003 | 北森 laiyifen.zhiye.com | `unknown/unverified` | `closed/reachable/page_closed` | 当前职位已停止招聘 | 修复 |
| C004 | 北森 heytea.zhiye.com | `unknown/unverified` | `closed/reachable/page_closed` | 当前职位已停止招聘 | 修复 |
| C009 | 字节跳动 jobs.bytedance.com | `unknown/probe_error` | `closed/reachable/page_closed` | 该职位已下线 | 修复 |
| L041 | Tupu360 careersite.tupu360.com | `unknown/unverified` | `closed/reachable/page_closed` | 该职位已下线 | 修复 |
| C012 | Sanofi jobs.sanofi.cn | `unknown/probe_error` | `suspect/broken/http_404` | 页面不存在提示 | 修复（与静态 404 语义一致） |
| L103 | Sanofi jobs.sanofi.cn | `suspect/broken/http_404` | `suspect/broken/http_404` | 页面不存在提示 | 与人工一致 |

说明：C001–C004 为通用停招页（无岗位标题、跳转到 `/job/empty` 样式空页）；C009 为站点 `h1/h2` 位于主内容之外的下线页；L041 为无标题下线页；C012/L103 为页面不存在提示（404 及渲染文案）。浏览器检测均未因推荐岗位投递按钮或页面站点标题产生误判。

### 7.3 逐批性能与资源

| 批次 | 样本编号（脱敏） | 耗时 | 启动 | closed | suspect | unverified | error | skipped | 页面开/关 | 进程树内存 / 进程数 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | C001,C002,C003,C004,C009,C012 | 7.188s | cold 500ms / first 516ms | 5 | 1 | 0 | 0 | 0 | 6/6 | 327.7MB / 6 |
| 2 | L041,C005,C006,C007,C008,C010 | 7.109s | warm / first 16ms | 1 | 0 | 5 | 0 | 0 | 6/6 | 333.0MB / 6 |
| 3 | L001,L009,L017,L025,L033,L049 | 6.656s | warm / first 16ms | 0 | 0 | 6 | 0 | 0 | 6/6 | 336.6MB / 6 |
| 4 | L057,L065,L073,L081,L089,L097 | 7.671s | warm / first 15ms | 0 | 0 | 5 | 1 | 0 | 6/6 | 346.4MB / 6 |
| 5 | L075,L098,L105,C011,C013,C014 | 7.703s | warm / first 16ms | 0 | 0 | 4 | 2 | 0 | 6/6 | 367.2MB / 6 |
| 6 | L103,L104,L113,L114,L121,L127 | 6.297s | warm / first 15ms | 0 | 1 | 5 | 0 | 0 | 6/6 | 371.2MB / 6 |

3 条 `probe_error` 为 L097、L098（Sanofi）和 C013（实习僧）；均不是误关闭，而是慢加载/排队下触达单页上限或批次清理边界返回保守错误。C013 在人工浏览器对照中为“无法访问/无法确认”，单条调试时曾成功渲染并看到停招文案，但正式批次未稳定完成，因此未计入已知停招正确或正常岗位误判。

### 7.4 分域名统计

| 域名 | 样本 | closed | suspect | unverified | probe_error | skipped/restricted |
| --- | --- | --- | --- | --- | --- | --- |
| 5i5j.zhiye.com | 2 | 1 | 0 | 1 | 0 | 0 |
| starbucks.zhiye.com | 2 | 1 | 0 | 1 | 0 | 0 |
| laiyifen.zhiye.com | 2 | 1 | 0 | 1 | 0 | 0 |
| heytea.zhiye.com | 2 | 1 | 0 | 1 | 0 | 0 |
| jobs.bytedance.com | 3 | 1 | 0 | 2 | 0 | 0 |
| jobs.sanofi.cn | 5 | 0 | 2 | 1 | 2 | 0 |
| careersite.tupu360.com | 1 | 1 | 0 | 0 | 0 | 0 |
| hilton.zhiye.com | 2 | 0 | 0 | 2 | 0 | 0 |
| wecruit.hotjob.cn | 2 | 0 | 0 | 2 | 0 | 0 |
| zhaopin.gwm.cn | 2 | 0 | 0 | 2 | 0 | 0 |
| faw-zhaopin.hotjob.cn | 2 | 0 | 0 | 2 | 0 | 0 |
| zhaopin.meituan.com | 2 | 0 | 0 | 2 | 0 | 0 |
| careers.tencent.com | 2 | 0 | 0 | 2 | 0 | 0 |
| campus.cec.com.cn | 1 | 0 | 0 | 1 | 0 | 0 |
| www.shixiseng.com | 3 | 0 | 0 | 2 | 1 | 0 |
| zhaopin.xdf.cn | 3 | 0 | 0 | 3 | 0 | 0 |
| **合计** | **36** | **6** | **2** | **25** | **3** | **0** |

## 8. 使用说明

### 8.1 可选安装

```powershell
# 仅显式安装可选浏览器依赖；不安装时模块仍可导入，检测返回 skipped
uv sync --extra browser
# 或仅安装 Playwright 包（本机已有 Edge/Chromium 时无需 playwright install 浏览器）
uv pip install "playwright>=1.50,<2"
```

浏览器查找顺序：环境变量 `OFFERPILOT_BROWSER_EXECUTABLE` 指定的可执行文件 → PATH 中的 `msedge`/`microsoft-edge`/`chromium`/`chromium-browser` → Windows Edge 默认安装路径 → Linux 常见 Chromium 路径 → Playwright `channel=msedge` → Playwright 自带 Chromium（若已安装）。全部不可用时返回 `skipped`。

### 8.2 调用示例

```python
import os
from career.jobs.browser_probe import probe_browser_jobs

os.environ.setdefault("OFFERPILOT_JOB_HOSTS", "jobs.example.com,careers.example.org")
results = probe_browser_jobs(jobs[:6], budget_s=8.0)
for identity, result in results.items():
    print(identity, result["state"], result["link"], result["reason"])
```

- 必须通过 `OFFERPILOT_JOB_HOSTS` 或调用方环境提供精确公开主机名允许名单；名单为空或链接不合格全部返回 `skipped`。
- `budget_s` 必须为正有限数，否则返回 `skipped`；未传入默认 8.0 秒。
- 建议调用方每次最多传入 6 条，并自行决定是否根据业务配置开启；本轮未接入 `availability.py`，默认静态检测流程不变。
- 仅支持同步调用；内部通过独立事件循环线程管理常驻浏览器，调用返回后页面上下文已关闭；进程退出时自动关闭浏览器。

### 8.3 真实验证脚本

```powershell
python scripts/acceptance/job_browser_validation.py `
  --samples <本地样本.json 或 .csv> `
  --ids-file <脱敏样本编号文件> `
  --hosts-file <精确域名允许名单文件> `
  --human-check <上一轮 human_check.json> `
  --out-dir <本地临时输出目录> `
  --budget 8.0
```

脚本真实调用 `probe_browser_jobs`，支持 `--batch-size`（1–6）、`--interval`、`--settle`、断点文件 `--checkpoint`；输出仅含脱敏编号、域名、固定短码、耗时与进程内存统计，不保存页面内容或完整 URL。

## 9. 自动化测试

- `tests/test_browser_probe.py`：39 项全部通过，覆盖：
  - 不合格岗位/空名单/无效预算不加载 Playwright；缺失依赖、导入失败、启动失败均安全返回 `skipped`；
  - 每批最多 6 条、HTTP 状态映射、登录/验证码、隐藏/推荐区排除、无标题停招页、站点标题不入主区、冲突岗位标题保持 `unknown`、推荐投递按钮不覆盖停招弹窗、外部隐藏文案、身份冲突重定向、页面不存在提示；
  - 路由策略：阻止图片/字体/视频、允许脚本/XHR/样式与公网子资源、阻止 `file://`/`data:`/HTTP/私网/IP/凭据/非默认端口/本地地址、DNS 私网/失败/超时拒绝；
  - Fake 浏览器集成：单浏览器跨批次复用、冷/热启动日志、最大并发 2、预算排队 `skipped`、运行中超时 `probe_error`、上下文异常/提取异常可靠关闭、最终 URL 越权返回 `skipped`、路由注册失败默认关闭验证。
- 现有测试回归：`tests.test_browser_probe` + `tests.test_day_job_rules` + `tests.test_day_job_probe` + `tests.test_day_job_integration` + `tests.test_day_job_agent` 共 131 项全部通过。
- 全量回归：`python -m unittest discover -s tests` 共 1317 项，结果 `OK (skipped=44)`（44 项为默认跳过的 MySQL/真实模型测试），无新增失败或错误。

## 10. 已知限制与后续建议

1. **资源消耗**：复用 Edge 进程树工作集约 328–371MB，显著高于静态 HTTP 检测；持续运行 6 批后内存增长约 13%。适合按需、小批量调用，不适合作为全库默认后台扫描；本轮明确不默认开启。
2. **8 秒预算下的慢站点**：单页 3.4 秒上限保证整批不超预算，但 Sanofi/实习僧等慢站点在批次后段触达限制返回 `probe_error`。后续如需提高覆盖，可在保持 opt-in 的前提下调高预算或为慢站点增加受控重试，但不得破坏 8 秒默认预算与最多 6 条约束。
3. **样本范围**：仅复测上一轮 36 条人工对照样本，未扩大到全库；未覆盖需要登录、验证码、地区限制或真实浏览器人工交互的站点（遇到时保持 `restricted`/`unverified`/`skipped`）。
4. **通用弹窗归属**：当前通过可见停招文案、原始/最终 URL 岗位标识、目标区域与冲突标题判断通用弹窗；对无标题、无详情引用、无可靠岗位标识的页面保持 `unknown`，需更多真实样本验证不同平台的弹窗结构。
5. **子资源域名策略**：为渲染 JavaScript 页面，非文档请求允许公网 HTTPS CDN/API；主文档与 iframe 文档仍严格受允许名单限制。若未来要求所有子资源也必须同域，需要同步评估页面渲染成功率下降风险。
6. **网络约束边界**：浏览器请求拦截覆盖主文档、子资源、数据请求与 WebSocket；不提供系统级网络隔离或 TLS 固定。部署环境需要严格出网控制时，应叠加主机/容器网络策略。
