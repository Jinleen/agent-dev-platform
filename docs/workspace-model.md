# Workspace 与项目模型

Workspace 只拥有项目集合、绑定和运行历史；Repository 拥有 Git 身份与 fingerprint；Project 拥有相对根和项目知识；Checkout 只拥有机器路径、base SHA 和 Work Item 归属。

独立仓库与 Monorepo 子项目都通过稳定 ID 建模。移动目录时使用 `workspace_register` 发现并用显式 rebind 更新机器路径，不复制或覆盖原项目的 `AGENTS.md`、计划和经验。

可迁移导出只包含稳定实体、相对关系和内容 hash。绝对路径、Checkout、token 和本地缓存都不进入导出包。
