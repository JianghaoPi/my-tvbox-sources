# CNB 默认入口启动缓慢调查（2026-12-07）

结论：当前证据不支持“源内容变多，JSON 解析需要 5–10 分钟”。更强的嫌疑是上次维护改变了默认源及其启动依赖：电视虽从 CNB 取配置，仍要从 GitHub 下载 qist 的顶层 JAR；默认首页还使用 GitHub 上的 JS 引擎和规则。在用户明确反馈家庭 GitHub 网络不佳的条件下，这条链路值得优先验证。尚未取得电视日志，不能宣称已确认具体阻塞请求。

用户现场：FongMi 魔改版，版本未知；入口为 CNB 的 `output/aggregate.json`；启动后转圈，尚未进入首页，通常等 5–10 分钟。调查只读抓取公开配置和客户端源码，没有执行上游 JAR/JS、连接电视或验证播放。原始测量、哈希与提交记录见 [机器可读证据](startup-analysis-2026-12-07.json)。

## 1. 当前配置并不大，而且比维护前更小

| CNB 版本 | 配置字节数 | 站点数 | 顶层 JAR 来源 / 默认首站 |
| --- | ---: | ---: | --- |
| `c4d46d4^`，修复前 | 91,245（89.1 KiB） | 301 | 肥猫图片地址 / `csp_Douban` |
| `c4d46d4`，11 月 19 日修复 | 62,054（60.6 KiB） | 163 | GitHub qist JAR / JS 豆瓣 |
| 12 月 7 日线上产物 | 62,319（60.9 KiB） | 162 | GitHub qist JAR / JS 豆瓣 |

- 当次维护新增/恢复了多个独立源，但默认入口反而减少约 32% 的字节数、约 46% 的站点数。
- `scripts/update.py:565–593` 选择一个完整配置：在线优先，再按 `aggregate_prefer` 排序。当前第一优先为 qist；其余 11 个源是多仓订阅的可选项，不会因为仓库里存在就全部进入 aggregate。
- 最新线上 `status.json`：CNB 为 `2026-12-07 11:01:18`，GitHub 为 `2026-12-07 06:11:11`（UTC+8）；两边均报告 qist、162 站点、12/12 配置及 JAR 文件头检查通过。此次取回的 GitHub aggregate 为 62,325 字节。
- 调查主机对 CNB JSON 做纯解析，记录到证据文件的一组均值约 0.33 ms/次（CPython，5 组 × 1,000 次）。这只能说明桌面纯 JSON 解析的量级，不能代表电视的 Java 反序列化、数据库、JAR 初始化或界面耗时。

站点数会增加配置对象、内存、菜单和全源搜索的工作量，但当前读取的 FongMi 主线代码没有在启动时逐个请求这 162 个站点。不能把“12 个维护源”或“162 个站点”乘以每站超时来解释启动。

## 2. CNB 入口保留了 GitHub 启动依赖

| 资源 | 实际地址 | 本次完整下载大小 | 作用 |
| --- | --- | ---: | --- |
| aggregate JSON | `cnb.cool/Going.Merry/my-tvbox-sources/-/git/raw/main/output/aggregate.json` | 62,319 B | 配置入口 |
| 顶层 JAR | `raw.githubusercontent.com/qist/tvbox/master/jar/spider.jar` | 1,777,940 B（1.70 MiB） | 配置阶段加载并初始化 |
| 默认首页 JS 引擎 | `raw.githubusercontent.com/qist/tvbox/master/lib/drpy2.min.js` | 111,826 B | JS 豆瓣首页 |
| 默认首页 JS 规则 | `raw.githubusercontent.com/qist/tvbox/master/js/drpy.js` | 14,134 B | JS 豆瓣首页，继续请求豆瓣服务 |

当前 162 个站点中，40 个站点的配置含 `raw.githubusercontent.com` 引用；这不意味着 40 个全部在启动时请求。没有保存其他首页选择时，首站是 `drpy_js_豆瓣`；客户端已有首页选择时会优先恢复该选择。

仓库目前只保存解码后的 JSON 快照，并把相对资源补成上游绝对地址（`scripts/update.py:172–186`）；它没有同步这些 JAR/JS。CNB 改写的是本仓库订阅和自建直播 URL，不等于依赖全部迁至 CNB。

调查主机本次 CNB 配置完整读取约 0.42 s、qist JAR 约 0.36 s。这是调查环境的一次测量，可能受代理/缓存影响，不能证明家庭电视访问这些地址快，也不能据此排除家庭网络问题。

## 3. FongMi 哪一步会挡住首页

核对的是 FongMi 官方 `fongmi` 分支提交 `cdc311120b03c310f8b475ae89108b6e178a052d`。取回的相关源码均与该提交树的 Git blob 哈希匹配。它用于解释机制，不能代替未知魔改版本的源码或日志。

```mermaid
flowchart TD
    A[从 CNB 下载 aggregate JSON] --> B[读取配置字段]
    B --> C{顶层 JAR 缓存与 MD5 匹配?}
    C -- 否 --> D[从 GitHub 下载约 1.70 MiB JAR]
    C -- 是 --> E[加载 DEX 并运行 Init.init]
    D --> E
    E --> F[完成配置回调并显示主界面]
    F --> G[加载当前首页内容]
    G --> H[若仍是默认 JS 豆瓣: 加载 GitHub JS 和规则并请求豆瓣]
```

- [HomeActivity.java](https://github.com/FongMi/TV/blob/cdc311120b03c310f8b475ae89108b6e178a052d/app/src/leanback/java/com/fongmi/android/tv/ui/activity/HomeActivity.java#L231-L260)：启动加载配置；配置成功或失败回调才调用 `showContent()`。当前主线把首页内容加载与整个主界面进度分开。
- [VodConfig.java](https://github.com/FongMi/TV/blob/cdc311120b03c310f8b475ae89108b6e178a052d/app/src/main/java/com/fongmi/android/tv/api/config/VodConfig.java#L183-L226)：配置解析中同步调用顶层 `parseJar`，随后建立站点列表并选择首页。没有逐站初始化全部爬虫。
- [JarLoader.java](https://github.com/FongMi/TV/blob/cdc311120b03c310f8b475ae89108b6e178a052d/app/src/main/java/com/fongmi/android/tv/api/loader/JarLoader.java#L66-L128)：匹配 MD5 时用本地 JAR，否则下载；随后创建 `DexClassLoader` 并调用 JAR 的 `Init.init`。即便 JAR 已缓存，初始化本身仍需运行。
- [BaseConfig.java](https://github.com/FongMi/TV/blob/cdc311120b03c310f8b475ae89108b6e178a052d/app/src/main/java/com/fongmi/android/tv/api/config/BaseConfig.java#L110-L135)：配置加载返回后才完成回调，未在此设置一个覆盖整条加载链的统一超时。
- [OkHttp.java](https://github.com/FongMi/TV/blob/cdc311120b03c310f8b475ae89108b6e178a052d/catvod/src/main/java/com/github/catvod/net/OkHttp.java#L211-L219)：设置连接、读、写超时；这不等于整个下载必须在同一时限内结束。慢速持续传输、连接尝试或上游代码自己的请求可能累积等待，但本次没有证明具体重试次数或 5–10 分钟的精确构成。
- [SiteViewModel.java](https://github.com/FongMi/TV/blob/cdc311120b03c310f8b475ae89108b6e178a052d/app/src/main/java/com/fongmi/android/tv/model/SiteViewModel.java#L60-L75) 和 [SiteApi.java](https://github.com/FongMi/TV/blob/cdc311120b03c310f8b475ae89108b6e178a052d/app/src/main/java/com/fongmi/android/tv/api/SiteApi.java#L127-L145)：首页内容只针对当前站点加载。

因此，“连主界面都没出来”更指向入口请求、顶层 JAR 下载或初始化；“主界面出来但推荐一直转圈”则更指向当前首页的 JS/规则/接口。魔改版可能把两段进度合并，需要现场日志确认。

qist 的 JAR 在 11 月 30 日、12 月 2–6 日均有更新提交；当前配置里的 MD5 与本次下载内容一致。因此缓存不能保证长期绕过 GitHub：配置更新导致 MD5 变化时会重新下载。仅 JSON 自动提交、空白变化或未变化的 MD5，并不意味着必然重下 JAR。

## 4. 为什么自动维护显示正常，却仍可能启动慢

`check_spider` 只检查配置可解码、顶层 JAR 的 ZIP 文件头可读，且检查发生在 CI 环境。它没有完整测量电视上的 JAR 下载、DEX 加载、`Init.init`、首页 JS/规则/接口，也没有在家庭运营商网络里运行。`status.json` 已明确标为 `config_and_spider_header_only; playback_not_tested`。

所以当前 12/12 是有限范围的可达性检查，不能作为启动速度或播放可用性的证明。仅减少维护源数量或清理历史 JSON，不会消除当前 qist 的 GitHub 顶层依赖。

## 5. 最省事的现场验证

保留原地址，把电视配置临时改成现有 CNB 潇洒入口：

```text
https://cnb.cool/Going.Merry/my-tvbox-sources/-/git/raw/main/output/xiaosa.json
```

本次在线核验它有 113 个站点，JAR 从 `aly2.tuchuangyun.top` 获取；与 qist JAR 的 1,777,940 字节完全一致，MD5 均为 `eed94600331e52c853b7d62f621967c8`，SHA-256 均为 `3e8bc9714dbe38248a7482c75b0b8f2f1aedd0da8c26a9ac167cf53b062c1795`。其默认首页为 JAR 的 `csp_Douban`，没有前述两条 GitHub 首页 JS 地址。这是现成的诊断候选，未验证家庭可达性和播放。

1. 在同一家庭网络，记录原 aggregate 从打开 App 到主界面可操作、再到首页内容出现的两个时间。
2. 切到上述地址后关闭并重新启动 App，记录首次和第二次的两个时间；尽量用相同的完全退出/重新打开方式。保留缓存即可，分别记录冷暖情况。
3. 如果明显改善，支持“原默认配置的依赖路径/首页选择”这一方向；这仍不是严格单变量实验，因为站点表和首页也变了。
4. 若仍慢，下一步看确切客户端版本和启动日志，区分 CNB 获取、JAR 下载、JAR 初始化、客户端额外检查。也可在仍用原 aggregate 的情况下把首页切至“本地·视频”：若只改善推荐区而启动仍慢，继续优先看顶层 JAR。

需要精确归因时，制作保持原 162 个站点、规则、首页全部一致的对照配置，仅把顶层 JAR 指向已核验相同字节的地址；另一组保持顶层 JAR 不变，仅切换首页。每组单独记录冷热启动。对照资源必须在测试时重新核验哈希，不能长期假定两个可变 URL 永远相同。

## 6. 后续优化方向

优先处理启动必需依赖，而不是大幅删站：

1. 以电视对比结果选择适合家庭网络的完整默认配置，保留其他源供切换，继续保持 JAR 与站点规则一致。
2. 若保留 qist 作为默认，把必需的 JAR、JS、规则作为配套快照同步到 CNB，并把配置引用改成同平台地址。需校验完整内容/MD5、保留相对路径语义和回退，原子发布相互匹配的一组文件；不能只做域名字符串替换。JS 动态引入的其他资源也需单独盘点。
3. 为默认配置增加启动依赖清单与完整下载耗时，区分 CI 可达、家庭网络验证、JAR 初始化和首页可用。现有文件头检查继续保留其明确边界。
4. 轻量入口可以作为第二阶段优化，减少不常用站点、非必要壁纸和直播条目；但只留下十个站点而仍引用同一个 GitHub JAR，仍可能原样卡在启动阶段。

本轮只新增调查文档和证据 JSON；未修改默认选择、生成脚本、线上产物或推送仓库。
