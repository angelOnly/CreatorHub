import React, {useState} from "react";
import {useResource, Action, Alert, Empty, Mark, Pager, accountName, platformName, time} from "./shared";
import {openPlatformView} from "./loginView";

const labels = {pending:"排队中", scheduled:"已定时", blocked:"已暂缓", publishing:"执行中", verification:"等待验证",
  done:"已发布", saved:"已存平台草稿", uncertain:"待核对", failed:"失败", canceled:"已取消"};

function statusOf(task) {
  if (task.status === "done" && task.publish_action === "draft") return "saved";
  if (task.status === "publishing" && /安全验证|验证码|滑块|扫码/.test(task.live_stage)) return "verification";
  if (task.status === "pending") {
    if (task.blocked_reason || task.next_allowed_at) return "blocked";
    if (Date.parse(task.scheduled_at) > Date.now()) return "scheduled";
  }
  return task.status;
}

function group(items, key) {
  const groups = new Map();
  for (const item of items) {
    const id = key(item);
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(item);
  }
  return [...groups.entries()];
}

export function DraftHistory({history, open, disabled}) {
  if (!history?.length) return null;
  return <Action className="draftHistory" disabled={disabled} onClick={open}>
    <span>发布记录</span>
    {group(history,statusOf).map(([status,rows])=><span key={status} className={"tag publish-" + status}>
      {labels[status]} · {[...new Set(rows.map(row=>platformName(row.platform)))].join("、")}
    </span>)}
  </Action>;
}

function detail(row, status) {
  if (status === "scheduled") return "计划于 " + time(row.scheduled_at) + " 执行";
  if (status === "blocked") return (row.blocked_reason || row.error || "等待执行间隔") +
    (row.next_allowed_at ? " · 最早 " + time(row.next_allowed_at) + " 可继续" : "");
  if (status === "pending") return "已进入后台队列，等待执行";
  if (row.status === "publishing") return row.live_stage || "正在准备发布环境，等待平台进度";
  if (status === "done" || status === "saved") return "平台已返回成功" + (row.done_at ? " · " + time(row.done_at) : "");
  return row.error?.replace(/^write_uncertain:/,"") || (status === "uncertain" ? "请先在平台核对，勿重复提交。" : "");
}

function PublishRow({row, title, account}) {
  const [warning,setWarning] = useState("");
  const status = statusOf(row);
  function reopen() {
    try {
      openPlatformView({platform:row.platform, publish:true}).start({publish_id:row.id}, [row]);
      setWarning("");
    } catch (err) {setWarning(err.message);}
  }
  return <div className="listRow accountLine">
    <Mark platform={row.platform}/>
    <div className="summaryCol">
      <h3>{platformName(row.platform)} · {accountName(account || {id:row.account_id})} <small>任务 #{row.id}</small></h3>
      {row.title && row.title !== title && <div>{row.title}</div>}
      <div className="subtitle">{detail(row,status)}</div>
      <Alert error={warning}/>
    </div>
    <div className="toolbar">
      <span className={"tag publish-" + status}>{labels[status] || status}</span>
      {["pending","publishing","blocked","verification"].includes(status) &&
        <Action onClick={reopen}>打开{platformName(row.platform)}页面</Action>}
      {row.result_url && /^https?:\/\//.test(row.result_url) &&
        <a href={row.result_url} target="_blank" rel="noreferrer">平台回执</a>}
    </div>
  </div>;
}

export function Records({accounts,draftId,receipt,warning}) {
  const [page,setPage] = useState(1);
  const [reload,setReload] = useState(0);
  const {data,error} = useResource("/api/publish" + (draftId ? "?draft_id=" + encodeURIComponent(draftId) : ""),reload,3000);
  // 首次查询可能慢于提交回执。先展示已经落库的任务，查询成功后以服务端现状为准。
  const rows = (data || receipt?.tasks || []).filter(row => row.status !== "draft");
  // 老的单条任务没有批次，单独展示。整批分页，不拆分同一批的平台结果。
  const batches = group(rows,row=>row.batch_id || "task-" + row.id);
  const current = Math.min(page,Math.max(1,Math.ceil(batches.length / 10)));
  return <>
    {receipt && <p role="status" className="studio-notice">
      {receipt.replayed ? "已找回原批次" : "已创建批次"} {receipt.batch_id}，共 {receipt.tasks.length} 个账号。
      {!data && "当前显示提交回执，正查询最新状态。"}{warning}
    </p>}
    <Alert error={error}/>
    <div className="row wrap publishTools">
      <small>后台自动执行，关闭网页不取消任务。需要验证时请打开对应平台页面。</small>
      <Action onClick={()=>setReload(n=>n+1)}>刷新记录</Action>
    </div>
    {batches.slice((current-1)*10,current*10).map(([id,items])=>{
      // 回执按提交顺序返回，历史列表按任务倒序返回，切换时保持平台位置不变。
      items.sort((a,b)=>a.id-b.id);
      const first = items[0];
      const counts = group(items,statusOf);
      return <section className="publishBatch" key={id}>
        <div className="row wrap batchHead">
          <div><h2>{first.title || "未命名作品"}</h2>
            <small>{first.batch_id ? "批次 " + id : "单条任务"} · {time(first.created_at)} 提交</small>
          </div>
          <div className="badges">
            <small>{new Set(items.map(row=>row.platform)).size} 个平台 · {items.length} 个账号</small>
            {counts.map(([status,group])=><span className={"tag publish-" + status} key={status}>
              {group.length} {labels[status] || status}
            </span>)}
          </div>
        </div>
        {items.map(row=><PublishRow key={row.id} row={row} title={first.title} account={accounts.find(a=>a.id===row.account_id)}/>)}
      </section>;
    })}
    {!rows.length && !error && <Empty title={data ? "暂无发布记录" : "正在读取发布记录…"} icon="clock"/>}
    <Pager total={batches.length} page={current} size={10} set={setPage}/>
  </>;
}
