# API 优先级排队与突发额度庭

离线云原生 API 控制面模拟，裁定租户写请求的优先级、保障席位、突发借用、超时重试与完成回执。Python 3.11+ 标准库、SQLite，无真实网络代理和用量计费。

`priority` 管份额合同、动作成本及有期限的优先级例外；`queue` 管稳定请求身份、席位和执行租约；`budget` 管捐出份额、借用账本与归还回执。所有命令在 IMMEDIATE 事务中保存状态及原始裁决，重放逐业务表核对。

```sh
python -m flowcourt demo --db demo.sqlite
python -m flowcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

三个入口各有 normal/failure fixture；`demo` 按优先级、排队、借用、故障顺序运行。测试使用独立临时库并打印本仓模块路径。业务时刻固定于样例，真实身份认证与网关集成超出边界。

`probe` records completions or timeouts for a synthetic offline service. `slo` evaluates a configured nearest-rank percentile of completions and reports timeout coverage separately. Try `python -m flowcourt slo --db service.sqlite --fixture fixtures/slo_normal.json` and replay the same local database.

`rollout` 离线发布验收把 ingest、shape、archive 三段探针裁决成可执行的放行单。三份采集方没有共同请求编号，因此主裁决不靠逐段百分位相加，而是用一次深度优先搜索枚举整批的每一份完整解释：每条候选请求链各取一条三段探针，前向相邻 `at` 间隔都落在 18–23（两端包含），每份解释把三段全部探针各用一次、绝不让同一探针为两条链作证；逐链合计 latency 后再取最近秩百分位。只有每一份可行解释都不越限才写 `release_granted`，任一解释越限即 `release_shelved` 并在收据里留存可重现的越界路径集合。没有完整分配时拒绝发放行单。

两种委托：`anonymous` 只授权阶段探针，禁止携带任何跨段链凭据；`witnessed` 可受理采集方签发的跨段链见证，先登记见证的三条实际探针（校验批次、实测窗口与时间间隔，见证之间抢占同一探针即整单拒绝），再对剩余探针枚举，剩余解释全部达标才放行。凭据登记与发布写入在同一 IMMEDIATE 事务同成同败，重试同一 `event_id` 返回原收据。

```sh
python -m flowcourt probe --db rollout.sqlite --fixture fixtures/stage_probes.json
python -m flowcourt rollout --db rollout.sqlite --fixture fixtures/rollout_accept_anonymous.json
python -m flowcourt rollout --db rollout.sqlite --fixture fixtures/rollout_accept_witnessed.json
python -m flowcourt replay --db rollout.sqlite
```

种子夹具里三段单阶段 `slo` 都报 met（各段 p75=1），但匿名验收仍因存在 `[3,3,12,21]` 这类整批越界解释而搁置；登记 `i4 → s4 → a4` 见证后，剩余九条探针的任何解释 p75 都是 3，见证委托才真正放行。
