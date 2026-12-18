import React, { useEffect, useRef, useState } from "react";
import { I, Action, Mark, PLATFORMS, platformName, accountName } from "./shared";

const Avatar = ({name}) => <span className="ava">{name.slice(0, 1)}</span>;
const Thumb = () => <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M3 9h4v12H3zM7 10l6-8q3 0 1 7h6q2 0 1 4l-2 7H7z"/></svg>;
const Share = () => <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M3 20Q4 9 13 8V3l9 9-9 8v-5Q8 14 3 20Z"/></svg>;

const Signal = () => <div className="row signal" aria-hidden="true"><span>9:41</span><span>
  <svg viewBox="0 0 24 24"><path d="M4 19v-4m5 4v-8m5 8V8m5 11V4"/></svg>
  <svg viewBox="0 0 24 24"><path d="M3 9q9-8 18 0M6 13q6-5 12 0m-9 4q3-3 6 0m-3 3h.01"/></svg>
  <svg viewBox="0 0 24 24"><rect x="2" y="7" width="18" height="10" rx="2"/><path d="M23 10v4M5 10h12v4H5z"/></svg>
</span></div>;

function Album({pictures}) {
  const [index, setIndex] = useState(0);
  const strip = useRef(null);
  const selected = Math.min(index, pictures.length - 1);
  const slide = next => {
    if (strip.current) strip.current.scrollTo({left: strip.current.clientWidth * next, behavior:"smooth"});
    setIndex(next);
  };
  if (!pictures.length) return <div className="missingPic">请添加小红书配图</div>;
  return <div className="album">
    <div className="strip" ref={strip} onScroll={e => {
      const node = e.currentTarget;
      if (node.clientWidth) setIndex(Math.round(node.scrollLeft / node.clientWidth));
    }}>{pictures.map((pic, i) => <img key={i} src={pic.url} alt={pic.name || "配图 " + (i + 1)}/>)}</div>
    {pictures.length > 1 && <>
      <span className="counter">{selected + 1}/{pictures.length}</span>
      {selected > 0 && <Action className="iconOnly album-back" icon="prev" aria-label="上一张" onClick={() => slide(selected - 1)}/>}
      {selected < pictures.length - 1 && <Action className="iconOnly album-next" icon="next" aria-label="下一张" onClick={() => slide(selected + 1)}/>}
      <div className="indicators">{pictures.map((pic, i) => <button key={i} type="button" className={selected === i ? "here" : ""}
        aria-label={"第 " + (i + 1) + " 张图"} onClick={() => slide(i)}/>)}</div>
    </>}
  </div>;
}

export function effectiveContent(content, override) {
  if (!override) return content;
  if (content.type !== "article" || override.body === undefined) return {...content, ...override};
  const {body, ...rest} = override;
  const paragraphs = body.split("\n\n");
  const blocks = content.blocks.map(block => block.type === "text" ?
    {...block, text: paragraphs.shift() || ""} : block).filter(block => block.type !== "text" || block.text);
  blocks.push(...paragraphs.map(text => ({type:"text", text, asset:null})));
  return {...content, ...rest, blocks};
}

function ArticlePhone({platform, name, draft, assets}) {
  const red = ["xhs","rednote"].includes(platform);
  const mp = platform === "wechat_mp";
  const text = draft.blocks.filter(row => row.type === "text").map(row => row.text).join("\n\n") || draft.body;
  const tags = draft.topics.map(topic => "#" + topic).join(" ");
  if (red) return <div className="phone red notebook" data-platform={platform}>
    <div className="top"><Signal/><div className="tab"><I name="prev"/><Avatar name={name}/><b>{name}</b><span className="follow">关注</span><Share/></div></div>
    <div className="noteScroll">
      <Album pictures={draft.blocks.filter(row => row.type === "image").map(row => assets[row.asset]).filter(Boolean)}/>
      <div className="noteCopy"><h2>{draft.title || "标题"}</h2><div className="note-text">{text}</div>
        <p data-text="tags">{tags}</p></div>
    </div>
    <div className="dock"><span><I name="edit"/> 说点什么…</span><I name="heart"/><I name="star"/><I name="msg"/></div>
  </div>;
  return <div className={"phone story " + (mp ? "mp" : "tt")} data-platform={platform}>
    <div className="top"><Signal/><div className="row"><I name={mp ? "x" : "prev"}/>
      {!mp && <div className="ttSearch"><I name="search"/> 搜索</div>}<I name="more"/></div></div>
    <article className="read"><h2>{draft.title || "文章标题"}</h2>
      {mp ? <div className="by"><span>{name}</span> <time>{new Date().toLocaleDateString("zh-CN")}</time></div> :
        <div className="by row"><div className="flex"><Avatar name={name}/><div><b>{name}</b><small>创作者</small></div></div><span className="follow">＋ 关注</span></div>}
      <div className="pages">
        {draft.blocks.length ? draft.blocks.map((row,i) => row.type === "image" ?
          assets[row.asset] && <img key={i} src={assets[row.asset].url} alt={assets[row.asset].name}/> :
          <p className="note-text" key={i}>{row.text}</p>) : <p className="note-text">{draft.body}</p>}
      </div>
      {mp ? <div className="mpEnd"><Avatar name={name}/><b>{name}</b><span>关注</span></div> : <p data-text="tags">{tags}</p>}
    </article>
    <div className="dock">{mp ? <><Avatar name={name}/><b>{name}</b></> : <span><I name="edit"/> 写评论</span>}
      <Thumb/><Share/><I name="heart"/><I name="msg"/></div>
  </div>;
}

function VideoPhone({platform, name, draft, assets, wide, onRatio}) {
  const player = useRef(null);
  const [playing,setPlaying] = useState(false);
  const [error,setError] = useState("");
  const p = PLATFORMS[platform]?.[3] || "generic";
  const dy = p === "dy";
  const wx = p === "wx";
  const media = assets[draft.media];
  useEffect(() => {setPlaying(false);setError("");}, [media?.url]);
  async function toggle() {
    const video = player.current;
    if (!video) return;
    try {
      if (video.paused) await video.play();
      else video.pause();
    } catch {setError("浏览器无法播放这个文件");}
  }
  async function fullscreen() {
    const video = player.current;
    try {
      if (video?.requestFullscreen) await video.requestFullscreen();
      else if (video?.webkitEnterFullscreen) video.webkitEnterFullscreen();
    } catch {setError("此浏览器暂未开放全屏");}
  }
  return <div className={"phone " + p + (wide ? " letterbox" : "")} data-platform={platform}>
    <div className="scene">
      {media ? <video ref={player} playsInline preload="metadata" src={media.url} poster={assets[draft.cover]?.url}
        onLoadedMetadata={e => {const v=e.currentTarget; if(v.videoWidth && v.videoHeight) onRatio(v.videoWidth / v.videoHeight);}}
        onPlay={() => setPlaying(true)} onPause={() => setPlaying(false)} onEnded={() => setPlaying(false)}
        onError={() => setError("浏览器无法预览这个视频格式")}/> :
        <span className="preview-unloaded">{assets[draft.cover] ? <img className="cover" src={assets[draft.cover].url} alt="封面"/> : "请添加视频"}</span>}
      <div className="shade"/>
      {media && <Action className={"play" + (playing ? " running" : "")} icon="play" aria-label={playing ? "暂停" : "播放"}
        onClick={toggle}/>}
      <div className="rail">{dy ? <><Avatar name={name}/><I name="heart"/><I name="msg"/><I name="star"/><Share/><div className="record"/></> :
        wx ? <><Thumb/><Share/><I name="heart"/><I name="msg"/></> : null}</div>
      {media && wide && <Action className="expandFilm" icon="external" onClick={fullscreen}>全屏观看</Action>}
      {error && <span className="preview-media-error" role="status">{error}</span>}
    </div>
    <div className="top"><Signal/><div className="tab">{dy ? <><I name="menu"/><span>同城</span><span>关注</span><span>朋友</span><b>推荐</b><I name="search"/></> :
      wx ? <><I name="prev"/><span>关注</span><span>朋友</span><b>推荐</b><I name="search"/><I name="user"/></> :
      <><I name="prev"/><Avatar name={name}/><span>{name}</span><span className="follow">关注</span><Share/></>}</div></div>
    <div className="caption">{dy ? <strong>@{name}</strong> : wx ? <div className="flex"><Avatar name={name}/>{name}<span className="follow">关注</span></div> : null}
      <b>{draft.title}</b> <span>{draft.body}</span> <span data-text="tags">{draft.topics.map(topic => "#" + topic).join(" ")}</span>
    </div>
    <div className="dock">{dy ? <><b>首页</b><span>朋友</span><I name="plus"/><span>消息　我</span></> :
      <><span><I name="edit"/> 说点什么…</span>{wx ? <I name="more"/> : <><I name="heart"/><I name="star"/><I name="msg"/></>}</>}</div>
  </div>;
}

export function PreviewCard({account, content, assets, override, wide, onRatio, edit, zoom, expanded = false}) {
  const name = accountName(account);
  const draft = effectiveContent(content, override);
  return <div className="card">
    <div className="row cardhead"><div className="flex"><Mark platform={account.platform}/>
      <b>{platformName(account.platform)}</b><small>{name}{override ? " · 独立文案" : ""}</small>
    </div>{!expanded && <div className="flex gap">{edit && <Action icon="edit" aria-label={"修改 " + name + " 的发布文案"} onClick={edit}/>}
      <Action icon="external" aria-label={"放大 " + name + " 的预览"} onClick={zoom}/></div>}</div>
    {draft.type === "article" ? <ArticlePhone platform={account.platform} name={name} draft={draft} assets={assets}/> :
      <VideoPhone platform={account.platform} name={name} draft={draft} assets={assets} wide={wide} onRatio={onRatio}/>}
  </div>;
}
