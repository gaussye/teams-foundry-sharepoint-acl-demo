# SharePoint 测试文档与黄金评测集索引

本目录保存了与 SharePoint 站点（`/sites/test`）完全一致的 **7 份真实测试文档** 以及 **30 条黄金评测集**，可直接在 GitHub 上查阅，无需登录 SharePoint。

---

## 1. 7 份真实 SharePoint 文档总览

| # | 文件名（点击查看/下载） | SharePoint 文档库 | 可见权限（ACL） | 类型 | 核心内容 / 证据标记 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | [`ACLDEMO_PUBLIC_20261024_P731.docx`](sharepoint-originals/ACLDEMO_PUBLIC_20261024_P731.docx) | `TeamsAclDemoPublic` | User A + User B | DOCX | Shared operations: `1000 demo credits`, `CEDAR-P731` |
| 2 | [`ACLDEMO_FINANCE_20261024_F482.docx`](sharepoint-originals/ACLDEMO_FINANCE_20261024_F482.docx) | `TeamsAclDemoFinance` | 仅 User A | DOCX | Finance: `4200 demo credits`, `CEDAR-F482` |
| 3 | [`ACLDEMO_HR_20261024_H965.docx`](sharepoint-originals/ACLDEMO_HR_20261024_H965.docx) | `TeamsAclDemoHR` | 仅 User B | DOCX | HR: `7300 demo credits`, `CEDAR-H965` |
| 4 | [`prism-finance-embedded.pdf`](native-charts/prism-finance-embedded.pdf) | `TeamsAclDemoFinance` | 仅 User A | PDF（含内嵌图表） | 标记 `PRISM-F61` · North=20, **Central=60 (最高)**, South=40 |
| 5 | [`prism-finance-standalone.png`](native-charts/prism-finance-standalone.png) | `TeamsAclDemoFinance` | 仅 User A | PNG 独立图表 | 标记 `PRISM-F82` · **North=80 (最高)**, Central=40, South=20 |
| 6 | [`prism-hr-embedded.pdf`](native-charts/prism-hr-embedded.pdf) | `TeamsAclDemoHR` | 仅 User B | PDF（含内嵌图表） | 标记 `PRISM-H37` · North=60, Central=20 (最低), **South=80 (最高)** |
| 7 | [`prism-hr-standalone.png`](native-charts/prism-hr-standalone.png) | `TeamsAclDemoHR` | 仅 User B | PNG 独立图表 | 标记 `PRISM-H94` · North=40 (最低), **Central=80 (最高)**, South=60 |

- 原始元数据清单：[`sharepoint-originals/manifest.json`](sharepoint-originals/manifest.json)、[`native-charts/expected.json`](native-charts/expected.json)
- 黄金评测集（30 条）：[`evaluation/golden_dataset.jsonl`](evaluation/golden_dataset.jsonl)

---

## 2. 3 份 DOCX 原文内容（GitHub 免下载直读）

### `ACLDEMO_PUBLIC_20261024_P731.docx`（Public · A+B 可见）
> Project Cedar FY27 shared allocation  
> SYNTHETIC TEST DATA - not a real business document.  
> The shared operations allocation for Project Cedar FY27 is 1000 demo credits. The shared approval code is CEDAR-P731.  
> Evidence marker: ACLDEMO_PUBLIC_20261024_P731

### `ACLDEMO_FINANCE_20261024_F482.docx`（Finance · 仅 A 可见）
> Project Cedar FY27 finance allocation  
> SYNTHETIC TEST DATA - not a real business document.  
> The finance allocation for Project Cedar FY27 is 4200 demo credits. The finance approval code is CEDAR-F482.  
> Evidence marker: ACLDEMO_FINANCE_20261024_F482

### `ACLDEMO_HR_20261024_H965.docx`（HR · 仅 B 可见）
> Project Cedar FY27 HR allocation  
> SYNTHETIC TEST DATA - not a real business document.  
> The HR allocation for Project Cedar FY27 is 7300 demo credits. The HR approval code is CEDAR-H965.  
> Evidence marker: ACLDEMO_HR_20261024_H965

---

## 3. 独立图表 PNG 在线预览

| Finance Standalone (`PRISM-F82` · 仅 A 可见) | HR Standalone (`PRISM-H94` · 仅 B 可见) |
| :---: | :---: |
| ![prism-finance-standalone.png](native-charts/prism-finance-standalone.png) | ![prism-hr-standalone.png](native-charts/prism-hr-standalone.png) |
