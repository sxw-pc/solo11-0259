# API 优先级排队与突发额度庭

离线云原生 API 控制面模拟，裁定租户写请求的优先级、保障席位、突发借用、超时重试与完成回执。Python 3.11+ 标准库、SQLite，无真实网络代理和用量计费。

`priority` 管份额合同、动作成本及有期限的优先级例外；`queue` 管稳定请求身份、席位和执行租约；`budget` 管捐出份额、借用账本与归还回执。所有命令在 IMMEDIATE 事务中保存状态及原始裁决，重放逐业务表核对。

```sh
python -m flowcourt demo --db demo.sqlite
python -m flowcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

三个入口各有 normal/failure fixture；`demo` 按优先级、排队、借用、故障顺序运行。测试使用独立临时库并打印本仓模块路径。业务时刻固定于样例，真实身份认证与网关集成超出边界。

`volume` manages bounded local byte images and named storage pools. `snapshot` captures independent full images, verifies bytes on read and restores into a new volume subject to the destination quota. `python -m flowcourt volume --db demo.sqlite --fixture fixtures/volume_normal.json` runs both command families with replayable receipts.

`volume install` batches up to six maintenance patch tickets. Each ticket names the offset it may read, the byte originally approved there, and the offset it may write. An `original` license may be re-ordered so every ticket's approved read holds at the moment it actually runs; a `recompute` license runs the submitted sequence and copies the byte read at each turn. Commits are simulated on a private candidate image, so `volume read` only sees a whole pre- or post-batch image. One batch advances the revision once, a retry returns the original receipt, and `volume_install_receipts` records each ticket's actual read and write bytes for replay.
