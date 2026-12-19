import {platformName} from "./shared";

export function openPlatformView({platform, accountId, publish = false, onStatus} = {}) {
  const name = platform ? platformName(platform) : "平台";
  // 在用户点击时同步打开，避免等待启动接口后被浏览器拦截。
  const win = window.open("", "_blank", "popup,width=1160,height=800");
  if (!win) throw new Error("请允许此网站弹出窗口后重试");
  const doc = win.document;
  doc.title = name + (publish ? "发布现场" : accountId ? "账号验证" : "扫码登录") + " · CreatorHub";
  doc.body.style.cssText = "margin:0;background:#14151a;color:white;text-align:center;font:15px/44px sans-serif";
  const status = doc.createElement("div");
  function report(message) {
    if (status.textContent === message) return;
    status.textContent = message;
    onStatus?.(message);
  }
  report(publish ? "正在查询发布任务…" : accountId ? "正在打开" + name + "账号页面…" : "正在启动" + name + "登录窗口…");
  const img = doc.createElement("img");
  img.style.cssText = "max-width:100%;max-height:calc(100vh - 48px);touch-action:none;user-select:none";
  img.hidden = true;
  img.draggable = false;
  doc.body.append(status, img);
  let socket, url, timer, stopped = false;
  function stop() {
    stopped = true;
    window.removeEventListener("pagehide", close);
    clearTimeout(timer);
    socket?.close();
    if (url) URL.revokeObjectURL(url);
  }
  function close() {stop(); win.close();}
  win.onpagehide = () => {
    if (!stopped) onStatus?.("窗口已关闭，可重新打开原任务。");
    stop();
  };
  window.addEventListener("pagehide", close);
  function start(target, tasks = [], retries = 0) {
    if (stopped || win.closed) return;
    const endpoint = new URL("/api/login/browser/view", location.href);
    endpoint.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    endpoint.search = new URLSearchParams(accountId ? {account_id:accountId} : target);
    let current = target?.publish_id;
    let visibleId;
    socket = new WebSocket(endpoint);
    function send(type, data = {}) {
      if (type !== "frame" && img.hidden) return;
      if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({type, publish_id:visibleId, ...data}));
    }
    let stage = "";
    function disconnected(code) {
      clearTimeout(timer);
      img.onload = img.onerror = null;
      img.hidden = true;
      if (stopped || win.closed) return;
      if ([1006, 1011].includes(code) && retries < 2) {
        report("画面中断，正在重新连接" + name + "页面…");
        timer = setTimeout(() => start(target, tasks, retries + 1), 1000);
        return;
      }
      if (code === 1008) {
        report("当前页面不属于该平台或任务已失效，请回工作台核对。");
      } else if (publish) {
        if (code === 1000) close();
        else report("画面连接中断，请在发布记录中核对进度或重新打开，勿重复提交。");
      } else if (code !== 1000) {
        report("连接失败，请重新打开窗口。");
      } else {
        report(accountId ? "账号页面已结束，如需继续请重新打开验证。" : "画面已结束，请在工作台查看登录结果。");
      }
    }
    // 断网时浏览器可能迟迟不触发 close。只重连画面，不重新提交任务。
    function stalled() {
      socket.onopen = socket.onmessage = socket.onclose = null;
      socket.close();
      disconnected(1006);
    }
    function frame() {
      clearTimeout(timer);
      timer = setTimeout(stalled, 12000);
      send("frame");
    }
    timer = setTimeout(stalled, 12000);
    socket.onopen = frame;
    socket.onclose = event => disconnected(event.code);
    img.onerror = stalled;
    socket.onmessage = ({data}) => {
      if (win.closed) return stop();
      if (typeof data === "string") {
        // 阶段消息紧跟一张截图，不额外请求下一帧。
        if (publish && data.startsWith("{")) {
          const info = JSON.parse(data);
          stage = info.stage;
          current = info.publish_id ?? target.publish_id;
          return;
        }
        clearTimeout(timer);
        report(data);
        img.hidden = true;
        timer = setTimeout(frame, publish ? 1000 : 400);
        return;
      }
      if (url) URL.revokeObjectURL(url);
      url = URL.createObjectURL(data);
      img.src = url;
    };
    img.onload = () => {
      clearTimeout(timer);
      retries = 0;
      img.hidden = false;
      visibleId = current;
      if (publish) {
        const row = tasks.find(item => item.id === current);
        const label = row ? platformName(row.platform) + " · 账号 #" + row.account_id : name;
        doc.title = label + " · 发布现场 · CreatorHub";
        report(label + " · 任务 #" + current + " · " + (stage || "后台执行中") + " · 仅在提示验证时操作，勿重复发布。关闭窗口不取消任务。");
      } else {
        report(accountId ? "请按" + name + "页面提示操作，验证成功后回到工作台点击「已完成验证」。" :
          name + "登录页面已打开，请扫码或按页面提示登录。登录成功后窗口会自动关闭。");
      }
      timer = setTimeout(frame, publish ? 500 : 170);
    };
    // 截图以 CSS 像素输出，按窗口中的实际缩放比例还原点击和拖动坐标。
    function pointer(type, e) {
      const box = img.getBoundingClientRect();
      send(type, {x:(e.clientX-box.left)*img.naturalWidth/box.width,
                  y:(e.clientY-box.top)*img.naturalHeight/box.height});
    }
    img.onpointerdown = e => {
      img.setPointerCapture(e.pointerId);
      pointer("down", e);
    };
    img.onpointermove = e => { if (e.buttons) pointer("move", e); };
    img.onpointerup = img.onpointercancel = e => pointer("up", e);
    img.onwheel = e => {e.preventDefault(); send("wheel", {delta:e.deltaY});};
    win.onkeydown = e => {
      if (e.ctrlKey || e.metaKey || e.altKey || e.isComposing) return;
      if (e.key.length !== 1 && !["Enter","Backspace","Tab","Delete","Escape","ArrowLeft","ArrowRight"].includes(e.key)) return;
      e.preventDefault();
      send(e.key.length === 1 ? "text" : "key", {value:e.key});
    };
    win.onpaste = e => send("text", {value:e.clipboardData.getData("text")});
  }
  return {start, close};
}
