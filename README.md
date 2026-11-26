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
