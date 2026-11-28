# API 优先级排队与突发额度庭

离线云原生 API 控制面模拟，裁定租户写请求的优先级、保障席位、突发借用、超时重试与完成回执。Python 3.11+ 标准库、SQLite，无真实网络代理和用量计费。

`priority` 管份额合同、动作成本及有期限的优先级例外；`queue` 管稳定请求身份、席位和执行租约；`budget` 管捐出份额、借用账本与归还回执。所有命令在 IMMEDIATE 事务中保存状态及原始裁决，重放逐业务表核对。

```sh
python -m flowcourt demo --db demo.sqlite
python -m flowcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

三个入口各有 normal/failure fixture；`demo` 按优先级、排队、借用、故障顺序运行。测试使用独立临时库并打印本仓模块路径。业务时刻固定于样例，真实身份认证与网关集成超出边界。

`maintenance` 提供离线席位维护日历。维护窗口为左闭右开，有效预订会拒绝重叠派发。在维护开始前可以取消预订，业务回执与事件重放保留取消状态。

```sh
python -m flowcourt maintenance --db demo.sqlite --fixture fixtures/maintenance_normal.json
```

`traffic` 接收网关健康与容量观察，按当前观察批准单服务流量版本。`fleet` 可离线开通区域执行席，空闲席可退役，两者的事件都参与重放。

```sh
python -m flowcourt traffic --db demo.sqlite --fixture fixtures/traffic_normal.json
python -m flowcourt fleet --db demo.sqlite --fixture fixtures/fleet_normal.json
```

`ingress` 模拟边缘会话。开会话时消耗实际发布的目标配额，后续请求受网关观察健康状态约束，关闭会话归还分配。可运行 `python -m flowcourt ingress --db demo.sqlite --fixture fixtures/ingress_normal.json`。

`capacity` 用实际在役执行席观测区域容量，并对尚未超出有效期的等待样本生成扩容建议。可运行 `python -m flowcourt capacity --db demo.sqlite --fixture fixtures/capacity_normal.json`。

扩容建议按采购目录签下接替承诺，而非只按等待量减在役总量。`fleet topology` 登记席位所属故障域与可承载分片，`fleet primary` 登记主席；`capacity catalog` 登记新席目录，每席有成本与到货时长。`capacity recommend` 对每种单域断开逐一推演，按成本枚举采购组合，只有同一席在所有互不相争的故障下都不被重复许给两个分片时才采纳。回执带 `evidence`：每种故障的全程执行次序、被切断的席以及最终摆位。

- `mode=independent`：主席仍在线的分片保持原位，被影响分片按预先签定的名字独立行动，承诺互不借位；本域故障须额外采购，因为 A 失效时 X 唯一可去的 b-xz 仍在跑 Z。
- `mode=centralized`：允许集中切换，例如 A 失效时先把仍存活的 Z 从 b-xz 移到 c-z（ordering 0），再接上 X、Y（ordering 1），可兑现零采购。证据同时给出可执行次序：先接上 Z 再交出 b-xz，不是事后摆位。

`capacity contract` 把一份建议落成 `takeover_contracts`、`failure_commitments` 与随单到货的 `capacity_orders`，不静默改换正常期主席。`capacity execute` 按合同底座逐故障干跑并记录 `takeover_runs` 回执；某个故障若缺少任何一个受影响分片的有效承诺，即报告 `contract_unfulfillable`。`fleet retire` 撤掉在役席后，下一次 `recommend` 撤下依赖该席的承诺（centralized 连同一序列整体作废，independent 只撤该条），并重新给出真正可买的最小组合。

```sh
python -m flowcourt capacity --db demo.sqlite --fixture fixtures/capacity_takeover.json
python -m flowcourt capacity --db demo.sqlite --fixture fixtures/capacity_centralized.json
```

两份 fixture 从同一在役样本出发：`centralized` 买 0 席，`independent` 买 1 席。随后退役 c-z 并重新采样，缺 Z 备位时即使目录里的 X 席仍可采购，也只能报告 `contract_unfulfillable`。
