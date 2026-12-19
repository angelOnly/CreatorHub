import React, {useState} from "react";
import {api, Action, Alert, Modal, time, useResource} from "./shared";

const labels = {
  batch_download_contents:"安排作品下载", collect:"采集对标作品", run_now:"立即采集",
  add_monitor:"添加对标", update_monitor:"修改对标",
  open_account_browser:"打开账号浏览器", clear_account_risk:"恢复账号", copy_draft:"复制草稿",
  test_research_model:"模型连接测试", create_run:"准备选题材料", create_review:"准备复盘材料",
  sync_account_works:"同步我的作品", upload_assets:"处理草稿素材",
};
const states = {queued:"排队中", running:"执行中", completed:"已完成", failed:"失败",
  skipped:"已暂缓", interrupted:"中断，需核对", canceled:"已取消"};

export function Jobs({close}) {
  const [rev, refresh] = useState(0);
  const [failure, setFailure] = useState("");
  const {data, error} = useResource("/api/jobs", rev, 2500);
  async function cancel(id) {
    setFailure("");
    try { await api("/api/jobs/" + id + "/cancel", {method:"POST"}); }
    catch (err) { setFailure(err.message); }
    refresh(n => n + 1);
  }
  return <Modal title="后台任务" close={close}>
    <p className="subtitle">最近 50 次操作。选题和复盘的生成进度请查看对应页面，发布结果请查看发布记录。</p>
    <Alert error={failure || error}/>
    {data?.length === 0 && <p>暂无任务</p>}
    {data?.map(row => <div className="col" key={row.job_id}>
      <div className="row wrap"><strong>{labels[row.operation] || "后台操作"}</strong>
        <span>{time(row.created_at)}</span><span>{states[row.status]}</span>
        {row.status === "queued" && <Action onClick={() => cancel(row.job_id)}>取消</Action>}
      </div>
      <small>#{row.job_id.slice(0,8)} {row.error}</small>
    </div>)}
  </Modal>;
}
