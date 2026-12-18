export function openDouyinView({accountId, publish = false} = {}) {
  // 在用户点击时同步打开，避免等待启动接口后被浏览器拦截。
  const win = window.open("", "_blank", "popup,width=1160,height=800");
  if (!win) throw new Error("请允许此网站弹出窗口后重试");
  const doc = win.document;
  doc.title = publish ? "抖音发布现场 · CreatorHub" : accountId ? "抖音平台验证 · CreatorHub" : "抖音扫码登录 · CreatorHub";
  doc.body.style.cssText = "margin:0;background:#14151a;color:white;text-align:center;font:15px/44px sans-serif";
  const status = doc.createElement("div");
  status.textContent = publish ? "正在查询抖音发布任务…" : accountId ? "正在打开已登录账号的抖音页面…" : "正在启动抖音登录窗口…";
  const img = doc.createElement("img");
  img.style.cssText = "max-width:100%;max-height:calc(100vh - 48px);touch-action:none;user-select:none";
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
  win.onpagehide = stop;
  window.addEventListener("pagehide", close);
  function start(task, remaining = [], retries = 0) {
    if (stopped || win.closed) return;
    const endpoint = new URL("/api/login/browser/view", location.href);
    endpoint.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    if (publish) endpoint.searchParams.set("publish_id", task);
    else if (accountId) endpoint.searchParams.set("account_id", accountId);
    else endpoint.searchParams.set("task_id", task);
    socket = new WebSocket(endpoint);
    function send(type, data = {}) {
      if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({type, ...data}));
    }
    const frame = () => send("frame");
    socket.onopen = frame;
    socket.onclose = event => {
      clearTimeout(timer);
      if (stopped || win.closed) return;
      if ([1006, 1011].includes(event.code) && retries < 2) {
        status.textContent = "正在重新连接抖音页面…";
        timer = setTimeout(() => start(task, remaining, retries + 1), 1000);
        return;
      }
      img.hidden = true;
      if (publish) {
        if (event.code === 1000 && remaining.length) {
          status.textContent = "正在切换下一个抖音账号…";
          start(remaining[0], remaining.slice(1));
        } else if (event.code === 1000) close();
        else status.textContent = "画面连接中断，请在发布记录中核对进度或重新打开，勿重复提交。";
        return;
      }
      status.textContent = accountId ? "画面已结束，如需继续请重新打开抖音验证" : "画面已结束，请在工作台查看登录结果或重新打开窗口";
    };
    socket.onmessage = ({data}) => {
      if (win.closed) return stop();
      if (typeof data === "string") {
        status.textContent = data;
        img.hidden = true;
        timer = setTimeout(frame, publish ? 1000 : 400);
        return;
      }
      if (url) URL.revokeObjectURL(url);
      url = URL.createObjectURL(data);
      img.src = url;
    };
    img.onload = () => {
      img.hidden = false;
      status.textContent = publish ? "抖音任务 #" + task + " · 请按平台提示完成验证，勿重复点击发布。关闭窗口不会取消任务。" :
        accountId ? "请按抖音页面提示操作，验证成功后回到工作台点击「已完成验证」。" : "请用抖音 App 扫码，按平台提示完成验证。登录成功后窗口会自动关闭。";
      timer = setTimeout(frame, 170);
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
