# CLAUDE.md

本文件用于告诉协作助手：这个仓库是做什么的、当前真实文件与口径是什么、怎么运行与排查、改动时要注意什么。

> **架构约定**：围绕 `monitor_stock_valuation.py` 单脚本流程做最小、直接、可运行的改动；不拆业务模块、不引入重型工程工具或第三方测试框架（仅使用 Python 标准库 `unittest` 做纯逻辑单测）。

---

## 1. 这个仓库是干什么的

这是一个 **A 股纯防御高股息股票池估值监控工具**（非 Web 项目、非前后端项目、非标准 Python 包）：

- 读取股票池（当前为 15 只弱周期/高分红龙头）；
- 调用 AkShare、新浪批量行情与东财公开接口拉取估值历史、多源现价、所属行业、已实施分红及指数估值；
- 将历史和快照增量写入本地 SQLite；
- 计算 PE(TTM) / PB 历史分位、股息率历史分位（标注实际样本区间与年限）、分红排雷与临界买入价；
- 校验数据新鲜度、跨源价格偏差、历史采样密度/缺口与股息陷阱，拦截问题标的进入重点观察区间；
- 生成全中文 CSV 数据底稿、HTML 宽表、移动端卡片 HTML 与高清 PNG 长图，并可选通过 SMTP 发送提醒邮件。

> 自动化定时任务（原 `.github/workflows/monitor.yml`）已移除，目前为按需手动运行（或交给外部云端 Agent 拉取执行）。

---

## 2. 当前仓库文件清单

### 源码、测试与配置（纳入 Git）

- `monitor_stock_valuation.py`：主脚本（配置校验、文件锁、股票池核对、多源抓取、SQLite 缓存、分红与估值评估、水温计、报表/长图渲染、幂等邮件发送）
- `test_monitor_stock_valuation.py`：纯逻辑单元测试（Python 标准库 `unittest`，零联网、固定样本）
- `monitor_config.yaml`：运行配置（路径、10 年回看期、20% 分位阈值、`strict` 模式、4.5% 股息率阈值、长图开关 `report.generate_long_image`、SMTP 主机与环境变量名；**不含明文个人邮箱或授权码**）
- `stocks.txt`：当前 15 只纯防御高股息股票池（格式：`代码 名称`）
- `requirements.txt`：Python 直接依赖（`akshare`、`pandas`、`requests`、`pyyaml`、`playwright`）
- `.gitignore`：忽略 `data/`、`output/`、`.claude/settings.local.json`、`.env` / `*.env` / `*.local.yaml`
- `.claude/skills/value-metrics-cycle-dividend/SKILL.md`：大周期高股息估值方法论参考（**仅作分析框架参考，股票池和阈值以 `stocks.txt` 与 `monitor_config.yaml` 为准**）

### 本地运行产物（已被 `.gitignore` 忽略，勿当源码编辑）

- `data/valuation_cache.sqlite3`：SQLite 缓存数据库（`symbols`、`valuation_daily`、`symbol_snapshot`、`index_snapshot`、`stock_basic_cache` 五张表）
- `data/monitor.lock`：运行锁文件（防止并发进程抢占 SQLite 与输出文件）
- `data/email_state.json`：邮件发信幂等状态（记录最近成功发送轮次的指纹；`--skip-email` 不写入）
- **正式阅读结果**：`output/valuation_card.html` 与 `output/valuation_card.png`（移动端卡片 / 邮件正文与高清长图）
- **数据底稿**：`output/latest_valuation.csv`（全字段固定顺序全中文底稿）
- **辅助产物**：`output/alerts.csv`（重点观察区间达标子集）、`output/latest_valuation.html`（本地全字段宽表速览，已开启 HTML 转义）

> 所有 CSV、HTML 与卡片长图产物均包含“报表生成时间”字段或抬头；输出文件被占用时自动退回带时间戳文件名。

---

## 3. 最容易出错的历史点

### 股票池文件名历史上改过

- 当前仓库实际文件名：`stocks.txt`
- 历史上旧名字：`股票池.txt`

遇到运行命令、同步失败或“找不到股票池文件”问题时，先核对当前目录与外部环境引用的文件名是否一致，不要只按旧对话猜测。

---

## 4. 主脚本流程与强耦合联动清单

大致执行流程：

1. 解析 CLI 参数：`--config`、`--pool`、`--skip-email`、`--force-email`；
2. 读取 YAML 配置并注入邮件环境变量（相对路径 `data_dir`/`output_dir` 固定相对于配置文件目录解析）；
3. **`validate_config` 启动前置校验**（阈值范围、策略模式、邮件必填项及缺失环境变量名），不合格立即退出；
4. 确保 `data/` 与 `output/` 目录存在，并获取 `data/monitor.lock` 非阻塞文件锁（已被占用则以退出码 `2` 退出）；
5. 连接 SQLite 并建表/平滑补列；
6. 读取并解析股票池（代码去重、代码-名称核对；单只异常跳过继续运行，全部无效才报错）；
7. 同步股票基础信息与估值历史（增量 UPSERT）；
8. 抓取多源现价（新浪批量→腾讯日线→东财日线 + 25% 跨源偏差校验）、行业、分红记录（严格 410 天窗口 + 双层去重）、股息率历史分位与样本窗口；
9. 计算估值分位、历史样本充足度（跨度/缺口/密度）、数据新鲜度、股息陷阱与临界买入价，汇总排序；
10. 输出全中文报表（含股票池告警）；
11. 抓取中证红利 / 沪深300 水温计（逐字段合并缓存并保留原字段时间戳）；
12. 清理旧长图并渲染最新 `valuation_card.html` / `valuation_card.png`；
13. 如启用邮件且未传 `--skip-email`，校验当轮指纹（防重复发送），通过带超时 SMTP 发信；成功后写入 `email_state.json`；邮件失败保留报表并以退出码 `3` 退出；
14. 在控制台打印产物路径、股票池告警、水温计、候选数及发信状态。

### 联动修改清单

这不是多模块解耦项目，改一处经常牵动多处：

- **修改低估判断 / 主看指标 / 拦截规则**时，同步检查：`suggest_primary_indicator`、`primary_indicator_percentile`、`assess_valuation_history_sufficiency`、`build_valuation_reason`、`build_conclusion`、`build_summary`、`compute_target_entry_price`、`render_email_content`、`test_monitor_stock_valuation.py`
- **修改输出字段 / 排序 / 显示格式**时，同步检查：`save_reports`、`format_percent`、`format_metric`、`format_optional_bool`、`render_email_content`

---

## 5. SQLite 缓存与数据口径

### 4 张核心表

- `symbols`：股票代码、名称、来源行、更新时间
- `valuation_daily`：PE(TTM) / PB 历史（优先百度“近十年”高密度数据，采用 `ON CONFLICT DO UPDATE` 增量保留，不删旧历史）
- `symbol_snapshot`：行业、现价、交易日、股息率、近 410 天每股分红、连续分红年数、股息率历史分位/中位数及样本起止区间、样本数、跨度年限
- `index_snapshot`：中证红利(`000922`) / 沪深300(`000300`) 快照及字段级时间戳（`close_updated_at`、`pe_updated_at`、`div_updated_at`）

> 排查“结果怪怪的”时，除了远端接口，还要核对 SQLite 缓存与报表里的 `数据状态`、`现价来源`、`现价交易日`、`估值最新日期`、`股息分位样本区间`。

### 当前 15 只防御高股息股票池与主看指标（`stocks.txt`）

- **PE(TTM) 为主（9 只）**：长江电力(`600900`)、川投能源(`600674`)、中国移动(`600941`)、宁沪高速(`600377`)、美的集团(`000333`)、格力电器(`000651`)、伊利股份(`600887`)、双汇发展(`000895`)、凤凰传媒(`601928`)
- **PB 为主（6 只）**：中国神华(`601088`)、中国海油(`600938`)、建设银行(`601939`)、招商银行(`600036`)、大秦铁路(`601006`)、上港集团(`600018`)

### 关键口径与安全闸门

- **strict / loose 模式**：`strict` 要求主指标分位 ≤ 配置阈值（默认 20%）**且**近 410 天已实施分红股息率 ≥ 配置阈值（默认 4.5%）；`loose` 仅要求主指标达标。
- **分红 TTM 口径**：统一如实标注为“**近 410 天已实施分红**”（取消 550 天超期兜底）；事件日优先**除权除息日**；按 `(完整报告期 YYYY-MM-DD, plan_type)` 合并修订记录，常规分红按 `(MM-DD, "regular")` 防跨年重叠，特别分红独立保留，同日同额不同事件绝不误合并；缺报告期记录通过 `record_uid` 区分同日事件并与常规分红打通 320~410 天去重。
- **股息率历史分位**：东财 `RPT_VALUEANALYSIS_DET` 加 10 年起始日期过滤并降序（`sortTypes=-1`）取近 2500 日，每次实时重算；报表输出样本起止区间与样本数，实际跨度不足 9.5 年时如实标注实际年限（不叫 10 年分位），不足 3 年/样本过少/终点过旧返回空值。
- **现价多源与偏差校验**：新浪批量行情（带交易所真实日期）→ 腾讯日线 `stock_zh_a_hist_tx` → 东财日线 `stock_zh_a_hist`；任一源无日期直接丢弃，与参考收盘价偏差超 `15%`（A股主板涨跌停 ±10% 叠加 5% 除权/跨日缓冲）丢弃并在报表运行警告区留痕；缓存分红回退时始终按新现价重算股息率。
- **行业数据源与告警**：优先东财数据中心 `RPT_F10_BASIC_ORGINFO` 批量获取（`EM2016`/`INDUSTRYCSRC1`），失败时回退 `stock_individual_info_em` 与 SQLite 缓存；若仍缺失则记录日志并在“本轮运行警告”汇总提示。
- **代码名称校验兜底与缓存**：按优先级 `基础代码表实时数据（stock_info_a_code_name） > 东财数据中心实时兜底（RPT_F10_BASIC_ORGINFO，同一次请求同时返回简称与行业供后续复用） > 本地 SQLite 缓存（stock_basic_cache，90 天内有效，超期废弃并告警）` 执行一致性校验；基础代码表成功时自动刷新本地缓存；仅当全部不可用时才输出“本轮未做代码名称一致性校验”。
- **水温计接口兼容**：优先调用 AkShare 1.20.44+ 新接口 `index_hist_csindex` / `index_value_csindex`，旧版自动回退 `stock_zh_index_*_csindex`，按日期升序取最新记录并展示数据日期。
- **本轮运行警告区**：报表 HTML、移动端卡片 HTML 与邮件正文统一汇总数据源降级、缓存沿用、行业缺失、未做代码名称校验、价格偏差丢弃、水温计缺失及长图未生成等事实与影响（无警告时不显示该区）。
- **估值历史截断**：百度估值“近十年”失败回退“全部”时，入库前按回看年限窗口截断超期旧数据，并在运行警告区留痕。
- **强制拦截闸门**：满足以下任一条件强制 `is_watch_candidate = False`：
  1. 当前主看 PE/PB ≤ 0（不跳过负值沿用旧正值）；
  2. 股利支付率 > 100%（股息陷阱）；
  3. 现价/估值过期（>14 自然日，或现价沿用缓存且 >5 天）、日期缺失或两者错位 >15 天；
  4. 历史估值样本不足（跨度 <3 年、中间缺口 >400 天或有效样本密度过低）。
- **“这只股票应该进观察区间却没进去”优先检查**：
  1. 主看指标到底是 PE 还是 PB；
  2. 分位是否低于阈值，当前 PE/PB 是否为负；
  3. 现价与来源是否正常（有无被 25% 偏差校验丢弃或无日期）；
  4. 近 410 天已实施分红是否为空，或是否触发了 `strict` 门槛；
  5. 是否被股息陷阱、数据过期/错位或历史样本缺口/不足拦截。

---

## 6. 邮件规则与环境变量部署（重要）

### 环境变量（公开仓库不存隐私）

邮箱地址与密码已全部移出 `monitor_config.yaml`，发信前必须设置：

| 环境变量名 | 是否必需 | 说明 |
| :--- | :---: | :--- |
| `STOCK_MONITOR_EMAIL_ADDR` | **必需** | 发件、SMTP 登录与默认收件邮箱地址 |
| `STOCK_MONITOR_EMAIL_PASSWORD` | **必需** | SMTP 授权码（如 QQ 邮箱 16 位授权码） |
| `STOCK_MONITOR_EMAIL_TO` | 可选 | 覆盖收件人列表，多个地址用英文逗号分隔 |

> **Cron / 非登录 Shell 部署提醒**：`crontab`、systemd timer 或计划任务**不会自动加载登录 shell 配置（如 `~/.bashrc`）**。在 Linux 服务器配置定时任务时，必须在 crontab 顶部、启动脚本内或 systemd `EnvironmentFile` 中**显式导出**上述变量，否则脚本将在启动校验阶段立即报缺失变量名并退出。

Windows PowerShell 持久化设置示例：

```powershell
[Environment]::SetEnvironmentVariable("STOCK_MONITOR_EMAIL_ADDR", "你的邮箱@qq.com", "User")
[Environment]::SetEnvironmentVariable("STOCK_MONITOR_EMAIL_PASSWORD", "你的16位授权码", "User")
```

### 发信行为与退出码

- `email.enabled=true` 且未传 `--skip-email` 时发信；先生成报表再发信，邮件失败不丢报表。
- **幂等防重**：按 `日期 + 策略模式 + 候选代码集合` 计算指纹写入 `data/email_state.json`。发信前先落盘 `status="pending"`，发信成功后标记 `status="sent"`，失败则标记 `status="failed"` 允许重试；同指纹已 `sent` 或上次停留在 `pending`（发信后异常中断）均跳过重发（`--force-email` 可强制重发，`--skip-email` 不写入状态文件）。
- **SMTP 超时**：默认 `15` 秒（可在配置 `email.timeout_seconds` 调整）。
- **退出码**：`0` 正常；`2` 已有实例持有运行锁；`3` 报表已保留但邮件发送失败；`1` 其他配置或运行异常。
- 邮件问题请分层排查：① 报表是否已生成 → ② 缺失环境变量报错 → ③ SMTP 超时/授权码/网络问题。

---

## 7. 常用命令

```powershell
# 安装依赖
python -m pip install -r requirements.txt

# 运行纯逻辑单元测试（零联网）
python -m unittest discover -s . -p "test_*.py" -v

# 仅生成报表与长图（不发邮件，不写 email_state.json）
python monitor_stock_valuation.py --config monitor_config.yaml --pool stocks.txt --skip-email

# 完整运行并发送邮件（需已设置邮箱环境变量）
python monitor_stock_valuation.py --config monitor_config.yaml --pool stocks.txt
```

> 说明：长图生成由 `monitor_config.yaml` 中 `report.generate_long_image` 显式控制（默认 `true`）；关闭时不生成也不警告，开启但浏览器不可用时会在报表与邮件运行警告区明确提示。Windows 本地若未下载 Playwright 独立 Chromium，脚本会自动回退本机 Edge 或 Chrome 渲染 `valuation_card.png`；Linux 环境如需长图，额外安装中文字体及 `python -m playwright install --with-deps chromium`。

---

## 8. 外部 Linux 服务器背景（仅供参考）

历史上本项目曾有外部 Linux 服务器部署（目录 `/opt/stock-monitor`，日志 `/opt/stock-monitor/cron.log`），以及仓库外的本地辅助批处理/部署文档。**这些 `.bat`、`.sh` 与 `DEPLOY_GUIDE.md` 均不在本 Git 仓库中**；如用户提及服务器上传不生效或定时任务问题，需先确认服务器实际文件、股票池文件名、是否已同步更新最新脚本及环境变量（见第 6 节）。

---

## 9. 协作原则与故障排查顺序

### 协作原则

- 先按当前仓库实际文件与运行方式判断，不要只靠旧上下文猜；
- 优先做小改动，围绕单脚本维护，不擅自拆模块或引入重型框架；
- 除非明确要求，不要修改或提交 `data/`、`output/`、`.claude/settings.local.json`、`__pycache__/`；
- 修改估值/分红/报表/邮件逻辑时必须检查上下游联动；
- 回答尽量直接给结论、原因和可执行命令。

### 默认排查顺序

1. 当前股票池文件名是否一致（`stocks.txt` vs 旧名 `股票池.txt`）
2. 配置阈值、模式与 `data_dir`/`output_dir` 是否正确读取
3. 是否被 `data/monitor.lock` 挡下（退出码 `2`）或 `email_state.json` 幂等跳过
4. 邮箱环境变量 `STOCK_MONITOR_EMAIL_ADDR` / `STOCK_MONITOR_EMAIL_PASSWORD` 是否在当前执行环境（含 cron）设置
5. AkShare / 新浪 / 腾讯 / 东财接口是否正常返回数据
6. 股票名称或代码是否错配被跳过（查看 `Pool Warnings` / 报表顶部提醒）
7. 现价是否被无日期或 25% 偏差校验丢弃，是否回退缓存
8. 分红近 410 天窗口是否为空或被去重
9. `strict` / `loose` 模式及安全闸门（负值、股息陷阱、过期、缺口/短历史）是否拦截
10. SQLite 是否沿用了旧缓存（核对各字段日期与 `数据状态`）
11. 输出文件是否因被占用写入了带时间戳的新文件
12. 若使用外部服务器，本地改动、依赖与环境变量是否已同步至服务器
