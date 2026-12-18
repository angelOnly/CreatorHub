import React, {useState} from "react";
import {api, useResource, Alert, I} from "./shared";

const path = "/api/research/model";

export function StudioSettings({dirtyChanged}) {
  const {data,error} = useResource(path);
  return <section className="model-page">
    <h1>设置</h1>
    <Alert error={error}/>
    {data ? <ModelForm initial={data} dirtyChanged={dirtyChanged}/> :
      !error && <p role="status">正在读取模型设置…</p>}
    <PersonalKey/>
  </section>;
}

function ModelForm({initial,dirtyChanged}) {
  const [saved,setSaved] = useState(initial);
  const [busy,setBusy] = useState("");
  const [error,setError] = useState(initial.error);
  const [notice,setNotice] = useState("");
  async function submit(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const test = event.nativeEvent.submitter?.name === "test";
    const body = Object.fromEntries(new FormData(form));
    setBusy(test ? "test" : "save");
    setError("");setNotice("");
    try {
      if (test) {
        const result = await api(path + "/test",{method:"POST",body});
        if (!result.ok) throw new Error(result.detail);
        setNotice("连接成功");
      } else {
        const result = await api(path,{method:"PUT",body});
        form.elements.api_key.value = "";
        form.elements.base_url.value = result.base_url;
        form.elements.model.value = result.model;
        setSaved(result);
        dirtyChanged(false);
        setNotice("设置已保存");
      }
    } catch (failure) {
      setError(failure.message);
    } finally {setBusy("");}
  }
  return <form onSubmit={submit} onChange={()=>{dirtyChanged(true);setError("");setNotice("");}}>
    <h2><I name="spark"/>AI 模型</h2>
    <p>工作台的所有 AI 功能共用这一个模型。</p>
    <label>服务地址<input name="base_url" type="url" required maxLength={500}
      defaultValue={saved.base_url} readOnly={!!busy} placeholder="https://api.deepseek.com"/></label>
    <label>API Key<input name="api_key" autoComplete="off" type="password" maxLength={4096}
      readOnly={!!busy} placeholder={saved.key_set ? "已配置，留空保留原密钥" : "请输入 API Key"}/></label>
    <label>模型名称<input name="model" required maxLength={160} defaultValue={saved.model}
      readOnly={!!busy} placeholder="deepseek-v4-flash"/></label>
    <Alert error={error}/>
    <div className="controls">
      <output>{notice}</output>
      <button type="submit" name="test" disabled={!!busy}>{busy==="test" ? "连接中…" : "测试连接"}</button>
      <button type="submit" className="primary" disabled={!!busy}>{busy==="save" ? "保存中…" : "保存设置"}</button>
    </div>
  </form>;
}

const keyPath = "/api/auth/api-key";

function PersonalKey() {
  const {data,error,replace} = useResource(keyPath);
  const [busy,setBusy] = useState(false);
  const [failure,setFailure] = useState("");
  const [notice,setNotice] = useState("");
  async function change(method) {
    const action = method === "DELETE" ? "停用" : "重新生成";
    if (method !== "POST" && !window.confirm(action + "后，当前 Key 立即失效，所有使用它的工具将无法连接。确定继续？")) return;
    setBusy(true);
    setFailure("");
    setNotice("");
    try {
      replace(await api(keyPath,{method}));
      if (method === "DELETE") setNotice("已停用");
    } catch (err) {
      setFailure(err.message + "。请刷新查看当前状态。");
    } finally {setBusy(false);}
  }
  async function copy() {
    try {
      await navigator.clipboard.writeText(data.key);
      setNotice("已复制");
    } catch {
      setNotice("请选中密钥并手动复制");
    }
  }
  return <section className="personal-key" aria-label="个人 API Key">
    <h2>个人 API Key</h2>
    <p>本地技能和 MCP 共用一个密钥，可查询当前工作区、上传草稿。发布仍需在工作台确认。</p>
    <Alert error={failure || error}/>
    {data && <>
      <div className="row wrap">
        <strong>{data.suffix ? "已启用 · 长期有效" : "未启用"}</strong>
        {data.suffix && <code>ch_••••••••{data.suffix}</code>}
      </div>
      {data.key && <label>完整密钥仅显示这一次，请复制保存
        <input aria-label="完整密钥" readOnly value={data.key} onFocus={e=>e.target.select()}/>
      </label>}
      <p>在本地环境变量中将 <code>CREATORHUB_URL</code> 设为 <code>{location.origin}</code>，将 <code>CREATORHUB_API_KEY</code> 设为个人密钥。配置一次即可重复使用。</p>
      <div className="controls">
        <output>{notice}</output>
        {data.suffix ? <>
          <button disabled={busy} onClick={()=>change("DELETE")}>停用</button>
          <button disabled={busy} onClick={()=>change("PUT")}>重新生成</button>
          {data.key && <button className="primary" disabled={busy} onClick={copy}>复制密钥</button>}
        </> : <button className="primary" disabled={busy} onClick={()=>change("POST")}>创建 API Key</button>}
      </div>
    </>}
  </section>;
}
