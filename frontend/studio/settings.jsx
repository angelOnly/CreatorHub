import React, {useState} from "react";
import {api, useResource, Action, Alert, Modal} from "./shared";

const MODEL_PATH = "/api/research/model";

function RouteForm({definition, submit, busy}) {
  const [route, setRoute] = useState(definition.route || {channel_id:"", model:"", context_tokens:""});
  const chosen = definition.channels.find(channel => channel.id === route.channel_id);
  return <form className="col" onSubmit={event => {
    event.preventDefault();
    submit({...route, context_tokens:Number(route.context_tokens)});
  }}>
    <label>模型通道<select required value={route.channel_id} onChange={event => {
      const id = event.target.value;
      setRoute({...route, channel_id:id, model:definition.channels.find(channel => channel.id === id)?.model || ""});
    }}>
      <option value="">选择已配置通道</option>
      {definition.channels.map(channel => <option key={channel.id} value={channel.id}>
        {channel.display_name || channel.provider}</option>)}
    </select></label>
    <label>模型 ID<input list="research-model-ids" required value={route.model}
      onChange={event => setRoute({...route, model:event.target.value})}/></label>
    <datalist id="research-model-ids">{chosen?.models.map(model => <option key={model.id} value={model.id}/>)}</datalist>
    <label>模型上下文容量（Token）<input type="number" min="8192" max="2000000" required value={route.context_tokens}
      onChange={event => setRoute({...route, context_tokens:event.target.value})}/></label>
    <div className="toolbar"><button type="submit" className="outline" disabled={busy}>保存模型选择</button></div>
  </form>;
}

export function StudioSettings({close, manageChannels}) {
  const [revision,setRevision] = useState(0);
  const {data:definition,error:loadError} = useResource(MODEL_PATH, revision);
  const {data:connections,error:connectionError} = useResource("/api/agent/channels", revision);
  const [key,setKey] = useState("");
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const [notice,setNotice] = useState("");
  async function perform(operation) {
    setBusy(true);setError("");setNotice("");
    try {setNotice(await operation());}
    catch (failure) {setError(failure.message);}
    finally {setBusy(false);}
  }
  async function save(body, path = MODEL_PATH) {
    await api(path, {method:"PUT", body});
    setRevision(n => n + 1);
    window.dispatchEvent(new Event("creatorhub:ai-channels:updated"));
  }
  const testConnection = () => perform(async () => {
    const result = await api(MODEL_PATH + "/test",{method:"POST"});
    if (!result.ok) throw new Error(result.detail);
    return result.detail;
  });
  const channel = connections?.channels.find(row=>row.id === definition?.route?.channel_id);
  return <Modal title="设置" close={()=>{if (!busy) close();}}>
    <div className="col">
      <h3>选题与复盘模型</h3>
      <Alert error={loadError || connectionError || error}/>
      {!definition && !loadError && <p role="status">正在读取模型设置…</p>}
      {definition && <>
        <div className="row wrap">
          <strong>{channel?.display_name || "模型通道"}</strong>
          <span className={"tag " + (!definition.error ? "ok" : "")}>{definition.error || "配置就绪"}</span>
        </div>
        <dl className="studio-model-connection">
          <dt>Base URL</dt><dd><code>{channel?.base_url || "—"}</code></dd>
          <dt>模型 ID</dt><dd><code>{definition.route?.model || "—"}</code></dd>
          <dt>API Key</dt><dd>{definition.key_set ? "已配置" : "未配置"}</dd>
        </dl>
        {definition.uses_deepseek_key && <form className="col" onSubmit={event => {
          event.preventDefault();
          void perform(async () => {
            await save({channel_id:definition.route.channel_id, api_key:key}, MODEL_PATH + "/key");
            setKey("");
            return "密钥已保存";
          });
        }}>
          <label>DeepSeek API Key<input type="password" autoComplete="off" maxLength={4096}
            value={key} placeholder={definition.key_set ? "输入新密钥可更换" : "粘贴 DeepSeek API Key"}
            onChange={event => setKey(event.target.value)}/></label>
          <div className="toolbar"><button type="submit" className="primary" disabled={busy || !key.trim()}>保存密钥</button></div>
        </form>}
        <div className="toolbar">
          <Action className="outline" disabled={busy || !!definition.error} onClick={testConnection}>
            {busy ? "处理中…" : "测试连接"}
          </Action>
          <Action disabled={busy} onClick={manageChannels}>管理模型通道</Action>
        </div>
        <details className="studio-model-advanced">
          <summary>高级模型设置</summary>
          <div className="col">
            <RouteForm key={JSON.stringify(definition.route)} definition={definition} busy={busy}
              submit={route=>perform(async()=>{await save(route);return "已保存选题模型";})}/>
          </div>
        </details>
      </>}
      {notice && <p className="studio-notice" role="status">{notice}</p>}
    </div>
  </Modal>;
}
