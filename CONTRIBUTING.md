# 贡献者与贡献授权（Contributors & Inbound Licensing）

感谢你考虑为 FreqHedge 提交贡献。本文件说明贡献的授权方式，以及项目对「贡献者保留版权」的惯例。

## 1. 项目许可证

FreqHedge 以 **GNU GPL v3.0** 发布（根目录 `LICENSE`）。提交贡献即表示你同意以 GPLv3 授权你的贡献。

## 2. 贡献者授权（Inbound = Outbound）

提交 Pull Request、补丁、Issue 中的代码片段、或通过其他方式向本项目提交作品时，**默认视为你按 GPLv3 向本项目授权**，并同意：

1. 你对所提交内容拥有版权或已获得有权授权的许可（若为第三方代码，请在提交中明确标注来源与许可证）；
2. 你的贡献可在 GPLv3 下被复制、修改、再分发；
3. 你保留自己贡献的版权（本仓库采用 **DCO 风格**，不要求转让版权）。

这不是正式法律协议；如所在组织对贡献有特殊要求，请先联系维护者。

## 3. 提交要求

- 在 commit 信息末尾添加签署行（`git commit -s` 自动生成）：

  ```text
  Signed-off-by: Your Name <you@example.com>
  ```

  签署行表示你确认第 2 条的授权声明（Developer Certificate of Origin, DCO：<https://developercertificate.org/>）。
- 不要提交来源不明、或与 GPLv3 不兼容的代码（例如从专有项目复制的片段、没有许可证的网上代码）。
- 从第三方复制的少量代码须保留原版权声明与许可证注释，并在 PR 中说明。

## 4. 维护者

- 原作者与维护者：见 Git 历史与 GitHub 仓库成员。
- 如需为项目建立书面 CLA（例如未来需要双许可），须另行公告并征得贡献者同意；在此之前按本文件的 DCO 方式处理。
