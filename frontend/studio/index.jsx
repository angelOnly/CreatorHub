import React, { useCallback, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { ResearchPanel } from "../research";
import { DraftEditor, DraftShelf } from "./drafts";
import { Accounts, Login, Sources, Works } from "./library";
import { Jobs } from "./Jobs";
import { Records } from "./records";
import { StudioSettings } from "./settings";
import {api, useResource, I, Action, Alert, Modal, Tabs} from "./shared";

import {Credentials, LoginGate, logout} from "./auth";

const sections = {
  benchmark: [["sources","账号管理"],["bench-works","对标作品"],["research","生成选题"],["topics","选题库"]],
  account: [["accounts","账号管理"],["own-works","我的作品"],["position","账号定位"]],
};
const validRoutes = new Set(["drafts","records","settings",...Object.values(sections).flat().map(row=>row[0])]);
const sectionOf = route => sections.benchmark.some(([id]) => route === id) ? "benchmark" :
  sections.account.some(([id]) => route === id) ? "account" : "drafts";

function getLocation() {
  const draft = new URLSearchParams(location.search).get("item");
  const section = location.hash.slice(1);
  if (section === "records") return {route:section, historyId:draft};
  return {draft, route:validRoutes.has(section) ? section : "drafts"};
}

function Profile() {
  const {data,error} = useResource("/api/me/positioning");
  const [notice,setNotice] = useState("");
  const [failure,setFailure] = useState("");
  const [saved,setSaved] = useState(null);
  useEffect(()=>{if(data)setSaved(data);},[data]);
  return <div className="studio-profile">
    <Alert error={error || failure}/>
    {saved && <form className="col" onSubmit={async e => {
      e.preventDefault();setFailure("");setNotice("");
      try{setSaved(await api("/api/me/positioning",{method:"PUT",body:saved}));setNotice("账号定位已保存");}
      catch(ex){setFailure(ex.message);}
    }}>
      <label>共用账号定位<textarea rows={12} aria-label="账号定位 Markdown" value={saved.markdown}
        placeholder="直接粘贴 Markdown 原文" onChange={e=>setSaved({...saved,markdown:e.target.value})}/></label>
      <small>保存后，手动和定时采集会将这份定位与新作品的标题、文案交给工作区模型初筛，可能产生模型费用。留空时跳过初筛。生成选题也会使用这份定位。</small>
      <div className="toolbar"><button type="submit" className="primary">保存定位</button><span role="status">{notice}</span></div>
    </form>}
  </div>;
}

function ServiceHelp({close}) {
  return <Modal close={close} title="稿件接入" wide>
    <div className="col">
      <p>在「设置 → 个人 API Key」创建一次密钥，草稿投稿和 MCP 只读查询共用。</p>
      <p>本地程序调用 <code>POST /api/inbox</code> 上传待发布稿件。接口返回的 <code>preview_url</code> 可打开草稿预览。</p>
      <p>表单字段 <code>manifest</code> 填 UTF-8 JSON。附件用多个同名 <code>files</code> 字段，文件名要对应清单。</p>
      <pre className="extract">{JSON.stringify({request_id:"video-001",content:{type:"video",title:"测试视频",
        body:"发布文案",topics:["实测"],media:[{filename:"video.mp4"}]}},null,2)}</pre>
      <pre className="extract">{'curl.exe -H "Authorization: Bearer $env:CREATORHUB_API_KEY" -F "manifest=<manifest.json" -F "files=@video.mp4" ' + location.origin + "/api/inbox"}</pre>
      <p>文章使用 <code>content.type=article</code>，在 <code>blocks</code> 中按发布顺序填写文字块和图片块。使用同一编号重传时保留原稿件回执。</p>
    </div>
  </Modal>;
}

function Studio({user}) {
  const [addingUser,setAddingUser] = useState(false);
  const [here,setHere] = useState(getLocation);
  const [accountRev,setAccountRev] = useState(0);
  const [sourceRev,setSourceRev] = useState(0);
  const [login,setLogin] = useState(null);
  const [startSource,setStartSource] = useState(false);
  const [jobs,setJobs] = useState(false);
  const [taskNotice,setTaskNotice] = useState("");
  useEffect(() => {
    let timer;
    const changed = event => {
      clearTimeout(timer);
      setTaskNotice(event.detail ? "已加入后台，可切换页面。查看后台任务" : "");
      timer = setTimeout(() => setTaskNotice(""), 5000);
    };
    window.addEventListener("creatorhub:job", changed);
    return () => { clearTimeout(timer); window.removeEventListener("creatorhub:job", changed); };
  }, []);
  const [help,setHelp] = useState(false);
  const [benchFilter,setBenchFilter] = useState("");
  const [ownFilter,setOwnFilter] = useState("");
  const [notice,setNotice] = useState({});
  const [failure,setFailure] = useState("");
  const [creating,setCreating] = useState(false);
  const [collectionRev,setCollectionRev] = useState(0);
  const [submittingCollection,setSubmittingCollection] = useState(false);
  const [settingsDirty,setSettingsDirty] = useState(false);
  const markSettingsDirty = value => setSettingsDirty(value);
  const accounts = useResource("/api/accounts",accountRev);
  const risks = useResource("/api/risk-control/accounts",accountRev,12000);
  const sources = useResource("/api/monitors",sourceRev,12000);
  const detail = useResource(here.draft ? "/api/drafts/" + encodeURIComponent(here.draft) : null);
  const accountRows = accounts.data || [];
  const sourceRows = sources.data || [];
  const riskByAccount = Object.fromEntries((risks.data || []).map(row=>[row.account_id,row]));
  const parent = here.draft ? "drafts" : sectionOf(here.route);
  const collection = useResource(parent === "benchmark" ? "/api/studio/collect" : null,collectionRev,2000);
  const refreshRisk = useCallback(()=>setAccountRev(n=>n+1),[]);
  const refreshSources = useCallback(()=>setSourceRev(n=>n+1),[]);
  const loginSaved = useCallback(()=>{setLogin(null);refreshRisk();},[refreshRisk]);
  function accountDeleted(id) {
    // 删除已确认，先从共用列表移除，避免刷新期间仍能选中这个账号。
    accounts.replace(accountRows.filter(row=>row.id !== id));
    refreshRisk();
    refreshSources();
  }
  useEffect(()=>{
    window.addEventListener("focus",refreshRisk);
    return ()=>window.removeEventListener("focus",refreshRisk);
  },[refreshRisk]);
  useEffect(()=>{
    if (collection.data?.current) setSourceRev(n=>n+1);
  },[collection.data?.current,collection.data?.status]);
  useEffect(()=>{
    const sync=()=>{setHere(getLocation()); setNotice({});};
    window.addEventListener("hashchange",sync);
    window.addEventListener("popstate",sync);
    return ()=>{
      window.removeEventListener("hashchange",sync);
      window.removeEventListener("popstate",sync);
    };
  },[]);
  function go(route, id = null) {
    if (here.route === "settings" && settingsDirty && route !== "settings" &&
        !window.confirm("模型设置尚未保存，确定放弃修改？")) return;
    if (route !== "settings") markSettingsDirty(false);
    const url = new URL(location.href);
    if (id) url.searchParams.set("item",id);
    else url.searchParams.delete("item");
    url.hash = route;
    if (url.href !== location.href) history.pushState(null,"",url);
    setHere(getLocation()); setFailure(""); setNotice({});
  }
  async function create(type) {
    if (creating) return;
    setCreating(true);setFailure("");
    try {
      const draft = await api("/api/drafts",{method:"POST",body:{type}});
      go("drafts",draft.id);
    } catch (error) {setFailure(error.message);}
    finally {setCreating(false);}
  }
  async function collect(ids) {
    if (submittingCollection) return;
    setSubmittingCollection(true);
    try {
      const receipt = await api("/api/studio/collect",{method:"POST",body:{target_ids:ids}});
      collection.replace(receipt);
    }
    finally {setCollectionRev(n=>n+1);setSubmittingCollection(false);}
  }
  let right = null;
  if (here.route === "sources") right = <Action className="primary" icon="plus" onClick={()=>setStartSource(true)}>添加对标</Action>;
  if (here.route === "accounts") right = <Action className="primary" icon="plus" onClick={()=>setLogin("douyin")}>连接账号</Action>;
  if (here.route === "bench-works") right = null;
  return <>
    <header className="studio-header">
      <button className="brand flex" type="button" onClick={()=>go("drafts")}><I name="brand"/>CreatorHub</button>
      <nav id="nav" aria-label="主导航">
        {[["drafts","drafts","captions","草稿箱"],["benchmark","sources","search","对标账号"],["account","accounts","user","我的账号"]]
          .map(([id,route,icon,name])=><Action key={id} className={parent===id && !["records","settings"].includes(here.route) ? "active" : ""}
            aria-current={parent===id && !["records","settings"].includes(here.route) ? "page" : undefined} onClick={()=>go(route)} icon={icon}>{name}</Action>)}
      </nav>
      <div className="flex rightHead">
        <Action className="history" icon="clock" aria-label="发布记录" onClick={()=>go("records")}><span>发布记录</span></Action>
        <details className="studio-menu"><summary id="identity" aria-label={user.name + "的工作台菜单"}>{user.name} <I name="user"/></summary>
          <div className="studio-menu-content">
            <Action onClick={event=>{event.currentTarget.closest("details").open=false;go("settings");}}>设置</Action>
            <Action onClick={event=>{event.currentTarget.closest("details").open=false;setJobs(true);}}>后台任务</Action>
            <Action onClick={()=>setHelp(true)}>接入说明</Action>
            {user.id === 1 && <Action onClick={()=>setAddingUser(true)}>添加用户</Action>}
            <Action onClick={()=>logout().catch(err=>setFailure(err.message))}>退出登录</Action></div>
        </details>
      </div>
    </header>
    {jobs && <Jobs close={()=>setJobs(false)}/>}
    {taskNotice && <button className="studio-notice" onClick={()=>setJobs(true)}>{taskNotice}</button>}
    {notice.message && <p className="studio-notice" role="status">{notice.message}</p>}
    {here.draft ? (detail.data ? <DraftEditor key={here.draft} initial={detail.data} accounts={accountRows}
      accountsLoaded={!!accounts.data} riskByAccount={riskByAccount}
      goBack={()=>go("drafts")} login={()=>setLogin("douyin")} queued={(receipt,warning)=>{
        go("records");
        setNotice({receipt,warning});
      }}/> : <main id="desk"><Alert error={detail.error}/>{detail.error ?
      <Action onClick={()=>go("drafts")}>返回草稿箱</Action> : <p role="status">正在读取草稿…</p>}</main>) :
      <main id="desk">
        {here.route!=="records" && here.route!=="settings" && sections[parent] && <div className="row tabBar">
          <Tabs choices={sections[parent]} value={here.route} set={route=>go(route)}/>{right}
        </div>}
        <Alert error={failure || accounts.error || risks.error || (parent==="benchmark" ? sources.error || collection.error : "")}/>
        {here.route==="drafts" && <DraftShelf accounts={accountRows} open={id=>go("drafts",id)} records={id=>go("records",id)} create={create} help={()=>setHelp(true)}/>}
        {here.route==="sources" && <Sources accounts={accountRows} sources={sourceRows} refresh={refreshSources}
          riskByAccount={riskByAccount} refreshRisk={refreshRisk} collection={collection.data} collect={collect}
          submittingCollection={submittingCollection}
          works={id=>{setBenchFilter(String(id));go("bench-works");}} start={startSource} setStart={setStartSource}
          login={(platform="douyin")=>setLogin(platform)}/>}
        {here.route==="bench-works" && <Works accounts={accountRows} sources={sourceRows}
          filter={benchFilter} setFilter={setBenchFilter} onTopics={()=>go("research")} onSources={()=>go("sources")}
          riskByAccount={riskByAccount} collection={collection.data}/>}
        {(here.route==="research" || here.route==="topics") && <ResearchPanel section={here.route==="topics" ? "library" : "generate"}
          openSettings={()=>go("settings")}/>}
        {here.route==="accounts" && <Accounts rows={accountRows} works={id=>{setOwnFilter(String(id));go("own-works");}}
          benchmarks={()=>go("sources")} login={setLogin} riskByAccount={riskByAccount} refreshRisk={refreshRisk} onDeleted={accountDeleted}/>}
        {here.route==="own-works" && <Works own accounts={accountRows} sources={sourceRows} filter={ownFilter} setFilter={setOwnFilter}/>}
        {here.route==="position" && <Profile/>}
        {here.route==="settings" && <StudioSettings dirtyChanged={markSettingsDirty}/>}
        {here.route==="records" && <><div className="row tabBar"><h1>{here.historyId ? "本稿发布记录" : "发布记录"}</h1>
          <div className="toolbar">{here.historyId && <Action onClick={()=>go("records")}>全部记录</Action>}
            <Action onClick={()=>go("drafts")}>返回草稿箱</Action></div></div>
          <Records key={here.historyId || "all"} draftId={here.historyId} accounts={accountRows}
            receipt={notice.receipt} warning={notice.warning}/></>}
      </main>}
    {login && <Login platform={login} close={()=>setLogin(null)} saved={loginSaved}/>}
    {addingUser && <Modal title="添加工作台用户" close={()=>setAddingUser(false)}>
      <Credentials kind="users" done={()=>{setAddingUser(false);setNotice({message:"用户已创建"});}}/></Modal>}
    {help && <ServiceHelp close={()=>setHelp(false)}/>}
  </>;
}

createRoot(document.getElementById("studio-root")).render(<LoginGate Studio={Studio}/>);
