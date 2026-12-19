import {jobResult} from "./jobResult";
import React, { useEffect, useRef, useState } from "react";
import { useCardActions, api, useResource, I, Action, Alert, Art, Empty, Mark, Modal, Pager, Tabs, platformName, accountName, time } from "./shared";
import { effectiveContent, PreviewCard } from "./preview";
import {openPlatformView} from "./loginView";
import {DraftHistory} from "./records";

const IMAGE_INPUT = ".png,.jpg,.jpeg,.webp";
const VIDEO_INPUT = ".mp4,.webm,.mov,.m4v";

export function DraftShelf({accounts, open, records, create, help}) {
  const [kind,setKind] = useState("");
  const [query,setQuery] = useState("");
  const [page,setPage] = useState(1);
  const [creating,setCreating] = useState(false);
  const [reload,setReload] = useState(0);
  const params = new URLSearchParams({page, page_size:6});
  if (kind) params.set("kind",kind);
  if (query.trim()) params.set("q",query.trim().slice(0,120));
  const {data,error} = useResource("/api/drafts?" + params, reload, 3000);
  const actions = useCardActions({draft:true,items:data?.items || [],filter:kind + ":" + query,
    refresh:copied => {if (copied) {setQuery("");setPage(1);} setReload(n => n + 1);}});
  const maxPage = Math.max(1, Math.ceil((data?.total || 0) / 6));
  useEffect(() => {if (data && page > maxPage) setPage(maxPage);}, [data,page,maxPage]);
  return <>
    <div className="row tabBar">
      <Tabs className="chips" aria="草稿类型" choices={[["","全部"],["video","视频"],["article","文章"]]}
        value={kind} set={value => {setKind(value);setPage(1);}}/>
      <div className="toolbar"><Action onClick={help}>接入说明</Action>
        <Action className="primary" icon="plus" onClick={() => setCreating(true)}>新建草稿</Action></div>
    </div>
    <div className="row toolsRow"><label className="search"><I name="search"/>
      <input aria-label="搜索草稿标题" placeholder="搜索草稿标题" value={query} onChange={e => {setQuery(e.target.value);setPage(1);}}/>
    </label><div className="toolbar"><small>{data?.total ?? "—"} 份草稿</small>{actions.controls}</div></div>
    {actions.feedback}
    <Alert error={error}/>
    {data && <div className="gallery">{data.items.map(row => {
      const targets = row.targets.map(id => accounts.find(a => a.id === id)).filter(Boolean);
      const platforms = [...new Set(targets.map(account => account.platform))];
      return <article className="piece draftRow" key={row.id}>
        {actions.card(row)}
        <Art src={row.cover_url} videoUrl={row.video_url} kind={row.type} label={row.type === "video" ? "视频" : "文章"}/>
        <div className="tileBody">
          <div className="badges"><span className={"tag " + (row.origin === "api" ? "violet" : "")}>{row.origin === "api" ? "接口来稿" : "本地草稿"}</span>
            <small>{time(row.updated_at)}{row.topic_id ? " · 选题 #" + row.topic_id : ""}</small></div>
          <h2>{row.title || "未命名草稿"}</h2>
          <DraftHistory history={row.publish_history} open={()=>records(row.id)} disabled={actions.managing}/>
          <div className="bottomLine"><div className="stackMarks">
            {platforms.map(p => <Mark platform={p} key={p}/>)}<span>已选 {targets.length} 个账号</span>
          </div><Action className="goEdit" disabled={actions.managing} icon="eye" onClick={() => open(row.id)}>预览与发布</Action></div>
        </div>
      </article>;
    })}{!data.items.length && <Empty title={query ? "未找到匹配的草稿" : "暂无草稿"} icon="captions">
      {query ? "试试其他标题关键词。" : "新建视频或文章，或通过接口上传来稿。"}
    </Empty>}</div>}
    {!data && !error && <small role="status">正在读取草稿…</small>}
    <Pager total={data?.total || 0} size={6} page={page} set={setPage}/>
    {creating && <Modal title="新建草稿" close={() => setCreating(false)}>
      <div className="toolbar">
        <Action className="outline" icon="film" onClick={() => {setCreating(false);create("video");}}>视频草稿</Action>
        <Action className="outline" icon="captions" onClick={() => {setCreating(false);create("article");}}>文章草稿</Action>
      </div>
    </Modal>}
  </>;
}

const tagsText = items => (items || []).map(t => "#" + t).join(" ");
const tagsOf = value => value.split(/[\s,，]+/u).map(item => item.replace(/^#+/, "")).filter(Boolean);
const paras = content => content.blocks.filter(row => row.type === "text").map(row => row.text).join("\n\n") || content.body;

function FileInput({label, accept, multiple, onFiles, busy}) {
  return <label className="btn link"><I name={accept === VIDEO_INPUT ? "film" : "image"}/>{label}
    <input type="file" accept={accept} hidden multiple={multiple} disabled={busy}
      onChange={e => {const files = [...e.target.files]; e.target.value = ""; if (files.length) onFiles(files);}}/>
  </label>;
}

function ArticleBlocks({blocks, assets, change, upload, disabled}) {
  const append = after => change([...blocks, after]);
  function move(index, delta) {
    const next = [...blocks];
    [next[index], next[index + delta]] = [next[index + delta], next[index]];
    change(next);
  }
  return <div className="col">
    <div className="row wrap"><h3>图文正文</h3>
      <div className="toolbar"><Action icon="plus" onClick={() => append({type:"text",text:"",asset:null})}>文字</Action>
        <FileInput label="图片" accept={IMAGE_INPUT} multiple busy={disabled} onFiles={files =>
          upload(files, keys => change([...blocks, ...keys.map(asset => ({type:"image",text:"",asset}))]))}/></div>
    </div>
    {blocks.map((row,index) => <div className="block" key={index}>
      {row.type === "image" ? <img src={assets[row.asset]?.url} alt={assets[row.asset]?.name || "正文图"}/> :
        <textarea aria-label={"第 " + (index + 1) + " 段文字"} value={row.text} placeholder="输入正文段落"
          onChange={e => change(blocks.map((block,i) => i === index ? {...block,text:e.target.value} : block))}/>}
      <div className="row"><small>{row.type === "image" ? assets[row.asset]?.name : "文字"}</small>
        <div className="toolbar">
          <Action disabled={!index} onClick={() => move(index,-1)}>上移</Action>
          <Action disabled={index === blocks.length - 1} onClick={() => move(index,1)}>下移</Action>
          <Action onClick={() => change(blocks.filter((_,i) => i !== index))}>删除</Action>
        </div>
      </div>
    </div>)}
    {!blocks.length && <small>添加文字段落和图片，可按顺序编排。</small>}
  </div>;
}

function AccountOverride({account, content, current, update, close}) {
  const draft = effectiveContent(content,current);
  const before = content.type === "article" ? paras(content) : content.body;
  const [value,setValue] = useState({title:draft.title, body:content.type === "article" ? paras(draft) : draft.body, tags:tagsText(draft.topics)});
  return <Modal title={platformName(account.platform) + " · " + accountName(account)} close={close}>
    <form className="col" onSubmit={e => {
      e.preventDefault();
      const topics = tagsOf(value.tags);
      const next = {};
      if (value.title !== content.title) next.title = value.title;
      if (value.body !== before) next.body = value.body;
      if (JSON.stringify(topics) !== JSON.stringify(content.topics)) next.topics = topics;
      update(Object.keys(next).length ? next : null);
    }}>
      <label>标题<input maxLength={200} value={value.title} onChange={e => setValue({...value,title:e.target.value})}/></label>
      <label>文案<textarea rows={5} value={value.body} onChange={e => setValue({...value,body:e.target.value})}/></label>
      {content.type === "article" && <small>按空行区分段落。正文图片位置沿用公共稿，可在预览中查看。</small>}
      <label>话题<input value={value.tags} onChange={e => setValue({...value,tags:e.target.value})}/></label>
      <div className="toolbar"><button type="submit" className="primary">应用到此账号</button>
        <Action onClick={() => update(null)}>恢复公共稿</Action></div>
    </form>
  </Modal>;
}

function Confirmation({plan, timeValue, close, changeTime, reload, send, waiting, error}) {
  return <Modal title={timeValue === null ? "确认发布" : "定时发布"} close={close}>
    <div className="col">
      {timeValue !== null && <div className="col"><label>发布时间（本机时区）
        <input type="datetime-local" value={timeValue} onChange={e => changeTime(e.target.value)}/></label>
        <Action className="outline" disabled={!timeValue || waiting} onClick={reload}>检查排期</Action></div>}
      {plan && <div className="col">{plan.targets.map(row => <div className="account" key={row.account_id}>
        <Mark platform={row.platform}/><div><strong>{platformName(row.platform)} · {row.name || "#" + row.account_id}</strong>
          <div>{row.error || ((row.action === "draft" ? "保存到平台草稿箱" : "发布") +
            (row.scheduled_at ? " · " + time(row.scheduled_at) : ""))}</div>
        </div>
      </div>)}</div>}
      <Alert error={error}/>
      {plan?.ready && <small>任务在后台执行，可在发布记录查看每个账号的进度。
        {timeValue === null ?
          "将打开发布窗口，跟随当前执行的账号。关闭窗口不会取消任务。" : "到时可从发布记录打开平台页面处理验证。"}</small>}
      <div className="toolbar"><Action className="primary" icon="send" disabled={!plan?.ready || waiting} onClick={send}>
        {waiting ? "正在处理…" : "确认提交"}</Action><Action disabled={waiting} onClick={close}>取消</Action></div>
    </div>
  </Modal>;
}

export function DraftEditor({initial, accounts, accountsLoaded, riskByAccount, goBack, login, queued}) {
  const first = initial.content;
  const [draft,setDraft] = useState(initial);
  const [content,setContent] = useState(first.type === "article" && !first.blocks.length ?
    {...first,blocks:[{type:"text",text:first.body || "",asset:null}],body:""} : first);
  const [tags,setTags] = useState(tagsText(first.topics));
  const [assets,setAssets] = useState(initial.assets);
  const [targets,setTargets] = useState(initial.targets);
  const [overrides,setOverrides] = useState(initial.overrides);
  const [topic,setTopic] = useState(initial.topic_id || "");
  const [dirty,setDirty] = useState(false);
  const [ratio,setRatio] = useState(0);
  const [busy,setBusy] = useState(false);
  const [transfer,setTransfer] = useState("");
  const [error,setError] = useState("");
  const [notice,setNotice] = useState("");
  const [accountEdit,setAccountEdit] = useState(null);
  const [viewer,setViewer] = useState(null);
  const [confirm,setConfirm] = useState(false);
  const [schedule,setSchedule] = useState(null);
  const [plan,setPlan] = useState(null);
  const [planError,setPlanError] = useState("");
  const lock = useRef(false);
  const submission = useRef(null);
  const {data:topics} = useResource("/api/topics");
  const video = content.type === "video";
  const readyTypes = video ? new Set(["douyin","shipinhao","xhs","rednote","kuaishou","tiktok","bilibili","instagram","twitter","facebook","youtube"]) :
    new Set(["wechat_mp","toutiao","xhs","rednote","sohu","qq_content"]);
  function unavailable(account) {
    if (account.status !== "active") return "登录已失效";
    if (account.account_role === "crawler") return "仅用于采集";
    if (!readyTypes.has(account.platform)) return video ? "当前未接通视频发布" : "当前未接通文章发布";
    if (account.platform === "xhs" && !account.has_creator) return "需要小红书创作者登录";
    return "";
  }
  const candidates = accounts.filter(row => !unavailable(row));
  const selected = targets.map(id => candidates.find(row => row.id === id)).filter(Boolean);
  const selectedIds = selected.map(row => row.id);
  const hasRemovedTargets = accountsLoaded && targets.length !== selectedIds.length;
  const allSelected = candidates.length > 0 && selected.length === candidates.length;
  const verificationPending = selected.some(row => riskByAccount[row.id]?.manual_review_required);
  const effective = {...content, topics:tagsOf(tags)};
  const change = patch => {setContent(previous => ({...previous,...patch}));setDirty(true);};
  const toggle = id => {setTargets(previous => previous.includes(id) ? previous.filter(target => target !== id) : [...previous,id]);setDirty(true);};
  async function upload(files, update) {
    if (lock.current) return;
    lock.current=true; setBusy(true); setError("");
    try {
      const form = new FormData();
      files.forEach(file => form.append("files",file));
      setTransfer("正在上传素材…");
      const data = await new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open("POST", "/api/drafts/" + draft.id + "/assets");
        xhr.responseType = "json";
        xhr.upload.onprogress = e => {
          if (e.lengthComputable) setTransfer("正在上传素材 " + Math.floor(100 * e.loaded / e.total) + "%");
        };
        xhr.upload.onload = () => setTransfer("已传输，正在处理素材…");
        xhr.onerror = () => reject(new Error("上传连接中断，请刷新核对草稿"));
        xhr.onload = () => xhr.status === 202 && xhr.response?.job_id ? resolve(jobResult(xhr, xhr.response))
          : reject(new Error(xhr.response?.detail || "素材上传失败，请检查草稿"));
        xhr.send(form);
      });
      setAssets(previous => ({...previous,...Object.fromEntries(data.items.map(row => [row.id,row]))}));
      update(data.items.map(row => row.id));
    } catch (failure) {setError(failure.message);}
    finally {lock.current=false;setBusy(false);setTransfer("");}
  }
  async function save() {
    if (!dirty && !hasRemovedTargets) return draft.version;
    const saved = await api("/api/drafts/" + draft.id, {method:"PATCH",body:{
      version:draft.version,content:effective,targets:accountsLoaded ? selectedIds : targets,
      overrides,topic_id:topic ? Number(topic) : null,
    }});
    setDraft(saved);setTargets(saved.targets);setOverrides(saved.overrides);setDirty(false);setNotice("草稿已保存");
    return saved.version;
  }
  async function execute(operation, inDialog = false) {
    if (lock.current) return;
    lock.current = true;setBusy(true);setError("");setPlanError("");
    try {await operation();}
    catch (failure) {(inDialog ? setPlanError : setError)(failure.message);}
    finally {lock.current=false;setBusy(false);}
  }
  async function prepare(when) {
    submission.current = null;
    const version = await save();
    const args = {version, scheduled_at:when === null ? null : new Date(when).toISOString()};
    const next = await api("/api/drafts/" + draft.id + "/preview", {method:"POST",body:args});
    submission.current = {body:{...args,plan_hash:next.plan_hash},key:crypto.randomUUID()};
    setPlan(next);
  }
  function openConfirm(timed) {
    setConfirm(true);setSchedule(timed ? "" : null);setPlan(null);setPlanError("");
    if (!timed) void execute(() => prepare(null), true);
  }
  function send() {
    if (!submission.current || !plan?.ready) return;
    execute(async () => {
      const {body,key}=submission.current;
      let popup, warning = "";
      if (!body.scheduled_at) {
        try {popup = openPlatformView({publish:true});}
        catch {warning = "弹窗被拦截，可在下方打开平台页面。";}
      }
      let result;
      try {
        result = await api("/api/drafts/" + draft.id + "/publish", {method:"POST",body,
          signal:AbortSignal.timeout(20000),headers:{"Idempotency-Key":key}});
      } catch (failure) {
        popup?.close();
        if (!failure.status || failure.status >= 500)
          throw new Error("未能确认提交结果，请先查看发布记录。留在此窗口重试会沿用同一提交编号。");
        throw failure;
      }
      if (popup) {
        try {
          const target = result.tasks.length > 1 ? {batch_id:result.batch_id} : {publish_id:result.tasks[0].id};
          popup.start(target, result.tasks);
        }
        catch {popup.close(); warning = "请在下方重新打开平台页面。";}
      }
      setConfirm(false);queued(result, warning);
    }, true);
  }
  function editOverride(account, replacement){
    setOverrides(previous => {
      const next = {...previous};
      if (replacement) next[account.id] = replacement;
      else delete next[account.id];
      return next;
    });
    setDirty(true);setAccountEdit(null);
  }
  function returnToShelf(){
    if (!dirty || window.confirm("离开前未保存的改动会丢失。返回草稿箱？")) goBack();
  }
  return <>
    <div id="editorBar">
      <Action icon="prev" onClick={returnToShelf}>草稿箱</Action>
      <div className="seg"><button type="button" className="active"><I name={video ? "film" : "captions"}/>{video ? "视频" : "文章"}</button></div>
      <small>{draft.origin === "api" ? "接口来稿" : "本地草稿"}</small>
    </div>
    <div className="layout">
      <aside id="panel">
        <section><div className="row"><h2>发布账号 {selected.length}</h2>
          <Action icon="plus" onClick={login}>{accounts.length ? "连接其他账号" : "连接账号"}</Action>
          {!!candidates.length && <Action onClick={() => {
            setTargets(allSelected ? [] : candidates.map(row => row.id));setDirty(true);
          }}>{allSelected ? "取消全选" : "全选"}</Action>}
        </div>
        <div id="choices">{accounts.map(account => {
          const reason = unavailable(account);
          const picked = selectedIds.includes(account.id);
          const pending = riskByAccount[account.id]?.manual_review_required;
          return <button type="button" key={account.id} className={"account " + (picked ? "selected" : "")}
            aria-pressed={picked} onClick={() => toggle(account.id)} disabled={!!reason}>
            <Mark platform={account.platform}/><b>{platformName(account.platform)}</b>
            <span className="name">{accountName(account)}
              {(reason || pending) && <small>{account.status === "active" ? "已连接 · " : ""}
                {reason || "待平台验证，可预览"}</small>}</span>
            {!reason && <span className="check">{picked && <I name="check"/>}</span>}
          </button>;
        })}
        {!accounts.length && <p className="muted">{accountsLoaded ? "连接媒体平台后可选择发布账号。" : "正在读取账号…"}</p>}
        {hasRemovedTargets && <p className="muted">原有 {targets.length - selectedIds.length} 个目标当前不可用，保存时会移除。</p>}</div>
        </section>
        <section className="col">
          <h2>公共内容</h2>
          {video && <div className="media">
            {assets[content.cover] ? <img src={assets[content.cover].url} alt="视频封面"/> :
              assets[content.media] ? <video muted playsInline preload="metadata" src={assets[content.media].url + "#t=0.2"}/> : <I name="film"/>}
            <div><b>{assets[content.media]?.name || "视频素材"}</b><small>{ratio ? (ratio > 1 ? "横屏" : "竖屏") : "按原比例预览"}</small></div>
            <FileInput label={content.media ? "更换视频" : "添加视频"} accept={VIDEO_INPUT} busy={busy}
              onFiles={files => upload(files,keys => {setRatio(0);change({media:keys[0]});})}/>
          </div>}
          <div className="toolbar">
            <FileInput label={content.cover ? "更换封面" : "添加封面"} accept={IMAGE_INPUT} busy={busy}
              onFiles={files => upload(files,keys => change({cover:keys[0]}))}/>
            {content.cover && <Action onClick={() => change({cover:null})}>移除封面</Action>}
          </div>
          <label>标题<input maxLength={200} value={content.title} onChange={e=>change({title:e.target.value})}/></label>
          {video ? <label>视频描述<textarea rows={4} value={content.body} onChange={e=>change({body:e.target.value})}/></label> :
            <ArticleBlocks blocks={content.blocks} assets={assets} change={blocks=>change({blocks})} upload={upload} disabled={busy}/>}
          <label>话题<input value={tags} placeholder="多个话题用空格分隔" onChange={e=>{setTags(e.target.value);setDirty(true);}}/></label>
          {!!topics?.some(row => row.state === "adopted") && <label>关联已采用选题<select value={topic} onChange={e=>{setTopic(e.target.value);setDirty(true);}}>
            <option value="">暂不关联</option>
            {topics.filter(row=>row.state==="adopted").map(row=><option value={row.id} key={row.id}>{row.candidate.question}</option>)}
          </select></label>}
        </section>
      </aside>
      <main id="preview">
        <div className="row tools"><div className="flex"><h1>发布预览</h1>
          {!!selected.length && <span className="status desktop">按账号实时更新</span>}</div>
          {!!selected.length && <Action icon="eye" onClick={() => setViewer(selected[0])}>逐个预览</Action>}
        </div>
        {!selected.length ? <Empty title="选择发布账号后预览" icon="eye">可先编辑内容并保存草稿。</Empty> :
          <div id="cards" className={video ? "" : "paper"}>
          {selected.map(account => <PreviewCard key={account.id} account={account} content={effective} assets={assets}
            override={overrides[account.id]} wide={ratio>1} onRatio={setRatio}
            edit={()=>setAccountEdit(account)} zoom={()=>setViewer(account)}/>)}
        </div>}
      </main>
    </div>
    <footer className="studio-editor-footer">
      <div id="picked"><b>{new Set(selected.map(row => row.platform)).size} 个平台 · {selected.length} 个账号</b>
        <small>{verificationPending ? "请在「我的账号」完成平台验证后发布" :
          dirty ? "有未保存的改动" : "预览以平台实际展示为准"}</small></div>
      <div className="flex"><span className="status" role="status">{notice}</span>
        <Action className="outline" disabled={busy} onClick={()=>execute(async()=>{await save();setNotice("草稿已保存");})}>保存草稿</Action>
        <Action className="outline" icon="calendar" disabled={busy || !selected.length || verificationPending} onClick={()=>openConfirm(true)}>定时发布</Action>
        <Action className="primary" icon="send" disabled={busy || !selected.length || verificationPending} onClick={()=>openConfirm(false)}>立即发布 ({selected.length})</Action>
      </div>
    </footer>
    {transfer && <div role="status" className="studio-editor-error">{transfer}</div>}
    {error && <div className="studio-editor-error"><Alert error={error}/><button type="button" onClick={()=>setError("")}>关闭</button></div>}
    {accountEdit && <AccountOverride account={accountEdit} content={effective} current={overrides[accountEdit.id]} close={()=>setAccountEdit(null)}
      update={override=>editOverride(accountEdit,override)}/>}
    {viewer && selectedIds.includes(viewer.id) && <Modal title="逐个预览" close={()=>setViewer(null)}>
      <div className="col zoom"><select aria-label="切换预览账号" value={viewer.id}
        onChange={e=>setViewer(selected.find(a=>String(a.id)===e.target.value))}>
        {selected.map(a=><option value={a.id} key={a.id}>{platformName(a.platform)} · {accountName(a)}</option>)}
      </select><PreviewCard account={viewer} content={effective} assets={assets} override={overrides[viewer.id]}
        wide={ratio>1} onRatio={setRatio} expanded/></div>
    </Modal>}
    {confirm && <Confirmation plan={plan} timeValue={schedule} close={()=>{if(!busy) setConfirm(false);}}
      changeTime={value=>{setSchedule(value);setPlan(null);}} reload={()=>execute(()=>prepare(schedule),true)}
      send={send} waiting={busy} error={planError}/>}
  </>;
}
