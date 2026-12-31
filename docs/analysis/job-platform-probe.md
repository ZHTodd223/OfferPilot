# 招聘平台岗位状态专项调研与最小化适配

- 基线提交：`integration/day-job-check` @ `2f41d40ca27952e9fe0b981921355220b0c1a526`
- 工作分支：`feat/day-job-platform-adapters`（独立工作目录）
- 调研对象：北森（优先）、大易云 Hotjob；飞书本轮未实现适配器
- 约束：仅访问公开招聘页面/接口，不使用登录、验证码、访问限制绕过手段、私人凭据或非公开数据；不修改 `availability.py`、`link_probe.py`、Web 页面、Agent 工具和数据库

## 1. 背景与问题

上一轮对 Job Radar 300,927 条候选岗位的分析显示：

| 平台 | 候选岗位数 | 占比 |
| --- | ---: | ---: |
| 北森 | 210,113 | 69.82% |
| 大易云 Hotjob | 53,529 | 17.79% |
| 飞书 | 9,710 | 3.23% |
| 三者合计 | 273,352 | 90.84% |

真实网页探测的 145 个样本中有 114 个 JavaScript 空壳页面，现有静态 HTML 探测无法识别停招。本轮围绕北森与 Hotjob 观察公开页面加载过程，确认是否存在稳定、允许公开访问、可复用的岗位状态数据源，并在确认后实现最小化平台适配器。

## 2. 浏览器观察方法与公开依据

使用正常浏览器（本机 Edge，仅访问公开页面，不注入登录态）通过浏览器开发者协议观察页面加载岗位详情时的公开请求与响应。观察使用本地临时研究脚本，抓取文件保存在工作树 `.runtime/probe-research/`（已忽略，不提交），未使用任何私人 Cookie、账号或非公开接口。

观察到的关键过程：

1. **北森新门户停招样本 C001**
   `https://5i5j.zhiye.com/social/detail?jobAdId=8ff2f403-bb6c-4560-b45c-371fe7bf9235`
   页面渲染“当前职位已停止招聘，去看看其他机会吧”；页面加载时浏览器请求同域公开接口：
   `GET https://5i5j.zhiye.com/api/JobAd/GetJobAdInfo?jobAdId=...`
2. **北森新门户开放样本（5i5j）**
   页面正常渲染岗位详情及“立即投递”，同样通过 `GET /api/JobAd/GetJobAdInfo` 获取岗位信息。
3. **Hotjob 停招样本**
   `https://wecruit.hotjob.cn/SU6426c1e1bef57c1e26962897/pb/posDetail.html?postId=6b28c345cb4f7ed097d0bbb6&postType=campus`
   页面渲染“该职位招聘已经关闭，请关注其他职位，谢谢!”；页面加载请求同域接口
   `/wecruit/positionInfo/listPositionDetail/{tenant}`（浏览器侧以 POST 发送，官方 Job Radar 适配器使用公开 GET 取得同一响应）。
4. **北森 CmsPortal6 / JS 壳租户（avaryholding）**
   页面通过同域 `GET /zwxq?jobId=620799172` 加载详情；该租户数据库 `closed_at` 样本在线上仍渲染开放详情与“立即申请”，不能用数据库关闭时间推断实时停招；其 `GetJobAdInfo` 返回 302 到 `/404`。

## 3. 北森调研结果

### 3.1 新门户公开岗位详情接口

公开可访问的只读接口（无需登录、签名或凭据）：

```text
GET https://{host}/api/JobAd/GetJobAdInfo?jobAdId={jobAdId}
```

浏览器正常加载详情时也调用该接口，并附带 `category`、`displayFields`、`_timestamp` 等展示参数；实测只传 `jobAdId` 即可得到完整业务状态。响应为 JSON：

- `Code=200` 且 `Data` 为对象时，核心业务字段是 `Data.Status`：
  - `Status=1`：岗位处于开放招聘状态；
  - `Status=2`：岗位已停止招聘。
- 停招时 `Data.JobAdName` 等岗位标题仍会返回，不能以“接口有标题”判断在招。
- `Data.JobAdId` 可能为空，但 `Data.Id` 与 URL 中的 `jobAdId` 一致；本轮适配器允许 `Id`/`JobAdId` 任一存在并与请求的 `jobAdId` 匹配，若存在其他非空 ID 且不匹配则返回 `probe_error`。
- 不存在的 `jobAdId` 返回 HTTP 200 且 JSON 为 `{"Code":500,"Message":"参数错误","Data":null}`，必须按错误处理，不能判停招。
- 停招页面浏览器渲染文本为“当前职位已停止招聘，去看看其他机会吧”；开放页面渲染岗位详情及“立即投递”。

### 3.2 北森多租户兼容性

已验证的公开租户包括：

- 标准域名租户：`5i5j.zhiye.com`、`starbucks.zhiye.com`、`laiyifen.zhiye.com`、`heytea.zhiye.com`、`beisen.zhiye.com`、`chery1.zhiye.com`、`asiacom.zhiye.com`、`chinalife.zhiye.com`
- 白标自定义域名：`zhaopin.xdf.cn`（新东方），使用相同的 `/social/detail?jobAdId=...` 页面路径与 `GetJobAdInfo` 接口结构
- 旧版服务端渲染租户：`ctyun.zhiye.com`、`cssc.zhiye.com`（旧版 `/zpdetail/<数字>`）、以及历史调研覆盖的 `kelun.zhiye.com` `/job_show/<数字>`

对上述租户的结论：

1. 新门户不同企业租户共享相同的页面结构与 `GetJobAdInfo` 接口；请求只需 `jobAdId`，响应字段（`Code`、`Data.Status`、`Data.Id`、`Data.JobAdName`）一致。
2. 岗位外部标识可直接从岗位链接取得：新门户取查询参数 `jobAdId`（UUID 格式）；旧版取路径中的数字 ID。地址中的 `jobAdId` 与响应中的 `Data.Id` 可交叉校验。
3. 公开允许访问的 `Data.Status` 字段和旧版页面明确文案可判断停招，无需登录或浏览器。
4. 请求接口本身不需要浏览器；浏览器仅用于调研阶段观察真实页面加载过程。受限 HTTP 探测可得到相同业务字段。
5. 租户版本差异明显：
   - 新门户：`/{portal}/detail?jobAdId=<UUID>` + `GetJobAdInfo` JSON；
   - 旧版服务端渲染：`/zpdetail/<数字>`、`/job_show/<数字>`，停招页面明确包含“对不起，此职位已停用。”，开放页面无该文案；
   - 旧版其他变体：`/socialxq?jobId=`、`/campusxq?jobId=&jc=2`、`/internxq?jobId=` 在停招样本中仍完整渲染岗位详情，且没有停招文案，无法可靠判断，明确按不支持处理并返回 `skipped`；
   - 部分 CmsPortal6 / JS 壳租户通过 `/zwxq?jobId=` 加载内容，`GetJobAdInfo` 重定向到 `/404`，本轮不强行适配，按重定向/不支持返回 `unknown/unchecked/skipped`。
6. 正常岗位与已停止招聘岗位的明确区别：
   - 新门户：`Data.Status=1`（开放）与 `Data.Status=2`（停止招聘），浏览器页面分别显示岗位详情/立即投递与“当前职位已停止招聘，去看看其他机会吧”；
   - 旧版 HTML：停招页存在“对不起，此职位已停用。”，开放页无该文案。

### 3.3 北森在快照中的覆盖规模（只读快照统计）

快照 `b10bdd860b434109984b0ad8868e2401` 中 `open`（未关闭未过期）北森岗位 210,113 条、1,337 个来源、1,335 个域名：

| 链接形态 | open 岗位数 | 来源数 | 适配器处理 |
| --- | ---: | ---: | --- |
| 新 API detail 路径 | 204,110 | 1,211 | 支持（`GetJobAdInfo`） |
| `/zpdetail/` | 5,717 | 123 | 支持（旧版 HTML 文案） |
| `/job_show/` | 53 | 1 | 支持（旧版 HTML 文案） |
| `/socialxq` | 13 | 1 | 不支持，`skipped` |
| `/campusxq` | 220 | 1 | 不支持，`skipped` |
| `/internxq` | 0 | 0 | 不支持，`skipped` |
| **合计** | **210,113** | | 支持约 **209,880（99.89%）**，不支持 233 条（0.11%） |

官方 catalog 中 `beisen` 适配器 203,648 条、`beisen_legacy` 5,759 条，另有 706 条未登记 source 但域名/链接仍命中北森形态；适配器按域名、source 前缀及链接路径识别，不依赖 catalog 登记。

## 4. Hotjob 调研结果

### 4.1 新版公开岗位详情接口

公开只读 GET 接口（官方 Job Radar `hotjob` 适配器也使用同一接口）：

```text
GET https://{host}/wecruit/positionInfo/listPositionDetail/{tenant}
    ?iSaJAx=isAjax&request_locale=zh_CN&postId={postId}
```

浏览器页面以 POST 请求同一路径，GET 方式同样返回公开 JSON（无需 Referer）。响应字段：

| `state` | `msg` / 数据 | 含义与适配器处理 |
| --- | --- | --- |
| `"200"` | `data` 为非空对象（含 `postName`、`canDelivery: true` 等） | 岗位仍开放；仅返回 `unknown/reachable/unverified`，不推断在招 |
| `"1017"` | `该职位招聘已经关闭，请关注其他职位，谢谢!` | 明确岗位停招；返回 `closed/reachable/page_closed` |
| `"500"` | `该官网已关闭，无法继续访问!` | 站点级关闭，不是单个岗位停招；返回 `unknown/reachable/unverified` |
| `"1000"` | `职位ID不能为空！` | 请求/参数错误；返回 `probe_error` |

补充观察：

- 不存在的随机 `postId` 也返回 `state="1017"` 与相同关闭文案；平台明确表达“该职位招聘已经关闭”，不是 HTTP 200 推断在招。
- 浏览器停招页面渲染文本与 `1017/msg` 一致：“该职位招聘已经关闭，请关注其他职位，谢谢!”。
- 站点整体关闭（`500`）不判为岗位停招，避免将一个租户全站状态误判为所有岗位关闭。

### 4.2 Hotjob 多租户兼容性

已验证公开主机与租户：

- `wecruit.hotjob.cn`（开放样本、停招样本）
- `faw-zhaopin.hotjob.cn`（自定义域名，停招样本）
- `towngas.hotjob.cn`（在线样本）
- `longi.hotjob.cn`（在线样本）

结论：

1. 新版 `/SU.../pb/posDetail.html?postId=...` 的链接结构在平台主站和自定义租户域名上一致，`tenant` 为路径首段 `SU...`，`postId` 为查询参数。
2. 外部岗位标识可从链接稳定取得：`tenant` + `postId`；请求参数只需 `postId`，`postType` 不影响详情接口判断。
3. 公开 GET 的 `state` 字段可明确识别停招（1017 + 明确关闭文案），不需要浏览器。
4. 不同企业租户返回字段一致；但站点关闭（500）与岗位停招（1017）必须区分。
5. 老版 `/wt/{tenant}/web/index/webPositionN300!getOnePosition?...`（如 `yili.hotjob.cn`）停招与开放页面都渲染详情、无明确停招文案，无法可靠判断，明确不支持并返回 `skipped`。
6. 快照中 Hotjob open 岗位 51,536 条，其中新版 `/pb/posDetail.html` 51,150 条（约 99.25%）可支持；另有 386 条老版 `/wt/` 链接不支持。

## 5. 最小化实现

新增文件严格限定在任务允许范围：

- `career/jobs/platform_probe.py`
  - 冻结入口：`probe_platform_jobs(jobs, *, budget_s=2.0)`
  - 返回与 `link_probe.probe_jobs` 相同的 `{job.identity: {"state": ..., "link": ..., "reason": ...}}`
  - 复用 `link_probe` 的：
    - `OFFERPILOT_JOB_HOSTS` 精确主机白名单校验（`_check_target`、`_allowed_hosts`）
    - HTTPS 默认 443、禁止凭据/空白/反斜杠、拒绝 IP 字面量与非公网地址
    - `_build_transport()` 固定 IP 公网传输层（委托 `link_probe._build_transport()`）
    - 禁止重定向、`trust_env=False`、无 Cookie、不重试、响应流式 512 KiB 上限
    - 全局并发 3、同域并发 1、批大小 6、`_WORKER_SLOTS` 线程上限、httpx/httpcore 日志过滤
  - 平台路由：Hotjob / 北森适配器；其他平台返回 `unknown/unchecked/skipped`
  - 相同请求 URL+参数+Accept 去重，同一 URL 多岗位身份结果独立
  - 请求预算耗尽：pending 返回 `skipped`，运行中返回 `probe_error`
  - 适配器异常、非法结构或身份不一致保守返回 `probe_error`
- `career/jobs/platforms/beisen.py`
  - 识别 `.zhiye.com` 后缀、`beisen` source 前缀，以及白标域名上的北森链接形态
  - 新门户：严格解析 URL 中的 `jobAdId`（UUID）并请求 `https://{host}/api/JobAd/GetJobAdInfo?jobAdId=...`；`Code=200`、`Data.Status=2` 且目标 ID 校验通过 → `closed/reachable/page_closed`；`Status=1` → `unknown/reachable/unverified`
  - 旧版 `/zpdetail/<数字>`、`/job_show/<数字>`：GET HTML，仅在页面可见文本命中明确停用文案（如“对不起，此职位已停用。”）时返回 `closed/reachable/page_closed`；正常渲染页面只返回 `unknown/reachable/unverified`
  - `/socialxq`、`/campusxq`、`/internxq` 等无法可靠判断的变体返回 `skipped`
  - 登录/验证码类页面返回 `unknown/restricted/restricted`；HTTP 404/410 沿用 `suspect/broken/http_404|http_410`
- `career/jobs/platforms/hotjob.py`
  - 识别 `.hotjob.cn` 域名、`hotjob` source 前缀及新版路径形态
  - 解析租户与 `postId`（校验字符集与长度），请求 `GET /wecruit/positionInfo/listPositionDetail/{tenant}`，带 `iSaJAx=isAjax&request_locale=zh_CN&postId=...`
  - `state=1017` 且关闭文案匹配（或仅返回关闭状态码）→ `closed/reachable/page_closed`；`state=200` 且 `data` 有效 → `unknown/reachable/unverified`；`state=500` 官网关闭 → `unknown/reachable/unverified`；参数错误/畸形响应 → `probe_error`
  - 老版 `/wt/...` 和不完整链接返回 `skipped`
- `tests/test_platform_probe.py`
  - 18 项 unittest + `httpx.MockTransport` 注入，完全离线
- `docs/analysis/job-platform-probe.md`
  - 本报告

未修改 `availability.py`、`link_probe.py`、Web 页面、Agent 工具和数据库；未将平台探测接入现有助手或页面。`career/jobs/platforms/` 使用 Python 命名空间包，不额外新增 `__init__.py`，已验证可正常导入。

## 6. 实际测试结果

### 6.1 离线单元测试

执行命令：

```text
python -m unittest tests.test_platform_probe -v
```

结果：**18 项全部通过**，全部使用 `httpx.MockTransport`，不访问网络。覆盖：白名单/非 HTTPS/端口/凭据跳过、不支持平台与变体跳过、北森新 API 开放/停招/身份不一致/畸形/受限/404、北森白标域名、旧版 HTML 开放/停招/受限、Hotjob 开放/停招/官网关闭/参数错误/自定义主机/不支持老版、重复 URL 去重、批大小、零预算与超预算不挂起。

### 6.2 真实公开页面/接口跨租户验证

在真实公开页面与接口上使用冻结入口逐样本验证（`budget_s=2.0`，真实公网传输层，不绕过限制；样本来自已知停招案例及只读快照抽样），共测试 28 个岗位、15 个租户：

| 平台形态 | 测试岗位数 | 真实目标识别数（link=reachable） | 识别率 | 明确停招识别数 | 已知停招召回 | 已知开放误判 closed | 未知比例 | 耗时 min/avg/max（ms） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 北森新门户 API | 12 | 12 | 100% | 6 | 6/6 | 0/3 | 50.00% | 250 / 292.9 / 328 |
| 北森旧版 HTML | 11 | 11 | 100% | 7 | 7/7（页面停用文案样本） | 0/4 | 36.36% | 250 / 383.5 / 531 |
| Hotjob 新版 API | 5 | 5 | 100% | 2 | 2/2 | 0/1 | 60.00% | 188 / 218.8 / 235 |
| **合计** | **28** | **28** | **100%** | **15** | **15/15** | **0/8** | **—** | — |

说明：

- 已知停招 C001–C004 全部命中：

| 案例 | 租户 | 结果 |
| --- | --- | --- |
| C001 `5i5j.zhiye.com` | 5i5j | `closed/reachable/page_closed` |
| C002 `starbucks.zhiye.com` | starbucks | `closed/reachable/page_closed` |
| C003 `laiyifen.zhiye.com` | laiyifen | `closed/reachable/page_closed` |
| C004 `heytea.zhiye.com` | heytea | `closed/reachable/page_closed` |

- 北森新门户附加已知停招：`zhaopin.xdf.cn` 白标租户 1/1、`beisen.zhiye.com` 1/1；已知开放：5i5j/xdf/beisen 各 1 个，均返回 `unknown/reachable/unverified`，未误判停招。
- 北森旧版：`ctyun.zhiye.com` 5 个页面含“对不起，此职位已停用。”均返回 `closed`，2 个开放页返回 `unverified`；`cssc.zhiye.com` 2 个含停用文案页面返回 `closed`，2 个开放页返回 `unverified`。
- Hotjob：`wecruit.hotjob.cn`、`faw-zhaopin.hotjob.cn` 2 个已知停招均返回 `closed`；`wecruit.hotjob.cn` 已知开放、`towngas.hotjob.cn`、`longi.hotjob.cn` 3 个在线开放样本均返回 `unknown/reachable/unverified`。
- 未知比例中包含“明确开放但按约束只能返回 `unknown/unverified`”的岗位（本轮无 `skipped`/`probe_error` 真实样本）。这是任务“不允许直接根据 HTTP 200 推断在招”的直接结果，不是识别失败。
- 耗时是单样本调用含线程调度、DNS 校验、TLS 与响应的端到端耗时，受网络波动影响，不代表固定 SLA。

### 6.3 不同租户兼容情况

| 平台 | 租户/域名 | 结果 |
| --- | --- | --- |
| 北森新门户 | `5i5j.zhiye.com` | closed（C001）与 open（unverified）均正确 |
| 北森新门户 | `starbucks.zhiye.com` | closed（C002）正确 |
| 北森新门户 | `laiyifen.zhiye.com` | closed（C003）正确 |
| 北森新门户 | `heytea.zhiye.com` | closed（C004）正确 |
| 北森新门户 | `zhaopin.xdf.cn`（白标） | closed 与 open 均正确 |
| 北森新门户 | `beisen.zhiye.com` | closed 与 open 均正确 |
| 北森新门户 | `chery1.zhiye.com`、`asiacom.zhiye.com`、`chinalife.zhiye.com` | 在线样本均正常识别（unverified） |
| 北森旧版 | `ctyun.zhiye.com`、`cssc.zhiye.com` | 停用文案页与开放页均正确区分 |
| Hotjob | `wecruit.hotjob.cn` | closed 与 open 均正确 |
| Hotjob | `faw-zhaopin.hotjob.cn` | closed 正确 |
| Hotjob | `towngas.hotjob.cn`、`longi.hotjob.cn` | 在线样本正常识别（unverified） |

## 7. 可行性问题逐项回答

1. **北森不同企业是否共享相同的招聘系统结构？**
   是。新门户租户（含白标域名）共享 `/{portal}/detail?jobAdId=...` 与 `GET /api/JobAd/GetJobAdInfo`；旧版租户共享 `/zpdetail/<数字>` 或 `/job_show/<数字>` 服务端渲染结构。但存在旧版变体与 CmsPortal6 JS 壳差异。
2. **能否通过岗位链接可靠取得外部岗位标识？**
   可以。北森新门户从查询参数 `jobAdId` 取得 UUID，并用响应 `Data.Id`/`Data.JobAdId` 交叉校验；旧版从路径取得数字 ID。Hotjob 从路径取得租户、从查询参数取得 `postId`。
3. **能否使用公开且允许访问的数据判断停招？**
   可以。北森新门户 `Data.Status=2`、旧版明确停用文案、Hotjob `state=1017` + 关闭文案均为公开页面/接口中的明确业务证据。未登录、未使用凭据。
4. **不同企业返回的字段是否一致？**
   已验证的新门户北森租户字段一致（`Code`、`Data.Status`、`Data.Id`、`Data.JobAdName`）；Hotjob 新版租户字段一致（`state`、`msg`、`data`）。
5. **是否需要浏览器才能完成验证？**
   不需要。浏览器仅用于正常观察页面加载过程；实际适配器使用允许的公开 GET 接口或服务端渲染 HTML，通过受限 HTTP 传输层即可完成验证。
6. **是否存在接口变化或租户版本差异？**
   存在。北森存在新门户 JSON API、旧版 `/zpdetail/`、`/job_show/`、无法判断的 `/socialxq`/`/campusxq`/`/internxq` 以及 CmsPortal6 `/zwxq` 壳；Hotjob 存在新版 `/wecruit/` 与老版 `/wt/`。适配器仅对已确认可靠的形态启用，其余返回 `skipped`。
7. **正常岗位和已停止招聘岗位有什么明确区别？**
   北森新门户：`Status=1`/正常详情+“立即投递” 与 `Status=2`/“当前职位已停止招聘，去看看其他机会吧”；北森旧版：停招页“对不起，此职位已停用。”；Hotjob：`state=200` 正常详情 与 `state=1017`/“该职位招聘已经关闭，请关注其他职位，谢谢!”。

## 8. 局限与建议

- 飞书覆盖率 3.23%，本轮未实现适配器；飞书岗位链接仍由平台路由返回 `unknown/unchecked/skipped`，未编造接口。
- 北森新门户约 0.11% 的 `/socialxq`、`/campusxq` 等变体及 CmsPortal6 JS 壳无法用公开数据可靠判断，保持 `skipped`/`unverified`，避免误判。
- Hotjob 不存在的 `postId` 也返回 1017 关闭文案，平台将其解释为岗位不可用/关闭；若后续需要区分“已删除”和“已停招”，需要平台提供更细状态字段，当前按任务要求保守返回 `closed` 仅在明确关闭业务字段出现时。
- 数据库 `closed_at` 与当前线上状态并不总是一致（本轮也观察到快照中标记 closed 的旧版页面线上已开放、快照中 open 的岗位线上已停招），实时判断应以本次公开接口/页面结果为准。
- 本轮未修改调度接入层；后续若需把平台探测接入 `availability.py` 或 Agent 工具，建议由负责集成者在独立分支完成，继续保持主机白名单、预算、并发、身份校验和只返回固定短码的边界。

## 9. 最终集成整改说明（2026-12-31）

- Hotjob 最终适配器不再仅凭 `state=200` + `postId` 匹配判开放：必须同时满足 `data.canDelivery is True`；`false`、缺失、`null`、字符串和数字均保持 `unknown/reachable/unverified`，不反推断关闭。
- 北森 `Data.Status=1`（开放）与 `Data.Status=2`（关闭）都要求目标 `Id`/`JobAdId` 明确匹配；缺少目标 ID 时保持 `unknown/unverified`，身份冲突为 `probe_error`；旧版 HTML 仅在明确停用文案时判关闭。
- Hotjob `state=1017` 是平台岗位关闭/不可用的业务码（真实调研中不存在的 postId 也返回同一码），msg 缺失仍可确认目标岗位不可用；不存在的岗位按关闭/不可用处理。
- 统一调度在 `online` 下允许未过期、带合格原始链接的本地 `CLOSED` 岗位进入受控复检；平台证据明确 OPEN 才能恢复，复检失败或 UNKNOWN 保留原有关闭结论。明确过期（包括同时 CLOSED）始终硬排除。
- Job Radar 搜索仍使用 `include_closed=False`；恢复入口只覆盖当前请求中已登记的可信岗位，不扫描数据库全部关闭岗位。
