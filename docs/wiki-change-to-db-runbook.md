# Wiki Change to DB Runbook

## 目的
当维基百科 S&P 500 成分股发生变化，并由 `.github/workflows/update-sp500.yml` 检测到变更后，按本流程从 CSV 更新一直推进到数据库。

## 触发条件
- `Check S&P 500 Components`（`update-sp500.yml`）检测到 `sp500.csv` 有变化。
- Telegram 收到「S&P 500 成分股变动」通知。

## 标准操作步骤
1. 创建工作分支，确认工作区干净。
2. 准备临时 Python 环境，不把依赖写入 repo。
3. 运行 `sp500.ipynb`，由 notebook 更新 `sp500.csv`。
4. 手动更新 `sp500_changes_since_2019.csv`（该文件目前没有生成脚本）。
5. 运行 `sp500_historical.ipynb`，生成新的 `S&P 500 Historical Components & Changes(<MM-DD-YYYY>).csv`。
6. 修改 `PIT to Ticker Delta.ipynb` 中历史文件输入路径，指向第 5 步新文件；重新运行以更新 `sp500_ticker_start_end.csv`。
7. 本地执行 SQL dry check，确认只包含预期 added/removed ticker。
8. 清理 notebook 执行输出，只提交必要的 source/path 变化和生成文件。
9. 提交、推送并合入 `main`，触发 `.github/workflows/sync-universe-db.yml` 生成 SQL。
10. 人工审核 SQL；确认无误后，执行 `.github/workflows/apply-universe-sql.yml`。

## 本地执行命令
### A. 环境准备
```bash
git status --short --branch
git switch -c codex/update-sp500-<change-summary>

python3 -m venv /private/tmp/sp500-runbook-venv
/private/tmp/sp500-runbook-venv/bin/pip install \
  -r requirements.txt notebook nbconvert ipykernel wikipedia tqdm matplotlib
```

### B. 运行 notebook/script
```bash
/private/tmp/sp500-runbook-venv/bin/jupyter nbconvert \
  --to notebook --execute --inplace sp500.ipynb
```

手动补 `sp500_changes_since_2019.csv` 后继续：

```bash
/private/tmp/sp500-runbook-venv/bin/jupyter nbconvert \
  --to notebook --execute --inplace sp500_historical.ipynb
```

将 `PIT to Ticker Delta.ipynb` 内的输入文件名改成最新生成的历史文件，例如：

```python
df = pd.read_csv("S&P 500 Historical Components & Changes(05-04-2026).csv")
```

然后执行：

```bash
/private/tmp/sp500-runbook-venv/bin/jupyter nbconvert \
  --to notebook --execute --inplace "PIT to Ticker Delta.ipynb"
```

### C. 本地 SQL dry check
```bash
/private/tmp/sp500-runbook-venv/bin/python sync_universe_db.py \
  --sql-out /private/tmp/universe_diff.sql
```

如果本地需要 MotherDuck 环境变量，可先加载保存这些变量的 env 文件，再运行上面的命令。

预期输出形态：

```text
S&P 500 Universe SQL Diff
mode: generate-sql-only
sql_out: /private/tmp/universe_diff.sql
added tickers: <ADD>
removed tickers: <REMOVE>
status: success (sql generated, no db write)
```

### D. 清理 notebook diff
`nbconvert --execute --inplace` 会写入 execution count、outputs、metadata、进度输出等噪音。提交前不要把这些执行输出带进 PR。

推荐做法：

```bash
git restore --staged --worktree sp500.ipynb sp500_historical.ipynb
git restore --staged --worktree "PIT to Ticker Delta.ipynb"
```

然后只把 `PIT to Ticker Delta.ipynb` 的历史文件输入路径改回最新文件名。最终 diff 中：

- `sp500.ipynb` 通常不应有 diff。
- `sp500_historical.ipynb` 通常不应有 diff。
- `PIT to Ticker Delta.ipynb` 通常只应有 1 行输入文件名 diff。
- `sp500.csv`、`sp500_changes_since_2019.csv`、新历史 CSV、`sp500_ticker_start_end.csv` 应体现本次成分变化。

## 执行细则（GitHub Actions）
### A. 生成 SQL
- 只有推送到 `main`/`master`，且 `sp500.csv` 或 `sp500_ticker_start_end.csv` 有变化时，才会自动触发：`Generate Universe SQL Diff`（`sync-universe-db.yml`）。
- 分支 push / PR 本身不会触发该 workflow；合入 `main` 后再查询 run。
- 产物是 artifact：`universe-sql-diff-<run_id>`，下载后检查 `universe_diff.sql`。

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
- [ ] `sp500_ticker_start_end.csv` 已由 `PIT to Ticker Delta.ipynb` 重新生成。
- [ ] notebook 执行输出噪音已清理，PR 中没有大块无关 `.ipynb` diff。
- [ ] 本地 SQL dry check 成功，且 added/removed ticker 符合预期。
- [ ] 合入 `main` 后，GitHub Actions 生成的 SQL artifact 已人工审核。

## 备注
- `Check S&P 500 Components` 只有在 `update_sp500.py` 导致 `sp500.csv` 出现 diff 时才会发送成分股变动通知。
- `apply-universe-sql.yml` 会校验 `run_id` 是否来自 `sync-universe-db.yml` 且 artifact 存在。
- 如 SQL 审核不过，不执行 apply，回到 CSV/Notebook 步骤修正后重新生成。
