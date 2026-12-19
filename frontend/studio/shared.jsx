import {jobResult} from "./jobResult";
import * as Menu from "@radix-ui/react-dropdown-menu";
import React, { useEffect, useRef, useState } from "react";

export const PLATFORMS = {
  shipinhao: ["视频号", "#ff8d17", "∞", "wx", "shipinhao"],
  douyin: ["抖音", "#17171e", "♪", "dy", "browser"],
  xhs: ["小红书", "#ff264f", "小红书", "red", "xhs"],
  wechat_mp: ["公众号", "#06bd66", "微", "mp", "wechat-mp"],
  toutiao: ["今日头条", "#f43b40", "头", "tt", "article/toutiao"],
  kuaishou: ["快手", "#ef5c28", "快", "", "kuaishou"],
  sohu: ["搜狐号", "#d69717", "狐", "", "article/sohu"],
  qq_content: ["企鹅号", "#4470aa", "企", "", "article/qq_content"],
  rednote: ["海外小红书", "#ff264f", "红", "red", "rednote"],
  tiktok: ["TikTok", "#232627", "T", "", "tiktok"],
  bilibili: ["哔哩哔哩", "#ee79a1", "B", "", "bilibili"],
  instagram: ["Instagram", "#b84270", "I", "", "instagram"],
  twitter: ["X", "#252729", "X", "", "twitter"],
  facebook: ["Facebook", "#2472de", "F", "", "facebook"],
  youtube: ["YouTube", "#ec3333", "Y", "", "youtube"],
  weibo: ["微博", "#d65435", "微", "", "weibo"],
};
export const WATCH_PLATFORMS = new Set(["douyin","xhs","shipinhao","kuaishou","rednote","tiktok","bilibili","instagram","twitter","facebook","youtube"]);
export const platformName = key => PLATFORMS[key]?.[0] || key || "未知平台";
export const accountName = row => row.alias || row.nickname || "账号 #" + row.id;
export const count = value => value == null ? "—" : new Intl.NumberFormat("zh-CN").format(value);
export const time = value => {
  if (!value) return "—";
  const date = new Date(typeof value === "number" ? value * 1000 :
    /^\d{4}-\d\d-\d\dT[\d:.]+$/.test(value) ? value + "Z" : value);
  return Number.isFinite(+date) ? new Intl.DateTimeFormat("zh-CN", {
    month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit",
  }).format(date) : "—";
};

export async function api(path, { method = "GET", body, headers = {}, signal } = {}) {
  const form = body instanceof FormData;
  const result = await fetch(path, {
    method, signal: signal || AbortSignal.timeout(20000),
    headers: body !== undefined && !form ? {"Content-Type": "application/json", ...headers} : headers,
    body: body === undefined || form ? body : JSON.stringify(body),
  });
  if (result.headers.get("X-CreatorHub-Login") === "required") location.reload();
  let data;
  try { data = await result.json(); }
  catch { throw new Error("服务响应异常（" + result.status + "）"); }
  if (!result.ok) {
    const message = typeof data.detail === "string" ? data.detail :
      Array.isArray(data.detail) ? data.detail.map(item => (item.loc || []).join(".") + " " + item.msg).join("；") :
      "操作未完成";
    throw Object.assign(new Error(message), {status: result.status, retryAfter: result.headers.get("retry-after")});
  }
  return jobResult(result, data);
}

export function useResource(url, refresh = 0, polling = 0) {
  const [state, setState] = useState({url: null, data: null, error: ""});
  const revision = useRef(0);
  function replace(data) {
    // 接单回执即时显示，之前发出的轮询结果不能覆盖回执。
    revision.current++;
    setState({url, data, error: ""});
  }
  useEffect(() => {
    if (!url) return;
    let control, retry, disposed = false;
    async function load() {
      if (control || disposed) return;
      control = new AbortController();
      const startedAt = revision.current;
      const timer = setTimeout(()=>control.abort(),12000);
      try {
        const data = await api(url, {signal: control.signal});
        if (!disposed && startedAt === revision.current) setState({url, data, error: ""});
      } catch (error) {
        if (disposed || startedAt !== revision.current) return;
        const timeout = control.signal.aborted;
        const offline = timeout || error instanceof TypeError || error.status >= 500;
        // 只重查读取请求，保留上次成功的画面，写操作由用户确认。
        if (offline && !polling) retry = setTimeout(load, 4000);
        setState(previous => ({
          url, data: previous.url === url ? previous.data : null,
          error: offline ? (timeout ? "读取超时" : "暂时无法连接工作台") + "，数据可能未更新，正在自动重试。" : error.message,
        }));
      } finally { clearTimeout(timer); control = null; }
    }
    load();
    const timer = polling ? setInterval(load, polling) : null;
    return () => { disposed = true; control?.abort(); clearInterval(timer); clearTimeout(retry); };
  }, [url, refresh, polling]);
  return state.url === url ? {...state, replace} : {data: null, error: "", replace};
}

export const I = ({name}) => <svg aria-hidden="true"><use href={"#i-" + name}/></svg>;
export function Mark({platform}) {
  const [name, color, symbol] = PLATFORMS[platform] || [platform, "#607569", "?"];
  return <span className="mark" style={{background:color}} title={name} aria-hidden="true">
    {symbol}
  </span>;
}
export function Action({icon, children, className = "link", ...props}) {
  return <button type="button" className={className} {...props}>{icon && <I name={icon}/>} {children}</button>;
}
export function Empty({title, children, icon = "captions"}) {
  return <div className="blank"><I name={icon}/><h2>{title}</h2>{children && <div>{children}</div>}</div>;
}
export const Alert = ({error}) => error ? <div className="studio-error" role="alert">{error}</div> : null;

export function Modal({title, children, close, wide = false}) {
  const dialog = useRef(null);
  useEffect(() => { dialog.current.showModal(); }, []);
  return <dialog ref={dialog} className={wide ? "studio-dialog wide" : "studio-dialog"}
    onCancel={e => {e.preventDefault(); close();}} aria-label={title}>
    <div className="row studio-dialog-head"><h2>{title}</h2><Action icon="x" aria-label="关闭" onClick={close}/></div>
    <div className="studio-dialog-body">{children}</div>
  </dialog>;
}

export function Tabs({choices, value, set, className = "subtabs", aria = "页面分区"}) {
  return <div className={className} role="tablist" aria-label={aria}>{choices.map(([id, label]) =>
    <button type="button" role="tab" aria-selected={value === id}
      className={value === id ? (className === "chips" ? "chosen" : "current") : ""}
      key={id} onClick={() => set(id)}>{label}</button>)}</div>;
}

export function Pager({total, size, page, set}) {
  const pages = Math.ceil(total / size);
  if (pages < 2) return null;
  const indices = pages <= 6 ? Array.from({length: pages}, (_, i) => i + 1) :
    [...new Set([1, page - 1, page, page + 1, pages])].filter(n => n >= 1 && n <= pages).sort((a,b) => a-b);
  return <nav className="pager" aria-label="列表分页">
    <small>第 {Math.min(total, (page - 1) * size + 1)}–{Math.min(total, page * size)} 条，共 {total} 条</small>
    <div><Action className="" disabled={page === 1} onClick={() => set(page - 1)}>上一页</Action>
      {indices.map((number, i) => <React.Fragment key={number}>
        {i > 0 && number > indices[i - 1] + 1 && <span>…</span>}
        <Action className="" onClick={() => set(number)} aria-current={number === page ? "page" : undefined}>{number}</Action>
      </React.Fragment>)}
      <Action className="" disabled={page >= pages} onClick={() => set(page + 1)}>下一页</Action>
    </div>
  </nav>;
}

export function Art({src, kind = "video", label, metric, videoUrl, showMissingPlays = false}) {
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [src, videoUrl]);
  return <div className="art">
    {src && !failed ? <img src={src} alt="" loading="lazy" onError={() => setFailed(true)}/> :
      videoUrl && !failed ? <video src={videoUrl + "#t=0.2"} preload="metadata" muted playsInline onError={() => setFailed(true)}/> :
      <I name={kind === "video" ? "film" : "captions"}/>}
    {label && <span className="photoLabel"><I name={kind === "video" ? "film" : "captions"}/>{label}</span>}
    {metric != null && <span className="reads"><I name="play"/>{count(metric)}</span>}
    {metric == null && showMissingPlays && <span className="reads">播放量未取得</span>}
  </div>;
}

export function useCardActions({draft = false, items, filter, refresh}) {
  const [selection, setSelection] = useState(null);
  const [pending, setPending] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [link, setLink] = useState("");
  const noun = draft ? "草稿" : "作品";
  const base = draft ? "/api/drafts" : "/api/contents";
  const pageIds = items.map(row => row.id);
  const all = pageIds.length > 0 && pageIds.every(id => selection?.has(id));
  // 翻页保留选择，切换搜索范围时清空，避免误删不可见的条目。
  useEffect(() => {setSelection(null);setError("");setNotice("");}, [filter]);
  function toggle(ids, checked) {
    const next = new Map(selection);
    for (const row of items) {
      if (ids.includes(row.id)) {
        if (checked) next.set(row.id, title(row));
        else next.delete(row.id);
      }
    }
    setSelection(next);
  }
  function title(row) {
    return row.title || (draft ? "未命名草稿" : row.desc || "未取得标题");
  }
  async function copy(row) {
    setError("");setNotice("");
    if (!draft) {
      try {
        await navigator.clipboard.writeText(row.source_url);
        setNotice("已复制原作链接");
      } catch {setLink(row.source_url);}
      return;
    }
    setBusy(true);
    try {
      const result = await api(base + "/" + row.id + "/copy", {method:"POST"});
      setNotice("已复制为「" + result.title + "」");
      refresh(true);
    } catch (ex) {setError(ex.message);}
    finally {setBusy(false);}
  }
  async function remove() {
    setBusy(true);setError("");setNotice("");
    try {
      const result = await api(base + "/batch-delete", {method:"POST",body:{ids:[...pending.keys()]}});
      const failures = result.failed;
      setSelection(failures.length ? new Map(failures.map(({id}) => [id,pending.get(id)])) : null);
      if (failures.length) setError(failures.map(({id,reason}) => "「" + pending.get(id) + "」" + reason).join("；"));
      setNotice("已删除 " + result.deleted + " 项" +
        (result.cleanup_failed ? "，其中有 " + result.cleanup_failed + " 个本地文件未能清理" : ""));
      refresh(false);
    } catch (ex) {
      setError(ex.message);
      setSelection(pending);
    } finally {setBusy(false);setPending(null);}
  }
  function card(row) {
    if (selection) return <label className="card-check">
      <input type="checkbox" aria-label={"选择 · " + title(row)} checked={selection.has(row.id)}
        onChange={e => toggle([row.id], e.target.checked)}/>
    </label>;
    return <Menu.Root>
      <Menu.Trigger className="card-more" disabled={busy} aria-label={"更多操作 · " + title(row)}>•••</Menu.Trigger>
      <Menu.Portal><Menu.Content className="card-menu" align="end" sideOffset={5} collisionPadding={10}>
        <Menu.Item disabled={!draft && !row.source_url} onSelect={() => copy(row)}>{draft ? "复制草稿" : "复制原作链接"}</Menu.Item>
        <Menu.Item className="card-danger" onSelect={() => {setError("");setPending(new Map([[row.id,title(row)]]));}}>删除{noun}</Menu.Item>
      </Menu.Content></Menu.Portal>
    </Menu.Root>;
  }
  const controls = selection ? <>
    <label className="page-check"><input type="checkbox" checked={all} disabled={!items.length}
      onChange={e => toggle(pageIds,e.target.checked)}/>本页全选</label>
    <small>已选择 {selection.size} 项</small>
    <Action className="outline source-delete" disabled={!selection.size} onClick={() => {setError("");setPending(selection);}}>批量删除</Action>
    <Action onClick={() => {setSelection(null);setError("");}}>完成</Action>
  </> : <Action className="outline" disabled={busy || !items.length}
    onClick={() => {setSelection(new Map());setNotice("");setError("");}}>批量管理</Action>;
  const feedback = <>
    <Alert error={error}/>
    {(notice || busy && !pending) && <p className="studio-notice" role="status">{notice || "正在复制草稿和素材…"}</p>}
    {link && <Modal title="复制原作链接" close={() => setLink("")}>
      <p>浏览器无法自动复制，请选中链接手动复制。</p>
      <input aria-label="原作链接" readOnly value={link} onFocus={e => e.target.select()}/>
    </Modal>}
    {pending && <Modal title={"删除" + noun} close={() => {if (!busy) setPending(null);}}>
      <p className="card-confirm">确定删除{pending.size === 1 ? "「" + [...pending.values()][0] + "」" : "选中的 " + pending.size + " 项" + noun}吗？</p>
      <p>{draft ? "草稿将从草稿箱移除，已提交的发布任务不受影响。" :
        "删除后不会再从该订阅采集这些作品，也不再用于新选题。未被引用的本地视频将清理，历史选题和平台原作保留。"}</p>
      <div className="toolbar card-confirm-actions">
        <Action disabled={busy} onClick={() => setPending(null)}>取消</Action>
        <Action className="outline source-delete" disabled={busy} onClick={remove}>{busy ? "正在删除…" : "确认删除"}</Action>
      </div>
    </Modal>}
  </>;
  return {card, controls, feedback, managing: selection !== null};
}
