---
name: creatorhub-draft-upload
description: 将用户指定的本地视频文件提交到 CreatorHub 草稿箱，核对入库并返回工作台预览链接。适用于发布前试片和本地 Agent 投稿。
---

# 上传 CreatorHub 视频草稿

投稿程序需要当前用户的环境变量 `CREATORHUB_INBOX_TOKEN`，由用户在工作台「接入说明」生成并配置。查询账号及来稿均发送同一 Bearer 令牌。401 时提示检查对应用户的令牌，不在命令输出或回执中显示令牌。用户提供本地视频路径后即可提交。用文件名作为默认标题，按用户提供的文案和话题填充。只有用户指定平台或账号时才预选目标。指定平台时先读 `/api/accounts`，只有该平台恰好有一个已登录且可发布的账号才预选。账号不唯一时先保存草稿，由用户在预览页选择。预选只影响草稿。

在 CreatorHub 项目根目录用项目的 Python 环境执行 [send_draft.py](../../scripts/send_draft.py)：

```powershell
python scripts/send_draft.py "E:\videos\成片.mp4"
```

服务默认使用 `http://127.0.0.1:18766`，其他部署通过 `--base` 指定站点。可追加 `--title "标题"`、`--caption "视频描述"`、`--topic "话题"` 或 `--target douyin:账号ID`，话题与目标均可重复传入。有选定的独立封面时加 `--cover "封面.png"`，脚本一并核对封面地址。账号 ID 从工作台查询。

脚本调用 `POST /api/inbox` 提交清单和视频文件，并读取草稿详情确认素材已挂载。交付 `preview_url` 和草稿标题。任务结束于草稿可查看，由用户在网页确认立即发布或定时发布。脚本的接口格式和失败恢复见[正式来稿说明](../../docs/来稿接口.md)。
