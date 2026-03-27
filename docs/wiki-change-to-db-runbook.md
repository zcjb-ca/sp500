# Wiki Change to DB Runbook

## 目的
当维基百科 S&P 500 成分股发生变化，并由 `.github/workflows/update-sp500.yml` 检测到变更后，按本流程从 CSV 更新一直推进到数据库。

## 触发条件
- `Check S&P 500 Components`（`update-sp500.yml`）检测到 `sp500.csv` 有变化。
- Telegram 收到「S&P 500 成分股变动」通知。

## 标准操作步骤
1. 运行 `sp500.ipynb`，更新 `sp500.csv`。
2. 手动更新 `sp500_changes_since_2019.csv`（如有必要）。
3. 运行 `sp500_historical.ipynb`，生成新的 `S&P 500 Historical Components & Changes(<MM-DD-YYYY>).csv`。
4. 修改 `PIT to Ticker Delta.ipynb` 中历史文件输入路径，指向第 3 步新文件；重新运行以更新 `sp500_changes_since_2019.csv`。
5. 提交并推送代码，触发 `.github/workflows/sync-universe-db.yml` 生成 SQL。
6. 人工审核 SQL；确认无误后，执行 `.github/workflows/apply-universe-sql.yml`。

## 执行细则（GitHub Actions）
### A. 生成 SQL
- 推送后会自动触发：`Generate Universe SQL Diff`（`sync-universe-db.yml`）。
- 产物是 artifact：`universe-sql-diff-<run_id>`，包含 `sql/universe_diff.sql`。

可选 CLI 查询：
```bash
gh run list --repo zcjb-ca/sp500 --workflow sync-universe-db.yml --limit 5
gh run view <run_id> --repo zcjb-ca/sp500
```

可选 CLI 下载 SQL：
```bash
mkdir -p /tmp/universe-sql
gh run download <run_id> --repo zcjb-ca/sp500 -n universe-sql-diff-<run_id> -D /tmp/universe-sql
sed -n '1,240p' /tmp/universe-sql/universe_diff.sql
```

### B. 手动执行 SQL（强制人工确认）
- 执行 workflow：`Apply Universe SQL Diff`（`apply-universe-sql.yml`）。
- 参数要求：
  - `run_id`: 第 A 步成功生成 SQL 的 run id。
  - `confirm_apply`: 必须精确填写 `APPLY`。

CLI 触发示例：
```bash
gh workflow run apply-universe-sql.yml \
  --repo zcjb-ca/sp500 \
  --ref main \
  -f run_id=<run_id> \
  -f confirm_apply=APPLY
```

## 提交前检查清单
- [ ] `sp500.csv` 已更新。
- [ ] `sp500_changes_since_2019.csv` 已按本次变更更新。
- [ ] 新的 `S&P 500 Historical Components & Changes(<MM-DD-YYYY>).csv` 已生成并确认。
- [ ] `PIT to Ticker Delta.ipynb` 的输入文件路径已切换到最新历史文件。
- [ ] 本次变更对应的 SQL 已人工审核。

## 备注
- `apply-universe-sql.yml` 会校验 `run_id` 是否来自 `sync-universe-db.yml` 且 artifact 存在。
- 如 SQL 审核不过，不执行 apply，回到 CSV/Notebook 步骤修正后重新生成。
