# API 优先级排队与突发额度庭

离线云原生 API 控制面模拟，裁定租户写请求的优先级、保障席位、突发借用、超时重试与完成回执。Python 3.11+ 标准库、SQLite，无真实网络代理和用量计费。

`priority` 管份额合同、动作成本及有期限的优先级例外；`queue` 管稳定请求身份、席位和执行租约；`budget` 管捐出份额、借用账本与归还回执。所有命令在 IMMEDIATE 事务中保存状态及原始裁决，重放逐业务表核对。

```sh
python -m flowcourt demo --db demo.sqlite
python -m flowcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

三个入口各有 normal/failure fixture；`demo` 按优先级、排队、借用、故障顺序运行。测试使用独立临时库并打印本仓模块路径。业务时刻固定于样例，真实身份认证与网关集成超出边界。

The `topology` and `forward` commands simulate directed links and full-table next-hop updates offline. `forward.install` replaces one router's table; `forward.trace` follows the currently installed tables and reports delivery, missing routes, down links, or loops. For example, `python -m flowcourt forward --db fabric.sqlite --fixture fixtures/forward_a_first.json` runs both synthetic subsystems and can be checked with `python -m flowcourt replay --db fabric.sqlite`.

The `cutover` subsystem makes table replacement executable while synthetic packets stay in flight. A plan tags every entry with a generation (`old`/`new`): each router keeps one whole base table covering every destination plus at most one extra entry holding a second generation for a single protected destination, and a base swap always replaces all destinations atomically in one transaction. Two mandates are supported:

- `continuous` (`fixtures/cutover_continuous_a_first.json`, `..._b_first.json`): one extra entry per router, ingress never closes. `advance` pre-installs the protected new entry, then each base swap waits on per-packet positions (not counts) until no old packet's remaining path still needs the entry being removed. `admit` keeps accepting both traffic classes on whichever generation has a complete path; `hop` moves each accepted packet one hop at a time on its pinned generation, so an atomic `trace` never represents a packet crossing a table change.
- `gate` (`fixtures/cutover_gate.json`): zero extra entries. The ingress closes, arrivals park as queued rows that are not accepted packets, old packets drain, both base tables swap in the quiet window, and the queue is admitted FIFO only when the gate reopens. A plan with no extra entry and no gate permission is rejected.

Withdrawn adjacencies turn the affected hop into `cutover_link_blocked` while preserving the walked prefix; control actions freeze until the link recovers and the packet resumes instead of restarting from its ingress. All decisions persist through the event ledger, so replaying events after a restart never double-commits a swap and never loses an in-flight packet:

```sh
python -m flowcourt cutover --db cutover.sqlite --fixture fixtures/cutover_continuous_a_first.json
python -m flowcourt replay --db cutover.sqlite
```
