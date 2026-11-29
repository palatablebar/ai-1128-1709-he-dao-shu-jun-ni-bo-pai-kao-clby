# 签发和排查

1. `GET /api/inbox` 确认隔离原因，`GET /api/model/backcheck` 检查历史表现。
2. `GET /api/plan` 获取待签发计划。在候补和留置中抽查单据去向，核对 `opening = used + remaining + reserved`。
3. 按预览内容原样提交 `budget` 和 `document`，把读到的登记 `version` 填入 `expected_version`。`operator` 填当班签发人。重新提交同一份计划返回原版本和 `replay=true`，使用旧台账请求签发另一份计划返回 409。
4. `GET /api/releases/版本号` 读取实际落库结果。生成 CSV 可用 `docker compose exec -T app python -m bargebill.cli plan --export /tmp/plan.csv`。导出包含签发范围外的候补和留置行。
5. 结算：签发后 `GET /api/releases/{version}/settlement` 读实绩结算预览，核对实占、扣时、计责与超时；`POST /api/settlements` 提交 `release_version`、`cutoff`、`document`、`expected_version`、`operator` 生成结算单。同一实绩快照重提返回原结算单。截止后收到的实绩或停航记录转为补结单，只结算尚未结的单据，旧结算单保持原样。`GET /api/releases/{version}/settlement/reconciliation` 按实占、扣时、计责汇总对账，`GET /api/releases/{version}/settlement.csv` 导出逐行对账。
6. `POST /api/settlement-inputs/check` 校验外部实绩或停航文本（body `kind` 为 `actuals` 或 `stoppages`）；`POST /api/settlement-inputs` 录入实绩或停航（同一快照重复提交记为重试，同键不同值挂起冲突，不覆盖既有实绩）。`GET /api/settlement-inputs` 读已载入数量、隔离行与同类回验可用性。
7. `docker compose down` 停止服务。卷 `register` 保留签发版本，本地服务监听环回地址，适合演练和评测。
