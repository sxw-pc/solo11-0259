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

`diagnostic attach` registers an offline end-to-end meter. `diagnostic measure` returns only pass/fail and persists the reading. `python -B -m flowcourt diagnostic --db diagnostic.sqlite --fixture fixtures/diagnostic_fault_1.json` exercises an isolated failure and restoration with four meters and fixed forwarding tables.
