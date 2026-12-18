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
    method, signal,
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
  return data;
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
    const control = new AbortController();
    let pending = false;
    async function load() {
      if (pending) return;
      pending = true;
      const startedAt = revision.current;
      try {
        const data = await api(url, {signal: control.signal});
        if (!control.signal.aborted && startedAt === revision.current) setState({url, data, error: ""});
      } catch (error) {
        if (!control.signal.aborted && startedAt === revision.current) setState(previous => ({
          url, data: previous.url === url ? previous.data : null, error: error.message,
        }));
      } finally { pending = false; }
    }
    load();
    const timer = polling ? setInterval(load, polling) : null;
    return () => { control.abort(); clearInterval(timer); };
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
