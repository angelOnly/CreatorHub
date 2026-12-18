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
