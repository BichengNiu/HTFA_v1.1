# 数据管线约束

## 存储与发布

- 所有新增指标必须先写 `htfa/monitoring/uae/assets/uae.duckdb`，再经来源 `merge()` 从库写入 `htfa/monitoring/uae/assets/阿联酋.xlsx`。禁止绕过数据库直接改指标数值；指标字典只在合并时同步。
- 数据库中的来源事实、明细、能源事实和报告快照用途不同，不能因页面未直接展示就删除。是否用于图表、指标卡、计算输入、下载或仅作核验须分别判断。
- Excel 仍包含来源作业未覆盖的历史指标，发布流程校验工作簿后原子写入 `report` 表；不得将其当成可随意删除的临时文件。
- 页面只读已发布快照。缺库、无效发布或误放入 Git LFS 指针时明确报错，不在页面初始化表、采集或发布。
- 维护作业持有发布锁，在候选数据库与工作簿上执行；每来源失败或超时恢复该来源完整检查点，成功来源可继续。最终校验失败保留生产文件；数据库与 Excel 成对安装。
- 历史完整性按业务主键、工作表、指标名、重名出现次数和观察期验证；拒绝旧键消失、旧非空值被清空、来源末期倒退。总行数相同或最早／最晚日期不变不代表历史完整。
- CBUAE、外籍劳工按主键合并，短缓存不得整表替换历史；响应未覆盖的旧键及旧有效值的来源必须保留。
- 停用指标以 `retired_indicators.json` 为维护名单，先入 DuckDB，再按指标名合并删除工作簿列和字典；活动与退役来源以 `source_registry.py` 为准，不从历史报告恢复来源。Cloudflare、Comtrade设备／汽车、RTA、Salik及GFS均不参与自动或手动总控更新。
- 正式源表仅保留页面所需指标；同一原件中计算和核验所需的辅助字段仍保留。外籍劳动力只更新尼泊尔含再入境与孟加拉国许可，不请求菲律宾DMW或计算三国代理；停用采集器、派生生成器与旧解析代码均已移除，仅保留退役名单和防回流校验。年度／季度／行业分析所需数据继续保留。
- 范围精简使用 `python -m htfa.monitoring.uae.jobs.prune_unused --publish`；先在候选中按明确退役清单修改，再对所有保留事实和报告值作双向逐值比较。常规更新的历史完整性防线不接受精简豁免。
- 文件压缩使用 `python -m htfa.monitoring.uae.jobs.compact_database` 预检，使用 `--install` 安装已验证且更小的本地副本，或以 `--publish-release` 压缩当前正式 Release。压缩逐表双向校验全部记录、约束、索引和视图，并沿用 Release 并发校验。Excel 文件直接沿用。

## 资产归属与原件保留

- UAE 资产统一存于 `htfa/monitoring/uae/assets/`；UAE 页面、能源保供与维护作业共享模块契约中的默认路径。`HTFA_UAE_DATA_DIR` 只用于维护候选目录，不改变在线页面生产库位置。
- 根目录不保留旧 UAE 数据入口或双读路径。正式数据库使用Git LFS发布；独立部署、Docker挂载与清理保护必须使用模块资产位置。
- `raw/`、密钥与本地研究数据不入 Git 或镜像。有效来源仍需读取的原件不因事实入库而删除；不参与当前统一更新的停用来源、独立研究资料和旧诊断输出，可以按用户明确指令清理。
- 清理范围必须同时核对自动与手动更新入口及辅助依赖，不把季度、年度来源因未列入每日调度而删除。有效来源的离线更新仍按完整清单校验，不用缺失原件拼出不完整历史；清理后核对生产数据库／工作簿未变。

## 来源与完整性

- 在线失败不得使用未知版本旧缓存冒充成功。`--skip-download` 是显式离线读取；原始件、缓存、清单、备份、日志及凭据不入 Git。
- 下载清单指定的分片必须齐全；执行源版本、内容哈希、大小、记录数、唯一键及字段校验。下载临时文件校验后原子替换，失败保留上次有效输入。
- 海关航空按当前完整清单下载，支持断点续传，校验响应长度和 gzip CRC；缺分片拒绝入库。PortWatch 核验发布者、权限、图层、版本和前后全量 ID 集合，分批成功不能代表整源成功。
- WAM 累计值与跨日区间不得分摊为虚构单日值；本地 CSV 缺失时只从校验通过的发布历史续采，不从空历史补造事件。
- 业务缺失保留为空值，不以零填充。月末标签不表示事件已覆盖完整月份；运行时间不替代实际观测日期。未接入来源不得用其他表的新日期或不同口径背书。
- 能源事实存于同一数据库的 `energy_supply` schema。采集港口、通道和 AIS 时保留完整交付与来源新鲜度校验；日快照不代表连续船位覆盖。
- 能源页面直接使用日度事实与逐船观测；不再派生或发布“月度_能源港口／通道／船舶”副本。原始事实、完整历史、地图、附带表格及下载保留。
- UAE 经济监测和能源保供共用 `source_portwatch.py`。能源候选快照使用本轮已验证的 UAE 港口和全球通道事实，区域其他港口由同一采集器补齐，并校验与 UAE 港口的源版本一致。能源各类写入单独检查历史覆盖，失败保留上次数据。

## 特殊指标口径

- CBUAE 企业部门未单列商业及工业部门时，按已核实恒等式“私人企业 Corporate − 其他金融企业 Other Financial Corporations”推算；保留的非居民私人企业、个人及政府存款取对应非居民块。
- Emsteel 指标是 AED/吨、不含 VAT 的 EXW 名义公开报价汇编，不是市场成交均价，也不保证各月规格完全相同。不得混接不同交货条款或对冲突报价自行平均。
- Quanto 仅取 `emsteel-xw` 的 `published` 记录，拒绝重复月份并排除 `excluded`；缺月只允许有明确原文依据的报价差额、不变价回溯或同文汇率折算，不插值、静默前填或填未来月份。
- Emsteel 的来源 URL、原文哈希、原币、汇率和质量标记先入库，写表时保留批注。须区分直接报价、差额／沿用推算、口径／年份推断、汇率折算、第三方汇编及第三方均值；保留报价冲突与优惠安排变化的限制。
- WDI 海合会比较使用六国简单平均，缺任一国留空，不变样本平均、不加权、不插值；现价金额和实际增速分开，三产业占比不强制归一到 100%。
- MOET 必需品价格以官网迪拜发布日期、商品和门店为键，完整快照追加到 `detail.moet_prices`。`detail.moet_price_publications` 保存发布与采集来源，历史缺失的采集时间留空。`日度_MOET必需品价格` 从库里汇总报价、商品和门店覆盖量。官网日期未变化时保留既有快照。

## 调度与远端验证

- Data.Dubai 门户和 API 仅从阿联酋境内访问。DED、DLD 和迪拜海关航空运单固定在本机采集，不接受 `HTFA_UAE_CLOUD_SOURCES` 覆盖，也不在 GitHub Actions 运行代理、预检或 API 扫描。其他来源仍可按原有验证流程调整。
- 历史数据使用 UAE 本机从官方门户取得的完整 CSV（或官方 CSV 分片），走现有原始数据校验、DuckDB、Excel 与 Release 快照流程；不把 API 样本或原始 CSV 推送到仓库。三个数据集共享每账号每周 100 次，按首次生成令牌起每七天重置；生产请求遇到 429 立即停止，不自动重试或拆页。
- 增量尚未启用。先在 UAE 本机准备官方 DLD 交易 CSV，通过本机环境变量 `DATA_DUBAI_PROD_ACCESS_TOKEN` 提供令牌后运行一次：
  `runtime\python.exe -m htfa.monitoring.uae.jobs.data_dubai_dld_pilot --uae-local --official-csv "D:\HTFA\DLD_Transactions_ALL.csv" --date YYYY-MM-DD`。
  日期选 CSV 覆盖的已结束交易日。最多请求一页（25 行），比较交易编号、登记日、交易类别及金额，只输出计数和匹配状态。匹配不证明全量、修订或删除覆盖；不写入 DuckDB，不发布。
- MOET 由现有 HTFA Windows 日更任务采集。使用 **Diagnose UAE source endpoints** 的 `verify_updates` 和 `verify_sources=moet_prices` 验证官网完整快照。已有 Release 首次接入时从校验通过的 Git LFS 数据库合入 MOET 历史，再从同一数据库生成工作簿和报告。维护作业可用 `publish_snapshot --moet-only` 单独更新该来源，沿用 Release 基线及并发校验。

- `.github/workflows/energy-supply.yml` 在迪拜时间每日 09:00 执行；17:17 检查当天是否有真实成功的发布任务，无成功记录才补跑。GitHub 调度可能延迟，不能保证准点。保活工作流独立运行。发布前必须通过三个采集器、回滚和质量策略的回归测试。
- DED、DLD、迪拜海关航空运单由 Windows 计划任务 `HTFA Local Data Refresh` 每日迪拜时间 10:00 执行 `tooling/scripts/refresh_data_dubai.ps1`。任务使用已保存的 Git Credential Manager 凭据，需本机联网且任务账号已登录。候选快照、结果日志和临时文件分别位于项目内的 `data/DataDubai/snapshot/`、`data/DataDubai/results/` 和 `data/DataDubai/tmp/`。两个发布入口均使用最新 Release 作为基线，远端基线变化时重新采集。
- 更新范围以 `source_registry.py`、`daily_refresh.py` 为准。能源更新必须实际采集，不以重算旧事实宣称完成在线更新；部分成功须明确列出失败来源，全部失败不发布。
- 每次从公开 GitHub Release `htfa-data` 的最新快照继续，保留源级回滚及历史完整性校验。使用一个 ZIP 打包完整 DuckDB 和对应 Excel；附件名包含 SHA-256，发布后核对 GitHub 返回的大小和摘要，再清理同一 Release 中的旧快照附件。下载时重新计算摘要。
- 首次迁移在 GitHub Actions 手动运行 **Daily UAE and energy supply refresh**，勾选 `bootstrap` 从已验证的 Git LFS 基准初始化。此后计划任务自动发布，`remote-verification.json` 记录远端校验结果。发布使用工作流内置令牌。
- Streamlit Community Cloud 自动读取公开 Release。独立部署可设置 `HTFA_RELEASE_SNAPSHOT=1` 启用；页面重跑时每五分钟最多检查一次版本。下载失败时继续使用当前进程最近验证的快照。首次迁移前可读取仓库基准。

### 数据更新验收

- 每次成功发布输出 `indicator-periods.json`，以 report.observations 中真实非空有限数值计算逐指标最新观察期；空白日期不能代表已更新。
- `source-attempts.json` 从共享 DuckDB 的 `meta_source_runs` 读取统一的 `daily/<source>` 状态，区分 cloud/windows、最近尝试与最近成功；失败的原始数据回滚，成功发布的候选保留失败状态记录。尚未执行的来源不伪装成成功。
- 世界银行 Pink Sheet 迪拜价格作为独立来源保存，不修改 IMF 序列。图表仅在 IMF 最新有效观察期之后展示明确标注的参考点；IMF 新数据发布后参考点自动退出缺口展示。石油收入仍使用 EIA Brent 与 OPEC 产量。
- PortWatch 分别检查港口和海峡自然月的节点/日期完整性；单指标缺失值不当作零。WAM 月度 sitemap 缺少应覆盖的出版日期时保留历史，不新增无证据的零记录。

- 2026-12-10：FCSC 与 MOET 在隔离的 GitHub Actions 运行 [48532151307](https://github.com/BichengNiu/HTFA_v1.1/actions/runs/48532151307) 中完成真实在线采集、工作簿合并和历史校验。两者与已验证的 Baker Hughes 统一默认云端更新。Windows 日更保留 DED、DLD、海关航空、OPEC；旧本机代码需同步 main 方能采用新分工。FCSC 观察期截至 2026-06、MOET 最新源端出版日 2026-11-13，云端迁移不代表源端已经公布更晚观测。
