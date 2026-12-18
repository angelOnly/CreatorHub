---
name: creatorhub-draft-upload
description: 将用户指定的本地视频文件提交到 CreatorHub 草稿箱，核对入库并返回工作台预览链接。适用于发布前试片和本地 Agent 投稿。
---

# 上传 CreatorHub 视频草稿

优先使用本地已有配置。投稿脚本和 MCP 共用当前用户的环境变量 `CREATORHUB_URL` 和 `CREATORHUB_API_KEY`。首次配置时在工作台「设置 → 个人 API Key」创建一次，保存到本地用户环境变量并重启调用程序。查询账号和投稿都使用同一 Bearer 密钥。401 时核对工作台地址、当前进程是否读取了配置、密钥是否已轮换或停用。不要自动重置密钥，不在命令输出、对话或回执中显示密钥。

用户提供本地视频路径后即可提交。用文件名作为默认标题，按用户提供的文案和话题填充。只有用户指定平台或账号时才预选目标。指定平台时先读 `/api/accounts`，只有该平台恰好有一个已登录且可发布的账号才预选。账号不唯一时先保存草稿，由用户在预览页选择。预选只影响草稿。

在 CreatorHub 项目根目录用项目的 Python 环境执行 [send_draft.py](../../scripts/send_draft.py)：

```powershell
python scripts/send_draft.py "E:\videos\成片.mp4"
```

NAS 使用 `CREATORHUB_URL` 指定的工作台根地址。未配置时默认使用 `http://127.0.0.1:18766`。仅在用户指定其他站点时用 `--base` 覆盖。可追加 `--title "标题"`、`--caption "视频描述"`、`--topic "话题"` 或 `--target douyin:账号ID`，话题与目标均可重复传入。有选定的独立封面时加 `--cover "封面.png"`，脚本一并核对封面地址。账号 ID 从工作台查询。

脚本调用 `POST /api/inbox` 提交清单和视频文件，并读取草稿详情确认素材已挂载。交付 `preview_url` 和草稿标题。任务结束于草稿可查看，由用户在网页确认立即发布或定时发布。脚本的接口格式和失败恢复见[正式来稿说明](../../docs/来稿接口.md)。
