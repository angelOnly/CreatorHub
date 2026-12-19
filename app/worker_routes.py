"""按处理函数声明执行归属。未声明的业务接口始终在 Web 进程处理。"""
from functools import partial

from app.workspace_jobs import queue_route

# 依赖浏览器上下文、账号锁或进程内调度器的接口由其所有者处理。
BROWSER = set("""
account_browser_environment update_account_fingerprint generate_account_fingerprint_from_ip
set_account_browser_backend del_account keepalive_all_accounts
relogin_start
create_keyword_collection batch_download_keyword_collection_contents cancel_keyword_collection
retry_keyword_collection enqueue_publish_draft run_publish update_publish del_publish batch_del_publish
clear_publish_tasks put_settings
batch_stop_tasks start_follow_sync_job get_follow_sync_job get_latest_follow_sync_job
cancel_follow_sync_job dm_stream
xhs_dm_automation_status start_matrix_batch_job
get_matrix_batch_job cancel_matrix_batch_job batch_operate_accounts create_matrix_batch_publish
create_share_download_job list_share_download_jobs get_share_download_job cancel_share_download_job
get_comment_effective_policy
browser_grid clear_finished_progress
""".split())

# 已有独立任务表的提交、取消和订阅交给内容进程，列表与详情直接读工作区库。
CONTENT = set("""
resume_run cancel_run extract_transcript_endpoint extract_upload_endpoint reanalyze_transcript_endpoint
cancel_transcript_endpoint create_batch_extract_endpoint cancel_batch_extract_endpoint
render_remix_project_endpoint cancel_remix_job_endpoint
""".split())

BROWSER_JOBS = set("""
collect sync_account_works run_now create_account_action batch_download_contents
add_monitor update_monitor open_account_browser open_account_environment_check
clear_account_risk retry_download download_keyword_collection_content scan_watch_now
scan_danmaku_watch_now preview_comment_rule_now run_comment_rule_now regenerate_comment_task_now
run_comment_task_now sync_work_comments sync_work_danmaku refresh_account_profile keepalive_single_account
probe_account_risk test_browser_runtime test_account_proxy test_proxy_entry sync_dm
fetch_dm_conversation_history poll_xhs_dm_automation_now run_account_action
set_rednote_work_visibility remove_rednote_work add_watch add_danmaku_watch add_comment_rule update_comment_rule
search_tiktok_users tiktok_protocol_probe search_twitter_users twitter_interact sync_facebook_pages
sync_facebook_groups search_facebook_entities facebook_interact sync_youtube_channels search_youtube_entities
youtube_interact youtube_watch_video youtube_warmup detect_proxy detect_target_input
probe_channels_protocol resolve_channels_creator_endpoint
""".split())
CONTENT_JOBS = set("""
upload_assets enroll_custom_voice_endpoint upload_and_create_remix_project_endpoint
upload_scene_broll_endpoint batch_upload_scenes_broll_endpoint upload_replicate_assets_endpoint
upload_remix_bgm_endpoint import_project_srt_endpoint
dispatch_webhook_event dispatch_pending_webhook_events test_channel preview_scene_tts_endpoint
copy_draft test_research_model create_run create_review ai_test test_asr_endpoint test_setup_endpoint
test_remix_tts_endpoint create_project_from_source_endpoint ai_direct_project_endpoint
ai_patch_project_endpoint vlm_assist_project_endpoint generate_variants_endpoint
generate_replicate_plan_endpoint create_replicate_project_endpoint analyze_project_highlights_endpoint
create_highlight_projects_endpoint visual_narrate_project_endpoint auto_match_project_broll_endpoint
fission_project_hooks_endpoint
""".split())

# 连接测试与管理口令只在进程间传递，不能把凭据写入任务表。
VOLATILE = set("""
detect_proxy tiktok_protocol_probe probe_channels_protocol
clear_account_risk probe_account_risk test_account_proxy test_proxy_entry test_browser_runtime
test_research_model ai_test test_asr_endpoint test_setup_endpoint test_remix_tts_endpoint
""".split())


async def cancel_task(pool, scope, receive, send):
    owner = pool.progress_roles.get(scope["path_params"]["task_key"], "browser")
    await pool.dispatch(owner, scope, receive, send)


async def save_workspace_settings(pool, scope, receive, send):
    from app.services.lifecycle import reload_workspace_settings

    async def forward(event):
        # 先刷新 Web 快照再返回成功，避免紧接着的 GET 读到旧值。
        if event["type"] == "http.response.start" and 200 <= event["status"] < 300:
            reload_workspace_settings()
            pool.notify("content", ("reload_settings",))
        await send(event)

    await pool.dispatch("browser", scope, receive, forward)


def connect_routes(app, pool):
    for route in app.routes:
        module = route.endpoint.__module__.split(".")[-1]
        name = route.endpoint.__name__
        if name == "login_browser_poll":
            continue
        if name == "cancel_progress_task":
            route.app = partial(cancel_task, pool)
        elif name in {"put_engine_settings", "put_risk_control_config", "put_channels_protocol_config"}:
            route.app = partial(save_workspace_settings, pool)
        elif module == "api":  # 内置助手调用采集和账号工具，使用浏览器所在进程。
            if name in {"test_model", "test_channel", "models"}:
                queue_route(route, pool, "content", volatile=True)
            elif name in {"create_run", "events", "cancel", "apply"}:
                route.app = partial(pool.dispatch, "browser")
        elif name in BROWSER_JOBS or name in CONTENT_JOBS:
            role = "browser" if name in BROWSER_JOBS else "content"
            queue_route(route, pool, role, volatile=name in VOLATILE)
        elif name in CONTENT or (module == "remix" and "GET" not in route.methods):
            route.app = partial(pool.dispatch, "content")
        elif (module in {"login", "login_view", "channels", "platform_tools", "account_browser",
                        "published_notes", "browser_runtimes", "proxies"}
              or name in BROWSER or name.startswith("repost_to_")):
            route.app = partial(pool.dispatch, "browser")
