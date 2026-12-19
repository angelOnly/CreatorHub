import React, { useEffect, useRef, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {api, Modal, useResource} from "./studio/shared";

const reportPlugins = [remarkGfm];
const reportComponents = {
  table: ({children}) => <div className="research-table-scroll" role="region" aria-label="报告表格" tabIndex={0}>
    <table>{children}</table>
  </div>,
  img: ({alt}) => alt || null,
};

const ACTIVE = new Set(["queued", "running"]);
const labels = {
  queued: "已排队", running: "分析中", completed: "已完成", no_material: "暂无材料",
  failed: "分析中断", interrupted: "可继续", canceled: "已取消",
};

function request(path, method = "GET", body, signal) {
  return api(path, {method, body, signal});
}

function EvidenceButtons({ entries, open }) {
  return (entries || []).map((entry, index) =>
    <button type="button" className="ghost" key={entry.ref + "-" + index}
      onClick={() => open(entry.ref, entry.part || 1)}>{entry.video_id || entry.ref}{entry.part ? " · 第 " + entry.part + " 段" : ""}</button>);
}

function BriefList({ lines }) {
  return !!lines?.length && <ul>{lines.map((line, index) => <li key={index}>{line}</li>)}</ul>;
}

const selectionStages = {
  preparing: "准备资料", transcribing: "准备逐字稿", summarizing: "整理长稿", selecting: "生成选题",
};
const skipLabels = {
  missing_likes: "点赞未取得", low_likes: "点赞未过百", missing_text: "作品文字缺失",
  missing_media: "视频未就绪", download_failed: "视频下载失败", downloading_media: "视频正在下载",
  missing_asr: "语音转写未接通", transcript_failed: "逐字稿提取失败",
  transcribing: "逐字稿正在准备", pending_transcript: "等待转写",
  summary_failed: "长稿整理失败",
};

function CopyAction({label, text}) {
  const [state, setState] = useState("");
  const timer = useRef(null);
  useEffect(()=>()=>clearTimeout(timer.current),[]);
  async function copy() {
    clearTimeout(timer.current);
    try {
      await navigator.clipboard.writeText(text);
      setState("copied");
      timer.current = setTimeout(()=>setState(""),2000);
    } catch {
      setState("manual");
    }
  }
  return <>
    <button type="button" className="ghost" onClick={copy} aria-label={label} disabled={!text}>
      {state === "copied" ? "已复制" : label}
    </button>
    {state === "manual" && <textarea readOnly rows={4} aria-label="复制内容" value={text}
      ref={field=>{if (field) {field.focus();field.select();}}}/>}
  </>;
}

function TopicContent({candidate, references, openTranscript}) {
  const videos = (candidate.support || []).map(entry=>{
    const info = references?.[entry.ref];
    return {...entry, ...info, title:info?.title || entry.video_id || entry.ref,
      url:info?.local_video ? new URL(info.local_video, location.origin).href : ""};
  });
  const packet = [candidate.question, "选题原因\n" + candidate.why_now, "切入方式\n" + candidate.angle];
  if (videos.length) packet.push("参考视频\n" + videos.map(video=>
    video.title + "\n" + (video.url || "本地视频未就绪")).join("\n\n"));
  return <>
    <p><strong>选题原因</strong> {candidate.why_now}</p>
    <p><strong>怎么切入</strong> {candidate.angle}</p>
    <div className="row wrap research-actions">
      <CopyAction label="复制选题原因与链接" text={packet.join("\n\n")}/>
    </div>
    {!!videos.length && <div className="research-references" aria-label="参考视频">
      {videos.map(video=><div className="research-reference" key={video.ref}>
        <div className="research-reference-title">
          {video.url ? <a href={video.url} title={video.title} target="_blank" rel="noreferrer">{video.title}</a> :
            <span title={video.title}>{video.title}</span>}
          <small>{[video.author && video.author !== video.title ? video.author : "",
            video.url ? "本地视频" : "本地视频未就绪"].filter(Boolean).join(" · ")}</small>
        </div>
        <div className="row wrap research-actions">
          {video.url && <CopyAction label="复制视频链接" text={video.url}/>}
          <button type="button" className="ghost" onClick={()=>openTranscript(video)}>查看解说稿</button>
        </div>
      </div>)}
    </div>}
  </>;
}

function SelectionResult({run, openTranscript}) {
  const open = video=>openTranscript({...video, runId:run.run_id});
  if (run.result.candidates?.length) return <div className="stack">
    {run.result.candidates.map((candidate, index)=><article className="research-result" key={index}>
      <h3>{index + 1}. {candidate.question}</h3>
      <TopicContent candidate={candidate} references={run.reference_videos} openTranscript={open}/>
    </article>)}
    <BriefList lines={run.result.limitations}/>
  </div>;

  return <div className="research-result">
    <div className="research-report">
      <Markdown remarkPlugins={reportPlugins} components={reportComponents} skipHtml>{run.result.markdown}</Markdown>
    </div>
  </div>;
}

function transcriptParagraphs(text) {
  const paragraphs = [];
  for (const block of text.split(/\r?\n\s*\r?\n/)) {
    let paragraph = "";
    const lines = block.split(/\r?\n/).flatMap(line=>line.trim().match(/[^。！？!?]+[。！？!?]*|[。！？!?]+/g) || []);
    for (const line of lines) {
      const fragment = line.trim();
      if (!fragment) continue;
      if (paragraph.length >= 170 && (/[。！？!?]$/.test(paragraph) || paragraph.length >= 230)) {
        paragraphs.push(paragraph);
        paragraph = "";
      }
      // 把字幕换行合并成可连续阅读的段落，保留识别出的词句。
      if (paragraph && !/^[，。！？、；：,.!?;:]/.test(fragment)) {
        if (/[a-z0-9.!?,;:]$/i.test(paragraph) && /^[a-z0-9]/i.test(fragment)) paragraph += " ";
        else if (/[\u3400-\u9fff]$/.test(paragraph) && /^[\u3400-\u9fff]/.test(fragment)) paragraph += "，";
      }
      paragraph += fragment;
    }
    if (paragraph) paragraphs.push(paragraph);
  }
  return paragraphs;
}

function TranscriptDialog({reference, close}) {
  const {data, error} = useResource("/api/topic-runs/" + encodeURIComponent(reference.runId) +
    "/references/" + encodeURIComponent(reference.ref) + "/transcript");
  const paragraphs = data?.text ? transcriptParagraphs(data.text) : [];
  return <Modal title="参考视频解说稿" close={close} wide>
    <div className="col research-transcript">
      <h3>{reference.title}</h3>
      {error ? <p role="alert">{error}</p> : !data ? <p role="status">正在读取解说稿…</p> :
        paragraphs.length ? paragraphs.map((paragraph, index)=><p key={index}>{paragraph}</p>) :
          <p>暂无解说稿</p>}
    </div>
  </Modal>;
}

function Review({ result, open }) {
  return <div className="stack">
    <p>{result.conclusion}</p>
    {result.versions.map(version => <article className="research-result" key={version.ref}>
      <h3>{version.ref}</h3><p>{version.execution}</p><p>{version.performance}</p>
      <EvidenceButtons entries={[...version.evidence, ...version.comparisons]} open={open} />
    </article>)}
    {result.hypotheses.map((row, i) => <article className="research-result" key={i}>
      <strong>{row.original}</strong><p>{row.support}。{row.against}。{row.untested}</p><p>{row.next_check}</p>
    </article>)}
    {result.lessons.map((lesson, i) => <article className="research-result" key={i}>
      <strong>{lesson.condition}</strong><p>{lesson.observation}。{lesson.counter}</p>
    </article>)}
    {!!result.positioning_suggestions.length && <details>
      <summary>定位建议</summary>
      {result.positioning_suggestions.map((row, i) => <p key={i}>{row.before} → {row.after}</p>)}
    </details>}
    <BriefList lines={result.limitations} />
  </div>;
}

function Material({ data, page, close }) {
  const meta = data.metadata;
  return <article className="research-result">
    <div className="row research-actions">
      <strong>{data.ref} · {meta.title || meta.author}</strong>
      {meta.source_url && <a href={meta.source_url} target="_blank" rel="noreferrer">平台原作</a>}
      {meta.content_id && <a href={"/api/contents/" + meta.content_id + "/local-media"} target="_blank" rel="noreferrer">本地视频</a>}
      <button type="button" className="ghost" onClick={close}>收起材料</button>
    </div>
    {meta.body && <p className="research-original">{meta.body}</p>}
    {data.text && <pre className="research-original">{data.text}</pre>}
    {!!data.snapshots.length && <ul>{data.snapshots.map(sample => <li key={sample.id}>
      {sample.captured_at?.replace("T", " ").replace("+00:00", " UTC")} · {sample.basis}
      {" · 播放 " + (sample.play_count ?? "—") + " · 点赞 " + (sample.like_count ?? "—") +
        " · 收藏 " + (sample.collect_count ?? "—") + " · 分享 " + (sample.share_count ?? "—")}
      {sample.read_users == null ? "" : " · 阅读人数 " + sample.read_users}
    </li>)}</ul>}
    <BriefList lines={data.missing} />
    {data.parts > 1 && <div className="row research-actions">
      <button type="button" className="ghost" onClick={() => page(data.part - 1)} disabled={data.part === 1}>上一段</button>
      <span>{data.part} / {data.parts}</span>
      <button type="button" className="ghost" onClick={() => page(data.part + 1)} disabled={data.part === data.parts}>下一段</button>
    </div>}
  </article>;
}

export function ResearchPanel({section = "all", openSettings}) {
  const [definition, setDefinition] = useState(null);
  const [position, setPosition] = useState(null);
  const [runs, setRuns] = useState([]);
  const [topics, setTopics] = useState([]);
  const [run, setRun] = useState(null);
  const [material, setMaterial] = useState(null);
  const [reference, setReference] = useState(null);
  const [topic, setTopic] = useState(null);
  const [works, setWorks] = useState(null);
  const [workPage, setWorkPage] = useState(1);
  const [workSearch, setWorkSearch] = useState("");
  const [reviewHistory, setReviewHistory] = useState([]);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const pending = useRef(null);
  const locked = useRef(false);
  const runId = run?.run_id;
  const materials = useResource(section === "library" ? null : "/api/research/materials",0,5000);

  const refreshModels = async () => setDefinition(await request("/api/research/model"));
  const refreshRuns = async () => setRuns(await request("/api/topic-runs"));
  const refreshTopics = async () => setTopics(await request("/api/topics"));
  const refreshReviews = async id => setReviewHistory(await request("/api/topic-runs?kind=review&topic_id=" + id));
  const chooseRun = async id => {
    const next = await request("/api/topic-runs/" + encodeURIComponent(id));
    setMaterial(null);
    setRun(next);
  };
  async function act(operation) {
    if (locked.current) return;
    locked.current = true;
    setBusy(true);
    setStatus("");
    setError("");
    try { setStatus(await operation() || ""); }
    catch (err) { setError(err.message); }
    finally { locked.current = false; setBusy(false); }
  }
  useEffect(() => {
    const updateChannels = () => refreshModels().catch(err => setError(err.message));
    window.addEventListener("creatorhub:ai-channels:updated", updateChannels);
    Promise.all([
      refreshModels(), request("/api/me/positioning").then(setPosition), refreshTopics(),
      request("/api/topic-runs").then(items => { setRuns(items); if (items[0]) return chooseRun(items[0].run_id); }),
    ]).catch(err => setError(err.message));
    return () => window.removeEventListener("creatorhub:ai-channels:updated", updateChannels);
  }, []);
  useEffect(() => {
    if (!runId || !ACTIVE.has(run.status)) return;
    let gone = false;
    let timer, controller;
    async function poll() {
      controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 12000);
      try {
        const next = await request("/api/topic-runs/" + encodeURIComponent(runId), "GET", undefined, controller.signal);
        if (!gone) {
          setRun(next);
          if (!ACTIVE.has(next.status)) {
            if (next.kind === "review") await refreshReviews(next.topic_id);
            else await refreshRuns();
          }
        }
      } catch (err) { if (!gone) setError(err.message); }
      finally {
        clearTimeout(timeout);
        if (!gone) timer = setTimeout(poll, 1250);
      }
    }
    timer = setTimeout(poll, 1250);
    return () => { gone = true; clearTimeout(timer); controller?.abort(); };
  }, [runId, run?.status]);

  function start(topicId) {
    const url = topicId ? "/api/topics/" + topicId + "/reviews" : "/api/topic-runs";
    const id = pending.current?.url === url ? pending.current.id : crypto.randomUUID();
    pending.current = { url, id };
    return act(async () => {
      const next = await request(url, "POST", { request_id: id });
      pending.current = null;
      setMaterial(null);
      setRun(next);
      if (topicId) await refreshReviews(topicId);
      else await refreshRuns();
    });
  }
  function open(ref, part) {
    return act(async () => {
      setMaterial(await request("/api/topic-runs/" + encodeURIComponent(runId) + "/items/" +
        encodeURIComponent(ref) + "?part=" + part));
    });
  }
  async function loadWorks(page) {
    setWorks(await request("/api/research/works?page=" + page + "&q=" + encodeURIComponent(workSearch)));
    setWorkPage(page);
  }
  function selectTopic(item) {
    return act(async () => {
      setTopic(item);
      setWorks(null);
      setWorkSearch("");
      await refreshReviews(item.id);
    });
  }

  return <div className="stack research-panel" aria-busy={busy}>
    {section !== "library" && <p className="field-help">已启用的对标账号 · 最近 72 小时 · 实采点赞过百 · 视频不超过 10 分钟</p>}
    {definition?.error && <div className="row studio-notice">
      <p>{definition.error}</p>
      {openSettings && <button type="button" className="ghost" onClick={openSettings}>打开设置</button>}
    </div>}
    {section === "all" && position && <details>
      <summary>共用账号定位</summary>
      <form className="stack" onSubmit={event => {
        event.preventDefault();
        act(async () => {
          setPosition(await request("/api/me/positioning", "PUT", position));
          return "账号定位已保存";
        });
      }}>
        <textarea aria-label="账号定位 Markdown" rows="6" value={position.markdown}
          onChange={event => setPosition({ ...position, markdown: event.target.value })} />
        <button type="submit" disabled={busy}>保存定位</button>
      </form>
    </details>}
    {section !== "library" && materials.data && <p role="status">
      {"近 72 小时 · 已备齐 " + materials.data.ready + " / " + materials.data.eligible + " 条"}
      {" · 转写中或已排队 " + materials.data.transcribing + " 条"}
      {materials.data.downloading ? " · 下载中 " + materials.data.downloading + " 条" : ""}
      {materials.data.waiting ? " · 待准备 " + materials.data.waiting + " 条" : ""}
      {materials.data.failed ? " · 准备失败 " + materials.data.failed + " 条" : ""}
    </p>}
    {section !== "library" && materials.error && <p role="alert">{materials.error}</p>}
    {section !== "library" && <div className="row research-actions">
      <button type="button" disabled={busy || !definition || !!definition.error || !materials.data?.ready || ACTIVE.has(run?.status)}
        onClick={() => start(null)}>生成选题</button>
      <select aria-label="历史选题任务" value={run?.kind === "selection" ? runId : ""}
        onChange={event => { const id = event.target.value; if (id) act(() => chooseRun(id)); }}>
        <option value="">历史选题任务</option>
        {runs.map(row => <option key={row.run_id} value={row.run_id}>
          {new Date(row.cutoff_at).toLocaleString()} · {labels[row.status]}
        </option>)}
      </select>
    </div>}
    {status && <p role="status">{status}</p>}
    {error && <p role="alert">{error}</p>}
    {run && (section === "all" || (section === "library" ? run.kind === "review" : run.kind === "selection")) && <section className="stack" aria-label={run.kind === "review" ? "复盘结果" : "选题结果"}>
      <p role="status">{run.status === "running" ? selectionStages[run.stage] || labels.running : labels[run.status]}
        {run.model ? " · " + run.model : ""}
        {run.counts?.items !== undefined ? " · " + run.counts.items + " 条作品" : ""}
        {run.steps_done ? " · 已分析 " + run.steps_done + " 条" : ""}</p>
      {run.counts?.eligible !== undefined && <p>入围 {run.counts.eligible} 条 · 已备齐 {run.counts.ready || 0} 条 · 送入选题 {run.counts.sent || 0} 条</p>}
      {run.kind === "selection" && run.status === "no_material" && run.counts?.eligible > 0 &&
        <p>已入围作品的逐字稿尚未备齐。可在对标作品详情查看视频下载和逐字稿状态。</p>}
      {Object.entries(run.counts?.excluded || {}).some(([, count]) => count > 0) &&
        <p className="field-help">{Object.entries(run.counts.excluded).filter(([, count]) => count > 0)
          .map(([key, count]) => (skipLabels[key] || key) + " " + count + " 条").join(" · ")}</p>}
      {run.error && <p>{run.error}</p>}
      {ACTIVE.has(run.status) && <button type="button" className="ghost"
        onClick={() => act(async () => setRun(await request("/api/topic-runs/" + runId + "/cancel", "POST")))}>取消分析</button>}
      {["failed", "interrupted", "canceled"].includes(run.status) && <button type="button"
        onClick={() => act(async () => setRun(await request("/api/topic-runs/" + runId + "/resume", "POST")))}>继续本轮</button>}
      {!!run.gaps?.length && <details><summary>资料覆盖与缺口</summary><BriefList lines={run.gaps} /></details>}
      {material && <Material data={material} page={part => open(material.ref, part)} close={() => setMaterial(null)} />}
      {run.result && (run.kind === "selection" ? <SelectionResult run={run} openTranscript={setReference}/>
        : <Review result={run.result} open={open} />)}
    </section>}
    {section !== "generate" && <section className="stack" aria-label="选题库">
      <h3>选题库</h3>
      {topics.length ? topics.map(item => <article className="research-result" key={item.id}>
        <div className="row wrap"><h3>{item.candidate.question}</h3>
          <span className={"tag " + (item.state === "adopted" ? "ok" : "")}>{item.state === "adopted" ? "已采用" : "已放弃"}</span>
        </div>
        {item.state === "adopted" && <>
          <TopicContent candidate={item.candidate} references={item.reference_videos}
            openTranscript={video=>setReference({...video, runId:item.run_id})}/>
          <div className="row research-actions">
            <button type="button" className="ghost" onClick={() => selectTopic(item)}>查看关联作品</button>
          </div>
        </>}
      </article>) : <p>还没有已保存的选题。</p>}
      {topic && <article className="research-result stack">
        <h3>{topic.candidate.question}</h3>
        <p>选题编号 {topic.id} · 已关联 {topic.work_ids.length} 条已同步作品</p>
        <div className="row research-actions">
          <button type="button" className="ghost" onClick={() => act(() => loadWorks(1))}>关联已发布作品</button>
          <button type="button" disabled={!topic.work_ids.length || busy || !definition || !!definition.error || ACTIVE.has(run?.status)}
            onClick={() => start(topic.id)}>复盘已关联作品</button>
          {!!reviewHistory.length && <select aria-label="历史复盘"
            onChange={event => { const id = event.target.value; if (id) act(() => chooseRun(id)); }}>
            <option value="">历史复盘</option>
            {reviewHistory.map(row => <option key={row.run_id} value={row.run_id}>
              {new Date(row.cutoff_at).toLocaleString()} · {labels[row.status]}
            </option>)}
          </select>}
        </div>
        {works && <div className="stack">
          <form className="row research-actions" onSubmit={event => { event.preventDefault(); act(() => loadWorks(1)); }}>
            <input aria-label="搜索我的作品" value={workSearch} onChange={event => setWorkSearch(event.target.value)} />
            <button type="submit" className="ghost">搜索</button>
          </form>
          {!works.items.length && <p>暂无匹配的作品。可在「我的作品」中先同步。</p>}
          {works.items.map(work => <div className="row research-actions" key={work.id}>
            <span>{work.platform} · {work.author} · {work.body || "作品 #" + work.id}</span>
            <button type="button" className="ghost" disabled={topic.work_ids.includes(work.id)}
              onClick={() => act(async () => {
                setTopic(await request("/api/topics/" + topic.id + "/works", "POST", { work_id: work.id }));
                await refreshTopics();
              })}>{topic.work_ids.includes(work.id) ? "已关联" : "确认关联"}</button>
          </div>)}
          <div className="row research-actions">
            <button type="button" className="ghost" disabled={workPage === 1} onClick={() => act(() => loadWorks(workPage - 1))}>上一页</button>
            <span>第 {workPage} 页</span>
            <button type="button" className="ghost" disabled={!works.has_next} onClick={() => act(() => loadWorks(workPage + 1))}>下一页</button>
          </div>
        </div>}
      </article>}
    </section>}
    {reference && <TranscriptDialog reference={reference} close={()=>setReference(null)}/>}
  </div>;
}
