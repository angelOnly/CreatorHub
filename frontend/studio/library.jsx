import React, { useEffect, useState } from "react";
import {openPlatformView} from "./loginView";
import {useCardActions, api, useResource, PLATFORMS, WATCH_PLATFORMS, platformName, accountName, count, time,
  I, Action, Alert, Art, Empty, Mark, Modal, Pager} from "./shared";

const blankMetrics = {};
const metricFields = [["play_count","播放","play"],["like_count","点赞","heart"],
  ["collect_count","收藏","star"],["share_count","分享","external"]];

const readersFor = (accounts, platform) => accounts.filter(row =>
  row.platform === platform && row.status === "active" && row.account_role !== "publish" &&
  (!(platform === "xhs" || platform === "rednote") || row.has_read_login));

function SourceForm({source, accounts, close, saved}) {
  const [platform, setPlatform] = useState(source?.platform || "douyin");
  const [account, setAccount] = useState(source?.account_id || "");
  const [home, setHome] = useState(source?.home || "");
  const [name, setName] = useState(source?.alias || "");
  const [minutes, setMinutes] = useState(source?.interval_seconds ? source.interval_seconds / 60 : 360);
  const [status, setStatus] = useState({busy:false, error:""});
  const waiting = !!source && (!source.account_id || !source.sec_uid);
  const chooseReader = source?.rebind_required || (!!source && !waiting);
  const choices = readersFor(accounts, platform);
  async function submit(event) {
    event.preventDefault();
    setStatus({busy:true, error:""});
    const common = {alias:name, account_id:account ? Number(account) : null, interval_seconds:Math.round(minutes * 60)};
    try {
      if (waiting) {
        if (!source.sec_uid) common.url_or_secuid = home;
        // 待识别项沿用执行时的启停状态，避免排队期间的暂停被覆盖。
        if (!source.binding_pending) common.enable_after_binding = true;
      }
      const result = source ? await api("/api/monitors/" + source.id, {method:"PUT", body:common})
        : await api("/api/monitors", {method:"POST", body:{...common, platform, url_or_secuid:home,
          initial_backfill_count:-1, recent_days:3}});
      saved(result);
    } catch (error) { setStatus({busy:false, error:error.message}); }
  }
  return <Modal title={waiting ? "绑定并启用对标账号" : source ? "修改对标账号" : "添加对标账号"} close={close}>
    <form className="col" onSubmit={submit}>
      <label>平台<select value={platform} disabled={!!source} onChange={e => {setPlatform(e.target.value);setAccount("");}}>
        {[...WATCH_PLATFORMS].map(key => <option key={key} value={key}>{platformName(key)}</option>)}
      </select></label>
      <label>{platform === "douyin" ? "抖音号或主页链接" : "创作者主页或账号 ID"}<input value={home} readOnly={!!source?.sec_uid} required={waiting || !name.trim()} onChange={e => setHome(e.target.value)}/></label>
      <label>名称<input value={name} maxLength={60} onChange={e => setName(e.target.value)}/></label>
      <label>抓取源<select value={account} required={chooseReader} onChange={e => setAccount(e.target.value)}>
        <option value="">{chooseReader ? "选择同平台登录账号" : "自动匹配同平台唯一抓取源"}</option>
        {choices.map(row => <option value={row.id} key={row.id}>{accountName(row)}</option>)}
      </select></label>
      {!source && !account && <small>只填名称也可保存。主页和抓取源齐全后自动启用。</small>}
      {waiting && <small>{source.rebind_required ? "原抓取源已删除，选择新抓取源后恢复订阅。" :
        "保存后自动匹配唯一可用抓取源，需联网的主页将在后台识别。"}</small>}
      <label>监控间隔（分钟）<input type="number" min="1" max="1440" value={minutes} required
        onChange={e => setMinutes(e.target.value)}/></label>
      <Alert error={status.error}/>
      <div className="toolbar"><button type="submit" className="primary" disabled={status.busy || (chooseReader && !account)}>
        {status.busy ? "正在保存…" : waiting ? "绑定并启用" : "保存"}</button><Action onClick={close}>取消</Action></div>
    </form>
  </Modal>;
}

function DeleteDialog({title, path, close, deleted, children}) {
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  async function remove(event) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await api(path, {method:"DELETE"});
      deleted(result);
    } catch (failure) {
      setError(!failure.status || failure.status >= 500 ? "无法确认删除结果，请先刷新列表核对。" : failure.message);
      setBusy(false);
    }
  }
  return <Modal title={title} close={() => {if (!busy) close();}}>
    <form className="col" onSubmit={remove}>
      {children}
      <Alert error={error}/>
      <div className="toolbar">
        <Action className="outline" disabled={busy} onClick={close}>取消</Action>
        <button type="submit" className="outline source-delete" disabled={busy}>{busy ? "正在删除…" : "确认删除"}</button>
      </div>
    </form>
  </Modal>;
}

function BindSources({platform, pending, readers, rebind, close, started}) {
  const [reader,setReader] = useState(readers[0]?.id || "");
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  async function bind(e) {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      const receipt = await api("/api/studio/sources-binding", {method:"POST", body:{
        account_id:Number(reader), target_ids:pending.map(row=>row.id), enable:true, rebind,
      }});
      started(receipt);
    } catch (failure) {
      setError(failure.message);
      setBusy(false);
    }
  }
  return <Modal title={(rebind ? "重新绑定" : "批量绑定") + platformName(platform)} close={close}>
    <form className="col" onSubmit={bind}>
      <p>为 {pending.length} 个对标指定同一抓取源，主页识别成功后自动启用。</p>
      <Alert error={error}/>
      <label>已登录的{platformName(platform)}抓取账号<select value={reader} required disabled={busy} onChange={e=>setReader(e.target.value)}>
        {readers.map(row=><option key={row.id} value={row.id}>{accountName(row)}</option>)}
      </select></label>
      <div className="toolbar"><button type="submit" className="primary" disabled={busy || !reader || !pending.length}>
        {busy ? "正在提交…" : "批量绑定并启用"}</button><Action onClick={close}>关闭</Action></div>
    </form>
  </Modal>;
}

function VerificationActions({account, onClear}) {
  const view = React.useRef(null);
  useEffect(() => () => view.current?.close(), [account.id]);
  const [busy,setBusy] = useState(false);
  const [confirm,setConfirm] = useState(false);
  const [info,setInfo] = useState("");
  const [error,setError] = useState("");
  async function perform(task) {
    setBusy(true);setError("");setInfo("");
    try {await task();}
    catch (failure) {setError(failure.message);}
    finally {setBusy(false);}
  }
  return <div className="col">
    <div className="toolbar">
      <Action className="outline" disabled={busy} onClick={()=>perform(async()=>{
        view.current?.close();
        const popup = openPlatformView({platform:account.platform, accountId:account.id, onStatus:setInfo});
        view.current = popup;
        try {
          await api("/api/accounts/" + account.id + "/open-browser",{method:"POST"});
          popup.start();
        } catch (ex) {popup.close(); setInfo(""); throw ex;}
      })}>打开{platformName(account.platform)}验证</Action>
      <Action disabled={busy} onClick={()=>{setError("");setConfirm(true);}}>已完成验证</Action>
    </div>
    {info && <small role="status">{info}</small>}
    {!confirm && <Alert error={error}/>}
    {confirm && <Modal title="确认恢复账号" close={()=>{if (!busy) setConfirm(false);}}>
      <div className="col">
        <p>请在平台窗口确认 {accountName(account)} 已完成验证，再解除 CreatorHub 的账号暂停。</p>
        <Alert error={error}/>
        <div className="toolbar"><Action className="primary" disabled={busy} onClick={()=>perform(async()=>{
          await api("/api/risk-control/accounts/" + account.id + "/clear",
            {method:"POST", body:{confirmed:true, reason:"用户确认已在平台完成验证"}});
          view.current?.close();
          setConfirm(false);onClear();
        })}>确认并恢复</Action><Action disabled={busy} onClick={()=>setConfirm(false)}>取消</Action></div>
      </div>
    </Modal>}
  </div>;
}

const canCollect = row => !!(row.enabled && row.sec_uid && row.account_id);
function collectionResult(result) {
  const label = result.status === "completed" ? "采集完成" :
    result.status === "partial" ? result.reason :
    (result.status === "skipped" ? "已跳过 · " : "采集未成功 · ") + result.reason;
  return [label, ["completed","partial"].includes(result.status) && "新增 " + result.new + " 条",
    result.ai_filtered > 0 && "AI 过滤 " + result.ai_filtered + " 条", result.screening_note].filter(Boolean).join(" · ");
}

function CollectionProgress({batch, submitting, sources, login}) {
  if (submitting) return <p className="studio-notice" role="status">正在提交采集任务…</p>;
  if (!batch) return null;
  const running = batch.status === "running";
  const results = batch.results || [];
  const activeRow = sources.find(row=>row.id === batch.active_id);
  const active = activeRow?.alias || activeRow?.nickname || activeRow?.home;
  const expired = results.find(row=>row.signal === "auth_required");
  const expiredPlatform = sources.find(row=>row.id === expired?.target_id)?.platform;
  const skipped = results.filter(row=>row.status === "skipped").length;
  const incomplete = results.filter(row=>["failed","partial"].includes(row.status)).length;
  const completed = results.filter(row=>row.status === "completed").length;
  const allSkipped = !running && skipped === batch.total;
  const newWorks = results.reduce((sum, row)=>sum + row.new, 0);
  const filtered = results.reduce((sum, row)=>sum + (row.ai_filtered || 0), 0);
  const issues = new Map();
  for (const row of results) {
    if (row.screening_note) issues.set(row.screening_note, (issues.get(row.screening_note) || 0) + 1);
    if (row.status === "completed" || !row.reason) continue;
    issues.set(row.reason, (issues.get(row.reason) || 0) + 1);
  }
  return <div className={(allSkipped || incomplete ? "studio-error" : "studio-notice") + " col collection-progress"}>
    <div role="status" className="col">
      <strong>{running ? "正在采集对标作品" : batch.status === "canceled" ? "本轮采集已停止" :
        allSkipped ? "本轮全部跳过" : "本轮采集已结束"}</strong>
      <span>已处理 {batch.current} / {batch.total} · 成功 {completed} 个 · 跳过 {skipped} 个 · 新增 {newWorks} 条
        {!!filtered && " · AI 过滤 " + filtered + " 条"}
        {!!incomplete && " · 未完整采集 " + incomplete + " 个"}</span>
      {running && <small>{active ? "当前 " + active + " · " : ""}
        {batch.next_allowed_at ? "等待读取间隔，预计 " + time(batch.next_allowed_at) + " 继续" :
          active ? "正在读取作品" : "已提交，等待开始"}</small>}
      {[...issues].map(([reason, count])=><small key={reason}>{count} 个账号 · {reason}</small>)}
    </div>
    {running && <progress aria-label="采集进度" value={batch.current} max={batch.total}/>}
    {!running && expiredPlatform && <div><Action className="outline" onClick={()=>login(expiredPlatform)}>重新扫码登录</Action></div>}
  </div>;
}

export function Sources({accounts, sources, refresh, works, start, setStart, login,
  riskByAccount, refreshRisk, collection, collect, submittingCollection}) {
  const [page, setPage] = useState(1);
  const [edit, setEdit] = useState(null);
  const [removing, setRemoving] = useState(null);
  const removingName = removing && (removing.alias || removing.nickname || removing.home || removing.sec_uid);
  const [binding,setBinding] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const rows = sources.filter(row => row.target_kind === "creator").sort((a,b) => b.id - a.id);
  const enabled = rows.filter(canCollect);
  const pending = rows.filter(row => !row.account_id || !row.sec_uid);
  const groups = [...WATCH_PLATFORMS].flatMap(platform => {
    const candidates = pending.filter(row => row.platform === platform && row.home);
    const readers = readersFor(accounts, platform).filter(a => !riskByAccount[a.id]?.manual_review_required);
    return [
      {platform, readers, rebind:false, targets:candidates.filter(row => row.binding_pending && (!row.account_id || row.last_error))},
      {platform, readers, rebind:true, targets:candidates.filter(row => row.rebind_required)},
    ];
  }).filter(group => group.targets.length);
  const waitingAccounts = accounts.filter(account => riskByAccount[account.id]?.manual_review_required &&
    rows.some(row => row.account_id === account.id || (!row.account_id && row.platform === account.platform)));
  const results = Object.fromEntries((collection?.results || []).map(result => [result.target_id, result]));
  const collectionBusy = submittingCollection || collection?.status === "running";
  const pageNow = Math.min(page, Math.max(1, Math.ceil(rows.length / 10)));
  const onPage = rows.slice((pageNow - 1) * 10, pageNow * 10);
  async function perform(task) {
    setError(""); setMessage("");
    try { setMessage(await task() || ""); refresh(); }
    catch (failure) { setError(failure.message); }
  }
  return <>
    <div className="sheet">
      <div className="row toolsRow"><small>{rows.length} 个对标账号</small>
        <div className="toolbar">
          <Action className="outline" icon="refresh" disabled={collectionBusy || !enabled.length}
            onClick={()=>perform(()=>collect([]))}>
            {submittingCollection ? "正在提交…" : collectionBusy ? "正在采集…" :
              "采集全部已启用" + (enabled.length ? "（" + enabled.length + "）" : "")}
          </Action>
          <label className="btn link"><I name="upload"/>导入 YML
          <input type="file" accept=".yml,.yaml" hidden onChange={e => {
            const file = e.target.files?.[0];
            e.target.value = "";
            if (file) perform(async () => {
              const form = new FormData(); form.append("file", file);
              const reply = await api("/api/studio/sources-import", {method:"POST", body:form});
              if (reply.added) setPage(1);
              const skipped = reply.skipped?.length ? "。第 " + reply.skipped.join("、") +
                " 条只有名称，同平台已有同名主页，已跳过。请核对主页后再导入。" : "";
              return "已导入，添加 " + reply.added + " 个，更新 " + reply.updated + " 个" + skipped;
            });
          }}/>
        </label><a className="link" href="/api/studio/sources.yml" download>导出 YML</a></div>
      </div>
      <CollectionProgress batch={collection} submitting={submittingCollection} sources={rows} login={login}/>
      {waitingAccounts.map(account => <div className="studio-notice verification-row" key={account.id}>
        <p>{accountName(account)} 待平台验证。完成验证后可恢复主页识别和作品采集。</p>
        <VerificationActions account={account} onClear={()=>{refreshRisk();refresh();}}/>
      </div>)}
      {groups.map(({platform,targets,readers,rebind}) => <div className="row studio-notice" key={platform + rebind}>
        <p>{platformName(platform)} · {targets.length} 个对标{rebind ? "的原抓取源已删除" : "待处理"}</p>
        {readers.length ? <Action className="outline" onClick={()=>setBinding({platform,targets,readers,rebind})}>
          {rebind ? "重新绑定并启用" : "批量绑定并启用"}
        </Action> : <Action className="outline" onClick={()=>login(platform)}>连接{platformName(platform)}抓取账号</Action>}
      </div>)}
      <Alert error={error}/>{message && <p className="studio-notice" role="status">{message}</p>}
      {onPage.map(row => {
        const waiting = !row.account_id || !row.sec_uid;
        const pendingLabel = !row.home ? "需补主页" : row.last_error ? "识别失败" :
          !row.account_id ? "待绑定" : "待后台识别";
        const verification = (row.enabled || row.binding_pending) && riskByAccount[row.account_id]?.manual_review_required;
        const loginExpired = (row.enabled || row.binding_pending) && riskByAccount[row.account_id]?.status === "auth_invalid";
        const inBatch = collection?.status === "running" && collection.target_ids.includes(row.id) && !results[row.id];
        return <div className="listRow accountLine" key={row.id}>
        <Mark platform={row.platform}/><div className="summaryCol">
          <h3>{row.alias || row.nickname || row.home || row.sec_uid}</h3>
          <div className="subtitle">{platformName(row.platform)} · {row.content_count || 0} 条作品
            <span className={"tag " + (row.enabled && !verification && !loginExpired ? "ok" : "")}>{verification ? "待平台验证" : loginExpired ? "抓取源待登录" :
              row.rebind_required ? "抓取源已删除 · 待重绑" : waiting ? (row.binding_pending ? pendingLabel : "已暂停 · 待绑定") :
              row.enabled ? row.last_scan_at ? "已启用" : "待首次采集" : "已暂停"}</span>
          </div>
          <div className="subtitle">抓取源 {accounts.some(a => a.id === row.account_id) ?
            accountName(accounts.find(a => a.id === row.account_id)) : "未绑定"} · 最近采集 {time(row.last_scan_at)}
            {row.platform === "douyin" && /^MS4w[\w-]+$/.test(row.sec_uid) && <> · <OriginalWorkLink url={"https://www.douyin.com/user/" + row.sec_uid}>抖音主页</OriginalWorkLink></>}
          </div>
          {row.enabled && <div className="subtitle">
            采集间隔 {row.interval_seconds % 3600 === 0 ? row.interval_seconds / 3600 + " 小时" : row.interval_seconds / 60 + " 分钟"}
            {row.next_auto_run_at && !waiting && !verification && !loginExpired &&
              (Date.parse(row.next_auto_run_at) > Date.now() ? " · 下次自动采集 " + time(row.next_auto_run_at) : " · 等待后台采集")}
          </div>}
          {inBatch ? <small>{collection.active_id === row.id ?
            collection.next_allowed_at ? "等待账号读取间隔" : "正在读取作品" : "等待采集"}</small> :
            results[row.id] ? <small>本轮手动采集 · {collectionResult(results[row.id])}</small> :
            row.last_error && <small>{row.last_error}</small>}
        </div>
        <div className="toolbar"><Action disabled={!row.enabled} onClick={() => works(row.id)}>查看作品</Action>
          <Action onClick={() => setEdit(row)}>{row.rebind_required ? "重新绑定" : waiting ? !row.home ? "补主页" : row.last_error ? "修改并重试" : "绑定" : "编辑"}</Action>
          <Action disabled={waiting && !row.binding_pending} onClick={() => perform(async () => {
            await api("/api/monitors/" + row.id + "/toggle", {method:"POST"});
          })}>{row.enabled || row.binding_pending ? "暂停" : "启用"}</Action>
          <Action disabled={!canCollect(row) || collectionBusy} onClick={()=>perform(()=>collect([row.id]))}>采集</Action>
          <Action className="link source-delete" onClick={()=>setRemoving(row)}>删除</Action>
        </div>
      </div>;})}
      {!rows.length && <Empty title="暂无对标账号" icon="search">添加一个对标账号，或上传整理好的 YML。</Empty>}
    </div>
    <Pager total={rows.length} size={10} page={pageNow} set={setPage}/>
    {binding && <BindSources platform={binding.platform} pending={binding.targets} readers={binding.readers} rebind={binding.rebind}
      close={()=>setBinding(false)} started={receipt=>{
        setMessage("已指定抓取源 " + receipt.bound + " 个，识别成功后自动启用");refresh();setBinding(false);
      }}/>}
    {(start || edit) && <SourceForm source={edit} accounts={accounts} close={() => {setStart(false);setEdit(null);}}
      saved={result => {if (!edit) setPage(1);setStart(false);setEdit(null);refresh();setMessage(result.binding_pending ? "已保存，主页和抓取源齐全后自动启用" : "已保存对标账号");}}/>}
    {removing && <DeleteDialog title="删除对标账号" path={"/api/monitors/" + removing.id}
      close={()=>setRemoving(null)} deleted={()=>{
        setRemoving(null);setError("");setMessage("已删除对标账号「" + removingName + "」");refresh();
      }}>
      <p>删除「{removingName}」后将停止采集，其作品也会从对标作品列表和新选题中移除。历史记录、视频文件和逐字稿会保留。</p>
    </DeleteDialog>}
  </>;
}

function OriginalWorkLink({url, className, children}) {
  if (typeof url !== "string" || !/^https?:\/\//.test(url)) return null;
  return <a className={className} href={url} target="_blank" rel="noreferrer">{children}</a>;
}

function WorkDetail({record, own, close}) {
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [localFailed, setLocalFailed] = useState(false);
  const [trackingDownload, setTrackingDownload] = useState(record.download_status === "downloading");
  const [retryingDownload, setRetryingDownload] = useState(false);
  const extracting = ["queued","preparing","transcribing","analyzing"].includes(status);
  const {data, error:loadError} = useResource(own ?
    "/api/account-works/" + record.id + "/metrics" : "/api/studio/benchmark/" + record.id,
  refresh, !own && (extracting || trackingDownload) ? 1500 : 0);
  const snapshots = own ? data || [] : data?.snapshots || [];
  const link = record.source_url || data?.source_url;
  const douyinId = record.platform === "douyin" && (own ? record.item_id : record.aweme_id);
  const embed = douyinId && /^[0-9]+$/.test(douyinId)
    ? "https://open.douyin.com/player/video?vid=" + douyinId + "&autoplay=0" : null;
  useEffect(() => {
    if (data?.transcript_status) setStatus(data.transcript_status);
  }, [data?.transcript_status]);
  useEffect(() => {
    if (data?.media_status === "downloading") setTrackingDownload(true);
    if (["ready", "failed", "skipped"].includes(data?.media_status)) setTrackingDownload(false);
  }, [data]);
  async function download() {
    if (retryingDownload) return;
    setRetryingDownload(true);
    setError("");
    try {
      const reply = await api("/api/contents/batch-download", {method:"POST", body:{ids:[record.id]}});
      if (reply.queued || reply.skipped_running) setTrackingDownload(true);
      setRefresh(prev => prev + 1);
    } catch (ex) { setError(ex.message); }
    finally {setRetryingDownload(false);}
  }
  async function extract() {
    setError("");
    try {
      const value = await api("/api/transcripts/extract", {method:"POST", body:{
        source_kind:"monitor", source_id:record.id, include_comments:false, raw_only:true,
      }});
      setStatus(value.transcript?.status || "queued");
      setRefresh(prev => prev + 1);
    } catch (ex) { setError(ex.message); }
  }
  return <Modal close={close} title={data?.title || record.title || record.desc || "作品详情"} wide>
    <div className="col">
      <div className="row wrap">
        <div className="subtitle"><Mark platform={record.platform}/>{platformName(record.platform)} · {time(record.create_time)}</div>
        <OriginalWorkLink url={link}>
          {record.platform === "douyin" ? "在抖音打开原作" : "查看平台原作"}
        </OriginalWorkLink>
      </div>
      <Alert error={loadError || error}/>
      {data?.local_video && !localFailed ?
        <video className="detail-video" src={data.local_video} controls playsInline onError={()=>setLocalFailed(true)}/> :
        embed && <iframe className="detail-embed" title="抖音作品播放器" src={embed} allowFullScreen/>}
      <div><h3>发布文案</h3><p className="extract">{data?.description || record.desc || "未取得"}</p></div>
      {!own && record.media_type === "video" && <div className="col"><div className="row"><h3>逐字稿</h3>
        {data?.transcript && !data?.transcript_corrected && !extracting && <Action onClick={extract}>纠错并转简体</Action>}
        {!data?.transcript && !extracting && data?.local_video && <Action onClick={extract}>提取逐字稿</Action>}
        {!data?.transcript && !extracting && data && !data.local_video && !trackingDownload &&
          <Action onClick={download} disabled={retryingDownload}>
            {data.media_status === "failed" ? "重试下载视频" : "下载视频"}
          </Action>}
      </div>{data?.transcript && <small>{data.transcript_corrected ? "模型已纠错" : "原始转写，尚未纠错"}{extracting ? " · 正在纠错…" : ""}</small>}
      {status === "failed" && data?.transcript && data.transcript_error &&
        <Alert error={"已保留原始转写，纠错未完成。" + data.transcript_error}/>}
      <p className="extract">{data?.transcript || (extracting ? "正在提取…" :
        trackingDownload ? "正在等待视频下载完成…" :
        data && !data.local_video ? data.media_error || "需要先下载视频才能提取逐字稿" :
        status === "failed" ? data?.transcript_error || "提取失败，可重试。" : "尚无逐字稿")}</p></div>}
      <h3>采集记录</h3>
      {snapshots.length ? <div className="scroll"><table>
        <thead><tr><th>采样时间</th>{metricFields.map(([key,name]) => <th key={key}>{name}</th>)}</tr></thead>
        <tbody>{snapshots.map((sample, index) => <tr key={index}><td>{time(sample.captured_at)}</td>
          {metricFields.map(([key]) => <td key={key}>
            {key === "play_count" && sample[key] == null ? "未取得" : count(sample[key])}</td>)}</tr>)}</tbody>
      </table></div> : <small>{!data && !loadError ? "正在读取采集记录…" : "暂无明确口径的采样"}</small>}
    </div>
  </Modal>;
}

export function Works({own = false, filter, setFilter, accounts, sources, onTopics, onSources, riskByAccount = {}, collection}) {
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(6);
  const [detail, setDetail] = useState(null);
  const [reload, setReload] = useState(0);
  const [notice, setNotice] = useState("");
  const [syncing, setSyncing] = useState(false);
  const names = own ? accounts : sources.filter(row => row.target_kind === "creator" && row.enabled);
  const selected = names.some(row => String(row.id) === filter) ? filter : "";
  const source = own ?
    "/api/studio/own-works?page=" + page + "&page_size=" + size + (selected ? "&account_id=" + selected : "") :
    "/api/contents?paginate=true&active_benchmarks=true&sort=create_desc&max_video_seconds=600&page=" + page + "&page_size=" + size +
      (selected ? "&target_id=" + selected : "");
  const {data, error} = useResource(source, reload, own ? 5000 : 10000);
  const items = data?.items || [];
  const actions = useCardActions({items,filter:own + ":" + selected,refresh:() => setReload(n => n + 1)});
  const latest = useResource(!own && items.length ? "/api/studio/benchmark-metrics?" +
    new URLSearchParams(items.map(item => ["ids", item.id])) : null, reload).data || blankMetrics;
  const relevant = sources.filter(row => canCollect(row) && (!selected || String(row.id) === selected));
  const blocked = relevant.filter(row => riskByAccount[row.account_id]?.manual_review_required).length;
  const maxPage = Math.max(1, Math.ceil((data?.total || 0) / size));
  useEffect(() => {if (filter !== selected) setFilter(selected);}, [filter, selected, setFilter]);
  useEffect(() => setPage(1), [selected]);
  useEffect(() => {if (data && page > maxPage) setPage(maxPage);}, [data, page, maxPage]);
  async function sync() {
    if (!selected || syncing) return;
    setSyncing(true);setNotice("");
    try {
      setNotice("正在提交同步，可切换页面，结果可在后台任务中查看。");
      const result = await api("/api/accounts/" + selected + "/works/sync", {method:"POST"});
      setNotice(result.phase_label || "同步完成");
      setReload(n => n + 1);
    } catch (ex) {setNotice(ex.message);}
    finally {setSyncing(false);}
  }
  return <>
    <div className="row toolsRow">
      <div className="toolbar">
        <select aria-label={own ? "筛选我的账号" : "筛选对标账号"} value={selected} onChange={e => setFilter(e.target.value)}>
          <option value="">全部{own ? "我的" : "对标"}账号</option>
          {names.map(row => <option value={row.id} key={row.id}>{own ? accountName(row) : row.alias || row.nickname || row.sec_uid}</option>)}
        </select>
        <small>{data?.total ?? "—"} 条作品 · 最新发布在前</small>
      </div>
      <div className="toolbar">
        <select aria-label="每页作品数" value={size} onChange={e => {setSize(Number(e.target.value));setPage(1);}}>
          {[6,12,24].map(n => <option key={n} value={n}>每页 {n} 条</option>)}
        </select>
        {!own && actions.controls}
        {own ? <Action className="outline" icon="refresh" onClick={sync} disabled={!selected || syncing}>同步作品</Action> :
          !actions.managing && <Action className="primary" icon="spark" onClick={onTopics}>去选题</Action>}
      </div>
    </div>
    <Alert error={error}/>{notice && <p className="studio-notice" role="status">{notice}</p>}
    {!own && actions.feedback}
    {data ? <div className="gallery">
      {items.map(item => {
        const sourceName = own ? accountName(accounts.find(row => row.id === item.account_id) || {id:item.account_id}) :
          item.source?.name || platformName(item.platform);
        const metrics = own ? item : latest[item.id] || blankMetrics;
        const title = item.title || item.desc || "未取得标题";
        return <article className="piece work" key={item.id}>
          {!own && actions.card(item)}
          {(own || !actions.managing) && <><button className="work-preview" type="button" aria-label={"预览 · " + title} onClick={() => setDetail(item)}/>
          <OriginalWorkLink url={item.source_url} className="work-original"><I name="external"/>打开原作</OriginalWorkLink></>}
          <Art src={item.cover_url || null} kind={item.media_type} metric={metrics.play_count}
            showMissingPlays={!own && item.platform === "douyin"}/>
          <div className="tileBody"><div className="subline"><Mark platform={item.platform}/>{sourceName} · {time(item.create_time)}</div>
            <h3>{title}</h3>
            <div className="dataLine">{metricFields.slice(1).map(([key,name,icon]) => <span key={key} title={name}>
              <I name={icon}/>{count(metrics[key])}</span>)}</div>
          </div>
        </article>;
      })}
      {!items.length && <Empty icon="film" title="暂无作品">{own ? "选择账号后可同步作品。" : <>
        <p>{blocked ? blocked + " 个对标的抓取账号待平台验证，当前无法读取作品。" :
          collection?.status === "running" ? "正在采集，作品入库后会自动显示。" :
          relevant.length ? "采集到符合时间范围的作品后会显示在这里。" : "先绑定抓取账号并启用对标。"}</p>
        <Action onClick={onSources}>查看对标账号</Action>
      </>}</Empty>}
    </div> : !error && <p role="status">正在读取作品…</p>}
    <Pager total={data?.total || 0} size={size} page={page} set={setPage}/>
    {detail && <WorkDetail record={detail} own={own} close={() => setDetail(null)}/>}
  </>;
}

export function Accounts({rows, works, benchmarks, login, riskByAccount, refreshRisk, onDeleted}) {
  const [page, setPage] = useState(1);
  const [removing, setRemoving] = useState(null);
  const [message, setMessage] = useState("");
  const pageNow = Math.min(page, Math.max(1, Math.ceil(rows.length / 10)));
  function deleted(result) {
    const stopped = result.disabled_rules + result.disabled_monitors;
    setMessage("已删除账号「" + accountName(removing) + "」" +
      (result.canceled_tasks ? "，已取消 " + result.canceled_tasks + " 个任务" : "") +
      (stopped ? "，已停用 " + stopped + " 项监控或规则" : "") +
      (result.profile_cleanup_error ? "。登录资料未清理：" + result.profile_cleanup_error : ""));
    setRemoving(null);
    onDeleted(removing.id);
  }
  return <>
    {message && <p className="studio-notice" role="status">{message}</p>}
    {rows.length ? <div className="sheet">
      {rows.slice((pageNow - 1) * 10, pageNow * 10).map(row => {
        const needsVerification = riskByAccount[row.id]?.manual_review_required;
        return <div className="listRow accountLine" key={row.id}>
        <Mark platform={row.platform}/><div className="summaryCol"><h3>{accountName(row)}</h3>
          <div className="subtitle">{platformName(row.platform)} · #{row.id}
            <span className={"tag " + (row.status === "active" ? "ok" : "")}>{row.status === "active" ? "已连接" : "待重登"}</span>
          </div>{needsVerification && <small>平台要求额外验证，采集与发布已暂停。</small>}</div>
        <div className="toolbar">
          <Action onClick={() => works(row.id)}>我的作品</Action>
          {WATCH_PLATFORMS.has(row.platform) && <Action onClick={benchmarks}>对标设置</Action>}
          {row.status !== "active" && <Action onClick={() => login(row.platform)}>重新登录</Action>}
          {needsVerification && <VerificationActions account={row} onClear={refreshRisk}/>}
          <Action className="link source-delete" onClick={()=>setRemoving(row)}>删除</Action>
        </div>
      </div>;})}
    </div> : <Empty title="还没有连接账号" icon="user">连接媒体账号后，可管理作品和选择发布目标。</Empty>}
    <Pager total={rows.length} size={10} page={pageNow} set={setPage}/>
    {removing && <DeleteDialog title="删除账号" path={"/api/accounts/" + removing.id}
      close={()=>setRemoving(null)} deleted={deleted}>
      <p>确定从当前工作区删除{platformName(removing.platform)}账号「{accountName(removing)}」（#{removing.id}）吗？</p>
      <p>删除后会清理该账号的独立登录资料，取消待执行任务，停用关联监控和规则。{removing.monitor_count > 0 &&
        "关联的 " + removing.monitor_count + " 个对标订阅需重新绑定抓取源。"}</p>
      <p>草稿和历史记录会保留。平台账号及已发布的作品不受影响。</p>
    </DeleteDialog>}
  </>;
}

export function Login({platform, close, saved}) {
  const view = React.useRef(null);
  useEffect(() => () => view.current?.close(), []);
  const [chosen, setChosen] = useState(platform || "douyin");
  const [task, setTask] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [info, setInfo] = useState("");
  useEffect(() => {
    if (!task) return;
    let alive = true;
    let timer;
    async function poll() {
      try {
        const result = await api("/api/login/browser/poll?task_id=" + encodeURIComponent(task));
        if (!alive) return;
        setError("");
        if (result.status === "confirmed") { saved(); return; }
        if (["expired","error"].includes(result.status)) {
          view.current?.close(); setInfo("");
          setTask(null); setBusy(false); setError(result.error || result.message || "扫码未完成，请重试");
          return;
        }
        if (result.status === "verification") setInfo("请在弹出的平台窗口完成额外验证");
        if (result.status === "persisted") setInfo("扫码成功，正在核对账号并保存登录状态");
      } catch (ex) {
        if (!alive) return;
        if (ex.status === 404) {
          view.current?.close(); setInfo(""); setTask(null); setBusy(false); setError("登录任务已结束，请核对账号后重试。");
        } else {
          setError("暂时无法查询登录结果，正在重试。");
          timer = setTimeout(poll, 2500);
        }
        return;
      }
      timer = setTimeout(poll, 1200);
    }
    timer = setTimeout(poll, 1000);
    return () => {alive = false; clearTimeout(timer);};
  }, [task, saved]);
  async function connect() {
    setBusy(true); setError("");
    try {
      view.current = openPlatformView({platform:chosen, onStatus:setInfo});
      const result = await api("/api/login/" + PLATFORMS[chosen][4] + "/start", {method:"POST"});
      setTask(result.task_id);
      view.current.start({task_id:result.task_id});
    } catch (ex) { view.current?.close(); setInfo(""); setBusy(false); setError(ex.message); }
  }
  function reopen() {
    view.current?.close();
    try {
      view.current = openPlatformView({platform:chosen, onStatus:setInfo});
      view.current.start({task_id:task});
      setError("");
    } catch (ex) { setError(ex.message); }
  }
  return <Modal title="连接媒体平台" close={close}>
    <div className="col"><label>选择平台<select value={chosen} disabled={busy} onChange={e => setChosen(e.target.value)}>
      {Object.keys(PLATFORMS).map(key => <option key={key} value={key}>{platformName(key)}</option>)}
    </select></label>
    <p>在新窗口中扫码或按{platformName(chosen)}页面提示登录。连接完一个账号后，可以继续添加同平台的其他账号。</p>
    {info && <p role="status">{info}</p>}<Alert error={error}/>
    <div className="toolbar"><Action className="primary" disabled={busy} onClick={connect}>{busy ? "等待登录" : "打开扫码窗口"}</Action>
      {task && <Action onClick={reopen}>重新打开窗口</Action>}
      <Action onClick={close}>关闭</Action></div></div>
  </Modal>;
}
