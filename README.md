# 教育拾光 · 教研助手 —— 云端每日流水线

这个仓库让「教育拾光」网页彻底脱离本地电脑：每天定时联网检索、AI 生成资讯、更新归档、推送企业微信群，全程在云端运行。

## 工作原理

```
GitHub Actions 每天北京时间 9:00 触发
  → daily.py 调用 Gemini（联网搜索）生成当天 10 篇资讯
  → 合并进 data.js（保留历史期次）+ 刷新教研追问
  → commit 推送回本仓库
  → 推送企业微信群机器人
  → 网页通过 jsDelivr CDN 读取本仓库的 data.js（自动显示最新）
```

网页地址不变：https://edu-news-archive.app.workbuddy.host/?sharecode=VIF2HNKSD7

## 一次性配置（只需做一次）

### 1. 配置密钥（Secrets）
在本仓库页面：**Settings → Secrets and variables → Actions → New repository secret**，添加两条：

| 名称 | 值 |
|---|---|
| `GEMINI_KEY` | Google AI Studio 的 API key（`AQ.` 开头那串） |
| `WECHAT_WEBHOOK` | 企业微信群机器人 Webhook URL |

### 2. 开启 GitHub Pages（可选，备用托管）
**Settings → Pages → Source 选 `main` 分支 / root** → 保存。
这样本仓库也能直接当网页用（备用地址 `https://用户名.github.io/edu-news/`）。

### 3. 测试
在仓库页面 **Actions → 每日教育资讯更新 → Run workflow** 手动触发一次，看是否：
- 生成新的 data.js 并提交
- 企业微信群收到推送

## 文件说明
- `daily.py`：核心脚本（检索+生成+写数据+推送）
- `.github/workflows/daily.yml`：每天 9 点（UTC 1 点）定时触发
- `data.js`：归档数据（脚本每日自动更新，勿手动改）
- `index.html`：网页源码副本（与 WorkBuddy sites 上一致）

## 常见问题
- **推送没到群**：检查 WECHAT_WEBHOOK 是否正确、机器人是否被移出群。
- **数据没更新**：看 Actions 运行日志；多半是 GEMINI_KEY 失效或网络波动，重跑一次即可。
- **网页没显示最新**：jsDelivr CDN 有约几分钟缓存，稍等或强制刷新；网页已内置多 CDN + 本地兜底。
- **想改检索主题/格式**：改 `daily.py` 里的 `build_prompt` 函数。
