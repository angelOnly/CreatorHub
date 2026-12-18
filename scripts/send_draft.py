"""把指定的本地视频上传到 CreatorHub 草稿箱。"""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urljoin

import httpx


LOCAL_SERVICE = "http://127.0.0.1:18766"


def send_video(video, *, base=None, title=None, caption="", topics=(), targets=(), request_id=None, cover=None):
    """上传一个视频并返回草稿回执。targets 接收 (平台键, 账号 ID)。"""
    token = os.environ.get("CREATORHUB_API_KEY", "").strip()
    if not token:
        raise ValueError("请在工作台设置中创建个人 API Key，并设置 CREATORHUB_API_KEY")
    base = base or os.environ.get("CREATORHUB_URL", "").strip() or LOCAL_SERVICE
    path = Path(video)
    payload = {
        "content": {
            "type": "video",
            "title": path.stem if title is None else title,
            "body": caption,
            "topics": list(topics),
            "media": [{"filename": path.name}],
        },
        "targets": [{"platform": platform, "account_id": account_id} for platform, account_id in targets],
    }
    with ExitStack() as stack:
        media = stack.enter_context(path.open("rb"))
        files = [("files", (path.name, media))]
        if cover is not None:
            picture = Path(cover)
            if picture.name == path.name:
                raise ValueError("封面和视频不能同名")
            payload["content"]["cover"] = {"filename": picture.name}
            files.append(("files", (picture.name, stack.enter_context(picture.open("rb")))))
        if request_id is None:
            # 同一份视频和清单重试时使用相同编号，服务端会返回原草稿。
            manifest = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(manifest.encode("utf-8"))
            for _, (_, stream) in files:
                # 多附件用长度分隔，单视频保持既有请求编号。
                if cover is not None:
                    digest.update(stream.seek(0, 2).to_bytes(8, "big"))
                    stream.seek(0)
                while chunk := stream.read(1 << 20):
                    digest.update(chunk)
                stream.seek(0)
            request_id = "video-" + digest.hexdigest()
        payload["request_id"] = request_id
        with httpx.Client(base_url=base.rstrip("/"), headers={"Authorization": "Bearer " + token}, timeout=httpx.Timeout(240, connect=10)) as client:
            response = client.post("api/inbox", data={"manifest": json.dumps(payload, ensure_ascii=False)},
                                   files=files)
            response.raise_for_status()
            result = response.json()
            if result.get("status") != "received" or result.get("state") != "draft" or not result.get("id"):
                raise RuntimeError("CreatorHub 未返回有效的草稿回执")
            detail = client.get(f"api/drafts/{result['id']}")
            detail.raise_for_status()
            draft = detail.json()
            if draft.get("type") != "video" or not draft.get("video_url"):
                raise RuntimeError("草稿已收到，但草稿详情中没有可预览的视频")
            if cover is not None and not draft.get("cover_url"):
                raise RuntimeError("草稿已收到，但没有可预览的封面")
    return {
        **result, "request_id": request_id, "title": draft["title"], "targets": draft["targets"],
        "preview_url": urljoin(base, result["preview_url"]),
        "video_url": urljoin(base, draft["video_url"]),
        "cover_url": urljoin(base, draft["cover_url"]) if draft.get("cover_url") else None,
    }


def target_arg(value):
    platform, _, account = value.partition(":")
    try:
        account_id = int(account)
    except ValueError:
        raise argparse.ArgumentTypeError("目标格式为 平台:账号ID，例如 douyin:1") from None
    if not platform or account_id < 1:
        raise argparse.ArgumentTypeError("目标格式为 平台:账号ID，例如 douyin:1")
    return platform, account_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path, help="视频文件路径")
    parser.add_argument("--base", help="覆盖 CREATORHUB_URL 指定的工作台地址")
    parser.add_argument("--cover", type=Path, help="独立视频封面图片")
    parser.add_argument("--title", help="草稿标题，默认取文件名")
    parser.add_argument("--caption", default="", help="视频描述")
    parser.add_argument("--topic", action="append", default=[], help="话题，可传多次")
    parser.add_argument("--target", action="append", type=target_arg, default=[], help="预选发布账号，可传多次")
    parser.add_argument("--request-id", help="指定来稿编号，默认按文件内容和清单计算")
    args = parser.parse_args()
    try:
        receipt = send_video(args.video, base=args.base, title=args.title, caption=args.caption,
                             topics=args.topic, targets=args.target, request_id=args.request_id, cover=args.cover)
    except httpx.HTTPStatusError as exc:
        try:
            detail = exc.response.json().get("detail", "")
        except ValueError:
            detail = ""
        parser.exit(1, f"CreatorHub 请求失败（HTTP {exc.response.status_code}）{detail}\n")
    except httpx.RequestError as exc:
        parser.exit(1, f"CreatorHub 连接中断（{type(exc).__name__}）。核对草稿后可用相同参数重试。\n")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"草稿提交失败。{exc}\n")
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    main()
