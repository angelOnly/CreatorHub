import React, {useEffect, useState} from "react";
import {Action, Alert, api} from "./shared";

export function Credentials({kind, done}) {
  const [name,setName] = useState("");
  const [password,setPassword] = useState("");
  const [error,setError] = useState("");
  const [busy,setBusy] = useState(false);
  async function submit(event) {
    event.preventDefault();
    setBusy(true); setError("");
    try {
      await api("/api/auth/" + kind, {method:"POST",body:{name,password}});
      if (kind === "users") done();
      else {
        localStorage.setItem("studio-session-change", String(Date.now()));
        location.reload();
      }
    } catch (err) {setError(err.message);}
    finally {setBusy(false);}
  }
  return <form className="col studio-credentials" onSubmit={submit}>
    {kind === "setup" && <p>该账号将管理现有的发布账号、对标订阅、草稿和发布记录。</p>}
    <label>用户名<input required maxLength={80} autoComplete="username" value={name}
      onChange={e=>setName(e.target.value)}/></label>
    <label>密码<input required type="password" minLength={kind === "login" ? 1 : 6} maxLength={256}
      autoComplete={kind === "login" ? "current-password" : "new-password"} value={password}
      placeholder={kind === "login" ? "" : "至少 6 位"} onChange={e=>setPassword(e.target.value)}/></label>
    <Alert error={error}/>
    <button className="primary" disabled={busy}>{kind === "login" ? "登录" :
      kind === "setup" ? "创建主账号并进入工作台" : "创建用户"}</button>
  </form>;
}

export function LoginGate({Studio}) {
  const [state,setState] = useState(null);
  const [error,setError] = useState("");
  useEffect(()=>{
    api("/api/auth/me").then(setState).catch(err=>setError(err.message));
    const changed = e=>{if(e.key === "studio-session-change") location.reload();};
    window.addEventListener("storage", changed);
    return ()=>window.removeEventListener("storage", changed);
  },[]);
  if (state?.user) return <Studio user={state.user}/>;
  return <main className="studio-signin"><strong>CreatorHub</strong>
    <h1>{state?.setup ? "创建主账号" : "登录工作台"}</h1>
    {error ? <><Alert error={error}/><Action onClick={()=>location.reload()}>重试</Action></> :
      state ? <Credentials kind={state.setup ? "setup" : "login"}/> : <p>正在读取登录状态…</p>}
  </main>;
}

export async function logout() {
  const response = await fetch("/api/auth/logout", {method:"POST"});
  if (!response.ok) throw new Error("退出失败，请重试");
  localStorage.setItem("studio-session-change", String(Date.now()));
  location.assign("/");
}

export function PostingToken({purpose="inbox"}) {
  const [token,setToken] = useState("");
  const [error,setError] = useState("");
  const [busy,setBusy] = useState(false);
  async function generate() {
    setBusy(true); setError("");
    try {setToken((await api("/api/auth/token?purpose=" + purpose,{method:"POST"})).token);}
    catch(err) {setError(err.message);}
    finally {setBusy(false);}
  }
  const mcp = purpose === "mcp";
  return <div className="col">
    <p>{mcp ? "只读 MCP 查询" : "草稿投稿"}使用环境变量 <code>{mcp ? "CREATORHUB_MCP_TOKEN" : "CREATORHUB_INBOX_TOKEN"}</code>。重新生成后，该用途的旧令牌立即失效。</p>
    <Action disabled={busy} onClick={generate}>{mcp ? "生成只读查询令牌" : "生成新投稿令牌"}</Action>
    {token && <label>本次令牌（关闭后无法查看）<input readOnly value={token} onFocus={e=>e.target.select()}/></label>}
    <Alert error={error}/>
  </div>;
}
